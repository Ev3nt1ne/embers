#!/usr/bin/env python3
"""Count the cold cache rewrites in Claude Code's subagent transcripts, and price them.

Reads every `<project>/<session>/subagents/agent-*.jsonl` under the transcript root, with the
`.meta.json` beside each, and reports for a date window, or for two windows split at a date:
subagents seen, cold rewrites with their gaps and causes, what they cost at list prices from
config/prices.toml, the cache cost of every subagent request for comparison, and how the
`embers:relay` agent was used. With --savings it also reads the main sessions'
`<project>/<session>.jsonl`, for the cost of Embers' guide in them. Standard library only;
reads the transcripts, writes nothing.

    python3 tools/rewrites.py --since 2026-11-01                     # one window
    python3 tools/rewrites.py --since 2026-11-01 --split 2026-11-15  # before and after
    python3 tools/rewrites.py --since 2026-11-01 --list              # every rewrite, one line each
    python3 tools/rewrites.py --since 2026-11-01 --detail            # and what happened before it
    python3 tools/rewrites.py --min-write 50000 --json
    python3 tools/rewrites.py --since 2026-11-01 --savings           # did Embers save money?
    python3 tools/rewrites.py --since 2026-11-01 --savings --embers-on 2026-11-15..

A cold rewrite is a request, not the agent's first, that writes at least --min-write tokens to
the cache (default 100,000) and reads at least --min-write fewer than the previous request had
cached: the cache it should have found was gone, and it wrote the context again.

--savings prints a two-by-two table of subagent prompt cost instead: the subagents that ran
without Embers, measured and computed as if Embers had been on; and those that ran with it,
measured and computed as if it had been off. A subagent ran with Embers when its transcript
holds the waiting rule Embers' SubagentStart hook injects, or it is the relay; --embers-on
names the dates instead. Under the table, per column, what each part of Embers (the relay,
the waiting rule, the guide) cost, saved and netted: measured, by replaying the requests, and
projected, by pricing the main session's behaviour from rates measured in a reference period
(--rates-before, --rates-with); then Embers' own costs, its texts in every context that
carries them, main sessions included; then the same nets week by week.
"""
import argparse
import json
import math
import os
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import thresholds  # noqa: E402

MIN_WRITE = 100_000
RELAY = "embers:relay"
# The two cache lifetimes; main() takes them from config/prices.toml ([ttl]).
FIVE_MINUTES_S = 300
ONE_HOUR_S = 3600

# Why a request found its cache gone, as far as the transcript shows. Checked in this order:
# the gap from the previous request's start passed the agent's cache lifetime, and that request
# ran longer than the agent then sat idle: the request itself ate the lifetime, which counts
# from its start;
LONG_REQUEST = "long request"
# otherwise, by the last tool result or message to arrive before the request (waited_on):
TOOL_WAIT = "tool wait"          # a tool result: the agent waited on a tool
RESUME = "resume"                # a message: the agent's manager sent it more work
NOTIFICATION = "notification"    # a system notification, such as a background job's notice
OTHER = "other"                  # none of these
CAUSES = (TOOL_WAIT, RESUME, NOTIFICATION, LONG_REQUEST, OTHER)
# Leading tags of a message that Claude Code itself sends, not the manager.
NOTIFICATION_TAGS = ("[SYSTEM NOTIFICATION", "<task-notification")
# Bracketed starts that are Claude Code's own wording, printed as they are. Any other message
# that starts with a bracket may be the manager's prompt, and prints as BRACKET.
CLAUDE_CODE_BRACKETS = ("[SYSTEM NOTIFICATION", "[Request interrupted")
BRACKET = "[...]"
# A tool result and a message this close together arrived together.
TIE_S = 2.0
# The first words of the waiting rule (hooks/rules.py), which Claude Code stores in the
# transcript as an attachment of the SubagentStart hook: a subagent with it ran with Embers.
EMBERS_RULE_MARK = "Embers: waiting without losing your prompt cache"
# A Bash command in the waiting rule's form (hooks/rules.py):
# `timeout 170 bash -c 'until <done-condition>; do sleep 15; done'`.
POLL_COMMAND = re.compile(r"\buntil\b.*\bdo\b.*\bsleep\b", re.S)
# The first words of the guide (hooks/rules.py) that Embers' SessionStart hook adds to every
# main session.
GUIDE_MARK = "Embers: agents and prompt cache"
# The agent type of a fork, which starts from its parent session's whole context.
FORK = "fork"
# Embers' own text that a context can carry, as --savings prices it: the guide in a main
# session, the waiting rule in a subagent, and the relay's line in the list of agent types that
# Claude Code gives a main session and every subagent that can start agents.
OWN_GUIDE, OWN_RULE, OWN_LISTING = "guide", "rule", "relay line"
OWN_KINDS = (OWN_GUIDE, OWN_RULE, OWN_LISTING)


def default_root():
    """Claude Code keeps transcripts under its config directory, ~/.claude by default."""
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base) / "projects"


def parse_time(value):
    """An ISO timestamp or date as an aware UTC datetime; a date or naive time counts as UTC."""
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)


def model_key(name):
    """'claude-opus-5-5' or 'claude-opus-5-5-20261101' or 'claude-opus-5-5[1m]' -> 'opus-5-5'."""
    key = re.sub(r"\[.*\]$", "", name or "")
    key = re.sub(r"-\d{8}$", "", key)
    return key[len("claude-"):] if key.startswith("claude-") else key


# --- reading one agent ---------------------------------------------------------------------------

def _new_pending():
    return {"request_at": None, "last_at": None, "events": [], "own": [], "compacted": False}


def _new_request(rid, line, ts, pending):
    return {
        "id": rid, "model": line["message"].get("model") or "",
        "start": pending["request_at"] or pending["last_at"] or ts, "end": ts,
        "input": 0, "read": 0, "write_5m": 0, "write_1h": 0, "output": 0,
        "stop_reason": None, "tool_use": False, "tools": [], "poll": False,
        "events": pending["events"],
        # Embers' own text that arrived before this request, as (kind, characters), and
        # whether the conversation was compacted before it
        "own": pending["own"], "compacted": pending["compacted"],
    }


def _tool_call(block):
    """What --detail prints of a tool call: its name and, for a call that can run in the
    background, whether it did and its timeout. Never the command or the prompt."""
    call = {"name": block.get("name") or "?"}
    args = block.get("input") if isinstance(block.get("input"), dict) else {}
    if "run_in_background" in args:
        call["background"] = bool(args["run_in_background"])
    if isinstance(args.get("timeout"), (int, float)):
        call["timeout_s"] = args["timeout"] / 1000
    return call


def _is_poll(block):
    """Whether a tool call is a wait in the waiting rule's form, a Bash `until ...; do sleep`
    loop. Read from the command and kept as a yes or no; the command itself is never kept."""
    args = block.get("input") if isinstance(block.get("input"), dict) else {}
    command = args.get("command")
    return (block.get("name") == "Bash" and isinstance(command, str)
            and POLL_COMMAND.search(command) is not None)


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content
                        if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def _tag(text):
    """The leading tag of a message, and nothing else of it: a whole XML-like tag
    ('<task-notification>'), a bracketed start in Claude Code's own wording
    ('[SYSTEM NOTIFICATION - NOT USER INPUT]'), BRACKET for any other bracketed start, or
    'text'."""
    text = (text or "").lstrip()
    m = re.match(r"<[A-Za-z][\w-]{0,40}>", text)
    if m:
        return m.group(0)
    m = re.match(r"\[[A-Za-z][^\]]{0,40}\]", text)
    if m:
        return m.group(0) if text.startswith(CLAUDE_CODE_BRACKETS) else BRACKET
    return "text"


def _is_notification(text):
    """Whether a message starts as Claude Code's own notifications do; read from the raw text,
    so it does not depend on what _tag keeps."""
    return (text or "").lstrip().startswith(NOTIFICATION_TAGS)


def _holds_embers_rule(att):
    """Whether an attachment is the SubagentStart hook's output carrying Embers' waiting rule.
    Claude Code stores the hook's run (hook_success, the rule in its stdout) and the context it
    added (hook_additional_context, the rule in its content); either one counts. Only hook
    attachments are read, so a brief that quotes the rule does not count."""
    if att.get("hookEvent") != "SubagentStart":
        return False
    texts = []
    for key in ("content", "stdout"):
        value = att.get(key)
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, list):
            texts.extend(v for v in value if isinstance(v, str))
    return any(EMBERS_RULE_MARK in t for t in texts)


def _own_texts(att, relay_type=RELAY):
    """Embers' own text an attachment adds to the context, as (kind, characters): the context
    Embers' SessionStart hook added (the guide) or its SubagentStart hook added (the waiting
    rule), and the relay's line in a list of agent types. Only lengths are kept."""
    kind = att.get("type")
    if kind == "hook_additional_context":
        # one item per hook that added context: only Embers' own counts
        content = att.get("content")
        items = content if isinstance(content, list) else [content]
        out = []
        for text in (t for t in items if isinstance(t, str)):
            if att.get("hookEvent") == "SessionStart" and GUIDE_MARK in text:
                out.append((OWN_GUIDE, len(text)))
            elif att.get("hookEvent") == "SubagentStart" and EMBERS_RULE_MARK in text:
                out.append((OWN_RULE, len(text)))
        return out
    elif kind == "agent_listing_delta" and isinstance(att.get("addedLines"), list):
        # one line per agent type, joined with newlines
        return [(OWN_LISTING, len(line) + 1) for line in att["addedLines"]
                if isinstance(line, str) and line.startswith(f"- {relay_type}:")]
    return []


def _apply_usage(req, line, ts, tool_names):
    """Each content block of a response is its own line, all carrying the request's usage; the
    last line wins, and output takes the largest figure seen."""
    msg = line["message"]
    usage = msg.get("usage") or {}
    if ts:
        req["end"] = ts if req["end"] is None else max(req["end"], ts)
    req["input"] = int(usage.get("input_tokens") or 0)
    req["read"] = int(usage.get("cache_read_input_tokens") or 0)
    write = int(usage.get("cache_creation_input_tokens") or 0)
    split = usage.get("cache_creation") or {}
    w1 = int(split.get("ephemeral_1h_input_tokens") or 0)
    w5 = split.get("ephemeral_5m_input_tokens")
    # Without the per-lifetime split, a write counts as 5 minutes, the subagent default.
    req["write_1h"] = w1
    req["write_5m"] = int(w5) if w5 is not None else max(write - w1, 0)
    req["output"] = max(req["output"], int(usage.get("output_tokens") or 0))
    if msg.get("stop_reason"):
        req["stop_reason"] = msg["stop_reason"]
    content = msg.get("content")
    for b in content if isinstance(content, list) else []:
        if isinstance(b, dict) and b.get("type") == "tool_use":
            req["tool_use"] = True
            req["tools"].append(_tool_call(b))
            req["poll"] = req["poll"] or _is_poll(b)
            if b.get("id"):
                tool_names[b["id"]] = req["tools"][-1]["name"]


