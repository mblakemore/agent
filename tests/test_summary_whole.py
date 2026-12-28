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


@pytest.mark.parametrize("chars, tokens, timeout", [(3000, 3000, 351), (8000, 8000, 937), (1000, 1024, 120)])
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


@pytest.mark.parametrize("style", ["{}:", "**{}:**", "## {}"])
def test_too_long_loses_the_oldest_work_and_asks_no_model(monkeypatch, style):
    monkeypatch.setattr(S, "SUMMARY_MAX_CHARS", 3000)
    monkeypatch.setattr(S, "summary_request", MagicMock(side_effect=AssertionError("asked")))
    h = style.format
    done = [f"- step {i} edited `src/module_{i}.py`" for i in range(200, 0, -1)]
    text = "\n".join([h("GOAL"), "root it", h("NEXT"), "flash it", h("STATE"), "ready", h("DONE"), *done,
                      h("FAILED"), "- adb over usb"])
    out = S.condense_summary(text)
    assert 2900 < len(out) <= 3000
    assert out.startswith(text[:200]) and out.endswith(f"\n{S._OLDER}\n{h('FAILED')}\n- adb over usb")
    assert "step 200 " in out and "step 1 " not in out
    again = S.condense_summary(out.replace(h("DONE"), h("DONE") + "\n- newer" + " x" * 100))
    assert again.count(S._OLDER) == 1 and "- newer" in again and len(again) <= 3000


def test_another_shape_is_left_to_the_model():
    assert S.fit_summary("a" * 4000, 3000) is None
    assert S.fit_summary("DONE:\n" + "- x\n" * 1000 + "NEXT: y", 3000) is None
    assert S.fit_summary("NEXT: " + "y" * 4000 + "\nDONE:\n- x", 3000) is None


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


@pytest.mark.parametrize("head, kept", [(180, True), (0, False)])
def test_a_long_stored_history_does_not_press_on_the_window(monkeypatch, head, kept):
    """Older results are compressed when the sent window is full, not when the session is long."""
    import agent
    history = [{"role": "tool", "name": "exec_command", "content": f"{i} " + "word " * 400} for i in range(200)]
    monkeypatch.setitem(S.DEPS, "config", lambda: {"context": {"ctx_size": 32768}})
    monkeypatch.setattr(S, "summarize_for_compression", lambda content, *_a: "[compressed]")
    monkeypatch.setattr(agent, "_prompt_caching_backend", lambda: False)
    monkeypatch.setattr(agent, "_local_prefix_backend", lambda: False)
    run = agent._Run.__new__(agent._Run)
    run.__dict__.update(tool_id="t", func_name="exec_command", func_args={"command": "ls"}, result_str="new " * 100,
                        conversation_history=history, summary_state={"text": "", "up_to": 0, "_head": head},
                        log=MagicMock())
    with patch.object(S, "compress_repeated_tool_results", wraps=S.compress_repeated_tool_results) as call:
        try:
            run._record_result()
        except AttributeError:      # what comes after the result is stored is not under test
            pass
    assert call.called
    assert history[-2]["content"].startswith("199 ") is kept
