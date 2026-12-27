"""A stream monitor: the command stays running and each line it prints is delivered as it
is printed. Covers delivery time, joining a burst, pacing under a flood, the cap, restart,
the one-time failure and recovery notices, stopping, persistence, the gate and wait()."""

import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import monitor_bus  # noqa: E402

pytestmark = pytest.mark.skipif(os.name != "posix", reason="stream monitors are POSIX only")


@pytest.fixture(autouse=True)
def clean_bus(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monitor_bus.stop_all()
    monitor_bus.drain()
    monitor_bus.configure(gate={"enabled": False})
    yield
    monitor_bus.stop_all()
    monitor_bus.drain()
    monitor_bus.configure(gate={"enabled": False})


def collect(seconds, want=None):
    """Items that reach the bus within `seconds` (stops early once `want` have arrived)."""
    items, end = [], time.monotonic() + seconds
    while time.monotonic() < end:
        items += monitor_bus.drain()
        if want and len(items) >= want:
            break
        time.sleep(0.02)
    return items


def test_a_line_arrives_without_waiting_for_a_poll(tmp_path):
    fifo = tmp_path / "in"
    os.mkfifo(fifo)
    r = monitor_bus.arm("s", f"exec cat {fifo}", stream=True, prefix="[monitor:s] ")
    assert r["ok"] and r["stream"] and r["interval"] == 1.0
    with open(fifo, "w") as w:
        time.sleep(0.3)                       # the command is up and idle
        monitor_bus.drain()
        sent = time.monotonic()
        w.write("hello\n")
        w.flush()
        items = collect(1.5, want=1)
        took = time.monotonic() - sent
    assert items == ["[monitor:s] hello"]
    assert took < 0.5                         # a 2 s poll could not do this


def test_a_burst_printed_together_is_one_item():
    monitor_bus.arm("s", "printf 'a\\nb\\nc\\n'; sleep 5", stream=True)
    assert collect(1.0, want=1) == ["a\nb\nc"]


def test_lines_that_keep_arriving_are_paced_by_the_interval(tmp_path):
    """Written so a busy machine cannot fail it: the test prints the next line only when it is
    ready to, and pacing is checked as "never faster than the interval"."""
    fifo = tmp_path / "in"
    os.mkfifo(fifo)
    monitor_bus.arm("s", f"exec cat {fifo}", stream=True, interval=0.4)
    with open(fifo, "w", buffering=1) as w:
        began = time.monotonic()
        w.write("1\n")
        items = collect(10, want=1)
        assert items == ["1"]                           # sent by itself, not held for more
        n, end = 1, time.monotonic() + 20
        while len(items) < 4 and time.monotonic() < end:
            n += 1
            w.write(f"{n}\n")                           # lines keep coming all the while
            items += collect(0.05)
        took = time.monotonic() - began
        assert 4 <= len(items) <= 1 + took / 0.4        # each 0.4 s or more after the last
        while "\n".join(items).count("\n") + 1 < n and time.monotonic() < end:
            items += collect(0.05)
    assert "\n".join(items).split("\n") == [str(i) for i in range(1, n + 1)]  # none lost, in order


def test_the_interval_has_a_floor_and_a_stream_needs_a_command(tmp_path):
    assert monitor_bus.arm("s", "sleep 5", stream=True, interval=0.01)["interval"] == 0.2
    f = tmp_path / "log"
    f.write_text("")
    r = monitor_bus.arm("w", "", path=str(f), stream=True)
    assert not r["ok"] and "command" in r["error"]


def test_a_flood_is_capped_and_the_rest_is_counted():
    monitor_bus.arm("s", "for i in $(seq 1 3000); do echo line-$i; done; sleep 5",
                    stream=True)
    items = collect(1.5, want=1)
    assert items and len(items[0]) < monitor_bus._MAX_OUTPUT_CHARS + 200
    assert "more lines dropped]" in items[0]
    assert items[0].startswith("line-1\n")


def test_a_last_line_without_a_newline_still_counts(monkeypatch):
    monkeypatch.setattr(monitor_bus, "_STREAM_RESTART_MIN_S", 30.0)
    monitor_bus.arm("s", "printf 'no newline'", stream=True)
    assert collect(1.0, want=1) == ["no newline"]


def test_a_command_that_exits_is_restarted(monkeypatch, tmp_path):
    monkeypatch.setattr(monitor_bus, "_STREAM_RESTART_MIN_S", 0.05)
    count = tmp_path / "n"
    monitor_bus.arm("s", f"echo run >> {count}; echo up-$(wc -l < {count} | tr -d ' ')",
                    stream=True, interval=0.2)
    items = collect(2.0, want=3)
    assert items[:3] == ["up-1", "up-2", "up-3"]


def test_repeated_quick_exits_are_reported_once_then_recovery(monkeypatch, tmp_path):
    monkeypatch.setattr(monitor_bus, "_STREAM_RESTART_MIN_S", 0.02)
    monkeypatch.setattr(monitor_bus, "_STREAM_RESTART_MAX_S", 0.05)
    monkeypatch.setattr(monitor_bus, "_STREAM_HEALTHY_S", 0.4)
    ok = tmp_path / "ok"
    cmd = f"if [ -e {ok} ]; then sleep 30; else echo boom >&2; exit 7; fi"
    monitor_bus.configure(gate={"enabled": True})
    # A quiet pattern that matches everything: the notice must still get through.
    monitor_bus.arm("s", cmd, stream=True, prefix="[monitor:s] ", quiet=".")
    items = collect(1.5)
    assert len(items) == 1                    # told once, however many more exits follow
    assert items[0].startswith("[monitor:s] the stream command keeps exiting (exit 7)")
    assert "boom" in items[0]
    ok.write_text("")
    again = collect(2.0, want=1)
    assert again == ["[monitor:s] the stream command is running again."]


def test_stopping_kills_the_command_and_what_it_started(tmp_path):
    pidfile = tmp_path / "pid"
    monitor_bus.arm("s", f"sleep 300 & echo $! > {pidfile}; wait", stream=True)
    end = time.monotonic() + 2
    while not (pidfile.exists() and pidfile.read_text().strip()) and time.monotonic() < end:
        time.sleep(0.02)
    pid = int(pidfile.read_text())
    os.kill(pid, 0)                           # the grandchild is alive
    assert monitor_bus.disarm("s")["ok"]
    end = time.monotonic() + 2
    while time.monotonic() < end:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                               capture_output=True, text=True).stdout.strip()
        if not state or state.startswith("Z"):
            break
        time.sleep(0.05)
    assert not state or state.startswith("Z")
    assert monitor_bus.list_active() == []


