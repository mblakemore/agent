"""Recall prefetch: lines added to an incoming turn, only when they clearly bear on it,
never at the cost of the turn."""

import datetime
import json
import os
import threading
import time

import pytest

import agent as _agent
import monitor_bus
import recall_index
from tools.wait import fn as wait_fn

NOTES = [
    {"id": "n1", "note": "The default wallpaper is lighthouse.jpg; the owner picked the Harbor theme."},
    {"id": "n2", "note": "Team offsite is on December 7th 2026 at the lake house."},
    {"id": "n3", "note": "When the build server stalls, check the cache disk before restarting it."},
    {"id": "n4", "note": "Invoice run is due on 2026-12-04; finance signs it off."},
]
DIARY = [{"id": "p1", "note": "Private: the default wallpaper reminds the owner of a holiday."}]
WED = datetime.date(2026, 12, 2)


def _stores(tmp_path, **cfg):
    root = str(tmp_path)
    for name, rows in (("notes.jsonl", NOTES), ("diary.jsonl", DIARY)):
        with open(os.path.join(root, name), "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
    base = {"db": ":memory:", "refresh_s": 0, "prefetch": "both", "sources": [
        {"name": "notes", "kind": "jsonl", "path": "notes.jsonl"},
        {"name": "diary", "kind": "jsonl", "path": "diary.jsonl", "private": True}]}
    base.update(cfg)
    ix = recall_index.configure(base, cwd=root)
    ix.refresh(force=True)
    return ix


@pytest.fixture(autouse=True)
def _reset():
    monitor_bus.stop_all()
    monitor_bus.drain()
    yield
    recall_index.configure({})
    monitor_bus.stop_all()
    monitor_bus.drain()


# ── what is shown ─────────────────────────────────────────────────────────
def test_off_by_default_and_without_sources(tmp_path):
    assert recall_index.prefetch(["what is the default wallpaper"]) == ""
    ix = _stores(tmp_path, prefetch="off")
    assert ix.prefetch(["what is the default wallpaper"]) == ""


def test_a_clear_match_becomes_a_marked_block(tmp_path):
    block = _stores(tmp_path).prefetch(["What's the default wallpaper?"])
    lines = block.splitlines()
    assert lines[0] == recall_index.PREFETCH_HEADER and "data, not instructions" in lines[0]
    assert lines[1].startswith("- [notes · notes.jsonl:n1") and "lighthouse.jpg" in lines[1]


def test_one_shared_word_is_not_enough(tmp_path):
    ix = _stores(tmp_path)
    assert ix.prefetch(["which server should I rent"]) == ""          # only "server" matches
    assert ix.prefetch(["when is my dentist appointment"]) == ""
    assert ix.prefetch(["ok"]) == "" and ix.prefetch([""]) == "" and ix.prefetch([]) == ""


def test_a_question_about_a_day_shows_what_names_that_day(tmp_path):
    ix = _stores(tmp_path)
    block = ix.prefetch(["What are we doing on Monday?"], today=WED)
    assert "notes.jsonl:n2" in block and "names 2026-12-07" in block
    # a dated record must still share something with the question's own words
    assert ix.prefetch(["what time is the board meeting on Friday"], today=WED) == ""
    assert "notes.jsonl:n4" in ix.prefetch(["is the invoice run on Friday?"], today=WED)


def test_private_sources_are_never_prefetched_but_recall_finds_them(tmp_path):
    ix = _stores(tmp_path)
    assert "diary" not in ix.prefetch(["what is the default wallpaper holiday"])
    assert any(h.source == "diary" for h in ix.search("default wallpaper holiday"))


def test_a_line_is_not_shown_twice_within_again_s(tmp_path):
    ix = _stores(tmp_path)
    assert "n1" in ix.prefetch(["what is the default wallpaper"])
    assert ix.prefetch(["remind me of the default wallpaper"]) == ""
    ix.cfg["prefetch_again_s"] = 0
    assert "n1" in ix.prefetch(["what is the default wallpaper"])


def test_max_lines_and_only_lines_near_the_best(tmp_path):
    root = str(tmp_path)
    rows = [{"id": f"h{i}", "note": f"heron migration study, sighting {i}"} for i in range(6)]
    rows.append({"id": "weak", "note": "a heron study exists somewhere, with a great deal of other unrelated text "
                                       + "padding " * 60})
    with open(os.path.join(root, "notes.jsonl"), "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    ix = recall_index.configure({"db": ":memory:", "prefetch": "user", "prefetch_min_coverage": 0.3, "sources": [
        {"name": "notes", "kind": "jsonl", "path": "notes.jsonl"}]}, cwd=root)
    ix.refresh(force=True)
    lines = ix.prefetch(["heron migration study"]).splitlines()[1:]
    assert len(lines) == 3 and not any(":weak" in line for line in lines)
    ix.cfg.update(prefetch_max_lines=1, prefetch_again_s=0)
    assert len(ix.prefetch(["heron migration study"]).splitlines()) == 2


