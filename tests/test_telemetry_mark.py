"""`| T` in the footer: telemetry is on and the receiver takes the uploads. Upload errors are
silenced, so this is the only sign that a wrong address drops everything."""
import http.server
import importlib.util
import os
import sys
import threading
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import telemetry  # noqa: E402

pytest.importorskip("prompt_toolkit")
import tui  # noqa: E402


@pytest.fixture(autouse=True)
def restore(monkeypatch):
    for name in ("_enabled", "_sent_ok", "on_change", "_provider"):
        monkeypatch.setattr(telemetry, name, getattr(telemetry, name))


def _bar(monkeypatch, columns=120):
    s = tui.TuiSession(history=[], summary_state={"text": "", "up_to": 0}, config={}, ctx_size=1000,
                       cb=mock.Mock(verbose=False), estimate_tokens=lambda m: 1)
    monkeypatch.setattr(os, "get_terminal_size", lambda *a: os.terminal_size((columns, 24)))
    from prompt_toolkit.formatted_text import to_formatted_text
    return s, lambda: "".join(t[1] for t in to_formatted_text(s._toolbar())).split("\n")[1]


@pytest.mark.parametrize("enabled,sent,shown", [(True, True, True), (True, False, False), (False, True, False)])
def test_the_mark_follows_the_uploads(monkeypatch, enabled, sent, shown):
    _s, line = _bar(monkeypatch)
    telemetry._enabled, telemetry._sent_ok = enabled, sent
    text = line()
    folder = tui._shorten_cwd(os.getcwd())
    assert text.startswith(f" : {folder} | T " if shown else f" : {folder}  ")
    assert len(text) == 120                 # the key hints stay at the right edge


def test_a_long_path_does_not_push_the_mark_out(monkeypatch):
    _s, line = _bar(monkeypatch, columns=40)
    monkeypatch.setattr(tui, "_shorten_cwd", lambda p: "/very/long" * 9 + "/echo")
    telemetry._enabled = telemetry._sent_ok = True
    first = line()[:40]
    assert first.startswith(" : …") and first.endswith("/echo | T ")


def test_a_change_redraws_once(monkeypatch):
    telemetry._sent_ok, calls = False, []
    telemetry.on_change = lambda: calls.append(1)
    for ok in (True, True, False, False):
        telemetry._note_result(ok)
    assert len(calls) == 2
    telemetry.on_change = lambda: 1 / 0     # a broken screen never breaks the upload
    telemetry._note_result(True)


@pytest.mark.skipif(importlib.util.find_spec("opentelemetry.sdk") is None if importlib.util.find_spec("opentelemetry")
                    else True, reason="opentelemetry not installed")
def test_against_a_receiver_that_takes_then_refuses(monkeypatch):
    status = [200]

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status[0])
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("AGENTPY_TELEMETRY", "1")
    monkeypatch.setenv("AGENTPY_TELEMETRY_OTLP_ENDPOINT", f"http://127.0.0.1:{srv.server_port}/v1/metrics")
    telemetry._sent_ok = False
    try:
        assert telemetry.init() and not telemetry.working()      # nothing sent yet
        telemetry._provider.force_flush()
        assert telemetry.working()
        status[0] = 400
        telemetry._provider.force_flush()
        assert not telemetry.working()
        status[0] = 200
        telemetry._provider.force_flush()
        assert telemetry.working()
    finally:
        telemetry.shutdown()
        srv.shutdown()
