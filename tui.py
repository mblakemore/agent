"""
prompt_toolkit-based TUI front-end for the interactive agent.

This is the default interactive front-end — `main()` instantiates a
`TuiSession` whenever it enters an interactive loop unless the caller
passes `--no-tui`. `prompt_toolkit` itself is an optional runtime
dependency: if the import fails at module load time, `_AVAILABLE` is
set to `False` and `main()` falls back to a plain `input()` prompt
with a one-line notice. A caller that bypasses that fallback and
instantiates `TuiSession()` directly while `prompt_toolkit` is missing
gets a clean `ImportError` from the stub class below.

Design notes (see plan/ui-upgrade-from-llmbox-cli.md § Phase 3):
  * TuiSession owns the PromptSession and bottom toolbar. It holds
    references to mutable loop state (history, summary_state, config)
    so the toolbar renders live values on every keystroke.
  * LlmboxCompleter completes slash commands and @path references.
  * Enter submits, Ctrl+N inserts a literal newline.
  * TuiCallbacks inherits from TerminalCallbacks so D12 invariants
    (raw result_str in tool_history, compaction for display only) are
    unchanged between plain and TUI runs.
  * cancel.set_tui_mode is flipped True only while TuiSession.prompt()
    is active — the agent's cbreak monitor stays live during streaming
    so double-escape still cancels ongoing turns.
"""

from __future__ import annotations

import html
import os
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Callable

import cancel
import spinner as _spinner
import auto_update
import paint
import step_trace
import telemetry
import theme as _theme
import transcript
from callbacks import TerminalCallbacks


# Thread-local flag: True on a thread while its TuiSession.prompt() is
# actively blocked reading user input. Read from TuiCallbacks._print so
# that a background-thread print (e.g. on_summary_ready from the async
# summarizer) can wrap itself in patch_stdout only when it would otherwise
# corrupt the rendered prompt. If a hook fires on a thread that never
# entered prompt(), the flag is False and no wrapping is needed — that
# thread doesn't own the terminal anyway.
_prompt_active = threading.local()

# Sentinel returned by TuiSession.prompt() when an idle prompt was woken by a
# background monitor (rather than by the user typing). The caller detects it by
# identity and drains the monitor bus instead of treating it as typed input.
MONITOR_WAKE = object()


def _prompt_is_active() -> bool:
    return getattr(_prompt_active, "on", False)


