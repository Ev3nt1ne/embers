"""The rewrite counter on synthetic subagent transcripts, built here in Claude Code's format.

Run: python3 -m unittest discover -s tests -v

Each fixture agent is a list of steps. A request step writes, as Claude Code does, an
`api-request` line when the request is sent and then one `assistant` line per content block,
all with the same requestId and usage. Between requests come `tool_result` or plain user lines.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import rewrites as rw  # noqa: E402
import thresholds  # noqa: E402

T0 = datetime(2030, 1, 7, 9, 0, 0, tzinfo=timezone.utc)
OPUS = "claude-opus-5-5"
USD = 4.0 / 1e6        # Opus 5.5 base input, per token
W5, W1, R, O = 1.25, 2.0, 0.05, 5.0


def ts(seconds):
    return (T0 + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def req(at, read, write, *, write_1h=0, output=100, tool=True, model=OPUS, took=5,
        blocks=2, api_line=True, rid=None, tool_input=None):
    """A request sent at `at` seconds: read and write in tokens (write is the 5-minute part).
    `tool` is False (the turn ends), True (a Bash call) or a tool name."""
    return {"kind": "req", "at": at, "read": read, "w5": write, "w1": write_1h, "out": output,
            "tool": tool, "model": model, "took": took, "blocks": blocks, "api": api_line,
            "rid": rid, "tool_input": tool_input or {"command": "secret command"}}


def tool_result(at, text="ok", error=False):
    """The result of the last tool call made before it."""
    return {"kind": "tool_result", "at": at, "text": text, "error": error}


def message(at, text="more work", meta=False):
    """A user message; meta=True marks it as Claude Code marks the text it adds itself."""
    return {"kind": "message", "at": at, "text": text, "meta": meta}


def api_request(at):
    """An `api-request` line alone: a request sent that never produced a response."""
    return {"kind": "api", "at": at}


def lines_for(agent_id, steps):
    out = [{"type": "user", "timestamp": ts(0), "agentId": agent_id, "isSidechain": True,
            "message": {"role": "user", "content": "the brief"}}]
    n = 0
    last_tool_id = None
    for step in steps:
        if step["kind"] == "tool_result":
            result = {"type": "tool_result", "tool_use_id": last_tool_id, "content": step["text"]}
            if step["error"]:
                result["is_error"] = True
            out.append({"type": "user", "timestamp": ts(step["at"]), "agentId": agent_id,
                        "message": {"role": "user", "content": [result]},
                        "toolUseResult": {}})
        elif step["kind"] == "message":
            line = {"type": "user", "timestamp": ts(step["at"]), "agentId": agent_id,
                    "message": {"role": "user", "content": step["text"]}}
            if step["meta"]:
                line["isMeta"] = True
            out.append(line)
        elif step["kind"] == "api":
            out.append({"type": "api-request", "timestamp": ts(step["at"]), "agentId": agent_id})
        elif step["kind"] == "raw":
            out.append(step["line"])
        else:
            n += 1
            rid = step["rid"] or f"req_{agent_id}_{n}"
            if step["api"]:
                out.append({"type": "api-request", "timestamp": ts(step["at"]),
                            "agentId": agent_id})
            usage = {"input_tokens": 3, "cache_read_input_tokens": step["read"],
                     "cache_creation_input_tokens": step["w5"] + step["w1"],
                     "output_tokens": step["out"],
                     "cache_creation": {"ephemeral_5m_input_tokens": step["w5"],
                                        "ephemeral_1h_input_tokens": step["w1"]}}
            kinds = ["thinking"] * (step["blocks"] - 1) + ["tool_use" if step["tool"] else "text"]
            for i, kind in enumerate(kinds):
                block = {"type": kind}
                if kind == "tool_use":
                    last_tool_id = f"tu_{rid}"
                    block.update(id=last_tool_id, input=step["tool_input"],
                                 name=step["tool"] if isinstance(step["tool"], str) else "Bash")
                out.append({"type": "assistant", "requestId": rid, "agentId": agent_id,
                            "timestamp": ts(step["at"] + step["took"] * (i + 1) / len(kinds)),
                            "message": {"role": "assistant", "model": step["model"],
                                        "stop_reason": "tool_use" if step["tool"] else "end_turn",
                                        "usage": usage, "content": [block]}})
    return out


def use(s, which):
    """One use of a --savings result, A or B."""
    return next(u for u in s["uses"] if u["use"] == which)


class Fixture:
    """A temporary transcript root: <root>/<project>/<session>/subagents/agent-<id>.jsonl."""

    def __init__(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)

    def agent(self, agent_id, steps, agent_type="general-purpose", session="s1", extra=()):
        d = self.root / "project-a" / session / "subagents"
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"agent-{agent_id}.jsonl"
        body = [json.dumps(x) for x in lines_for(agent_id, steps)] + list(extra)
        path.write_text("\n".join(body) + "\n", encoding="utf-8")
        if agent_type is not None:
            (d / f"agent-{agent_id}.meta.json").write_text(
                json.dumps({"agentType": agent_type, "description": "synthetic"}))
        return path

    def session(self, session_id, steps, project="project-a"):
        """A main session's transcript: <root>/<project>/<session>.jsonl."""
        d = self.root / project
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{session_id}.jsonl"
        path.write_text("\n".join(json.dumps(x) for x in lines_for("main", steps)) + "\n",
                        encoding="utf-8")
        return path

    def run(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = rw.main(["--root", str(self.root), *args])
        return code, buf.getvalue()

    def summary(self, *args):
        code, out = self.run("--json", *args)
        assert code == 0
        return json.loads(out)

    def close(self):
        self.dir.cleanup()


def warm_agent():
    return [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 2_000),
            tool_result(23), req(24, 42_000, 1_000, tool=False)]


def tool_wait_agent():
    # a 12-minute tool call, then the context of 160k is written again
    return [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 120_000),
            tool_result(17 + 5 + 720), req(17 + 5 + 721, 30_000, 131_000)]


def resume_agent():
    # the agent ends its turn; 20 minutes later it is sent more work and rewrites 200k
    return [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 160_000, tool=False),
            message(17 + 1200), req(17 + 1201, 0, 201_000)]


class Parsing(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def tearDown(self):
        self.fx.close()

    def test_one_request_per_request_id(self):
        path = self.fx.agent("a1", [req(10, 0, 40_000, blocks=4), tool_result(16),
                                    req(17, 40_000, 2_000, blocks=3)])
        agent = rw.read_agent(path)
        self.assertEqual(len(agent["requests"]), 2)
        self.assertEqual(agent["requests"][0]["write_5m"], 40_000)
        self.assertEqual(agent["id"], "a1")
        self.assertEqual(agent["type"], "general-purpose")

    def test_start_is_the_api_request_line(self):
        path = self.fx.agent("a1", [req(10, 0, 40_000, took=8), tool_result(30),
                                    req(31, 40_000, 2_000)])
        a = rw.classify(rw.read_agent(path))
        second = a["requests"][1]
        self.assertEqual(second["start"], T0 + timedelta(seconds=31))
        self.assertEqual(second["gap_s"], 21.0)          # from the previous start, at 10 s
        self.assertEqual(second["idle_s"], 13.0)         # from the previous end, at 18 s

    def test_start_falls_back_to_the_last_line_before(self):
        path = self.fx.agent("a1", [req(10, 0, 40_000, api_line=False), tool_result(30),
                                    req(31, 40_000, 2_000, api_line=False)])
        a = rw.classify(rw.read_agent(path))
        self.assertEqual(a["requests"][1]["start"], T0 + timedelta(seconds=30))

    def test_bad_lines_and_synthetic_messages_are_skipped(self):
        synthetic = json.dumps({"type": "assistant", "timestamp": ts(500), "requestId": "x",
                                "message": {"model": "<synthetic>", "usage": {}}})
        path = self.fx.agent("a1", warm_agent(), extra=["{not json", "[1, 2]", synthetic])
        agent = rw.read_agent(path)
        self.assertEqual(len(agent["requests"]), 3)
        self.assertEqual(agent["bad_lines"], 2)

    def test_missing_meta_gives_unknown_type(self):
        path = self.fx.agent("a1", warm_agent(), agent_type=None)
        self.assertIsNone(rw.read_agent(path)["type"])

    def test_write_without_split_counts_as_5_minutes(self):
        path = self.fx.agent("a1", [req(10, 0, 40_000)])
        text = path.read_text().replace(', "cache_creation": {"ephemeral_5m_input_tokens": 40000, '
                                        '"ephemeral_1h_input_tokens": 0}', "")
        path.write_text(text)
        r = rw.read_agent(path)["requests"][0]
        self.assertEqual((r["write_5m"], r["write_1h"]), (40_000, 0))

    def test_model_key(self):
        self.assertEqual(rw.model_key("claude-opus-5-5"), "opus-5-5")
        self.assertEqual(rw.model_key("claude-sonnet-5-5-20301101"), "sonnet-5-5")
        self.assertEqual(rw.model_key("claude-opus-5-5[1m]"), "opus-5-5")

    def test_a_time_with_an_offset_is_converted_to_utc(self):
        self.assertEqual(rw.parse_time("2030-01-07T02:00:00+02:00"),
                         datetime(2030, 1, 7, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(rw.parse_time("2030-01-06T19:00:00-05:00"),
                         datetime(2030, 1, 7, 0, 0, tzinfo=timezone.utc))

    def test_a_date_or_naive_time_is_utc_whatever_the_local_zone(self):
        if not hasattr(time, "tzset"):
            self.skipTest("time.tzset is not available here")
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Asia/Kolkata"
        time.tzset()
        try:
            utc_midnight = datetime(2030, 1, 7, 0, 0, tzinfo=timezone.utc)
            self.assertEqual(rw.parse_time("2030-01-07"), utc_midnight)
            self.assertEqual(rw.parse_time("2030-01-07T00:00:00"), utc_midnight)
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

    def test_a_request_that_got_no_response_does_not_move_the_start(self):
        # An api-request line with no response, then a retry: the retry's line is the start.
        path = self.fx.agent("a1", [req(10, 0, 40_000), tool_result(16), api_request(17),
                                    req(30, 40_000, 2_000)])
        a = rw.classify(rw.read_agent(path))
        self.assertEqual(len(a["requests"]), 2)
        self.assertEqual(a["requests"][1]["start"], T0 + timedelta(seconds=30))
        self.assertEqual(a["requests"][1]["gap_s"], 20.0)

    def test_an_unreadable_transcript_is_marked(self):
        d = self.fx.root / "project-a" / "s1" / "subagents" / "agent-broken.jsonl"
        d.mkdir(parents=True)
        agent = rw.read_agent(d)
        self.assertTrue(agent["unreadable"])
        self.assertEqual(agent["requests"], [])
        self.assertFalse(rw.read_agent(self.fx.agent("a1", warm_agent()))["unreadable"])

    def test_tags_keep_no_content(self):
        self.assertEqual(rw._tag("<task-notification>secret"), "<task-notification>")
        self.assertEqual(rw._tag("[SYSTEM NOTIFICATION - NOT USER INPUT] secret"),
                         "[SYSTEM NOTIFICATION - NOT USER INPUT]")
        self.assertEqual(rw._tag("[Fix the secret login bug] now"), rw.BRACKET)
        self.assertEqual(rw._tag("  [secret]"), rw.BRACKET)
        self.assertEqual(rw._tag("<secret thing to do"), "text")
        self.assertEqual(rw._tag("secret plain text"), "text")


class Rewrites(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def tearDown(self):
        self.fx.close()

    def classified(self, steps, **kw):
        return rw.classify(rw.read_agent(self.fx.agent("a1", steps)), **kw)["requests"]

    def test_warm_agent_has_none(self):
        self.assertFalse(any(r["rewrite"] for r in self.classified(warm_agent())))

    def test_tool_wait(self):
        last = self.classified(tool_wait_agent())[-1]
        self.assertTrue(last["rewrite"])
        self.assertEqual(last["cause"], rw.TOOL_WAIT)
        self.assertEqual(last["gap_s"], 721.0 + 5)       # 17 -> 743
        self.assertEqual(last["idle_s"], 721.0)          # previous end at 22 s

    def test_resume(self):
        last = self.classified(resume_agent())[-1]
        self.assertTrue(last["rewrite"])
        self.assertEqual(last["cause"], rw.RESUME)
        self.assertEqual(last["gap_s"], 1201.0)

    def test_resume_after_a_hand_back_tool_is_a_resume(self):
        # The agent hands back to its manager with a tool call whose result is immediate; the
        # manager sends more work 15 minutes later. Waited on: the message, not the tool.
        steps = [req(10, 0, 40_000), tool_result(16),
                 req(17, 40_000, 160_000, tool="SubagentHandback"),
                 tool_result(22.2), message(17 + 900, text="more work", meta=True),
                 req(17 + 901, 0, 201_000)]
        last = self.classified(steps)[-1]
        self.assertTrue(last["rewrite"])
        self.assertEqual(last["cause"], rw.RESUME)

    def test_a_reminder_beside_a_tool_result_keeps_it_a_tool_wait(self):
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 120_000),
                 tool_result(742), message(742.5, text="reminder", meta=True),
                 req(743, 30_000, 131_000)]
        self.assertEqual(self.classified(steps)[-1]["cause"], rw.TOOL_WAIT)

    def test_long_request(self):
        # The previous request ran 7 minutes and the agent went on at once: the request
        # outlived its own cache, which counts from the request's start.
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 120_000, took=420),
                 tool_result(17 + 420.4), req(17 + 421, 30_000, 131_000)]
        last = self.classified(steps)[-1]
        self.assertTrue(last["rewrite"])
        self.assertEqual(last["cause"], rw.LONG_REQUEST)
        self.assertLessEqual(last["idle_s"], 1)

    def test_a_quick_resume_after_a_longer_request_is_a_resume(self):
        # The previous request ran 90 s and the message came 2 s after it: it ran longer than
        # the agent sat idle, but the gap (93 s) is inside the 5-minute lifetime.
        steps = [req(10, 0, 40_000), tool_result(16),
                 req(17, 40_000, 160_000, tool=False, took=90),
                 message(17 + 92), req(17 + 93, 0, 201_000)]
        last = self.classified(steps)[-1]
        self.assertTrue(last["rewrite"])
        self.assertEqual(last["gap_s"], 93.0)
        self.assertEqual(last["cause"], rw.RESUME)

    def test_a_quick_tool_result_after_a_longer_request_is_a_tool_wait(self):
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 120_000, took=100),
                 tool_result(17 + 102), req(17 + 103, 30_000, 131_000)]
        last = self.classified(steps)[-1]
        self.assertTrue(last["rewrite"])
        self.assertEqual(last["cause"], rw.TOOL_WAIT)

    def test_a_long_request_needs_the_gap_to_reach_the_lifetime(self):
        # took 284 s, tool result at once: gap 285 s, under 300 s -> not a long request;
        # took 300 s: gap 301 s -> a long request.
        def steps(took):
            return [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 120_000, took=took),
                    tool_result(17 + took + 0.5), req(17 + took + 1, 30_000, 131_000)]
        self.assertEqual(self.classified(steps(284))[-1]["cause"], rw.TOOL_WAIT)
        self.assertEqual(self.classified(steps(300))[-1]["cause"], rw.LONG_REQUEST)

    def test_a_1_hour_agent_has_a_1_hour_lifetime_for_long_requests(self):
        # A 7-minute request does not outlive a 1-hour cache; a 61-minute one does.
        def steps(took):
            return [req(10, 0, 0, write_1h=40_000), tool_result(16),
                    req(17, 40_000, 0, write_1h=120_000, took=took),
                    tool_result(17 + took + 0.5), req(17 + took + 1, 30_000, 0, write_1h=131_000)]
        last = self.classified(steps(420))[-1]
        self.assertEqual(last["lifetime_s"], 3600)
        self.assertTrue(last["rewrite"])
        self.assertEqual(last["cause"], rw.TOOL_WAIT)
        self.assertEqual(self.classified(steps(3660))[-1]["cause"], rw.LONG_REQUEST)

    def test_the_first_requests_lifetime_is_5_minutes(self):
        reqs = self.classified(warm_agent())
        self.assertEqual({r["lifetime_s"] for r in reqs}, {300})

    def test_rewritten_tokens_leave_out_the_new_tail(self):
        # 160k cached; the resume adds a 100k message and writes 260k with nothing read: 160k
        # were written again, 100k are the tail a warm request would also write.
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 120_000, tool=False),
                 message(17 + 1200), req(17 + 1201, 0, 260_000)]
        last = self.classified(steps)[-1]
        self.assertTrue(last["rewrite"])
        self.assertEqual(last["rewritten"], 160_000)
        # part of the prefix read: 20k read, 140k missed
        steps[-1] = req(17 + 1201, 20_000, 240_000)
        self.assertEqual(self.classified(steps)[-1]["rewritten"], 140_000)

    def test_a_notification_is_read_from_the_raw_text(self):
        # A tag with attributes is not kept by _tag, but the message is still a notification.
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 160_000, tool=False),
                 message(17 + 500, text='<task-notification id="x">done</task-notification>',
                         meta=True),
                 req(17 + 501, 0, 201_000)]
        last = self.classified(steps)[-1]
        self.assertEqual(last["cause"], rw.NOTIFICATION)
        self.assertEqual(last["events"][-1]["tag"], "text")

    def test_a_bracketed_message_from_the_manager_is_a_resume(self):
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 160_000, tool=False),
                 message(17 + 500, text="[Fix the login bug] now"),
                 req(17 + 501, 0, 201_000)]
        self.assertEqual(self.classified(steps)[-1]["cause"], rw.RESUME)

    def test_system_notification_after_the_turn_ended(self):
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 160_000, tool=False),
                 message(17 + 500, text="[SYSTEM NOTIFICATION - NOT USER INPUT] done",
                         meta=True),
                 req(17 + 501, 0, 201_000)]
        last = self.classified(steps)[-1]
        self.assertTrue(last["rewrite"])
        self.assertEqual(last["cause"], rw.NOTIFICATION)

    def test_large_tool_result_is_not_cold(self):
        # 150k written, but the whole previous prefix (42k) was read: a big file, not a miss
        reqs = self.classified([req(10, 0, 40_000), tool_result(16), req(17, 40_000, 2_000),
                                tool_result(20), req(21, 42_000, 150_000)])
        self.assertFalse(reqs[-1]["rewrite"])
        self.assertTrue(reqs[-1]["large_write"])

    def test_threshold_is_an_option(self):
        steps = [req(10, 0, 30_000), tool_result(16), req(17, 30_000, 50_000),
                 tool_result(700), req(701, 0, 81_000)]
        self.assertFalse(self.classified(steps)[-1]["rewrite"])
        self.assertTrue(self.classified(steps, min_write=50_000)[-1]["rewrite"])

    def test_first_request_is_never_a_rewrite(self):
        self.assertFalse(self.classified([req(10, 0, 300_000)])[0]["rewrite"])

    def test_cold_after_a_short_pause_is_counted(self):
        # the docs/TODO.md case: a pause under 5 minutes that still finds the cache cold
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 120_000),
                 tool_result(200), req(201, 20_000, 141_000)]
        last = self.classified(steps)[-1]
        self.assertTrue(last["rewrite"])
        self.assertLess(last["gap_s"], 300)


