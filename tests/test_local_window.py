"""On a llama.cpp server the window holds still between evictions, so the server reuses what it
has read and a summary is needed once per chunk instead of every few turns."""
import json
import logging
from unittest.mock import MagicMock, patch

import pytest

import agent
import context_window as cw
import summarize

log = logging.getLogger("t")
CTX, TOOLS = 27852, 4262


@pytest.fixture(autouse=True)
def _llama(monkeypatch):
    monkeypatch.setattr(cw, "TOOLS_TOKENS", TOOLS)
    monkeypatch.setattr(cw, "TOKEN_CAL", {"ratio": 1.0, "n": 0, "last_logged": 1.0})
    monkeypatch.setattr(cw, "estimate_tokens", lambda m: m.get("n", 100))
    monkeypatch.setattr(cw, "MAX_CONTEXT_MESSAGES", 200)
    server(monkeypatch)


def server(monkeypatch, summary="http://x/"):
    for name, url in (("_main_backend", "http://x"), ("_summary_backend", summary)):
        monkeypatch.setattr(agent, name, MagicMock(kind="llamacpp", model="m", honours_system=True, base_url=url))


def msgs(count, n=500):
    return [{"role": "user" if i == 0 else "assistant", "content": f"m{i}", "n": n} for i in range(count)]


def build(h, state, **kw):
    return agent._build_context(h, state, "", CTX, 16384, log, **kw)


def test_the_head_holds_and_then_moves_a_chunk():
    h, state, heads = msgs(1), {"text": "GOAL", "up_to": 0}, []
    for i in range(100):
        sent, head = build(h, state)
        assert sent[-1] is h[-1]
        heads.append(head)
        h.append({"role": "assistant", "content": f"a{i}", "n": 500})
    moves = sum(a != b for a, b in zip(heads, heads[1:]))
    assert heads == sorted(heads) and 5 <= moves <= 13


def test_a_large_result_does_not_empty_the_window():
    h = msgs(8) + [{"role": "tool", "name": "read_file", "content": "big", "n": 7000}]
    sent, _ = build(h, {"text": "", "up_to": 0, "_cache_head": 0})
    assert h[-1] in sent and len(sent) >= 2


def test_after_an_overflow_the_window_does_not_grow_back():
    h, state = msgs(16), {"text": "", "up_to": 0}
    build(h, state)
    _, cut = build(h, state, max_messages_override=6)
    assert cut == 10 and build(h, state)[1] == 10


def test_the_margin_shrinks_once_the_server_has_counted(monkeypatch):
    assert cw.margin(CTX) == CTX // 4
    cw.TOKEN_CAL["n"] = cw.MARGIN_KNOWN_AFTER
    assert cw.margin(CTX) == CTX // 8
    monkeypatch.setattr(agent, "_main_backend", MagicMock(kind="aicommons"))
    assert cw.margin(CTX) == CTX // 4


def run(monkeypatch, wait_s=None):
    summarizer = MagicMock(is_running=False)
    summarizer.pending_up_to.return_value = None
    summarizer.harvest.return_value = False
    resp = MagicMock()
    resp.iter_lines.return_value = [b"data: [DONE]"]
    monkeypatch.setattr(summarize, "summary_wait_s", lambda: wait_s)
    state = {"text": "OLD", "up_to": 0, "_cache_head": 0}
    with patch("agent._llm_request", return_value=resp) as asked, patch("agent._emit"), \
         patch("agent._save_checkpoint"), patch("agent._NUDGE_ENABLED", False), \
         patch("summarize.summary_request", return_value="GOAL: new") as made:
        agent.run_agent_single(msgs(30), state, [], log, max_tokens=16384, ctx_size=CTX, async_summarizer=summarizer)
    return state, summarizer, made, json.dumps(asked.call_args_list[0].kwargs["json"]["messages"], default=str)


def test_one_server_the_chunk_is_summarized_before_the_request(monkeypatch):
    state, summarizer, made, sent = run(monkeypatch)
    assert made.call_count == 1 and not summarizer.kick.called
    assert state["text"] == "GOAL: new" and state["up_to"] == state["_cache_head"] > 0 and "GOAL: new" in sent


def test_a_summary_server_of_its_own_works_in_the_background(monkeypatch):
    server(monkeypatch, summary="http://other")
    state, summarizer, made, _ = run(monkeypatch)
    assert not made.called and summarizer.kick.call_count == 1
    assert summarizer.kick.call_args[0][2] == state["_cache_head"]