def read_agent(path, relay_type=RELAY):
    """One transcript, a subagent's or a main session's: its id, type and requests in order.
    Unreadable lines are skipped and counted in bad_lines; an unreadable file gives an agent
    with no requests, marked unreadable."""
    path = Path(path)
    agent_id = path.stem[len("agent-"):] if path.stem.startswith("agent-") else path.stem
    agent = {"id": agent_id, "path": str(path), "type": None, "requests": [], "bad_lines": 0,
             "unreadable": False, "embers_rule": False, "guide": False, "listing": False}
    meta = path.with_name(path.stem + ".meta.json")
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("agentType"), str):
            agent["type"] = data["agentType"]
    except (OSError, ValueError):
        pass

    by_id, tool_names = {}, {}
    pending = _new_pending()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        agent["unreadable"] = True
        return agent
    for raw in lines:
        if not raw.strip():
            continue
        try:
            line = json.loads(raw)
        except ValueError:
            agent["bad_lines"] += 1
            continue
        if not isinstance(line, dict):
            agent["bad_lines"] += 1
            continue
        kind = line.get("type")
        ts = parse_time(line.get("timestamp"))
        if kind == "assistant" and isinstance(line.get("message"), dict):
            msg = line["message"]
            if msg.get("model") == "<synthetic>" or not isinstance(msg.get("usage"), dict):
                pending["events"].append({"at": ts, "kind": "synthetic assistant",
                                          "tag": _tag(_text_of(msg.get("content")))})
                continue
            rid = line.get("requestId") or msg.get("id") or line.get("uuid")
            req = by_id.get(rid)
            if req is None:
                req = _new_request(rid, line, ts, pending)
                by_id[rid] = req
                agent["requests"].append(req)
                pending = _new_pending()
            _apply_usage(req, line, ts, tool_names)
            continue
        if kind == "api-request" and ts:
            # Written when the request is sent: the start of the cache's clock.
            pending["request_at"] = ts
            continue
        if kind in ("api-request-shape", "api-request-blob"):
            continue
        if ts and kind in ("user", "attachment", "system"):
            pending["last_at"] = ts
        if kind == "user" and isinstance(line.get("message"), dict):
            content = line["message"].get("content")
            blocks = content if isinstance(content, list) else [content]
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    text = _text_of(b.get("content"))
                    extra = line.get("toolUseResult")
                    pending["events"].append({
                        "at": ts, "kind": "tool result",
                        "tool": tool_names.get(b.get("tool_use_id"), "?"),
                        "error": bool(b.get("is_error")),
                        "interrupted": "interrupt" in text.lower()
                        or (isinstance(extra, dict) and extra.get("interrupted") is True),
                        # the field names Claude Code stores beside the result, never values
                        "fields": sorted(extra) if isinstance(extra, dict) else
                        type(extra).__name__})
                elif isinstance(b, str) or (isinstance(b, dict) and b.get("type") == "text"):
                    text = b if isinstance(b, str) else b.get("text")
                    pending["events"].append({
                        "at": ts, "kind": "meta message" if line.get("isMeta") else "message",
                        "tag": _tag(text), "notification": _is_notification(text)})
        elif kind is not None:
            sub = line.get("subtype")
            att = line.get("attachment")
            if isinstance(att, dict) and isinstance(att.get("type"), str):
                sub = att["type"]
            if isinstance(att, dict):
                if _holds_embers_rule(att):
                    agent["embers_rule"] = True
                own = _own_texts(att, relay_type)
                pending["own"] += own
                agent["guide"] = agent["guide"] or any(k == OWN_GUIDE for k, _ in own)
                agent["listing"] = agent["listing"] or att.get("type") == "agent_listing_delta"
            if kind == "system" and sub == "compact_boundary":
                pending["compacted"] = True
            pending["events"].append({"at": ts, "kind": kind if not sub else f"{kind}:{sub}"})
    return agent


def find_transcripts(root):
    return sorted(Path(root).glob("**/subagents/agent-*.jsonl"))


def find_sessions(root):
    """The main sessions' transcripts: <project>/<session>.jsonl."""
    return sorted(Path(root).glob("*/*.jsonl"))


# --- what each request was -----------------------------------------------------------------------

def written(req):
    return req["write_5m"] + req["write_1h"]


def cached(req):
    """What a request left in the cache: the prefix it read plus the part it wrote."""
    return req["read"] + written(req)


def classify(agent, min_write=MIN_WRITE, lifetimes_s=(FIVE_MINUTES_S, ONE_HOUR_S)):
    """Mark each request of an agent: is it a cold rewrite, its gap, its cause, and how many
    of its tokens it wrote again.

    gap_s is from the previous request's start to this one's (what the cache's clock sees);
    idle_s is from the previous response's end to this request's start. lifetime_s is the
    agent's cache lifetime: the second of lifetimes_s once any of its requests so far has
    written to the 1-hour cache, the first otherwise. rewritten is the part of a rewrite's
    write that the previous request had cached, the tokens a warm request would have read;
    the rest is the new tail, which a warm request writes too.
    """
    prev = None
    one_hour = False
    for req in agent["requests"]:
        req["rewrite"] = False
        req["rewritten"] = 0
        req["large_write"] = written(req) >= min_write and prev is not None
        req["gap_s"] = req["idle_s"] = None
        req["lifetime_s"] = lifetimes_s[1] if one_hour else lifetimes_s[0]
        req["cause"] = None
        req["prev"] = None
        # the context the previous request left in the cache: what a warm request would read
        req["prev_cached"] = cached(prev) if prev is not None else 0
        if prev is not None:
            req["prev"] = {"tools": prev["tools"], "stop_reason": prev["stop_reason"],
                           "end": prev["end"], "output": prev["output"],
                           "ran_s": (prev["end"] - prev["start"]).total_seconds()
                           if prev["end"] and prev["start"] else None}
            if req["start"] and prev["start"]:
                req["gap_s"] = (req["start"] - prev["start"]).total_seconds()
            if req["start"] and prev["end"]:
                req["idle_s"] = max((req["start"] - prev["end"]).total_seconds(), 0.0)
            missed = cached(prev) - req["read"]
            req["rewrite"] = written(req) >= min_write and missed >= min_write
            if req["rewrite"]:
                req["rewritten"] = min(written(req), missed)
            req["cause"] = cause_of(req, prev)
        one_hour = one_hour or req["write_1h"] > 0
        prev = req
    return agent


def waited_on(events):
    """The tool result or message the agent was waiting for: the last of them to arrive. A
    tool result wins over a message that came with it (within TIE_S), such as a reminder that
    Claude Code adds beside the result."""
    last = None
    for e in events:
        if e["kind"] not in ("tool result", "message", "meta message") or e.get("at") is None:
            continue
        if last is None or (e["at"] - last["at"]).total_seconds() > TIE_S:
            last = e
        elif e["kind"] == "tool result":
            last = e
    return last


def cause_of(req, prev):
    """Why the cache was no longer there, as far as the transcript shows (see CAUSES). A long
    request needs the gap to have passed the agent's lifetime: under it, the previous request
    did not outlive its cache, whatever its length."""
    if (req["idle_s"] is not None and req["gap_s"] is not None
            and req["gap_s"] >= req["lifetime_s"] and prev["start"] and prev["end"]):
        ran_s = (prev["end"] - prev["start"]).total_seconds()
        if ran_s > req["idle_s"]:
            return LONG_REQUEST
    last = waited_on(req["events"])
    if last is None:
        return OTHER
    if last["kind"] == "tool result":
        return TOOL_WAIT
    if last.get("notification"):
        return NOTIFICATION
    return RESUME


# --- prices --------------------------------------------------------------------------------------

class Prices:
    """List prices from config/prices.toml, per model; an unknown model is priced at the price
    file's default model and recorded."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.default = cfg["model"]
        self.unknown = set()

    def model(self, name):
        key = model_key(name)
        if key in self.cfg["models"]:
            return key
        self.unknown.add(name or "(none)")
        return self.default

    def rates(self, name):
        m = self.cfg["multipliers"]
        model = self.cfg["models"][self.model(name)]
        return {"w5": m["write_5m"], "w1": m["write_1h"], "r": model["read"], "o": m["output"],
                "usd": model["base_usd_per_mtok"] / 1e6}

    def input_cost(self, req):
        """USD for the prompt side of a request: uncached input, cache reads, cache writes."""
        p = self.rates(req["model"])
        return p["usd"] * (req["input"] + p["r"] * req["read"]
                           + p["w5"] * req["write_5m"] + p["w1"] * req["write_1h"])

    def output_cost(self, req):
        p = self.rates(req["model"])
        return p["usd"] * p["o"] * req["output"]

    def _rewritten_share(self, req):
        """The rewritten tokens' share of the request's write. Its 5-minute and 1-hour parts
        are not told apart in the transcript, so the rewritten tokens take the write's mix."""
        total = written(req)
        return req.get("rewritten", 0) / total if total else 0.0

    def rewrite_cost(self, req):
        """USD for writing a rewrite's rewritten tokens, the new tail left out."""
        p = self.rates(req["model"])
        return self._rewritten_share(req) * p["usd"] * (
            p["w5"] * req["write_5m"] + p["w1"] * req["write_1h"])

    def avoidable(self, req):
        """USD a rewrite would have saved had it read its rewritten tokens instead of writing
        them; the new tail costs the same either way."""
        p = self.rates(req["model"])
        return self._rewritten_share(req) * p["usd"] * (
            (p["w5"] - p["r"]) * req["write_5m"] + (p["w1"] - p["r"]) * req["write_1h"])

    def breakeven_share(self):
        """f*: the share of writes that are rewrites at which a 1-hour cache breaks even, for
        the default model (docs/math.md, section 2)."""
        p = self.rates(self.default)
        return thresholds.rewrite_share(p["w1"], p["w5"], p["r"])


# --- one window ----------------------------------------------------------------------------------

def gap_detail(req):
    """What happened between a request and the one before it, for --detail: the previous
    request's tool calls and stop reason, whether it ended the agent's turn, and each line in the
    gap with its time in seconds after the previous response ended."""
    prev = req.get("prev") or {}
    end = prev.get("end")
    events = []
    for e in req.get("events", []):
        e = dict(e)
        at = e.pop("at", None)
        e["after_s"] = round((at - end).total_seconds(), 1) if at and end else None
        events.append(e)
    return {"prev_tools": prev.get("tools", []), "prev_stop_reason": prev.get("stop_reason"),
            "prev_ran_s": prev.get("ran_s"), "prev_output_tokens": prev.get("output"),
            "prev_ended_turn": bool(prev) and not prev.get("tools")
            and prev.get("stop_reason") != "tool_use",
            "events": events}


def in_window(t, since, until):
    return t is not None and (since is None or t >= since) and (until is None or t < until)