def _fit_bar(hints, model, room):
    """The key hints and the model name that fit in ``room`` columns: on a narrow terminal the
    hints that can wait go first, then the middle of the name."""
    hints = [h for h in hints if h]

    def text():
        return "  │  ".join(hints) + " " if hints else ""
    for least in ("F4", "F3", "F2"):
        if len(text()) + len(model) <= room:
            break
        hints = [h for h in hints if not h.startswith(least)]
    keep = max(12, room - len(text()))
    if len(model) > keep:
        model = model[:keep // 2] + "…" + model[-(keep - keep // 2 - 1):]
    for least in ("/help", "esc"):
        if len(text()) + len(model) <= room:
            break
        hints = [h for h in hints if not h.startswith(least)]
    return text(), model


def _shorten_cwd(path: str) -> str:
    """Shorten `path` for display in the toolbar.

    1. If a top-level symlink (e.g. `/droid` → `/mnt/droid`) covers the
       path, prefer the symlinked form — `/path/to/x` reads cleaner
       than `/path/to/x`.
    2. Collapse `$HOME` to `~`.
    """
    try:
        candidates = []
        for name in os.listdir("/"):
            entry = "/" + name
            try:
                if not os.path.islink(entry):
                    continue
                target = os.path.realpath(entry)
            except OSError:
                continue
            if path == target or path.startswith(target + os.sep):
                candidates.append((entry, target))
        if candidates:
            entry, target = max(candidates, key=lambda et: len(et[1]))
            path = entry + path[len(target):]
    except OSError:
        pass
    home = os.path.expanduser("~")
    if path == home or path.startswith(home + os.sep):
        path = "~" + path[len(home):]
    return path


try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.completion import Completer, Completion, PathCompleter
    from prompt_toolkit.document import Document
    from prompt_toolkit.formatted_text import HTML
    from prompt_toolkit.history import InMemoryHistory
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.output.color_depth import ColorDepth
    from prompt_toolkit.styles import Style
    _AVAILABLE = True
    _IMPORT_ERROR: Exception | None = None
except ImportError as _e:
    _AVAILABLE = False
    _IMPORT_ERROR = _e


# Aurora palette restated as hex — prompt_toolkit has its own style system,
# so we can't reuse theme.py's ANSI escapes directly.
_VIOLET_HEX = "#7b4dff"
_SKY_HEX    = "#35c2f5"
_MINT_HEX   = "#5fffb0"
_AMBER_HEX  = "#ffbe3d"
_ROSE_HEX   = "#ff4d6d"

# Bottom-toolbar palette — dark neutral background with high-contrast text.
# Using a flat dark-gray / off-white pair gives uniform readability regardless
# of terminal theme, and avoids the low-contrast sky+violet clash.
_BAR_BG_HEX = "#0d0d0d"
_BAR_BG2_HEX = "#000000"
_BAR_FG_HEX = "#a8a8a8"

_SLASH_COMMANDS: list[tuple[str, str]] = [
    ("/help",    "show available commands"),
    ("/clear",   "clear conversation history"),
    ("/context", "show current context usage"),
    ("/model",   "pick a different model"),
    ("/system",  "show, set or clear your own system prompt"),
    ("/telemetry", "what is sent where; steps on|off sends every step"),
    ("/autoupdates", "automatic updates: on|off, every 6h, restart on|off"),
    ("/view",    "switch between the chat and every step in detail (F5)"),
    ("/verbose", "toggle compact/full tool output"),
    ("/tools",   "show buffered tool calls — /tools N or /tools all"),
]


def _last_at_ref(text: str) -> int | None:
    """Return index of the last `@` that could start a file ref, else None.

    A valid `@ref` is preceded by whitespace or BOL and has no whitespace
    after it up to the cursor — same rule as agent._FILE_REF.
    """
    i = text.rfind("@")
    if i < 0:
        return None
    if i > 0 and not text[i - 1].isspace():
        return None
    if any(ch.isspace() for ch in text[i + 1:]):
        return None
    return i


# ── prompt_toolkit-dependent symbols ──────────────────────────────────
# Only defined when the package imports cleanly; the stubs at the bottom
# take over otherwise so `from tui import TuiSession` always works.

if _AVAILABLE:

    def _build_style() -> Style:
        return Style.from_dict({
            "prompt":                             f"{_VIOLET_HEX} bold",
            "prompt-spinner":                     f"{_MINT_HEX}",
            "prompt-cancelling":                  f"{_AMBER_HEX}",
            # prompt_toolkit prepends `class:prompt ` (violet bold) to EVERY
            # message fragment, so these must override explicitly — an
            # empty-style fragment is violet, not neutral (field report
            # 2026-08-13: streamed text rendered in the pulse start color).
            "prompt-stream":                      "default nobold",
            "prompt-status":                      f"{_BAR_FG_HEX} nobold",
            # The accepted line's You: — mint, third stop of the aurora
            # family (You: violet, Assistant: sky), so history reads apart
            # from the live prompt at a glance.
            "prompt-history":                     f"{_MINT_HEX} nobold",
            "bottom-toolbar":                     f"bg:{_BAR_BG_HEX} {_BAR_FG_HEX} noreverse",
            "bottom-toolbar.cwd":                 f"bg:{_BAR_BG_HEX} {_BAR_FG_HEX} bold",
            "bottom-toolbar.sep":                 f"bg:{_BAR_BG_HEX} {_BAR_FG_HEX}",
            "bottom-toolbar.model":               f"bg:{_BAR_BG_HEX} {_BAR_FG_HEX}",
            "bottom-toolbar.msgs":                f"bg:{_BAR_BG_HEX} {_BAR_FG_HEX}",
            "bottom-toolbar.ctx":                 f"bg:{_BAR_BG_HEX} {_BAR_FG_HEX}",
            "bottom-toolbar.verbose-on":          f"bg:{_BAR_BG_HEX} {_BAR_FG_HEX}",
            "bottom-toolbar.verbose-off":         f"bg:{_BAR_BG_HEX} {_BAR_FG_HEX}",
            "frame.border":                       f"{_VIOLET_HEX}",
            "frame.label":                        f"{_MINT_HEX} bold",
            "message-hint":                       f"bg:{_BAR_BG_HEX} {_BAR_FG_HEX}",
            "completion-menu.completion":         f"bg:{_VIOLET_HEX} #ffffff",
            "completion-menu.completion.current": f"bg:{_MINT_HEX} #000000 bold",
        })


    class LlmboxCompleter(Completer):
        """Slash-command + @path completer."""

        def __init__(self) -> None:
            self._path = PathCompleter(expanduser=True)

        def get_completions(self, document: Document, complete_event):
            text = document.text_before_cursor

            # Slash command at start of line — match prefix case-insensitively
            # so `/HELP`, `/HeLp`, `/h` all complete to the canonical `/help`.
            if text.startswith("/") and " " not in text:
                lower = text.lower()
                for cmd, desc in _SLASH_COMMANDS:
                    if cmd.startswith(lower):
                        yield Completion(
                            cmd,
                            start_position=-len(text),
                            display=cmd,
                            display_meta=desc,
                        )
                return

            # @path ref — defer to PathCompleter on a sub-document.
            at = _last_at_ref(text)
            if at is not None:
                prefix = text[at + 1:]
                sub = Document(text=prefix, cursor_position=len(prefix))
                for comp in self._path.get_completions(sub, complete_event):
                    yield comp


    # Double-press window for the cancel key. Generous enough to absorb the
    # parser's escape-flush delay (ttimeoutlen, tuned to 0.2s below): the
    # second physical ESC surfaces as a key up to one flush interval after
    # the first, so the observed gap between handler calls exceeds the gap
    # between keypresses.
    _CANCEL_WINDOW_S = 0.6

    def _build_key_bindings(
        enable_cancel: bool = False,
        on_cancel: Callable[[], None] | None = None,
        on_status: Callable[[], None] | None = None,
        on_ask: Callable[[], None] | None = None,
        on_last: Callable[[], None] | None = None,
        on_view: Callable[[], None] | None = None,
    ) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("enter")
        def _(event) -> None:
            event.current_buffer.validate_and_handle()

        @kb.add("c-n")
        def _(event) -> None:
            event.current_buffer.insert_text("\n")

        # The two status keys: F2 prints what the loop is doing from its own record,
        # F3 asks the summary model for a short read of the transcript tail. Both print
        # to the terminal only; the agent never sees either. They work while a turn runs
        # (a slash line typed then waits for the turn to end; these do not).
        if on_status is not None:
            @kb.add("f2")
            def _(event) -> None:
                on_status()

        if on_ask is not None:
            @kb.add("f3")
            def _(event) -> None:
                on_ask()

        if on_last is not None:         # F4: what the agent last wrote, over the whole screen
            @kb.add("f4")
            def _(event) -> None:
                on_last()

        if on_view is not None:         # F5: the chat, or every step in detail
            @kb.add("f5")
            def _(event) -> None:
                on_view()

        if enable_cancel:
            # Concurrent-input mode owns the keyboard continuously, so the
            # cbreak double-escape monitor is disabled (cancel.set_tui_mode);
            # cancellation must come from a binding here. The old
            # ("escape","escape") chord sat behind prompt_toolkit's
            # sequence-ambiguity timeout — the first ESC was held while PT
            # waited to see if a longer match followed, which made esc-esc
            # feel dead. Instead: an EAGER single-escape handler with its
            # own double-press window (mirrors cancel.py's cbreak monitor).
            # Fires the instant the second Escape key arrives. Trade-off,
            # documented: eager escape shadows meta-key (Alt-x) emacs
            # bindings inside the prompt; none are advertised in this UI.
            state = {"t": 0.0}

            @kb.add("escape", eager=True)
            def _(event) -> None:
                buf = event.current_buffer
                if getattr(buf, "complete_state", None) is not None:
                    # ESC while the completion menu is open keeps its
                    # conventional meaning: dismiss the menu, don't count
                    # toward a cancel.
                    buf.cancel_completion()
                    state["t"] = 0.0
                    return
                now = time.monotonic()
                if now - state["t"] <= _CANCEL_WINDOW_S:
                    state["t"] = 0.0
                    if on_cancel is not None:
                        on_cancel()
                    else:
                        cancel.request_cancel()
                else:
                    state["t"] = now

        return kb


    class TuiSession:
        """PromptSession wrapper with live bottom toolbar.

        Holds references to mutable loop state so the toolbar callback
        reflects the current model, message count, ctx% and verbose
        state on every keystroke without needing explicit refreshes.
        """

        # Sentinel prompt() returns when woken by a monitor (see wake()).
        WAKE = MONITOR_WAKE

        def __init__(
            self,
            *,
            history: list,
            summary_state: dict,
            config: dict,
            ctx_size: int,
            cb: TerminalCallbacks,
            estimate_tokens: Callable[[dict], int],
            enable_cancel_key: bool = False,
            status_text: Callable[[], str] | None = None,
            ask_status: Callable[[], str] | None = None,
        ) -> None:
            self.history = history
            # The status keys' sources: a cheap text of the loop's own record (F2) and
            # a question to the summary model (F3), each run off the key's thread.
            self._status_text = status_text
            self._ask_status = ask_status
            self._asking = threading.Lock()
            self.reading = False        # the F4 view is open
            self.waiting = 0            # messages typed while the agent works that it has not read yet
            self._switching = threading.Lock()
            self.summary_state = summary_state
            self.config = config
            self.ctx_size = ctx_size
            self.cb = cb
            self._estimate_tokens = estimate_tokens
            # Toolbar ctx% cache. Key is (len(history), len(summary_text)) —
            # cheap to compute, catches both "new message appended" and
            # "summary updated in place". The rare case where the summary
            # is rewritten to the same length shows a stale percentage for
            # exactly one keystroke — acceptable staleness.
            self._ctx_cache_key: tuple[int, int] | None = None
            self._ctx_cache_val: float = 0.0
            # Text captured from the buffer when interrupt_prompt() fires;
            # re-seeded as the next prompt's default so a half-typed line
            # survives a terminal borrow.
            self._resume_default: str = ""
            # True between an esc-esc press and the turn acknowledging the
            # cancel — the toolbar renders "⏳ cancelling…" so the operator
            # sees the intent registered even while a blocking tool takes a
            # second to notice the flag.
            self.cancelling = False

            self._session: PromptSession = PromptSession(
                message=self._prompt_message,
                multiline=False,
                key_bindings=_build_key_bindings(
                    enable_cancel=enable_cancel_key,
                    on_cancel=self._on_cancel_key,
                    on_status=self.show_status if status_text is not None else None,
                    on_ask=self.ask_status if ask_status is not None else None,
                    on_last=self.show_last_message,
                    on_view=self.switch_view,
                ),
                completer=LlmboxCompleter(),
                complete_while_typing=False,
                bottom_toolbar=self._toolbar,
                style=_build_style(),
                color_depth=ColorDepth.TRUE_COLOR,
                enable_history_search=True,
                history=InMemoryHistory(),
            )
            telemetry.on_change = auto_update.on_change = self._session.app.invalidate   # thread-safe; an idle bar redraws
            if enable_cancel_key:
                # Shorten the parser's lone-ESC flush so the double-press
                # lands fast (default 0.5s made even the eager binding lag).
                try:
                    self._session.app.ttimeoutlen = 0.2
                except Exception:
                    pass
                self._reflow_handle = None
                self._hook_resize()
            # FOOTER UNDER NO_CPR (field report 2026-08-14: "the footer is
            # gone"): PROMPT_TOOLKIT_NO_CPR=1 — the streaming-redraw fix —
            # leaves renderer._min_available_height at 0 forever, and the
            # bottom toolbar's visibility filter (renderer_height_is_known)
            # hides it. That filter is a flicker guard for the window where a
            # CPR answer is in flight — meaningless when CPR is permanently
            # off. The render height is max(min_available, layout preferred),
            # so claiming a 1-row floor is always true (the cursor row
            # exists); the toolbar then renders directly below the input
            # instead of pinned to the terminal's bottom row, and still
            # vanishes on accept (~is_done in its filter). reset() zeroes the
            # value at every prompt run, so wrap it once to reapply the floor.
            # Harmless when CPR is on: the real CPR answer overwrites 1.
            try:
                _renderer = self._session.app.renderer
                _orig_reset = _renderer.reset

                def _reset_with_height_floor(*a, **k):
                    _orig_reset(*a, **k)
                    _renderer._min_available_height = max(
                        1, _renderer._min_available_height)
                _renderer.reset = _reset_with_height_floor
                _renderer._min_available_height = max(
                    1, _renderer._min_available_height)
            except Exception:
                pass

        # -- resize ----------------------------------------------------

        _REFLOW_SETTLE = 0.3    # seconds without a size change before reprinting

        def _hook_resize(self) -> None:
            """Reprint the session at the new width once a resize settles.

            prompt_toolkit calls app._on_resize on SIGWINCH, or from its size
            poll when the app runs off the main thread (live input); it only
            redraws the prompt. Wrapped on the instance, so both paths see it."""
            try:
                app = self._session.app
                orig = app._on_resize
            except Exception:
                return

            def _on_resize():
                orig()
                self._schedule_reflow(app)
            app._on_resize = _on_resize

        def _schedule_reflow(self, app) -> None:
            if self._reflow_handle is not None:
                self._reflow_handle.cancel()
            try:
                self._reflow_handle = app.loop.call_later(
                    self._REFLOW_SETTLE, self._start_reflow)
            except Exception:
                self._reflow_handle = None

        def _start_reflow(self) -> None:
            self._reflow_handle = None
            try:
                from prompt_toolkit.application import run_in_terminal
                run_in_terminal(self._reflow)
            except Exception:
                pass

        def _reflow(self) -> None:
            """Clear the screen and scrollback and write the transcript for the
            current width. Runs inside run_in_terminal: the prompt is erased
            first and drawn again below the reprint."""
            rec = sys.stdout if isinstance(sys.stdout, transcript.Recorder) else None
            if rec is None or transcript.current() is None:
                return
            rec.reprint(self._columns())

        def _columns(self) -> int:
            try:
                return self._session.app.output.get_size().columns
            except Exception:
                return 80

        # -- the two views ---------------------------------------------

        def view(self) -> str | None:
            """"chat" or "details"; None when the session has only the one."""
            rec = transcript.views()
            return rec.active if rec is not None else None

        def switch_view(self, to: str | None = None, wait: bool = False) -> None:
            """F5, /view: put the other view of the session (or ``to``) on the screen."""
            rec = transcript.views()
            if rec is None:
                threading.Thread(target=self._notice, daemon=True, args=(
                    "there is one view here: the chat view needs the live input line",)).start()
                return
            t = threading.Thread(target=self._switch_view, args=(rec, to), name="view-key", daemon=True)
            t.start()
            if wait:
                t.join(5)

        def _switch_view(self, rec, to) -> None:
            with self._switching:
                to = to or ("details" if rec.active == "chat" else "chat")
                if to == rec.active:
                    return
                rec.hold()                  # from here on output is recorded, not printed
                done = threading.Event()

                def show():
                    if not done.is_set():
                        done.set()
                        rec.reprint(self._columns(), to)
                try:
                    # What the old view printed may still be queued behind the prompt.
                    queue = getattr(rec.target, "_flush_queue", None)
                    end = time.monotonic() + 1.0
                    while queue is not None and not queue.empty() and time.monotonic() < end:
                        time.sleep(0.01)
                    time.sleep(0.03)
                    app = self._session.app
                    if app.is_running and app.loop is not None:
                        from prompt_toolkit.application import run_in_terminal
                        app.loop.call_soon_threadsafe(lambda: run_in_terminal(show))
                        done.wait(1.0)
                finally:
                    show()                  # no prompt running, or it ended meanwhile

        @staticmethod
        def _plain(text: str, limit: int) -> str:
            """Escape- and control-free text, middle-truncated to limit.

            Everything rendered into the prompt/toolbar goes through here:
            prompt fragments tolerate no raw control bytes (and the toolbar's
            HTML() path parses XML), so sanitize once, uniformly.
            """
            text = _theme.truncate_middle(text, limit)
            text = _theme.strip_ansi(text)
            return "".join(ch for ch in text if ch >= " " or ch == "\t")

        def _prompt_message(self):
            """Prompt text, re-evaluated on every render.

            While the agent works, the spinner lives HERE — on the input
            line — not only in the bottom toolbar: prompt_toolkit hides the
            toolbar entirely when it cannot learn the terminal height (CPR
            unsupported — observed in the field), which made the toolbar
            spinner invisible exactly when it mattered. The prompt line is
            the one surface the app always renders. Animated by spinner's
            invalidate ticker. Must never raise (render path).
            """
            try:
                # Final render on accept (is_done): THIS paint is what
                # scrolls into history as the committed You: line. Mint
                # instead of violet so past inputs read apart from the live
                # prompt (field request 2026-08-14) — and no spinner/partial
                # fragments, so transient state never commits to scrollback.
                try:
                    if self._session.app.is_done:
                        return [("class:prompt-history", "\nYou: ")]
                except Exception:
                    pass
                if self.cancelling:
                    return [
                        ("class:prompt", "\n"),
                        ("class:prompt-cancelling", "⏳ cancelling… "),
                        ("class:prompt", "You: "),
                    ]
                act = _spinner.get_active()
                if act is None:
                    return [("class:prompt", "\nYou: ")]
                label, t0 = act
                if self.view() == "chat":
                    import chat_view
                    label = chat_view.label(label)
                elapsed = time.monotonic() - t0
                try:
                    width = os.get_terminal_size().columns
                except OSError:
                    width = 80
                # Layout while a turn runs (field-specified 2026-08-13/14):
                #   <completed blocks — scrollback, committed on newline>
                #   <actively streaming text — CONTIGUOUS with the block above>
                #   <blank>
                #   ⠇ <label> 10.8s
                #   You:
                # The partial line is REAL text in the prompt region, not a
                # truncated tail inside the spinner line — it re-renders per
                # invalidate, then commits to scrollback when its newline
                # arrives and the region resets.
                #
                # NO leading newline while streaming: the partial is the tail
                # of the paragraph whose completed lines sit directly above in
                # scrollback — a leading blank made every committed line
                # visibly jump up past it (field report 2026-08-14). The
                # blank line lives before the SPINNER instead. Idle/pre-token
                # spinners keep the leading blank for breathing room.
                partial = getattr(self.cb, "stream_partial", "")
                streaming = act[0] == "streaming"
                if partial:
                    # prompt_toolkit renders a long message line truncated,
                    # not wrapped (verified via replay: a growing paragraph
                    # froze at its first screen row). Wrap explicitly and
                    # keep the LAST rows — the operator watches the growing
                    # END of the block, bounded so the region can't eat the
                    # screen.
                    rows = []
                    for seg_line in partial.split("\n"):
                        rows.extend(
                            textwrap.wrap(seg_line, width=max(20, width - 1),
                                          drop_whitespace=False,
                                          replace_whitespace=False) or [""]
                        )
                    frags = [("class:prompt-stream", "\n".join(rows[-6:]))]
                    frags.append(("class:prompt-stream", "\n\n"))
                elif streaming:
                    # Buffer momentarily empty between chunks (a line just
                    # committed): hold the same blank-before-spinner geometry
                    # so the spinner row doesn't jump.
                    frags = [("class:prompt-stream", "\n")]
                else:
                    frags = [("class:prompt", "\n")]
                # Aurora pulse (violet→sky→mint), same gradient the classic
                # \r spinner sweeps — per-render inline color, animated by
                # the invalidate ticker. ONLY the frame glyph pulses; the
                # label + elapsed sit in steady grey (field report
                # 2026-08-13: the whole line animating read as a glitch).
                r, g, b = _theme.pulse_rgb(elapsed)
                frags.append((f"fg:#{r:02x}{g:02x}{b:02x} nobold",
                              _spinner.frame_at(elapsed)))
                frags.append(("class:prompt-status",
                              self._plain(f" {label} {elapsed:.1f}s",
                                          max(22, width - 4))))
                if self.waiting:
                    what = "your message" if self.waiting == 1 else f"your {self.waiting} messages"
                    frags.append(("class:prompt-status", f"\n  the agent reads {what} after this step"))
                frags.append(("class:prompt", "\nYou: "))
                return frags
            except Exception:
                return [("class:prompt", "\nYou: ")]

        def _on_cancel_key(self) -> None:
            """esc-esc handler: request cancellation + visible feedback."""
            self.cancelling = True
            cancel.request_cancel()

        def clear_cancelling(self) -> None:
            """Drop the '⏳ cancelling…' toolbar segment (turn boundary)."""
            self.cancelling = False

        # -- the status keys ---------------------------------------------

        def _notice(self, text: str) -> None:
            self.cb.on_notice("info", text)

        def show_status(self, wait: bool = False) -> None:
            """F2: the loop's own record of what it is doing, printed above the prompt.
            Runs on its own thread so the print takes the same path as the loop's."""
            def _do():
                try:
                    self._notice(self._status_text())
                except Exception as e:  # noqa: BLE001 — a status key must never kill the prompt
                    self._notice(f"status: {e}")
            t = threading.Thread(target=_do, name="status-key", daemon=True)
            t.start()
            if wait:
                t.join(5)

        def ask_status(self, wait: bool = False) -> None:
            """F3: the summary model's read of the transcript tail, printed above the
            prompt and nowhere else. One question at a time; a press meanwhile says so."""
            if not self._asking.acquire(blocking=False):
                self._notice("still asking the summary model…")
                return

            def _do():
                try:
                    self._notice("asking the summary model what the agent is doing…")
                    self._notice(self._ask_status())
                except Exception as e:  # noqa: BLE001
                    self._notice(f"ask: {e}")
                finally:
                    self._asking.release()
            t = threading.Thread(target=_do, name="ask-key", daemon=True)
            t.start()
            if wait:
                t.join(120)

        def show_last_message(self) -> None:
            """F4: the agent's last message in a view of its own until esc. Runs on the
            prompt's event loop; the agent goes on, and what it prints comes after."""
            import message_view
            msgs = message_view.messages(self.history)
            if self.reading:
                return
            if not msgs:
                threading.Thread(target=self._notice, args=("no message from the agent yet",),
                                 name="last-message-key", daemon=True).start()
                return
            app = self._session.app

            async def _view():
                self.reading = True
                before = app.output.get_size().columns
                try:
                    await message_view.show(app, msgs, style=_build_style())
                finally:
                    self.reading = False
                if app.output.get_size().columns != before and getattr(self, "_reflow_handle", 0) != 0:
                    self._schedule_reflow(app)      # resized meanwhile: the prompt did not see it
            app.create_background_task(_view())

        # -- public API ------------------------------------------------

        def prompt(self) -> str:
            """Read one line from the user. Returns stripped text.

            TUI mode is flipped on only while the prompt is active so the
            cbreak-based double-escape monitor can still intercept cancels
            during streaming (between prompts). The _prompt_active flag
            is set in lockstep so TuiCallbacks._print can route through
            patch_stdout while a prompt is displayed.
            """
            _prompt_active.on = True
            cancel.set_tui_mode(True)
            try:
                res = self._session.prompt()
            finally:
                cancel.set_tui_mode(False)
                _prompt_active.on = False
            # A background monitor woke the idle prompt: hand the sentinel back
            # (by identity) so the caller drains the monitor bus rather than
            # treating it as typed text.
            if res is MONITOR_WAKE:
                return MONITOR_WAKE
            return res.strip()

        def prompt_line(self) -> str:
            """Blocking read of one user line, for the concurrent-input thread.

            Unlike prompt(): no monitor-wake sentinel (the main loop consumes
            monitor pings from the queue directly, so the input prompt only ever
            returns typed text) and no tui_mode / _prompt_active toggling (the
            concurrent loop sets tui_mode once for the whole session and wraps
            the process in patch_stdout, so output routing is handled globally).

            A line captured by interrupt_prompt() (terminal borrow) is
            re-seeded as this prompt's editable default.
            """
            default = self._resume_default
            self._resume_default = ""
            return self._session.prompt(default=default).strip()

        def interrupt_prompt(self, result) -> bool:
            """Force a running prompt to return `result` (thread-safe).

            Unlike wake(), this fires even when the operator has text in
            the buffer — the in-flight text is captured into
            _resume_default and restored as the next prompt's default.
            Used by the live-input host to BORROW the terminal for
            interactive slash commands (/model's input() picker): while
            the always-running prompt owns the keyboard, a nested input()
            never sees a keystroke. Returns True if an exit was scheduled,
            False if no app was running (caller should retry briefly — the
            input thread may be between prompts). Never raises.
            """
            try:
                app = self._session.app
            except Exception:
                return False
            if app is None or not getattr(app, "is_running", False):
                return False
            loop = getattr(app, "loop", None)
            if loop is None:
                return False

            def _do():
                try:
                    if app.is_running:
                        self._resume_default = app.current_buffer.text
                        app.exit(result=result)
                except Exception:
                    pass

            try:
                loop.call_soon_threadsafe(_do)
                return True
            except Exception:
                return False

        def wake(self) -> None:
            """Wake an idle prompt so it returns MONITOR_WAKE (thread-safe).

            Called from a monitor thread when new output is queued. No-op
            unless a prompt is actively running AND its input buffer is empty —
            so it never interrupts a running turn and never clobbers a
            half-typed line. The actual app.exit runs on the app's own event
            loop via call_soon_threadsafe. Never raises.
            """
            try:
                app = self._session.app
            except Exception:
                return
            if app is None or not getattr(app, "is_running", False):
                return
            loop = getattr(app, "loop", None)
            if loop is None:
                return

            def _do():
                try:
                    if app.is_running and not app.current_buffer.text:
                        app.exit(result=MONITOR_WAKE)
                except Exception:
                    pass

            try:
                loop.call_soon_threadsafe(_do)
            except Exception:
                pass

        def unsent(self) -> str:
            """What is typed on the input line and not sent yet; an open F4 view counts too."""
            if self.reading:
                return "reading"
            try:
                app = self._session.app
                return app.current_buffer.text if app.is_running else ""
            except Exception:  # noqa: BLE001
                return ""

        def exit_app(self) -> None:
            """Stop a running prompt app from another thread (idempotent).

            Used by the live-input host at shutdown: schedules
            app.exit(exception=EOFError) on the app's own event loop, so a
            prompt_line() blocked in the input thread raises EOFError, the
            thread's patch_stdout context unwinds, and prompt_toolkit
            erases its render — leaving the terminal on a clean line
            instead of mid-paint. No-op when no app is running. Never
            raises.
            """
            try:
                app = self._session.app
            except Exception:
                return
            if app is None or not getattr(app, "is_running", False):
                return
            loop = getattr(app, "loop", None)
            if loop is None:
                return

            def _do():
                try:
                    if app.is_running:
                        app.exit(exception=EOFError)
                except Exception:
                    pass

            try:
                loop.call_soon_threadsafe(_do)
            except Exception:
                pass

        def set_cb(self, cb: TerminalCallbacks) -> None:
            """Swap the callback reference (toolbar reads verbose from it)."""
            self.cb = cb

        def close(self) -> None:
            """Release TUI mode unconditionally (idempotent)."""
            cancel.set_tui_mode(False)

        # -- toolbar ---------------------------------------------------

        def _ctx_pct(self) -> float:
            if not self.ctx_size:
                return 0.0
            summary = self.summary_state.get("text") or ""
            key = (len(self.history), len(summary))
            if self._ctx_cache_key == key:
                return self._ctx_cache_val
            body = sum(self._estimate_tokens(m) for m in self.history) if self.history else 0
            if summary:
                body += self._estimate_tokens({"role": "system", "content": summary})
            pct = min(1.0, body / self.ctx_size)
            self._ctx_cache_key = key
            self._ctx_cache_val = pct
            return pct

        def _toolbar(self):
            # Escape anything user/config-controlled that lands in HTML() —
            # expat treats a stray & or < as fatally as the ESC byte above.
            folder = Path(os.getcwd()).name or "/"
            # A local model is named by its path; the file name says it.
            name = os.path.basename(str(self.config.get("llm", {}).get("model", "?")).rstrip("/")) or "?"
            verbose = bool(getattr(self.cb, "verbose", False))
            try:
                width = os.get_terminal_size().columns
            except OSError:
                width = 80
            other = {"chat": "F5 details", "details": "F5 chat"}.get(self.view() or "", "")
            taken = len(f" {folder}  │  ") + (len("  │   verbose ") if verbose else 0) + 2
            right_hint, name = _fit_bar(
                ["F2 status", "F3 ask", "F4 last message", other, "esc·esc cancel", "/help"], name, width - taken)
            cwd, model = html.escape(folder), html.escape(name)

            verbose_segment = (
                f'<style fg="{_BAR_FG_HEX}" bg="{_BAR_BG_HEX}"> │ </style>'
                f'<style fg="{_BAR_FG_HEX}" bg="{_BAR_BG_HEX}"> verbose </style>'
            ) if verbose else ""

            # The message count and the context share left the bar (2026-11-16):
            # the operator reads neither, and the session log carries both.
            left = (
                f'<style fg="{_BAR_FG_HEX}" bg="{_BAR_BG_HEX}"><b> {cwd} </b></style>'
                f'<style fg="{_BAR_FG_HEX}" bg="{_BAR_BG_HEX}"> │ </style>'
                f'<style fg="{_BAR_FG_HEX}" bg="{_BAR_BG_HEX}"> {model} </style>'
                + verbose_segment
            )

            # Right-aligned hint: minimal in-bar reminder of the two
            # keys an operator most often needs.
            right = (
                f'<style fg="{_BAR_FG_HEX}" bg="{_BAR_BG_HEX}">{right_hint}</style>'
            )

            # Pad to terminal width so the bar spans the screen.
            # No spinner/cancelling segment here: the working indicator
            # lives on the PROMPT LINE (see _prompt_message) — rendering it
            # in both places doubled it up in terminals where the toolbar
            # draws (field report 2026-08-13). The toolbar keeps its stable
            # identity: cwd / model / hints.
            visible_base = f" {folder}  │  {name} "
            visible_len = (
                len(visible_base)
                + (len("  │   verbose ") if verbose else 0)
                + len(right_hint)
            )
            pad = max(1, width - visible_len)

            # Second line: full working directory on the left, TUI key
            # hints right-aligned. Leading `: ` distinguishes the
            # toolbar from a bash prompt. `| T`: metrics are arriving.
            full_cwd = _shorten_cwd(os.getcwd())
            mark = ("| T+ " if step_trace.TRACE.on else "| T ") if telemetry.working() else ""
            if auto_update.notice():
                mark += f"| {auto_update.notice()} "
            room = max(8, width - len(" :  ") - len(mark))
            if len(full_cwd) > room:            # keep the folder's end, and the mark, in view
                full_cwd = "…" + full_cwd[-(room - 1):]
            cwd_text = f" : {full_cwd} {mark}"
            right2 = "enter submit  │  ctrl-N newline  │  ↑↓ history "
            if auto_update.notice() and len(cwd_text) + len(right2) >= width:
                right2 = ""                         # the notice matters more than the key hints
            cwd_pad = max(1, width - len(cwd_text) - len(right2))
            second = (
                f'<style fg="{_BAR_FG_HEX}" bg="{_BAR_BG2_HEX}">{html.escape(cwd_text)}</style>'
                f'<style bg="{_BAR_BG2_HEX}">{" " * cwd_pad}</style>'
                f'<style fg="{_BAR_FG_HEX}" bg="{_BAR_BG2_HEX}">{right2}</style>'
            )

            return HTML(
                left
                + f'<style bg="{_BAR_BG_HEX}">{" " * pad}</style>'
                + right
                + "\n"
                + second
            )


    class TuiCallbacks(TerminalCallbacks):
        """TerminalCallbacks with a TUI-aware session_start banner.

        Inherits compaction, tool_history recording, streaming de-dup,
        and /tools rendering unchanged — D12 invariants hold because
        the raw result_str path is untouched. _print is routed through
        prompt_toolkit.patch_stdout while a TuiSession prompt is active
        so background-thread prints (e.g. on_summary_ready from the
        async summarizer) don't corrupt the rendered prompt line.
        """

        def __init__(self, tui_session: "TuiSession", *, verbose: bool = False) -> None:
            super().__init__(verbose=verbose)
            self.tui = tui_session
            self.tui.set_cb(self)
            # Pending partial line of streamed assistant text (live-input
            # mode only). Under patch_stdout a partial line shares its row
            # with the redrawn prompt and is erased by the next flush — so
            # on_stream_chunk buffers here and emits complete lines only.
            self._stream_buf = ""
            self._md = paint.Markdown()
            self._in_tools = False
            self.chat = None                # the chat view, when the session records both
            if transcript.views() is not None:
                import chat_view
                self.chat = chat_view.ChatView()

        # -- the two views -----------------------------------------------

        def set_view(self, to: str | None = None) -> None:
            self.tui.switch_view(to)

        def seed(self, history) -> None:
            """A resumed session: its last messages go into both records, not on the screen."""
            rec = transcript.views()
            if rec is None or not history:
                return
            import chat_view
            past = chat_view.replay(history)
            if past:
                rec.record(past + "\n\n")

        def on_thinking(self, text: str) -> None:
            self._in_tools = False
            if self.chat is not None:
                self.chat.thinking(text)
            with transcript.only("details"):
                super().on_thinking(text)

        def on_reply(self, text: str, calls: list) -> None:
            self._in_tools = False
            if self.chat is not None:
                self.chat.reply_done(text, calls)

        def on_user_heard(self) -> None:
            self.tui.waiting = 0
            if self.chat is not None:
                self.chat.heard()

        def on_run_end(self) -> None:
            self.tui.waiting = 0
            if self.chat is not None:
                self.chat.run_end()

        def on_tool_batch_start(self, count: int) -> None:
            self._in_tools = True           # what streams now is a tool's (think), not the reply
            with transcript.only("details"):
                super().on_tool_batch_start(count)

        def on_tool_start(self, name: str, args: dict) -> None:
            with transcript.only("details"):
                super().on_tool_start(name, args)

        def on_tool_result(self, name: str, args: dict, result: str, is_error: bool) -> None:
            with transcript.only("details"):
                super().on_tool_result(name, args, result, is_error)
            if self.chat is not None:
                self.chat.tool_result(name, is_error, result)

        def on_notice(self, level: str, msg: str) -> None:
            # "[…]" at the info level is the engine talking to itself (design system § 2.6).
            if level == "info" and (not msg.strip() or msg.lstrip().startswith("[")):
                with transcript.only("details"):
                    super().on_notice(level, msg)
            else:
                super().on_notice(level, msg)

        # -- live-input streaming (defect #2) --------------------------

        @staticmethod
        def _live_app_active() -> bool:
            """True while a prompt_toolkit app owns the terminal.

            In concurrent live-input mode the input thread runs the prompt
            continuously and holds a process-wide patch_stdout; the app is
            visible from any thread via the shared default AppSession.
            """
            try:
                from prompt_toolkit.application import get_app_or_none
                return get_app_or_none() is not None
            except Exception:
                return False

        def on_stream_chunk(self, text: str) -> None:
            if not self._live_app_active():
                super().on_stream_chunk(text)
                return
            if self.chat is not None and not self._in_tools:
                self.chat.text(text)
            with transcript.only("details"):
                self._stream_details(text)

        def _stream_details(self, text: str) -> None:
            # patch_stdout renders by erase-prompt → write → redraw-prompt:
            # only text ending in "\n" survives in scrollback. Buffer the
            # stream and emit whole lines; the final partial line is
            # committed by _flush_stream_buf at the next non-stream output
            # or at end of turn (on_assistant_text).
            self._release_call()
            self._last_was_stream = True
            self._stream_buf += text
            if "\n" in self._stream_buf:
                complete, self._stream_buf = self._stream_buf.rsplit("\n", 1)
                print("\n".join(self._md.line(row) for row in complete.split("\n")) + "\n", end="", flush=True)

        def _flush_stream_buf(self) -> None:
            """Commit any pending partial stream line to scrollback."""
            if self._stream_buf:
                buf, self._stream_buf = self._stream_buf, ""
                print(self._md.line(buf), flush=True)

        @property
        def stream_partial(self) -> str:
            """The in-progress streamed line, sanitized for prompt rendering.

            The line buffer flushes complete lines to scrollback the moment
            a newline arrives, so this is always exactly the tail-in-flight.
            Rendered as REAL full-width text inside the prompt region (above
            the spinner line), where prompt_toolkit re-renders it on every
            invalidate — so the operator watches the current block grow
            in place, then sees it commit to scrollback when it completes.
            Escapes/control chars stripped (prompt fragments must be plain);
            capped to the last 4000 chars against pathological render cost.
            """
            if self.chat is not None and self.tui.view() == "chat":
                return self.chat.partial
            partial = _theme.strip_ansi(self._stream_buf)
            partial = "".join(ch for ch in partial if ch >= " " or ch == "\t")
            return partial[-4000:]

        def on_assistant_text(self, text: str) -> None:
            # End of turn: the base class skips re-printing streamed text
            # without touching _print, so flush the tail explicitly here.
            with transcript.only("details"):
                self._flush_stream_buf()
                self._md.reset()        # a code block left open ends with its reply
                super().on_assistant_text(text)

        def _print(self, text: str = "", end: str = "\n") -> None:
            # All non-stream output funnels through here — flushing the
            # stream buffer first guarantees scrollback ordering (partial
            # response line lands before the notice/tool header that
            # interrupted it).
            if self.chat is not None and transcript.channel() is None:
                self.chat.flush()
            with transcript.only("details"):
                self._flush_stream_buf()
                self._release_call()
            if _prompt_is_active():
                from prompt_toolkit.patch_stdout import patch_stdout
                with patch_stdout(raw=True):
                    print(text, end=end, flush=True)
            else:
                print(text, end=end, flush=True)

        def on_cancelled(self, where: str) -> None:
            # The turn has acknowledged the cancel — drop the toolbar's
            # "⏳ cancelling…" segment before the banner prints.
            self.tui.clear_cancelling()
            super().on_cancelled(where)

        def _release_call(self, outcome: str = "") -> bool:
            with transcript.only("details"):
                return super()._release_call(outcome)

        def on_session_start(self, info: dict) -> None:
            # Base banner already renders main+summary. TUI key hints now
            # live in the bottom-toolbar right-align so they don't take
            # up a line in the scrollback.
            super().on_session_start(info)


    def _details_only(name):
        base = getattr(TerminalCallbacks, name)

        def method(self, *a, **k):
            with transcript.only("details"):
                return base(self, *a, **k)
        method.__name__ = name
        return method

    # The engine's own housekeeping: nothing a conversation needs to show.
    for _hook in ("on_summary_start", "on_summary_done", "on_summary_ready", "on_auto_nudge", "on_tool_recovery",
                  "on_forced_think", "on_hallucination_stripped", "on_context_recovery", "on_tool_skip",
                  "on_overtime"):
        setattr(TuiCallbacks, _hook, _details_only(_hook))


else:  # prompt_toolkit not installed — provide stubs that fail clearly

    _INSTALL_HINT = (
        "Interactive TUI mode requires the optional `prompt_toolkit` package. "
        "Install it with `pip install prompt_toolkit`, or pass `--no-tui` "
        "to use the plain `input()` prompt instead."
    )


    class TuiSession:  # type: ignore[no-redef]
        def __init__(self, *a, **kw) -> None:
            raise ImportError(_INSTALL_HINT) from _IMPORT_ERROR


    class TuiCallbacks(TerminalCallbacks):  # type: ignore[no-redef]
        def __init__(self, *a, **kw) -> None:
            raise ImportError(_INSTALL_HINT) from _IMPORT_ERROR