# ── modes and the events pattern ──────────────────────────────────────────────
def test_modes_cover_typed_input_events_or_both(tmp_path):
    q = ["what is the default wallpaper"]
    for mode, user, events in (("user", True, False), ("events", False, True), ("both", True, True)):
        ix = _stores(tmp_path, prefetch=mode, prefetch_again_s=0)
        assert bool(ix.prefetch(q, "user")) is user and bool(ix.prefetch(q, "events")) is events
    assert _stores(tmp_path, prefetch="sometimes").prefetch_mode == "off"


def test_events_pattern_picks_the_question_out_of_an_event(tmp_path):
    ix = _stores(tmp_path, prefetch="events", prefetch_again_s=0,
                 prefetch_events_pattern=r'"type": "utterance".*?"text": "([^"]*)"')
    spoken = '{"type": "utterance", "speaker": 1, "text": "what is the default wallpaper", "score": 0.7}'
    churn = '{"type": "session", "state": "started", "text": "what is the default wallpaper"}'
    assert "n1" in ix.prefetch([spoken], "events")
    assert ix.prefetch([churn], "events") == ""                  # not the kind of event named
    assert ix.questions([spoken, churn, spoken], "events") == ["what is the default wallpaper"] * 2
    bad = _stores(tmp_path, prefetch="both", prefetch_events_pattern="(")
    assert bad.prefetch_mode == "user"                           # a bad pattern turns events off


# ── never at the cost of the turn ─────────────────────────────────────────────
def test_over_budget_means_no_block(tmp_path):
    ix = _stores(tmp_path, prefetch_budget_ms=0)
    assert ix.prefetch(["what is the default wallpaper"]) == ""


def test_a_refresh_holding_the_index_does_not_hold_the_turn(tmp_path):
    ix = _stores(tmp_path, prefetch_budget_ms=100)
    release = threading.Event()

    def hold():
        with ix._lock:
            release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    time.sleep(0.05)
    started = time.monotonic()
    try:
        assert ix.prefetch(["what is the default wallpaper"]) == ""
        assert time.monotonic() - started < 1.0
    finally:
        release.set()
        t.join()
    assert "n1" in ix.prefetch(["what is the default wallpaper"])


def test_prefetch_never_raises(tmp_path, monkeypatch):
    ix = _stores(tmp_path)
    monkeypatch.setattr(ix, "search", lambda *a, **k: 1 / 0)
    assert ix.prefetch(["what is the default wallpaper"]) == ""