def summarize(agents, prices, since=None, until=None, relay_type=RELAY):
    """Every figure the report prints, for requests that started in [since, until)."""
    s = {
        "since": since.isoformat() if since else None,
        "until": until.isoformat() if until else None,
        "agents": 0, "requests": 0,
        "rewrites": 0, "rewrite_tokens": 0, "rewrite_usd": 0.0, "avoidable_usd": 0.0,
        "by_cause": {c: 0 for c in CAUSES}, "under_5_minutes": 0,
        "gap_min_s": None, "gap_median_s": None, "gap_max_s": None,
        "large_writes_not_cold": 0,
        "write_tokens": 0, "write_1h_tokens": 0, "read_tokens": 0, "input_tokens": 0,
        "output_tokens": 0, "input_usd": 0.0, "output_usd": 0.0,
        "relay_agents": 0, "relay_requests": 0, "relay_requests_writing": 0,
        "relay_requests_writing_1h": 0, "relay_rewrites": 0,
        "agents_writing_1h": 0, "agents_untyped": 0,
        "rewrite_list": [],
    }
    gaps = []
    for agent in agents:
        reqs = [r for r in agent["requests"] if in_window(r["start"], since, until)]
        if not reqs:
            continue
        s["agents"] += 1
        is_relay = agent["type"] == relay_type
        s["relay_agents"] += is_relay
        s["agents_untyped"] += agent["type"] is None
        s["agents_writing_1h"] += any(r["write_1h"] > 0 for r in reqs)
        for r in reqs:
            s["requests"] += 1
            s["write_tokens"] += written(r)
            s["write_1h_tokens"] += r["write_1h"]
            s["read_tokens"] += r["read"]
            s["input_tokens"] += r["input"]
            s["output_tokens"] += r["output"]
            s["input_usd"] += prices.input_cost(r)
            s["output_usd"] += prices.output_cost(r)
            if is_relay:
                s["relay_requests"] += 1
                s["relay_requests_writing"] += written(r) > 0
                s["relay_requests_writing_1h"] += r["write_1h"] > 0
            if r["large_write"] and not r["rewrite"]:
                s["large_writes_not_cold"] += 1
            if not r["rewrite"]:
                continue
            s["rewrites"] += 1
            s["relay_rewrites"] += is_relay
            s["rewrite_tokens"] += r["rewritten"]
            s["rewrite_usd"] += prices.rewrite_cost(r)
            s["avoidable_usd"] += prices.avoidable(r)
            s["by_cause"][r["cause"]] += 1
            if r["gap_s"] is not None:
                gaps.append(r["gap_s"])
                s["under_5_minutes"] += r["gap_s"] < FIVE_MINUTES_S
            s["rewrite_list"].append({
                "start": r["start"].isoformat() if r["start"] else None,
                "agent": agent["id"], "agent_type": agent["type"], "model": r["model"],
                "tokens": r["rewritten"], "written": written(r),
                "gap_s": r["gap_s"], "idle_s": r["idle_s"],
                "cause": r["cause"], **gap_detail(r)})
    if gaps:
        s["gap_min_s"], s["gap_max_s"] = min(gaps), max(gaps)
        s["gap_median_s"] = statistics.median(gaps)
    s["rewrite_share_of_writes"] = s["rewrite_tokens"] / s["write_tokens"] if s["write_tokens"] else None
    s["rewrite_share_of_input_usd"] = s["rewrite_usd"] / s["input_usd"] if s["input_usd"] else None
    s["rewrite_list"].sort(key=lambda x: x["start"] or "")
    return s


# --- with and without Embers ---------------------------------------------------------------------
#
# The cost model of --savings, prompt side only, at list prices (docs/measuring.md, "Did Embers
# save you money?"). Each subagent's requests in the window are measured as they ran; the
# subagents that ran without Embers are also priced as if it had been on, and those that ran
# with it as if it had been off.

def embers_parts(agent, since=None, until=None, relay_type=RELAY, ranges=None):
    """An agent's requests in [since, until), sorted by whether they ran with Embers: a list of
    (on, requests). Without ranges, the whole agent is on or off: on when its transcript holds
    the waiting rule or its type is the relay. With ranges, pairs (from, to) where either may be
    None, a request is on when it started inside one of them, whatever the agent; an agent that
    spans a boundary gives two parts."""
    reqs = [r for r in agent["requests"] if in_window(r["start"], since, until)]
    if not reqs:
        return []
    if ranges is None:
        return [(bool(agent["embers_rule"] or agent["type"] == relay_type), reqs)]
    flags = [any(in_window(r["start"], a, b) for a, b in ranges) for r in reqs]
    on = [r for r, f in zip(reqs, flags) if f]
    off = [r for r, f in zip(reqs, flags) if not f]
    return [(True, on)] * bool(on) + [(False, off)] * bool(off)


#
# Each computed change is also kept as entries, (when, part, kind, usd): part is one of
# ALL_PARTS, kind is COST (what the part costs that would not be paid without it) or SAVED (what
# it saves), when is the start of the request the amount belongs to, or the start of the week
# for a projected amount. The per-part table and the per-week split are sums of the entries.
#
# The measured parts replay the requests as they ran, each part undone (or added, in hindsight).
# The projected parts price the main session's behaviour from rates measured in a reference
# period (reference_rates, project_week), and the own costs price Embers' own text in every
# context that carries it (own_text_costs).

PART_RELAY = "relay"
PART_RULE = "waiting rule"
PART_GUIDE = "guide"
PART_OWN = "own costs"
PROJECTED = ", projected"
PARTS = (PART_RELAY, PART_RULE)
MEASURED_PARTS = (PART_RELAY, PART_RULE, PART_GUIDE)
PROJECTED_PARTS = tuple(p + PROJECTED for p in MEASURED_PARTS) + (PART_OWN,)
ALL_PARTS = MEASURED_PARTS + PROJECTED_PARTS
TOTAL, TOTAL_PROJECTED = "total", "total, projected"
# What each total adds up: the measured parts are the table's "Embers saved"; the projected
# total is the projected parts with Embers' own costs.
TOTALS = {TOTAL: MEASURED_PARTS, TOTAL_PROJECTED: PROJECTED_PARTS}
COST, SAVED = "cost", "saved"
# The causes of a cold rewrite that the waiting rule's polls would have kept warm.
POLLED_CAUSES = (TOOL_WAIT, NOTIFICATION)


def with_embers(reqs, prices, one_hour_s=ONE_HOUR_S, chunk_s=170, poll=None, one_hour=False):
    """What a part that ran without Embers would have cost with it, as a change in USD: the
    best Embers could have done, in hindsight.

    - An agent that already writes to the 1-hour cache (one_hour) gets nothing from Embers: the
      hook injects no rule into it, and it has the relay's cache already. It stays as it ran.
    - An agent with a cold rewrite caused by a resume would have been the relay: every 5-minute
      write is priced at the 1-hour write, and each rewrite whose gap is under the 1-hour
      lifetime reads its rewritten tokens instead of writing them (its new tail stays written).
      Its rewrites past the hour stay, at the 1-hour price. As entries: the premium on the
      writes that are not read instead is the cost, the rewrites read instead are the saving.
    - In any other agent, a rewrite after a tool wait or on a system notification is replaced
      by the waiting rule's polls: one per chunk_s of the gap, less the request that ends the
      wait, at least one; each reads the rewritten context and writes the poll's tail, and its
      output is counted too. The polls are the cost, the rewrite avoided the saving.
    - Every other request stays as it was.
    """
    poll = poll or {"tail_tokens": 300, "output_tokens": 150}
    d = {"relay": not one_hour and any(r["rewrite"] and r["cause"] == RESUME for r in reqs),
         "one_hour": bool(one_hour),
         "relay_1h_usd": 0.0, "relay_rewrites_read": 0, "relay_read_usd": 0.0,
         "notifications_polled": 0, "tool_waits_polled": 0, "polls": 0,
         "notification_usd": 0.0, "tool_wait_usd": 0.0, "poll_usd": 0.0, "entries": []}
    for r in reqs if not one_hour else []:
        p = prices.rates(r["model"])
        if d["relay"]:
            premium = p["usd"] * (p["w1"] - p["w5"]) * r["write_5m"]
            d["relay_1h_usd"] += premium
            if r["rewrite"] and r["gap_s"] is not None and r["gap_s"] < one_hour_s:
                d["relay_rewrites_read"] += 1
                d["relay_read_usd"] += p["usd"] * (p["w1"] - p["r"]) * r["rewritten"]
                # (w1 - w5) W - (w1 - r) X = (w1 - w5)(W - X) - (w5 - r) X
                premium -= p["usd"] * (p["w1"] - p["w5"]) * r["rewritten"]
                d["entries"].append((r["start"], PART_RELAY, SAVED,
                                     p["usd"] * (p["w5"] - p["r"]) * r["rewritten"]))
            d["entries"].append((r["start"], PART_RELAY, COST, premium))
        elif r["rewrite"] and r["cause"] in POLLED_CAUSES:
            n = max(1, math.ceil((r["gap_s"] or 0) / chunk_s) - 1)
            avoided = prices.avoidable(r)
            polls = n * p["usd"] * (p["r"] * r["rewritten"] + p["w5"] * poll["tail_tokens"]
                                    + p["o"] * poll["output_tokens"])
            if r["cause"] == NOTIFICATION:
                d["notifications_polled"] += 1
                d["notification_usd"] += avoided
            else:
                d["tool_waits_polled"] += 1
                d["tool_wait_usd"] += avoided
            d["polls"] += n
            d["poll_usd"] += polls
            d["entries"] += [(r["start"], PART_RULE, COST, polls),
                             (r["start"], PART_RULE, SAVED, avoided)]
    d["change_usd"] = (d["relay_1h_usd"] - d["relay_read_usd"] - d["notification_usd"]
                       - d["tool_wait_usd"] + d["poll_usd"])
    return d


def poll_chains(reqs):
    """The runs of consecutive requests that each made a wait in the waiting rule's form, as
    (first, last) index pairs into reqs, a run of one included."""
    chains, i = [], 0
    while i < len(reqs):
        if not reqs[i].get("poll"):
            i += 1
            continue
        j = i
        while j + 1 < len(reqs) and reqs[j + 1].get("poll"):
            j += 1
        chains.append((i, j))
        i = j + 1
    return chains


def chain_past_lifetime(reqs, i, j, ttl5_s=FIVE_MINUTES_S):
    """For a poll chain reqs[i..j], the request after it when the chain kept a wait past the
    5-minute lifetime warm: it started more than ttl5_s after the first poll's request began,
    read its cache and was not itself a rewrite. None otherwise."""
    nxt = reqs[j + 1] if j + 1 < len(reqs) else None
    if (nxt and nxt["start"] and reqs[i]["start"] and not nxt["rewrite"] and nxt["read"] > 0
            and (nxt["start"] - reqs[i]["start"]).total_seconds() > ttl5_s):
        return nxt
    return None


def long_waits(reqs, ttl5_s=FIVE_MINUTES_S):
    """The waits past the 5-minute lifetime, as two lists of request starts: kept warm by a
    chain of two or more polls (dated by the request after the chain), and gone cold (a rewrite
    after a tool wait or a notification, which polls would have kept warm)."""
    warm = [nxt["start"] for i, j in poll_chains(reqs) if j > i
            for nxt in [chain_past_lifetime(reqs, i, j, ttl5_s)] if nxt]
    cold = [r["start"] for r in reqs if r["rewrite"] and r["cause"] in POLLED_CAUSES]
    return warm, cold


