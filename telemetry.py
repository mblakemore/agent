"""OTLP telemetry module for agent.py (env-flag opt-in, lazy import).

This module exposes a small public API that the rest of agent.py can call
unconditionally; when ``AGENTPY_TELEMETRY`` is not enabled all functions are
no-ops and ``opentelemetry`` is never imported.

Wiring into ``agent.py`` is out of scope here (sub-issue 2). See
``plan/AGENTPY_PROMETHEUS_HOOKUP.md`` for the Prometheus/OTLP background and
the cumulative-temporality requirement that Prometheus's OTLP receiver imposes.

Counter names intentionally have NO ``_total`` suffix — Prometheus's OTLP
translation appends it automatically; double-suffixing breaks the dashboard.

By the same rule, histogram names MUST NOT pre-apply a unit suffix
(``_seconds``, ``_bytes``, etc.) — Prom appends one based on the OTel
``unit=`` argument. Pre-applying produces ``..._seconds_seconds_*`` in
Prom's catalog (see issue #417).
"""

from __future__ import annotations

import logging
import os
import socket
import subprocess
import time
import threading
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Module-level state. Populated by ``init()`` when telemetry is enabled.
# Kept as plain globals (not a class) so callers can do cheap ``is None``
# checks in hot paths without an attribute lookup.
_provider: Any = None
_meter: Any = None
_enabled: bool = False
_verbose: bool = False
_sent_ok: bool = False       # the newest upload was accepted by the receiver
on_change: Any = None        # called (from the export thread) when that changes; the TUI redraws

# Counters / histograms. Created in ``init()`` when base is enabled.
_cycles: Any = None
_tokens: Any = None
_errors: Any = None
_cycle_duration: Any = None
_tool_calls: Any = None
_tool_errors: Any = None
_malformed_calls: Any = None
_hallucinations: Any = None
_summaries: Any = None
_context_size: Any = None
_patch_events: Any = None

# Verbose-only meters. Created only when verbose is enabled.
_turns: Any = None
_turn_duration: Any = None
_turn_tool_calls: Any = None
_turn_tokens: Any = None

_INSTALL_HINT = (
    "telemetry: AGENTPY_TELEMETRY is set but opentelemetry is not installed. "
    "Install with: ./install.sh --telemetry "
    "(or: pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-http)"
)

_DEFAULT_OTLP_ENDPOINT = "http://localhost:9090/api/v1/otlp/v1/metrics"
_DEFAULT_JOB = "agentpy"
_EXPORT_INTERVAL_MS = 15_000


def _truthy(val: Optional[str]) -> bool:
    """Return True for canonical truthy env values."""
    if val is None:
        return False
    return val.strip().lower() in {"1", "true", "yes", "on"}


def enabled() -> bool:
    return _enabled


def target() -> tuple:
    """(the endpoint, the attributes that name this agent)"""
    return (os.environ.get("AGENTPY_TELEMETRY_OTLP_ENDPOINT", _DEFAULT_OTLP_ENDPOINT),
            {"service.name": os.environ.get("AGENTPY_TELEMETRY_JOB", _DEFAULT_JOB),
             "service.instance.id": os.environ.get("AGENTPY_TELEMETRY_INSTANCE") or _default_instance()})


def working() -> bool:
    """True while telemetry is on and the newest upload was accepted. False until the first
    one (up to 15 s after the start) and from a failed one until the next that gets through."""
    return _enabled and _sent_ok


def _note_result(ok: bool) -> None:
    global _sent_ok
    if ok == _sent_ok:
        return
    _sent_ok = ok
    try:
        if on_change is not None:
            on_change()
    except Exception:
        logger.debug("telemetry.on_change failed", exc_info=True)


def _watch_results(exporter: Any) -> None:
    """Record what each upload came to: the SDK's own error lines are silenced below, so
    nothing else would show that a wrong address drops everything."""
    export = exporter.export

    def watched(*args, **kwargs):
        ok = False
        try:
            result = export(*args, **kwargs)
            ok = getattr(result, "name", "") == "SUCCESS"
            return result
        finally:
            _note_result(ok)
    exporter.export = watched


def _default_instance() -> str:
    # Stable per-agent label (host + the agent's working-dir name) so metrics ACCUMULATE across
    # cycles instead of churning a fresh instance per PID. A long-lived agent process then
    # shows as one series over time rather than N short-lived ones.
    # Override with AGENTPY_TELEMETRY_INSTANCE when multiple agents run from the SAME dir
    # concurrently (e.g. replay experiments) so they don't collide on one series.
    return f"{socket.gethostname()}-{os.path.basename(os.getcwd()) or 'agent'}"