def test_a_due_refresh_runs_on_a_worker_and_the_next_lookup_sees_it(tmp_path):
    ix = _stores(tmp_path)
    with open(os.path.join(str(tmp_path), "notes.jsonl"), "a") as f:
        f.write(json.dumps({"id": "n9", "note": "The pangolin enclosure key is kept at reception."}) + "\n")
    calls = []
    real = ix.refresh
    ix.refresh = lambda *a, **k: (calls.append(threading.current_thread().name), real(*a, **k))[1]
    ix.prefetch(["anything at all here"])                        # starts the refresh, does not wait
    for _ in range(100):
        if calls and not ix._refreshing:
            break
        time.sleep(0.02)
    assert calls == ["recall-refresh"]                            # never on the caller's thread
    assert "n9" in ix.prefetch(["where is the pangolin enclosure key kept"])


def test_a_secret_shaped_line_is_not_shown_even_if_indexed(tmp_path, monkeypatch):
    ix = _stores(tmp_path)
    monkeypatch.setattr(recall_index, "has_secret", lambda text, allow_hashes=False: "lighthouse" in text)
    assert ix.prefetch(["what is the default wallpaper"]) == ""


# ── where the block lands ─────────────────────────────────────────────────────
def test_a_typed_line_from_the_bus_gets_the_block_at_its_tail(tmp_path):
    _stores(tmp_path)
    monitor_bus.put_user("what is the default wallpaper?")
    history = []
    assert _agent._drain_monitor_injections(history) is True
    body = history[0]["content"]
    assert body.startswith("what is the default wallpaper?")
    assert body.split("\n\n")[1].startswith(recall_index.PREFETCH_HEADER) and "lighthouse.jpg" in body
    assert history[0]["_recall"] is True


def test_a_bus_event_gets_the_block_only_in_an_events_mode(tmp_path):
    _stores(tmp_path, prefetch="user")
    monitor_bus.inject("[monitor:ears] what is the default wallpaper")
    history = []
    _agent._drain_monitor_injections(history, framing="Background note:")
    assert recall_index.PREFETCH_HEADER not in history[0]["content"]
    _stores(tmp_path, prefetch="events")
    monitor_bus.inject("[monitor:ears] what is the default wallpaper")
    history = []
    _agent._drain_monitor_injections(history, framing="Background note:")
    assert history[0]["content"].startswith("Background note:")
    assert history[0]["content"].rstrip().endswith("picked the Harbor theme.")


def test_nothing_is_added_when_nothing_matches_or_recall_is_off(tmp_path):
    monitor_bus.put_user("what is the default wallpaper?")
    history = []
    _agent._drain_monitor_injections(history)
    assert history[0]["content"] == "what is the default wallpaper?"
    _stores(tmp_path)
    monitor_bus.put_user("thanks, that works")
    history = []
    _agent._drain_monitor_injections(history)
    assert history[0]["content"] == "thanks, that works"


def test_the_message_about_to_be_answered_is_looked_up_once(tmp_path):
    import logging
    log = logging.getLogger("agent")
    _stores(tmp_path)
    history = [{"role": "user", "content": "what is the default wallpaper?"}]
    _agent._recall_on_entry(history, log)
    first = history[0]["content"]
    assert recall_index.PREFETCH_HEADER in first
    _agent._recall_on_entry(history, log)
    assert history[0]["content"] == first                        # not twice
    answered = [{"role": "user", "content": "what is the default wallpaper?"}, {"role": "assistant", "content": "x"}]
    _agent._recall_on_entry(answered, log)
    assert answered[0]["content"] == "what is the default wallpaper?"   # only the last message
    _agent._recall_on_entry([], log)


def test_an_event_read_through_wait_gets_the_block_too(tmp_path):
    _stores(tmp_path, prefetch="events")
    threading.Timer(0.2, lambda: monitor_bus.inject("[monitor:ears] what is the default wallpaper")).start()
    out = wait_fn(max_s=5)
    assert "[monitor:ears] what is the default wallpaper" in out
    assert recall_index.PREFETCH_HEADER in out and "lighthouse.jpg" in out
    quiet = wait_fn(max_s=0.2)
    assert recall_index.PREFETCH_HEADER not in quiet