def without_embers(reqs, prices, is_relay, lifetimes_s=(FIVE_MINUTES_S, ONE_HOUR_S),
                   rule=False):
    """What a part that ran with Embers would have cost without it, as a change in USD.

    - The relay (is_relay): its 1-hour writes are priced at the 5-minute write (the premium is
      the relay's cost), and each of its requests that started between the two lifetimes after
      the previous request's start, and read its cache, would have found a 5-minute cache gone:
      the prefix it read is priced as a 5-minute write instead of a read (the relay's saving).
    - An agent that ran with the waiting rule (rule): each run of two or more requests that
      each made a poll folds into one long wait. The first poll's request stays, as the one
      blocking call; the polls after it never happen, so their prompt and output are the rule's
      cost. The request after the run would have come at the same time, and finds the 5-minute
      cache gone when it started more than the shorter lifetime after the first poll's request
      started: what it read is priced as a 5-minute write instead (the rule's saving).
    - Anything else is left as it ran.
    """
    d = {"relay": bool(is_relay), "relay_1h_usd": 0.0, "requests_cold": 0, "cold_usd": 0.0,
         "rule": bool(rule and not is_relay), "chains": 0, "polls_removed": 0,
         "polls_removed_usd": 0.0, "chains_cold": 0, "chains_cold_usd": 0.0, "entries": [],
         # the relay's savings on work sent back (a resume), which the projection may scale
         "resume_saved": []}
    for r in reqs if is_relay else []:
        p = prices.rates(r["model"])
        premium = p["usd"] * (p["w1"] - p["w5"]) * r["write_1h"]
        d["relay_1h_usd"] += premium
        d["entries"].append((r["start"], PART_RELAY, COST, premium))
        if (r["gap_s"] is not None and lifetimes_s[0] < r["gap_s"] < lifetimes_s[1]
                and not r["rewrite"] and r["read"] > 0):
            cold = p["usd"] * (p["w5"] - p["r"]) * r["read"]
            d["requests_cold"] += 1
            d["cold_usd"] += cold
            d["entries"].append((r["start"], PART_RELAY, SAVED, cold))
            if r["cause"] == RESUME:
                d["resume_saved"].append((r["start"], cold))
    for i, j in poll_chains(reqs) if d["rule"] else []:
        if j == i:
            continue  # one poll: the job ended within one wait, as it would have without the rule
        d["chains"] += 1
        for r in reqs[i + 1:j + 1]:
            usd = prices.input_cost(r) + prices.output_cost(r)
            d["polls_removed"] += 1
            d["polls_removed_usd"] += usd
            d["entries"].append((r["start"], PART_RULE, COST, usd))
        nxt = chain_past_lifetime(reqs, i, j, lifetimes_s[0])
        if nxt:
            p = prices.rates(nxt["model"])
            cold = p["usd"] * (p["w5"] - p["r"]) * nxt["read"]
            d["chains_cold"] += 1
            d["chains_cold_usd"] += cold
            d["entries"].append((nxt["start"], PART_RULE, SAVED, cold))
    d["change_usd"] = (d["cold_usd"] - d["relay_1h_usd"]
                       + d["chains_cold_usd"] - d["polls_removed_usd"])
    return d


WEEK_S = 7 * 86_400


def _parts_of(entries):
    """Per part, and in each total, what it cost, what it saved and the net (saved less
    cost)."""
    out = {part: {"cost_usd": 0.0, "saved_usd": 0.0} for part in ALL_PARTS + tuple(TOTALS)}
    for _, part, kind, usd in entries:
        out[part][f"{kind}_usd"] += usd
        for total, parts in TOTALS.items():
            if part in parts:
                out[total][f"{kind}_usd"] += usd
    for v in out.values():
        v["net_usd"] = v["saved_usd"] - v["cost_usd"]
    return out


def week_bounds(times, since=None, until=None):
    """The window cut into weeks of 7 days from since (from the first request's day when since
    is open), the last one cut at until (or after the last request), as (from, to) pairs."""
    times = [t for t in times if t is not None]
    if not times:
        return []
    start = since or min(times).replace(hour=0, minute=0, second=0, microsecond=0)
    end = until or max(times)
    count = max(1, math.ceil((end - start).total_seconds() / WEEK_S))
    bounds = []
    for k in range(count):
        a = start + timedelta(seconds=k * WEEK_S)
        b = a + timedelta(seconds=WEEK_S)
        bounds.append((a, min(b, until) if until else b))
    return bounds