class Summary(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.prices = rw.Prices(thresholds.load())

    def tearDown(self):
        self.fx.close()

    def window(self, *args):
        return self.fx.summary(*args)["windows"]

    def test_costs_by_hand(self):
        self.fx.agent("a1", resume_agent())
        s = self.window()[0]
        self.assertEqual(s["agents"], 1)
        self.assertEqual(s["requests"], 3)
        self.assertEqual(s["rewrites"], 1)
        # 200k were cached before the resume; the 1k beyond is the new tail
        self.assertEqual(s["rewrite_tokens"], 200_000)
        self.assertAlmostEqual(s["rewrite_usd"], 200_000 * W5 * USD)
        self.assertAlmostEqual(s["avoidable_usd"], 200_000 * (W5 - R) * USD)
        writes = 40_000 + 160_000 + 201_000
        reads = 40_000
        self.assertEqual(s["write_tokens"], writes)
        self.assertAlmostEqual(s["input_usd"], (3 * 3 + R * reads + W5 * writes) * USD)
        self.assertAlmostEqual(s["output_usd"], 3 * 100 * O * USD)
        self.assertAlmostEqual(s["rewrite_share_of_writes"], 200_000 / writes)
        self.assertEqual((s["rewrite_list"][0]["tokens"], s["rewrite_list"][0]["written"]),
                         (200_000, 201_000))
        self.assertEqual(s["by_cause"], {rw.TOOL_WAIT: 0, rw.RESUME: 1, rw.NOTIFICATION: 0,
                                         rw.LONG_REQUEST: 0, rw.OTHER: 0})

    def test_gaps_and_causes_across_agents(self):
        self.fx.agent("a1", tool_wait_agent())
        self.fx.agent("a2", resume_agent())
        self.fx.agent("a3", warm_agent())
        s = self.window()[0]
        self.assertEqual(s["agents"], 3)
        self.assertEqual(s["rewrites"], 2)
        self.assertEqual(s["by_cause"][rw.TOOL_WAIT], 1)
        self.assertEqual(s["by_cause"][rw.RESUME], 1)
        self.assertEqual(s["gap_min_s"], 726.0)
        self.assertEqual(s["gap_max_s"], 1201.0)
        self.assertEqual(s["gap_median_s"], (726.0 + 1201.0) / 2)
        self.assertEqual(s["under_5_minutes"], 0)
        self.assertEqual([r["agent"] for r in s["rewrite_list"]], ["a1", "a2"])

    def test_split_puts_each_request_in_its_window(self):
        self.fx.agent("a1", resume_agent())                       # all on day 0
        later = [dict(step, at=step["at"] + 86_400) for step in tool_wait_agent()]
        self.fx.agent("a2", later)                                # all on day 1
        day1 = (T0 + timedelta(days=1)).date().isoformat()
        before, after = self.window("--since", T0.date().isoformat(), "--split", day1)
        self.assertEqual((before["agents"], before["rewrites"]), (1, 1))
        self.assertEqual(before["by_cause"][rw.RESUME], 1)
        self.assertEqual((after["agents"], after["rewrites"]), (1, 1))
        self.assertEqual(after["by_cause"][rw.TOOL_WAIT], 1)

    def test_an_agent_across_the_split_counts_in_both(self):
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 160_000, tool=False),
                 message(86_400), req(86_401, 0, 201_000)]
        self.fx.agent("a1", steps)
        day1 = (T0 + timedelta(days=1)).date().isoformat()
        before, after = self.window("--split", day1)
        self.assertEqual((before["agents"], before["rewrites"]), (1, 0))
        self.assertEqual((after["agents"], after["requests"], after["rewrites"]), (1, 1, 1))

    def test_until_is_exclusive(self):
        self.fx.agent("a1", warm_agent())
        self.assertEqual(self.window("--until", T0.date().isoformat())[0]["agents"], 0)
        self.assertEqual(self.window("--since", T0.date().isoformat())[0]["agents"], 1)

    def test_relay_and_one_hour_writes(self):
        relay = [req(10, 0, 0, write_1h=40_000), tool_result(16),
                 req(17, 40_000, 0, write_1h=3_000, tool=False),
                 message(17 + 1800), req(17 + 1801, 43_000, 0, write_1h=500)]
        self.fx.agent("r1", relay, agent_type="embers:relay")
        self.fx.agent("a1", warm_agent())
        s = self.window()[0]
        self.assertEqual(s["relay_agents"], 1)
        self.assertEqual(s["relay_requests"], 3)
        self.assertEqual(s["relay_requests_writing"], 3)
        self.assertEqual(s["relay_requests_writing_1h"], 3)
        self.assertEqual(s["relay_rewrites"], 0)
        self.assertEqual(s["agents_writing_1h"], 1)
        self.assertEqual(s["write_1h_tokens"], 43_500)

    def test_a_cold_1_hour_rewrite_is_priced_at_the_1_hour_write(self):
        steps = [req(10, 0, 0, write_1h=40_000), tool_result(16),
                 req(17, 40_000, 0, write_1h=160_000, tool=False),
                 message(17 + 4000), req(17 + 4001, 0, 0, write_1h=201_000)]
        self.fx.agent("r1", steps, agent_type="embers:relay")
        s = self.window()[0]
        self.assertEqual(s["relay_rewrites"], 1)
        self.assertAlmostEqual(s["rewrite_usd"], 200_000 * W1 * USD)
        self.assertAlmostEqual(s["avoidable_usd"], 200_000 * (W1 - R) * USD)

    def test_the_new_tail_is_not_avoidable(self):
        # the review's case: 160k cached, 260k written on the resume, 160k of it rewritten
        self.fx.agent("a1", [req(10, 0, 40_000), tool_result(16),
                             req(17, 40_000, 120_000, tool=False),
                             message(17 + 1200), req(17 + 1201, 0, 260_000)])
        s = self.window()[0]
        self.assertEqual(s["rewrite_tokens"], 160_000)
        self.assertAlmostEqual(s["rewrite_usd"], 160_000 * W5 * USD)
        self.assertAlmostEqual(s["avoidable_usd"], 160_000 * (W5 - R) * USD)

    def test_each_request_priced_at_its_model(self):
        self.fx.agent("a1", [req(10, 0, 100_000, model="claude-sonnet-5-5")])
        s = self.window()[0]
        self.assertAlmostEqual(s["input_usd"], (3 + W5 * 100_000) * 2.0 / 1e6)

    def test_reads_priced_at_each_models_own_read_rate(self):
        # Fable 5.2 reads at 0.025 and Haiku 5.5 at 0.1, not the default model's 0.05.
        for model, base, read in (("claude-fable-5-2", 8.0, 0.025), ("claude-haiku-5-5", 0.5, 0.1)):
            with self.subTest(model=model):
                fx = Fixture()
                try:
                    fx.agent("a1", [req(10, 0, 100_000, model=model), tool_result(16),
                                    req(17, 100_000, 1_000, model=model)])
                    s = fx.summary()["windows"][0]
                    self.assertAlmostEqual(
                        s["input_usd"], (3 + W5 * 100_000 + 3 + read * 100_000 + W5 * 1_000)
                        * base / 1e6)
                finally:
                    fx.close()

    def test_window_bounds_at_the_exact_instant(self):
        # One request a second before midnight UTC of 2030-01-08 and one exactly at it.
        midnight = 86_400 - 9 * 3_600                      # T0 is 09:00 on 2030-01-07
        self.fx.agent("a1", [req(10, 0, 40_000), tool_result(16),
                             req(midnight - 1, 40_000, 1_000, took=0.5),
                             tool_result(midnight - 0.2), req(midnight, 41_000, 1_000)])
        day1 = "2030-01-08"
        before, after = self.window("--split", day1)
        self.assertEqual((before["requests"], after["requests"]), (2, 1))
        self.assertEqual(self.window("--since", day1)[0]["requests"], 1)
        self.assertEqual(self.window("--until", day1)[0]["requests"], 2)
        self.assertEqual(self.window("--since", "2030-01-08T00:00:00Z")[0]["requests"], 1)

    def test_a_since_with_an_offset_is_read_in_utc(self):
        # 11:00+02:00 is 09:00Z, before the warm agent's requests at 09:00:10 and after.
        self.fx.agent("a1", warm_agent())
        self.assertEqual(self.window("--since", "2030-01-07T11:00:00+02:00")[0]["requests"], 3)
        self.assertEqual(self.window("--until", "2030-01-07T11:00:00+02:00")[0]["requests"], 0)
        self.assertEqual(self.window("--since", "2030-01-07T04:00:20-05:00")[0]["requests"], 1)

    def test_under_5_minutes_counts_gaps_below_300_s(self):
        for gap, agent_id in ((299, "a1"), (300, "a2"), (301, "a3")):
            self.fx.agent(agent_id, [req(10, 0, 40_000), tool_result(16),
                                     req(17, 40_000, 160_000, tool=False),
                                     message(17 + gap - 1), req(17 + gap, 0, 201_000)])
        s = self.window()[0]
        self.assertEqual(s["rewrites"], 3)
        self.assertEqual(s["under_5_minutes"], 1)
        self.assertEqual(s["gap_min_s"], 299.0)

    def test_unknown_model_priced_at_the_default_and_named(self):
        self.fx.agent("a1", [req(10, 0, 100_000, model="claude-future-9")])
        out = self.fx.summary()
        self.assertEqual(out["unknown_models"], ["claude-future-9"])
        self.assertAlmostEqual(out["windows"][0]["input_usd"], (3 + W5 * 100_000) * USD)

    def test_breakeven_share_is_the_math_page_value(self):
        self.assertAlmostEqual(self.prices.breakeven_share(), 0.75 / (0.75 + 1.2))


