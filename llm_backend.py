"""LLM backend abstraction for agent.py.

See ``plan/bedrock-integration.md`` for the full design rationale. This module
implements the backend surface: a ``Backend`` Protocol, a concrete
``LlamacppBackend`` wrapping the llama.cpp / OpenAI-compatible HTTP transport,
a ``BedrockBackend`` (AWS Bedrock Chat gateway, with spend tracking and
credential rotation via ``bedrock_store``), a ``FoundryBackend``
(Anthropic-native), an ``AICommonsBackend`` (UCSB AI Commons over the
Anthropic Messages API; see aicommons-integration.md), and a
``build_backend(cfg)`` factory dispatching on ``cfg["kind"]``. (WS8.6: an earlier revision of this docstring claimed
Bedrock was unimplemented — stale since the Phase-2 port landed.)

Key decisions reflected in this module (see plan § 24 decision log):

- D1: Single ``Backend`` class exposing both streaming and non-streaming
  methods. The method set is small; two narrow protocols would double the
  registry and force dual instantiation when main and summary share a kind.
- D2: ``stream_chat()`` returns a ``requests.Response`` whose ``iter_lines``
  yields OpenAI-style SSE deltas — same shape the agent's existing loop
  already consumes (``agent.py`` around line 1963). Phase 2 will revisit
  this return type if Bedrock needs to synthesize SSE.
- D3: Config shape is the ``backends`` registry with ``main`` and ``summary``
  pointers; each backend dict carries its own ``kind`` field.
- D5: Default when nothing is configured is both backends = llamacpp at
  today's URLs (:8080 main, :8082 summary). Rollback-safe.
- D7: Token counts for non-llamacpp backends are approximate (a chars-based
  estimate) — over-reserves context, which is the safe direction.
- D9: ``detect_ctx_size()`` returns ``None`` when a backend can't introspect;
  callers already handle ``None``.
- D10: Cancellation flows through a ``cancel_check`` callback threaded from
  the agent's existing ``check_cancelled()`` plumbing.
- D11: The Bedrock factory path (Phase 2) reads env vars once at backend
  construction; we do not wire env reads into backend ``__init__`` itself.

Import boundary: this module does not import ``agent``. Callers instantiate
backends via ``build_backend(cfg)`` and pass them in.
"""

from __future__ import annotations

import contextlib
import json
import re
import logging
import os
import random
import sys
import tempfile
import threading
import time
from datetime import date
from pathlib import Path
from typing import Callable, Iterator, Protocol

import requests


# ── Internal retry / exception scaffolding (parallels agent.py defaults) ──


class ContextOverflowError(Exception):
    """Raised when the server returns persistent 500s likely due to context overflow."""

    pass


class ConfigError(Exception):
    """Raised when backend construction fails due to a missing / invalid config."""

    pass


class BudgetExceeded(Exception):
    """Raised when a spend cap or quota has been exceeded: the daily Bedrock
    spend cap (plan § 6.5 / § 17 K14) or an AI Commons monthly allowance."""

    pass


# The pre-AI-Commons name; failover and callers still catch it under this name.
BedrockBudgetExceeded = BudgetExceeded


class BackendUnavailableError(requests.exceptions.ConnectionError):
    """A transient backend failure that outlived the transport's own retries
    (throttling, overload, 5xx, a dropped connection). Subclasses the requests
    error so the agent's failover and request-error paths handle it unchanged."""


class GatewayTimeoutError(requests.exceptions.HTTPError):
    """A gateway 504 (response too slow to produce). Its message starts with
    "504" so the agent's size-reduction-hint path recognises it."""


class BackendRequestError(requests.exceptions.HTTPError):
    """A request the backend rejected for a reason retrying won't fix."""


# Defaults chosen to match agent.py's current behavior.
_DEFAULT_RETRY_CFG = {
    "max_retries": 10,
    "base_delay_seconds": 2,
    "max_delay_seconds": 60,
    "backoff_multiplier": 2.0,
    "jitter_factor": 0.1,
}

_LLM_REQUEST_TIMEOUT = 300  # 5 minutes per request
_RESTART_WAIT_S = 60        # a crashed llama-server under a restart script is back in about 20 s


def _calc_retry_delay(attempt: int, cfg: dict) -> float:
    base = cfg["base_delay_seconds"]
    mult = cfg["backoff_multiplier"]
    max_d = cfg["max_delay_seconds"]
    jitter = cfg["jitter_factor"]
    delay = min(base * (mult ** attempt), max_d)
    if jitter > 0:
        span = delay * jitter
        delay = max(0.0, delay + random.uniform(-span, span))
    return round(delay, 2)


_OVERFLOW_MARKERS = (
    "exceeds the available context size", "exceed the available context", "context shift is disabled",
    "prompt is too long", "context size", "n_ctx", "too many tokens", "maximum context length",
    "context_length_exceeded", "input is too long",
)


def _response_body_head(response) -> str:
    """First 600 chars of a response body, lower-cased; '' when unreadable. Never raises."""
    try:
        text = getattr(response, "text", "")
        if not isinstance(text, str):        # bytes, None, a test double — not a body we can read
            return ""
        return text[:600].lower()
    except Exception:  # noqa: BLE001
        return ""


def _looks_like_context_overflow(body: str) -> bool:
    """True when a server error body names a context/length overflow (llama.cpp and the
    OpenAI-style phrasings). A body-less or unrelated 500 is NOT an overflow verdict."""
    b = (body or "").lower()
    return any(m in b for m in _OVERFLOW_MARKERS)


def _refuse_overflow(response) -> None:
    """Raise ContextOverflowError for a 400 or 413 whose body names an overflow. Newer llama.cpp
    answers 400 (exceed_context_size_error) where it used to answer 500; read as a plain bad
    request it ended the turn, and every "continue" sent the same request again."""
    if response.status_code in (400, 413):
        body = _response_body_head(response)
        if _looks_like_context_overflow(body):
            raise ContextOverflowError(f"HTTP {response.status_code} names a context overflow: {body[:160]!r}")


def _is_conn_refused(e) -> bool:
    """True for 'server not listening' — a dead port, distinct from a slow
    5xx/timeout that might recover. Retrying a refused connection through the
    full backoff is ~2min of scary tracebacks at a port that won't answer."""
    s = str(e)
    return "Connection refused" in s or "Failed to establish a new connection" in s


def _refused_retry_cap(e, max_retries: int, base_url: str, log, attempt: int) -> int:
    """Effective retry cap for this error. Refused connections get a short
    budget (covers a server still starting up) instead of the full backoff,
    with ONE plain actionable line naming the endpoint (2026-08-16: a user who
    forgot to start llama-server got ~2min of NewConnectionError walls)."""
    if not _is_conn_refused(e):
        return max_retries
    if attempt == 0:  # once, not on every short retry
        port = base_url.rstrip("/").rsplit(":", 1)[-1]
        log.warning(
            "Cannot reach the model server at %s — is it running? "
            "(e.g. `llama-server --port %s`). Short-retrying, then giving up.",
            base_url, port)
    return min(3, max_retries)


def _debug_dump_payload(direction: str, body, *, kind: str = "request") -> None:
    """Dump a request/response payload when ``AGENT_DEBUG_PAYLOAD`` is set.

    Truthy values: ``1``, ``true``, ``stderr`` → pretty-print to stderr.
    Any other value is treated as a file path; JSONL is appended.
    """
    setting = os.environ.get("AGENT_DEBUG_PAYLOAD", "")
    if not setting:
        return
    try:
        text = json.dumps(body, indent=2, default=str) if isinstance(body, (dict, list)) else str(body)
    except Exception as e:
        text = f"<unserializable payload: {e}>"
    if setting.lower() in ("1", "true", "yes", "stderr"):
        sys.stderr.write(f"\n--- AGENT_DEBUG_PAYLOAD {direction} ({kind}) ---\n{text}\n--- end ---\n")
        sys.stderr.flush()
    else:
        try:
            with open(setting, "a", encoding="utf-8") as fh:
                fh.write(f"--- {direction} ({kind}) ---\n{text}\n--- end ---\n\n")
        except OSError as e:
            sys.stderr.write(f"AGENT_DEBUG_PAYLOAD write failed ({setting}): {e}\n")


def _synthesize_delta_stream(payload: dict):
    """Convert a non-streaming chat-completion JSON body into delta chunks.

    Lets the agent loop's SSE parser (path b in ``_iter_stream_chunks``)
    consume non-streamed responses unchanged. Emits, in order:
      - one ``delta.content`` chunk if the message has text content
      - one ``delta.tool_calls`` chunk per tool call (with stable ``index``,
        ``id``, ``function.name``, and full ``function.arguments`` string)
      - a final ``usage`` chunk if the response carried usage stats
    """
    choices = payload.get("choices") or []
    if choices:
        msg = choices[0].get("message", {}) or {}
        content = msg.get("content")
        if content:
            yield {"choices": [{"index": 0, "delta": {"content": content}}]}
        tool_calls = msg.get("tool_calls") or []
        for i, tc in enumerate(tool_calls):
            fn = tc.get("function", {}) or {}
            yield {
                "choices": [{
                    "index": 0,
                    "delta": {
                        "tool_calls": [{
                            "index": i,
                            "id": tc.get("id", ""),
                            "type": tc.get("type", "function"),
                            "function": {
                                "name": fn.get("name", ""),
                                "arguments": fn.get("arguments", ""),
                            },
                        }],
                    },
                }],
            }
    usage = payload.get("usage")
    if usage:
        yield {"choices": [], "usage": usage}


# ── Protocol ───────────────────────────────────────────────────────────


# ── One probe per server, at boot ─────────────────────────────────────
#
# At boot every role is checked: main, summary, advisor. Roles on the same server
# (the same gateway and key, or the same llama.cpp URL) would each hit /health,
# /v1/models and the quota endpoint again; inside the boot window the second and
# later checks reuse the first's answer. Each role still validates its own model
# against the shared model list, so the banner row stays per role. Outside the
# window nothing is remembered or reused: failover, the setup doctor and /model
# must always ask the server.
_PROBES: dict[tuple, tuple[float, object]] = {}
_PROBE_TTL_S = 120.0
_boot_open = False


@contextlib.contextmanager
def boot_probes():
    """Open the shared-probe window for the boot checks; closed and cleared on exit."""
    global _boot_open
    _PROBES.clear()
    _boot_open = True
    try:
        yield
    finally:
        _boot_open = False
        _PROBES.clear()


def probe_key(kind: str, base_url: str, api_key: str | None = "") -> tuple:
    """The record key for a server: the URL without a trailing slash, plus the key."""
    return (kind, (base_url or "").rstrip("/"), api_key or "")


def remember_probe(server: tuple, result) -> None:
    if _boot_open:
        _PROBES[server] = (time.monotonic(), result)


def recall_probe(server: tuple, quiet: bool = False):
    """The result of an earlier boot probe of ``server`` within the TTL, else None."""
    if not _boot_open:
        return None
    hit = _PROBES.get(server)
    if not hit:
        return None
    at, result = hit
    age = time.monotonic() - at
    if age > _PROBE_TTL_S:
        _PROBES.pop(server, None)
        return None
    if not quiet:
        logging.getLogger("llm_backend").info("health: %s answered by a probe %ds ago — reused",
                                              server[1], int(age))
    return result


def forget_probes() -> None:
    """Clear the record and close the window."""
    global _boot_open
    _boot_open = False
    _PROBES.clear()


class Backend(Protocol):
    """Backend Protocol.

    Concrete backends expose a uniform surface for the agent. Every backend
    must carry a ``kind`` string, a ``model`` string, and a ``base_url``
    string so logging / telemetry can report which transport served a given
    call.
    """

    kind: str
    model: str
    base_url: str

    def health(self, timeout: int = 3) -> tuple[bool, str]: ...

    # agent.py's /model picker and probes pass timeout= to every backend
    def detect_ctx_size(self, timeout: int = 3) -> int | None: ...

    def list_models(self, timeout: int = 3) -> list[str]: ...

    def stream_chat(
        self,
        log: logging.Logger,
        *,
        json: dict,
        stream: bool = True,
        timeout: tuple[int, int] | int = (30, 300),
    ) -> "requests.Response": ...

    def complete(
        self,
        *,
        prompt: str,
        gen_params: dict | None = None,
        cancel_check: Callable[[], None] | None = None,
        timeout: float = 120,
    ) -> str: ...
    # gen_params carries the sampling keys a backend knows (max_tokens, temperature, ...)
    # and one switch: "thinking": "off" asks a reasoning backend for a plain completion,
    # for the short one-shot answers (the gate's verdict, the skill pick, F3) that a
    # thinking block would otherwise crowd out of a small max_tokens. A backend without
    # thinking ignores it and must not forward it as a sampling parameter.


class CutText(str):
    """A completion the token limit ended: its last words, and whatever was to follow, are missing."""


# ── FakeBackend (F8b test seam) ─────────────────────────────────────────
#
# The test suite blocked live-endpoint escapes by CONVENTION (patching a wrapper symbol); a
# refactor moved a path off the patched symbol and tests silently hit a live server. The
# structural seam: build_backend is the sole constructor, and under AGENT_FAKE_BACKEND=1 (or
# kind: "fake") it returns this scriptable backend. No socket is ever opened. Responses are
# OpenAI-style streaming chunks, the same shape agent.py parses from llama.cpp.


class _FakeResponse:
    """Just enough of requests.Response for the SSE loop: status_code, iter_lines, json."""

    def __init__(self, lines, status_code=200, exc=None):
        self.status_code = status_code
        self._lines = list(lines)
        self.text = ""
        self._exc = exc          # raised when the stream is iterated: the mid-stream failure case

    def iter_lines(self, *_a, **_k):
        # the live SSE loop calls iter_lines(decode_unicode=False); accept and ignore kwargs
        if self._exc is not None:
            raise self._exc
        return iter(self._lines)

    def json(self):
        return {}

    def raise_for_status(self):
        return None