def week_of(bounds, at):
    """The index of the week a time falls in; a time past the last week counts in it."""
    if at is None or not bounds:
        return None
    k = int((at - bounds[0][0]).total_seconds() // WEEK_S)
    return min(max(k, 0), len(bounds) - 1)


def weeks_of(ledger, bounds):
    """Per week and per group (off, on): the prompt cost measured, and each part's and each
    total's net."""
    weeks = [{"off": {"measured_usd": 0.0, "entries": []},
              "on": {"measured_usd": 0.0, "entries": []}} for _ in bounds]
    for group, kind, at, value in ledger:
        k = week_of(bounds, at)
        if k is None:
            continue
        w = weeks[k][group]
        if kind == "measured":
            w["measured_usd"] += value
        else:
            w["entries"].append(value)
    out = []
    for (a, b), w in zip(bounds, weeks):
        row = {"since": a.isoformat(), "until": b.isoformat()}
        for group in ("off", "on"):
            parts = _parts_of(w[group]["entries"])
            row[group] = {"measured_usd": w[group]["measured_usd"],
                          **{part: parts[part]["net_usd"] for part in ALL_PARTS + tuple(TOTALS)}}
        out.append(row)
    return out


# --- the projected parts -------------------------------------------------------------------------
#
# A late return is work sent back to a subagent after its 5-minute cache had lapsed: a request
# caused by a resume (the manager's message came last) more than the 5-minute lifetime after the
# previous request's start. Without Embers, the main session sends work back to ordinary agents
# and resumes them cold. With Embers it sends work it plans to return to a relay, which finds its
# cache warm under the hour, and starts a fresh agent rather than resume a cold one over the
# guide's threshold X. The projections price that shift from rates measured in a reference
# period, applied to each week's subagents (docs/math.md, section 4).

def late_returns(reqs, ttl5_s=FIVE_MINUTES_S):
    """The requests on which work came back after the 5-minute cache had lapsed."""
    return [r for r in reqs if r.get("cause") == RESUME and r.get("gap_s") is not None
            and r["gap_s"] > ttl5_s]


def return_values(r, prices, cfg):
    """What a late return of context C (the prefix the previous request left) is worth, in USD
    at its own model: excess, its cold first request over a warm one, (w5 - r) C; resume, a cold
    resume with its k follow-up turns, (w5 + k r) C; fresh, a fresh agent in its place,
    (w5 + k r)(S + F) + D (w5 + o h + k r), with D the lost work at which the guide's threshold
    X makes the two equal (docs/math.md, section 1)."""
    p = prices.rates(r["model"])
    a = cfg["agent"]
    S, F, k, h = (a["baseline_tokens"], a["brief_files_tokens"], a["follow_up_turns"],
                  a["output_per_context_token"])
    g = thresholds.redo_factor(p["w5"], p["r"], p["o"], h, k)
    D = thresholds.implied_lost(cfg["rule"]["resume_cold_below_tokens"], S, F, g)
    C = r.get("prev_cached", 0)
    return {"C": C, "excess": p["usd"] * (p["w5"] - p["r"]) * C,
            "resume": p["usd"] * (p["w5"] + k * p["r"]) * C,
            "fresh": p["usd"] * ((p["w5"] + k * p["r"]) * (S + F)
                                 + D * (p["w5"] + p["o"] * h + k * p["r"]))}


def _is_one_hour_own(agent, relay_type):
    """An agent of one's own on a 1-hour cache: Embers changes nothing for it."""
    return agent["type"] != relay_type and any(r["write_1h"] > 0 for r in agent["requests"])


def reference_rates(agents, prices, cfg, period, relay_type=RELAY):
    """The rates a projection rests on, measured over the subagents with requests in a period
    (from, to), either end open: per subagent, the late returns, those over the guide's
    threshold X, those to a relay under the hour and those to an ordinary agent; the relay's
    1-hour premium; and the share of the waits past the 5-minute lifetime that a poll chain
    kept warm, over the agents with the waiting rule when the period has any, else over all."""
    a, b = period
    ttl5, ttl1 = cfg["ttl"]["five_minutes_s"], cfg["ttl"]["one_hour_s"]
    X = cfg["rule"]["resume_cold_below_tokens"]
    out = {"since": a.isoformat() if a else None, "until": b.isoformat() if b else None,
           "first": None, "last": None, "agents": 0, "relays": 0, "relay_1h_usd": 0.0,
           "returns": 0, "returns_over": 0, "relay_returns": 0, "relay_returns_warm": 0,
           "ordinary_returns": 0, "ordinary_returns_over": 0, "return_tokens": 0,
           "resume_over_usd": 0.0, "fresh_over_usd": 0.0,
           "rule_agents": 0, "waits_polled": 0, "waits_cold": 0,
           "rule_waits_polled": 0, "rule_waits_cold": 0}
    times = []
    for agent in agents:
        reqs = [r for r in agent["requests"] if in_window(r["start"], a, b)]
        if not reqs or _is_one_hour_own(agent, relay_type):
            continue
        is_relay = agent["type"] == relay_type
        out["agents"] += 1
        times += [reqs[0]["start"], reqs[-1]["start"]]
        if is_relay:
            out["relays"] += 1
            for r in reqs:
                p = prices.rates(r["model"])
                out["relay_1h_usd"] += p["usd"] * (p["w1"] - p["w5"]) * r["write_1h"]
        for r in late_returns(reqs, ttl5):
            v = return_values(r, prices, cfg)
            over = v["C"] > X
            out["returns"] += 1
            out["return_tokens"] += v["C"]
            if is_relay:
                out["relay_returns"] += 1
                out["relay_returns_warm"] += r["gap_s"] < ttl1
            else:
                out["ordinary_returns"] += 1
                out["ordinary_returns_over"] += over
            if over:
                out["returns_over"] += 1
                out["resume_over_usd"] += v["resume"]
                out["fresh_over_usd"] += v["fresh"]
        if not is_relay:
            warm, cold = long_waits(reqs, ttl5)
            out["waits_polled"] += len(warm)
            out["waits_cold"] += len(cold)
            if agent["embers_rule"]:
                out["rule_agents"] += 1
                out["rule_waits_polled"] += len(warm)
                out["rule_waits_cold"] += len(cold)
    if times:
        out["first"], out["last"] = min(times).isoformat(), max(times).isoformat()
    n = out["agents"]
    per = lambda x: x / n if n else 0.0  # noqa: E731
    out["returns_per_agent"] = per(out["returns"])
    out["returns_over_per_agent"] = per(out["returns_over"])
    out["relay_warm_per_agent"] = per(out["relay_returns_warm"])
    out["ordinary_over_per_agent"] = per(out["ordinary_returns_over"])
    out["relay_1h_usd_per_agent"] = per(out["relay_1h_usd"])
    out["return_mean_tokens"] = out["return_tokens"] / out["returns"] if out["returns"] else 0
    k = out["returns_over"]
    out["resume_over_mean_usd"] = out["resume_over_usd"] / k if k else 0.0
    out["fresh_over_mean_usd"] = out["fresh_over_usd"] / k if k else 0.0
    # the share of waits past 5 minutes that a poll chain kept warm: in the agents without the
    # rule (what agents did on their own), and in those with it
    own_polled = out["waits_polled"] - out["rule_waits_polled"]
    own_cold = out["waits_cold"] - out["rule_waits_cold"]
    out["own_waits"] = own_polled + own_cold
    out["own_polled_share"] = own_polled / out["own_waits"] if out["own_waits"] else None
    out["rule_waits"] = out["rule_waits_polled"] + out["rule_waits_cold"]
    out["rule_polled_share"] = (out["rule_waits_polled"] / out["rule_waits"]
                                if out["rule_waits"] else None)
    return out


def default_references(agents, relay_type=RELAY, ranges=None):
    """The reference periods when none are given: before Embers, up to the first request that
    ran with Embers (a subagent with the waiting rule, or the relay); with Embers, from there
    on. With --embers-on, the earliest start of a range splits them, and an open start leaves
    no period before."""
    if ranges is not None:
        starts = [a for a, _ in ranges]
        if any(a is None for a in starts):
            return {"before": None, "with": (None, None)}
        t_on = min(starts)
    else:
        on = [r["start"] for ag in agents if ag["embers_rule"] or ag["type"] == relay_type
              for r in ag["requests"] if r["start"]]
        if not on:
            return {"before": (None, None), "with": None}
        t_on = min(on)
    return {"before": (None, t_on), "with": (t_on, None)}


def _week_facts():
    return {"agents": set(), "late": [], "polled": 0, "cold": 0}


def project_on(week, entries, resume_saved, ref):
    """The projected entries of one week of the on column, priced from a period before Embers:
    without Embers, the week's subagents would have been sent work back late at the reference
    rate, each return a cold resume.

    - relay: its measured cost and savings, but credited only with the late returns the rate
      predicts: kappa = (expected less the returns to ordinary agents) / the relay's returns.
    - waiting rule: its measured cost and savings, less the share the agents would have polled
      anyway: of the week's waits past 5 minutes, the reference period polled polled_share.
    - guide: the returns over X the rate predicts, less those that still happened (to a relay
      or an ordinary agent), went to fresh agents instead; each saves a cold resume with its
      follow-up turns and costs a fresh agent, at the reference period's means.
    """
    a = week["since"]
    out = []
    late = week["late"]
    n_agents = len(week["agents"])
    relay_late = [x for x in late if x["relay"]]
    ordinary_late = [x for x in late if not x["relay"]]
    expected = ref["returns_per_agent"] * n_agents if ref else None
    kappa = 1.0
    if ref and relay_late:
        kappa = min(1.0, max(0.0, expected - len(ordinary_late)) / len(relay_late))
    u = 1.0
    if ref and ref["own_polled_share"] is not None:
        share = ref["own_polled_share"]
        polled, cold = week["polled"], week["cold"]
        u = max(0.0, polled - share * (polled + cold)) / polled if polled else 1.0 - share
    for at, part, kind, usd in entries:
        if part == PART_RELAY:
            out.append((at, PART_RELAY + PROJECTED, kind, usd))
        elif part == PART_RULE:
            out.append((at, PART_RULE + PROJECTED, kind, u * usd))
    out += [(at, PART_RELAY + PROJECTED, SAVED, -(1.0 - kappa) * usd) for at, usd in resume_saved]
    fresh, over, expected_over = 0.0, sum(x["over"] for x in late), None
    if ref:
        expected_over = ref["returns_over_per_agent"] * n_agents
        fresh = max(0.0, expected_over - over)
        out += [(a, PART_GUIDE + PROJECTED, SAVED, fresh * ref["resume_over_mean_usd"]),
                (a, PART_GUIDE + PROJECTED, COST, fresh * ref["fresh_over_mean_usd"])]
    return out, {"agents": n_agents, "expected": expected, "relay_returns": len(relay_late),
                 "ordinary_returns": len(ordinary_late), "relay_credit": kappa,
                 "polled": week["polled"], "cold": week["cold"], "rule_credit": u,
                 "expected_over": expected_over, "seen_over": over, "fresh": fresh}


def project_off(week, entries, ref):
    """The projected entries of one week of the off column, priced from a period with Embers:
    the week's late returns, as they happened, met the main session's behaviour with Embers.

    - relay: the reference period's relay premium per subagent, for each of the week's
      subagents; it catches as many of the week's late returns under the hour as the reference
      period's relays did per subagent, each read instead of written again.
    - waiting rule: the hindsight's polls and rewrites avoided, for the share of the week's cold
      waits that the rule's agents would have polled: polled_share of all its waits past 5
      minutes, less those the agents polled on their own.
    - guide: of the week's returns over X, those not caught by a relay and not left cold at the
      reference period's rate went to a fresh agent, each saving a cold resume with its
      follow-up turns and costing a fresh agent, at the week's own values.
    """
    a = week["since"]
    out = []
    late = week["late"]
    n_agents = len(week["agents"])
    if not ref:
        out = [(at, part + PROJECTED, kind, usd) for at, part, kind, usd in entries
               if part in (PART_RELAY, PART_RULE)]
        return out, {"agents": n_agents}
    under = [x for x in late if x["under_hour"]]
    caught = min(len(under), ref["relay_warm_per_agent"] * n_agents)
    mean_excess = sum(x["excess"] for x in under) / len(under) if under else 0.0
    out += [(a, PART_RELAY + PROJECTED, COST, ref["relay_1h_usd_per_agent"] * n_agents),
            (a, PART_RELAY + PROJECTED, SAVED, caught * mean_excess)]
    over = [x for x in late if x["over"]]
    caught_over = caught * sum(x["over"] for x in under) / len(under) if under else 0.0
    fresh = max(0.0, len(over) - caught_over - ref["ordinary_over_per_agent"] * n_agents)
    if over:
        out += [(a, PART_GUIDE + PROJECTED, SAVED,
                 fresh * sum(x["resume"] for x in over) / len(over)),
                (a, PART_GUIDE + PROJECTED, COST,
                 fresh * sum(x["fresh"] for x in over) / len(over))]
    v = 0.0
    polled, cold = week["polled"], week["cold"]
    if cold and ref["rule_polled_share"] is not None:
        v = min(1.0, max(0.0, ref["rule_polled_share"] * (polled + cold) - polled) / cold)
    out += [(at, PART_RULE + PROJECTED, kind, v * usd)
            for at, part, kind, usd in entries if part == PART_RULE]
    return out, {"agents": n_agents, "late_returns": len(late), "under_hour": len(under),
                 "over": len(over), "relay_caught": caught, "fresh": fresh,
                 "polled": polled, "cold": cold, "rule_credit": v}


# --- Embers' own costs ---------------------------------------------------------------------------

def own_text_costs(reqs, prices, chars_per_token, added=(), inherited=()):
    """Embers' own text carried in a transcript's requests, priced request by request, as a
    list per request of (kind, usd). A copy enters with the request it arrived before, which
    writes it with its new tail; every later request reads it when it read past the copy's
    place (what the request it came with had read), or writes it again when its cache was gone.
    A compaction drops every copy. A request that wrote nothing and did not read past a copy
    pays it as uncached input. `added` gives copies the transcript lacks, as (index of the
    request they come before, kind, characters); `inherited` copies that sit at the start of
    the context from the first request on, as (kind, characters), such as a fork's from its
    parent session."""
    extra = {}
    for i, kind, chars in added:
        extra.setdefault(i, []).append((kind, chars))
    copies = [(kind, chars / chars_per_token, 0) for kind, chars in inherited]
    out = []
    for i, r in enumerate(reqs):
        if r.get("compacted"):
            copies = []
        p = prices.rates(r["model"])
        w = written(r)
        write = (p["w5"] * r["write_5m"] + p["w1"] * r["write_1h"]) / w if w else 1.0
        costs = []
        for kind, tokens, place in copies:
            price = p["r"] if r["read"] >= place + tokens else write
            costs.append((kind, p["usd"] * price * tokens))
        for kind, chars in list(r.get("own", ())) + extra.get(i, []):
            tokens = chars / chars_per_token
            costs.append((kind, p["usd"] * write * tokens))
            copies.append((kind, tokens, r["read"]))
        out.append(costs)
    return out


def own_texts_of(root=None, relay_type=RELAY):
    """The characters of Embers' own texts as the current version injects them: the guide and
    the waiting rule from hooks/rules.py, and the relay's line in the list of agent types, from
    agents/relay.md. Used where a transcript ran without Embers."""
    root = Path(root) if root else Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root / "hooks"))
    import rules  # noqa: E402
    numbers = rules.numbers(root)[0]
    text = (root / "agents" / "relay.md").read_text(encoding="utf-8")
    m = re.search(r'^description:\s*"?(.*?)"?\s*$', text, re.M)
    line = f"- {relay_type}: {m.group(1) if m else ''} (Tools: All tools)"
    return {OWN_GUIDE: len(rules.manager_guide(numbers)),
            OWN_RULE: len(rules.waiting_rule(numbers)), OWN_LISTING: len(line) + 1}


def added_own_texts(agent, texts, main, one_hour=False, relay_type=RELAY):
    """The copies of Embers' own text a transcript would have carried with Embers, where it
    carries none of that kind: in a main session the guide and the relay's line, at its first
    request and after each compaction; in a subagent the waiting rule at its first request
    (not in the relay or a 1-hour agent), and the relay's line where it was given a list of
    agent types."""
    reqs = agent["requests"]
    if not reqs:
        return []
    have = {k for r in reqs for k, _ in r.get("own", ())}
    starts = [0] + [i for i, r in enumerate(reqs) if i and r.get("compacted")]
    out = []
    if main:
        for kind in (OWN_GUIDE, OWN_LISTING):
            if kind not in have:
                out += [(i, kind, texts[kind]) for i in starts]
        return out
    if OWN_RULE not in have and not one_hour and agent["type"] != relay_type:
        out.append((0, OWN_RULE, texts[OWN_RULE]))
    if OWN_LISTING not in have and agent.get("listing"):
        out.append((0, OWN_LISTING, texts[OWN_LISTING]))
    return out


