"""Checking on a background job that is still running is not a loop, however often the answer
looks the same; the same calls once it has finished are. Plus cycle.tool_loop_threshold."""
import json
import logging
import os
import re
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent  # noqa: E402
import monitor_bus  # noqa: E402
import tools.exec_command  # noqa: E402,F401

ex = sys.modules["tools.exec_command"]
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX shell")


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = ex.fn("echo working; sleep 60", background=True, new_session=True)
    sid = re.search(r"\[session: (\S+?)\]", out).group(1)
    yield sid, ex._sessions[sid]
    p = ex._sessions[sid].get("bg_proc")
    if p is not None and p.poll() is None:
        ex._sessions[sid]["killed"] = True
        p.kill()
        p.wait()
    ex._sessions.pop(sid, None)
    if sid in ex._temp_session_ids:
        ex._temp_session_ids.remove(sid)
    monitor_bus.forget(sid)
    monitor_bus.drain()


def _resp(delta):
    r = MagicMock(status_code=200)
    r.iter_lines.return_value = [f"data: {json.dumps({'choices': [{'delta': delta}]})}".encode(), b"data: [DONE]"]
    return r


def _run(calls, threshold=None):
    """The user-turn corrections and tool results of a run that makes ``calls`` in turn."""
    replies = [_resp({"tool_calls": [{"index": 0, "id": f"t{i}", "type": "function",
                                      "function": {"name": n, "arguments": json.dumps(a)}}]})
               for i, (n, a) in enumerate(calls)] + [_resp({"content": "Done."})] * 3
    history = [{"role": "user", "content": "go"}]
    cycle = dict(agent._config["cycle"], **({} if threshold is None else {"tool_loop_threshold": threshold}))
    with patch("agent._emit"), patch("agent._llm_request", side_effect=replies) as llm, \
            patch("agent._NUDGE_ENABLED", False), patch.dict(agent._config, {"cycle": cycle}), \
            patch.dict("agent.MAP_FN", {"search_files": lambda **kw: "same answer",
                                        "think": lambda **kw: "thought"}):
        agent.run_agent_single(history, {"text": "", "up_to": 0}, [], logging.getLogger("t"))
    sent = json.dumps([c.kwargs.get("json", {}).get("messages") for c in llm.call_args_list], default=str)
    notes = [m["content"] for m in history if m["role"] == "user" and
             ("STOP" in m["content"] or "same output" in m["content"] or "same result" in m["content"])]
    return notes, [m["content"] for m in history if m["role"] == "tool"], sent


@pytest.mark.parametrize("how", ["session", "log", "sleep"])
def test_polling_a_running_job_is_never_a_loop(job, how):
    sid, session = job
    call = {"session": ("exec_command", {"session_id": sid}),
            "log": ("exec_command", {"command": f"tail -5 {session['log_path']}"}),
            "sleep": ("sleep", {"seconds": 0.01})}[how]
    notes, results, sent = _run([call] * 8)
    assert notes == [] and len(results) == 8           # every call ran
    assert "issued the same read" not in sent
    if how == "session":
        assert [i + 1 for i, r in enumerate(results) if "without waiting" in r] == [3, 6]
        assert "wait=300" in results[2]


def test_the_same_poll_of_a_finished_job_is_a_loop(job):
    sid, session = job
    session["bg_proc"].kill()
    session["bg_proc"].wait()
    notes, _, _ = _run([("exec_command", {"session_id": sid})] * 5)
    assert notes


def test_a_job_running_elsewhere_excuses_nothing_else(job):
    notes, _, _ = _run([("search_files", {"pattern": "x"})] * 3)
    assert any("STOP" in n for n in notes)
    assert not agent._is_live_poll("exec_command", {"command": "echo hi"})
    log = job[1]["log_path"]
    assert not agent._is_live_poll("exec_command", {"command": f"rm {log}"})


@pytest.mark.parametrize("threshold,stopped_at", [(None, 3), (5, 5), (1, 2), (0, None), ("x", 3)])
def test_the_threshold_is_a_setting(threshold, stopped_at):
    # different arguments each time would only trip the result check; same ones trip the call check
    n = (stopped_at or 7)
    notes, results, _ = _run([("exec_command", {"command": f"echo same > /dev/null; echo {i}"})
                              for i in range(2)] + [("task_tracker", {"action": "list"})] * n, threshold)
    stops = [x for x in notes if "STOP" in x]
    assert bool(stops) == (stopped_at is not None)
    if stops:
        assert f"{stopped_at} times" in stops[0]


def test_waiting_resets_the_poll_count():
    s = {}
    assert [bool(ex._poll_note(s, 0)) for _ in range(12)] == [i in (3, 6, 12) for i in range(1, 13)]
    assert ex._poll_note(s, 300) == "" and s["polls"] == 0
