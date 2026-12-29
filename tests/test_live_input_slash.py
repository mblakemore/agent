"""A slash command typed during a tool burst is dispatched, not sent to the model.

The live-input thread puts every typed line on the bus as ("user", text). At an idle
boundary the consumer dispatches slash lines; mid-burst, `_drain_monitor_injections`
used to flatten every item to text and hand it to the model, so `/model NAME` typed
while tools ran became conversation text. Now, while the live-input consumer runs
(`_SLASH_HOLD["active"]`), such a line is held on the bus, in order, for the boundary.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent
import commands
import monitor_bus
import pytest


def setup_function(_f):
    monitor_bus.drain()
    agent._SLASH_HOLD["active"] = True


def teardown_function(_f):
    monitor_bus.drain()
    agent._SLASH_HOLD["active"] = False


def test_slash_line_is_held_for_the_boundary_and_the_ping_is_injected():
    monitor_bus.put_user("/model main some-model")
    monitor_bus.inject("ping from a monitor")
    hist = []
    assert agent._drain_monitor_injections(hist, framing=agent._BTW_FRAMING) is True
    assert len(hist) == 1 and "ping from a monitor" in hist[0]["content"]
    assert "/model" not in hist[0]["content"]
    assert monitor_bus.get_blocking(timeout=1) == ("user", "/model main some-model")
    assert not monitor_bus.has_pending()


def test_slash_line_alone_injects_nothing():
    monitor_bus.put_user("  /verbose")
    hist = []
    assert agent._drain_monitor_injections(hist) is False
    assert hist == []
    assert monitor_bus.get_blocking(timeout=1) == ("user", "  /verbose")


def test_held_lines_keep_their_order_with_the_exit_mark():
    monitor_bus.put_user("/model main x")
    monitor_bus.put_user("a real message")
    monitor_bus.put_user(agent._LIVE_EXIT_MARK)
    hist = []
    assert agent._drain_monitor_injections(hist) is True
    assert hist[0]["content"] == "a real message"
    assert monitor_bus.get_blocking(timeout=1) == ("user", "/model main x")
    assert monitor_bus.get_blocking(timeout=1) == ("user", agent._LIVE_EXIT_MARK)


def test_a_monitor_ping_starting_with_a_slash_is_still_injected():
    monitor_bus.inject("/tmp/build.log changed")
    hist = []
    assert agent._drain_monitor_injections(hist) is True
    assert hist[0]["content"] == "/tmp/build.log changed"


def test_without_the_live_consumer_a_slash_line_is_text_as_before():
    agent._SLASH_HOLD["active"] = False
    monitor_bus.put_user("/model main x")
    hist = []
    assert agent._drain_monitor_injections(hist) is True
    assert hist[0]["content"] == "/model main x"
    assert not monitor_bus.has_pending()


def test_drain_items_keeps_kinds_and_drain_flattens():
    monitor_bus.put_user("typed")
    monitor_bus.inject("pinged")
    assert monitor_bus.drain_items() == [("user", "typed"), ("monitor", "pinged")]
    monitor_bus.put_user("typed")
    assert monitor_bus.drain() == ["typed"]


@pytest.mark.parametrize("line,when", [
    ("/autoupdates restart on", "now"), ("/autoupdates", "now"), ("/context", "now"), ("/help", "now"),
    ("/system be brief", "now"), ("/tools", "now"), ("/tools 5", "now"), ("/skill", "now"), ("/effort", "now"),
    ("/nonsense", "now"), ("/effort high", "step"), ("/model main x", "step"), ("/model x", "step"),
    ("/tools hide web_fetch", "step"), ("/skill review", "step"),
    ("/model", "idle"), ("/model summary", "idle"), ("/clear", "idle"), ("/setup test", "idle"), ("/agent", "idle")])
def test_when_a_command_may_run(line, when):
    assert commands.timing(line) == when


def test_one_that_waits_for_the_step_runs_at_the_boundary():
    ran = []
    agent._SLASH_HOLD["run"] = ran.append
    try:
        monitor_bus.put_user("/clear")
        monitor_bus.put_user("/effort high")
        hist = []
        assert agent._drain_monitor_injections(hist) is False
        assert ran == ["/effort high"] and hist == []
        assert monitor_bus.get_blocking(timeout=1) == ("user", "/clear")     # still for the end
        assert not monitor_bus.has_pending()
    finally:
        agent._SLASH_HOLD["run"] = None