class FakeBackend:
    """Scriptable backend. ``script`` is a list of items, consumed in order per stream_chat call:
    a str → one text delta; a dict with ``tool_calls`` → tool-call deltas; a dict with
    ``lines`` → raw SSE lines verbatim; an Exception instance → raised. When the script runs
    out, ``default`` is served (a short text) so a run always terminates. ``calls`` records
    every request body, so a test can assert on what was sent (seed, messages, budget)."""

    kind = "fake"

    def __init__(self, cfg=None, script=None, default="ok"):
        cfg = cfg or {}
        self.model = cfg.get("model") or "fake-model"
        self.base_url = cfg.get("base_url") or "fake://"
        self.script = list(script if script is not None else cfg.get("script") or [])
        self.default = default
        self.calls = []
        self.ctx_size = int(cfg.get("ctx_size") or 32768)
        self.stream_enabled = True

    # ── protocol ──
    def health(self, timeout: int = 3):
        return True, "fake backend"

    def detect_ctx_size(self, timeout: int = 3):
        return self.ctx_size

    def list_models(self, timeout: int = 3):
        return [self.model]

    @staticmethod
    def _sse(payload):
        import json as _json
        return f"data: {_json.dumps(payload)}".encode()

    def _render(self, item):
        if isinstance(item, Exception):
            raise item
        if isinstance(item, dict) and "lines" in item:
            return list(item["lines"])
        if isinstance(item, dict) and "tool_calls" in item:
            lines = [self._sse({"choices": [{"delta": {"tool_calls": [tc]}}]}) for tc in item["tool_calls"]]
        else:
            lines = [self._sse({"choices": [{"delta": {"content": str(item)}}]})]
        usage = item.get("usage") if isinstance(item, dict) else None
        if usage:
            lines.append(self._sse({"choices": [], "usage": usage}))
        lines.append(b"data: [DONE]")
        return lines

    def stream_chat(self, log, *, json=None, stream=True, timeout=(30, 300), **extra):
        self.calls.append(dict(json or {}))
        item = self.script.pop(0) if self.script else self.default
        if isinstance(item, dict) and "stream_error" in item:
            # the request succeeds, the STREAM fails — the mid-stream failure the loop's
            # streaming handler exists for (review finding 3)
            return _FakeResponse([], exc=RuntimeError(str(item["stream_error"])))
        return _FakeResponse(self._render(item))

    def complete(self, *, prompt, gen_params=None, cancel_check=None, timeout=120):
        self.calls.append({"prompt": prompt, "gen_params": gen_params})
        item = self.script.pop(0) if self.script else self.default
        if isinstance(item, Exception):
            raise item
        return str(item) if not isinstance(item, dict) else str(item.get("text", ""))


# ── LlamacppBackend ────────────────────────────────────────────────────


# Effort ladder used to find the nearest level a llama.cpp chat template supports.
_REASONING_LADDER = ("minimal", "low", "medium", "high", "xhigh", "max")


def nearest_reasoning_level(effort: str, levels) -> str | None:
    """Map an effort (``low``..``max``) to the nearest of ``levels`` on the ladder above;
    on a tie the higher level wins. "none"/"off" and levels off the ladder are never picked.
    ``None`` when ``effort`` is off the ladder or no level qualifies."""
    if effort not in _REASONING_LADDER:
        return None
    want = _REASONING_LADDER.index(effort)
    best = None
    for lvl in levels or []:
        if lvl not in _REASONING_LADDER:
            continue
        d = abs(_REASONING_LADDER.index(lvl) - want)
        rank = (d, -_REASONING_LADDER.index(lvl))
        if best is None or rank < best[0]:
            best = (rank, lvl)
    return best[1] if best else None


def _empty_tool_args_to_object(body):
    """A copy of a chat request in which every assistant tool call whose ``arguments`` is empty
    or blank says ``"{}"``. A tool called with nothing to pass is recorded with an empty string
    (see tool_args); hosted gateways accept that on replay, llama.cpp answers HTTP 500 "Failed to
    parse tool call arguments as JSON" and the whole resumed history is refused. Returns ``body``
    itself when nothing needs fixing."""
    msgs = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(msgs, list):
        return body
    fixed = None
    for i, m in enumerate(msgs):
        calls = m.get("tool_calls") if isinstance(m, dict) else None
        if not isinstance(calls, list):
            continue
        new_calls, changed = [], False
        for tc in calls:
            fn = tc.get("function") if isinstance(tc, dict) else None
            args = fn.get("arguments") if isinstance(fn, dict) else None
            if isinstance(fn, dict) and (args is None or (isinstance(args, str) and not args.strip())):
                tc = {**tc, "function": {**fn, "arguments": "{}"}}
                changed = True
            new_calls.append(tc)
        if changed:
            if fixed is None:
                fixed = list(msgs)
            fixed[i] = {**m, "tool_calls": new_calls}
    return body if fixed is None else {**body, "messages": fixed}


def _drop_tool_images(body):
    """A copy of a chat request without the `_images` side key on tool messages
    (anthropic_wire.IMAGES_KEY): an OpenAI-compatible server ignores it, so its
    base64 is only extra bytes. The text placeholder in `content` stays. Returns
    ``body`` itself when no message carries images."""
    msgs = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(msgs, list) or not any(isinstance(m, dict) and "_images" in m for m in msgs):
        return body
    return {**body, "messages": [{k: v for k, v in m.items() if k != "_images"}
                                 if isinstance(m, dict) and "_images" in m else m
                                 for m in msgs]}


class LlamacppBackend:
    """Concrete backend for llama.cpp / OpenAI-compatible HTTP servers.

    Wraps the request plumbing that was previously at module scope in
    ``agent.py`` (``_llm_request``, ``_summary_request`` and the health, context-size and
    model-list probes). Behavior matches the
    pre-refactor code — this is a pure refactor carrier for Phase 1.
    """

    kind = "llamacpp"

    def __init__(self, cfg: dict):
        self._cfg = cfg
        self.base_url = cfg.get("base_url", "http://127.0.0.1:8080")
        self.model = cfg.get("model", "")
        self._retry_cfg = cfg.get("retry", _DEFAULT_RETRY_CFG)
        self.enabled = cfg.get("enabled", True)
        self._answered = False      # it has answered a summary: gone now means restarting
        self.max_wait_on_save = cfg.get("max_wait_on_save", 10)
        # OpenAI-compatible endpoints (OpenAI, OpenRouter, Together, …) require
        # a bearer token. Config takes precedence; OPENAI_API_KEY is the
        # fallback. Empty/absent → no Authorization header (local llama.cpp).
        self.api_key = cfg.get("api_key") or os.environ.get("OPENAI_API_KEY", "")
        # Some OpenAI-compatible gateways collapse `stream:true` + `tools` into
        # a single non-SSE JSON response, breaking the streamed tool-call path.
        # Setting ``"stream": false`` in the backend config forces non-streaming
        # POSTs and synthesizes a one-shot delta stream from the JSON body.
        self.stream_enabled = bool(cfg.get("stream", True))
        # Reasoning effort (`effort`, `--effort`, `/effort`): sent as llama.cpp's
        # `reasoning_effort` when the server's template supports it (reasoning_effort_for).
        self.effort = str(cfg.get("effort") or "").strip().lower()

    def _auth_headers(self) -> dict:
        """Authorization header for API-keyed endpoints; empty dict otherwise."""
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    # ── Introspection probes ──

    def health(self, timeout: int = 3) -> tuple[bool, str]:
        """Probe the LLM endpoint. Return ``(ok, detail)``.

        llama.cpp exposes ``/health``; generic OpenAI-compatible servers do
        not. When ``/health`` is missing (404) or rejects the request (401/405),
        fall back to ``/v1/models`` so a keyed remote endpoint still reports
        healthy. During boot, a server another role probed moments ago is not probed again.
        """
        server = probe_key("llamacpp", self.base_url, self.api_key)
        hit = recall_probe(server)
        if hit is not None:
            return hit
        result = self._probe_health(timeout)
        remember_probe(server, result)
        return result

    def _probe_health(self, timeout: int = 3) -> tuple[bool, str]:
        try:
            resp = requests.get(
                f"{self.base_url}/health", headers=self._auth_headers(), timeout=timeout
            )
            if resp.status_code == 200:
                return True, "ok"
            if resp.status_code in (401, 403, 404, 405):
                return self._health_via_models(timeout)
            return False, f"HTTP {resp.status_code}"
        except requests.Timeout:
            return False, "timeout"
        except requests.ConnectionError:
            return False, "unreachable"
        except requests.RequestException as e:
            return False, str(e)[:60]

    def _health_via_models(self, timeout: int = 3) -> tuple[bool, str]:
        """Fallback health check for servers without ``/health``."""
        try:
            resp = requests.get(
                f"{self.base_url}/v1/models", headers=self._auth_headers(), timeout=timeout
            )
            if resp.status_code == 200:
                return True, "ok"
            if resp.status_code == 403:
                # Can't verify — endpoint restricted but server is reachable
                return True, "assumed ok (403 on health)"
            return False, f"HTTP {resp.status_code}"
        except requests.Timeout:
            return False, "timeout"
        except requests.ConnectionError:
            return False, "unreachable"
        except requests.RequestException as e:
            return False, str(e)[:60]

    def detect_ctx_size(self, timeout: int = 3) -> int | None:
        """Query llama-server ``/slots`` endpoint and return n_ctx for slot 0, or None."""
        try:
            resp = requests.get(
                f"{self.base_url}/slots", headers=self._auth_headers(), timeout=timeout
            )
            if resp.status_code != 200:
                return None
            slots = resp.json()
            if slots and isinstance(slots, list):
                return slots[0].get("n_ctx")
        except (requests.RequestException, ValueError, KeyError, IndexError):
            pass
        return None

    def list_models(self, timeout: int = 3) -> list[str]:
        """Query ``/v1/models`` and return a list of model id strings, or ``[]``.
        Shared between roles on the same server during boot."""
        server = probe_key("llamacpp-models", self.base_url, self.api_key)
        hit = recall_probe(server)
        if hit is not None:
            return list(hit)
        try:
            resp = requests.get(
                f"{self.base_url}/v1/models", headers=self._auth_headers(), timeout=timeout
            )
            if resp.status_code != 200:
                return []
            data = resp.json()
            ids = [m.get("id", "") for m in data.get("data", []) if m.get("id")]
        except (requests.RequestException, ValueError, KeyError):
            return []
        remember_probe(server, ids)
        return ids

    def check_tool_caps(self, timeout: int = 3) -> dict:
        """Query ``/props`` for ``chat_template_caps``. Returns ``{}`` on failure or non-llamacpp servers."""
        try:
            resp = requests.get(
                f"{self.base_url}/props", headers=self._auth_headers(), timeout=timeout
            )
            if resp.status_code == 200:
                return resp.json().get("chat_template_caps", {})
        except (requests.RequestException, ValueError, KeyError):
            pass
        return {}

    # ── Reasoning effort (llama.cpp `reasoning_effort`) ──

    _caps_cache: dict | None = None
    _caps_failed_at: float = 0.0
    _CAPS_RETRY_S = 60.0

    def reasoning_caps(self, timeout: int = 3) -> dict:
        """``chat_template_caps`` from ``/props``, fetched once and cached on the backend.
        A failed fetch returns ``{}`` and is not retried for a minute."""
        if self._caps_cache is not None:
            return self._caps_cache
        if self._caps_failed_at and time.monotonic() - self._caps_failed_at < self._CAPS_RETRY_S:
            return {}
        caps = {}
        try:
            resp = requests.get(
                f"{self.base_url}/props", headers=self._auth_headers(), timeout=timeout
            )
            if resp.status_code == 200:
                caps = resp.json().get("chat_template_caps") or {}
                if isinstance(caps, dict):
                    self._caps_cache = caps
                    return caps
        except (requests.RequestException, ValueError, KeyError, AttributeError):
            pass
        self._caps_failed_at = time.monotonic()
        return {}

    def reasoning_effort_for(self, effort: str | None) -> str | None:
        """The ``reasoning_effort`` to send for a role's ``effort``, or ``None`` to send nothing:
        no effort set, the server does not report ``supports_reasoning_effort``, or ``/props``
        failed. Otherwise the supported level nearest ``effort`` (ties go up)."""
        effort = str(effort or "").strip().lower()
        if not effort:
            return None
        caps = self.reasoning_caps()
        if not caps.get("supports_reasoning_effort"):
            return None
        return nearest_reasoning_level(effort, caps.get("reasoning_effort_levels") or [])

    def reasoning_extras(self, effort: str | None, *, thinking: bool, budget=None) -> dict:
        """Top-level request keys for reasoning control on a thinking request: ``reasoning_effort``
        (see reasoning_effort_for) and ``thinking_budget_tokens`` when ``budget`` is a
        non-negative int. ``{}`` when thinking is off, so a no-thinking request is unchanged."""
        if not thinking:
            return {}
        out = {}
        level = self.reasoning_effort_for(effort)
        if level:
            out["reasoning_effort"] = level
        if isinstance(budget, int) and not isinstance(budget, bool) and budget >= 0:
            out["thinking_budget_tokens"] = budget
        return out

    # ── Main-path: streaming chat ──

    def stream_chat(
        self,
        log: logging.Logger,
        *,
        json: dict | None = None,
        stream: bool = True,
        timeout: tuple[int, int] | int = (30, 300),
        **extra_kwargs,
    ) -> "requests.Response":
        """POST to ``/v1/chat/completions`` with retries and exponential backoff.

        Returns the ``requests.Response`` object so the caller can
        ``iter_lines()`` over it. Mirrors the pre-refactor ``_llm_request``
        signature exactly so existing test patches against ``agent._llm_request``
        continue to work. Any extra kwargs are forwarded to ``requests.post``.

        Raises ``ContextOverflowError`` after 3 consecutive 500s.
        """
        json = _drop_tool_images(_empty_tool_args_to_object(json))
        if not self.stream_enabled:
            return self._nonstream_chat(log, json_body=json, timeout=timeout, **extra_kwargs)

        cfg = self._retry_cfg
        max_retries = cfg["max_retries"]
        consecutive_500s = 0
        consecutive_504s = 0
        _force_bail = False  # set when consecutive 504s exceed threshold

        _headers = {**self._auth_headers(), **extra_kwargs.pop("headers", {})}
        if _headers:
            extra_kwargs["headers"] = _headers

        _debug_dump_payload("→ POST /v1/chat/completions", json, kind="request")

        t0 = time.monotonic()
        ok = False
        deltas = 0  # placeholder for telemetry; actual delta count lives in the caller's SSE loop
        try:
            for attempt in range(max_retries + 1):
                try:
                    response = requests.post(
                        f"{self.base_url}/v1/chat/completions",
                        json=json,
                        stream=stream,
                        timeout=timeout,
                        **extra_kwargs,
                    )
                    _refuse_overflow(response)
                    if response.status_code >= 500:
                        if response.status_code == 500:
                            # F3 transport (plan/headless-hardening.md): a 500 is an OVERFLOW
                            # verdict only when the server says so in the body (llama.cpp:
                            # "exceeds the available context size", "context shift is
                            # disabled", "prompt is too long") — read once, raise at once, no
                            # three wasted round trips. Any other bodied 500 (busy, reloading)
                            # is a transient: retried with the jittered backoff below and never
                            # counted toward the overflow verdict, so a transient burst cannot
                            # trigger a needless compaction ladder. The 3-strikes heuristic
                            # survives only for servers that return an EMPTY body.
                            _body = _response_body_head(response)
                            if _looks_like_context_overflow(_body):
                                raise ContextOverflowError(
                                    f"HTTP 500 names a context overflow: {_body[:160]!r}"
                                )
                            consecutive_500s += 1
                            consecutive_504s = 0
                            if consecutive_500s >= 3 and not _body:
                                raise ContextOverflowError(
                                    "3 consecutive HTTP 500 errors with empty bodies — likely context overflow"
                                )
                        elif response.status_code == 504:
                            consecutive_504s += 1
                            consecutive_500s = 0
                            # Gateway timeout is persistent — bail early so agent.py can
                            # inject a size-reduction hint instead of burning ~5 min on
                            # retries that will all fail the same way.
                            if consecutive_504s >= 4:
                                _force_bail = True
                        else:
                            consecutive_500s = 0
                            consecutive_504s = 0
                        raise requests.exceptions.HTTPError(
                            f"Server error {response.status_code}", response=response
                        )
                    response.raise_for_status()
                    ok = True
                    return response
                except ContextOverflowError:
                    raise
                except (
                    requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout,
                    requests.exceptions.HTTPError,
                ) as e:
                    _cap = _refused_retry_cap(e, max_retries, self.base_url, log, attempt)
                    if attempt >= _cap or _force_bail:
                        raise
                    if isinstance(e, requests.exceptions.HTTPError):
                        resp = getattr(e, "response", None)
                        if resp is None or resp.status_code < 500:
                            raise
                    delay = _calc_retry_delay(attempt, cfg)
                    log.warning(
                        "LLM request failed (attempt %d/%d): %s — retrying in %ds",
                        attempt + 1,
                        _cap + 1,
                        "connection refused" if _is_conn_refused(e) else e,
                        delay,
                    )
                    time.sleep(delay)
        finally:
            latency_ms = int((time.monotonic() - t0) * 1000)
            log.info(
                "backend.stream_chat.latency_ms backend=%s model=%s latency_ms=%d deltas=%d ok=%s",
                self.kind,
                self.model,
                latency_ms,
                deltas,
                ok,
            )

    # ── Non-streaming main-path fallback ──

    def _nonstream_chat(
        self,
        log: logging.Logger,
        *,
        json_body: dict | None,
        timeout: tuple[int, int] | int = (30, 300),
        **extra_kwargs,
    ):
        """Post non-streaming and yield synthetic OpenAI delta chunks.

        Used when ``stream_enabled`` is False (gateways that mishandle
        ``stream:true`` + ``tools``). Same retry/500 semantics as
        ``stream_chat`` minus the SSE path. Returns a generator of
        OpenAI-shape ``{"choices":[{"delta":{...}}]}`` dicts plus an
        optional usage chunk — consumed by ``agent._iter_stream_chunks``
        via the iterable branch (path b).
        """
        cfg = self._retry_cfg
        max_retries = cfg["max_retries"]
        consecutive_500s = 0
        consecutive_504s = 0
        _force_bail = False

        _headers = {**self._auth_headers(), **extra_kwargs.pop("headers", {})}
        if _headers:
            extra_kwargs["headers"] = _headers

        body = dict(json_body or {})
        body["stream"] = False
        body.pop("stream_options", None)

        _debug_dump_payload("→ POST /v1/chat/completions (nonstream)", body, kind="request")

        t0 = time.monotonic()
        ok = False
        try:
            for attempt in range(max_retries + 1):
                try:
                    response = requests.post(
                        f"{self.base_url}/v1/chat/completions",
                        json=body,
                        timeout=timeout,
                        **extra_kwargs,
                    )
                    _refuse_overflow(response)
                    if response.status_code >= 500:
                        if response.status_code == 500:
                            # F3 transport (plan/headless-hardening.md): a 500 is an OVERFLOW
                            # verdict only when the server says so in the body (llama.cpp:
                            # "exceeds the available context size", "context shift is
                            # disabled", "prompt is too long") — read once, raise at once, no
                            # three wasted round trips. Any other bodied 500 (busy, reloading)
                            # is a transient: retried with the jittered backoff below and never
                            # counted toward the overflow verdict, so a transient burst cannot
                            # trigger a needless compaction ladder. The 3-strikes heuristic
                            # survives only for servers that return an EMPTY body.
                            _body = _response_body_head(response)
                            if _looks_like_context_overflow(_body):
                                raise ContextOverflowError(
                                    f"HTTP 500 names a context overflow: {_body[:160]!r}"
                                )
                            consecutive_500s += 1
                            consecutive_504s = 0
                            if consecutive_500s >= 3 and not _body:
                                raise ContextOverflowError(
                                    "3 consecutive HTTP 500 errors with empty bodies — likely context overflow"
                                )
                        elif response.status_code == 504:
                            consecutive_504s += 1
                            consecutive_500s = 0
                            if consecutive_504s >= 4:
                                _force_bail = True
                        else:
                            consecutive_500s = 0
                            consecutive_504s = 0
                        raise requests.exceptions.HTTPError(
                            f"Server error {response.status_code}", response=response
                        )
                    response.raise_for_status()
                    payload = response.json()
                    _debug_dump_payload("← response (nonstream)", payload, kind="response")
                    ok = True
                    return _synthesize_delta_stream(payload)
                except ContextOverflowError:
                    raise
                except (
                    requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout,
                    requests.exceptions.HTTPError,
                ) as e:
                    _cap = _refused_retry_cap(e, max_retries, self.base_url, log, attempt)
                    if attempt >= _cap or _force_bail:
                        raise
                    if isinstance(e, requests.exceptions.HTTPError):
                        resp = getattr(e, "response", None)
                        if resp is None or resp.status_code < 500:
                            raise
                    delay = _calc_retry_delay(attempt, cfg)
                    log.warning(
                        "LLM request failed (attempt %d/%d): %s — retrying in %ds",
                        attempt + 1,
                        _cap + 1,
                        "connection refused" if _is_conn_refused(e) else e,
                        delay,
                    )
                    time.sleep(delay)
        finally:
            latency_ms = int((time.monotonic() - t0) * 1000)
            log.info(
                "backend.stream_chat.latency_ms backend=%s model=%s latency_ms=%d deltas=%d ok=%s nonstream=1",
                self.kind,
                self.model,
                latency_ms,
                0,
                ok,
            )

    def _back_before(self, until, cancel_check=None):
        """Wait for a server that went away; True once it is healthy again."""
        while time.monotonic() < until:
            if cancel_check:
                cancel_check()
            time.sleep(1.0)
            if self._probe_health()[0]:
                return True
        return False

    # ── Summary-path: single-shot completion ──

    def complete(
        self,
        *,
        prompt: str,
        gen_params: dict | None = None,
        cancel_check: Callable[[], None] | None = None,
        timeout: float = 120,
    ) -> str:
        """Non-streaming single-shot completion. Returns response text.

        Mirrors the pre-refactor ``_summary_request`` body shape. The
        ``gen_params`` dict overrides the default "summary-shaped"
        temperature/top_p/max_tokens; omitted keys fall back to summary
        defaults.
        """
        gp = gen_params or {}
        request_body = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": gp.get("temperature", 0.3),
            "top_p": gp.get("top_p", 0.9),
            "top_k": gp.get("top_k", 20),
            "presence_penalty": gp.get("presence_penalty", 0.0),
            "max_tokens": gp.get("max_tokens", 1024),
            "chat_template_kwargs": {"enable_thinking": False},
            "stream": False,
        }

        log = logging.getLogger("llm_backend")
        t0 = time.monotonic()
        ok = False
        try:
            # A short budget (the gate, a judge) is not worth waiting in: those callers have
            # their own answer to a failure.
            wait = self._answered and (timeout or 0) >= _RESTART_WAIT_S
            until = None
            while True:
                try:
                    response = requests.post(
                        f"{self.base_url}/v1/chat/completions",
                        json=request_body,
                        headers=self._auth_headers(),
                        timeout=timeout,
                    )
                    break
                except (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError) as e:
                    if not wait or isinstance(e, requests.exceptions.Timeout):
                        raise
                    if until is None:
                        until = time.monotonic() + _RESTART_WAIT_S
                        log.warning("Model server at %s went away during a summary; waiting up to %d s for it",
                                    self.base_url, _RESTART_WAIT_S)
                    if not self._back_before(until, cancel_check):
                        raise
            response.raise_for_status()
            self._answered = True
            choice = response.json()["choices"][0]
            text = choice["message"]["content"].strip()
            ok = True
            if choice.get("finish_reason") == "length":
                log.warning("backend.complete: the reply was cut off at %d tokens (asked: %s…)",
                            request_body["max_tokens"], " ".join(prompt[:80].split()))
                return CutText(text)
            return text
        finally:
            latency_ms = int((time.monotonic() - t0) * 1000)
            log.info(
                "backend.complete.latency_ms backend=%s model=%s latency_ms=%d ok=%s",
                self.kind,
                self.model,
                latency_ms,
                ok,
            )