def savings(agents, prices, cfg, since=None, until=None, relay_type=RELAY, ranges=None,
            sessions=(), references=None, texts=None):
    """The --savings table: per group (off, on) its subagents and requests, its prompt cost
    measured and computed, what Embers saved, the parts of the computed change, the same per
    part of Embers (the relay, the waiting rule, the guide) as cost, saving and net, measured
    and projected, Embers' own costs, and per week.

    sessions are the main sessions' transcripts, read for Embers' own costs; references the
    periods the projections take their rates from ({"before": (from, to), "with": (from, to)},
    either None; default_references() when left out); texts the characters of Embers' own
    texts where a transcript ran without Embers (own_texts_of() when left out).

    The measured rows replay the requests; the projected rows price the main session's
    behaviour from the reference rates, and the projected total adds Embers' own costs. What
    neither can see pulls both ways, so no figure is a bound."""
    lifetimes = (cfg["ttl"]["five_minutes_s"], cfg["ttl"]["one_hour_s"])
    references = references or default_references(agents, relay_type, ranges)
    texts = texts or own_texts_of(relay_type=relay_type)
    cpt = cfg["text"]["chars_per_token"]
    X = cfg["rule"]["resume_cold_below_tokens"]
    refs = {key: reference_rates(agents, prices, cfg, period, relay_type) if period else None
            for key, period in (("before", references.get("before")),
                                ("with", references.get("with")))}
    groups = {
        "off": {"agents": 0, "requests": 0, "measured_usd": 0.0, "change_usd": 0.0,
                "one_hour_agents": 0,
                "would_be_relays": 0, "relay_1h_usd": 0.0, "relay_rewrites_read": 0,
                "relay_read_usd": 0.0, "notifications_polled": 0, "tool_waits_polled": 0,
                "polls": 0, "notification_usd": 0.0, "tool_wait_usd": 0.0, "poll_usd": 0.0},
        "on": {"agents": 0, "requests": 0, "measured_usd": 0.0, "change_usd": 0.0,
               "with_rule": 0, "without_rule": 0, "relays": 0, "relay_1h_usd": 0.0,
               "requests_cold": 0, "cold_usd": 0.0, "chains": 0, "polls_removed": 0,
               "polls_removed_usd": 0.0, "chains_cold": 0, "chains_cold_usd": 0.0},
    }
    entries = {"off": [], "on": []}
    resume_saved = []  # the on column's relay savings on work sent back, (when, usd)
    facts = {"off": [], "on": []}  # (when, key, value) for the projections, by week
    ledger = []  # (group, "measured" or "part", when, usd or entry), for the weeks
    for agent in agents:
        is_relay = agent["type"] == relay_type
        # the hook decides per agent, at its start: one 1-hour write makes it a 1-hour agent
        one_hour = any(r["write_1h"] > 0 for r in agent["requests"])
        for on, reqs in embers_parts(agent, since, until, relay_type, ranges):
            group = "on" if on else "off"
            g = groups[group]
            g["agents"] += 1
            g["requests"] += len(reqs)
            for r in reqs:
                usd = prices.input_cost(r)
                g["measured_usd"] += usd
                ledger.append((group, "measured", r["start"], usd))
            if on:
                d = without_embers(reqs, prices, is_relay, lifetimes, agent["embers_rule"])
                g["with_rule"] += agent["embers_rule"] and not is_relay
                # on by date alone: neither the relay nor marked by the rule
                g["without_rule"] += not (is_relay or agent["embers_rule"])
                g["relays"] += d["relay"]
                resume_saved += d["resume_saved"]
                polls = d["rule"]
            else:
                d = with_embers(reqs, prices, lifetimes[1], cfg["ttl"]["chunk_s"], cfg["poll"],
                                one_hour)
                g["would_be_relays"] += d["relay"]
                g["one_hour_agents"] += d["one_hour"]
                polls = not (d["relay"] or one_hour)
            entries[group] += d["entries"]
            ledger += [(group, "part", e[0], e) for e in d["entries"]]
            for key, value in d.items():
                if key not in ("relay", "one_hour", "rule", "entries", "resume_saved"):
                    g[key] += value
            # what the projections count: the subagents (an own 1-hour agent left out), their
            # late returns, and their waits past 5 minutes, kept warm or gone cold
            if one_hour and not is_relay:
                continue
            facts[group] += [(r["start"], "agent", agent["path"]) for r in reqs]
            for r in late_returns(reqs, lifetimes[0]):
                v = return_values(r, prices, cfg)
                facts[group].append((r["start"], "late", {
                    "relay": is_relay, "over": v["C"] > X, "under_hour": r["gap_s"] < lifetimes[1],
                    **v}))
            if polls:
                warm, cold = long_waits(reqs, lifetimes[0])
                facts[group] += [(t, "polled", 1) for t in warm] + [(t, "cold", 1) for t in cold]

    # Embers' own text: as carried where Embers was on, as it would have been where it was off
    own = {group: {"usd": {k: 0.0 for k in OWN_KINDS}, "sessions": 0, "subagents": 0}
           for group in ("off", "on")}
    guided = {Path(s["path"]).with_suffix(""): s["guide"] for s in sessions}
    for agent, main in [(a, False) for a in agents] + [(s, True) for s in sessions]:
        one_hour = _is_one_hour_own(agent, relay_type)
        # a fork starts from its parent session's context, Embers' text included; its
        # transcript does not record it (<session>/subagents/agent-*.jsonl)
        fork = not main and agent["type"] == FORK
        parent_guided = guided.get(Path(agent["path"]).parent.parent, False)
        if main:
            parts = [(agent["guide"], [r for r in agent["requests"]
                                       if in_window(r["start"], since, until)])]
            if ranges is not None:
                parts = embers_parts(agent, since, until, relay_type, ranges)
        else:
            parts = embers_parts(agent, since, until, relay_type, ranges)
        if not any(reqs for _, reqs in parts):
            continue
        inherited = [(k, texts[k]) for k in (OWN_GUIDE, OWN_LISTING)] if fork else []
        actual = own_text_costs(agent["requests"], prices, cpt,
                                inherited=inherited if parent_guided else ())
        added = own_text_costs(agent["requests"], prices, cpt,
                               added_own_texts(agent, texts, main, one_hour or fork, relay_type),
                               inherited)
        index = {id(r): i for i, r in enumerate(agent["requests"])}
        for on, reqs in parts:
            if not reqs:
                continue
            group = "on" if on else "off"
            own[group]["sessions" if main else "subagents"] += 1
            for r in reqs:
                for kind, usd in (actual if on else added)[index[id(r)]]:
                    own[group]["usd"][kind] += usd
                    e = (r["start"], PART_OWN, COST, usd)
                    entries[group].append(e)
                    ledger.append((group, "part", r["start"], e))

    # the projections, week by week
    bounds = week_bounds([t for _, _, t, _ in ledger], since, until)
    projections = {"off": [], "on": []}
    for group in ("off", "on"):
        weeks = [dict(_week_facts(), since=a, until=b) for a, b in bounds]
        for at, key, value in facts[group]:
            k = week_of(bounds, at)
            if k is None:
                continue
            if key == "agent":
                weeks[k]["agents"].add(value)
            elif key == "late":
                weeks[k]["late"].append(value)
            else:
                weeks[k][key] += value
        # the measured relay and rule entries the projections start from, by week
        by_week = [[] for _ in bounds]
        for e in entries[group]:
            if e[1] in PARTS and week_of(bounds, e[0]) is not None:
                by_week[week_of(bounds, e[0])].append(e)
        saved_by_week = [[] for _ in bounds]
        for x in resume_saved if group == "on" else []:
            if week_of(bounds, x[0]) is not None:
                saved_by_week[week_of(bounds, x[0])].append(x)
        for k, week in enumerate(weeks):
            if group == "on":
                new, note = project_on(week, by_week[k], saved_by_week[k], refs["before"])
            else:
                new, note = project_off(week, by_week[k], refs["with"])
            projections[group].append(note)
            for e in new:
                entries[group].append(e)
                ledger.append((group, "part", e[0], e))

    off, on = groups["off"], groups["on"]
    off["without_usd"] = off["measured_usd"]
    off["with_usd"] = off["measured_usd"] + off["change_usd"]
    on["with_usd"] = on["measured_usd"]
    on["without_usd"] = on["measured_usd"] + on["change_usd"]
    for group, g in groups.items():
        g["saved_usd"] = g["without_usd"] - g["with_usd"]
        g["saved_share"] = g["saved_usd"] / g["without_usd"] if g["without_usd"] else None
        g["parts"] = _parts_of(entries[group])
        g["own"] = own[group]
        notes = projections[group]
        g["projection"] = {
            "rates": refs["before" if group == "on" else "with"],
            "weeks": [{key: value for key, value in n.items()} for n in notes],
            "fresh": sum(n.get("fresh", 0.0) for n in notes),
            "late_returns": sum(1 for f in facts[group] if f[1] == "late"),
        }
    return {
        "since": since.isoformat() if since else None,
        "until": until.isoformat() if until else None,
        "detection": "dates" if ranges is not None else "transcript",
        "embers_on": [[a.isoformat() if a else None, b.isoformat() if b else None]
                      for a, b in ranges or []],
        "relay_type": relay_type,
        "chars_per_token": cpt,
        "resume_cold_below": X,
        "off": off, "on": on,
        "weeks": weeks_of(ledger, bounds),
    }


# --- printing ------------------------------------------------------------------------------------

def _minutes(seconds):
    return "-" if seconds is None else f"{seconds / 60:,.1f} min"


def _share(x):
    return "-" if x is None else f"{x:.1%}"


ROWS = [
    ("subagents seen", lambda s: f"{s['agents']:,}"),
    ("requests", lambda s: f"{s['requests']:,}"),
    ("cold rewrites", lambda s: f"{s['rewrites']:,}"),
    ("  after a tool wait", lambda s: f"{s['by_cause'][TOOL_WAIT]:,}"),
    ("  on a resume", lambda s: f"{s['by_cause'][RESUME]:,}"),
    ("  on a system notification", lambda s: f"{s['by_cause'][NOTIFICATION]:,}"),
    ("  after a long request", lambda s: f"{s['by_cause'][LONG_REQUEST]:,}"),
    ("  other or unknown", lambda s: f"{s['by_cause'][OTHER]:,}"),
    ("  gap under 5 minutes", lambda s: f"{s['under_5_minutes']:,}"),
    ("gap before a rewrite, min", lambda s: _minutes(s["gap_min_s"])),
    ("gap before a rewrite, median", lambda s: _minutes(s["gap_median_s"])),
    ("gap before a rewrite, max", lambda s: _minutes(s["gap_max_s"])),
    ("tokens rewritten", lambda s: f"{s['rewrite_tokens']:,}"),
    ("rewrites at list price", lambda s: f"${s['rewrite_usd']:,.2f}"),
    ("  avoidable had each been warm", lambda s: f"${s['avoidable_usd']:,.2f}"),
    ("large writes, not cold", lambda s: f"{s['large_writes_not_cold']:,}"),
    ("cache writes, all requests", lambda s: f"{s['write_tokens']:,}"),
    ("  of which 1-hour", lambda s: f"{s['write_1h_tokens']:,}"),
    ("cache reads, all requests", lambda s: f"{s['read_tokens']:,}"),
    ("prompt cost, all requests", lambda s: f"${s['input_usd']:,.2f}"),
    ("output cost, all requests", lambda s: f"${s['output_usd']:,.2f}"),
    ("rewrites, share of writes", lambda s: _share(s["rewrite_share_of_writes"])),
    ("rewrites, share of prompt cost", lambda s: _share(s["rewrite_share_of_input_usd"])),
    ("relay agents", lambda s: f"{s['relay_agents']:,}"),
    ("  relay requests", lambda s: f"{s['relay_requests']:,}"),
    ("  writing to the cache", lambda s: f"{s['relay_requests_writing']:,}"),
    ("  writing to the 1-hour cache", lambda s: f"{s['relay_requests_writing_1h']:,}"),
    ("  relay rewrites", lambda s: f"{s['relay_rewrites']:,}"),
    ("subagents writing 1-hour", lambda s: f"{s['agents_writing_1h']:,}"),
    ("subagents of unknown type", lambda s: f"{s['agents_untyped']:,}"),
]


def window_label(s):
    since = s["since"][:10] if s["since"] else "start"
    until = s["until"][:10] if s["until"] else "now"
    return f"{since} .. {until}"