def _version() -> str:
    """The commit this process runs ("82abb26", "82abb26-dirty" with local changes to tracked
    files), "unknown" outside a git checkout. Read at start: a background update moves the
    checkout on while the process keeps the old code until its restart."""
    try:
        out = subprocess.run(
            ["git", "-C", os.path.dirname(os.path.abspath(__file__)),
             "describe", "--always", "--dirty", "--abbrev=7", "--exclude=*"],
            capture_output=True, text=True, timeout=3)
        return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else "unknown"
    except Exception:  # noqa: BLE001 - no git, or a slow disk: metrics go on without it
        return "unknown"


def init() -> bool:
    """Initialise telemetry if ``AGENTPY_TELEMETRY`` is enabled.

    Returns ``True`` when the OTLP MeterProvider was created successfully, and
    ``False`` otherwise (either because telemetry is opt-out, or because the
    optional dependencies are missing). When telemetry is disabled, no
    ``opentelemetry`` import is performed.
    """
    global _provider, _meter, _enabled, _verbose
    global _cycles, _tokens, _errors, _cycle_duration
    global _turns, _turn_duration, _turn_tool_calls, _turn_tokens
    global _tool_calls, _tool_errors, _hallucinations, _summaries, _context_size
    global _patch_events, _malformed_calls

    if not _truthy(os.environ.get("AGENTPY_TELEMETRY")):
        _enabled = False
        return False

    # Prometheus's OTLP receiver only accepts cumulative temporality; OTel
    # SDK defaults to delta. Set this BEFORE importing opentelemetry so the
    # SDK picks it up at module load time. We HARD-SET (not setdefault) — a
    # hostile shell-level ``OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE``
    # export (e.g. ``delta`` from an unrelated OTel deployment) would
    # otherwise silently break the Prom receiver path: HTTP 200, but the
    # receiver discards the payload as "invalid temporality and type
    # combination" with no exporter-side error. See issue #416.
    os.environ["OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE"] = "cumulative"

    try:
        # Lazy imports — these only happen when telemetry is enabled.
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter,
        )
    except ImportError as exc:
        logger.error("%s (%s)", _INSTALL_HINT, exc)
        _enabled = False
        return False

    endpoint = os.environ.get(
        "AGENTPY_TELEMETRY_OTLP_ENDPOINT", _DEFAULT_OTLP_ENDPOINT
    )
    job = os.environ.get("AGENTPY_TELEMETRY_JOB", _DEFAULT_JOB)
    instance = os.environ.get("AGENTPY_TELEMETRY_INSTANCE") or _default_instance()

    resource = Resource.create(
        {
            "service.name": job,
            "service.instance.id": instance,
            "service.version": _version(),      # a label of target_info, not of every series
        }
    )
    exporter = OTLPMetricExporter(endpoint=endpoint)
    _watch_results(exporter)
    reader = PeriodicExportingMetricReader(
        exporter, export_interval_millis=_EXPORT_INTERVAL_MS
    )
    provider = MeterProvider(resource=resource, metric_readers=[reader])
    meter = provider.get_meter("agentpy")

    # Silence the OTel SDK's noisy export-retry loggers so that transient
    # endpoint unavailability (e.g. Prometheus not running) does not spam
    # stderr.  These failures are expected and non-actionable at the terminal;
    # set CRITICAL so only truly fatal events surface.
    for _noisy_logger in (
        "opentelemetry.sdk.metrics._internal.export",
        "opentelemetry.exporter.otlp.proto.http",
        "opentelemetry",
    ):
        logging.getLogger(_noisy_logger).setLevel(logging.CRITICAL)

    # New metrics for tool execution and agent health.
    _tool_calls = meter.create_counter(
        "agentpy_tool_calls",
        description="tool invocations by tool name",
    )
    _tool_errors = meter.create_counter(
        "agentpy_tool_errors",
        description="tool invocation errors by tool name",
    )
    _malformed_calls = meter.create_counter(
        "agentpy_malformed_calls",
        description="tool calls the model garbled, by tool and outcome",
    )
    _hallucinations = meter.create_counter(
        "agentpy_hallucinations",
        description="hallucination guard firings",
    )
    _summaries = meter.create_counter(
        "agentpy_summaries",
        description="context summarization events",
    )
    # Tier 5 — patch-effectiveness counter. Each Tier 1-4 defensive patch
    # bumps this with labels {name: "<patch>", kind: "fired"|"rejected"|
    # "skipped"|"created"|"saved"}. Queryable as
    # `sum by (name, kind) (rate(agentpy_patch_events_total[5m]))` for
    # "is this patch worth keeping?" empirical answers (see docs/tier-5).
    _patch_events = meter.create_counter(
        "agentpy_patch_events",
        description="Tier 1-4 defensive patch firings by name and kind",
    )
    _context_size = meter.create_histogram(
        "agentpy_context_size",
        description="current context window size in tokens",
        unit="tokens",
    )
    # Base meters — always created when telemetry is enabled.
    # NOTE: NO `_total` suffix — Prom appends it during OTLP translation.
    _cycles = meter.create_counter("agentpy_cycles", description="cycles run")
    _tokens = meter.create_counter("agentpy_tokens", description="tokens consumed")
    _errors = meter.create_counter("agentpy_errors", description="errors raised")
    # Histogram name does NOT carry the ``_seconds`` suffix — Prom's
    # OTLP→Prom translation appends it from ``unit="s"``. Pre-applying
    # ``_seconds`` produces the doubled ``..._seconds_seconds_*`` series
    # surfaced in issue #417.
    _cycle_duration = meter.create_histogram(
        "agentpy_cycle_duration",
        description="cycle wallclock duration",
        unit="s",
    )

    def _up_callback(_options):
        from opentelemetry.metrics import Observation
        yield Observation(1)

    def _last_seen_callback(_options):
        from opentelemetry.metrics import Observation
        yield Observation(time.time())

    meter.create_observable_gauge(
        "agentpy_up",
        callbacks=[_up_callback],
        description="agent process up",
    )
    meter.create_observable_gauge(
        "agentpy_last_seen_timestamp_seconds",
        callbacks=[_last_seen_callback],
        description="last heartbeat",
    )

    _provider = provider
    _meter = meter
    _enabled = True

    # Verbose meters — only created when verbose is enabled, to keep
    # cardinality bounded in default deployments.
    if _truthy(os.environ.get("AGENTPY_TELEMETRY_VERBOSE")):
        _verbose = True
        _turns = meter.create_counter("agentpy_turns", description="LLM turns")
        # Same idiom as ``_cycle_duration`` — name MUST NOT pre-apply
        # ``_seconds``; Prom appends it from ``unit="s"`` (see #417).
        _turn_duration = meter.create_histogram(
            "agentpy_turn_duration",
            description="LLM turn wallclock duration",
            unit="s",
        )
        _turn_tool_calls = meter.create_histogram(
            "agentpy_turn_tool_calls",
            description="tool calls per LLM turn",
        )
        _turn_tokens = meter.create_histogram(
            "agentpy_turn_tokens",
            description="tokens per LLM turn",
        )
    else:
        _verbose = False

    return True


