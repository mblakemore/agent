"""The model server goes away in the middle of a reply (llama-server out of memory, started again
by its script): the partial reply is dropped, the turn is sent again after a pause, and only a
server that stays away ends the run, as a backend error and never as completed."""
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import agent
import llm_backend
import pytest
import requests

log = logging.getLogger("test")
LOST = requests.exceptions.ChunkedEncodingError("Response ended prematurely")
REFUSED = requests.exceptions.ConnectionError("Connection refused")


def text(s):
    return {"choices": [{"delta": {"content": s}}]}


def dies_after(*chunks):
    yield from chunks
    raise LOST


@pytest.fixture
def run(agent_loop_mocks, monkeypatch):
    waits, said = [], []
    monkeypatch.setattr(agent, "_SERVERS_SEEN", set())
    monkeypatch.setattr(agent, "_calculate_retry_delay", lambda n: waits.append(n) or 0)
    monkeypatch.setattr(agent, "_emit", lambda *a, **k: said.append(a))

    def go(*replies):
        sent, left = [], list(replies)

        def request(log, **kw):
            sent.append(json.loads(json.dumps(kw["json"]["messages"], default=str)))
            r = left.pop(0) if len(left) > 1 else left[0]
            r = r() if callable(r) else r
            if isinstance(r, Exception):
                raise r
            return iter(r)
        monkeypatch.setattr(agent, "_llm_request", request)
        history = [{"role": "user", "content": "do it"}]
        result = agent.run_agent_single(history, {"text": "", "up_to": 0}, [], log)
        return result, history, sent, waits, said
    return go


def test_the_turn_is_sent_again_without_the_partial_reply(run):
    result, history, sent, waits, said = run(lambda: dies_after(text("half an ans")), [text("the whole answer")])
    assert result != "error" and len(sent) == 2 and waits == [0]
    assert "half an ans" not in json.dumps(history) and history[-1]["content"] == "the whole answer"
    assert any("Lost the model server" in str(a) for a in said) and not any(a[0] == "on_error" for a in said)


def test_a_tool_call_from_a_lost_reply_does_not_run(run, agent_loop_mocks):
    ran = []
    agent.MAP_FN["exec_command"], old = (lambda **k: ran.append(k) or "ok"), agent.MAP_FN["exec_command"]
    try:
        call = {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "t1", "type": "function", "function": {
            "name": "exec_command", "arguments": '{"command": "rm x"}'}}]}}]}
        _, history, _, _, _ = run(lambda: dies_after(call), [text("done")])
    finally:
        agent.MAP_FN["exec_command"] = old
    assert ran == [] and not any(m.get("tool_calls") for m in history)


def test_a_server_that_stays_away_ends_the_run_as_an_error(run):
    result, history, sent, waits, said = run(lambda: dies_after())
    assert result == "error" and len(sent) == agent._SERVER_LOST_MAX + 1
    assert waits == list(range(agent._SERVER_LOST_MAX))
    assert any(a[0] == "on_error" and "continue" in a[1] for a in said) and len(history) == 1


def test_a_refused_connection_is_waited_out_only_when_the_server_had_answered(run):
    result, _, sent, _, _ = run(REFUSED)
    assert result == "error" and len(sent) == 1
    agent._SERVERS_SEEN.add(getattr(agent._main_backend, "base_url", None))
    result, history, sent, _, _ = run(REFUSED, REFUSED, [text("back")])
    assert result != "error" and len(sent) == 3 and history[-1]["content"] == "back"


def test_the_wait_can_be_cancelled(run, monkeypatch):
    monkeypatch.setattr(agent, "_calculate_retry_delay", lambda n: 30)
    real, calls = agent.check_cancelled, []

    def check():
        calls.append(1)
        if len(calls) > 2:
            raise agent.CancelledError()
        real()
    monkeypatch.setattr(agent, "check_cancelled", check)
    t0 = time.monotonic()
    assert run(lambda: dies_after())[0] == "cancelled" and time.monotonic() - t0 < 5


class _Server:
    """A model server on a real port that can die in the middle of a reply."""

    def __init__(self, port=0, die=False):
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "15")
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')

            def do_POST(self):
                outer.posts += 1
                self.rfile.read(int(self.headers["Content-Length"]))
                self.close_connection = True
                if outer.die == "silent":
                    self.connection.close()
                    return
                if outer.die:
                    self.send_response(200)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    line = b"data: " + json.dumps(text("half")).encode() + b"\n\n"
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
                    return          # no last chunk: what a killed process leaves
                body = json.dumps({"choices": [{"message": {"content": "GOAL: x"}, "finish_reason": "stop"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        ThreadingHTTPServer.allow_reuse_address = True
        self.posts, self.die = 0, die
        self.srv = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


def test_a_killed_server_raises_what_the_loop_catches():
    s = _Server(die=True)
    try:
        b = llm_backend.LlamacppBackend({"base_url": f"http://127.0.0.1:{s.port}", "model": "m"})
        got = []
        with pytest.raises(requests.exceptions.RequestException):
            for c in agent._iter_stream_chunks(b.stream_chat(log, json={"messages": []}, stream=True, timeout=5)):
                got.append(c)
        assert got == [text("half")]
    finally:
        s.stop()


def test_a_summary_waits_for_the_server_to_come_back(monkeypatch):
    s = _Server()
    b = llm_backend.LlamacppBackend({"base_url": f"http://127.0.0.1:{s.port}", "model": "m"})
    again = []
    try:
        assert b.complete(prompt="p", timeout=120) == "GOAL: x"
        s.die = "silent"
        port = s.port

        def restart():
            s.stop()
            time.sleep(0.5)
            again.append(_Server(port))
        threading.Timer(0.3, restart).start()
        real = time.sleep
        monkeypatch.setattr(llm_backend.time, "sleep", lambda d: real(min(d, 0.6)))
        assert b.complete(prompt="p", timeout=120) == "GOAL: x"
        assert again and again[0].posts == 1
    finally:
        for x in again:
            x.stop()


def test_a_summary_does_not_wait_for_a_server_that_never_answered_or_on_a_short_budget(monkeypatch):
    b = llm_backend.LlamacppBackend({"base_url": "http://127.0.0.1:9", "model": "m"})
    monkeypatch.setattr(llm_backend.time, "sleep", lambda d: pytest.fail("waited"))
    with patch("llm_backend.requests.post", side_effect=REFUSED):
        with pytest.raises(requests.exceptions.ConnectionError):
            b.complete(prompt="p", timeout=120)
        b._answered = True
        with pytest.raises(requests.exceptions.ConnectionError):
            b.complete(prompt="p", timeout=10)