class Command(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def tearDown(self):
        self.fx.close()

    def test_table_side_by_side(self):
        self.fx.agent("a1", resume_agent())
        day1 = (T0 + timedelta(days=1)).date().isoformat()
        code, out = self.fx.run("--since", T0.date().isoformat(), "--split", day1, "--list")
        self.assertEqual(code, 0)
        self.assertIn(f"{T0.date().isoformat()} .. {day1}", out)
        self.assertIn(f"{day1} .. now", out)
        row = next(line for line in out.splitlines() if line.startswith("cold rewrites"))
        self.assertEqual(row.split()[-2:], ["1", "0"])
        self.assertIn("agent a1", out)
        self.assertIn("resume", out)

    def test_detail_names_the_tool_and_the_gap_without_content(self):
        steps = [req(10, 0, 40_000), tool_result(16),
                 req(17, 40_000, 160_000, tool="Agent",
                     tool_input={"prompt": "secret brief", "run_in_background": False}),
                 tool_result(17 + 600, text="secret result"),
                 message(17 + 601, text="<task-notification>secret</task-notification>"),
                 req(17 + 602, 0, 201_000)]
        self.fx.agent("a1", steps)
        code, out = self.fx.run("--detail")
        self.assertEqual(code, 0)
        self.assertIn("tool calls: Agent background=False, ended the turn: no", out)
        self.assertIn("previous request: ran 0.1 min, 100 output tokens", out)
        self.assertIn("tool result Agent", out)
        self.assertIn("message <task-notification>", out)
        self.assertNotIn("secret", out)
        r = self.fx.summary()["windows"][0]["rewrite_list"][0]
        self.assertEqual([e["kind"] for e in r["events"]], ["tool result", "message"])
        self.assertEqual(r["events"][0]["after_s"], 600 - 5)   # previous response ended at 22 s
        self.assertFalse(r["prev_ended_turn"])

    def test_detail_and_json_print_no_content_of_a_bracketed_message(self):
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 160_000, tool=False),
                 message(17 + 600, text="[Fix the secret login bug] please"),
                 req(17 + 601, 0, 201_000),
                 message(17 + 1300, text="[SYSTEM NOTIFICATION - NOT USER INPUT] secret job",
                         meta=True),
                 req(17 + 1301, 0, 202_000)]
        self.fx.agent("a1", steps)
        code, out = self.fx.run("--detail")
        self.assertEqual(code, 0)
        self.assertIn(f"message {rw.BRACKET}", out)
        self.assertIn("meta message [SYSTEM NOTIFICATION - NOT USER INPUT]", out)
        self.assertNotIn("secret", out)
        self.assertNotIn("Fix", out)
        _, js = self.fx.run("--json")
        self.assertNotIn("secret", js)
        self.assertNotIn("Fix", js)

    def test_an_unreadable_transcript_is_reported(self):
        self.fx.agent("a1", warm_agent())
        broken = self.fx.root / "project-a" / "s1" / "subagents" / "agent-broken.jsonl"
        broken.mkdir()
        out = self.fx.summary()
        self.assertEqual(out["unreadable_transcripts"], 1)
        self.assertEqual(out["windows"][0]["agents"], 1)
        _, table = self.fx.run()
        self.assertIn("1 transcript could not be read", table)
        self.fx.close()
        self.fx = Fixture()
        self.fx.agent("a1", warm_agent())
        _, table = self.fx.run()
        self.assertNotIn("could not be read", table)
        self.assertEqual(self.fx.summary()["unreadable_transcripts"], 0)

    def test_detail_flags_an_interrupted_tool_result(self):
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 160_000),
                 tool_result(17 + 900, text="[Request interrupted by user for tool use]",
                             error=True),
                 message(17 + 901), req(17 + 902, 0, 201_000)]
        self.fx.agent("a1", steps)
        _, out = self.fx.run("--detail")
        self.assertIn("tool result Bash (error, interrupted)", out)

    def test_empty_root_still_exits_0(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, out = self.fx.run()
        self.assertEqual(code, 0)
        self.assertIn("no subagent transcripts", err.getvalue())
        self.assertIn("subagents seen", out)

    def test_split_outside_the_window_is_refused(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            rw.main(["--root", str(self.fx.root), "--since", "2030-01-07", "--split", "2030-01-01"])

    def test_only_subagent_transcripts_are_read(self):
        self.fx.agent("a1", warm_agent())
        main_session = self.fx.root / "project-a" / "s1.jsonl"
        main_session.write_text(json.dumps(lines_for("main", resume_agent())[1]) + "\n")
        self.assertEqual(self.fx.summary()["windows"][0]["agents"], 1)


# --- with and without Embers ---------------------------------------------------------------------

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hooks"))
import rules  # noqa: E402

RULE_TEXT = rules.waiting_rule(rules.FALLBACK)  # the text the hook injects


def hook_context(text=RULE_TEXT, event="SubagentStart"):
    """The line Claude Code writes for the context a SubagentStart hook added."""
    return json.dumps({"type": "attachment", "timestamp": ts(1), "attachment": {
        "type": "hook_additional_context", "content": [text], "hookName": event,
        "toolUseID": "t1", "hookEvent": event}})


def hook_run(text=RULE_TEXT):
    """The line Claude Code writes for the hook's run, the rule in its stdout."""
    stdout = json.dumps({"hookSpecificOutput": {"hookEventName": "SubagentStart",
                                                "additionalContext": text}})
    return json.dumps({"type": "attachment", "timestamp": ts(1), "attachment": {
        "type": "hook_success", "hookName": "SubagentStart:general-purpose",
        "hookEvent": "SubagentStart", "content": "", "stdout": stdout,
        "stderr": "embers: general-purpose cache 5m\n", "exitCode": 0}})


def relay_agent(resume_after=1800):
    # a relay: 1-hour writes, its turn ends, work comes back after `resume_after` seconds and
    # finds the whole prefix (43k) in the cache
    return [req(10, 0, 0, write_1h=40_000), tool_result(16),
            req(17, 40_000, 0, write_1h=3_000, tool=False),
            message(17 + resume_after - 1), req(17 + resume_after, 43_000, 0, write_1h=500)]


def notification_agent(gap=501):
    # the agent ends its turn to wait for a job; the job's notice wakes it `gap` s later, cold
    return [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 160_000, tool=False),
            message(17 + gap - 1, text="[SYSTEM NOTIFICATION - NOT USER INPUT] done", meta=True),
            req(17 + gap, 0, 201_000)]


POLL_INPUT = {"command": "timeout 170 bash -c 'until test -f /tmp/secret.done; do sleep 15; "
                         "done'; echo rc=$?", "timeout": 200000}


def poll_agent(polls=3, every=175):
    # an agent with the rule: a request that starts a job, then `polls` requests that each wait
    # in the rule's form, `every` s apart; the request after them reads the whole context
    steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 160_000, tool_input=POLL_INPUT)]
    t, context = 17, 200_000
    for _ in range(polls - 1):
        t += every
        steps += [tool_result(t - 1), req(t, context, 300, tool_input=POLL_INPUT)]
        context += 300
    t += every
    return steps + [tool_result(t - 1), req(t, context, 1_000, tool=False)]