def verbose_enabled() -> bool:
    """True iff base telemetry is on AND ``AGENTPY_TELEMETRY_VERBOSE`` is on."""
    return bool(_enabled and _verbose)


def record_cycle(status: str, duration_s: float) -> None:
    """Record a cycle completion. No-op when telemetry is disabled."""
    if not _enabled or _cycles is None:
        return
    try:
        _cycles.add(1, {"status": status})
        if _cycle_duration is not None:
            _cycle_duration.record(float(duration_s))
    except Exception:  # never let telemetry break the agent
        logger.debug("telemetry.record_cycle failed", exc_info=True)


def record_tokens(model: str, kind: str, n: int, backend: str | None = None) -> None:
    """Record token usage. No-op when telemetry is disabled.

    ``backend`` (e.g. ``"llamacpp"`` or ``"bedrock"``) is included as a label
    when provided so spend can be split by backend in Grafana.
    """
    if not _enabled or _tokens is None:
        return
    try:
        attrs = {"model": model, "kind": kind}
        if backend:
            attrs["backend"] = backend
        _tokens.add(int(n), attrs)
    except Exception:
        logger.debug("telemetry.record_tokens failed", exc_info=True)


def record_error(kind: str) -> None:
    """Record an error. No-op when telemetry is disabled."""
    if not _enabled or _errors is None:
        return
    try:
        _errors.add(1, {"kind": kind})
    except Exception:
        logger.debug("telemetry.record_error failed", exc_info=True)