def test_nothing_is_delivered_after_a_stop(tmp_path):
    monitor_bus.arm("s", "while true; do echo tick; sleep 0.05; done", stream=True,
                    interval=0.2)
    assert collect(1.0, want=1)
    monitor_bus.disarm("s")
    monitor_bus.drain()
    assert collect(0.5) == []


def test_persist_and_restore_keep_the_stream_flag():
    monitor_bus.arm("s", "sleep 30", stream=True, persist=True, interval=0.5)
    monitor_bus.arm("p", "true", persist=True)
    specs = monitor_bus._load_persisted()
    assert specs["s"]["stream"] is True and specs["s"]["interval"] == 0.5
    assert "stream" not in specs["p"]         # a polled monitor's saved spec is unchanged
    monitor_bus.stop_all()
    assert sorted(monitor_bus.restore_persisted()) == ["p", "s"]
    kinds = {m["label"]: m["stream"] for m in monitor_bus.list_active()}
    assert kinds == {"s": True, "p": False}
    assert monitor_bus.source("s").kind == "monitor"
    monitor_bus.disarm("s"), monitor_bus.disarm("p")


def test_the_gate_applies_to_stream_lines(tmp_path):
    fifo = tmp_path / "in"
    os.mkfifo(fifo)
    monitor_bus.configure(gate={"enabled": True})
    monitor_bus.arm("s", f"exec cat {fifo}", stream=True, interval=0.2,
                    bypass="urgent", quiet="noise")
    with open(fifo, "w") as w:
        time.sleep(0.2)
        w.write("noise one\n")
        w.flush()
        assert collect(0.6) == []             # held, no wake
        w.write("urgent two\n")
        w.flush()
        items = collect(1.5, want=1)
    assert len(items) == 1 and items[0].endswith("urgent two")
    assert "noise one" in items[0]            # the held line rides on the wake as a digest


def test_wait_returns_on_a_stream_line(tmp_path):
    fifo = tmp_path / "in"
    os.mkfifo(fifo)
    monitor_bus.arm("s", f"exec cat {fifo}", stream=True)
    with open(fifo, "w") as w:
        time.sleep(0.2)
        monitor_bus.drain()
        w.write("ping\n")
        w.flush()
        began = time.monotonic()
        r = monitor_bus.wait(any_of=["s"], max_s=5)
    assert r["items"] == ["ping"] and time.monotonic() - began < 1.0


def test_identical_lines_are_two_events_unless_dedup_is_asked_for(tmp_path):
    import tools.monitor as tool
    out = tool.fn(label="s", command="echo same; sleep 0.5; echo same; sleep 5", stream=True,
                  interval_seconds=0.2, prefix="")
    assert "as a stream" in out
    assert collect(1.5, want=2) == ["same", "same"]
    assert "streaming" in tool.fn(action="list")
    monitor_bus.disarm("s")
    monitor_bus.arm("d", "echo same; sleep 0.5; echo same; sleep 5", stream=True,
                    interval=0.2, dedup=True)
    assert collect(1.2) == ["same"]


def test_the_tool_refuses_a_stream_without_a_command(tmp_path):
    import tools.monitor as tool
    f = tmp_path / "log"
    f.write_text("")
    assert tool.fn(label="s", path=str(f), stream=True).startswith("Error: 'stream' needs")