class Polls(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def tearDown(self):
        self.fx.close()

    def test_a_wait_in_the_rules_form_is_a_poll(self):
        steps = [req(10, 0, 40_000, tool_input=POLL_INPUT), tool_result(16),
                 req(17, 40_000, 1_000, tool_input={"command": "sleep 15; tail -3 log"}),
                 tool_result(20),
                 req(21, 41_000, 1_000, tool="Grep", tool_input=POLL_INPUT), tool_result(22),
                 req(23, 42_000, 1_000, tool=False)]
        reqs = rw.read_agent(self.fx.agent("a1", steps))["requests"]
        self.assertEqual([r["poll"] for r in reqs], [True, False, False, False])

    def test_the_command_is_never_kept(self):
        self.fx.agent("a1", poll_agent(), extra=[hook_context()])
        agent = rw.read_agent(next(self.fx.root.glob("**/agent-a1.jsonl")))
        self.assertNotIn("secret.done", json.dumps(agent, default=str))
        for args in (["--json"], ["--detail"], ["--savings"], ["--savings", "--json"]):
            with self.subTest(args=args):
                _, out = self.fx.run(*args)
                self.assertNotIn("secret.done", out)


class Detection(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def tearDown(self):
        self.fx.close()

    def read(self, extra=(), agent_type="general-purpose"):
        return rw.read_agent(self.fx.agent("a1", warm_agent(), agent_type, extra=extra))

    def test_the_mark_is_the_waiting_rules_first_words(self):
        self.assertTrue(rules.waiting_rule(rules.FALLBACK).startswith(rw.EMBERS_RULE_MARK))

    def test_the_hooks_added_context_marks_the_agent(self):
        self.assertTrue(self.read([hook_context()])["embers_rule"])
        self.assertTrue(self.read([hook_run()])["embers_rule"])
        self.assertFalse(self.read()["embers_rule"])

    def test_a_brief_quoting_the_rule_does_not(self):
        brief = json.dumps({"type": "user", "timestamp": ts(1),
                            "message": {"role": "user", "content": RULE_TEXT}})
        self.assertFalse(self.read([brief])["embers_rule"])

    def test_another_hook_or_another_text_does_not(self):
        self.assertFalse(self.read([hook_context(event="SessionStart")])["embers_rule"])
        self.assertFalse(self.read([hook_context(text="another plugin's rule")])["embers_rule"])

    def test_on_by_the_rule_or_the_relay_type(self):
        for extra, agent_type, on in (([hook_context()], "general-purpose", True),
                                      ((), "embers:relay", True),
                                      ((), "general-purpose", False),
                                      ((), None, False)):
            with self.subTest(agent_type=agent_type, rule=bool(extra)):
                fx = Fixture()
                try:
                    agent = rw.read_agent(fx.agent("a1", warm_agent(), agent_type, extra=extra))
                    parts = rw.embers_parts(agent)
                    self.assertEqual([(p_on, len(r)) for p_on, r in parts], [(on, 3)])
                finally:
                    fx.close()
        agent = self.read((), "my-relay")
        self.assertTrue(rw.embers_parts(agent, relay_type="my-relay")[0][0])

    def test_dates_decide_alone_and_split_an_agent(self):
        # requests at 10, 17 and 24 s; Embers on from 15 s: the first is off, the other two on,
        # though the transcript holds the rule
        agent = self.read([hook_context()])
        parts = rw.embers_parts(agent, ranges=[(T0 + timedelta(seconds=15), None)])
        self.assertEqual([(on, len(r)) for on, r in parts], [(True, 2), (False, 1)])
        parts = rw.embers_parts(agent, ranges=[(None, T0), (T0 + timedelta(days=1), None)])
        self.assertEqual([(on, len(r)) for on, r in parts], [(False, 3)])

    def test_the_window_applies(self):
        agent = self.read([hook_context()])
        self.assertEqual(rw.embers_parts(agent, since=T0 + timedelta(seconds=20))[0][1],
                         agent["requests"][2:])
        self.assertEqual(rw.embers_parts(agent, until=T0), [])


class Counterfactual(unittest.TestCase):
    """Each rule of the cost model on one agent, priced by hand (Opus 5.5)."""

    def setUp(self):
        self.fx = Fixture()
        self.prices = rw.Prices(thresholds.load())

    def tearDown(self):
        self.fx.close()

    def reqs(self, steps, agent_type="general-purpose"):
        return rw.classify(rw.read_agent(self.fx.agent("a1", steps, agent_type)))["requests"]

    def with_embers(self, steps):
        return rw.with_embers(self.reqs(steps), self.prices, 3600, 170,
                              {"tail_tokens": 300, "output_tokens": 150})

    def test_sent_back_under_the_hour_becomes_a_relay_that_reads(self):
        # writes 40k + 160k + 201k, all at the 1-hour price; the resume's 200k rewritten
        # tokens are read instead, its 1k tail written
        reqs = self.reqs(resume_agent())
        d = self.with_embers(resume_agent())
        self.assertTrue(d["relay"])
        self.assertEqual(d["relay_rewrites_read"], 1)
        self.assertAlmostEqual(d["relay_1h_usd"], (W1 - W5) * 401_000 * USD)
        self.assertAlmostEqual(d["relay_read_usd"], (W1 - R) * 200_000 * USD)
        measured = sum(self.prices.input_cost(r) for r in reqs)
        self.assertAlmostEqual(measured + d["change_usd"],
                               (9 + R * (40_000 + 200_000) + W1 * (40_000 + 160_000 + 1_000)) * USD)

    def test_sent_back_past_the_hour_stays_cold_at_the_1_hour_price(self):
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 160_000, tool=False),
                 message(17 + 3999), req(17 + 4000, 0, 201_000)]
        d = self.with_embers(steps)
        self.assertTrue(d["relay"])
        self.assertEqual(d["relay_rewrites_read"], 0)
        self.assertAlmostEqual(d["change_usd"], (W1 - W5) * 401_000 * USD)

    def test_a_notification_rewrite_is_polled_instead(self):
        # gap 501 s: ceil(501 / 170) - 1 = 2 polls, each reading the 200k context and writing
        # the poll's 300-token tail, with 150 output tokens
        d = self.with_embers(notification_agent(501))
        self.assertFalse(d["relay"])
        self.assertEqual((d["notifications_polled"], d["polls"]), (1, 2))
        self.assertAlmostEqual(d["notification_usd"], (W5 - R) * 200_000 * USD)
        self.assertAlmostEqual(d["poll_usd"], 2 * (R * 200_000 + W5 * 300 + O * 150) * USD)
        self.assertAlmostEqual(d["change_usd"], d["poll_usd"] - d["notification_usd"])
        self.assertEqual(self.with_embers(notification_agent(100))["polls"], 1)  # at least one

    def test_a_notification_in_an_agent_sent_back_goes_the_relay_way(self):
        steps = resume_agent() + [
            message(1300, text="<task-notification>done</task-notification>", meta=True),
            req(1301, 0, 202_000)]
        reqs = self.reqs(steps)
        self.assertEqual([r["cause"] for r in reqs if r["rewrite"]], [rw.RESUME, rw.NOTIFICATION])
        d = self.with_embers(steps)
        self.assertTrue(d["relay"])
        self.assertEqual((d["relay_rewrites_read"], d["notifications_polled"]), (2, 0))

    def test_only_a_cold_resume_makes_a_relay(self):
        # the agent ends its turn and is sent more work 2 minutes later, which reads warm
        steps = [req(10, 0, 40_000), tool_result(16), req(17, 40_000, 160_000, tool=False),
                 message(17 + 120), req(17 + 121, 200_000, 1_000)]
        reqs = self.reqs(steps)
        self.assertEqual((reqs[-1]["cause"], reqs[-1]["rewrite"]), (rw.RESUME, False))
        d = self.with_embers(steps)
        self.assertFalse(d["relay"])
        self.assertEqual(d["change_usd"], 0.0)

    def test_a_1_hour_agent_is_left_as_it_ran(self):
        # an agent of the user's own with a 1-hour cache: it ends its turn on a 2-hour job, and
        # the job's notice finds 300k cold; then it is sent work back past the hour, cold again.
        # Embers injects nothing into it and it has the relay's cache already: no change.
        steps = [req(10, 0, 0, write_1h=40_000), tool_result(16),
                 req(17, 40_000, 0, write_1h=260_000, tool=False),
                 message(17 + 7199, text="<task-notification>done</task-notification>",
                         meta=True),
                 req(17 + 7200, 0, 0, write_1h=301_000, tool=False),
                 message(17 + 7200 + 3999), req(17 + 7200 + 4000, 0, 0, write_1h=302_000)]
        reqs = self.reqs(steps)
        self.assertEqual([r["cause"] for r in reqs if r["rewrite"]],
                         [rw.NOTIFICATION, rw.RESUME])
        d = rw.with_embers(reqs, self.prices, 3600, 170,
                           {"tail_tokens": 300, "output_tokens": 150}, one_hour=True)
        self.assertEqual((d["relay"], d["one_hour"], d["polls"]), (False, True, 0))
        self.assertEqual(d["change_usd"], 0.0)
        self.fx.agent("own1h", steps, "my-1h-agent")
        off = use(self.fx.summary("--savings")["savings"], rw.USE_A)
        self.assertEqual((off["agents"], off["one_hour_agents"]), (2, 2))
        self.assertEqual((off["would_be_relays"], off["notifications_polled"]), (0, 0))
        self.assertEqual(off["change_usd"], 0.0)

    def test_a_tool_wait_rewrite_is_polled_instead(self):
        # the 12-minute tool call: gap 726 s from the call's request, ceil(727 / 170) - 1 = 4
        # polls, each reading the 130k rewritten (160k cached, 30k read), the rewrite avoided
        reqs = self.reqs(tool_wait_agent())
        self.assertEqual([r["cause"] for r in reqs if r["rewrite"]], [rw.TOOL_WAIT])
        d = self.with_embers(tool_wait_agent())
        self.assertEqual((d["tool_waits_polled"], d["notifications_polled"], d["polls"]),
                         (1, 0, 4))
        self.assertAlmostEqual(d["tool_wait_usd"], (W5 - R) * 130_000 * USD)
        self.assertAlmostEqual(d["poll_usd"], 4 * (R * 130_000 + W5 * 300 + O * 150) * USD)
        self.assertAlmostEqual(d["change_usd"], d["poll_usd"] - d["tool_wait_usd"])
        self.assertEqual(sorted((e[1], e[2]) for e in d["entries"]),
                         [(rw.PART_RULE, rw.COST), (rw.PART_RULE, rw.SAVED)])

    def test_the_relays_entries_split_the_change_into_premium_and_rewrites_read(self):
        # (w1 - w5) W - (w1 - r) X = (w1 - w5)(W - X) - (w5 - r) X
        d = self.with_embers(resume_agent())
        cost = sum(e[3] for e in d["entries"] if e[2] == rw.COST)
        saved = sum(e[3] for e in d["entries"] if e[2] == rw.SAVED)
        self.assertAlmostEqual(cost, (W1 - W5) * (401_000 - 200_000) * USD)
        self.assertAlmostEqual(saved, (W5 - R) * 200_000 * USD)
        self.assertAlmostEqual(cost - saved, d["change_usd"])
        self.assertEqual({e[1] for e in d["entries"]}, {rw.PART_RELAY})

    def test_other_rewrites_stay(self):
        long_request = [req(10, 0, 40_000), tool_result(16),
                        req(17, 40_000, 120_000, took=420), tool_result(17 + 420.4),
                        req(17 + 421, 30_000, 131_000)]
        for steps in (long_request, warm_agent()):
            with self.subTest(causes=[r["cause"] for r in self.reqs(steps) if r["rewrite"]]):
                self.assertEqual(self.with_embers(steps)["change_usd"], 0.0)

    def test_a_relay_without_embers_rewrites_after_5_minutes(self):
        reqs = self.reqs(relay_agent(1800), "embers:relay")
        d = rw.without_embers(reqs, self.prices, True)
        self.assertEqual(d["requests_cold"], 1)
        self.assertAlmostEqual(d["relay_1h_usd"], (W1 - W5) * 43_500 * USD)
        self.assertAlmostEqual(d["cold_usd"], (W5 - R) * 43_000 * USD)
        measured = sum(self.prices.input_cost(r) for r in reqs)
        self.assertAlmostEqual(measured + d["change_usd"],
                               (9 + R * 40_000 + W5 * (43_500 + 43_000)) * USD)

    def test_a_relay_gap_under_5_minutes_or_past_the_hour_changes_only_the_write_price(self):
        for gap in (200, 300, 3600, 4000):
            with self.subTest(gap=gap):
                fx = Fixture()
                try:
                    reqs = rw.classify(rw.read_agent(
                        fx.agent("r1", relay_agent(gap), "embers:relay")))["requests"]
                    d = rw.without_embers(reqs, self.prices, True)
                    self.assertEqual(d["requests_cold"], 0)
                    self.assertAlmostEqual(d["change_usd"], -(W1 - W5) * 43_500 * USD)
                finally:
                    fx.close()

    def test_a_relay_that_went_cold_anyway_is_not_counted_twice(self):
        steps = [req(10, 0, 0, write_1h=40_000), tool_result(16),
                 req(17, 40_000, 0, write_1h=160_000, tool=False),
                 message(17 + 1799), req(17 + 1800, 0, 0, write_1h=201_000)]
        d = rw.without_embers(self.reqs(steps, "embers:relay"), self.prices, True)
        self.assertEqual(d["requests_cold"], 0)

    def test_a_5_minute_agent_with_embers_is_left_as_it_ran(self):
        d = rw.without_embers(self.reqs(notification_agent()), self.prices, False)
        self.assertEqual((d["change_usd"], d["requests_cold"]), (0.0, 0))

    def test_without_the_rule_a_poll_chain_folds_into_one_wait_that_goes_cold(self):
        # polls at 17, 192 and 367 s; the request after them at 542 s, 525 s after the first
        # poll's request began: the two later polls go, and the request after finds the cache
        # gone, writing the 200.6k it read
        reqs = self.reqs(poll_agent(3, 175))
        self.assertEqual([r["poll"] for r in reqs], [False, True, True, True, False])
        self.assertFalse(any(r["rewrite"] for r in reqs))
        d = rw.without_embers(reqs, self.prices, False, rule=True)
        self.assertEqual((d["chains"], d["polls_removed"], d["chains_cold"]), (1, 2, 1))
        removed = sum(self.prices.input_cost(r) + self.prices.output_cost(r) for r in reqs[2:4])
        self.assertAlmostEqual(removed, (6 + R * (200_000 + 200_300) + W5 * 600 + O * 200) * USD)
        self.assertAlmostEqual(d["polls_removed_usd"], removed)
        self.assertAlmostEqual(d["chains_cold_usd"], (W5 - R) * 200_600 * USD)
        self.assertAlmostEqual(d["change_usd"], d["chains_cold_usd"] - removed)
        self.assertEqual(sorted((e[1], e[2]) for e in d["entries"]),
                         [(rw.PART_RULE, rw.COST)] * 2 + [(rw.PART_RULE, rw.SAVED)])

    def test_a_short_chain_only_loses_its_polls(self):
        # polls at 17 and 117 s, the request after at 217 s: under 5 minutes, still warm
        reqs = self.reqs(poll_agent(2, 100))
        d = rw.without_embers(reqs, self.prices, False, rule=True)
        self.assertEqual((d["chains"], d["polls_removed"], d["chains_cold"]), (1, 1, 0))
        self.assertAlmostEqual(d["change_usd"], -(self.prices.input_cost(reqs[2])
                                                  + self.prices.output_cost(reqs[2])))

    def test_a_single_poll_or_an_agent_without_the_rule_is_left_as_it_ran(self):
        for steps, rule, relay in ((poll_agent(1, 400), True, False),
                                   (poll_agent(3, 175), False, False),
                                   (poll_agent(3, 175), True, True)):
            with self.subTest(polls=sum(s.get("tool_input") == POLL_INPUT for s in steps),
                              rule=rule, relay=relay):
                d = rw.without_embers(self.reqs(steps), self.prices, relay, rule=rule)
                self.assertEqual((d["chains"], d["polls_removed_usd"], d["chains_cold_usd"]),
                                 (0, 0.0, 0.0))

    def test_a_chain_at_the_end_loses_its_polls_and_nothing_goes_cold(self):
        reqs = self.reqs(poll_agent(3, 175))[:-1]
        d = rw.without_embers(reqs, self.prices, False, rule=True)
        self.assertEqual((d["chains"], d["polls_removed"], d["chains_cold"]), (1, 2, 0))

    def test_poll_chains(self):
        flags = [False, True, True, False, True, False, True, True, True]
        self.assertEqual(rw.poll_chains([{"poll": f} for f in flags]),
                         [(1, 2), (4, 4), (6, 8)])
        self.assertEqual(rw.poll_chains([]), [])


