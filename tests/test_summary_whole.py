"""The running summary arrives whole, and what a cut takes is never the next step."""
from unittest.mock import MagicMock, patch

import pytest

import summarize as S
from llm_backend import CutText, LlamacppBackend

MESSAGES = [{"role": "user", "content": "hi"}]


def server(text, finish="stop"):
    post = MagicMock()
    post.return_value.status_code = 200
    post.return_value.json.return_value = {"choices": [{"message": {"content": text}, "finish_reason": finish}]}
    return post


@pytest.fixture
def llama(monkeypatch):
    monkeypatch.setitem(S.DEPS, "summary_backend", lambda: LlamacppBackend({"base_url": "http://x", "model": "m"}))
    monkeypatch.setattr(S, "SUMMARY_MAX_CHARS", 3000)


def test_the_next_step_comes_before_the_long_list():
    p = S.build_summary_prompt("old", MESSAGES)
    assert p.index("GOAL:") < p.index("NEXT:") < p.index("STATE:") < p.index("DONE:") and "NEWEST FIRST" in p


@pytest.mark.parametrize("chars, tokens, timeout", [(3000, 1500, 175), (8000, 4000, 468), (1000, 1024, 120)])
def test_the_reply_limit_follows_the_budget(llama, monkeypatch, chars, tokens, timeout):
    monkeypatch.setattr(S, "SUMMARY_MAX_CHARS", chars)
    with patch("llm_backend.requests.post", server("GOAL: x")) as post:
        assert S.request_summary("p") == "GOAL: x"
    assert post.call_args.kwargs["json"]["max_tokens"] == tokens and post.call_args.kwargs["timeout"] == timeout


def test_other_requests_keep_theirs(llama):
    with patch("llm_backend.requests.post", server("short")) as post:
        S.summary_request("p")
    assert post.call_args.kwargs["json"]["max_tokens"] == 1024


def test_a_cut_reply_ends_at_a_line_and_says_so(llama):
    with patch("llm_backend.requests.post", server("GOAL: x\nNEXT: y\n- moved `.agent/state/` (", "length")):
        assert isinstance(S.summary_request("p"), CutText)
        assert S.request_summary("p") == "GOAL: x\nNEXT: y\n[...truncated]"


def test_a_cut_condense_says_so_too(llama):
    with patch("llm_backend.requests.post", server("GOAL: x\nNEXT: y\n- mo", "length")):
        assert S.condense_summary("a" * 4000, quiet=True) == "GOAL: x\nNEXT: y\n[...truncated]"


def test_an_empty_reply_keeps_the_last_summary(llama, monkeypatch):
    log = MagicMock()
    config = {"summary": {"enabled": True, "base_url": "http://x", "max_wait_on_save": 5}, "llm": {"model": "m"}}
    monkeypatch.setitem(S.DEPS, "config", lambda: config)
    with patch("llm_backend.requests.post", server("  ")):
        assert S.generate_summary("GOAL: x", MESSAGES, log) == "GOAL: x"
        a = S.AsyncSummarizer(config, log)
        a.kick("GOAL: x", MESSAGES, 1)
        a.drain(10)
    assert a.pending_up_to() is None and not a.is_running


def test_a_small_summary_is_not_halved_away():
    assert S.shrink_summary("x" * 1199) is None and S.shrink_summary("") is None
    assert S.shrink_summary("GOAL: x\n" + "- done\n" * 300).startswith("GOAL: x\n- done")