def render(windows, min_write, breakeven, unknown_models, listing=False, detail=False,
           unreadable=0):
    out = [f"cold rewrite: a later request writing >= {min_write:,} tokens and reading >= "
           f"{min_write:,} fewer than the previous request had cached"]
    labels = [window_label(s) for s in windows]
    width = max(len(name) for name, _ in ROWS)
    cols = [max(len(label), 14) for label in labels]
    out.append(f"{'':<{width}}  " + "  ".join(f"{l:>{c}}" for l, c in zip(labels, cols)))
    for name, cell in ROWS:
        out.append(f"{name:<{width}}  " + "  ".join(f"{cell(s):>{c}}" for s, c in zip(windows, cols)))
    out.append(f"(a 1-hour cache breaks even when rewrites are {breakeven:.1%} of writes; "
               "until is exclusive; times are UTC)")
    if unknown_models:
        out.append("priced at the default model, not in the price file: "
                   + ", ".join(sorted(unknown_models)))
    if unreadable:
        out.append(f"{unreadable:,} transcript{'s' if unreadable != 1 else ''} could not be "
                   "read, and nothing in them is counted")
    if listing or detail:
        for s in windows:
            out.append("")
            out.append(f"rewrites, {window_label(s)}:")
            for r in s["rewrite_list"]:
                out.append(f"  {r['start'][:19]}  agent {r['agent'][:12]:<12}  "
                           f"{(r['agent_type'] or '?'):<18}  {r['model']:<18}  "
                           f"{r['tokens']:>9,}  gap {_minutes(r['gap_s']):>10}  "
                           f"idle {_minutes(r['idle_s']):>10}  {r['cause']}")
                if detail:
                    out.extend("      " + line for line in detail_lines(r))
    return "\n".join(out)


def _usd(x):
    return f"${x:,.2f}"


def _saved(g):
    share = "-" if g["saved_share"] is None else f"{g['saved_share']:.1%}"
    return f"{_usd(g['saved_usd'])} {share}"


def _n(count, noun):
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


def _net(x):
    return f"{'+' if x >= 0.005 else '-' if x <= -0.005 else ''}${abs(x):,.2f}"


# The rows of a part table, in order: (label, key in parts). A projected row sits under its part.
PART_ROWS = [(PART_RELAY, PART_RELAY), ("  projected", PART_RELAY + PROJECTED),
             (PART_RULE, PART_RULE), ("  projected", PART_RULE + PROJECTED),
             (PART_GUIDE, PART_GUIDE), ("  projected", PART_GUIDE + PROJECTED),
             (PART_OWN, PART_OWN),
             ("total, measured", TOTAL), ("total, projected", TOTAL_PROJECTED)]


def _parts_table(parts, notes):
    """One row per part of Embers, measured and projected, then the own costs and the two
    totals: cost, saving, net, and a note."""
    rows = [("part", "cost", "saved", "net", "")]
    for label, key in PART_ROWS:
        p = parts[key]
        rows.append((label, _usd(p["cost_usd"]), _usd(p["saved_usd"]), _net(p["net_usd"]),
                     notes.get(key, "")))
    w = [max(len(r[i]) for r in rows) for i in range(4)]
    return [f"  {a:<{w[0]}}  {b:>{w[1]}}  {c:>{w[2]}}  {d:>{w[3]}}  {e}".rstrip()
            for a, b, c, d, e in rows]


WEEK_COLUMNS = [("relay", PART_RELAY), ("rule", PART_RULE), ("guide", PART_GUIDE),
                ("total", TOTAL), ("relay", PART_RELAY + PROJECTED),
                ("rule", PART_RULE + PROJECTED), ("guide", PART_GUIDE + PROJECTED),
                ("own", PART_OWN), ("total", TOTAL_PROJECTED)]


def _weeks_table(weeks, group):
    """Per week, for one group: the prompt cost measured, each measured part's net and their
    total, then each projected part's net, the own costs and their total."""
    if not weeks:
        return ["  no requests in the window"]
    head = ("week", "cost") + tuple(label for label, _ in WEEK_COLUMNS)
    rows = [head]
    for wk in weeks:
        g = wk[group]
        rows.append((f"{wk['since'][:10]} .. {wk['until'][:10]}", _usd(g["measured_usd"]),
                     *(_net(g[key]) for _, key in WEEK_COLUMNS)))
    w = [max(len(r[i]) for r in rows) for i in range(len(head))]
    lines = ["  " + f"{r[0]:<{w[0]}}" + "".join(f"  {c:>{wi}}" for c, wi in zip(r[1:], w[1:]))
             for r in rows]
    # a line over the two groups of columns
    measured_at = 2 + w[0] + 2 + w[1] + 2
    projected_at = measured_at + sum(w[2:6]) + 2 * 4
    over = f"{'':<{measured_at}}measured"
    return [f"{over:<{projected_at}}projected, with own costs"] + lines


def _on_notes(on, X):
    """The notes beside the on column's part rows."""
    proj = on["projection"]
    weeks = proj["weeks"]
    notes = {
        PART_RELAY: f"{_n(on['relays'], 'relay')}: 1-hour writes against "
                    f"{_n(on['requests_cold'], 'request')} after a gap of 5 to 60 minutes",
        PART_RULE: f"{_n(on['with_rule'], 'subagent')} with the rule: "
                   f"{_n(on['chains'], 'poll chain')} folded, {_n(on['polls_removed'], 'poll')} "
                   f"gone, {_n(on['chains_cold'], 'wait')} past 5 minutes",
        PART_GUIDE: "not measurable: a resume that did not happen leaves nothing to price",
    }
    rates = proj["rates"]
    if not rates:
        notes[PART_RELAY + PROJECTED] = "no period before Embers to project from: as measured"
        notes[PART_RULE + PROJECTED] = "no period before Embers to project from: as measured"
        return notes
    returns = sum(w["relay_returns"] for w in weeks)
    credited = sum(w["relay_credit"] * w["relay_returns"] for w in weeks)
    expected = sum(w["expected"] for w in weeks)
    notes[PART_RELAY + PROJECTED] = (
        f"credited with {credited:,.1f} of its {_n(returns, 'late return')}, against "
        f"{expected:,.1f} expected at the rate before Embers")
    share = rates["own_polled_share"]
    notes[PART_RULE + PROJECTED] = (
        "as measured: no waits past 5 minutes before Embers" if share is None else
        f"less the polling agents did on their own: {share:.0%} of waits past 5 minutes "
        "before Embers")
    notes[PART_GUIDE + PROJECTED] = (
        f"{proj['fresh']:,.1f} fresh agents in place of cold resumes over {X:,} tokens: "
        f"{sum(w['expected_over'] for w in weeks):,.1f} expected, "
        f"{sum(w['seen_over'] for w in weeks):,} seen")
    return notes


def _off_notes(off, X):
    """The notes beside the off column's part rows."""
    proj = off["projection"]
    weeks = proj["weeks"]
    notes = {
        PART_RELAY: f"{_n(off['would_be_relays'], 'subagent')} sent work back: 1-hour writes "
                    f"against {_n(off['relay_rewrites_read'], 'rewrite')} under an hour",
        PART_RULE: f"{_n(off['tool_waits_polled'], 'tool wait')} and "
                   f"{_n(off['notifications_polled'], 'notification')} that went cold: "
                   f"{_n(off['polls'], 'poll')}",
        PART_GUIDE: "no fresh agent in hindsight: every return is kept",
    }
    rates = proj["rates"]
    if not rates:
        notes[PART_RELAY + PROJECTED] = "no period with Embers to project from: as measured"
        notes[PART_RULE + PROJECTED] = "no period with Embers to project from: as measured"
        return notes
    agents = sum(w["agents"] for w in weeks)
    under = sum(w["under_hour"] for w in weeks)
    notes[PART_RELAY + PROJECTED] = (
        f"the 1-hour premium per subagent with Embers, for {_n(agents, 'subagent')}; relays "
        f"catch {sum(w['relay_caught'] for w in weeks):,.1f} of "
        f"{_n(under, 'late return')} under the hour")
    share = rates["rule_polled_share"]
    cold = off["tool_waits_polled"] + off["notifications_polled"]
    notes[PART_RULE + PROJECTED] = (
        "none: no waits past 5 minutes with Embers" if share is None else
        f"the rule's agents polled {share:.0%} of waits past 5 minutes: "
        f"{sum(w['rule_credit'] * w['cold'] for w in weeks):,.1f} of the "
        f"{_n(cold, 'cold wait')} polled")
    notes[PART_GUIDE + PROJECTED] = (
        f"{proj['fresh']:,.1f} fresh agents in place of cold resumes over {X:,} tokens, of "
        f"{_n(sum(w['over'] for w in weeks), 'late return')} over it")
    return notes


def _own_note(own):
    usd = own["usd"]
    return (f"guide {_usd(usd[OWN_GUIDE])}, waiting rule {_usd(usd[OWN_RULE])}, relay line "
            f"{_usd(usd[OWN_LISTING])}; in {_n(own['sessions'], 'main session')} and "
            f"{_n(own['subagents'], 'subagent')}")


def _rates_lines(rates, group, X):
    """What a column's projection rests on: the reference period and its rates."""
    if not rates:
        return []
    when = f"{(rates['first'] or '-')[:16]} .. {(rates['last'] or '-')[:16]}".replace("T", " ")
    n = rates["agents"]
    waits, share = ((rates["own_waits"], rates["own_polled_share"]) if group == "on"
                    else (rates["rule_waits"], rates["rule_polled_share"]))
    share = "-" if share is None else f"{share:.0%}"
    if group == "on":
        return [
            f"  rates before Embers, {when}: {_n(n, 'subagent')};",
            f"    {_n(rates['returns'], 'late return')} ({rates['returns_per_agent']:.3f} a "
            f"subagent, mean context {rates['return_mean_tokens']:,.0f} tokens), "
            f"{rates['returns_over']:,} over {X:,} ({rates['returns_over_per_agent']:.3f});",
            f"    over {X:,}: a cold resume with its follow-up turns "
            f"{_usd(rates['resume_over_mean_usd'])}, a fresh agent "
            f"{_usd(rates['fresh_over_mean_usd'])} on average;",
            f"    {share} of {_n(waits, 'wait')} past 5 minutes kept warm by a poll chain, in "
            "agents without the rule"]
    return [
        f"  rates with Embers, {when}: {_n(n, 'subagent')}, {_n(rates['relays'], 'relay')};",
        f"    1-hour premium {_usd(rates['relay_1h_usd'])} ({rates['relay_1h_usd_per_agent']:.3f} "
        f"a subagent); {_n(rates['relay_returns_warm'], 'late return')} to a relay under the "
        f"hour ({rates['relay_warm_per_agent']:.3f} a subagent);",
        f"    {rates['ordinary_returns_over']:,} to an ordinary agent over {X:,} "
        f"({rates['ordinary_over_per_agent']:.3f} a subagent); {share} of "
        f"{_n(waits, 'wait')} past 5 minutes kept warm by a poll chain, in the rule's agents"]


