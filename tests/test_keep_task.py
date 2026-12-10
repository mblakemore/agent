"""context.keep_task: the first prompt leads every trimmed window. Measured on a headless run:
the first message was summarized away within minutes and required steps were then skipped."""
from unittest.mock import MagicMock, patch

import pytest

import agent
import context_window

log = MagicMock()


@pytest.fixture
def kept():
    saved = (agent._kept_task, agent._pinned_instructions)
    yield
    agent._kept_task, agent._pinned_instructions = saved


def _history(n):
    out = [{"role": "user", "content": "THE ORIGINAL PROMPT"}]
    for i in range(n):
        out.append({"role": "assistant", "content": f"step {i} " * 50} if i % 2 == 0
                   else {"role": "user", "content": f"result {i} " * 50})
    return out


@pytest.mark.parametrize("value,auto,expected", [
    ("auto", True, True), ("auto", False, False), (True, False, True), (False, True, False),
    ("false", True, False), ("true", False, True),
])
def test_keep_task_setting(value, auto, expected):
    with patch.dict(agent._config["context"], {"keep_task": value}):
        assert agent._keep_task_enabled(auto) is expected


def test_task_text_drops_pinned_blocks_and_caps():
    assert agent._task_text("do X <pinned>rule</pinned> then Y") == "do X  then Y"
    long = agent._task_text("a" * (agent._KEPT_TASK_MAX_CHARS + 50))
    assert long.startswith("a" * 100) and long.endswith("not kept here]")
    assert agent._task_text(None) == ""


def test_trimmed_window_without_summary_leads_with_the_task(kept, monkeypatch):
    monkeypatch.setattr(context_window, "MAX_CONTEXT_MESSAGES", 6)
    monkeypatch.setattr(agent, "_main_backend", MagicMock(kind="llamacpp"))
    agent._kept_task, agent._pinned_instructions = "review branch B; end with a Completion check", ""
    hist = _history(20)
    sel, oldest = agent._build_context(hist, {"text": "", "up_to": 0}, "", 200_000, 4096, log)
    assert oldest > 0
    assert sel[0]["role"] == "user" and agent._KEPT_TASK_HEAD in sel[0]["content"]
    assert "end with a Completion check" in sel[0]["content"]


def test_identity_files_and_task_share_the_lead(kept, monkeypatch):
    monkeypatch.setattr(context_window, "MAX_CONTEXT_MESSAGES", 6)
    monkeypatch.setattr(agent, "_main_backend", MagicMock(kind="llamacpp"))
    agent._kept_task, agent._pinned_instructions = "the task", "always run tests"
    sel, oldest = agent._build_context(_history(20), {"text": "", "up_to": 0}, "IDENTITY", 200_000, 4096, log)
    lead = sel[0]["content"]
    assert lead.startswith("IDENTITY") and "the task" in lead and "always run tests" in lead


def test_summary_footnote_carries_the_task_once(kept):
    agent._kept_task, agent._pinned_instructions = "the task", "pin"
    msg = agent._build_context_footnote("did things", "IDENTITY", volatile=False)
    assert msg["content"].count(agent._KEPT_TASK_HEAD) == 1
    assert msg["content"].count("PINNED INSTRUCTIONS") == 1


def test_nothing_kept_nothing_added(kept, monkeypatch):
    monkeypatch.setattr(context_window, "MAX_CONTEXT_MESSAGES", 6)
    monkeypatch.setattr(agent, "_main_backend", MagicMock(kind="llamacpp"))
    agent._kept_task, agent._pinned_instructions = "", ""
    sel, oldest = agent._build_context(_history(20), {"text": "", "up_to": 0}, "", 200_000, 4096, log)
    assert all(agent._KEPT_TASK_HEAD not in str(m.get("content")) for m in sel)


def _boot_mocks():
    return (patch('agent._setup_logger', return_value=(MagicMock(), "l", "e")),
            patch('telemetry.init', return_value=True), patch('agent._emit'),
            patch('summarize.AsyncSummarizer'), patch('agent._main_backend'),
            patch('agent._summary_backend'), patch('agent.cleanup_temp_sessions'),
            patch('agent._log_bedrock_session_spend'))


def test_an_auto_run_stores_the_task_in_the_summary_state(kept):
    seen = {}

    def single(history, summary_state, *a, **k):
        seen["state"] = dict(summary_state)
        seen["first"] = next(m["content"] for m in history if m["role"] == "user")
        seen["kept"] = agent._kept_task
        history.append({"role": "assistant", "content": "ok"})
        return "done"

    ms = _boot_mocks()
    with ms[0], ms[1], ms[2], ms[3], ms[4] as main, ms[5] as summ, ms[6], ms[7], \
            patch('agent.run_agent_single', side_effect=single), patch('agent._AUTO_MODE', True):
        for b in (main, summ):
            b.health.return_value = (True, "OK")
            b.detect_ctx_size.return_value = 32768
        agent.run_agent_interactive(initial_prompt="Do the review <pinned>never push</pinned>", auto=True)
    assert seen["state"]["task"] == "Do the review" == seen["kept"]
    # pinned text is visible in the first message, not only after the first trim
    assert "never push" in seen["first"]
