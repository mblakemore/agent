"""What a restart must bring back beside the history, so the session goes on as it was."""
import json
import logging
import os
from unittest.mock import MagicMock, patch

import agent
import checkpoint
import context_window as cw
import monitor_bus
import pytest
import system_prompt
from tools import file as file_tool

log = logging.getLogger("test")


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(checkpoint, "CHECKPOINT_PATH", str(tmp_path / "state" / "ck.json"))
    monkeypatch.setattr(checkpoint, "RESUMED", {})
    monkeypatch.setattr(agent, "_REPLY", {"url": "http://m", "n_ctx": 32768, "raised": 0, "window": 27852})
    monkeypatch.setattr(agent, "_main_backend", MagicMock(kind="llamacpp", base_url="http://m", model="q"))
    monkeypatch.setattr(agent, "_pinned_instructions", "")
    monkeypatch.setattr(agent, "_SERVERS_SEEN", set())
    # agent.py may have been loaded again by another test: register this one's
    monkeypatch.setitem(checkpoint.CARRY, "calibration", agent._carry_calibration)
    monkeypatch.setitem(checkpoint.CARRY, "pinned", lambda: agent._pinned_instructions)
    saved, seen, restart = dict(cw.TOKEN_CAL), set(file_tool._accessed_files), dict(checkpoint._restart.STATE)
    yield
    cw.TOKEN_CAL.update(saved)
    file_tool._accessed_files.clear()
    file_tool._accessed_files.update(seen)
    checkpoint._restart.STATE.clear()
    checkpoint._restart.STATE.update(restart)


def new_process():
    cw.TOKEN_CAL.update(ratio=1.0, n=0)
    file_tool._accessed_files.clear()
    agent._pinned_instructions = ""


def save(history=None):
    return checkpoint.save(history or [{"role": "user", "content": "x"}], {"text": "", "up_to": 0}, 3, None)


def test_the_window_is_as_wide_as_before():
    cw.TOKEN_CAL.update(ratio=0.88, n=12)
    before = cw.context_budget(27852, 16384)
    assert save()
    new_process()
    assert cw.context_budget(27852, 16384) < before * 0.7
    assert checkpoint.load()
    agent._restore_carried(log)
    assert cw.context_budget(27852, 16384) == before


@pytest.mark.parametrize("change", [{"model": "other"}, {"base_url": "http://n"}])
def test_another_server_or_model_measures_again(change):
    cw.TOKEN_CAL.update(ratio=0.88, n=12)
    save()
    new_process()
    checkpoint.load()
    for k, v in change.items():
        setattr(agent._main_backend, k, v)
    agent._restore_carried(log)
    assert cw.TOKEN_CAL["n"] == 0


def test_narrow_margins_after_an_overflow_stay_narrow():
    cw.TOKEN_CAL.update(ratio=0.88, n=12)
    agent._REPLY["window"] = 0
    save()
    new_process()
    agent._REPLY["window"] = 27852      # what the start-up probe sets
    checkpoint.load()
    agent._restore_carried(log)
    assert agent._REPLY["window"] == 0


def test_a_file_read_before_can_be_edited_unless_it_changed(tmp_path):
    for name in ("same.txt", "changed.txt"):
        (tmp_path / name).write_text("one\n")
        file_tool._read(str(tmp_path / name), 0, 0)
    save()
    new_process()
    os.utime(tmp_path / "changed.txt", ns=(1, 1))
    checkpoint.load()
    assert "rror" not in file_tool._edit(str(tmp_path / "same.txt"), "one", "two", False)[:20]
    assert "rror" in file_tool._edit(str(tmp_path / "changed.txt"), "one", "two", False)[:20]


def test_pinned_instructions_come_back():
    agent._pinned_instructions = "never touch prod"
    save()
    new_process()
    checkpoint.load()
    agent._restore_carried(log)
    assert agent._pinned_instructions == "never touch prod"


def test_a_failed_write_keeps_the_last_checkpoint_and_says_so():
    save([{"role": "user", "content": "good"}])

    def half(obj, f, **kw):
        f.write('{"conversation_history": [')
        raise OSError("disk full")
    with patch.object(checkpoint.json, "dump", half):
        assert save([{"role": "user", "content": "new"}]) is False
    assert checkpoint.load()[0][0]["content"] == "good"
    assert os.listdir(os.path.dirname(checkpoint.CHECKPOINT_PATH)) == ["ck.json"]


def test_an_old_checkpoint_still_loads():
    save()
    with open(checkpoint.CHECKPOINT_PATH) as f:
        cp = json.load(f)
    for k in ("carry", "files_read"):
        del cp[k]
    with open(checkpoint.CHECKPOINT_PATH, "w") as f:
        json.dump(cp, f)
    assert checkpoint.load()
    agent._restore_carried(log)


def test_monitors_are_armed_again(tmp_path):
    bus = monitor_bus._Bus()
    with patch.object(monitor_bus, "_save_persisted"), patch.object(monitor_bus, "_load_persisted", return_value={}):
        try:
            assert bus.arm("m", "echo hi", interval=30, prefix="P: ", brief="only errors")["ok"]
            specs = json.loads(json.dumps(bus.specs()))
            bus.stop_all()
            assert bus.rearm(specs) == ["m"] and bus.specs() == specs
            assert bus.rearm(specs) == []           # already there
            assert bus.rearm([{"label": "z", "command": "x", "unknown": 1}, "junk", None]) == []
        finally:
            bus.stop_all()


def test_the_model_is_told_what_was_stopped_and_to_go_on():
    with patch.dict("tools.exec_command._sessions", {"s1": {"log_path": "/x/s1.log"}}):
        note = agent._stopped_work_note([("s1", "s1: make all")])
    assert "make all" in note and "/x/s1.log" in note
    assert "go on with that work" in system_prompt.restart_line({"by": "command", "cut": True})
    assert "go on with" not in system_prompt.restart_line({"by": "command"})


def test_a_run_a_restart_stops_is_marked_cut(agent_loop_mocks, monkeypatch):
    def chunks():
        yield {"choices": [{"delta": {"content": "wor"}}]}
        agent._RESTART.update(requested=True, by="command")
        raise agent.CancelledError()
    monkeypatch.setattr(agent, "_llm_request", lambda *a, **k: chunks())
    agent._RESTART.update(requested=False, cut=False)
    h = [{"role": "user", "content": "go"}]
    assert agent.run_agent_single(h, {"text": "", "up_to": 0}, [], log) == "cancelled"
    assert agent._RESTART["cut"]
