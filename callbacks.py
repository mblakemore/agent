"""
Callback interface for the agent loop.

Separates the loop from the UI layer so the same loop can drive a plain
terminal, a richer prompt_toolkit TUI, or a silent automation host. The
`NullCallbacks` class is the canonical interface and does nothing; each
subclass overrides what it wants to render.

Rules (see plan/ui-upgrade-from-llmbox-cli.md § 7):
  * `log` is separate from callbacks — logs are full-fidelity, callbacks are
    presentation only (invariants D12).
  * No callback other than `check_cancelled()` may raise. The loop wraps
    every invocation in `_safe_cb` which catches and logs exceptions.
  * Callbacks are a keyword-only argument to `run_agent_single()` and are
    passed into `run_agent_interactive()`; the default is `TerminalCallbacks()`.
"""

from __future__ import annotations

import shutil
import textwrap
import sys
from collections import deque
from typing import Any, Optional

import activity
import paint
import theme
import transcript


# ── Null interface ──────────────────────────────────────────────────────

class NullCallbacks:
    """No-op base class. Every method is a stub that can be overridden.

    Subclasses should call `super().__init__()` if they add state so a
    future base-class initializer can run.
    """

    def __init__(self):
        pass

    # --- cancellation --------------------------------------------------
    def check_cancelled(self) -> None:
        return None

    # --- session lifecycle ---------------------------------------------
    def on_session_start(self, info: dict) -> None:
        return None

    def on_boot_progress(self, message: str) -> None:
        """Pre-banner status line (e.g. 'checking main backend …').

        Emitted while backend health probes run, before on_session_start
        renders the banner. TerminalCallbacks erases these lines when the
        banner is ready.
        """
        return None

    def on_cycle_bumped(self, old: int, new: int) -> None:
        return None

    def on_continue_resumed(self, turn: int, messages: int) -> None:
        return None

    def on_continue_none(self) -> None:
        return None

    def on_repeat_run_start(self, label: str) -> None:
        return None

    def on_repeat_done(self, runs: int) -> None:
        return None

    # --- user input ----------------------------------------------------
    def on_user_message(self, text: str) -> None:
        return None

    def on_file_attached(self, header: str) -> None:
        return None

    # --- LLM API lifecycle ---------------------------------------------
    def on_api_retry(self, error: str, attempt: int, max_attempts: int, delay: float) -> None:
        return None

    # --- assistant output ----------------------------------------------
    def on_stream_chunk(self, text: str) -> None:
        return None

    def on_assistant_text(self, text: str) -> None:
        return None

    def on_thinking(self, text: str) -> None:
        """The model's thinking, once it is complete and before what it led to."""
        return None

    def on_reply(self, text: str, calls: list) -> None:
        """The whole reply with the [(name, args)] of its tool calls, before they run."""
        return None

    def on_user_heard(self) -> None:
        """What the user typed was just added to what the model reads."""
        return None

    def on_run_end(self) -> None:
        """The agent has answered, or was stopped, and waits for the next message."""
        return None

    # --- tool loop -----------------------------------------------------
    def on_tool_batch_start(self, count: int) -> None:
        return None

    def on_tool_start(self, name: str, args: dict) -> None:
        return None

    def on_tool_result(self, name: str, args: dict, result: str, is_error: bool) -> None:
        return None

    def on_tool_skip(self, name: str, count: int) -> None:
        return None

    # --- summarization -------------------------------------------------
    def on_summarizer_status(self, status: str, detail: str) -> None:
        return None

    def on_summary_start(self, count: int) -> None:
        return None

    def on_summary_done(self) -> None:
        return None

    def on_summary_ready(self) -> None:
        return None

    # --- recovery / guards (agent-specific, per D2) --------------------
    def on_forced_think(self, tool_name: str, count: int) -> None:
        return None

    def on_tool_recovery(self, name: str, attempt: int) -> None:
        return None

    def on_auto_nudge(self, n: int, max_n: int) -> None:
        return None

    def on_hallucination_stripped(self, kind: str) -> None:
        return None

    def on_text_loop_detected(self, count: int) -> None:
        return None

    def on_overtime(self, reason: str) -> None:
        return None

    def on_context_recovery(self) -> None:
        return None

    # --- errors / status -----------------------------------------------
    def on_notice(self, level: str, msg: str) -> None:
        """Low-stakes status messages that don't warrant a typed hook."""
        return None

    def on_error(self, msg: str) -> None:
        return None

    def on_cancelled(self, where: str) -> None:
        return None


