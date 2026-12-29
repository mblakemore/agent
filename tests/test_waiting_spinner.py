"""The screen says so while a request waits for the server, before anything of the reply exists."""
import time
from unittest import mock

import pytest

import agent
import spinner


@pytest.fixture
def live(monkeypatch):
    """As under the live prompt."""
    monkeypatch.setattr(spinner, "_pt_app", lambda: mock.Mock(is_running=True))
    monkeypatch.setattr(spinner, "_interactive", lambda: False)
    monkeypatch.setattr(agent, "_NUDGE_ENABLED", False)
    monkeypatch.setattr(agent, "_emit", mock.Mock())
    yield
    spinner.clear_busy()


def label():
    now = spinner.get_active()
    return now and now[0]


def run():
    return agent.run_agent_single([{"role": "user", "content": "x"}], {"text": "", "up_to": 0}, [], mock.MagicMock())


def test_waiting_until_the_reply_begins_then_thinking(live, monkeypatch):
    seen = []

    def lines(**kw):
        seen.append(("headers", label()))
        yield b'data: {"choices": [{"delta": {"role": "assistant"}}]}'
        seen.append(("empty delta", label()))
        yield b'data: {"choices": [{"delta": {"reasoning_content": "hm"}}]}'
        seen.append(("thought", label()))
        yield b'data: {"choices": [{"delta": {"content": "done"}}]}'
        seen.append(("text", label()))
        yield b"data: [DONE]"

    def request(log, **kw):
        seen.append(("sent", label()))
        time.sleep(0.05)
        seen.append(("clock runs", time.monotonic() - spinner.get_active()[1] >= 0.05))
        return mock.MagicMock(status_code=200, iter_lines=lines)

    monkeypatch.setattr(agent, "_llm_request", request)
    run()
    assert seen == [("sent", "waiting"), ("clock runs", True), ("headers", "waiting"), ("empty delta", "waiting"),
                    ("thought", "Agent:"), ("text", "streaming")]
    assert label() is None


def test_nothing_spins_on_after_a_failed_request(live, monkeypatch):
    monkeypatch.setattr(agent, "_llm_request", mock.Mock(side_effect=agent.CancelledError()))
    with pytest.raises(agent.CancelledError):
        run()
    assert label() is None


def test_a_summary_in_front_of_the_request_says_so(live, monkeypatch):
    import summarize
    seen = []
    monkeypatch.setattr(summarize, "generate_summary", lambda *a: seen.append(label()) or "GOAL: g")
    summarize.maybe_resummarize([{"role": "user", "content": "x"}], {"text": "", "up_to": 0}, 1, mock.Mock(), force=True)
    assert seen == ["summarizing"] and label() is None


def test_without_a_terminal_nothing_is_printed(capsys, monkeypatch):
    monkeypatch.setattr(spinner, "_pt_app", lambda: None)
    monkeypatch.setattr(spinner, "_interactive", lambda: False)
    with spinner.busy():
        assert spinner.get_active() is None
    assert capsys.readouterr().out == ""


def test_on_a_plain_terminal_it_draws_and_cleans_up(capsys, monkeypatch):
    monkeypatch.setattr(spinner, "_pt_app", lambda: None)
    monkeypatch.setattr(spinner, "_interactive", lambda: True)
    with spinner.busy():
        time.sleep(0.15)
    out = capsys.readouterr().out
    assert "waiting" in out and out.endswith(spinner.CLEAR_LINE)


def test_the_first_check_of_a_server_waits_visibly_too(live, monkeypatch):
    import llm_backend
    seen = []
    for f in [n for n in vars(llm_backend) if n.startswith("_caps_cache_") and callable(getattr(llm_backend, n))]:
        monkeypatch.setattr(llm_backend, f, lambda *a: None)
    backend = mock.Mock(base_url="http://never-seen", model="m", stream_chat=lambda *a, **k: seen.append(label()) or [])
    llm_backend.backend_supports_system(backend)
    assert seen == ["waiting"] and label() is None