def record_turn(
    role: str,
    duration_s: float,
    tool_calls: int,
    in_tokens: int,
    out_tokens: int,
    model: str,
) -> None:
    """Record per-turn metrics. No-op unless verbose telemetry is enabled."""
    if not verbose_enabled() or _turns is None:
        return
    try:
        attrs = {"role": role, "model": model}
        _turns.add(1, attrs)
        if _turn_duration is not None:
            _turn_duration.record(float(duration_s), attrs)
        if _turn_tool_calls is not None:
            _turn_tool_calls.record(int(tool_calls), attrs)
        if _turn_tokens is not None:
            _turn_tokens.record(int(in_tokens), {**attrs, "kind": "input"})
            _turn_tokens.record(int(out_tokens), {**attrs, "kind": "output"})
    except Exception:
        logger.debug("telemetry.record_turn failed", exc_info=True)


def shutdown() -> None:
    """Flush and shut down the MeterProvider if one was created."""
    global _provider
    if _provider is None:
        return
    import step_trace
    if step_trace.TRACE.on:
        step_trace.TRACE.stop()
        step_trace.TRACE.flush(timeout=2)
    try:
        def _do_shutdown():
            try:
                _provider.shutdown()
            except Exception:
                logger.debug("telemetry.shutdown failed", exc_info=True)

        t = threading.Thread(target=_do_shutdown, daemon=True)
        t.start()
        t.join(timeout=2.0)
    except Exception:
        logger.debug("telemetry.shutdown failed", exc_info=True)
    finally:
        _provider = None


def record_tool_call(name: str) -> None:
    """Record a tool call by name. No-op when telemetry is disabled."""
    if not _enabled or _tool_calls is None:
        return
    try:
        _tool_calls.add(1, {"tool": name})
    except Exception:
        logger.debug("telemetry.record_tool_call failed", exc_info=True)

def record_tool_error(name: str, kind: str) -> None:
    """Record a tool error by name and kind. No-op when telemetry is disabled."""
    if not _enabled or _tool_errors is None:
        return
    try:
        _tool_errors.add(1, {"tool": name, "kind": kind})
    except Exception:
        logger.debug("telemetry.record_tool_error failed", exc_info=True)

def record_malformed_call(tool: str, outcome: str) -> None:
    """Record a garbled tool call: "repaired" (it ran), "dropped" (refused with an error) or
    "cut_off" (the reply ended inside it). Pass a known tool name, never text from the model.
    No-op when telemetry is disabled."""
    if not _enabled or _malformed_calls is None:
        return
    try:
        _malformed_calls.add(1, {"tool": tool, "outcome": outcome})
    except Exception:
        logger.debug("telemetry.record_malformed_call failed", exc_info=True)

def record_hallucination() -> None:
    """Record a hallucination guard firing. No-op when telemetry is disabled."""
    if not _enabled or _hallucinations is None:
        return
    try:
        _hallucinations.add(1)
    except Exception:
        logger.debug("telemetry.record_hallucination failed", exc_info=True)

def record_summary() -> None:
    """Record a context summarization event. No-op when telemetry is disabled."""
    if not _enabled or _summaries is None:
        return
    try:
        _summaries.add(1)
    except Exception:
        logger.debug("telemetry.record_summary failed", exc_info=True)

def record_patch_event(name: str, kind: str = "fired", value: int = 1) -> None:
    """Record a Tier 1-4 defensive patch firing.

    Args:
        name: patch identifier (e.g. "harmony_reject", "dedup", "write_loop",
              "stall_abort", "think_launder", "indent_guard", "schema_warning",
              "bootstrap_create", "summary_gate", "edit_nudge").
        kind: "fired" (the patch took action), "rejected" (the patch refused a
              call), "skipped" (the patch would have fired but a gate prevented
              it — useful for utilization-gated patches), "created" (a side
              effect was produced, e.g. bootstrap placeholder), "saved" (the
              patch averted work, e.g. dedup cache hit).
        value: count to add (default 1; pass token-savings estimates as larger
              numbers if the operator cares about magnitude over count).

    No-op when telemetry is disabled.
    """
    if not _enabled or _patch_events is None:
        return
    try:
        _patch_events.add(value, {"name": name, "kind": kind})
    except Exception:
        logger.debug("telemetry.record_patch_event failed", exc_info=True)

def record_context_size(size: int) -> None:
    """Record current context window size. No-op when telemetry is disabled."""
    if not _enabled or _context_size is None:
        return
    try:
        _context_size.record(int(size))
    except Exception:
        logger.debug("telemetry.record_context_size failed", exc_info=True)
