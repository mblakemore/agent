"""`/telemetry steps on`: every step on the receiver, with secrets masked, and the reader."""
import http.server
import json
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import commands  # noqa: E402
import step_trace as S  # noqa: E402
import telemetry  # noqa: E402


@pytest.fixture
def receiver(monkeypatch):
    """An OTLP endpoint; .events are the label sets it got, .status what it answers."""
    got = SimpleNamespace(events=[], values=[], status=200, resources=[])

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if got.status == 200:
                for r in body["resourceMetrics"]:
                    got.resources.append({a["key"]: a["value"]["stringValue"] for a in r["resource"]["attributes"]})
                    for p in r["scopeMetrics"][0]["metrics"][0]["gauge"]["dataPoints"]:
                        got.events.append({a["key"]: a["value"]["stringValue"] for a in p["attributes"]})
                        got.values.append((int(p["timeUnixNano"]), p["asDouble"]))
            self.send_response(got.status)
            self.end_headers()

        def log_message(self, *a):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AGENTPY_TELEMETRY_OTLP_ENDPOINT", f"http://127.0.0.1:{server.server_port}/v1/metrics")
    monkeypatch.setenv("AGENTPY_TELEMETRY_INSTANCE", "me")
    monkeypatch.setattr(telemetry, "_enabled", True)
    yield got
    server.shutdown()


@pytest.fixture
def trace(monkeypatch):
    t = S.Trace()
    monkeypatch.setattr(S, "_SEND_EVERY", 60)       # the tests flush by themselves
    yield t
    t.stop()


def test_a_step_says_how_often_it_was_made_and_whether_anything_changed(receiver, trace):
    assert trace.start()
    run = {"command": "make test"}
    trace.call("exec_command", run, "[session: a] exit=1\nno", 4)
    trace.call("exec_command", run, "[session: a] exit=1\nno", 5)
    trace.call("exec_command", run, "[session: a] exit=0\nyes", 6)
    trace.call("write_file", {"path": "a.py", "content": "x = 1"}, "Error: no", 7)
    trace.call("read_file", {"path": "a.py", "offset": 3}, "", 8, how="deduped")
    trace.text("think", "Let me see.", 8)
    trace.text("say", "", 8)
    assert trace.flush()
    a, b, c, w, d, th = receiver.events
    assert (a["call"], a["out"], a["before"], a["turn"], a["tool"]) == ("make test", "exit 1", "0", "4", "exec_command")
    assert "same" not in a and (b["before"], b["same"]) == ("1", "yes") and (c["before"], c["out"]) == ("2", "ok") and "same" not in c
    assert w["call"] == "a.py" and w["out"] == "error" and d["call"] == "a.py offset=3" and d["out"] == "deduped"
    assert th == {"kind": "think", "n": "6", "turn": "8", "text": "Let me see."}
    assert not any("yes" == v for e in receiver.events for k, v in e.items() if k != "same")     # no tool output
    assert [n for _t, n in receiver.values] == [1, 2, 3, 4, 5, 6] and abs(receiver.values[0][0] / 1e9 - time.time()) < 60
    assert receiver.resources == [{"service.name": "agentpy", "service.instance.id": "me"}]
    trace.flush()
    assert len(receiver.events) == 6        # each once


def test_nothing_is_recorded_while_it_is_off(receiver, trace, monkeypatch):
    trace.call("read_file", {}, "x", 1)
    trace.text("say", "x")
    assert not trace._queue
    monkeypatch.setattr(telemetry, "_enabled", False)
    assert not trace.start() and not trace.on


def test_an_unreachable_receiver_gets_them_later_and_a_refusal_is_not_repeated(receiver, trace):
    trace.start()
    trace.text("say", "one")
    receiver.status = 503
    assert not trace.flush() and "503" in trace.error and len(trace._queue) == 1
    receiver.status = 200
    assert trace.flush() and trace.error == "" and receiver.events[0]["text"] == "one"
    trace.text("say", "two")
    receiver.status = 400
    assert not trace.flush() and "400" in trace.error and not trace._queue


def test_it_sends_by_itself(receiver, trace, monkeypatch):
    monkeypatch.setattr(S, "_SEND_EVERY", 0.02)
    trace.start()
    trace.text("say", "hello")
    end = time.time() + 5
    while not receiver.events and time.time() < end:
        time.sleep(0.01)
    assert receiver.events[0]["text"] == "hello"


FAKE = "abcd1234" + "efgh5678" * 2


@pytest.mark.parametrize("text", [
    f"curl -H 'Authorization: Bearer {FAKE}' x", f"export MY_API_KEY={FAKE}", f"mysql --password {FAKE}",
    f'{{"token": "{FAKE}"}}', f"git clone https://me:{FAKE}@host/x", "use sk" + f"-{FAKE} now", f"echo {FAKE}"])
def test_credentials_are_masked(text, monkeypatch):
    monkeypatch.setenv("SOME_SECRET", FAKE if text.startswith("echo") else "unrelated-value")
    assert FAKE not in S.mask(text) and "***" in S.mask(text)


@pytest.mark.parametrize("text", ["the token count is high", "tokens: 27852", "grep -rn password src/", "ls -la /tmp",
                                  "a secret sauce", "https://host:8080/a@b"])
def test_plain_words_are_not(text):
    assert S.mask(text) == text


def test_long_text_keeps_both_ends():
    out = S._clip("start " + "x" * 5000 + " end", 600)
    assert out.startswith("start") and out.endswith(" end") and len(out) < 620


def test_the_report_lists_the_steps_and_the_repeats():
    call = {"kind": "call", "tool": "exec_command", "call": "make", "out": "ok", "chars": "9", "turn": "3"}
    lines = S.report([(1.0, {**call, "before": "0"}), (2.0, {**call, "before": "1", "same": "yes"}),
                      (3.0, {"kind": "say", "turn": "4", "text": "Done."})])
    assert "exec_command: make  -> ok, 9 chars" in lines[0] and "made" not in lines[0]
    assert "[made 1x before, same result]" in lines[1] and "SAY: Done." in lines[2]
    assert "2 calls, 1 different" in lines[4] and "2x exec_command: make" in lines[5]


def test_the_command(receiver, monkeypatch):
    t = S.Trace()
    monkeypatch.setattr(S, "TRACE", t)
    cb, saved = mock.Mock(), []
    ctx = SimpleNamespace(cb=cb, log=mock.Mock(), set_telemetry_steps=saved.append, summary_state={"text": "so far"},
                          conversation_history=[{"role": "user", "content": "the task"}, {"role": "assistant", "content": "x"}])

    def said(line):
        cb.reset_mock()
        assert commands.handle_command(line, ctx)
        return " ".join(str(a) for a in cb.on_notice.call_args[0])
    assert "counts only" in said("/telemetry") and "as me" in said("/telemetry") and saved == []
    assert "not what the tools return" in said("/telemetry steps on") and t.on and saved == [True]
    t.flush()
    assert [(e["kind"], e["text"]) for e in receiver.events] == [("summary", "so far"), ("user", "the task")]
    said("/telemetry verbose off")
    assert not t.on and saved == [True, False]
    assert "usage" in said("/telemetry loud") and commands.timing("/telemetry steps on") == "now"
    monkeypatch.setattr(telemetry, "_enabled", False)
    assert "telemetry is off" in said("/telemetry steps on") and saved == [True, False]
