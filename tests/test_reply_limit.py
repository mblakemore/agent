"""max_tokens is where a reply starts, not a wall: it follows the room the server's context has,
and a reply cut off with nothing usable in it is asked for once more with a higher limit."""
import json
import logging
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent  # noqa: E402
import context_window as cw  # noqa: E402


@pytest.fixture(autouse=True)
def uncalibrated(monkeypatch):
    monkeypatch.setattr(cw, "TOKEN_CAL", {"ratio": 1.0, "n": 0, "last_logged": 1.0})


def test_the_limit_follows_the_free_context():
    assert cw.reply_limit(16384, 0, 99999) == 16384              # context not known: as configured
    assert cw.reply_limit(16384, 196608, 60000) == 16384
    assert cw.reply_limit(16384, 32768, 20000) == 32768 - 20000 - 1638
    assert cw.reply_limit(16384, 32768, 32000) == 2048           # an estimate may be off: a floor
    cw.TOKEN_CAL.update(ratio=1.5, n=1)
    assert cw.reply_limit(16384, 32768, 10000) == 32768 - 15000 - 1638


def test_a_second_try_needs_room_and_time():
    assert cw.retry_limit(6144, 32768, 12000) == (32768 - 12000 - 1638, "context")
    assert cw.retry_limit(6144, 196608, 12000) == (32768, "cap")
    assert cw.retry_limit(16384, 32768, 15000) == (0, "context")
    assert cw.retry_limit(6144, 196608, 12000, 10.0, 600) == (0, "time")     # 5,400 tokens in time
    assert cw.retry_limit(6144, 196608, 12000, 20.0, 600) == (10800, "time")


CUT = '{"path": "report.md", "content": "line 1'
WHOLE = json.dumps({"path": "report.md", "content": "line 1\nline 2"})


def _call(args, finish, name="write_file", out=6144):
    return [{"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "t1", "type": "function", "function": {"name": name, "arguments": args}}]}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
             "usage": {"prompt_tokens": 9000, "completion_tokens": out}}]


@pytest.fixture
def loop(monkeypatch):
    """Runs scripted replies against a server with a known context; records what was sent,
    what ran and what the user was told."""
    def run(replies, n_ctx=32768, max_tokens=6144, kind="llamacpp"):
        seen = SimpleNamespace(limits=[], sizes=[], ran=[], notices=[], history=[{"role": "user", "content": "go"}])
        replies = [list(r) for r in replies]

        def request(_log, **kw):
            seen.limits.append(kw["json"]["max_tokens"])
            seen.sizes.append(len(seen.history))
            return iter(replies.pop(0) if replies else [{"choices": [{"delta": {"content": "Done."}}]}])
        monkeypatch.setattr(agent, "_main_backend", SimpleNamespace(kind=kind, model="m", base_url="http://s"))
        monkeypatch.setattr(agent, "_REPLY", {"url": "http://s", "n_ctx": n_ctx, "raised": 0})
        monkeypatch.setattr(agent, "_llm_request", request)
        monkeypatch.setattr(agent, "_NUDGE_ENABLED", False)
        monkeypatch.setattr(agent, "_emit", lambda ev, *a: seen.notices.append(a[-1]) if ev == "on_notice" and "cut off" in a[-1] else None)
        monkeypatch.setitem(agent.MAP_FN, "write_file", lambda **a: seen.ran.append(a) or "written")
        monkeypatch.setattr(agent, "_STREAM_WALL_S", 10 ** 9)     # scripted replies take no time
        agent.run_agent_single(seen.history, {"text": "", "up_to": 0}, [], logging.getLogger("t"),
                               max_tokens=max_tokens, ctx_size=27852)
        seen.notes = [m["content"] for m in seen.history if m["role"] == "user" and "cut off" in m["content"]]
        return seen
    return run


def test_a_cut_call_is_asked_for_again_with_a_higher_limit(loop):
    s = loop([_call(CUT, "length"), _call(WHOLE, "tool_calls")])
    assert s.limits[0] == 6144 and s.limits[1] > 15000
    assert s.limits[2] > 15000                          # and it stays: the next one is not cut either
    assert s.sizes[1] == s.sizes[0]                     # the half reply left nothing in the history
    assert [a["content"] for a in s.ran] == ["line 1\nline 2"]
    assert s.notes == []                                # the model was not bothered
    assert len(s.notices) == 1 and "6,144 tokens while writing `report.md`; trying again with" in s.notices[0]


def test_only_once_then_the_model_is_asked_for_smaller_steps(loop):
    s = loop([_call(CUT, "length"), _call(CUT, "length", out=15000)])
    assert s.ran == [] and len(s.limits) == 3
    assert len(s.notes) == 1 and "write_file" in s.notes[0] and "characters" in s.notes[0]
    assert s.history[-1]["content"] == "Done."          # and it got its turn to do so
    assert "smaller steps" in s.notices[1] and "context (32,768 tokens) has no more room" in s.notices[1]


def test_thinking_that_fills_the_reply_is_retried_too(loop):
    empty = [{"choices": [{"delta": {"reasoning_content": "hmm"}}]},
             {"choices": [{"delta": {}, "finish_reason": "length"}], "usage": {"prompt_tokens": 9000, "completion_tokens": 6144}}]
    s = loop([empty])
    assert len(s.limits) == 2 and s.limits[1] > 15000 and "thinking" in s.notices[0]


def test_replies_that_keep_being_cut_end_the_run(loop):
    s = loop([_call(CUT, "length", out=21000)] * 20)
    assert len(s.limits) <= 6 and s.ran == []


def test_a_complete_call_in_the_same_reply_is_kept(loop):
    """Rerunning would throw good work away: run it, and ask for the cut one again."""
    both = _call(WHOLE, "length")
    both[0]["choices"][0]["delta"]["tool_calls"].append(
        {"index": 1, "id": "t2", "type": "function", "function": {"name": "write_file", "arguments": CUT}})
    s = loop([both])
    assert len(s.ran) == 1 and len(s.notes) == 1


def test_other_backends_are_left_as_they_were(loop):
    s = loop([_call(CUT, "length")], kind="aicommons")
    assert set(s.limits) == {6144} and len(s.notes) == 1 and "context.max_tokens" in s.notices[0]
