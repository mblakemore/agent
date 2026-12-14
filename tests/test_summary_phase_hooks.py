"""summarize.py fires summary_start/summary_end phase hooks through DEPS["phase"].

The hooks are generic (preferences.turn_hooks): a status light can show that a turn is
stalled on a summary. Every start has its end, also when the summary raised.
"""
import logging
import time
from unittest.mock import MagicMock, patch

import pytest

import agent
import summarize
from summarize import AsyncSummarizer

log = logging.getLogger("test_summary_phase_hooks")


@pytest.fixture
def phases(monkeypatch):
    seen = []
    monkeypatch.setitem(summarize.DEPS, "phase", lambda name, **info: seen.append((name, info)))
    return seen


def _hist(n):
    return [{"role": "user", "content": f"m{i}"} for i in range(n)]


def test_maybe_resummarize_emits_a_blocking_pair(phases, monkeypatch):
    monkeypatch.setattr(summarize, "SUMMARY_MAX_CHARS", 10)
    state = {"text": "", "up_to": 0}
    with patch("summarize.generate_summary", return_value="x" * 50), \
         patch("summarize.summary_request", return_value="short"), patch("agent._emit"):
        assert summarize.maybe_resummarize(_hist(10), state, 8, log, force=True)
    assert [p for p, _ in phases] == ["summary_start", "summary_end"], \
        "the condense inside is covered by the sync pair, not nested"
    start, end = phases[0][1], phases[1][1]
    assert start == {"kind": "sync", "blocking": True, "messages": 8}
    assert end["kind"] == "sync" and end["blocking"] is True and end["ok"] is True
    assert end["elapsed_s"] >= 0


def test_maybe_resummarize_pairs_also_when_the_summary_raises(phases):
    state = {"text": "", "up_to": 0}
    with patch("summarize.generate_summary", side_effect=RuntimeError("down")), patch("agent._emit"):
        with pytest.raises(RuntimeError):
            summarize.maybe_resummarize(_hist(10), state, 8, log, force=True)
    assert [p for p, _ in phases] == ["summary_start", "summary_end"]
    assert phases[1][1]["ok"] is False


def test_a_main_thread_condense_is_its_own_blocking_pair(phases, monkeypatch):
    monkeypatch.setattr(summarize, "SUMMARY_MAX_CHARS", 10)
    with patch("summarize.summary_request", return_value="short"), patch("agent._emit"):
        assert summarize.condense_summary("y" * 50, log) == "short"
        assert summarize.condense_summary("tiny", log) == "tiny"
    assert phases == [("summary_start", {"kind": "condense", "blocking": True, "messages": 0}),
                      ("summary_end", phases[1][1])]
    assert phases[1][1]["kind"] == "condense" and phases[1][1]["ok"] is True


def test_a_quiet_condense_fires_nothing(phases, monkeypatch):
    monkeypatch.setattr(summarize, "SUMMARY_MAX_CHARS", 10)
    with patch("summarize.summary_request", return_value="short"):
        summarize.condense_summary("y" * 50, log, quiet=True)
    assert phases == []


def test_a_worker_kick_emits_a_background_pair_with_its_kind(phases, monkeypatch):
    monkeypatch.setitem(summarize.DEPS, "turn_id", lambda: "9-3")
    with patch("summarize.summary_request", return_value="done"):
        s = AsyncSummarizer(agent._config, log)
        assert s.kick("", _hist(3), 3, kind="ahead")
        s.drain()
    assert [p for p, _ in phases] == ["summary_start", "summary_end"]
    for _, info in phases:
        assert info["kind"] == "ahead" and info["blocking"] is False
        assert info["messages"] == 3 and info["turn"] == "9-3"
    assert phases[1][1]["ok"] is True


def test_a_failed_worker_still_ends_its_pair_and_an_idle_kick_has_no_turn(phases, monkeypatch):
    monkeypatch.setitem(summarize.DEPS, "turn_id", lambda: "9-3")
    with patch("summarize.summary_request", side_effect=RuntimeError("down")):
        s = AsyncSummarizer(agent._config, log)
        assert s.kick("", _hist(2), 2, kind="idle")
        s.drain()
    assert [p for p, _ in phases] == ["summary_start", "summary_end"]
    assert phases[1][1]["ok"] is False
    assert all(info["turn"] == "" and info["kind"] == "idle" for _, info in phases)


class _Running:
    is_running = True

    def harvest(self, state):
        return False

    def drain(self, timeout=None):
        self.drained = timeout


def test_the_fold_wait_emits_kind_wait(phases, monkeypatch):
    monkeypatch.setitem(agent._config["summary"], "wait_s", 0.1)
    s = _Running()
    with patch("agent._emit"):
        summarize.fold_summary_at_head_move(_hist(30), {"text": "old", "up_to": 0}, 20, MagicMock(),
                                            "eviction", s)
    assert s.drained == 0.1
    assert [p for p, _ in phases] == ["summary_start", "summary_end"]
    assert phases[0][1] == {"kind": "wait", "blocking": True, "messages": 0}
    assert phases[1][1]["ok"] is False, "the summary was still running when the wait ended"


def test_the_default_deps_are_no_ops():
    assert summarize.DEPS["phase"] is not None
    # the module's own defaults, as before configure() ran: callable, return nothing, need no config
    import importlib.util
    spec = importlib.util.spec_from_file_location("summarize_fresh", summarize.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert fresh.DEPS["phase"]("summary_start", kind="sync", blocking=True, messages=1) is None
    assert fresh.DEPS["turn_id"]() == ""


def test_agent_wires_the_phase_dep_to_its_hooks():
    with patch.object(agent, "_run_phase_hooks") as run:
        summarize.DEPS["phase"]("summary_start", kind="sync")
    run.assert_called_once_with("summary_start", kind="sync")