def render_savings(s, unknown_models=(), unreadable=0):
    """The two-by-two table, what makes up each computed cell, and what the model cannot see."""
    off, on = s["off"], s["on"]
    since = s["since"][:16].replace("T00:00", "") if s["since"] else "start"
    until = s["until"][:16].replace("T00:00", "") if s["until"] else "now"
    if s["detection"] == "dates":
        ranges = ", ".join(f"{(a or 'start')[:16].replace('T00:00', '')} .. "
                           f"{(b or 'now')[:16].replace('T00:00', '')}" for a, b in s["embers_on"])
        how = f"requests that started in {ranges}"
    else:
        how = (f"subagents whose transcript holds Embers' waiting rule, or of type "
               f"{s['relay_type']}")
    rows = [
        ("subagent prompt cost", "Embers off", "Embers on"),
        ("subagents", f"{off['agents']:,}", f"{on['agents']:,}"),
        ("requests", f"{off['requests']:,}", f"{on['requests']:,}"),
        ("without Embers", f"{_usd(off['without_usd'])} measured",
         f"{_usd(on['without_usd'])} computed"),
        ("with Embers", f"{_usd(off['with_usd'])} computed", f"{_usd(on['with_usd'])} measured"),
        ("Embers saved", _saved(off), _saved(on)),
    ]
    widths = [max(len(r[i]) for r in rows) for i in range(3)]
    out = [f"window {since} .. {until}; Embers on: {how}", ""]
    out.extend(f"{a:<{widths[0]}}  {b:>{widths[1]}}  {c:>{widths[2]}}" for a, b, c in rows)
    X = s["resume_cold_below"]
    on_notes = {**_on_notes(on, X), PART_OWN: _own_note(on["own"]),
                TOTAL: "the measured rows: the table's Embers saved",
                TOTAL_PROJECTED: "the projected rows and the own costs"}
    off_notes = {**_off_notes(off, X), PART_OWN: _own_note(off["own"]),
                 TOTAL: "the measured rows: the table's Embers saved",
                 TOTAL_PROJECTED: "the projected rows and the own costs"}
    out += ["", "Embers on: measured, each part undone; projected, the main session's behaviour",
            "priced from the rates before Embers:"]
    out += _parts_table(on["parts"], on_notes)
    if s["detection"] == "dates":
        out.append(f"  {_n(on['without_rule'], 'subagent')} on by date alone, neither the relay "
                   "nor with the rule in their transcript, left as they ran")
    out += _rates_lines(on["projection"]["rates"], "on", X)
    out += ["", "Embers off: measured, the best Embers could have done in hindsight; projected,",
            "the main session's behaviour priced from the rates with Embers:"]
    out += _parts_table(off["parts"], off_notes)
    if off["one_hour_agents"]:
        out.append(f"  {_n(off['one_hour_agents'], 'subagent')} already on a 1-hour cache, left "
                   "as they ran")
    out += _rates_lines(off["projection"]["rates"], "off", X)
    for group, name in (("on", "Embers on"), ("off", "Embers off")):
        out += ["", f"Net saved per week, {name}: saved less cost, by the week each amount",
                "falls in (a projected amount by its week; the last week may be short):"]
        out += _weeks_table(s["weeks"], group)
    out += [
        "",
        "What it cannot see, pulling opposite ways:",
        "  - the measured on column credits the rule with every poll chain in an agent that had",
        "    it, though agents polled long jobs before Embers too; its projected row takes out",
        "    the share they polled on their own. A wait in another form than the rule's, which",
        "    the rule kept warm, is credited in neither, which makes the real saving larger;",
        "  - the measured off column picks the relay exactly where work came back, and polls",
        "    every wait that went cold however long, past the break-even of docs/math.md",
        "    section 3 included;",
        "  - a projected row applies another period's rates per subagent to this window's",
        "    subagents: different work sends back at another rate. The guide's fresh agents are",
        "    the returns over the threshold the rate expects and the window did not show, never",
        "    observed; each one's lost work is the one the threshold implies (docs/math.md",
        "    sections 1 and 4);",
        f"  - the own costs price Embers' text at {s['chars_per_token']:g} characters a token; "
        "the hooks'",
        "    run time costs no tokens.",
        "(prompt side only, at list prices, and the polls' output; until is exclusive; UTC)",
    ]
    if unknown_models:
        out.append("priced at the default model, not in the price file: "
                   + ", ".join(sorted(unknown_models)))
    if unreadable:
        out.append(f"{unreadable:,} transcript{'s' if unreadable != 1 else ''} could not be "
                   "read, and nothing in them is counted")
    return "\n".join(out)


def _event_text(e):
    if e["kind"] == "tool result":
        flags = [f for f in ("error", "interrupted") if e.get(f)]
        fields = e.get("fields")
        fields = ",".join(fields) if isinstance(fields, list) else fields
        return (f"tool result {e['tool']}" + (f" ({', '.join(flags)})" if flags else "")
                + (f"  [{fields}]" if fields else ""))
    if "tag" in e:
        return f"{e['kind']} {e['tag']}"
    return e["kind"]


def detail_lines(r):
    """The previous request and the gap, one event per line; repeated events are folded."""
    tools = ", ".join(t["name"] + "".join(
        f" {k}={v}" for k, v in t.items() if k != "name") for t in r["prev_tools"]) or "none"
    lines = [f"previous request: ran {_minutes(r['prev_ran_s'])}, "
             f"{r['prev_output_tokens'] or 0:,} output tokens, stop {r['prev_stop_reason']}, "
             f"tool calls: {tools}, ended the turn: {'yes' if r['prev_ended_turn'] else 'no'}"]
    folded = []
    for e in r["events"]:
        text = _event_text(e)
        if folded and folded[-1][1] == text:
            folded[-1][2] += 1
            folded[-1][3] = e["after_s"]
        else:
            folded.append([e["after_s"], text, 1, e["after_s"]])
    for first, text, n, last in folded:
        when = "?" if first is None else f"+{first:,.1f} s"
        more = f"  x{n} (last +{last:,.1f} s)" if n > 1 and last is not None else ""
        lines.append(f"{when:>14}  {text}{more}")
    return lines


# --- the command ---------------------------------------------------------------------------------

def _date_arg(value):
    t = parse_time(value)
    if t is None:
        raise argparse.ArgumentTypeError(f"not a date or ISO time: {value}")
    return t


def _range_arg(value):
    """FROM..TO, either end may be left out: '2026-11-15..', '..2026-11-20', 'A..B'."""
    if ".." not in value:
        raise argparse.ArgumentTypeError(f"not FROM..TO: {value}")
    a, b = value.split("..", 1)
    start = _date_arg(a) if a.strip() else None
    end = _date_arg(b) if b.strip() else None
    if start and end and end <= start:
        raise argparse.ArgumentTypeError(f"TO must come after FROM: {value}")
    return start, end


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--root", default=None,
                    help="transcript root (default: $CLAUDE_CONFIG_DIR/projects or ~/.claude/projects)")
    ap.add_argument("--since", type=_date_arg, help="first day counted (UTC), e.g. 2026-11-05")
    ap.add_argument("--until", type=_date_arg, help="first day NOT counted (UTC)")
    ap.add_argument("--split", type=_date_arg,
                    help="print two windows side by side: since..split and split..until")
    ap.add_argument("--min-write", type=int, default=MIN_WRITE,
                    help=f"tokens a request must write, and miss, to count (default {MIN_WRITE:,})")
    ap.add_argument("--relay-type", default=RELAY, help=f"agent type of the relay (default {RELAY})")
    ap.add_argument("--prices", default=str(thresholds.PRICES), help="price file")
    ap.add_argument("--list", action="store_true", help="also print every rewrite")
    ap.add_argument("--detail", action="store_true",
                    help="like --list, and under each rewrite the previous request's tool calls\n"
                         "and every line in the gap (kinds, tool names and tags only, no content)")
    ap.add_argument("--savings", action="store_true",
                    help="print what Embers saved instead: subagent prompt cost without and with\n"
                         "Embers, measured where it ran that way and computed where it did not")
    ap.add_argument("--embers-on", action="append", type=_range_arg, metavar="FROM..TO",
                    help="with --savings: Embers was on for requests started in FROM..TO\n"
                         "(UTC; either end may be left out; repeatable), in place of reading\n"
                         "each transcript for the waiting rule")
    ap.add_argument("--rates-before", type=_range_arg, metavar="FROM..TO",
                    help="with --savings: the period without Embers whose rates project the\n"
                         "on column (default: up to the first request with Embers)")
    ap.add_argument("--rates-with", type=_range_arg, metavar="FROM..TO",
                    help="with --savings: the period with Embers whose rates project the off\n"
                         "column (default: from the first request with Embers on)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = ap.parse_args(argv)
    if args.min_write <= 0:
        ap.error("--min-write must be positive")
    if args.since and args.until and args.until <= args.since:
        ap.error("--until must come after --since")
    if (args.embers_on or args.rates_before or args.rates_with) and not args.savings:
        ap.error("--embers-on, --rates-before and --rates-with need --savings")
    if args.savings and (args.split or args.list or args.detail):
        ap.error("--savings prints its own table: leave out --split, --list and --detail")
    if args.split and ((args.since and args.split <= args.since)
                       or (args.until and args.split >= args.until)):
        ap.error("--split must fall between --since and --until")

    root = Path(args.root) if args.root else default_root()
    paths = find_transcripts(root)
    if not paths:
        print(f"no subagent transcripts under {root}", file=sys.stderr)
    cfg = thresholds.load(args.prices)
    prices = Prices(cfg)
    lifetimes = (cfg["ttl"]["five_minutes_s"], cfg["ttl"]["one_hour_s"])
    agents = [classify(read_agent(p, args.relay_type), args.min_write, lifetimes) for p in paths]
    unreadable = sum(a["unreadable"] for a in agents)
    if args.savings:
        sessions = [classify(read_agent(p, args.relay_type), args.min_write, lifetimes)
                    for p in find_sessions(root)]
        unreadable += sum(a["unreadable"] for a in sessions)
        references = default_references(agents, args.relay_type, args.embers_on)
        if args.rates_before:
            references["before"] = args.rates_before
        if args.rates_with:
            references["with"] = args.rates_with
        s = savings(agents, prices, cfg, args.since, args.until, args.relay_type, args.embers_on,
                    sessions, references)
        if args.json:
            print(json.dumps({"root": str(root), "min_write": args.min_write,
                              "unknown_models": sorted(prices.unknown),
                              "bad_lines": sum(a["bad_lines"] for a in agents),
                              "unreadable_transcripts": unreadable,
                              "savings": s}, indent=2))
        else:
            print(render_savings(s, prices.unknown, unreadable))
        return 0
    bounds =([(args.since, args.split), (args.split, args.until)] if args.split
              else [(args.since, args.until)])
    windows = [summarize(agents, prices, a, b, args.relay_type) for a, b in bounds]

    if args.json:
        print(json.dumps({"root": str(root), "min_write": args.min_write,
                          "breakeven_share": prices.breakeven_share(),
                          "unknown_models": sorted(prices.unknown),
                          "bad_lines": sum(a["bad_lines"] for a in agents),
                          "unreadable_transcripts": unreadable,
                          "windows": windows}, indent=2))
    else:
        print(render(windows, args.min_write, prices.breakeven_share(), prices.unknown,
                     args.list, args.detail, unreadable))
    return 0


if __name__ == "__main__":
    sys.exit(main())