# ── Terminal implementation ────────────────────────────────────────────

_COMPACT_LIMIT_DEFAULT = 400  # chars shown per tool result when compact
_FILE_LINES = 14              # rows of a read_file result shown in colour, its header included
_THINKING_LINES = 3           # rows of the model's thinking shown per turn when not verbose
_TTY_ARG_BUDGET = 50          # chars per argument value on a terminal — keeps the line scannable
_PIPED_ARG_BUDGET = 4000      # ...and when piped, where the reader is a log and wants the call


def _nplural(n: int, singular: str, plural: str) -> str:
    """Return 'N singular' when n==1, else 'N plural' — proper English count phrase."""
    return f"{n} {singular}" if n == 1 else f"{n} {plural}"


class TerminalCallbacks(NullCallbacks):
    """Plain-terminal UI. Aurora colors via theme.py, NO_COLOR-safe.

    State:
      verbose          — when True, tool results and reasoning print in full;
                         when False, long results are truncated to ~400 chars.
      tool_history     — deque of (name, args, result, is_error) tuples for /tools.
      _last_was_stream — set True after on_stream_chunk so on_assistant_text
                         doesn't double-print.
    """

    def __init__(self, *, verbose: bool = False, tool_history_size: int = 50,
                 compact_limit: int = _COMPACT_LIMIT_DEFAULT):
        super().__init__()
        self.verbose = verbose
        self.compact_limit = compact_limit
        self.tool_history: deque = deque(maxlen=tool_history_size)
        self._last_was_stream = False
        # Boot-progress lines printed before the banner. Bumped by the
        # caller (agent.py) for the pre-import "starting agent…" line, then
        # incremented by each on_boot_progress emit. on_session_start
        # erases all of them via cursor_up_clear before drawing the banner.
        self._boot_lines_printed = 0
        # An exec_command line waiting for its OK (on_tool_result); whatever prints first
        # sends it out without one.
        self._held_call = None

    # -- helpers --------------------------------------------------------

    def _print(self, text: str = "", end: str = "\n") -> None:
        self._release_call()
        print(text, end=end, flush=True)

    def _release_call(self, outcome: str = "") -> bool:
        """Print the held exec_command line, with ``outcome`` at its end. False: none held."""
        line, self._held_call = self._held_call, None
        if line is None:
            return False
        self._print(f"{theme.CLEAR_LINE}{self._fit_line(line + ('  ' + outcome if outcome else ''))}")
        return True

    def _note(self, text: str) -> None:
        self._print(theme.dim(f"  {text}"))

    def _fit_line(self, line: str) -> str:
        """Middle-truncate a status/tool line to the terminal width on a TTY.

        Keeps the head and tail visible instead of letting the terminal
        hard-wrap. Piped output (NO_COLOR / non-TTY) is returned untouched —
        log files want the full line.
        """
        if theme._no_color():
            return line
        cols = shutil.get_terminal_size((80, 24)).columns
        fitted = theme.truncate_middle(line, cols - 1)
        transcript.note_fit(fitted, line)     # a resize reprint re-fits it
        return fitted

    def _call_line(self, name: str, args: dict, budget: int) -> str:
        parts = None
        if isinstance(args, dict):
            parts = [(k, r if len(r) <= budget else r[:budget] + "…") for k, r in
                     ((k, repr(v)) for k, v in args.items())]
        return paint.call(name, parts, self._compact_args(args, budget))

    def _compact_args(self, args: dict, max_val: int = 50) -> str:
        if not isinstance(args, dict):
            return str(args)[:max_val]
        parts = []
        for k, v in args.items():
            r = repr(v)
            if len(r) > max_val:
                r = r[:max_val] + "…"
            parts.append(f"{k}={r}")
        return ", ".join(parts)

    # -- session lifecycle ----------------------------------------------

    def on_boot_progress(self, message: str) -> None:
        # One row each: the banner erases as many rows as there were lines.
        room = max(20, shutil.get_terminal_size((80, 24)).columns - 3)
        if len(message) > room:
            message = message[:room // 2] + "…" + message[-(room - room // 2 - 1):]
        self._print(theme.dim(f"  {message}"))
        self._boot_lines_printed += 1

    def on_session_start(self, info: dict) -> None:
        if transcript.views() is not None:
            import chat_view
            with transcript.only("chat"):
                sys.stdout.write(theme.cursor_up_clear(self._boot_lines_printed))
                print(chat_view.ChatView.banner(info), flush=True)
            with transcript.only("details"):
                self._session_banner(info)
            return
        self._session_banner(info)

    def _session_banner(self, info: dict) -> None:
        # Erase pre-banner boot-progress lines so the banner shows clean.
        # cursor_up_clear() is a no-op when piping (NO_COLOR / non-TTY), so
        # CICD logs see all the lines plus the banner — only interactive
        # TTY callers get the cursor jump.
        if self._boot_lines_printed > 0:
            import sys as _sys
            _sys.stdout.write(theme.cursor_up_clear(self._boot_lines_printed))
            _sys.stdout.flush()
            self._boot_lines_printed = 0
        bar = theme.c(theme.CHROME, "─" * 60)
        version = info.get("version", "")
        sha = info.get("sha", "")
        ver_suffix = f" v{version}" if version else ""
        if sha:
            ver_suffix += theme.dim(f" ({sha})")
        title = theme.c(theme.HEADING, "agent", bold=True) + ver_suffix
        self._print(bar)
        self._print(title)
        self._print(bar)

        # Endpoint URLs are deliberately not printed so private gateways /
        # localhost don't leak into screenshots or logs; they stay in the
        # debug log only.

        # Main indicator — kind tag ([aws]/[llamacpp]/...) + model, no URL.
        ok = info.get("api_ok", False)
        detail = info.get("api_detail", "")
        model = info.get("model", "")
        kind = info.get("main_kind", "")
        tag = f"[{kind}]  " if kind else ""
        if ok:
            main_line = theme.c(theme.GOOD, f"● main   ") + f"{tag}{model}"
        else:
            main_line = theme.c(theme.WARN, f"⚠ main   ") + f"{tag}{detail}"
        self._print(main_line)

        # Summary indicator (single line; silent when summary is disabled)
        if info.get("summary_enabled"):
            s_ok = info.get("summary_ok", False)
            s_model = info.get("summary_model", "")
            s_kind = info.get("summary_kind", "")
            s_detail = info.get("summary_detail", "")
            s_tag = f"[{s_kind}]  " if s_kind else ""
            if s_ok:
                sum_line = theme.c(theme.GOOD, f"● summary") + f" {s_tag}{s_model}"
            else:
                sum_line = theme.c(theme.WARN, f"⚠ summary") + f" {s_tag}{s_detail} — falling back to main"
            self._print(sum_line)

        # Advisor row — the consulted heavyweight tier. Only shown when
        # configured (a healthy advisor got no line at all before, stress
        # test 2026-08-16); ⚠ when configured-but-unreachable so its absence
        # from escalation is visible, not silent.
        if info.get("advisor_enabled"):
            a_detail = info.get("advisor_detail", "")
            a_kind = info.get("advisor_kind", "")
            a_model = info.get("advisor_model", "")
            a_tag = f"[{a_kind}]  " if a_kind else ""
            if info.get("advisor_ok"):
                # The same shape as the rows above: kind tag + model. The probe's detail
                # is a bare "ok" for a healthy advisor; it shows only when the model
                # is not known (an older probe that put the endpoint in the detail).
                shown = a_model or a_detail
                self._print(theme.c(theme.GOOD, "● advisor") + f" {a_tag}{shown}")
            else:
                self._print(theme.c(theme.WARN, "⚠ advisor")
                            + f" {a_tag}{a_detail} — consult_advisor unloaded")
        self._print("")

    def on_summarizer_status(self, status: str, detail: str) -> None:
        # Online case is already rendered in on_session_start; only
        # surface regressions (unhealthy / offline) here so the banner
        # stays tidy.
        if status == "online":
            return
        msg = {
            "unhealthy": "[summary model unhealthy, using main model]",
            "offline":   "[summary model offline, using main model]",
        }.get(status, f"[summary status: {status}]")
        self._note(msg)

    def on_cycle_bumped(self, old: int, new: int) -> None:
        self._print(f"  [auto-increment: cycle {old} already committed → starting cycle {new}]")

    def on_continue_resumed(self, turn: int, messages: int) -> None:
        self._print(f"  [continuing from turn {turn} with {messages} messages]")

    def on_continue_none(self) -> None:
        self._print("  [no checkpoint found — starting fresh]")

    def on_repeat_run_start(self, label: str) -> None:
        bar = theme.c(theme.CHROME, "─" * 60)
        title = theme.c(theme.HEADING, label, bold=True)
        self._print(f"\n{bar}\n{title}\n{bar}")

    def on_repeat_done(self, runs: int) -> None:
        self._print(f"\n\nStopped after {_nplural(runs, 'run', 'runs')}.")

    # -- user input -----------------------------------------------------

    def on_user_message(self, text: str) -> None:
        self._print(theme.c(theme.GOOD, "You:") + f" {text}")

    def on_file_attached(self, header: str) -> None:
        self._note(header)

    # -- LLM retries ----------------------------------------------------

    def on_api_retry(self, error: str, attempt: int, max_attempts: int, delay: float) -> None:
        self._note(f"[LLM error: {error} — retry {attempt}/{max_attempts} in {delay}s]")

    # -- assistant output -----------------------------------------------

    def on_stream_chunk(self, text: str) -> None:
        self._release_call()
        self._last_was_stream = True
        print(text, end="", flush=True)

    def on_assistant_text(self, text: str) -> None:
        # Streamed assistant text has already been printed chunk-by-chunk;
        # this hook is called at end-of-turn for completeness but must not
        # re-emit text when the stream was live.
        if self._last_was_stream:
            self._last_was_stream = False
            return
        if text:
            md = paint.Markdown()
            self._print("\n".join(md.line(row) for row in text.split("\n")))

    def on_thinking(self, text: str) -> None:
        # For the person watching: a pipe or a log gets it only with --verbose (a sub-agent's
        # output is read by another model), and the session log has it anyway.
        if not self.verbose and not sys.stdout.isatty():
            return
        text = "".join(ch for ch in theme.strip_ansi(text) if ch >= " " or ch in "\n\t").strip()
        if not text:
            return
        width = max(20, shutil.get_terminal_size((80, 24)).columns - 5)
        if self.verbose:
            lines = [row for para in text.splitlines() for row in textwrap.wrap(para, width) or [""]]
        else:
            flat = " ".join(text.split())
            lines = textwrap.wrap(flat, width)
            if len(lines) > _THINKING_LINES:
                lines = lines[:_THINKING_LINES]
                more = len(flat) - len(" ".join(lines))
                lines.append(f"… ({more:,} more characters — /verbose for full)")
        for i, line in enumerate(lines):
            mark = "  " + theme.c(paint.LILAC, "✻") + " " if i == 0 else "    "
            self._print(f"{theme.CLEAR_LINE if i == 0 else ''}{mark}{theme.dim(line)}")

    # -- tool loop ------------------------------------------------------

    def on_tool_batch_start(self, count: int) -> None:
        self._print("\n" + theme.c(paint.SLATE, f"Executing {_nplural(count, 'tool call', 'tool calls')}..."))

    def on_tool_start(self, name: str, args: dict) -> None:
        # A terminal wants a scannable line; a capture file wants the whole call. `_fit_line`
        # already draws that distinction for line WIDTH — this draws it for argument VALUES,
        # which is where the information actually is. At the 50-char terminal budget every
        # non-trivial shell command truncates mid-argument: measured on one 38-call session,
        # 38 of 38 `exec_command` lines ended in an ellipsis, so a saved transcript could not
        # answer "what did this run actually do?" afterwards. Truncation here is not gated on
        # --verbose either, so there was no way to ask for the full call.
        budget = _PIPED_ARG_BUDGET if theme._no_color() else _TTY_ARG_BUDGET
        if name == "exec_command" and not theme._no_color():
            # The command is what the line is for: it gets the width, less room for the ends.
            budget = max(budget, shutil.get_terminal_size((80, 24)).columns - 36)
        line = self._call_line(name, args, budget)
        if name == "exec_command" and not self.verbose and not theme._no_color():
            self._release_call()
            self._held_call = line      # the result follows at once and ends the line
            return
        self._print(f"{theme.CLEAR_LINE}{self._fit_line(line)}")

    def on_tool_result(self, name: str, args: dict, result: str, is_error: bool) -> None:
        # D12 invariant: this callback only styles output. The raw `result`
        # string has already been logged and appended to the conversation
        # history by the loop; compacting here never touches either.
        self.tool_history.append((name, dict(args) if isinstance(args, dict) else args,
                                  result, is_error))

        # Collapse exec_command output to a terse "OK" once the command actually
        # ran (unless verbose). `is_error` is True only for tool-level failures
        # (result starts with "Error:", e.g. no usable bash) — those still print.
        # A non-zero *exit code* is NOT an error here: a `cmd && other` chain
        # where a trailing sub-command fails (exit=1) is still a successful run,
        # and the assistant sees the full output via history. `/verbose` shows
        # everything.
        if not self.verbose and name == "exec_command" and not is_error:
            if theme._no_color():
                self._print("    OK")
                return
            ran = activity.STATE["last_tool_s"] if (activity.STATE["last_tool"] or ("",))[0] == name else None
            end = paint.outcome(result, ran)
            if not self._release_call(end):
                self._print(f"    {end}")
            return

        changed = None if is_error else paint.change(result, args, None if self.verbose else paint.DIFF_LINES)
        if not is_error:
            result = paint.shorten(name, result)
        if changed is not None:
            display = changed
        elif self.verbose or len(result) <= self.compact_limit:
            display = result if is_error else paint.result(name, args, result)
        else:
            head = head_shown = result[: self.compact_limit]
            cut = len(head)
            if not is_error and not theme._no_color():
                if "\n" in head[self.compact_limit // 2:]:
                    head = head[:head.rindex("\n")]         # whole lines
                if name == "read_file":
                    # Coloured before it is cut: a docstring's end may be below the cut.
                    rows = result.split("\n")
                    n = max(_FILE_LINES, head.count("\n") + 1)
                    head = "\n".join(rows[:n])
                    head_shown = "\n".join(paint.result(name, args, result).split("\n")[:n])
                else:
                    head_shown = paint.result(name, args, head)
                cut = len(head)
            display = head_shown
            if cut < len(result):
                display += theme.dim(f"\n    … [truncated {len(result) - cut} chars — /verbose for full]")

        color = theme.ERR if is_error else None
        label = "Result:" if color else theme.c(paint.SLATE, "Result:")
        text = f"    {label} {theme.c(color, display) if color else display}"
        if not self.verbose:
            # Compact mode: fit each physical line to the terminal width so a
            # single long line (minified JSON, one-line command output) can't
            # dominate the screen. Verbose mode wraps naturally — the operator
            # asked for everything.
            rows = text.split("\n")
            if not theme._no_color() and name != "read_file":
                # Under their call; read_file's rows have their line numbers there already.
                rows = rows[:1] + [ln if ln.startswith("    ") else "    " + ln for ln in rows[1:]]
            text = "\n".join(self._fit_line(ln) for ln in rows)
        self._print(text)

    def on_tool_skip(self, name: str, count: int) -> None:
        self._print(f"  [skipping — {name} failed {count} times]")

    # -- guards ---------------------------------------------------------

    def on_forced_think(self, tool_name: str, count: int) -> None:
        self._print(f"  [loop detected on {tool_name} x{count} — forcing think]")

    def on_tool_recovery(self, name: str, attempt: int) -> None:
        self._note(f"[tool recovery: {name} attempt {attempt}]")

    def on_auto_nudge(self, n: int, max_n: int) -> None:
        self._note(f"[auto-nudge {n}/{max_n}]")

    def on_hallucination_stripped(self, kind: str) -> None:
        if kind == "file_read":
            self._print("  [hallucinated file read detected, correcting]")
        elif kind == "text_only":
            self._print("  [text-only response stripped, retrying]")

    def on_text_loop_detected(self, count: int) -> None:
        self._print(f"  [text loop detected — same output x{count}, stopping]")

    def on_overtime(self, reason: str) -> None:
        if reason == "text_only":
            self._print("  [overtime + no tool use — ending cycle]")
        elif reason == "repeated_result":
            self._print("  [overtime + repeated result — ending cycle]")

    def on_context_recovery(self) -> None:
        self._note("[context overflow — trimming and retrying]")

    # -- summarization --------------------------------------------------

    def on_summary_start(self, count: int) -> None:
        if count > 0:
            self._note(f"[summarizing {count} messages...]")
        else:
            self._note("[summary too long, condensing...]")

    def on_summary_done(self) -> None:
        self._note("[summary updated]")

    def on_summary_ready(self) -> None:
        self._note("[summary ready]")

    # -- errors / status ------------------------------------------------

    def on_notice(self, level: str, msg: str) -> None:
        # Levels own presentation; callers pass PLAIN text (design system
        # § 2.6 — pre-colored text through this channel double-styles).
        if level == "warn":
            self._print(theme.c(theme.WARN, f"  {msg}"))
        elif level == "success":
            self._print(theme.c(theme.GOOD, f"  {msg}"))
        else:
            self._note(msg)

    def on_error(self, msg: str) -> None:
        self._print(theme.c(theme.ERR, msg))

    def on_cancelled(self, where: str) -> None:
        # Two blank lines after the banner so the next prompt is not jammed
        # up against it (the cancelled turn printed no closing whitespace).
        self._print(theme.c(theme.WARN, f"\n[cancelled — {where}]") + "\n\n")

    # -- /tools viewer --------------------------------------------------

    def render_tools(self, limit: Optional[int] = None) -> str:
        if not self.tool_history:
            return "No tool calls yet."
        total = len(self.tool_history)
        if limit is None:
            tail = list(self.tool_history)
            header = f"All {_nplural(total, 'tool call', 'tool calls')}:"
        else:
            shown = min(limit, total)
            tail = list(self.tool_history)[-limit:]
            header = f"Last {shown} of {_nplural(total, 'tool call', 'tool calls')}:"
        lines = [theme.c(theme.HEADING, header)]
        for i, (name, args, result, is_error) in enumerate(tail, 1):
            marker = theme.c(theme.ERR, "✗") if is_error else theme.c(theme.GOOD, "●")
            head = result.split("\n", 1)[0][:120]
            lines.append(f"  {marker} {i}. {name}({self._compact_args(args, 40)})")
            lines.append(theme.dim(f"      → {head}"))
        return "\n".join(lines)


# ── helper: safe invocation ────────────────────────────────────────────

def safe_cb(cb: NullCallbacks, method: str, *args, log=None, **kwargs) -> Any:
    """Invoke a callback method, swallowing any exception.

    The loop must never crash because of a buggy UI hook. If a method is
    missing (e.g., third-party subclass diverged from this interface),
    that is also treated as a no-op.
    """
    fn = getattr(cb, method, None)
    if fn is None:
        return None
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        if log is not None:
            try:
                log.exception("Callback %s raised: %s", method, e)
            except Exception:
                pass
        return None