class SavingsTable(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.prices = rw.Prices(thresholds.load())

    def tearDown(self):
        self.fx.close()

    def cost(self, agent_id):
        path = next(self.fx.root.glob(f"**/agent-{agent_id}.jsonl"))
        return sum(self.prices.input_cost(r)
                   for r in rw.classify(rw.read_agent(path))["requests"])

    def two_groups(self):
        # off: an agent sent work back and a warm one; on: a relay and a 5-minute agent with
        # the rule, a day later
        self.fx.agent("off1", resume_agent())
        self.fx.agent("off2", warm_agent())
        day = 86_400
        self.fx.agent("on1", [dict(s, at=s["at"] + day) for s in relay_agent(1800)],
                      "embers:relay")
        self.fx.agent("on2", [dict(s, at=s["at"] + day) for s in tool_wait_agent()],
                      extra=[hook_context()])

    def test_the_bills_by_hand(self):
        # use A, before Embers' first use (the relay's first request, a day later): the real
        # bill is the one without Embers; use B: the one with it. Both subtract Embers' text.
        self.two_groups()
        s = self.fx.summary("--savings")["savings"]
        a, b = use(s, rw.USE_A), use(s, rw.USE_B)
        self.assertEqual(s["detection"], "transcript")
        self.assertEqual(s["first_use"], (T0 + timedelta(days=1, seconds=10)).isoformat())
        self.assertEqual((a["real"], b["real"]), ("without", "with"))
        self.assertEqual((a["agents"], b["agents"]), (2, 2))
        self.assertEqual((a["would_be_relays"], b["relays"], b["with_rule"], b["ran_without"]),
                         (1, 1, 1, 0))
        a_measured = self.cost("off1") + self.cost("off2")
        b_measured = self.cost("on1") + self.cost("on2")
        a_change = ((W1 - W5) * 401_000 - (W1 - R) * 200_000) * USD
        b_change = ((W5 - R) * 43_000 - (W1 - W5) * 43_500) * USD
        # A: today's waiting rule added to both 5-minute agents; B: the copies the transcripts
        # carry (none before a request here: on2's hook line comes after them)
        a_own, b_own = (sum(u["own"]["usd"].values()) for u in (a, b))
        self.assertGreater(a_own, 0.0)
        self.assertEqual(a["own"]["usd"][rw.OWN_RULE], a_own)
        self.assertAlmostEqual(a["bill_usd"], a_measured)
        self.assertAlmostEqual(b["bill_usd"], b_measured)
        self.assertAlmostEqual(a["exact"]["without_usd"], a_measured)
        self.assertAlmostEqual(a["exact"]["with_usd"], a_measured + a_change + a_own)
        self.assertAlmostEqual(b["exact"]["with_usd"], b_measured)
        self.assertAlmostEqual(b["exact"]["without_usd"], b_measured + b_change - b_own)
        self.assertAlmostEqual(a["probabilistic"]["without_usd"], a_measured)
        self.assertAlmostEqual(b["probabilistic"]["with_usd"], b_measured)
        for u in (a, b):
            for key, total in (("exact", rw.TOTAL), ("probabilistic", rw.TOTAL_PROBABLE)):
                e = u[key]
                self.assertAlmostEqual(e["saved_usd"], e["without_usd"] - e["with_usd"])
                self.assertAlmostEqual(e["saved_usd"], u["parts"][total]["net_usd"])
                self.assertAlmostEqual(e["saved_share"], e["saved_usd"] / e["without_usd"])
            self.assertIsNone(u["exact"]["parts"]["guide"])

    def test_the_output_opens_with_the_answer_then_each_use(self):
        self.two_groups()
        s = self.fx.summary("--savings")["savings"]
        a, b = use(s, rw.USE_A), use(s, rw.USE_B)
        code, out = self.fx.run("--savings")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        usd = lambda x: f"${x:,.2f}"  # noqa: E731
        net = lambda x: ("+" if x >= 0.005 else "-" if x <= -0.005 else "") + usd(abs(x))  # noqa: E731
        money = lambda x: ("-" if x <= -0.005 else "") + usd(abs(x))  # noqa: E731
        self.assertTrue(lines[0].startswith("Window "))
        self.assertNotIn("Embers is a Claude Code plugin", out)
        opening = " ".join(lines[:3])
        self.assertIn("Embers was first used 2030-01-08 09:00 (its first subagent request): "
                      "before that is use A", opening)
        answer_a = (f"Use A, before Embers, start .. 2030-01-08 09:00: Embers would have saved "
                    f"{money(a['exact']['saved_usd'])} (exact) / "
                    f"{money(a['probabilistic']['saved_usd'])} (probabilistic) on a bill of "
                    f"{usd(a['bill_usd'])}")
        answer_b = (f"Use B, with Embers, 2030-01-08 09:00 .. now: Embers saved "
                    f"{money(b['exact']['saved_usd'])} (exact) / "
                    f"{money(b['probabilistic']['saved_usd'])} (probabilistic) on a bill of "
                    f"{usd(b['bill_usd'])}")
        self.assertLess(lines.index(answer_a), lines.index(answer_b))
        # then each use's table, under its title, its rows matching the figures
        for u, title, real in ((a, "Use A, before Embers, start .. 2030-01-08 09:00: what "
                                   "Embers would have cost and saved", "without"),
                               (b, "Use B, with Embers, 2030-01-08 09:00 .. now: what Embers "
                                   "cost and saved", "with")):
            start = lines.index(title)
            self.assertGreater(start, lines.index(answer_b))
            table = lines[start + 1:start + 10]
            self.assertEqual(table[0].split(), ["exact", "probabilistic"])
            ex, pr = u["exact"], u["probabilistic"]
            for line, label, cells in (
                    (table[1], f"bill without Embers{' (actual)' * (real == 'without')}",
                     [usd(ex["without_usd"]), usd(pr["without_usd"])]),
                    (table[2], f"bill with Embers{' (actual)' * (real == 'with')}",
                     [usd(ex["with_usd"]), usd(pr["with_usd"])]),
                    (table[3], "saved", [net(ex["saved_usd"]), net(pr["saved_usd"])]),
                    (table[5], "relay", [net(ex["parts"]["relay"]), net(pr["parts"]["relay"])]),
                    (table[6], "waiting rule", [net(ex["parts"]["waiting rule"]),
                                                net(pr["parts"]["waiting rule"])]),
                    (table[7], "guide", ["n/a", net(pr["parts"]["guide"])]),
                    (table[8], "Embers' own text", [net(ex["parts"]["own costs"]),
                                                    net(pr["parts"]["own costs"])])):
                with self.subTest(use=u["use"], row=label):
                    self.assertTrue(line.strip().startswith(label + " "))
                    self.assertEqual(line.strip()[len(label):].split()[:2], cells)
            # each part has its one-line explanation beside it
            self.assertIn(rw.SOURCE_NOTES[rw.PART_RELAY], table[5])
            self.assertIn(rw.SOURCE_NOTES[rw.PART_OWN], table[8])
        self.assertIn("  Embers' own text is an estimate here: today's texts, added to every "
                      "main session and subagent.", lines)
        # the legend comes last, and the default output keeps to plain words
        legend = lines.index("How to read it:")
        self.assertGreater(legend, lines.index(title))
        self.assertIn("  + = Embers saved money, - = it cost more than it saved; n/a = the exact "
                      "estimate cannot price this part.", lines[legend:])
        for label in ("(i)", "(ii)", "the real one", "real bill"):
            self.assertNotIn(label, out)
        for key in (("i", rw.USE_A), ("i", rw.USE_B), ("ii", rw.USE_A), ("ii", rw.USE_B)):
            self.assertIn(rw.LEGEND[key], lines[legend:])
        for word in ("Embers on", "Embers off", "measured", "projected", "undone", "hindsight",
                     "Each part's cost", "late return"):
            self.assertNotIn(word, out)

    def test_the_caveats_and_the_counts_are_in_the_detail(self):
        self.two_groups()
        _, out = self.fx.run("--savings", "--detail")
        text = " ".join(line.strip() for line in out.splitlines())
        self.assertIn("What neither estimate can see", text)
        self.assertIn("agents waited in steps before Embers too", text)
        self.assertIn("past the break-even of docs/math.md section 3", text)
        self.assertIn("The guide's fresh agents are the late returns over the threshold that the "
                      "rate expects and the period did not show, never observed", text)
        self.assertIn("2.85 characters a token", text)
        self.assertIn("2 subagents, 6 requests, 0 main sessions", text)
        self.assertNotIn("lower bound", out)
        for word in ("Embers on", "Embers off", "measured", "projected", "undone", "hindsight"):
            self.assertNotIn(word, out)

    def every_part(self):
        # every part nonzero: a would-be relay, a notification and a tool wait polled, a relay
        # with a late request, an agent with the rule whose poll chain folds and goes cold
        self.two_groups()
        self.fx.agent("off3", notification_agent(1001))
        self.fx.agent("off4", [dict(s, at=s["at"] + 50) for s in tool_wait_agent()])
        self.fx.agent("on3", [dict(s, at=s["at"] + 86_400) for s in poll_agent(4, 175)],
                      extra=[hook_context()])

    def test_the_parts_add_up_to_each_uses_saving(self):
        self.every_part()
        s = self.fx.summary("--savings")["savings"]
        a, b = use(s, rw.USE_A), use(s, rw.USE_B)
        self.assertEqual((a["notifications_polled"], a["tool_waits_polled"]), (1, 1))
        self.assertEqual((b["chains"], b["polls_removed"], b["chains_cold"]), (1, 3, 1))
        self.assertEqual(b["with_rule"], 2)
        p = b["parts"]
        self.assertAlmostEqual(p["relay"]["cost_usd"], b["relay_1h_usd"])
        self.assertAlmostEqual(p["relay"]["saved_usd"], b["cold_usd"])
        self.assertAlmostEqual(p["waiting rule"]["cost_usd"], b["polls_removed_usd"])
        self.assertAlmostEqual(p["waiting rule"]["saved_usd"], b["chains_cold_usd"])
        p = a["parts"]
        self.assertAlmostEqual(p["relay"]["net_usd"], a["relay_read_usd"] - a["relay_1h_usd"])
        self.assertAlmostEqual(p["waiting rule"]["cost_usd"], a["poll_usd"])
        self.assertAlmostEqual(p["waiting rule"]["saved_usd"],
                               a["notification_usd"] + a["tool_wait_usd"])
        for u in (a, b):
            parts = u["parts"]
            for part in ("relay", "waiting rule"):
                self.assertNotEqual(parts[part]["cost_usd"], 0.0)
                self.assertNotEqual(parts[part]["saved_usd"], 0.0)
            # Embers' own text is subtracted in exact as in probabilistic; in A, today's rule is added
            if u is a:
                self.assertGreater(parts["own costs"]["cost_usd"], 0.0)
            for key in ("cost_usd", "saved_usd", "net_usd"):
                self.assertAlmostEqual(parts[rw.TOTAL][key], sum(
                    parts[p][key] for p in ("relay", "waiting rule", "own costs")))
            self.assertAlmostEqual(parts[rw.TOTAL]["net_usd"], u["exact"]["saved_usd"])
            self.assertEqual(u["exact"]["parts"], {
                "relay": parts["relay"]["net_usd"],
                "waiting rule": parts["waiting rule"]["net_usd"], "guide": None,
                "own costs": parts["own costs"]["net_usd"]})
            self.assertEqual(u["probabilistic"]["parts"], {
                "relay": parts["relay, probabilistic"]["net_usd"],
                "waiting rule": parts["waiting rule, probabilistic"]["net_usd"],
                "guide": parts["guide, probabilistic"]["net_usd"],
                "own costs": parts["own costs"]["net_usd"]})

    def test_the_detail_rows_print_the_json_figures(self):
        self.every_part()
        s = self.fx.summary("--savings")["savings"]
        _, out = self.fx.run("--savings", "--detail")
        lines = out.splitlines()
        usd = lambda x: f"${x:,.2f}"  # noqa: E731
        net = lambda x: ("+" if x >= 0.005 else "-" if x <= -0.005 else "") + usd(abs(x))  # noqa: E731
        rows = [("relay", "relay", "relay, probabilistic"),
                ("waiting rule", "waiting rule", "waiting rule, probabilistic"),
                ("guide", None, "guide, probabilistic"),
                ("Embers' own text", "own costs", "own costs"),
                ("total", rw.TOTAL, rw.TOTAL_PROBABLE)]
        starts = [k for k, line in enumerate(lines) if line == "  Each part's cost and saving:"]
        self.assertEqual(len(starts), 2)
        for u, start in zip(s["uses"], starts):
            self.assertEqual(lines[start + 1].split(),
                             ["exact", "cost", "saved", "net", "probabilistic", "cost", "saved",
                              "net"])
            for k, (label, i, ii) in enumerate(rows):
                with self.subTest(use=u["use"], part=label):
                    line = lines[start + 2 + k]
                    self.assertTrue(line.startswith("  " + label + " "))
                    want = []
                    for key in (i, ii):
                        p = u["parts"].get(key)
                        want += (["n/a"] * 3 if p is None else
                                 [usd(p["cost_usd"]), usd(p["saved_usd"]), net(p["net_usd"])])
                    self.assertEqual(line[len("  " + label):].split(), want)
        a = use(s, rw.USE_A)
        self.assertIn("2 subagents with the rule: 1 run of waits in its form, whose 3 later "
                      "waits would not have run, and 1 wait past 5 minutes", out)
        self.assertIn("1 relay: the 1-hour write price on all their writes, against 1 request "
                      "5 to 60 minutes after the one before", out)
        self.assertIn("1 subagent sent work back late, priced as relays: the 1-hour write price "
                      "on their writes, against 1 cache rebuilt under an hour", out)
        self.assertIn(f"1 wait on a tool and 1 wait for a notification whose cache expired, "
                      f"kept alive instead by {a['polls']} short waits", out)
        self.assertIn("0 subagents ran without Embers", out)
        self.assertNotIn("in the --embers-on dates", out)
        self.assertNotIn("already on a 1-hour cache", out)

    def test_weeks_split_the_measured_cost_and_the_nets(self):
        # off agents on day 0, on agents on day 1 and day 8: three weeks from a since on day 0
        self.every_part()
        self.fx.agent("on4", [dict(s, at=s["at"] + 8 * 86_400) for s in relay_agent(1800)],
                      "embers:relay")
        since = T0.date().isoformat()
        until = (T0 + timedelta(days=15)).date().isoformat()
        s = self.fx.summary("--savings", "--since", since, "--until", until)["savings"]
        a, b = use(s, rw.USE_A), use(s, rw.USE_B)
        # the week of Embers' first use is cut there, a part in each use
        first = s["first_use"]
        self.assertEqual([(w["since"], w["until"]) for w in a["weeks"]],
                         [("2030-01-07T00:00:00+00:00", first)])
        self.assertEqual([(w["since"][:19], w["until"][:10]) for w in b["weeks"]],
                         [(first[:19], "2030-01-14"), ("2030-01-14T00:00:00", "2030-01-21"),
                          ("2030-01-21T00:00:00", "2030-01-22")])
        for u in (a, b):
            self.assertAlmostEqual(sum(w["bill_usd"] for w in u["weeks"]), u["bill_usd"])
            for part in rw.ALL_PARTS + tuple(rw.TOTALS):
                self.assertAlmostEqual(sum(w[part] for w in u["weeks"]),
                                       u["parts"][part]["net_usd"])
        self.assertGreater(b["weeks"][0]["bill_usd"], 0)
        self.assertAlmostEqual(b["weeks"][1]["relay"], b["parts"]["relay"]["net_usd"] / 2)
        self.assertEqual(b["weeks"][2]["bill_usd"], 0.0)
        _, out = self.fx.run("--savings", "--since", since, "--until", until)
        lines = out.splitlines()
        self.assertEqual(sum(line.split() == ["week", "actual", "bill", "saved,", "exact",
                                              "saved,", "probabilistic"] for line in lines), 2)
        for w in b["weeks"][1:]:
            self.assertIn(f"  {w['since'][:10]} .. {w['until'][:10]}  ", out)
        row = next(line for line in lines if line.startswith("  2030-01-14 .. 2030-01-21"))
        self.assertEqual(row.split()[3:], [f"${b['weeks'][1]['bill_usd']:,.2f}",
                                           rw._net(b["weeks"][1][rw.TOTAL]),
                                           rw._net(b["weeks"][1][rw.TOTAL_PROBABLE])])
        self.assertIn("  2030-01-08 09:00 .. 2030-01-14  ", out)

    def test_weeks_start_on_the_first_requests_day_when_since_is_open(self):
        self.every_part()
        s = self.fx.summary("--savings")["savings"]
        weeks = use(s, rw.USE_A)["weeks"]
        self.assertEqual(weeks[0]["since"][:19], "2030-01-07T00:00:00")
        self.assertEqual(len(weeks), 1)
        self.assertEqual(use(s, rw.USE_B)["weeks"][0]["since"], s["first_use"])

    def test_date_mode_accounts_for_subagents_without_the_rule(self):
        # Embers in use from the start by date: all use B; the relay, the agent with the rule,
        # and two agents without it
        self.two_groups()
        s = self.fx.summary("--savings", "--embers-on", "..2030-12-31")["savings"]
        self.assertEqual(s["first_use"], "always")
        self.assertEqual([u["use"] for u in s["uses"]], [rw.USE_B])
        b = use(s, rw.USE_B)
        self.assertEqual((b["agents"], b["relays"], b["with_rule"], b["without_rule"],
                          b["ran_without"]), (4, 1, 1, 2, 0))
        self.assertEqual(b["relays"] + b["with_rule"] + b["without_rule"], b["agents"])
        _, out = self.fx.run("--savings", "--embers-on", "..2030-12-31", "--detail")
        self.assertIn("2 subagents in the --embers-on dates, neither the relay nor with the "
                      "rule in their transcript, left as they ran", out)
        self.assertIn("Embers was in use from the start (--embers-on): the window is all use B.",
                      " ".join(out.splitlines()))

    def test_dates_in_place_of_the_transcript(self):
        self.two_groups()
        day1 = (T0 + timedelta(days=1)).date().isoformat()
        by_date = self.fx.summary("--savings", "--embers-on", f"{day1}..")["savings"]
        by_rule = self.fx.summary("--savings")["savings"]
        self.assertEqual(by_date["detection"], "dates")
        self.assertEqual(by_date["first_use"], f"{day1}T00:00:00+00:00")
        for which in (rw.USE_A, rw.USE_B):
            for est in ("exact", "probabilistic"):
                for key in ("without_usd", "with_usd"):
                    self.assertAlmostEqual(use(by_date, which)[est][key],
                                           use(by_rule, which)[est][key])
        code, out = self.fx.run("--savings", "--embers-on", "..2030-12-31")
        self.assertEqual(code, 0)
        self.assertNotIn("Use A", out)

    def test_repeated_ranges_and_the_window(self):
        self.two_groups()
        day1 = (T0 + timedelta(days=1)).date().isoformat()
        day2 = (T0 + timedelta(days=2)).date().isoformat()
        s = self.fx.summary("--savings", "--embers-on", f"..{T0.date().isoformat()}",
                            "--embers-on", f"{day1}..{day2}", "--since", day1)["savings"]
        self.assertEqual([(u["use"], u["agents"]) for u in s["uses"]], [(rw.USE_B, 2)])
        self.assertEqual(len(s["embers_on"]), 2)
        # the window left open, a range open at its start: all use B, every subagent in the
        # bill. Day 0's agents ran requests at 10, 17 and 24 or 1218 s; Embers in use until
        # 15 s, their first request had it and the rest did not; day 1's two agents had it.
        s = self.fx.summary("--savings", "--embers-on", "..2030-01-07T09:00:15Z",
                            "--embers-on", f"{day1}..")["savings"]
        b = use(s, rw.USE_B)
        self.assertEqual((b["agents"], b["requests"], b["ran_without"]), (4, 12, 0))

    def test_the_window_splits_at_embers_first_use(self):
        # Embers first used at day 1, 09:00:10, the relay's first request
        self.two_groups()
        t_on = T0 + timedelta(days=1, seconds=10)
        day1 = (T0 + timedelta(days=1)).date().isoformat()
        both = self.fx.summary("--savings")["savings"]
        before = self.fx.summary("--savings", "--until", day1)["savings"]
        # from day 1, 00:00: the part before 09:00:10 has no request and is left out
        after = self.fx.summary("--savings", "--since", day1)["savings"]
        self.assertEqual([u["use"] for u in both["uses"]], [rw.USE_A, rw.USE_B])
        self.assertEqual([u["use"] for u in before["uses"]], [rw.USE_A])
        self.assertEqual([u["use"] for u in after["uses"]], [rw.USE_B])
        self.assertEqual((use(both, rw.USE_A)["until"], use(both, rw.USE_B)["since"]),
                         (t_on.isoformat(), t_on.isoformat()))
        # each part is complete on its own: the same as the window wholly on its side
        for one, which in ((before, rw.USE_A), (after, rw.USE_B)):
            for est in ("exact", "probabilistic"):
                for key in ("without_usd", "with_usd", "saved_usd"):
                    self.assertAlmostEqual(use(one, which)[est][key],
                                           use(both, which)[est][key])
        _, out = self.fx.run("--savings", "--until", day1)
        self.assertIn("Use A, before Embers, start .. 2030-01-08: Embers would have saved", out)
        self.assertNotIn("Use B", out)

    def test_use_ranges(self):
        t, a, z = T0, T0 - timedelta(days=1), T0 + timedelta(days=1)
        A, B = rw.USE_A, rw.USE_B
        self.assertEqual(rw.use_ranges(a, z, None), [(A, a, z)])
        self.assertEqual(rw.use_ranges(None, None, rw.ALWAYS), [(B, None, None)])
        self.assertEqual(rw.use_ranges(a, z, t), [(A, a, t), (B, t, z)])
        self.assertEqual(rw.use_ranges(None, None, t), [(A, None, t), (B, t, None)])
        self.assertEqual(rw.use_ranges(a, t, t), [(A, a, t)])          # until is exclusive
        self.assertEqual(rw.use_ranges(t, z, t), [(B, t, z)])
        self.assertEqual(rw.use_ranges(z, None, t), [(B, z, None)])

    def test_first_use(self):
        self.two_groups()
        agents = [rw.classify(rw.read_agent(p)) for p in rw.find_transcripts(self.fx.root)]
        self.assertEqual(rw.first_use(agents), T0 + timedelta(days=1, seconds=10))
        self.assertEqual(rw.first_use(agents, ranges=[(z := T0 + timedelta(days=3), None),
                                                      (T0, z)]), T0)
        self.assertEqual(rw.first_use(agents, ranges=[(T0, None), (None, T0)]), rw.ALWAYS)
        self.assertIsNone(rw.first_use([a for a in agents if not a["embers_rule"]
                                        and a["type"] != rw.RELAY]))

    def test_in_use_b_a_subagent_without_embers_is_in_the_bill_and_saves_nothing(self):
        self.two_groups()
        alone = self.fx.summary("--savings")["savings"]
        self.fx.agent("plain", later(warm_agent(), 86_400 + 60))  # no rule, not the relay
        s = self.fx.summary("--savings")["savings"]
        b, b0 = use(s, rw.USE_B), use(alone, rw.USE_B)
        self.assertEqual((b["agents"], b["ran_without"]), (3, 1))
        self.assertAlmostEqual(b["bill_usd"] - b0["bill_usd"], self.cost("plain"))
        self.assertAlmostEqual(b["exact"]["saved_usd"], b0["exact"]["saved_usd"])
        self.assertEqual(b["own"]["subagents"], 3)

    def test_options_that_do_not_go_together_are_refused(self):
        for args in (["--embers-on", "2030-01-01.."], ["--savings", "--split", "2030-01-08"],
                     ["--savings", "--list"], ["--savings", "--embers-on", "2030-01-01"],
                     ["--savings", "--embers-on", "2030-01-08..2030-01-01"],
                     ["--savings", "--embers-on", "soon.."],
                     ["--savings", "--since", "2030-02-01", "--until", "2030-01-01"],
                     ["--since", "2030-01-01", "--until", "2030-01-01"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                rw.main(["--root", str(self.fx.root), *args])

    def test_an_empty_root_still_prints_the_table(self):
        with contextlib.redirect_stderr(io.StringIO()):
            code, out = self.fx.run("--savings")
        self.assertEqual(code, 0)
        self.assertIn("No subagent requests in the window.", out)


# --- Embers' own costs ---------------------------------------------------------------------------

GUIDE_TEXT = rules.manager_guide(rules.FALLBACK)
RELAY_LINE = "- embers:relay: a 1-hour agent (Tools: All tools)"
CPT = 2.85  # characters per token, config/prices.toml [text]


def raw(line):
    return {"kind": "raw", "line": line}


def later(steps, seconds):
    """The same steps, `seconds` later."""
    return [dict(s, at=s["at"] + seconds) for s in steps]


def guide_context(at=1, text=GUIDE_TEXT):
    """The SessionStart hooks' added context: another plugin's item, then Embers' guide."""
    return raw({"type": "attachment", "timestamp": ts(at), "attachment": {
        "type": "hook_additional_context", "content": ["another plugin: hello", text],
        "hookName": "SessionStart", "toolUseID": "t1", "hookEvent": "SessionStart"}})


def agent_listing(at=2):
    return raw({"type": "attachment", "timestamp": ts(at), "attachment": {
        "type": "agent_listing_delta", "addedTypes": ["claude", "embers:relay"],
        "addedLines": ["- claude: a catch-all agent", RELAY_LINE], "removedTypes": [],
        "isInitial": True}})


def compaction(at):
    return raw({"type": "system", "subtype": "compact_boundary", "timestamp": ts(at),
                "content": "Conversation compacted"})


def plain(read, write_1h=0, write_5m=0, compacted=False, own=()):
    """A request as classify() leaves it, for the pricing functions."""
    return {"model": OPUS, "start": T0, "input": 0, "read": read, "write_5m": write_5m,
            "write_1h": write_1h, "output": 0, "own": list(own), "compacted": compacted}


class OwnCosts(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.prices = rw.Prices(thresholds.load())

    def tearDown(self):
        self.fx.close()

    def test_the_price_file_holds_the_measured_characters_per_token(self):
        self.assertEqual(thresholds.load()["text"]["chars_per_token"], CPT)

    def test_the_texts_are_read_from_their_attachments_and_only_their_length_kept(self):
        steps = [guide_context(1), agent_listing(2), req(10, 20_000, 0, write_1h=5_000),
                 tool_result(16), req(17, 25_000, 0, write_1h=1_000, tool=False),
                 compaction(30), guide_context(31), req(40, 0, 0, write_1h=30_000)]
        agent = rw.read_agent(self.fx.session("s1", steps))
        reqs = agent["requests"]
        self.assertEqual(reqs[0]["own"], [(rw.OWN_GUIDE, len(GUIDE_TEXT)),
                                          (rw.OWN_LISTING, len(RELAY_LINE) + 1)])
        self.assertEqual((reqs[1]["own"], reqs[1]["compacted"]), ([], False))
        self.assertEqual((reqs[2]["own"], reqs[2]["compacted"]),
                         ([(rw.OWN_GUIDE, len(GUIDE_TEXT))], True))
        self.assertTrue(agent["guide"] and agent["listing"])
        self.assertNotIn(GUIDE_TEXT[:40], json.dumps(agent, default=str))
        sub = rw.read_agent(self.fx.agent("a1", [raw(json.loads(hook_context()))] + warm_agent()))
        self.assertEqual(sub["requests"][0]["own"], [(rw.OWN_RULE, len(RULE_TEXT))])
        self.assertFalse(sub["guide"])

    def test_another_relay_type_or_hook_is_not_embers_text(self):
        steps = [guide_context(1, text="some other guide"), agent_listing(2),
                 req(10, 0, 40_000, tool=False)]
        agent = rw.read_agent(self.fx.session("s1", steps), relay_type="my:relay")
        self.assertEqual(agent["requests"][0]["own"], [])
        self.assertFalse(agent["guide"])

    def test_a_copy_is_written_once_read_after_and_written_again_when_the_cache_is_gone(self):
        tokens = 1_000
        reqs = [plain(20_000, write_1h=5_000, own=[(rw.OWN_GUIDE, tokens * CPT)]),
                plain(25_000, write_1h=1_000),   # read past the copy: read
                plain(5_000),                    # wrote nothing, did not reach it: input
                plain(1_000, write_1h=30_000),   # cold: written again at its write price
                plain(31_000, compacted=True)]   # compacted: the copy is gone
        costs = rw.own_text_costs(reqs, self.prices, CPT)
        usd = [sum(u for _, u in c) for c in costs]
        for got, want in zip(usd, [W1, R, 1.0, W1, 0.0]):
            self.assertAlmostEqual(got, want * tokens * USD)
        self.assertEqual({k for c in costs for k, _ in c}, {rw.OWN_GUIDE})

    def test_added_and_inherited_copies(self):
        tokens = 1_000
        reqs = [plain(0, write_5m=10_000), plain(11_000, write_5m=500)]
        added = rw.own_text_costs(reqs, self.prices, CPT, [(1, rw.OWN_RULE, tokens * CPT)])
        self.assertEqual(added[0], [])
        self.assertAlmostEqual(added[1][0][1], W5 * tokens * USD)
        inherited = rw.own_text_costs(reqs, self.prices, CPT,
                                      inherited=[(rw.OWN_GUIDE, tokens * CPT)])
        # a fork's first request reads its parent's prefix, the copy in it, when it reads past it
        self.assertAlmostEqual(inherited[0][0][1], W5 * tokens * USD)
        self.assertAlmostEqual(inherited[1][0][1], R * tokens * USD)

    def test_the_copies_a_transcript_would_have_carried_with_embers(self):
        texts = {rw.OWN_GUIDE: 100, rw.OWN_RULE: 50, rw.OWN_LISTING: 20}
        main = {"type": None, "listing": True,
                "requests": [plain(0), plain(10), plain(0, compacted=True)]}
        self.assertEqual(sorted(rw.added_own_texts(main, texts, True)),
                         [(0, rw.OWN_GUIDE, 100), (0, rw.OWN_LISTING, 20),
                          (2, rw.OWN_GUIDE, 100), (2, rw.OWN_LISTING, 20)])
        sub = {"type": "general-purpose", "listing": False, "requests": [plain(0), plain(10)]}
        self.assertEqual(rw.added_own_texts(sub, texts, False), [(0, rw.OWN_RULE, 50)])
        self.assertEqual(rw.added_own_texts(dict(sub, listing=True), texts, False),
                         [(0, rw.OWN_RULE, 50), (0, rw.OWN_LISTING, 20)])
        self.assertEqual(rw.added_own_texts(sub, texts, False, one_hour=True), [])
        self.assertEqual(rw.added_own_texts(dict(sub, type=rw.RELAY), texts, False), [])
        had = dict(sub, requests=[plain(0, own=[(rw.OWN_RULE, 50)]), plain(10)])
        self.assertEqual(rw.added_own_texts(had, texts, False), [])

    def test_the_current_texts_are_the_hooks_own(self):
        texts = rw.own_texts_of()
        n = rules.numbers()[0]
        self.assertEqual(texts[rw.OWN_GUIDE], len(rules.manager_guide(n)))
        self.assertEqual(texts[rw.OWN_RULE], len(rules.waiting_rule(n)))
        self.assertGreater(texts[rw.OWN_LISTING], len("- embers:relay: "))

    def test_the_own_cost_row_prices_the_main_sessions_by_hand(self):
        # use B, Embers in use from day 1: a session with the guide, read once after it is
        # written; use A: a session without it, priced with the current guide and relay line
        # at its start. A subagent in each use, without its own text, since a use needs one.
        steps = [req(10, 20_000, 0, write_1h=5_000), tool_result(16),
                 req(17, 25_000, 0, write_1h=1_000, tool=False)]
        day = 86_400
        day1 = (T0 + timedelta(days=1)).date().isoformat()
        self.fx.session("off", steps)
        self.fx.session("on", [guide_context(1)] + later(steps, day))
        self.fx.agent("a0", later(warm_agent(), 30), "embers:relay")
        self.fx.agent("a1", later(warm_agent(), day + 30), "embers:relay")
        s = self.fx.summary("--savings", "--embers-on", f"{day1}..")["savings"]
        a, b = use(s, rw.USE_A), use(s, rw.USE_B)
        texts = rw.own_texts_of()
        self.assertEqual((b["own"]["sessions"], a["own"]["sessions"]), (1, 1))
        self.assertEqual((b["main_sessions"], a["main_sessions"]), (1, 1))
        b_guide = len(GUIDE_TEXT) / CPT * (W1 + R) * USD
        self.assertAlmostEqual(b["own"]["usd"][rw.OWN_GUIDE], b_guide)
        self.assertAlmostEqual(a["own"]["usd"][rw.OWN_GUIDE],
                               texts[rw.OWN_GUIDE] / CPT * (W1 + R) * USD)
        self.assertAlmostEqual(a["own"]["usd"][rw.OWN_LISTING],
                               texts[rw.OWN_LISTING] / CPT * (W1 + R) * USD)
        for u in (a, b):
            own = u["parts"]["own costs"]
            self.assertAlmostEqual(own["cost_usd"], sum(u["own"]["usd"].values()))
            self.assertEqual(own["saved_usd"], 0.0)
        # the guide in a main session is in the actual bill with Embers, not in the one without
        self.assertAlmostEqual(b["bill_usd"], b["measured_usd"] + b_guide)
        self.assertAlmostEqual(a["bill_usd"], a["measured_usd"])
        _, out = self.fx.run("--savings", "--embers-on", f"{day1}..", "--detail")
        self.assertIn("in 1 main session and 1 subagent", out)

    def test_a_fork_carries_its_parent_sessions_guide(self):
        steps = [req(10, 20_000, 0, write_1h=5_000, tool=False)]
        self.fx.session("s1", [guide_context(1)] + steps)
        self.fx.agent("f1", [req(20, 30_000, 2_000, tool=False)], "fork", session="s1")
        s = self.fx.summary("--savings")["savings"]
        texts = rw.own_texts_of()
        # no subagent with the rule nor a relay: all use A; the fork's copies at today's
        # lengths, read, beside the session's own copy, written at its 1-hour price
        a = use(s, rw.USE_A)
        self.assertEqual((a["own"]["subagents"], a["own"]["sessions"]), (1, 1))
        self.assertAlmostEqual(a["own"]["usd"][rw.OWN_GUIDE],
                               (texts[rw.OWN_GUIDE] * R + len(GUIDE_TEXT) * W1) / CPT * USD)
        self.assertEqual(a["own"]["usd"][rw.OWN_RULE], 0.0)


# --- the projected rows --------------------------------------------------------------------------

class Projection(unittest.TestCase):
    two_groups = SavingsTable.two_groups
    every_part = SavingsTable.every_part

    def setUp(self):
        self.fx = Fixture()
        self.cfg = thresholds.load()
        self.prices = rw.Prices(self.cfg)

    def tearDown(self):
        self.fx.close()

    def test_a_returns_values_and_the_fresh_agent_at_the_guides_threshold(self):
        # k = 10 follow-up turns; at the D the threshold X implies, a fresh agent costs what a
        # cold resume of X tokens does: (w5 + k r)(S + F) + D (w5 + o h + k r) = (w5 + k r) X
        v = rw.return_values(plain(0) | {"prev_cached": 200_000}, self.prices, self.cfg)
        self.assertAlmostEqual(v["excess"], (W5 - R) * 200_000 * USD)
        self.assertAlmostEqual(v["resume"], (W5 + 10 * R) * 200_000 * USD)
        self.assertAlmostEqual(v["fresh"], (W5 + 10 * R) * 150_000 * USD)

    def late_agents(self):
        self.fx.agent("a1", resume_agent())                        # late, 200k: over X
        self.fx.agent("a2", warm_agent())
        self.fx.agent("a3", relay_agent(1800), "embers:relay")     # relay, under the hour
        self.fx.agent("a4", poll_agent(3, 175), extra=[hook_context()])  # rule: polled
        self.fx.agent("a5", tool_wait_agent())                     # own: gone cold
        return [rw.classify(rw.read_agent(p)) for p in rw.find_transcripts(self.fx.root)]

    def test_late_returns_are_resumes_past_the_5_minute_lifetime(self):
        agents = {a["id"]: a for a in self.late_agents()}
        late = rw.late_returns(agents["a1"]["requests"])
        self.assertEqual([(r["gap_s"], r["prev_cached"]) for r in late], [(1201.0, 200_000)])
        self.assertEqual(rw.late_returns(agents["a5"]["requests"]), [])  # a tool wait
        self.assertEqual(len(rw.late_returns(agents["a3"]["requests"])), 1)

    def test_reference_rates_by_hand(self):
        ref = rw.reference_rates(self.late_agents(), self.prices, self.cfg, (None, None))
        self.assertEqual((ref["agents"], ref["relays"], ref["returns"], ref["returns_over"]),
                         (5, 1, 2, 1))
        self.assertEqual((ref["relay_returns_warm"], ref["ordinary_returns_over"]), (1, 1))
        self.assertAlmostEqual(ref["returns_per_agent"], 2 / 5)
        self.assertAlmostEqual(ref["relay_1h_usd"], (W1 - W5) * 43_500 * USD)
        self.assertAlmostEqual(ref["relay_1h_usd_per_agent"], (W1 - W5) * 43_500 * USD / 5)
        self.assertAlmostEqual(ref["resume_over_mean_usd"], (W5 + 10 * R) * 200_000 * USD)
        self.assertAlmostEqual(ref["fresh_over_mean_usd"], (W5 + 10 * R) * 150_000 * USD)
        self.assertEqual((ref["own_waits"], ref["own_polled_share"]), (1, 0.0))
        self.assertEqual((ref["rule_waits"], ref["rule_polled_share"]), (1, 1.0))
        none = rw.reference_rates(self.late_agents(), self.prices, self.cfg, (None, T0))
        self.assertEqual((none["agents"], none["returns_per_agent"]), (0, 0.0))
        self.assertIsNone(none["own_polled_share"])

    def test_default_reference_periods(self):
        agents = self.late_agents()
        first_on = min(r["start"] for a in agents if a["embers_rule"] or a["type"] == rw.RELAY
                       for r in a["requests"])
        self.assertEqual(rw.default_references(agents),
                         {"before": (None, first_on), "with": (first_on, None)})
        day = T0 + timedelta(days=1)
        self.assertEqual(rw.default_references(agents, ranges=[(day, None), (T0, day)]),
                         {"before": (None, T0), "with": (T0, None)})
        self.assertIsNone(rw.default_references(agents, ranges=[(None, day)])["before"])

    def week(self, late, polled=0, cold=0, agents=10):
        return {"since": T0, "agents": set(range(agents)), "late": late, "polled": polled,
                "cold": cold}

    def test_project_on_by_hand(self):
        ref = {"returns_per_agent": 0.3, "returns_over_per_agent": 0.2, "own_polled_share": 0.5,
               "resume_over_mean_usd": 2.0, "fresh_over_mean_usd": 0.5}
        entries = [(T0, rw.PART_RELAY, rw.COST, 1.0), (T0, rw.PART_RELAY, rw.SAVED, 3.0),
                   (T0, rw.PART_RULE, rw.COST, 0.4), (T0, rw.PART_RULE, rw.SAVED, 2.0),
                   (T0, rw.PART_OWN, rw.COST, 9.9)]
        # 3 returns expected; 1 to an ordinary agent and 4 to relays: the relays are credited
        # with 2 of their 4, so half the savings on work sent back (3.0); the rule keeps what
        # goes beyond the half of its 5 waits polled anyway; 2 over X expected and 4 seen
        late = [{"relay": True, "over": True}] * 4 + [{"relay": False, "over": False}]
        out, note = rw.project_on(self.week(late, polled=4, cold=1), entries, [(T0, 3.0)], ref)
        parts = rw._parts_of(out)
        self.assertAlmostEqual(note["relay_credit"], 0.5)
        self.assertAlmostEqual(parts["relay, probabilistic"]["cost_usd"], 1.0)
        self.assertAlmostEqual(parts["relay, probabilistic"]["saved_usd"], 3.0 - 0.5 * 3.0)
        self.assertAlmostEqual(note["rule_credit"], (4 - 0.5 * 5) / 4)
        self.assertAlmostEqual(parts["waiting rule, probabilistic"]["cost_usd"], 0.4 * 0.375)
        self.assertAlmostEqual(parts["waiting rule, probabilistic"]["saved_usd"], 2.0 * 0.375)
        self.assertEqual((note["fresh"], parts["guide, probabilistic"]["net_usd"]), (0.0, 0.0))
        self.assertEqual(parts["own costs"]["cost_usd"], 0.0)  # its own part, not projected
        # no returns seen: the 2 expected over X went to fresh agents
        out, note = rw.project_on(self.week([]), entries, [(T0, 3.0)], ref)
        parts = rw._parts_of(out)
        self.assertEqual((note["fresh"], note["relay_credit"]), (2.0, 1.0))
        self.assertAlmostEqual(parts["guide, probabilistic"]["saved_usd"], 2 * 2.0)
        self.assertAlmostEqual(parts["guide, probabilistic"]["cost_usd"], 2 * 0.5)
        # no reference period: as measured, no guide
        out, _ = rw.project_on(self.week([]), entries, [(T0, 3.0)], None)
        parts = rw._parts_of(out)
        self.assertAlmostEqual(parts["relay, probabilistic"]["net_usd"], 2.0)
        self.assertAlmostEqual(parts["waiting rule, probabilistic"]["net_usd"], 1.6)
        self.assertEqual(parts["guide, probabilistic"]["net_usd"], 0.0)

    def test_project_off_by_hand(self):
        ref = {"relay_1h_usd_per_agent": 0.2, "relay_warm_per_agent": 0.1,
               "ordinary_over_per_agent": 0.05, "rule_polled_share": 0.75}
        late = [{"under_hour": True, "over": True, "excess": 1.0, "resume": 5.0, "fresh": 2.0},
                {"under_hour": True, "over": True, "excess": 3.0, "resume": 7.0, "fresh": 2.0},
                {"under_hour": False, "over": True, "excess": 4.0, "resume": 9.0, "fresh": 2.0}]
        entries = [(T0, rw.PART_RULE, rw.COST, 0.3), (T0, rw.PART_RULE, rw.SAVED, 1.2),
                   (T0, rw.PART_RELAY, rw.COST, 5.0)]
        out, note = rw.project_off(self.week(late, polled=1, cold=3), entries, ref)
        parts = rw._parts_of(out)
        # 10 subagents: premium 2.0; relays catch 1 of the 2 under the hour, worth 2.0 on average
        self.assertAlmostEqual(parts["relay, probabilistic"]["cost_usd"], 2.0)
        self.assertAlmostEqual(parts["relay, probabilistic"]["saved_usd"], 2.0)
        # 3 over X, 1 caught, 0.5 left cold: 1.5 fresh agents at the week's means
        self.assertAlmostEqual(note["fresh"], 1.5)
        self.assertAlmostEqual(parts["guide, probabilistic"]["saved_usd"], 1.5 * 7.0)
        self.assertAlmostEqual(parts["guide, probabilistic"]["cost_usd"], 1.5 * 2.0)
        # 75% of 4 waits polled with the rule, 1 on their own: 2 of the 3 cold ones
        self.assertAlmostEqual(note["rule_credit"], 2 / 3)
        self.assertAlmostEqual(parts["waiting rule, probabilistic"]["cost_usd"], 0.2)
        self.assertAlmostEqual(parts["waiting rule, probabilistic"]["saved_usd"], 0.8)

    def every_row(self):
        # the SavingsTable fixtures, with main sessions on both sides and a week between
        self.every_part()
        steps = [req(10, 20_000, 0, write_1h=5_000), tool_result(16),
                 req(17, 25_000, 0, write_1h=1_000, tool=False)]
        self.fx.session("main-off", steps)
        self.fx.session("main-on", [guide_context(1)] + later(steps, 86_400))
        self.fx.agent("on9", [dict(s, at=s["at"] + 8 * 86_400) for s in resume_agent()],
                      extra=[hook_context()])

    def test_the_totals_add_up_their_rows(self):
        self.every_row()
        s = self.fx.summary("--savings")["savings"]
        for u in s["uses"]:
            parts = u["parts"]
            for key in ("cost_usd", "saved_usd", "net_usd"):
                self.assertAlmostEqual(parts[rw.TOTAL_PROBABLE][key],
                                       sum(parts[p][key] for p in rw.PROBABLE_PARTS))
                self.assertAlmostEqual(parts[rw.TOTAL][key],
                                       sum(parts[p][key] for p in rw.EXACT_PARTS))
            self.assertAlmostEqual(parts[rw.TOTAL]["net_usd"], u["exact"]["saved_usd"])
            self.assertAlmostEqual(parts[rw.TOTAL_PROBABLE]["net_usd"],
                                   u["probabilistic"]["saved_usd"])
            self.assertIsNone(u["exact"]["parts"]["guide"])
            self.assertGreater(parts["own costs"]["cost_usd"], 0.0)
            self.assertEqual(u["main_sessions"], 1)
        a, b = use(s, rw.USE_A), use(s, rw.USE_B)
        self.assertGreater(b["parts"]["guide, probabilistic"]["saved_usd"], 0.0)
        self.assertGreater(a["parts"]["relay, probabilistic"]["cost_usd"], 0.0)
        self.assertEqual(b["projection"]["rates"]["until"], s["first_use"])
        self.assertEqual(a["projection"]["rates"]["since"], s["first_use"])

    def test_the_weeks_cover_every_row(self):
        self.every_row()
        since = T0.date().isoformat()
        until = (T0 + timedelta(days=15)).date().isoformat()
        s = self.fx.summary("--savings", "--since", since, "--until", until)["savings"]
        a, b = use(s, rw.USE_A), use(s, rw.USE_B)
        self.assertEqual((len(a["weeks"]), len(b["weeks"])), (1, 3))
        for u in (a, b):
            for part in rw.ALL_PARTS + tuple(rw.TOTALS):
                with self.subTest(use=u["use"], part=part):
                    self.assertAlmostEqual(sum(w[part] for w in u["weeks"]),
                                           u["parts"][part]["net_usd"])
        self.assertEqual(len(b["projection"]["weeks"]), 3)
        _, out = self.fx.run("--savings", "--since", since, "--until", until, "--detail")
        heads = [line.split() for line in out.splitlines() if line.strip().startswith("week")]
        self.assertEqual(heads, [["week", "actual", "bill", "saved,", "exact", "saved,",
                                  "probabilistic"],
                                 ["week", "actual", "bill", "exact", "relay", "rule", "own",
                                  "total", "probabilistic", "relay", "rule", "guide", "own",
                                  "total"]] * 2)

    def test_the_rates_and_their_periods_are_in_the_detail(self):
        self.every_row()
        s = self.fx.summary("--savings")["savings"]
        _, out = self.fx.run("--savings", "--detail")
        before = use(s, rw.USE_B)["projection"]["rates"]
        with_ = use(s, rw.USE_A)["projection"]["rates"]
        self.assertIn(f"probabilistic takes the rates before Embers, "
                      f"{before['first'][:16].replace('T', ' ')} .. "
                      f"{before['last'][:16].replace('T', ' ')}: "
                      f"{before['agents']} subagents", out)
        self.assertIn(f"probabilistic takes the rates with Embers, "
                      f"{with_['first'][:16].replace('T', ' ')}", out)
        self.assertIn(f"{before['returns']} late return", out)
        _, plain_out = self.fx.run("--savings")
        self.assertNotIn("takes the rates", plain_out)

    def test_the_periods_can_be_named(self):
        self.every_row()
        s = self.fx.summary("--savings", "--rates-before", "..2030-01-08",
                            "--rates-with", "2030-01-09..2030-01-20")["savings"]
        self.assertEqual(use(s, rw.USE_B)["projection"]["rates"]["until"],
                         "2030-01-08T00:00:00+00:00")
        self.assertEqual(use(s, rw.USE_A)["projection"]["rates"]["since"],
                         "2030-01-09T00:00:00+00:00")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            rw.main(["--root", str(self.fx.root), "--rates-before", "..2030-01-08"])


if __name__ == "__main__":
    unittest.main()
