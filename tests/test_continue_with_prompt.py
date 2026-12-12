"""`-c` with a prompt: the prompt is the resumed session's next user message (it used to be
dropped silently), and a `-c -a` resume writes --result-file like a fresh -a run."""
import os
from unittest.mock import MagicMock, patch

import agent


def _cp(history):
    return (history, {"text": "", "up_to": 0, "task": "orig task"}, 3, None, True)


def _mocks():
    return [patch('agent._setup_logger', return_value=(MagicMock(), "l", "e")),
            patch('telemetry.init', return_value=False), patch('agent._emit'),
            patch('summarize.AsyncSummarizer'), patch('agent.cleanup_temp_sessions'),
            patch('agent._log_bedrock_session_spend')]


def _run(history, prompt, auto, tmp_path, result_file=None):
    seen = {}

    def single(hist, state, *a, **k):
        seen["history"] = [dict(m) for m in hist]
        seen["kept"] = agent._kept_task
        hist.append({"role": "assistant", "content": "follow-up done"})
        return "done"

    ms = _mocks()
    for m in ms:
        m.start()
    try:
        with patch('agent._load_checkpoint', return_value=_cp(history)), \
                patch('agent._main_backend') as main, patch('agent._summary_backend') as summ, \
                patch('agent.run_agent_single', side_effect=single), \
                patch('builtins.input', side_effect=EOFError), patch('agent._AUTO_MODE', auto):
            for b in (main, summ):
                b.health.return_value = (True, "OK")
                b.detect_ctx_size.return_value = 32768
            cwd = os.getcwd()
            os.chdir(tmp_path)
            try:
                agent.run_agent_interactive(initial_prompt=prompt, auto=auto, continue_mode=True,
                                            result_file=result_file)
            finally:
                os.chdir(cwd)
    finally:
        for m in ms:
            m.stop()
    return seen


def test_auto_continue_appends_the_new_prompt_and_writes_the_result(tmp_path):
    history = [{"role": "user", "content": "orig task"}, {"role": "assistant", "content": "partial"}]
    rf = tmp_path / "result.txt"
    seen = _run(history, "Finish the completion check", True, tmp_path, str(rf))
    assert seen["history"][-1] == {"role": "user", "content": "Finish the completion check"}
    assert seen["kept"] == "orig task"
    assert rf.read_text() == "follow-up done"


def test_a_resumed_history_ending_on_a_user_turn_is_merged_not_doubled(tmp_path):
    history = [{"role": "user", "content": "orig task"}]
    seen = _run(history, "and also X", True, tmp_path)
    users = [m for m in seen["history"] if m["role"] == "user"]
    assert len(users) == 1 and users[0]["content"] == "orig task\n\nand also X"


def test_interactive_continue_runs_the_prompt_once(tmp_path):
    history = [{"role": "user", "content": "orig task"}, {"role": "assistant", "content": "partial"}]
    seen = _run(history, "next step please", False, tmp_path)
    assert seen["history"][-1]["content"] == "next step please"


def test_continue_without_a_prompt_is_unchanged(tmp_path):
    history = [{"role": "user", "content": "orig task"}, {"role": "assistant", "content": "partial"}]
    seen = _run(history, None, True, tmp_path)
    assert seen["history"][-1] == {"role": "assistant", "content": "partial"}


def test_a_restart_in_place_does_not_resend_the_original_prompt(tmp_path):
    history = [{"role": "user", "content": "orig task"}, {"role": "assistant", "content": "partial"}]
    with patch.dict(agent._RESTART, {"resumed": {"by": "tool", "reason": "r"}}):
        seen = _run(history, "orig task", True, tmp_path)
    assert seen["history"][-1] == {"role": "assistant", "content": "partial"}


def test_the_same_command_line_run_again_does_not_resend_the_first_prompt(tmp_path, monkeypatch):
    """A watchdog that restarts a crashed run with its original arguments plus -c is not a
    follow-up: the prompt is the one the session started with."""
    import sys
    state = {"text": "", "up_to": 0, "first_prompt": agent._prompt_mark("orig task")}
    monkeypatch.setattr(sys.modules[__name__], "_cp", lambda h: (h, dict(state), 3, None, True))
    start = lambda: [{"role": "user", "content": "orig task"}, {"role": "assistant", "content": "partial"}]  # noqa: E731
    seen = _run(start(), "orig task ", True, tmp_path)
    assert seen["history"][-1] == {"role": "assistant", "content": "partial"}
    again = _run(start(), "now also do B", True, tmp_path)
    assert again["history"][-1]["content"].endswith("now also do B")
