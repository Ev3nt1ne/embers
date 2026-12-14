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

--savings prints what Embers saved instead. Embers' first use splits the window: before it is
use A, what Embers would have cost and saved; from it on is use B, what it cost and saved; a
window across it prints both. Embers' first use is the first request of a subagent whose
transcript holds the waiting rule Embers' SubagentStart hook injects, or of the relay;
--embers-on names the dates instead. Each use gives two estimates, side by side: (i) exact,
the real requests priced the other way, and (ii) probabilistic, the main session's behaviour
priced from rates measured in another period (--rates-before, --rates-with). Both subtract
Embers' own text, in every context that carries it, main sessions included. Per use: the bill
without and with Embers, the saving, where it comes from part by part (the relay, the waiting
rule, the guide, Embers' own text), and the weeks; --detail adds each part's cost and saving,
the counts and the rates.
"""
import argparse
import bisect
import json
import math
import os
import re
import statistics
import sys
import textwrap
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
# The window splits at Embers' first use (first_use): before it is use A, where the tool says
# what Embers would have cost and saved; from it on is use B, where it says what Embers cost and
# saved. Each use gives two estimates. (i) exact prices the real requests the other way: in use A
# with Embers at its best (with_embers), in use B without it (without_embers); how the main
# session acted stays as it was. (ii) probabilistic prices the main session's behaviour from
# rates measured in a reference period (reference_rates, project_on, project_off): in use A the
# rates with Embers, in use B those before it. Both subtract Embers' own text, in every context
# that carries it (own_text_costs).
#
# Each amount is kept as an entry, (when, part, kind, usd): part is one of ALL_PARTS, kind is
# COST (what the part costs that would not be paid without it) or SAVED (what it saves), when is
# the start of the request the amount belongs to, or the start of the week for an amount of
# (ii). The per-part table and the per-week split are sums of the entries.

USE_A, USE_B = "A", "B"
PART_RELAY = "relay"
PART_RULE = "waiting rule"
PART_GUIDE = "guide"
PART_OWN = "own costs"
PROBABLE = ", probabilistic"
PARTS = (PART_RELAY, PART_RULE)
# (i) cannot price the guide: a cold resume it replaced leaves nothing in the transcripts
EXACT_PARTS = (PART_RELAY, PART_RULE, PART_OWN)
PROBABLE_PARTS = (PART_RELAY + PROBABLE, PART_RULE + PROBABLE, PART_GUIDE + PROBABLE, PART_OWN)
ALL_PARTS = PARTS + PROBABLE_PARTS
TOTAL, TOTAL_PROBABLE = "total, exact", "total, probabilistic"
# What each estimate's saving adds up; Embers' own text is in both.
TOTALS = {TOTAL: EXACT_PARTS, TOTAL_PROBABLE: PROBABLE_PARTS}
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


def clip_weeks(bounds, since=None, until=None):
    """The weeks that overlap [since, until), cut to it: a use's share of the window's weeks,
    so that a week split at Embers' first use keeps its place in both uses."""
    out = []
    for a, b in bounds:
        lo, hi = max(a, since) if since else a, min(b, until) if until else b
        if lo < hi:
            out.append((lo, hi))
    return out


def week_of(bounds, at):
    """The index of the week a time falls in; a time before the first week counts in it, and
    one past the last week in the last."""
    if at is None or not bounds:
        return None
    k = bisect.bisect_right([a for a, _ in bounds], at) - 1
    return min(max(k, 0), len(bounds) - 1)


def weeks_of(ledger, bounds):
    """Per week: the real bill, and each part's and each total's net. The ledger holds
    ("bill", when, usd) and ("part", when, entry)."""
    weeks = [{"bill_usd": 0.0, "entries": []} for _ in bounds]
    for kind, at, value in ledger:
        k = week_of(bounds, at)
        if k is None:
            continue
        if kind == "bill":
            weeks[k]["bill_usd"] += value
        else:
            weeks[k]["entries"].append(value)
    out = []
    for (a, b), w in zip(bounds, weeks):
        parts = _parts_of(w["entries"])
        out.append({"since": a.isoformat(), "until": b.isoformat(), "bill_usd": w["bill_usd"],
                    **{part: parts[part]["net_usd"] for part in ALL_PARTS + tuple(TOTALS)}})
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


# Embers in use from before the first transcript: an --embers-on range open at its start.
ALWAYS = datetime.min.replace(tzinfo=timezone.utc)


def first_use(agents, relay_type=RELAY, ranges=None):
    """When Embers was first used: the first request of a subagent with the waiting rule or of
    the relay. With --embers-on, the earliest start of a range, or ALWAYS when a range is open
    at its start. None when Embers was never used."""
    if ranges is not None:
        starts = [a for a, _ in ranges]
        return ALWAYS if any(a is None for a in starts) else min(starts)
    on = [r["start"] for ag in agents if ag["embers_rule"] or ag["type"] == relay_type
          for r in ag["requests"] if r["start"]]
    return min(on) if on else None


def use_ranges(since, until, t_on):
    """The window split at Embers' first use t_on, as (use, from, to): use A before it, use B
    from it on. A window wholly on one side gives one use."""
    out = []
    if t_on != ALWAYS and (t_on is None or since is None or since < t_on):
        end = until if t_on is None or (until is not None and until <= t_on) else t_on
        out.append((USE_A, since, end))
    if t_on is not None and (until is None or t_on < until):
        start = since if t_on == ALWAYS or (since is not None and since > t_on) else t_on
        out.append((USE_B, start, until))
    return out


def default_references(agents, relay_type=RELAY, ranges=None):
    """The reference periods when none are given: before Embers, up to its first use; with
    Embers, from there on. An --embers-on range open at its start leaves no period before."""
    t_on = first_use(agents, relay_type, ranges)
    if t_on is None:
        return {"before": (None, None), "with": None}
    if t_on == ALWAYS:
        return {"before": None, "with": (None, None)}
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
            out.append((at, PART_RELAY + PROBABLE, kind, usd))
        elif part == PART_RULE:
            out.append((at, PART_RULE + PROBABLE, kind, u * usd))
    out += [(at, PART_RELAY + PROBABLE, SAVED, -(1.0 - kappa) * usd) for at, usd in resume_saved]
    fresh, over, expected_over = 0.0, sum(x["over"] for x in late), None
    if ref:
        expected_over = ref["returns_over_per_agent"] * n_agents
        fresh = max(0.0, expected_over - over)
        out += [(a, PART_GUIDE + PROBABLE, SAVED, fresh * ref["resume_over_mean_usd"]),
                (a, PART_GUIDE + PROBABLE, COST, fresh * ref["fresh_over_mean_usd"])]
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
        out = [(at, part + PROBABLE, kind, usd) for at, part, kind, usd in entries
               if part in (PART_RELAY, PART_RULE)]
        return out, {"agents": n_agents}
    under = [x for x in late if x["under_hour"]]
    caught = min(len(under), ref["relay_warm_per_agent"] * n_agents)
    mean_excess = sum(x["excess"] for x in under) / len(under) if under else 0.0
    out += [(a, PART_RELAY + PROBABLE, COST, ref["relay_1h_usd_per_agent"] * n_agents),
            (a, PART_RELAY + PROBABLE, SAVED, caught * mean_excess)]
    over = [x for x in late if x["over"]]
    caught_over = caught * sum(x["over"] for x in under) / len(under) if under else 0.0
    fresh = max(0.0, len(over) - caught_over - ref["ordinary_over_per_agent"] * n_agents)
    if over:
        out += [(a, PART_GUIDE + PROBABLE, SAVED,
                 fresh * sum(x["resume"] for x in over) / len(over)),
                (a, PART_GUIDE + PROBABLE, COST,
                 fresh * sum(x["fresh"] for x in over) / len(over))]
    v = 0.0
    polled, cold = week["polled"], week["cold"]
    if cold and ref["rule_polled_share"] is not None:
        v = min(1.0, max(0.0, ref["rule_polled_share"] * (polled + cold) - polled) / cold)
    out += [(at, PART_RULE + PROBABLE, kind, v * usd)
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
    """The --savings figures: the window split at Embers' first use into use A (before it) and
    use B (from it on), and one_use() for each that has subagent requests.

    sessions are the main sessions' transcripts, read for Embers' own costs; references the
    periods the probabilistic estimates take their rates from ({"before": (from, to), "with":
    (from, to)}, either None; default_references() when left out); texts the characters of
    Embers' own texts where a transcript ran without Embers (own_texts_of() when left out).

    The weeks are 7 days from since (from the first request's day when since is open), and a
    week that Embers' first use splits is cut in two, one part in each use."""
    references = references or default_references(agents, relay_type, ranges)
    texts = texts or own_texts_of(relay_type=relay_type)
    refs = {key: reference_rates(agents, prices, cfg, period, relay_type) if period else None
            for key, period in (("before", references.get("before")),
                                ("with", references.get("with")))}
    t_on = first_use(agents, relay_type, ranges)
    grid = week_bounds([r["start"] for a in agents for r in a["requests"]
                        if in_window(r["start"], since, until)], since, until)
    uses = []
    for use, a, b in use_ranges(since, until, t_on):
        if not any(in_window(r["start"], a, b) for ag in agents for r in ag["requests"]):
            continue
        ref = refs["before" if use == USE_B else "with"]
        uses.append(one_use(use, agents, prices, cfg, a, b, relay_type, ranges, sessions, ref,
                            texts, clip_weeks(grid, a, b)))
    return {
        "since": since.isoformat() if since else None,
        "until": until.isoformat() if until else None,
        "first_use": None if t_on is None else "always" if t_on == ALWAYS else t_on.isoformat(),
        "detection": "dates" if ranges is not None else "transcript",
        "embers_on": [[a.isoformat() if a else None, b.isoformat() if b else None]
                      for a, b in ranges or []],
        "relay_type": relay_type,
        "chars_per_token": cfg["text"]["chars_per_token"],
        "resume_cold_below": cfg["rule"]["resume_cold_below_tokens"],
        "uses": uses,
    }


def one_use(use, agents, prices, cfg, since, until, relay_type, ranges, sessions, ref, texts,
            bounds):
    """One use over [since, until): every subagent with requests in it, in the bill.

    Use A, before Embers' first use: (i) exact prices the requests with Embers at its best
    (with_embers), and Embers' own text is today's, added to every context (added_own_texts);
    (ii) probabilistic prices the main session's behaviour from ref, the rates with Embers
    (project_off). Use B, from Embers' first use on: (i) prices the requests that ran with
    Embers without it (without_embers), and a request that ran without Embers saved nothing;
    Embers' own text is what the transcripts carry; (ii) prices the behaviour from ref, the
    rates before Embers (project_on).

    The bill is what the subagents' prompts cost, plus Embers' text in the main sessions. The
    real bill is the one without Embers in use A and the one with it in use B; each estimate's
    other bill is the real one less or plus its saving. Both estimates subtract Embers' own
    text. What neither can see pulls both ways, so no figure is a bound."""
    b = use == USE_B
    lifetimes = (cfg["ttl"]["five_minutes_s"], cfg["ttl"]["one_hour_s"])
    cpt = cfg["text"]["chars_per_token"]
    X = cfg["rule"]["resume_cold_below_tokens"]
    g = {"use": use, "since": since.isoformat() if since else None,
         "until": until.isoformat() if until else None, "real": "with" if b else "without",
         "agents": 0, "requests": 0, "measured_usd": 0.0, "change_usd": 0.0}
    if b:
        g.update(with_rule=0, without_rule=0, ran_without=0, relays=0, relay_1h_usd=0.0,
                 requests_cold=0, cold_usd=0.0, chains=0, polls_removed=0,
                 polls_removed_usd=0.0, chains_cold=0, chains_cold_usd=0.0)
    else:
        g.update(one_hour_agents=0, would_be_relays=0, relay_1h_usd=0.0, relay_rewrites_read=0,
                 relay_read_usd=0.0, notifications_polled=0, tool_waits_polled=0, polls=0,
                 notification_usd=0.0, tool_wait_usd=0.0, poll_usd=0.0)
    entries = []
    resume_saved = []  # the relay's savings on work sent back, (when, usd), for project_on
    facts = []  # (when, key, value) for the probabilistic estimate, by week
    ledger = []  # ("bill", when, usd) and ("part", when, entry), for the weeks
    for agent in agents:
        parts = embers_parts(agent, since, until, relay_type, ranges)
        if not parts:
            continue
        is_relay = agent["type"] == relay_type
        # the hook decides per agent, at its start: one 1-hour write makes it a 1-hour agent
        one_hour = any(r["write_1h"] > 0 for r in agent["requests"])
        g["agents"] += 1
        ran_with = False
        for on, reqs in parts:
            g["requests"] += len(reqs)
            for r in reqs:
                usd = prices.input_cost(r)
                g["measured_usd"] += usd
                ledger.append(("bill", r["start"], usd))
            if b:
                # a request that ran without Embers is left as it ran: it saved nothing
                d = without_embers(reqs, prices, on and is_relay, lifetimes,
                                   on and agent["embers_rule"])
                ran_with = ran_with or on
                resume_saved += d["resume_saved"]
                polls = d["rule"]
            else:
                d = with_embers(reqs, prices, lifetimes[1], cfg["ttl"]["chunk_s"], cfg["poll"],
                                one_hour)
                g["would_be_relays"] += d["relay"]
                polls = not (d["relay"] or one_hour)
            entries += d["entries"]
            ledger += [("part", e[0], e) for e in d["entries"]]
            for key, value in d.items():
                if key not in ("relay", "one_hour", "rule", "entries", "resume_saved"):
                    g[key] += value
            # what the probabilistic estimate counts: the subagents (an own 1-hour agent left
            # out), their late returns, and their waits past 5 minutes, kept warm or gone cold
            if one_hour and not is_relay:
                continue
            facts += [(r["start"], "agent", agent["path"]) for r in reqs]
            for r in late_returns(reqs, lifetimes[0]):
                v = return_values(r, prices, cfg)
                facts.append((r["start"], "late", {
                    "relay": is_relay, "over": v["C"] > X, "under_hour": r["gap_s"] < lifetimes[1],
                    **v}))
            if polls:
                warm, cold = long_waits(reqs, lifetimes[0])
                facts += [(t, "polled", 1) for t in warm] + [(t, "cold", 1) for t in cold]
        if b:
            g["relays"] += ran_with and is_relay
            g["with_rule"] += ran_with and agent["embers_rule"] and not is_relay
            # with --embers-on: in the dates, but neither the relay nor with the rule
            g["without_rule"] += ran_with and not (is_relay or agent["embers_rule"])
            g["ran_without"] += not ran_with
        else:
            g["one_hour_agents"] += one_hour and not is_relay

    # Embers' own text: in use B as the transcripts carry it, in use A as today's Embers
    # would have added it
    own = {"usd": {k: 0.0 for k in OWN_KINDS}, "main_usd": 0.0, "sessions": 0, "subagents": 0}
    guided = {Path(s["path"]).with_suffix(""): s["guide"] for s in sessions}
    for agent, main in [(a, False) for a in agents] + [(s, True) for s in sessions]:
        reqs = [r for r in agent["requests"] if in_window(r["start"], since, until)]
        if not reqs:
            continue
        # a fork starts from its parent session's context, Embers' text included; its
        # transcript does not record it (<session>/subagents/agent-*.jsonl)
        fork = not main and agent["type"] == FORK
        inherited = [(k, texts[k]) for k in (OWN_GUIDE, OWN_LISTING)] if fork else []
        if b:
            parent_guided = guided.get(Path(agent["path"]).parent.parent, False)
            costs = own_text_costs(agent["requests"], prices, cpt,
                                   inherited=inherited if parent_guided else ())
        else:
            one_hour = _is_one_hour_own(agent, relay_type)
            costs = own_text_costs(
                agent["requests"], prices, cpt,
                added_own_texts(agent, texts, main, one_hour or fork, relay_type), inherited)
        index = {id(r): i for i, r in enumerate(agent["requests"])}
        own["sessions" if main else "subagents"] += 1
        for r in reqs:
            for kind, usd in costs[index[id(r)]]:
                own["usd"][kind] += usd
                e = (r["start"], PART_OWN, COST, usd)
                entries.append(e)
                ledger.append(("part", r["start"], e))
                if main and b:
                    # in the real bill with Embers; a subagent's copies are in its prompts
                    own["main_usd"] += usd
                    ledger.append(("bill", r["start"], usd))

    # the probabilistic estimate, week by week
    weeks = [dict(_week_facts(), since=a, until=z) for a, z in bounds]
    for at, key, value in facts:
        k = week_of(bounds, at)
        if k is None:
            continue
        if key == "agent":
            weeks[k]["agents"].add(value)
        elif key == "late":
            weeks[k]["late"].append(value)
        else:
            weeks[k][key] += value
    # the exact relay and rule entries the estimate starts from, by week
    by_week = [[] for _ in bounds]
    for e in entries:
        if e[1] in PARTS:
            by_week[week_of(bounds, e[0])].append(e)
    saved_by_week = [[] for _ in bounds]
    for x in resume_saved:
        saved_by_week[week_of(bounds, x[0])].append(x)
    notes = []
    for k, week in enumerate(weeks):
        if b:
            new, note = project_on(week, by_week[k], saved_by_week[k], ref)
        else:
            new, note = project_off(week, by_week[k], ref)
        notes.append(note)
        entries += new
        ledger += [("part", e[0], e) for e in new]

    g["parts"] = parts = _parts_of(entries)
    g["own"] = own
    g["main_sessions"] = own["sessions"]
    g["bill_usd"] = real = g["measured_usd"] + own["main_usd"]
    for key, total, rows in (("exact", TOTAL, EXACT_PARTS), ("probabilistic", TOTAL_PROBABLE,
                                                               PROBABLE_PARTS)):
        saved = parts[total]["net_usd"]
        without = real + saved if b else real
        g[key] = {"without_usd": without, "with_usd": real if b else real - saved,
                  "saved_usd": saved, "saved_share": saved / without if without else None,
                  "parts": {row.replace(PROBABLE, ""): parts[row]["net_usd"] for row in rows}}
    g["exact"]["parts"][PART_GUIDE] = None  # (i) cannot price it
    if ref is None:
        g["probabilistic"]["parts"][PART_GUIDE] = None  # nor (ii), without a period's rates
    g["projection"] = {
        "rates": ref,
        "weeks": notes,
        "fresh": sum(n.get("fresh", 0.0) for n in notes),
        "late_returns": sum(1 for f in facts if f[1] == "late"),
    }
    g["weeks"] = weeks_of(ledger, bounds)
    return g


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


def _n(count, noun):
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


def _net(x):
    """A net amount with its sign: + Embers saved money, - it cost more than it saved."""
    return f"{'+' if x >= 0.005 else '-' if x <= -0.005 else ''}${abs(x):,.2f}"


def _money(x):
    """A saving in the answer line: a minus only when it is negative."""
    return f"{'-' if x <= -0.005 else ''}${abs(x):,.2f}"


def _cell(x):
    return "n/a" if x is None else _net(x)


def _time(iso, open_end):
    """An ISO time as 'YYYY-MM-DD', or 'YYYY-MM-DD HH:MM' when it is not midnight."""
    if not iso:
        return open_end
    t = iso[:16].replace("T", " ")
    return t[:10] if t.endswith(" 00:00") else t


def _span(u):
    return f"{_time(u['since'], 'start')} .. {_time(u['until'], 'now')}"


def _table(rows, aligns):
    """Rows of cells as lines: the first column to the left, the others as aligns says."""
    w = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ["  " + "  ".join(f"{c:<{wi}}" if a == "<" else f"{c:>{wi}}"
                             for c, wi, a in zip(r, w, aligns)).rstrip() for r in rows]


USE_TITLE = {USE_A: "Use A, before Embers", USE_B: "Use B, with Embers"}
# Where the saving comes from: (label, key in an estimate's parts)
SOURCES = [("relay", PART_RELAY), ("waiting rule", PART_RULE), ("guide", PART_GUIDE),
           ("Embers' own text", PART_OWN)]


def _answer(u):
    verb = "would have saved" if u["use"] == USE_A else "saved"
    return (f"{USE_TITLE[u['use']]}, {_span(u)}: Embers {verb} "
            f"{_money(u['exact']['saved_usd'])} (exact) / "
            f"{_money(u['probabilistic']['saved_usd'])} (probabilistic) "
            f"on a bill of {_usd(u['bill_usd'])}")


def _use_table(u):
    """One use: the two bills and the saving, (i) and (ii) side by side, then where the saving
    comes from, part by part."""
    est = (u["exact"], u["probabilistic"])
    rows = [("", "(i) exact", "(ii) probabilistic")]
    for which in ("without", "with"):
        label = f"bill {which} Embers" + (", the real one" if which == u["real"] else "")
        rows.append((label, *(_usd(e[f"{which}_usd"]) for e in est)))
    rows.append(("saved", *(_net(e["saved_usd"]) for e in est)))
    rows.append(("where the saving comes from:", "", ""))
    rows += [("  " + label, *(_cell(e["parts"][key]) for e in est)) for label, key in SOURCES]
    return _table(rows, "<>>")


def _weeks_lines(u):
    """Per week: the real bill and the saving in (i) and in (ii)."""
    rows = [("week", "real bill", "saved (i)", "saved (ii)")]
    rows += [(f"{_time(w['since'], '')} .. {_time(w['until'], '')}", _usd(w["bill_usd"]),
              _net(w[TOTAL]), _net(w[TOTAL_PROBABLE])) for w in u["weeks"]]
    return _table(rows, "<>>>")


# --- the --detail lines --------------------------------------------------------------------------

DETAIL_ROWS = [("relay", PART_RELAY, PART_RELAY + PROBABLE),
               ("waiting rule", PART_RULE, PART_RULE + PROBABLE),
               ("guide", None, PART_GUIDE + PROBABLE),
               ("Embers' own text", PART_OWN, PART_OWN),
               ("total", TOTAL, TOTAL_PROBABLE)]


def _parts_lines(u):
    """Each part's cost, saving and net, in (i) and in (ii)."""
    parts = u["parts"]
    unpriced = u["probabilistic"]["parts"][PART_GUIDE] is None

    def cells(key):
        if key is None or (unpriced and key == PART_GUIDE + PROBABLE):
            return ("n/a",) * 3
        p = parts[key]
        return _usd(p["cost_usd"]), _usd(p["saved_usd"]), _net(p["net_usd"])

    rows = [("", "(i) cost", "saved", "net", "(ii) cost", "saved", "net")]
    rows += [(label, *cells(i), *cells(ii)) for label, i, ii in DETAIL_ROWS]
    return _table(rows, "<>>>>>>")


DETAIL_WEEK_COLUMNS = [("(i) relay", PART_RELAY), ("rule", PART_RULE), ("own", PART_OWN),
                       ("total", TOTAL), ("(ii) relay", PART_RELAY + PROBABLE),
                       ("rule", PART_RULE + PROBABLE), ("guide", PART_GUIDE + PROBABLE),
                       ("own", PART_OWN), ("total", TOTAL_PROBABLE)]


def _detail_weeks_lines(u):
    """Per week: the real bill and each part's net, in (i) and in (ii)."""
    rows = [("week", "real bill") + tuple(label for label, _ in DETAIL_WEEK_COLUMNS)]
    rows += [(f"{_time(w['since'], '')} .. {_time(w['until'], '')}", _usd(w["bill_usd"]),
              *(_net(w[key]) for _, key in DETAIL_WEEK_COLUMNS)) for w in u["weeks"]]
    return _table(rows, "<" + ">" * (len(rows[0]) - 1))


def _notes_b(u, X):
    """Why each row of use B reads as it does: (label, note) pairs."""
    proj = u["projection"]
    weeks = proj["weeks"]
    rates = proj["rates"]
    notes = [
        ("relay (i)", f"{_n(u['relays'], 'relay')}: the 1-hour write price on all their writes, "
                      f"against {_n(u['requests_cold'], 'request')} 5 to 60 minutes after the "
                      "one before, which a 5-minute cache would have had to write again"),
        ("waiting rule (i)", f"{_n(u['with_rule'], 'subagent')} with the rule: "
                             f"{_n(u['chains'], 'run')} of waits in its form, whose "
                             f"{_n(u['polls_removed'], 'later wait')} would not have run, and "
                             f"{_n(u['chains_cold'], 'wait')} past 5 minutes that one long wait "
                             "would have let expire"),
        ("guide (i)", "n/a: a resume the guide replaced with a fresh agent leaves nothing in "
                      "the transcripts to price"),
    ]
    if not rates:
        return notes + [("relay (ii)", "no period before Embers to take rates from: as in (i)"),
                        ("waiting rule (ii)", "no period before Embers: as in (i)"),
                        ("guide (ii)", "n/a: no period before Embers to take rates from")]
    returns = sum(w["relay_returns"] for w in weeks)
    credited = sum(w["relay_credit"] * w["relay_returns"] for w in weeks)
    expected = sum(w["expected"] for w in weeks)
    share = rates["own_polled_share"]
    return notes + [
        ("relay (ii)", f"credited with {credited:,.1f} of its {_n(returns, 'late return')}, "
                       f"against {expected:,.1f} expected at the rate before Embers"),
        ("waiting rule (ii)", "as in (i): no waits past 5 minutes before Embers"
         if share is None else
         f"less the waits agents kept alive on their own before Embers: {share:.0%} of "
         "waits past 5 minutes"),
        ("guide (ii)", f"{proj['fresh']:,.1f} fresh agents in place of resumes over {X:,} "
                       f"tokens: {sum(w['expected_over'] for w in weeks):,.1f} expected at the "
                       f"rate before Embers, {sum(w['seen_over'] for w in weeks):,} seen")]


def _notes_a(u, X):
    """Why each row of use A reads as it does: (label, note) pairs."""
    proj = u["projection"]
    weeks = proj["weeks"]
    rates = proj["rates"]
    notes = [
        ("relay (i)", f"{_n(u['would_be_relays'], 'subagent')} sent work back late, priced as "
                      "relays: the 1-hour write price on their writes, against "
                      f"{_n(u['relay_rewrites_read'], 'cache')} rebuilt under an hour, read "
                      "instead"),
        ("waiting rule (i)", f"{_n(u['tool_waits_polled'], 'wait')} on a tool and "
                             f"{_n(u['notifications_polled'], 'wait')} for a notification whose "
                             f"cache expired, kept alive instead by {_n(u['polls'], 'short wait')}"),
        ("guide (i)", "n/a: (i) already gives every return a relay"),
    ]
    if not rates:
        return notes + [("relay (ii)", "no period with Embers to take rates from: as in (i)"),
                        ("waiting rule (ii)", "no period with Embers: as in (i)"),
                        ("guide (ii)", "n/a: no period with Embers to take rates from")]
    agents = sum(w["agents"] for w in weeks)
    under = sum(w["under_hour"] for w in weeks)
    share = rates["rule_polled_share"]
    cold = u["tool_waits_polled"] + u["notifications_polled"]
    return notes + [
        ("relay (ii)", f"the relays' 1-hour price per subagent with Embers, for "
                       f"{_n(agents, 'subagent')}; relays catch "
                       f"{sum(w['relay_caught'] for w in weeks):,.1f} of "
                       f"{_n(under, 'late return')} under the hour"),
        ("waiting rule (ii)", "none: no waits past 5 minutes with Embers" if share is None else
         f"with the rule, agents kept {share:.0%} of waits past 5 minutes alive: "
         f"{sum(w['rule_credit'] * w['cold'] for w in weeks):,.1f} of the "
         f"{_n(cold, 'wait')} whose cache expired kept alive"),
        ("guide (ii)", f"{proj['fresh']:,.1f} fresh agents in place of resumes over {X:,} "
                       f"tokens, of {_n(sum(w['over'] for w in weeks), 'late return')} over it")]


def _own_note(u):
    own, usd = u["own"], u["own"]["usd"]
    note = (f"guide {_usd(usd[OWN_GUIDE])}, waiting rule {_usd(usd[OWN_RULE])}, relay's line "
            f"{_usd(usd[OWN_LISTING])}; in {_n(own['sessions'], 'main session')} and "
            f"{_n(own['subagents'], 'subagent')}")
    if u["use"] == USE_A:
        note += "; today's texts, added where the transcripts have none"
    return note


def _rates_lines(rates, use, X):
    """What (ii) rests on: the reference period and its rates."""
    if not rates:
        return []
    when = f"{(rates['first'] or '-')[:16]} .. {(rates['last'] or '-')[:16]}".replace("T", " ")
    n = rates["agents"]
    waits, share = ((rates["own_waits"], rates["own_polled_share"]) if use == USE_B
                    else (rates["rule_waits"], rates["rule_polled_share"]))
    share = "-" if share is None else f"{share:.0%}"
    if use == USE_B:
        return [
            f"  (ii) takes the rates before Embers, {when}: {_n(n, 'subagent')};",
            f"    {_n(rates['returns'], 'late return')} ({rates['returns_per_agent']:.3f} a "
            f"subagent, mean context {rates['return_mean_tokens']:,.0f} tokens), "
            f"{rates['returns_over']:,} over {X:,} ({rates['returns_over_per_agent']:.3f});",
            f"    over {X:,}: a resume after the cache expired, with its follow-up turns, "
            f"{_usd(rates['resume_over_mean_usd'])}, a fresh agent "
            f"{_usd(rates['fresh_over_mean_usd'])} on average;",
            f"    {share} of {_n(waits, 'wait')} past 5 minutes kept alive by repeated short "
            "waits, in agents without the rule"]
    return [
        f"  (ii) takes the rates with Embers, {when}: {_n(n, 'subagent')}, "
        f"{_n(rates['relays'], 'relay')};",
        f"    relays' 1-hour price {_usd(rates['relay_1h_usd'])} "
        f"({rates['relay_1h_usd_per_agent']:.3f} a subagent); "
        f"{_n(rates['relay_returns_warm'], 'late return')} to a relay under the "
        f"hour ({rates['relay_warm_per_agent']:.3f} a subagent);",
        f"    {rates['ordinary_returns_over']:,} to another agent over {X:,} "
        f"({rates['ordinary_over_per_agent']:.3f} a subagent); {share} of "
        f"{_n(waits, 'wait')} past 5 minutes kept alive, in the rule's agents"]


SUMMARY = [
    "Embers is a Claude Code plugin that lowers what your subagents cost (the helper agents a",
    "main session, the conversation you type in, starts) by keeping their prompt cache alive:",
    "the part of a prompt already sent, which Claude reads back about 25 times cheaper than it",
    "processes it anew, and which expires 5 minutes after a subagent's last request.",
    "The bill is what your subagents' prompts cost at list prices, plus Embers' own text in your",
    "main sessions.",
]
# One line beside each part of Embers, for a reader who does not know them.
SOURCE_NOTES = {
    PART_RELAY: "an agent whose cache lasts 1 hour, for work sent back",
    PART_RULE: "a subagent waits on a long job in short steps: cache alive",
    PART_GUIDE: "when to send work back, when to start a fresh agent",
    PART_OWN: "the text Embers adds to prompts costs too",
}
LEGEND = {
    ("i", USE_A): "  (i) exact, use A: the real requests priced with Embers at its best: a relay "
                  "wherever work came back, every expiring wait kept alive.",
    ("i", USE_B): "  (i) exact, use B: the real requests priced without Embers; the main session "
                  "sends work back exactly as it did.",
    ("ii", USE_A): "  (ii) probabilistic, use A: how often work came back late and waits stayed "
                   "alive, at the rates seen with Embers.",
    ("ii", USE_B): "  (ii) probabilistic, use B: how often work came back late and waits stayed "
                   "alive, at the rates seen before Embers.",
}
CAVEATS = [
    "What neither estimate can see, pulling both ways:",
    "  - (i) in use B credits the rule with every run of waits in its form, though agents",
    "    waited in steps before Embers too; (ii) takes out the share they did on their own. A",
    "    wait in another form, which the rule kept alive, is credited in neither, which makes",
    "    the real saving larger;",
    "  - (i) in use A gives a relay exactly where work came back, and keeps every expiring",
    "    wait alive however long, past the break-even of docs/math.md section 3 included;",
    "  - (ii) applies another period's rates per subagent: different work comes back at",
    "    another rate. The guide's fresh agents are the late returns over the threshold that",
    "    the rate expects and the period did not show, never observed; each one's lost work is",
    "    the one the threshold implies (docs/math.md sections 1 and 4);",
]


def _opening(s):
    """The window and where Embers' first use splits it."""
    since, until = _time(s["since"], "start"), _time(s["until"], "now")
    first = s["first_use"]
    how = ("(from --embers-on)" if s["detection"] == "dates"
           else "(its first subagent request)")
    if first is None:
        split = "Embers was never used in these transcripts: the window is all use A."
    elif first == "always":
        split = "Embers was in use from the start (--embers-on): the window is all use B."
    else:
        split = (f"Embers was first used {_time(first, '')} {how}: before that is use A, what "
                 "Embers would have done; from then on use B, what it did.")
    return textwrap.wrap(f"Window {since} .. {until} (UTC). {split}", 92)


def _detail_lines(u, X, chars_per_token):
    """For --detail: each part's cost and saving, why each row reads as it does, the counts,
    the rates (ii) rests on, and each part week by week."""
    out = ["", "  Each part's cost and saving:"] + _parts_lines(u)
    out += ["  Why each row (a late return: work sent back to a subagent more than 5 minutes "
            "after its last request began):"]
    notes = (_notes_b if u["use"] == USE_B else _notes_a)(u, X)
    notes.append(("Embers' own text", _own_note(u) + f"; at {chars_per_token:g} characters a "
                  "token; the hooks' run time costs no tokens"))
    out += [f"    {label}: {note}" for label, note in notes]
    counts = (f"  {_n(u['agents'], 'subagent')}, {_n(u['requests'], 'request')}, "
              f"{_n(u['main_sessions'], 'main session')}")
    if u["use"] == USE_B:
        counts += (f"; {_n(u['ran_without'], 'subagent')} ran without Embers (no rule, not the "
                   "relay): in the bill, saving nothing")
        if u["without_rule"]:
            counts += (f"; {_n(u['without_rule'], 'subagent')} in the --embers-on dates, neither "
                       "the relay nor with the rule in their transcript, left as they ran")
    elif u["one_hour_agents"]:
        counts += (f"; {_n(u['one_hour_agents'], 'subagent')} already on a 1-hour cache, left "
                   "as they ran")
    out.append(counts)
    out += _rates_lines(u["projection"]["rates"], u["use"], X)
    out += ["  Each part's net, week by week:"] + _detail_weeks_lines(u)
    return out


def render_savings(s, unknown_models=(), unreadable=0, detail=False):
    """A plain summary and one answer line per use; then per use the two bills, the saving and
    where it comes from, in (i) exact and (ii) probabilistic, and the weeks; then how to read
    it. With detail, the costs, counts, rates and caveats behind each row."""
    uses = s["uses"]
    X = s["resume_cold_below"]
    out = SUMMARY + _opening(s) + [""]
    if not uses:
        out.append("No subagent requests in the window.")
    out += [_answer(u) for u in uses]
    if uses:
        out += ["  exact: the real requests, priced the other way; probabilistic: from how often",
                "  things happened in another period. How to read it, at the end, says what each",
                "  assumes."]
    for u in uses:
        verb = "would have cost and saved" if u["use"] == USE_A else "cost and saved"
        out += ["", f"{USE_TITLE[u['use']]}, {_span(u)}: what Embers {verb}"]
        table = _use_table(u)
        width = max(len(line) for line in table)
        keys = [key for _, key in SOURCES]
        out += [line if k < len(table) - len(keys) else
                f"{line:<{width}}   {SOURCE_NOTES[keys[k - len(table) + len(keys)]]}"
                for k, line in enumerate(table)]
        if u["use"] == USE_A:
            out.append("  Embers' own text is an estimate here: today's texts, added to every "
                       "main session and subagent.")
        out += [""] + _weeks_lines(u)
        if detail:
            out += _detail_lines(u, X, s["chars_per_token"])
    if uses:
        out += ["", "How to read it:"]
        out += [LEGEND[(est, u["use"])] for est in ("i", "ii") for u in uses]
        out += ["  + = Embers saved money, - = it cost more than it saved; n/a = (i) cannot "
                "price this part.",
                "  A week cut by Embers' first use, or by the window's end, is shorter."]
        if detail:
            out += [""] + CAVEATS
        else:
            out.append("  --detail adds each part's cost and saving, the counts, the rates, and "
                       "what neither estimate can see.")
    out.append("(list prices, prompt side and the waits' output; until is exclusive; UTC)")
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
                         "and every line in the gap (kinds, tool names and tags only, no content);\n"
                         "with --savings, each part's cost and saving, the counts and the rates")
    ap.add_argument("--savings", action="store_true",
                    help="print what Embers saved instead: before its first use, what it would\n"
                         "have saved (use A); from it on, what it saved (use B); each exact and\n"
                         "probabilistic")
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
    if args.savings and (args.split or args.list):
        ap.error("--savings prints its own tables: leave out --split and --list")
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
            print(render_savings(s, prices.unknown, unreadable, args.detail))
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