# ── BedrockBackend ────────────────────────────────────────────────────


# Port of ``llmbox_lib.py:169-179`` — per-model context defaults (in chars,
# not tokens; the gateway doesn't expose a real ctx size). Used for the
# banner and context budgeter when ``detect_ctx_size()`` is called.
# Reserve this many chars of the context budget for the dev-mode preamble
# (tool manual + RULES + one-shot example) when main=bedrock. 8000 chars is
# ~2k tokens at Claude's BPE, matching the K12/§ 8.4 estimate. Subtracted
# from the per-model context cap in ``BedrockBackend.detect_ctx_size`` for
# role=main only — summary path doesn't use dev-mode.
_DEV_MODE_PREAMBLE_RESERVE_CHARS = 8000


_MODEL_CONTEXT_CHARS = {
    "claude-v4.6-opus": 700000,
    "claude-v4.6-sonnet": 700000,
    "claude-v4.5-opus": 700000,  # keep for back-compat during rollover
    "claude-v4.5-sonnet": 700000,
    "claude-v4.5-haiku": 700000,
    "claude-v3.7-sonnet": 700000,
    "claude-v3.5-haiku": 700000,
    "claude-v3-opus": 700000,
    "llama-4-maverick-17b-instruct": 450000,
    "llama-4-scout-17b-instruct": 450000,
    "llama3-3-70b-instruct": 450000,
    "llama": 450000,
    "mistral-large-2": 112000,
    "mistral-large": 112000,
    "mistral": 112000,
    "mixtral": 112000,
    "deepseek-r1": 224000,
    "deepseek": 224000,
    "amazon-nova-pro": 450000,
    "amazon-nova-lite": 450000,
    "amazon-nova-micro": 450000,
    "amazon-nova": 450000,
    "qwen3-32b": 112000,
    "qwen": 112000,
}


# Per-model pricing table (USD per 1M tokens). Source: AWS Bedrock price
# list (Anthropic section) as of 2026-04-24. Earlier values for opus
# (15/75) and haiku (0.25/1.25) were list-price estimates from an older
# tier — 3× over for opus and 4× under for haiku against actual Bedrock.
# Unknown models get 0.0 and a WARN (see plan § 6.5).
_BEDROCK_PRICING = {
    "claude-v4.7-opus":   {"in": 5.00, "out": 25.00},
    "claude-v4.6-opus":   {"in": 5.00, "out": 25.00},
    "claude-v4.6-sonnet": {"in": 3.00, "out": 15.00},
    "claude-v4.5-opus":   {"in": 5.00, "out": 25.00},
    "claude-v4.5-sonnet": {"in": 3.00, "out": 15.00},
    "claude-v4.5-haiku":  {"in": 1.00, "out":  5.00},
    "claude-v3.7-sonnet": {"in": 3.00, "out": 15.00},
    "claude-v3.5-haiku":  {"in": 1.00, "out":  5.00},
}


# Persistence file for the daily spend counter (plan § 6.5). File mode
# is enforced at write time to ``0o600`` per § 18.75 security checklist.
_SPEND_FILE = "<repo>/CICD/bedrock_spend.json"

# Default daily caps (USD). See plan § 24 S5 decision.
_DEFAULT_DAILY_CAPS = {"main": 60.00, "summary": 3.00}

# Module-level lock serialising the read-modify-write cycle in _record_spend
# and _load_today_spend.  Without this, concurrent calls from the main loop
# and the async SummaryThread both read the same stale file, each add their
# own increment, and one os.replace() silently discards the other's write —
# causing daily spend to be underreported and the budget cap to be bypassed.
# (Issue #834)
_spend_lock = threading.Lock()


def _spend_file_path() -> Path:
    """Return the spend-file Path. Exposed so tests can monkeypatch."""
    return Path(_SPEND_FILE)


def _load_today_spend(role: str) -> float:
    """Read the persisted spend counter for ``role`` on today's date.

    Returns 0.0 if the file doesn't exist, is corrupt, or has no entry
    for today's role. Robustness over strictness — a corrupt counter is
    better than a hard failure at startup.
    """
    path = _spend_file_path()
    with _spend_lock:
        try:
            raw = path.read_text()
            data = json.loads(raw)
            today = date.today().isoformat()
            return float(data.get(today, {}).get(role, 0.0))
        except (OSError, ValueError, TypeError):
            return 0.0


def _record_spend(role: str, cost_usd: float) -> float:
    """Increment today's counter for ``role`` by ``cost_usd``. Atomic
    write (tempfile + ``os.replace``) with mode ``0o600``. Returns the
    new daily total for this role.

    Thread-safe: the entire read-modify-write cycle is serialised under
    ``_spend_lock`` so concurrent calls from the main loop and the async
    SummaryThread never lose each other's increments (issue #834).
    """
    path = _spend_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _spend_lock:
        try:
            data = json.loads(path.read_text()) if path.exists() else {}
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}

        today = date.today().isoformat()
        day_entry = data.setdefault(today, {})
        if not isinstance(day_entry, dict):
            day_entry = {}
            data[today] = day_entry
        new_total = float(day_entry.get(role, 0.0)) + float(cost_usd)
        day_entry[role] = round(new_total, 6)

        # Atomic write: tempfile in same directory, then os.replace.
        fd, tmp_path = tempfile.mkstemp(prefix=".bedrock_spend.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
        except Exception:
            # If anything fails, make a best effort to clean up.
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        return new_total


def _estimate_cost(role: str, in_tokens: int, out_tokens: int, model: str) -> float:
    """Estimate USD cost for a single Bedrock call.

    Looks up ``model`` in ``_BEDROCK_PRICING``. Unknown models get a
    WARN log line and return 0.0 (don't crash). ``role`` is used only
    for the log key; pricing is uniform per model.
    """
    pricing = _BEDROCK_PRICING.get(model)
    if pricing is None:
        logging.getLogger("llm_backend").warning(
            "bedrock.cost.unknown_model model=%s role=%s — cost=0.00 "
            "(update _BEDROCK_PRICING in llm_backend.py to track)",
            model,
            role,
        )
        return 0.0
    cost_in = (in_tokens / 1_000_000.0) * pricing["in"]
    cost_out = (out_tokens / 1_000_000.0) * pricing["out"]
    return cost_in + cost_out


def _resolve_daily_cap(cfg: dict, role: str) -> float:
    """Resolve the daily cap for ``role``. Order: env var override →
    ``cfg['daily_cost_cap_usd']`` → default.
    """
    env_cap = os.environ.get("BEDROCK_DAILY_CAP_USD")
    if env_cap:
        try:
            return float(env_cap)
        except ValueError:
            pass
    cap = cfg.get("daily_cost_cap_usd")
    if isinstance(cap, (int, float)):
        return float(cap)
    if isinstance(cap, dict):
        val = cap.get(role)
        if isinstance(val, (int, float)):
            return float(val)
    return _DEFAULT_DAILY_CAPS.get(role, 10.00)


def _approx_token_count(text: str) -> int:
    """Token estimate via ``token_utils`` (chars/3 unless AGENT_TOKENIZER names
    an exact tokenizer; overcounting is the safe direction for a budget guardrail).
    Fallback when it can't be imported: chars/4.
    """
    try:
        from token_utils import count_tokens

        return count_tokens(text or "")
    except Exception:
        return max(1, len(text or "") // 4)


def _resolve_bedrock_credentials(
    *, env_url: str, env_key: str
) -> tuple[str, str, str | None]:
    """Issue #405 — return ``(url, key, entry_name_or_None)``.

    Consults ``bedrock_store`` if importable; on any failure (module
    missing, store unreadable, empty store with no env fallback) returns
    ``(env_url, env_key, None)`` so the legacy env-only path keeps
    working. The ``ConfigError`` is raised by the caller when both are
    blank — that mirrors the pre-#405 behaviour.
    """
    try:
        import bedrock_store  # local import — keeps module side-effect-free
    except Exception:
        return env_url, env_key, None
    try:
        url, key, name = bedrock_store.select_credentials(
            env_url=env_url, env_key=env_key,
        )
        return url, key, name
    except LookupError:
        return env_url, env_key, None
    except Exception:  # pragma: no cover - defensive
        return env_url, env_key, None


# Per-model inference parameter defaults for the Bedrock gateway.
# Keys use snake_case internally; _build_inference_params() renames to camelCase.
# Lookup uses longest-prefix match so "amazon-nova-micro" wins over "amazon-nova".
_BEDROCK_INFERENCE_DEFAULTS: dict[str, dict] = {
    "claude-v4":          {"temperature": 1.0, "max_tokens": 4096, "top_p": 0.999, "top_k": 250},
    "claude-v3":          {"temperature": 1.0, "max_tokens": 4096, "top_p": 0.999, "top_k": 250},
    "llama-4":            {"temperature": 0.7, "max_tokens": 2048, "top_p": 0.9},
    "llama3":             {"temperature": 0.7, "max_tokens": 2048, "top_p": 0.9},
    "llama":              {"temperature": 0.7, "max_tokens": 2048, "top_p": 0.9},
    "mistral-large":      {"temperature": 0.5, "max_tokens": 2048, "top_p": 0.9},
    "mistral":            {"temperature": 0.5, "max_tokens": 2048, "top_p": 0.9},
    "mixtral":            {"temperature": 0.5, "max_tokens": 2048, "top_p": 0.9},
    "amazon-nova-micro":  {"temperature": 0.7, "max_tokens": 1024, "top_p": 0.9},
    "amazon-nova-lite":   {"temperature": 0.7, "max_tokens": 2048, "top_p": 0.9},
    "amazon-nova-pro":    {"temperature": 0.7, "max_tokens": 4096, "top_p": 0.9},
    "deepseek-r1":        {"temperature": 0.6, "max_tokens": 4096, "top_p": 0.95},
    "qwen3":              {"temperature": 0.7, "max_tokens": 2048, "top_p": 0.9},
}

# snake_case → camelCase rename map for gateway payload keys.
_KEY_RENAME = {
    "max_tokens": "maxTokens",
    "top_p": "topP",
    "top_k": "topK",
    "stop_sequences": "stopSequences",
    "temperature": "temperature",
}


def _build_inference_params(model: str, overrides: dict | None = None) -> dict | None:
    """Return an inferenceParams dict for the gateway payload, or None.

    Key names in the returned dict are camelCase: maxTokens, topP, topK,
    stopSequences (matching the gateway's InferenceParams schema).

    Lookup algorithm:
      1. Iterate _BEDROCK_INFERENCE_DEFAULTS keys sorted by length descending.
      2. First key that is a prefix of ``model`` wins (longest-prefix match).
      3. If no match: use empty dict as base.
      4. Merge ``overrides`` on top (override wins). None values stripped.
      5. Rename keys to camelCase before return.
    Returns None (not {}) when the result is empty.
    """
    base: dict = {}
    if model:
        for key in sorted(_BEDROCK_INFERENCE_DEFAULTS, key=len, reverse=True):
            if model.startswith(key):
                base = dict(_BEDROCK_INFERENCE_DEFAULTS[key])
                break
    merged = {**base, **(overrides or {})}
    result = {
        _KEY_RENAME.get(k, k): v
        for k, v in merged.items()
        if v is not None
    }
    return result or None


def _extract_gen_params_from_body(body: dict | None) -> dict:
    """Extract gen params from an OpenAI-style body dict. Ignores None values."""
    if not body:
        return {}
    return {
        k: body[k] for k in ("temperature", "max_tokens", "top_p", "top_k")
        if body.get(k) is not None
    }


class BedrockBackend:
    """Bedrock Chat gateway backend (see plan § 7.3).

    Wraps ``bedrock_api.BedrockChatAPI`` and speaks OpenAI-shape SSE
    deltas upstream (via dev-mode prompt stuffing for tool calls).
    Supports both ``complete()`` (summary path) and ``stream_chat()``
    (main loop, with truncation recovery per § 8.3).
    """

    kind = "bedrock"

    def __init__(self, cfg: dict):
        self._cfg = cfg
        self.role = cfg.get("role", "main")

        # Issue #405 — consult the bedrock credential store first so a
        # multi-gateway setup picks the lowest-spend ``up`` entry. Falls
        # back to env vars when the store is empty (back-compat) or to
        # the cfg-supplied creds (which still override everything for
        # the existing test_bedrock_backend_config_beats_env path).
        cfg_url = cfg.get("api_url")
        cfg_key = cfg.get("api_key")
        store_entry_name: str | None = None
        if cfg_url and cfg_key:
            api_url = cfg_url
            api_key = cfg_key
        else:
            api_url, api_key, store_entry_name = _resolve_bedrock_credentials(
                env_url=cfg_url or os.environ.get("BEDROCK_API_URL", ""),
                env_key=cfg_key or os.environ.get("BEDROCK_API_KEY", ""),
            )
        if not api_url or not api_key:
            raise ConfigError(
                "Bedrock backend requires BEDROCK_API_URL and BEDROCK_API_KEY "
                "(either in config.json, environment, or bedrock_store)"
            )
        # K4 mitigation — trim trailing slash so f"{api_url}/health" doesn't
        # produce a double slash on strict gateways.
        api_url = api_url.rstrip("/")
        self._store_entry_name = store_entry_name

        self.api_url = api_url
        self.base_url = api_url  # banner consistency with LlamacppBackend
        self.model = cfg.get("model", "")
        self.enabled = cfg.get("enabled", True)
        self.max_wait_on_save = cfg.get("max_wait_on_save", 30)

        # Lazy import so the agent can be used without bedrock_api on path
        # for purely-llamacpp sessions.
        from bedrock_api import BedrockChatAPI

        self._api = BedrockChatAPI(
            {
                "api_url": api_url,
                "api_key": api_key,
                "origin": cfg.get("origin", "http://localhost:8000"),
                "model": self.model,
                "poll_interval": cfg.get("poll_interval", 0.3),
                "poll_backoff": cfg.get("poll_backoff", 1.5),
                "poll_max_interval": cfg.get("poll_max_interval", 5.0),
                "poll_timeout": cfg.get("poll_timeout", 180),
            }
        )

        # Issue #864 — cached usage pct for proactive quota check.
        # Must be initialised before _log_token_usage() populates them.
        self._cached_usage_pct: float = 0.0
        self._usage_cache_time: float = 0.0

        # Log monthly token usage at startup (issue #355)
        self._log_token_usage()
        # CICD 358: Conversation reuse tracking
        # CICD 358 / issue #356 — server-side conversation reuse.
        # First stream_chat of a session creates a new conversation (id is
        # None); subsequent calls pass the stored id so the gateway keeps
        # context server-side. Reduces per-bot conversation accumulation
        # from ~60-per-run to 1-per-run (see beewatcher finding — bots on
        # this gateway stop responding after ~50-75 conversations).
        self._active_conv_id: str | None = None
        self._session_conv_count = 0

        # Issue #543 — per-call inference defaults loaded from config.json.
        # None values are stripped so callers can use sentinel-None to unset.
        self._base_inference_params = {
            k: v for k, v in cfg.get("inference_params", {}).items()
            if v is not None
        }

    def _log_token_usage(self) -> None:
        """Fetch and log monthly token usage from the gateway.

        Emits INFO-level log when usage is below 90%, WARNING when at or
        above 90%. Logs a warning and continues if the probe fails.
        """
        log = logging.getLogger("agent")
        try:
            usage = self._api.get_token_usage()
            if usage is None:
                log.warning(
                    "bedrock.token_usage.probe_failed role=%s model=%s",
                    self.role, self.model
                )
                return
            total = usage.get("total_tokens", 0)
            limit = usage.get("token_limit", 1)
            pct = (total / limit * 100) if limit else 0
            # Cache for the proactive quota check (#864)
            self._cached_usage_pct = pct
            self._usage_cache_time = time.monotonic()
            level = logging.WARNING if pct >= 90 else logging.INFO
            log.log(
                level,
                "bedrock.token_usage role=%s model=%s monthly_total=%d/%d used_pct=%.1f",
                self.role, self.model, total, limit, pct
            )
        except Exception as e:  # pragma: no cover - defensive
            log.warning(
                "bedrock.token_usage.probe_failed role=%s model=%s error=%s",
                self.role, self.model, str(e)[:60]
            )

    # ── Proactive quota check (#864) ──

    _USAGE_CACHE_TTL = 300.0  # 5 minutes between usage API calls

    def _get_cached_usage_pct(self) -> float:
        """Return the cached monthly usage %, refreshing if the cache is stale."""
        if time.monotonic() - self._usage_cache_time > self._USAGE_CACHE_TTL:
            self._log_token_usage()
        return self._cached_usage_pct

    # ── Introspection ──

    def health(self, timeout: int = 3) -> tuple[bool, str]:
        """Return ``(ok, detail)``. ``detail`` is the URL on success,
        a short diagnostic on failure. Shape matches LlamacppBackend.
        """
        try:
            try:
                ok = self._api.health(timeout=timeout)
            except TypeError:  # older _api.health() without a timeout param
                ok = self._api.health()
        except Exception as e:  # pragma: no cover - defensive
            return False, f"error: {str(e)[:60]}"
        return (True, self.api_url) if ok else (False, "gateway health failed")

    def detect_ctx_size(self, timeout: int = 3) -> int | None:
        """Gateway doesn't expose ctx_size; return per-model default char
        budget or None if the model is unknown. Plan § 10 / D9.

        For ``role=main``, subtract ``_DEV_MODE_PREAMBLE_RESERVE_CHARS`` to
        reserve headroom for the dev-mode tool manual + one-shot example
        that ``build_dev_prompt`` prepends to every main turn (plan § 10
        and § 8.4 — the preamble adds ~1.5-2k tokens, so ~8k chars at
        Claude's BPE). This prevents the context-budgeter from over-packing
        messages and hitting an "Input too long" error at the gateway.
        Summary path renders its prompt verbatim, so no reserve is needed.
        """
        if not self.model:
            return None
        ctx = _MODEL_CONTEXT_CHARS.get(self.model)
        if ctx is None:
            return None
        if self.role == "main":
            ctx = max(ctx - _DEV_MODE_PREAMBLE_RESERVE_CHARS, 4096)
        return ctx

    def list_models(self, timeout: int = 3) -> list[str]:
        """Try the gateway's OpenAPI spec first; fall back to the
        ported ``_MODEL_CONTEXT_CHARS`` keys if that fails.
        """
        try:
            models = self._api.list_models()
            if models:
                return models
        except Exception:
            pass
        return list(_MODEL_CONTEXT_CHARS.keys())

    # ── Cost accounting ──

    def _record_and_check_cost(self, prompt: str, response: str, log) -> None:
        """Estimate cost, persist, check cap. Raises
        ``BedrockBudgetExceeded`` if the cap would be exceeded.
        """
        in_tokens = _approx_token_count(prompt)
        out_tokens = _approx_token_count(response)
        cost = _estimate_cost(self.role, in_tokens, out_tokens, self.model)
        new_total = _record_spend(self.role, cost)
        cap = _resolve_daily_cap(self._cfg, self.role)
        # Per-call tokens at INFO so CICD run logs (which run at INFO) carry
        # them. Keep the DEBUG tick below for cost-cap detail so verbose
        # runs still get the breakdown without doubling the INFO line.
        log.info(
            "bedrock.tokens role=%s model=%s in=%d out=%d cost_usd=%.4f",
            self.role, self.model, in_tokens, out_tokens, cost,
        )
        log.debug(
            "bedrock.cost.tick role=%s in_tokens=%d out_tokens=%d "
            "estimated_cost_usd=%.4f daily_total_usd=%.4f cap_usd=%.2f",
            self.role,
            in_tokens,
            out_tokens,
            cost,
            new_total,
            cap,
        )
        if new_total > cap:
            log.error(
                "Bedrock daily spend cap exceeded ($%.2f of $%.2f); "
                "aborting Bedrock call",
                new_total,
                cap,
            )
            raise BedrockBudgetExceeded(
                f"Bedrock daily spend cap exceeded (${new_total:.2f} of ${cap:.2f})"
            )

    # ── Retry helper ──

    def _call_with_retry(self, fn, *args, _log=None, _cancel_check=None, **kwargs):
        """Wrap a bedrock_api call with bounded retry on 5xx / timeouts.

        Emits ``backend.retry.attempted`` per plan § 15.75. Respects
        ``_cancel_check`` between attempts — a user double-escape cuts the
        retry loop cleanly instead of waiting out the backoff.
        """
        import requests as _requests

        log = _log or logging.getLogger("llm_backend")
        max_retries = int(self._cfg.get("max_retries", 3))
        base_delay = float(self._cfg.get("retry_base_delay_seconds", 1.0))
        backoff = float(self._cfg.get("retry_backoff", 2.0))

        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            if _cancel_check:
                _cancel_check()
            try:
                return fn(*args, **kwargs)
            except _requests.exceptions.HTTPError as e:
                status = getattr(e.response, "status_code", 0)
                if status < 500 or attempt >= max_retries:
                    raise
                last_exc = e
            except (
                _requests.exceptions.Timeout,
                _requests.exceptions.ConnectionError,
                TimeoutError,  # run 141: bedrock_api.poll() raises the
                               # built-in TimeoutError (not requests'). Catch
                               # both so gateway poll exhaustion triggers the
                               # retry loop instead of crashing the agent.
            ) as e:
                if attempt >= max_retries:
                    # Issue #864: on final timeout, check whether quota exhaustion
                    # caused the gateway's 404-forever silent failure.  Force a
                    # fresh probe (bypass the 5-min cache) and re-raise as
                    # BedrockBudgetExceeded for a clear error instead of TimeoutError.
                    self._usage_cache_time = 0.0
                    if self._get_cached_usage_pct() >= 100.0:
                        raise BedrockBudgetExceeded(
                            f"Monthly token quota exceeded "
                            f"(used_pct={self._cached_usage_pct:.1f}%). "
                            "Gateway will not respond until quota resets."
                        ) from e
                    raise
                last_exc = e

            delay = base_delay * (backoff ** attempt)
            log.warning(
                "backend.retry.attempted backend=bedrock attempt=%d/%d "
                "error=%s delay=%.1fs",
                attempt + 1,
                max_retries,
                last_exc,
                delay,
            )
            if _cancel_check:
                _cancel_check()
            time.sleep(delay)
        assert last_exc is not None  # pragma: no cover
        raise last_exc

    # ── Issue #405 — rotation between calls ──

    def _rotate_to_next_entry(self, exc: BaseException, log) -> bool:
        """Mark the current store entry ``down`` and swap to the next ``up``.

        Returns True if rotation succeeded (``self._api`` is now pointed at
        a fresh URL/key and the caller can retry). Returns False if there's
        no other ``up`` entry — caller re-raises and the outer
        main→summary→llamacpp failover takes over (criterion 4).
        """
        try:
            import bedrock_store
        except Exception:
            return False
        cur_name = getattr(self, "_store_entry_name", None)
        # No-op when running off env vars (back-compat path) — the store
        # has nothing to rotate to.
        if not cur_name:
            return False
        err_summary = bedrock_store.summarize_error(exc)
        bedrock_store.mark_status(
            cur_name,
            status=bedrock_store.STATUS_DOWN,
            last_error=err_summary,
        )
        try:
            new_url, new_key, new_name = bedrock_store.select_credentials(
                env_url=os.environ.get("BEDROCK_API_URL", ""),
                env_key=os.environ.get("BEDROCK_API_KEY", ""),
            )
        except LookupError:
            return False
        if not new_name or new_name == cur_name:
            # Either we fell back to env (no name) or there's no sibling
            # entry to swap to.
            return False
        new_url = new_url.rstrip("/")
        log.info(
            "bedrock.rotate from=%s to=%s reason=%s",
            cur_name, new_name, type(exc).__name__,
        )
        # Rebuild the underlying API client. ``stream_chat`` is the only
        # caller that holds an active conversation id, and per criterion 5
        # we never rotate mid-stream — so it's safe to drop ``_active_conv_id``.
        from bedrock_api import BedrockChatAPI
        self.api_url = new_url
        self.base_url = new_url
        self._store_entry_name = new_name
        self._api = BedrockChatAPI(
            {
                "api_url": new_url,
                "api_key": new_key,
                "origin": self._cfg.get("origin", "http://localhost:8000"),
                "model": self.model,
                "poll_interval": self._cfg.get("poll_interval", 0.3),
                "poll_backoff": self._cfg.get("poll_backoff", 1.5),
                "poll_max_interval": self._cfg.get("poll_max_interval", 5.0),
                "poll_timeout": self._cfg.get("poll_timeout", 180),
            }
        )
        self._active_conv_id = None
        return True

    # ── Summary-path: single-shot completion ──

    def complete(
        self,
        *,
        prompt: str,
        gen_params: dict | None = None,
        cancel_check: Callable[[], None] | None = None,
        timeout: float = 120,
    ) -> str:
        """Non-streaming single-shot completion. Returns the extracted text.

        ``gen_params`` overrides are merged with ``_base_inference_params``
        and forwarded to the gateway. The ``timeout`` argument is accepted
        for signature parity; the gateway poll uses its own ``poll_timeout``
        from config.
        """
        gp = {k: v for k, v in (gen_params or {}).items() if k != "thinking"}  # a switch, not a param
        _caller_overrides = {**self._base_inference_params, **gp}
        _inference_params = _build_inference_params(self.model, _caller_overrides)
        # Summary path: always clamp maxTokens to 1024
        if _inference_params:
            _inference_params["maxTokens"] = min(_inference_params.get("maxTokens", 1024), 1024)
        else:
            _inference_params = {"maxTokens": 1024}

        log = logging.getLogger("llm_backend")

        # Issue #864: proactive quota check (same guard as stream_chat).
        usage_pct = self._get_cached_usage_pct()
        if usage_pct >= 100.0:
            raise BedrockBudgetExceeded(
                f"Monthly token quota exceeded (used_pct={usage_pct:.1f}%). "
                "Gateway will not respond until quota resets."
            )

        t0 = time.monotonic()
        ok = False
        try:
            try:
                msg = self._call_with_retry(
                    self._api.send_and_wait,
                    prompt,
                    _log=log,
                    _cancel_check=cancel_check,
                    cancel_check=cancel_check,
                    inference_params=_inference_params,
                )
            except (
                TimeoutError,
                BedrockBudgetExceeded,
                requests.exceptions.HTTPError,
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
            ) as e:
                # Issue #405 criterion 4 — rotate once on failure.
                if self._rotate_to_next_entry(e, log):
                    msg = self._call_with_retry(
                        self._api.send_and_wait,
                        prompt,
                        _log=log,
                        _cancel_check=cancel_check,
                        cancel_check=cancel_check,
                        inference_params=_inference_params,
                    )
                else:
                    raise
            text = self._api.extract_text(msg)
            ok = True
            # Record cost only on a successful call — keeps failed calls
            # from counting toward the cap.
            self._record_and_check_cost(prompt, text, log)
            return text
        finally:
            latency_ms = int((time.monotonic() - t0) * 1000)
            log.info(
                "backend.complete.latency_ms backend=%s model=%s role=%s "
                "latency_ms=%d ok=%s",
                self.kind,
                self.model,
                self.role,
                latency_ms,
                ok,
            )

    # ── Main-path: streaming chat via dev-mode prompt stuffing ──

    def stream_chat(
        self,
        *args,
        **kwargs,
    ):
        """Main streaming path (plan § 8). Returns an iterator of
        OpenAI-shape delta dicts.

        The agent's existing main loop expects the signature
        ``stream_chat(log, json=body, stream=True, timeout=...)`` and
        consumes the return value via ``iter_lines()``. For Bedrock
        we need a richer signature (``messages`` + ``tools`` separately)
        plus ``cancel_check``, so we accept kwargs flexibly:

          - ``messages``: OpenAI-shape message list.
          - ``tools``: OpenAI-shape tool list (or None).
          - ``gen_params``: dict overrides for inference params.
          - ``cancel_check``: callable.
          - ``log``: logger (positional or keyword).

        For convenience when wired through ``_llm_request`` (which passes
        ``json=body``), we also parse ``messages``/``tools`` out of the
        body dict.
        """
        # Lazy import — avoids a circular import during module load and
        # keeps the tool-parse machinery tree-shakeable for llamacpp-only
        # sessions.
        from dev_mode_prompt import (
            build_dev_prompt,
            is_truncated,
            parse_dev_response,
        )

        log = kwargs.pop("log", None)
        if log is None and args:
            log = args[0]
            args = args[1:]
        if log is None:
            log = logging.getLogger("llm_backend")

        body = kwargs.pop("json", None)
        messages = kwargs.pop("messages", None)
        tools = kwargs.pop("tools", None)
        cancel_check = kwargs.pop("cancel_check", None)

        if body is not None:
            if messages is None:
                messages = body.get("messages")
            if tools is None:
                tools = body.get("tools")

        gen_params_kwarg = kwargs.pop("gen_params", None) or {}
        _caller_overrides = {
            **self._base_inference_params,
            **_extract_gen_params_from_body(body),
            **gen_params_kwarg,
        }
        _inference_params = _build_inference_params(self.model, _caller_overrides)

        prompt = build_dev_prompt(messages or [], tools)

        # Issue #864: proactive quota check — fail fast if monthly cap exceeded.
        # The gateway returns 200+ID but then 404-forever when quota is gone,
        # causing a 180s TimeoutError instead of an immediate failure.
        usage_pct = self._get_cached_usage_pct()
        if usage_pct >= 100.0:
            raise BedrockBudgetExceeded(
                f"Monthly token quota exceeded (used_pct={usage_pct:.1f}%). "
                "Gateway will not respond until quota resets."
            )

        t0 = time.monotonic()
        conv_id: str | None = None
        full_text = ""
        MAX_CONTINUATIONS = 3
        for attempt in range(1 + MAX_CONTINUATIONS):
            if cancel_check:
                cancel_check()

            if attempt == 0:
                send_text = prompt
                # CICD 358: Reuse existing conversation if available
                if self._active_conv_id is None:
                    self._session_conv_count += 1

                msg, conv_id = self._call_with_retry(
                    self._api.send_and_wait_conv,
                    send_text,
                    conversation_id=self._active_conv_id,
                    cancel_check=cancel_check,
                    _log=log,
                    _cancel_check=cancel_check,
                    inference_params=_inference_params,
                )
                self._active_conv_id = conv_id
            else:
                tail = full_text[-200:]
                send_text = (
                    "Your response was truncated. Continue from exactly "
                    f"where you left off. Last part ended with:\n...{tail}"
                )
                msg, conv_id = self._call_with_retry(
                    self._api.send_and_wait_conv,
                    send_text,
                    conversation_id=conv_id,
                    cancel_check=cancel_check,
                    _log=log,
                    _cancel_check=cancel_check,
                    inference_params=_inference_params,
                )
                self._active_conv_id = conv_id

            piece = self._api.extract_text(msg)
            full_text += piece

            if not is_truncated(full_text):
                if attempt > 0:
                    log.info(
                        "bedrock.truncation_recovery.succeeded attempts=%d "
                        "conversationId=%s",
                        attempt,
                        conv_id,
                    )
                break
            if attempt == 0:
                log.warning(
                    "bedrock.truncation_recovery.attempted conversationId=%s "
                    "tail_chars=%d",
                    conv_id,
                    len(full_text),
                )
        else:
            log.error(
                "bedrock.truncation_recovery.exhausted conversationId=%s "
                "attempts=%d",
                conv_id,
                MAX_CONTINUATIONS,
            )

        narrative, tool_calls = parse_dev_response(full_text)
        log.info(
            "bedrock.tool_parse.result parsed_calls=%d stripped_chars=%d",
            len(tool_calls),
            len(narrative),
        )

        # Record cost for the whole streamed exchange.
        try:
            self._record_and_check_cost(prompt, full_text, log)
        except BedrockBudgetExceeded:
            # Cap-exceeded on stream still reports the latency log.
            latency_ms = int((time.monotonic() - t0) * 1000)
            log.info(
                "backend.stream_chat.latency_ms backend=%s model=%s role=%s "
                "latency_ms=%d deltas=0 ok=False",
                self.kind,
                self.model,
                self.role,
                latency_ms,
            )
            raise

        deltas = (1 if narrative else 0) + len(tool_calls)
        latency_ms = int((time.monotonic() - t0) * 1000)
        log.info(
            "backend.stream_chat.latency_ms backend=%s model=%s role=%s "
            "latency_ms=%d deltas=%d ok=True",
            self.kind,
            self.model,
            self.role,
            latency_ms,
            deltas,
        )

        def _iter():
            if narrative:
                yield {"choices": [{"delta": {"content": narrative}}]}
            for tc in tool_calls:
                yield {"choices": [{"delta": {"tool_calls": [tc]}}]}

        return _iter()



import anthropic_wire
import foundry_retry_utils
import os
import logging
import time
try:
    from anthropic import AnthropicFoundry
except ImportError:  # the foundry backend is optional; the package is only required when it is used
    AnthropicFoundry = None

class FoundryBackend:
    """Azure AI Foundry backend using AnthropicFoundry client."""

    kind = "foundry"

    def __init__(self, cfg: dict):
        self._cfg = cfg
        self.role = cfg.get("role", "main")
        
        # Resolve credentials based on role (main/summary)
        role_upper = self.role.upper()
        endpoint = cfg.get("api_url") or os.environ.get(f"AZURE_FOUNDRY_ENDPOINT_{role_upper}", "")
        api_key = cfg.get("api_key") or os.environ.get(f"AZURE_FOUNDRY_API_KEY_{role_upper}", "")

        if not endpoint or not api_key:
            raise ConfigError(
                f"Foundry backend requires endpoint and key "
                f"(either in config.json or AZURE_FOUNDRY_ENDPOINT_{role_upper}/AZURE_FOUNDRY_API_KEY_{role_upper})"
            )

        # Azure portal gives the full messages URL; AnthropicFoundry expects
        # the base URL only — strip any trailing /v1/messages path.
        for _suffix in ("/v1/messages", "/v1"):
            if endpoint.rstrip("/").endswith(_suffix):
                endpoint = endpoint.rstrip("/")[: -len(_suffix)]
                break

        self.api_url = endpoint
        self.base_url = endpoint  # alias expected by agent.py display/logging
        self.api_key = api_key
        self.model = os.environ.get(f"AZURE_FOUNDRY_MODEL_{role_upper}", "") or cfg.get("model", "")
        if not self.model:
            raise ConfigError("Foundry backend requires a model deployment name.")

        if AnthropicFoundry is None:
            raise ValueError("backend kind 'foundry' needs the optional 'anthropic' package "
                             "(pip install anthropic) — it is not installed in this environment")
        self.client = AnthropicFoundry(
            api_key=self.api_key,
            base_url=self.api_url,
        )
        self.enabled = cfg.get("enabled", True)

    def health(self, timeout: int = 3) -> tuple[bool, str]:  # timeout unused (no probe)
        return True, self.api_url

    def detect_ctx_size(self, timeout: int = 3) -> int:
        return 200000

    def list_models(self, timeout: int = 3) -> list[str]:
        return [self.model]
    def complete(self, prompt: str, log=None) -> str:
        log = log or logging.getLogger("llm_backend")
        t0 = time.monotonic()
        
        def _do_call():
            return self.client.messages.create(
                model=self.model,
                max_tokens=4096,
                messages=[{"role": "user", "content": prompt}],
            )

        try:
            response = foundry_retry_utils.retry_on_429(_do_call, log)
            text = response.content[0].text
            ok = True
        except Exception as e:
            log.error("foundry.complete.error: %s", e)
            text = ""
            ok = False
        finally:
            latency_ms = int((time.monotonic() - t0) * 1000)
            log.info(
                "backend.complete.latency_ms backend=%s model=%s role=%s latency_ms=%d ok=%s",
                self.kind, self.model, self.role, latency_ms, ok
            )
        return text

    @staticmethod
    def _to_anthropic_messages(openai_messages: list[dict]) -> tuple[str | None, list[dict]]:
        """OpenAI-format messages → (system, Anthropic messages); see
        ``anthropic_wire.openai_to_anthropic`` for the rules (every system
        message kept, same-role turns merged, orphaned results dropped)."""
        system, messages, _ = anthropic_wire.openai_to_anthropic(openai_messages)
        return system, messages

    @staticmethod
    def _to_anthropic_tools(openai_tools: list[dict] | None) -> list[dict] | None:
        """OpenAI-format tool definitions → Anthropic format (sorted by name)."""
        return anthropic_wire.openai_tools_to_anthropic(openai_tools)

    def stream_chat(self, *args, **kwargs):
        log = kwargs.pop("log", None)
        if log is None and args:
            log = args[0]
        if log is None:
            log = logging.getLogger("llm_backend")

        body = kwargs.pop("json", None) or {}
        openai_messages = kwargs.pop("messages", None) or body.get("messages", [])
        openai_tools = kwargs.pop("tools", None) or body.get("tools")
        max_tokens = body.get("max_tokens", 4096)

        system, anthropic_messages = self._to_anthropic_messages(openai_messages)
        anthropic_tools = self._to_anthropic_tools(openai_tools)

        create_kwargs: dict = dict(
            model=self.model,
            max_tokens=max_tokens,
            messages=anthropic_messages,
        )
        if system:
            create_kwargs["system"] = system
        if anthropic_tools:
            create_kwargs["tools"] = anthropic_tools

        t0 = time.monotonic()
        ok = False
        narrative = ""
        tool_calls: list[dict] = []

        def _do_call():
            return self.client.messages.create(**create_kwargs)

        try:
            response = foundry_retry_utils.retry_on_429(_do_call, log)
            for i, block in enumerate(response.content):
                if block.type == "text":
                    narrative += block.text
                elif block.type == "tool_use":
                    tool_calls.append({
                        "index": i,
                        "id": block.id,
                        "type": "function",
                        "function": {
                            "name": block.name,
                            "arguments": json.dumps(block.input),
                        },
                    })
            ok = True
        except Exception as e:
            log.error("foundry.stream_chat.error: %s", e)
        finally:
            deltas = (1 if narrative else 0) + len(tool_calls)
            latency_ms = int((time.monotonic() - t0) * 1000)
            log.info(
                "backend.stream_chat.latency_ms backend=%s model=%s role=%s latency_ms=%d deltas=%d ok=%s",
                self.kind, self.model, self.role, latency_ms, deltas, ok,
            )

        if narrative:
            yield {"choices": [{"delta": {"content": narrative}}]}
        for tc in tool_calls:
            yield {"choices": [{"delta": {"tool_calls": [tc]}}]}


# ── AICommonsBackend ───────────────────────────────────────────────────
#
# UCSB AI Commons speaks the Anthropic Messages API at <stage>/v1/messages with a
# per-user API key (the `openai` Cognito group's key, NOT a published-bot key).
# Unlike the legacy `bedrock` kind it streams for real, takes native tools and
# thinking, and reports real usage including cache hits. Design and the gateway
# facts behind each choice: aicommons-integration.md (§2, P2, §7).

try:
    import anthropic as _anthropic
    import httpx as _httpx
except ImportError:  # optional: only needed when this kind is used
    _anthropic = None
    _httpx = None

# Gateway model literal → what the client needs to send a valid request: the
# model's own window, its output cap and whether it takes `thinking`. The gateway's
# /v1/models returns ids only, so this is hand-kept until it serves metadata (plan
# P8.2). The usable window is further capped by `aicommons.max_context_tokens` and
# the 6 MB payload.
AICOMMONS_MODELS = {
    "claude-v5.5-opus":   {"context_tokens": 1_000_000, "max_output": 128_000, "reasoning": True},
    "claude-v5.5-sonnet": {"context_tokens": 1_000_000, "max_output": 128_000, "reasoning": True},
    "claude-v5.5-haiku":  {"context_tokens": 1_000_000, "max_output": 64_000, "reasoning": True},
    "claude-v5-opus":     {"context_tokens": 1_000_000, "max_output": 128_000, "reasoning": True},
    "claude-v5-sonnet":   {"context_tokens": 1_000_000, "max_output": 128_000, "reasoning": True},
    "claude-v4.6-opus":   {"context_tokens": 1_000_000, "max_output": 128_000, "reasoning": True},
    "claude-v4.6-sonnet": {"context_tokens": 1_000_000, "max_output": 128_000, "reasoning": True},
    "claude-v4.5-haiku":  {"context_tokens": 200_000, "max_output": 64_000, "reasoning": True},
}
_AICOMMONS_UNKNOWN_MODEL = {"context_tokens": 128_000, "max_output": 8_192, "reasoning": False}

_AICOMMONS_DEFAULTS = {
    "thinking": "adaptive",            # "off" omits it — but see P5: effort is ignored without it
    "max_context_tokens": 200_000,     # cost/latency cap; the hard ceiling is the 6 MB payload
    "max_request_bytes": 5_500_000,    # below the Lambda's 6 MB so we fail locally, not on a 413
    "wall_seconds": 600,               # the agent's per-response wall (agent.py _stream_deadline)
    "tokens_per_second": 45,           # Opus-class streaming rate, for sizing max_tokens to the wall
    "quota_poll_seconds": 300,         # GET /v1/token-usage at most this often
}
_AICOMMONS_MIN_MAX_TOKENS = 1_024     # below this a shrunk reservation is not worth sending
# advisor: the escalation tier (E3) — Opus at max effort for a Sonnet/Haiku main
_AICOMMONS_ROLE_EFFORT = {"main": "high", "summary": "low", "advisor": "max"}
_AICOMMONS_COMPLETE_MAX_TOKENS = {"main": 8_192, "summary": 4_096, "advisor": 16_384}

# Bedrock's Validation text survives on /v1/messages; these are its overflow phrasings
# plus the payload-size ones. Refine from the live probe (plan P0.7).
_AICOMMONS_OVERFLOW_MARKERS = _OVERFLOW_MARKERS + (
    "too long", "input length", "payload", "too large", "context window",
)
# A monthly-allowance 429 (TokenLimitExceeded), as opposed to Bedrock throttling.
_AICOMMONS_CAP_MARKERS = ("allowance", "weighted tokens", "monthly")
_AICOMMONS_NOTED_HEADERS = ("x-unimplemented-parameters", "x-dropped-server-tools",
                            "x-max-tokens-clamped", "x-cache-control-policy")


def aicommons_model_info(model: str) -> dict:
    return AICOMMONS_MODELS.get(model or "", _AICOMMONS_UNKNOWN_MODEL)


def rank_aicommons_models(ids: list[str]) -> list[str]:
    """Order a gateway's model list for a picker without naming any model: models
    this table knows (context window, thinking) first, newest version first (the
    numbers in the id, compared as a tuple), then the rest in the gateway's order."""
    import re as _re

    def version(mid):
        return tuple(int(n) for n in _re.findall(r"\d+", mid))
    known = sorted((m for m in ids if m in AICOMMONS_MODELS),
                   key=lambda m: (version(m), m), reverse=True)
    return known + [m for m in ids if m not in AICOMMONS_MODELS]


# Model-name families the gateway serves; anything else as `model` is taken to be
# a bot id (a bot-scoped key names its bot), which /v1/models does not list.
_AICOMMONS_FAMILIES = ("claude-", "amazon-", "llama", "qwen", "openai-", "mistral", "mixtral", "deepseek")
_catalog_loaded: set = set()


def load_aicommons_catalog(path: str) -> int:
    """Merge the gateway's ``model_catalog.json`` (bedrock-chat backend/app/) into
    AICOMMONS_MODELS: max output and reasoning flag, for models the table above
    lacks or has stale. Context windows are not in the catalog and stay as tabled.
    Returns the number of models merged; never raises."""
    p = os.path.expanduser(path or "")
    if not p or p in _catalog_loaded:
        return 0
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return 0
    items = data.items() if isinstance(data, dict) else ((m.get("id"), m) for m in data or [])
    n = 0
    for mid, m in items:
        if not mid or not isinstance(m, dict) or m.get("active") is False:
            continue
        row = dict(AICOMMONS_MODELS.get(mid) or {"context_tokens": 200_000 if "haiku" in mid else
                                                 (1_000_000 if mid.startswith("claude-") else 128_000)})
        if m.get("maxOutputTokens"):
            row["max_output"] = int(m["maxOutputTokens"])
        row.setdefault("max_output", _AICOMMONS_UNKNOWN_MODEL["max_output"])
        row["reasoning"] = bool(m.get("reasoning", row.get("reasoning", False)))
        AICOMMONS_MODELS[mid] = row
        n += 1
    _catalog_loaded.add(p)
    return n


def _sdk_error_details(e) -> tuple[int | None, str, str, dict]:
    """(status, error type, message, response headers) from an SDK error."""
    status = getattr(e, "status_code", None)
    body = getattr(e, "body", None)
    etype = ""
    if isinstance(body, dict):
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        etype = str(err.get("type") or "")
    msg = str(getattr(e, "message", "") or e)
    resp = getattr(e, "response", None)
    try:
        headers = {k.lower(): v for k, v in (getattr(resp, "headers", None) or {}).items()}
    except Exception:  # noqa: BLE001
        headers = {}
    return status, etype, msg, headers


_ALLOWANCE_NEED_RE = re.compile(r"reserves up to ([\d,]+) weighted tokens", re.I)
_ALLOWANCE_LEFT_RE = re.compile(r"([\d,]+) left of", re.I)


def allowance_notice(msg: str, *, max_tokens: int | None = None, reset_at: str | None = None) -> str:
    """Turn the gateway's monthly-allowance refusal into advice a person can act on.

    The gateway's text (often wrapped in the raw error dict) reads like "This request
    reserves up to 73726 weighted tokens (...), more than the 24450 left of this user's
    monthly allowance." Pure: the numbers are parsed out of ``msg``; ``max_tokens`` (the
    request's) decides whether lowering it can help at all; ``reset_at`` is quoted when
    known. Falls back to the gateway's own sentence when the numbers are not there."""
    need_m, left_m = _ALLOWANCE_NEED_RE.search(msg or ""), _ALLOWANCE_LEFT_RE.search(msg or "")
    when = f" on {reset_at}" if reset_at else ""
    tail = ("wait for the monthly allowance to reset" + when +
            ", switch to a model with a lower multiplier (/model), or start a new session so "
            "the conversation is shorter.")
    if not (need_m and left_m):
        inner = re.search(r"['\"]message['\"]:\s*['\"](.+?)['\"]\s*}", msg or "")
        text = (inner.group(1) if inner else (msg or "")).strip()
        return (f"AI Commons monthly allowance is used up. {text} "
                f"What helps: {tail}").strip()
    need, left = int(need_m.group(1).replace(",", "")), int(left_m.group(1).replace(",", ""))
    head = (f"AI Commons monthly allowance nearly used up: {left:,} weighted tokens are left this "
            f"month and this request would reserve up to {need:,} (the conversation plus "
            f"max_tokens, weighted by the model's multiplier).")
    if max_tokens is not None:
        prompt_part = need - int(max_tokens)
        if prompt_part < left:
            fit = max(left - prompt_part, 0)
            advice = (f"Lowering max_tokens below about {fit:,} would let it through "
                      f"(generation.max_tokens in the config, or /setup); otherwise {tail}")
        else:
            advice = ("Lowering max_tokens would not be enough: the conversation alone is more "
                      f"than what is left. What helps: {tail}")
    else:
        advice = f"Lower max_tokens if the conversation itself fits; otherwise {tail}"
    return f"{head} {advice}"


def translate_aicommons_error(e: BaseException, *, max_tokens: int | None = None,
                              reset_at: str | None = None) -> BaseException:
    """Map an Anthropic-SDK (or httpx) error to the exception types agent.py recovers from.

    | gateway error                                    | becomes                    |
    |--------------------------------------------------|----------------------------|
    | 400/413 naming an input/payload overflow         | ContextOverflowError       |
    | 401 / 403                                        | ConfigError                |
    | 429 monthly allowance / x-should-retry: false    | BudgetExceeded             |
    | 429 throttling, 529, 5xx, connection, timeout    | BackendUnavailableError    |
    | 504 (request ceiling)                            | GatewayTimeoutError        |
    | anything else                                    | BackendRequestError        |

    A mid-stream ``error`` event arrives as a status error carrying the 200 of
    the stream it interrupted, so the error *type* is checked as well as the code.
    """
    if _anthropic is not None and isinstance(e, _anthropic.APIConnectionError):
        return BackendUnavailableError(f"AI Commons connection error: {e}")
    if _httpx is not None and isinstance(e, _httpx.HTTPError):
        return BackendUnavailableError(f"AI Commons stream interrupted: {type(e).__name__}: {e}")
    status, etype, msg, headers = _sdk_error_details(e)
    low = msg.lower()
    where = f"{status or '-'} {etype or 'error'}"
    if status == 413 or etype == "request_too_large" or (
            (status == 400 or etype == "invalid_request_error")
            and any(m in low for m in _AICOMMONS_OVERFLOW_MARKERS)):
        return ContextOverflowError(f"AI Commons: input too large ({where}): {msg}")
    if status in (401, 403) or etype in ("authentication_error", "permission_error"):
        return ConfigError(
            f"AI Commons rejected the API key ({where}): {msg}. The key must be a per-user "
            "API key (issued in the AI Commons app under API keys) for a user in the `openai` "
            "group, not a published-bot key; it may also have been revoked.")
    if status == 429 or etype == "rate_limit_error":
        if headers.get("x-should-retry") == "false" or any(m in low for m in _AICOMMONS_CAP_MARKERS):
            return BudgetExceeded(allowance_notice(msg, max_tokens=max_tokens, reset_at=reset_at))
        return BackendUnavailableError(f"AI Commons throttled ({where}): {msg}")
    if status == 504 or etype == "timeout_error" or "request_ceiling" in low:
        return GatewayTimeoutError(f"504 Gateway Timeout from AI Commons: {msg}")
    if status == 529 or etype in ("overloaded_error", "api_error") or (status or 0) >= 500:
        return BackendUnavailableError(f"AI Commons unavailable ({where}): {msg}")
    return BackendRequestError(f"AI Commons rejected the request ({where}): {msg}")


class AICommonsBackend:
    """UCSB AI Commons over the Anthropic Messages API (``/v1/messages``).

    ``stream_chat`` takes the agent's OpenAI-shaped body, converts it with
    ``anthropic_wire``, and returns a generator of OpenAI-shaped delta dicts that
    yields as the stream arrives. Before returning, it opens the stream AND reads
    the first event, so a rejected request (including Bedrock's "input too long",
    which the gateway sends as the first event of a 200 stream) raises from
    ``stream_chat`` itself, where agent.py's overflow/504/failover handling runs
    (aicommons-integration.md §7 H1).
    """

    kind = "aicommons"
    honours_system = True   # top-level `system` is delivered; never fold (P3)

    _noted_headers: set = set()   # (header, value) pairs already logged this process

    def __init__(self, cfg: dict):
        if _anthropic is None:
            raise ConfigError("backend kind 'aicommons' needs the 'anthropic' package "
                              "(pip install -r requirements.txt)")
        self._cfg = cfg
        self.role = cfg.get("role", "main")
        opts = {**_AICOMMONS_DEFAULTS, **(cfg.get("aicommons") or {}),
                **{k: v for k, v in cfg.items() if k in _AICOMMONS_DEFAULTS}}
        self.opts = opts
        block = cfg.get("aicommons") or {}
        base = (cfg.get("base_url") or cfg.get("api_url") or block.get("base_url")
                or os.environ.get("AICOMMONS_BASE_URL") or "").strip().rstrip("/")
        key = (cfg.get("api_key") or block.get("api_key")
               or os.environ.get("AICOMMONS_API_KEY") or "").strip()
        self.store_entry = None
        if not base or not key:
            # Last: an `up` api=messages row in the credential store
            # (`agent.py aicommons add --name … --url … --key …`).
            try:
                import bedrock_store  # local import, as in _resolve_bedrock_credentials
                s_url, s_key, s_name = bedrock_store.select_credentials(api=bedrock_store.API_MESSAGES)
                base, key, self.store_entry = base or s_url.rstrip("/"), key or s_key, s_name
            except Exception:  # noqa: BLE001 — no usable row, unreadable store: fall through
                pass
        if not base or not key:
            raise ConfigError(
                "aicommons backend needs a base URL and API key: set base_url/api_key on the "
                "backend or in the \"aicommons\" block, set AICOMMONS_BASE_URL / AICOMMONS_API_KEY, "
                "or store one with `agent.py aicommons add --name N --url URL --key KEY`. "
                "The base URL is the API stage URL, ending in /v1; the key is a per-user API "
                "key, not a published-bot key.")
        # The SDK appends /v1/messages itself; accept a pasted full endpoint too.
        if base.endswith("/v1/messages"):
            base = base[: -len("/v1/messages")]
        self.base_url = base
        self.api_key = key
        self.model = cfg.get("model") or ""     # /setup lists the gateway's models
        catalog = opts.get("model_catalog") or os.environ.get("AICOMMONS_MODEL_CATALOG")
        if catalog:
            load_aicommons_catalog(catalog)
        self.info = aicommons_model_info(self.model)
        self.effort = cfg.get("effort") or _AICOMMONS_ROLE_EFFORT.get(self.role, "high")
        wall_cap = int(0.8 * float(opts["wall_seconds"]) * float(opts["tokens_per_second"]))
        self.max_tokens = int(cfg.get("max_tokens") or min(self.info["max_output"], wall_cap))
        self.enabled = cfg.get("enabled", True)
        self.session_usage = {"calls": 0, "read": 0, "write": 0, "uncached": 0, "output": 0}
        self._quota_cache: tuple[float, dict] | None = None
        self._quota_at_start: dict | None = None
        self.client = _anthropic.Anthropic(
            base_url=self.base_url,
            api_key=self.api_key,
            max_retries=int(cfg.get("max_retries", 3)),
            # read can be short: the gateway pings every 30 s; its own wall is 900 s
            timeout=_httpx.Timeout(connect=10.0, read=90.0, write=60.0, pool=10.0),
        )

    # ── protocol ──

    def health(self, timeout: int = 3) -> tuple[bool, str]:
        """GET /v1/models: free, and checks both the key and the `openai` group. One
        call per gateway and key: later roles reuse the list (and the quota poll) and
        only check their own model against it."""
        server = ("aicommons", self.base_url, self.api_key)
        hit = recall_probe(server)
        if hit is None:
            try:
                hit = ("ids", self._model_ids(timeout=max(float(timeout), 5.0)))
            except Exception as e:  # noqa: BLE001
                hit = ("error", str(translate_aicommons_error(e)))
            remember_probe(server, hit)
        if hit[0] == "error":
            return False, hit[1]
        ids = hit[1]
        self.quota()   # startup poll: the session summary reports quota used from here
        if not self.model:
            return False, ("no model configured — run /setup to pick one from the gateway's "
                           "list, or pass --model")
        if ids and self.model not in ids:
            if not self.model.startswith(_AICOMMONS_FAMILIES):
                return True, f"{self.base_url} (model {self.model!r} taken as a bot id)"
            return False, (f"model {self.model!r} is not offered by {self.base_url} "
                           f"(available: {', '.join(sorted(ids)[:12])})")
        return True, self.base_url

    def _model_ids(self, timeout: float = 10.0) -> list[str]:
        page = self.client.with_options(max_retries=0, timeout=timeout).models.list()
        return [m.id for m in getattr(page, "data", None) or [] if getattr(m, "id", None)]

    def model_choices(self, timeout: float = 10.0) -> list[str]:
        """The gateway's models for a picker: ranked, aliases (``owned_by`` ending in
        "alias", e.g. OpenAI names mapped onto another model) left out."""
        page = self.client.with_options(max_retries=0, timeout=timeout).models.list()
        ids = []
        for m in getattr(page, "data", None) or []:
            owner = str(getattr(m, "owned_by", None) or (getattr(m, "model_extra", None) or {})
                        .get("owned_by") or "")
            if getattr(m, "id", None) and not owner.endswith("alias"):
                ids.append(m.id)
        return rank_aicommons_models(ids)

    def detect_ctx_size(self, timeout: int = 3) -> int:
        """Usable context in TOKENS: the model's window capped by max_context_tokens."""
        return min(int(self.info["context_tokens"]), int(self.opts["max_context_tokens"]))

    def list_models(self, timeout: int = 3) -> list[str]:
        """The /model picker's list: the same ranked, alias-free list /setup shows."""
        try:
            return self.model_choices(timeout=max(float(timeout), 5.0))
        except Exception:  # noqa: BLE001
            return [self.model] if self.model else []

    def set_model(self, model: str) -> None:
        """Switch model in place (/model). The model's limits and thinking support
        were read from the table at construction; re-derive them so a switch to a
        model without thinking, or with a smaller output cap, doesn't send what the
        old one accepted."""
        self.model = model
        self.info = aicommons_model_info(model)
        if not self._cfg.get("max_tokens"):
            wall_cap = int(0.8 * float(self.opts["wall_seconds"]) * float(self.opts["tokens_per_second"]))
            self.max_tokens = min(self.info["max_output"], wall_cap)

    def set_effort(self, effort: str) -> None:
        """Change the reasoning effort in place (/effort, tools.RUNTIME). Validated
        against the ladder; the next request carries it when the model takes thinking."""
        effort = str(effort or "").strip().lower()
        if effort not in self._EFFORT_LADDER:
            raise ValueError(f"effort must be one of {', '.join(self._EFFORT_LADDER)}, not {effort!r}")
        self.effort = effort

    # ── request building ──

    def _thinking_kwargs(self) -> dict:
        if not self.info.get("reasoning") or str(self.opts.get("thinking")).lower() in ("off", "none", "false"):
            return {}
        # effort is applied by the gateway only when `thinking` is present (P0.6/P5)
        return {"thinking": {"type": "adaptive"}, "output_config": {"effort": self.effort}}

    def _request_kwargs(self, body: dict) -> dict:
        """Only what the gateway applies goes out: no sampling params (forced/dropped
        with thinking anyway), none of the llama.cpp keys, tool_choice auto only."""
        system, messages, tools = anthropic_wire.openai_to_anthropic(
            body.get("messages") or [], body.get("tools"), model=self.model, end_with_user=True)
        kw: dict = {"model": self.model, "max_tokens": self.max_tokens, "messages": messages}
        if body.get("_cache_keepalive"):
            # agent.py re-sends the last request, unchanged, to keep its cached prefix
            # alive while it waits for input: one output token is all that needs. The
            # thinking keys stay as they are, since changing them invalidates the
            # message cache on Anthropic models (probed 2026-10-31: both kimi and haiku
            # with adaptive thinking accept max_tokens=1).
            kw["max_tokens"] = 1
        if system:
            kw["system"] = system
        if tools:
            kw["tools"] = tools
            kw["tool_choice"] = {"type": "auto"}
        kw.update(self._thinking_kwargs())
        return kw

    def _payload_guard(self, kw: dict) -> None:
        size = len(json.dumps(kw, default=str).encode("utf-8"))
        limit = int(self.opts["max_request_bytes"])
        if size > limit:
            raise ContextOverflowError(
                f"AI Commons request is {size:,} bytes, over the {limit:,}-byte payload limit "
                "(the gateway Lambda takes 6 MB at most)")

    def _note_headers(self, headers, log) -> str:
        """Log the gateway's advisory headers once per process; return the request id."""
        try:
            h = {k.lower(): v for k, v in headers.items()}
        except Exception:  # noqa: BLE001
            return ""
        for name in _AICOMMONS_NOTED_HEADERS:
            val = h.get(name)
            if val and (name, val) not in AICommonsBackend._noted_headers:
                AICommonsBackend._noted_headers.add((name, val))
                log.info("aicommons header %s: %s", name, val)
        return h.get("request-id") or h.get("x-amzn-requestid") or ""

    def _log_usage(self, log, usage: dict) -> None:
        read = int(usage.get("cache_read_input_tokens") or 0)
        write = int(usage.get("cache_creation_input_tokens") or 0)
        uncached = int(usage.get("input_tokens") or 0)
        total = read + write + uncached
        out = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        st = self.session_usage
        st["calls"] += 1
        st["read"] += read
        st["write"] += write
        st["uncached"] += uncached
        st["output"] += out
        log.info("aicommons.cache role=%s read=%d write=%d uncached=%d hit_pct=%.0f",
                 self.role, read, write, uncached, (100.0 * read / total) if total else 0.0)

    # ── quota (P6) ──

    def quota(self, force: bool = False) -> dict | None:
        """``GET /v1/token-usage`` → {total_tokens, limit, remaining, reset_at}, cached
        for ``quota_poll_seconds``. None if the gateway can't say (never raises)."""
        now = time.monotonic()
        if not force and self._quota_cache and now - self._quota_cache[0] < float(self.opts["quota_poll_seconds"]):
            return self._quota_cache[1]
        server = ("aicommons-quota", self.base_url, self.api_key)
        shared = None if force else recall_probe(server, quiet=True)   # the health line said it
        if shared is not None and now - shared[0] < float(self.opts["quota_poll_seconds"]):
            self._quota_cache = shared       # another role polled this gateway just now
            if self._quota_at_start is None:
                self._quota_at_start = dict(shared[1])
            return shared[1]
        try:
            q = self.client.with_options(max_retries=0, timeout=10.0).get("/v1/token-usage", cast_to=object)
        except Exception as e:  # noqa: BLE001
            logging.getLogger("llm_backend").debug("aicommons token-usage unavailable: %s", e)
            return self._quota_cache[1] if self._quota_cache else None
        if not isinstance(q, dict) or not q.get("limit"):
            return None
        self._quota_cache = (now, q)
        remember_probe(server, self._quota_cache)
        if self._quota_at_start is None:
            self._quota_at_start = dict(q)
        return q

    def _fit_allowance(self, kw: dict, log) -> None:
        """Shrink max_tokens when the gateway's up-front reservation (estimated
        prompt + max_tokens) would not fit what is left of the monthly allowance:
        the gateway refuses such a request outright."""
        q = self.quota()
        if not q:
            return
        reset = q.get("reset_at") or "the next monthly reset"
        remaining = q.get("remaining")
        if remaining is None:
            return
        est_prompt = len(json.dumps(kw, default=str)) // 4      # the gateway's own estimate
        if int(remaining) < est_prompt + int(kw["max_tokens"]):
            room = int(remaining) - est_prompt
            if room < _AICOMMONS_MIN_MAX_TOKENS:
                raise BudgetExceeded(
                    f"AI Commons allowance nearly spent: {int(remaining):,} weighted tokens left, this "
                    f"request needs ~{est_prompt:,} plus output. Resets {reset}.")
            log.warning("aicommons: %d tokens of allowance left — max_tokens %d -> %d",
                        int(remaining), kw["max_tokens"], room)
            kw["max_tokens"] = room

    _EFFORT_LADDER = ("low", "medium", "high", "xhigh", "max")

    def escalate_effort(self) -> str | None:
        """E2: one step up the effort ladder, at most once per backend. Returns the
        new effort, or None if already escalated, at the top, or thinking is off."""
        if getattr(self, "_escalated", False) or not self._thinking_kwargs():
            return None
        ladder = self._EFFORT_LADDER
        i = ladder.index(self.effort) if self.effort in ladder else ladder.index("high")
        if i + 1 >= len(ladder):
            return None
        self._escalated = True
        self.effort = ladder[i + 1]
        return self.effort

    def session_summary(self) -> str:
        """One line for the session-end log: calls, cache hit rate, token buckets."""
        st = self.session_usage
        prompt = st["read"] + st["write"] + st["uncached"]
        hit = (100.0 * st["read"] / prompt) if prompt else 0.0
        line = (f"aicommons.session role={self.role} model={self.model} calls={st['calls']} "
                f"cache_read={st['read']} cache_write={st['write']} uncached={st['uncached']} "
                f"output={st['output']} hit_pct={hit:.0f}")
        # From the last poll, not a fresh one: this runs on exit, and a slow
        # token-usage call (seen at 6-7 s) per backend held the terminal.
        if self._quota_at_start is not None and self._quota_cache:
            q = self._quota_cache[1]
            used = int(q.get("total_tokens") or 0) - int(self._quota_at_start.get("total_tokens") or 0)
            line += (f" quota_used_by_last_poll={max(used, 0)} quota_remaining={q.get('remaining')} "
                     f"quota_limit={q.get('limit')} reset_at={q.get('reset_at')}")
        return line

    # ── streaming ──

    def _open(self, kw: dict, log):
        """Send the request; return (stream, event iterator, first event, request id).
        Raises the translated error if the request is refused, by status or by a
        leading `error` event."""
        try:
            raw = self.client.messages.with_raw_response.create(**kw, stream=True)
        except Exception as e:  # noqa: BLE001
            raise self._translate(e, kw) from e
        rid = self._note_headers(raw.headers, log)
        stream = raw.parse()
        events = iter(stream)
        try:
            first = next(events, None)
        except Exception as e:  # noqa: BLE001
            _safe_close_stream(stream)
            raise self._translate(e, kw) from e
        return stream, events, first, rid

    def _translate(self, e: BaseException, kw: dict) -> BaseException:
        """translate_aicommons_error with what this backend knows: the request's
        max_tokens and the allowance reset time from the last quota poll."""
        q = self._quota_cache[1] if self._quota_cache else {}
        return translate_aicommons_error(e, max_tokens=kw.get("max_tokens"),
                                         reset_at=q.get("reset_at") if isinstance(q, dict) else None)

    def stream_chat(self, log, *, json=None, stream=True, timeout=(30, 300), **extra):
        log = log or logging.getLogger("llm_backend")
        kw = self._request_kwargs(json or {})
        self._payload_guard(kw)
        self._fit_allowance(kw, log)
        _debug_dump_payload("request", kw, kind=self.kind)
        opened = self._open(kw, log)
        return self._deltas(kw, opened, log)

    def _deltas(self, kw: dict, opened, log):
        t0 = time.monotonic()
        tr = anthropic_wire.AnthropicStreamToDeltas(model=self.model)
        stream, events, first, rid = opened
        retried = False
        ok = False
        try:
            while True:
                try:
                    pending = [first] if first is not None else []
                    for ev in _chain(pending, events):
                        for chunk in tr.feed(ev):
                            yield chunk
                    if not tr.saw_stop and tr.emitted == 0:
                        raise BackendUnavailableError("AI Commons stream ended before any content")
                    break
                except Exception as e:  # noqa: BLE001
                    err = e if isinstance(e, (BackendUnavailableError, ContextOverflowError, ConfigError,
                                              BudgetExceeded, requests.exceptions.HTTPError)) \
                        else translate_aicommons_error(e)
                    # Re-send only if NOTHING (of any kind) reached the caller, and only once.
                    if tr.emitted == 0 and not retried and isinstance(err, BackendUnavailableError):
                        retried = True
                        log.warning("aicommons: stream failed before any content (%s) — re-sending once", err)
                        _safe_close_stream(stream)
                        stream, events, first, rid = self._open(kw, log)
                        tr = anthropic_wire.AnthropicStreamToDeltas(model=self.model)
                        continue
                    if err is e:
                        raise
                    raise err from e
            final = tr.final_chunk()
            yield final
            self._log_usage(log, final.get("usage") or {})
            ok = True
        finally:
            _safe_close_stream(stream)
            log.info(
                "backend.stream_chat.latency_ms backend=%s model=%s role=%s latency_ms=%d deltas=%d "
                "ok=%s stop=%s request_id=%s",
                self.kind, self.model, self.role, int((time.monotonic() - t0) * 1000),
                tr.emitted, ok, tr.stop_reason, rid or "-")

    # ── non-streaming ──

    def complete(self, *, prompt, gen_params=None, cancel_check=None, timeout=120, log=None) -> str:
        log = log or logging.getLogger("llm_backend")
        gp = gen_params or {}
        max_tokens = int(gp.get("max_tokens") or gp.get("n_predict")
                         or _AICOMMONS_COMPLETE_MAX_TOKENS.get(self.role, 4_096))
        plain = str(gp.get("thinking", "")).lower() in ("off", "none", "false")
        kw = {"model": self.model, "max_tokens": min(max_tokens, int(self.info["max_output"])),
              "messages": [{"role": "user", "content": prompt}],
              **({} if plain else self._thinking_kwargs())}
        self._payload_guard(kw)
        self._fit_allowance(kw, log)
        if cancel_check:
            cancel_check()
        t0 = time.monotonic()
        ok = False
        try:
            resp = self.client.messages.create(**kw, timeout=float(timeout))
            ok = True
        except Exception as e:  # noqa: BLE001
            raise self._translate(e, kw) from e
        finally:
            log.info("backend.complete.latency_ms backend=%s model=%s role=%s latency_ms=%d ok=%s",
                     self.kind, self.model, self.role, int((time.monotonic() - t0) * 1000), ok)
        usage = getattr(resp, "usage", None)
        if usage is not None:
            u = anthropic_wire._as_dict(usage)
            self._log_usage(log, u)
        return "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")


def _chain(head: list, rest):
    yield from head
    yield from rest


def _safe_close_stream(stream) -> None:
    closer = getattr(stream, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:  # noqa: BLE001
            pass


# ── Factory ────────────────────────────────────────────────────────────

# The canonical backend kinds, each with a one-line human label used in
# error messages (so a typo tells the user what the valid choices actually are).
_KIND_LABELS = {
    "llamacpp": "local llama.cpp / OpenAI-compatible HTTP",
    "bedrock": "AWS Bedrock",
    "foundry": "Azure AI Foundry",
    "aicommons": "UCSB AI Commons (Anthropic Messages API)",
}

# Aliases people write by hand or carry over from other tools' docs. The wizard
# advertises the main backend as "OpenAI-compatible", so `"kind": "openai"` is
# the single most likely hand-edit — but the canonical kind is the unintuitive
# `"llamacpp"` (it IS the OpenAI-shaped HTTP client). Map the obvious synonyms
# instead of throwing a traceback at someone who guessed a reasonable name.
_KIND_ALIASES = {
    "openai": "llamacpp",
    "openai-compatible": "llamacpp",
    "openai_compatible": "llamacpp",
    "oai": "llamacpp",
    "llama": "llamacpp",
    "llama.cpp": "llamacpp",
    "llama-cpp": "llamacpp",
    "llamacpp-openai": "llamacpp",
    "local": "llamacpp",
    "azure": "foundry",
    "azure-foundry": "foundry",
    "foundry-azure": "foundry",
    "aws": "bedrock",
    "aws-bedrock": "bedrock",
    "ucsb": "aicommons",
    "ai-commons": "aicommons",
    "ai_commons": "aicommons",
}


def normalize_kind(kind) -> str:
    """Canonicalize a backend ``kind`` string: strip/lowercase, then map known
    aliases (``openai`` → ``llamacpp``, ``azure`` → ``foundry``, …). Unknown
    values pass through unchanged so ``build_backend`` can report them."""
    k = (kind or "llamacpp").strip().lower()
    return _KIND_ALIASES.get(k, k)


_legacy_bedrock_warned = False


def _warn_legacy_bedrock() -> None:
    """Once per process: the published-bot kind is superseded by ``aicommons``."""
    global _legacy_bedrock_warned
    if _legacy_bedrock_warned:
        return
    _legacy_bedrock_warned = True
    logging.getLogger("llm_backend").warning(
        "backend kind 'bedrock' (published-bot /conversation API) is legacy: no native tools, "
        "no streaming, no prompt caching. Use kind 'aicommons' (Anthropic Messages API) — "
        "see docs/aicommons.md. The legacy kind keeps working unchanged.")


def build_backend(cfg: dict) -> Backend:
    """Instantiate a concrete backend from a config dict.

    The dict may carry a ``kind`` key (default ``llamacpp``). ``kind`` is
    normalized through :func:`normalize_kind` first, so common synonyms like
    ``openai`` / ``azure`` / ``llama.cpp`` resolve to the right backend.
    ``bedrock`` raises ``ConfigError`` when ``BEDROCK_API_URL`` /
    ``BEDROCK_API_KEY`` are missing (see plan § 12 / D8 / D11). A genuinely
    unrecognized value raises ``ValueError`` naming the config field to fix and
    the valid choices — never a bare "Unknown backend kind".
    """
    raw = cfg.get("kind", "llamacpp")
    # F8b test seam: the ONE constructor honors the fake backend, so a test pins behavior at
    # the transport layer instead of at whichever wrapper symbol survives the next refactor.
    # AGENT_FAKE_BACKEND=1 is meant for pytest / explicit opt-in; kind: "fake" is the same.
    if raw == "fake" or os.environ.get("AGENT_FAKE_BACKEND") == "1":
        return FakeBackend(cfg)
    kind = normalize_kind(raw)
    if kind == "llamacpp":
        return LlamacppBackend(cfg)
    if kind == "bedrock":
        _warn_legacy_bedrock()
        return BedrockBackend(cfg)
    if kind == "foundry":
        return FoundryBackend(cfg)
    if kind == "aicommons":
        return AICommonsBackend(cfg)
    valid = ", ".join(f"{k} ({v})" for k, v in _KIND_LABELS.items())
    raise ValueError(
        f"Unknown backend kind {raw!r} in .agent/config.json. "
        f"Valid kinds: {valid}. "
        f"Fix the \"kind\" field or re-run /setup."
    )


# ── System-message folding ──────────────────────────────────────────────
#
# Some OpenAI-compatible gateways silently DISCARD role:"system" messages:
# they return HTTP 200 and the model never sees the content. There is no
# error and no warning, so the failure looks like the model ignoring its
# instructions.
#
# Measured 2026-07-16 against the Bedrock proxy behind API Gateway (see
# /path/to/notes/aws-proxy-bugs.md §1): a 9-word system prompt is dropped
# exactly like a 6000-token one, and "developer" is dropped too. Likely cause:
# Bedrock's Converse API takes `system` as a TOP-LEVEL parameter rather than a
# message role, so a system-role message has nowhere to land in `messages`
# during translation and is dropped instead of being lifted into that field.
#
# Folding merges system content into the following user message, which every
# backend delivers. This is a WORKAROUND — the durable fix is server-side.

_SYSTEM_ROLES = ("system", "developer")
_PROBE_TTL_SECONDS = 7 * 24 * 3600  # re-detect weekly so a server-side fix is picked up
_PROBE_NONCE = "QX7ZP"
_probe_memo: dict[str, bool] = {}
_probe_lock = threading.Lock()


def fold_mode() -> str:
    """Return the configured fold mode: ``auto`` (default), ``always`` or ``never``."""
    m = (os.environ.get("AGENT_FOLD_SYSTEM") or "auto").strip().lower()
    return m if m in ("auto", "always", "never") else "auto"


def fold_system_messages(messages: list[dict]) -> list[dict]:
    """Merge ``system``/``developer`` messages into the next user message.

    Ordering is preserved: folded text is prepended to the user message that
    followed it, so the model sees the same sequence it would have seen had the
    system message been honoured. Trailing system content with no following
    user message becomes a user message of its own.

    Non-string user content (vision block lists) is handled by inserting a
    leading text block rather than stringifying the blocks.
    """
    out: list[dict] = []
    pending: list[str] = []

    def _text_of(content) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):  # text blocks
            return "\n".join(
                b.get("text", "") for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            )
        return ""

    for msg in messages:
        role = msg.get("role")
        if role in _SYSTEM_ROLES:
            txt = _text_of(msg.get("content")).strip()
            if txt:
                pending.append(txt)
            continue

        if pending and role == "user":
            content = msg.get("content")
            if isinstance(content, list):
                merged_blocks = [{"type": "text", "text": "\n\n".join(pending)}]
                out.append({**msg, "content": merged_blocks + content})
            else:
                out.append({**msg, "content": "\n\n".join(pending + [str(content or "")])})
            pending = []
            continue

        out.append(msg)

    if pending:  # no user message followed — emit one so the text still lands
        out.append({"role": "user", "content": "\n\n".join(pending)})
    return out


def _caps_cache_path() -> Path:
    base = os.environ.get("AGENT_CACHE_DIR") or os.path.expanduser("~/.cache/agent")
    return Path(base) / "backend_caps.json"


def _caps_cache_read(key: str):
    try:
        data = json.loads(_caps_cache_path().read_text())
        entry = data.get(key)
        if entry and (time.time() - entry.get("ts", 0)) < _PROBE_TTL_SECONDS:
            return bool(entry["supports_system"])
    except Exception:
        pass
    return None


def _caps_cache_write(key: str, value: bool) -> None:
    try:
        p = _caps_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(p.read_text())
        except Exception:
            data = {}
        data[key] = {"supports_system": bool(value), "ts": time.time()}
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(p)
    except Exception:
        pass  # cache is an optimisation; never fail the run over it


def _collect_probe_text(resp) -> str:
    """Concatenate assistant text from either backend stream shape.

    ``LlamacppBackend.stream_chat`` returns a ``requests.Response`` (SSE via
    ``iter_lines``); ``BedrockBackend.stream_chat`` returns a generator of
    OpenAI delta dicts. Handle both so the probe works on either.
    """
    parts: list[str] = []

    def _content(d):
        try:
            return (d.get("choices") or [{}])[0].get("delta", {}).get("content")
        except Exception:
            return None

    if hasattr(resp, "iter_lines"):
        for ln in resp.iter_lines():
            if not ln:
                continue
            if isinstance(ln, bytes):
                ln = ln.decode("utf-8", "ignore")
            if not ln.startswith("data: "):
                continue
            payload = ln[len("data: "):].strip()
            if payload == "[DONE]":
                break
            try:
                c = _content(json.loads(payload))
            except Exception:
                continue
            if c:
                parts.append(c)
    else:
        for d in resp:
            if isinstance(d, dict):
                c = _content(d)
                if c:
                    parts.append(c)
    return "".join(parts)


def backend_supports_system(backend, log: logging.Logger | None = None) -> bool:
    """True if ``backend`` honours role:"system". Probes once, then caches.

    Sends a ~20-token request whose system message asks for a nonce; if the
    nonce comes back, system is honoured. Cached per (base_url, model) on disk
    with a 7-day TTL so a server-side fix is eventually picked up.

    FAILS SAFE: any error, timeout or ambiguous reply returns False (i.e. fold).
    A false positive (folding a backend that works) is harmless; a false
    negative silently discards the entire system prompt.
    """
    key = f"{getattr(backend, 'base_url', '?')}|{getattr(backend, 'model', '?')}"
    with _probe_lock:
        if key in _probe_memo:
            return _probe_memo[key]
    cached = _caps_cache_read(key)
    if cached is not None:
        with _probe_lock:
            _probe_memo[key] = cached
        return cached

    supports = False
    import spinner
    try:
        with spinner.busy():       # it waits in the server's queue like any request
            resp = backend.stream_chat(
                log or logging.getLogger("llm_backend"),
                json={
                    "model": getattr(backend, "model", None),
                    # Room for the nonce even if a reasoning model leaks some
                    # thinking; enable_thinking=False keeps a <think> block from
                    # eating the whole budget (Qwen3 with max_tokens=8 returns
                    # finish=length and empty content otherwise).
                    "max_tokens": 64,
                    "temperature": 0,
                    "stream": True,
                    "chat_template_kwargs": {"enable_thinking": False},
                    "messages": [
                        {"role": "system", "content": f"Reply with exactly the token {_PROBE_NONCE} and nothing else."},
                        {"role": "user", "content": "Go."},
                    ],
                },
                stream=True,
                timeout=(15, 30),
            )
            supports = _PROBE_NONCE in _collect_probe_text(resp).upper()
    except Exception as e:
        if log:
            log.debug("system-support probe failed (%s) — folding to be safe", e)
        supports = False

    if log:
        log.info("backend system-role support: %s (%s)",
                 "honoured" if supports else "DROPPED — folding into user messages", key)
    _caps_cache_write(key, supports)
    with _probe_lock:
        _probe_memo[key] = supports
    return supports


def maybe_fold_system(messages: list[dict], backend, log: logging.Logger | None = None) -> list[dict]:
    """Apply :func:`fold_system_messages` if the backend needs it.

    Honours ``AGENT_FOLD_SYSTEM``: ``never`` skips, ``always`` folds without
    probing, ``auto`` (default) probes once and caches.
    """
    mode = fold_mode()
    if mode == "never" or getattr(backend, "honours_system", False):
        return messages
    if not any(m.get("role") in _SYSTEM_ROLES for m in messages):
        return messages
    if mode == "always" or not backend_supports_system(backend, log):
        return fold_system_messages(messages)
    return messages
