"""
StreamStatus — visual feedback for model streaming.

Phase 1 (waiting):   Aurora-pulsed spinner with elapsed time.
Phase 2 (streaming): Live token count + t/s in the terminal title bar.
Phase 3 (done):      Dim summary line, terminal title reset.
"""

import contextlib
import os
import shutil
import subprocess
import sys
import threading
import time

import theme
import transcript

RESET = theme.RESET
CLEAR_LINE = theme.CLEAR_LINE

STYLES = {"braille": "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏", "line": "|/-\\"}
_frames = None            # resolved on the first frame drawn, so a headless run never probes


def _braille_missing():
    """True only when this machine is known to lack the glyphs: a terminal font without them
    draws each frame as a box with its hex code in it. Over ssh the font is on the other
    machine, and without fontconfig there is nothing to ask, so both count as not known."""
    if os.environ.get("TERM") == "linux":       # the text console has no fallback fonts
        return True
    if os.environ.get("SSH_CONNECTION") or not shutil.which("fc-list"):
        return False
    try:
        out = subprocess.run(["fc-list", ":charset=280b", "file"], capture_output=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and not out.stdout.strip()


_style = "auto"


def set_style(name):
    """``preferences.spinner``: "braille", "line", or anything else for auto."""
    global _style, _frames
    _style, _frames = name, None


def _get_frames():
    global _frames
    if _frames is None:
        _frames = (STYLES.get(_style) if isinstance(_style, str) else None) or STYLES[
            "line" if _braille_missing() else "braille"]
    return _frames


# ── Shared spinner state for prompt_toolkit hosts (live-input mode) ─────
# When a prompt_toolkit app owns the terminal the \r-redraw spinner is
# suppressed (see _interactive) — instead StreamStatus publishes its state
# here and a ticker thread invalidates the app ~10x/s so the TUI bottom
# toolbar can render an animated spinner segment (tui.TuiSession._toolbar
# reads get_active()). This is what restores visible progress feedback in
# concurrent live-input mode (defect #1 of plan/live-input-display-fixes.md).
_active_lock = threading.Lock()
_active = None            # {"label": str, "t0": float} | None
_ticker_running = False


def frame_at(elapsed):
    """Spinner frame for a given elapsed time (10 fps cycle)."""
    frames = _get_frames()
    return frames[int(elapsed * 10) % len(frames)]


def get_active():
    """Snapshot of the PT-hosted spinner state: (label, t0) or None."""
    with _active_lock:
        if _active is None:
            return None
        return (_active["label"], _active["t0"])


def _pt_app():
    """The running prompt_toolkit app visible from this thread, or None.

    Threads share the default AppSession, so the live-input thread's
    always-running prompt app is visible from the agent loop and from the
    ticker thread alike (probe-verified — see agent.py live-input notes).
    """
    try:
        from prompt_toolkit.application import get_app_or_none
        return get_app_or_none()
    except Exception:
        return None


def _set_active(label, t0):
    global _active, _ticker_running
    start_ticker = False
    with _active_lock:
        _active = {"label": label, "t0": t0}
        if not _ticker_running:
            _ticker_running = True
            start_ticker = True
    if start_ticker:
        threading.Thread(target=_ticker_loop, name="spinner-ticker",
                         daemon=True).start()


def _clear_active():
    global _active
    with _active_lock:
        _active = None


def _ticker_loop():
    """Animate the toolbar: invalidate the PT app while a spinner is active.

    Exit and ticker-start are serialized under _active_lock ("_active is
    None → _ticker_running = False" is atomic), so a clear-then-set race
    can never leave an active spinner without a ticker.
    """
    global _ticker_running
    while True:
        with _active_lock:
            if _active is None:
                _ticker_running = False
                return
        app = _pt_app()
        if app is not None and getattr(app, "is_running", False):
            try:
                app.invalidate()
            except Exception:
                pass
        time.sleep(0.1)


def _interactive():
    """Cheap check: only emit cursor controls / title updates on a real TTY
    with color enabled. Piping to a file or NO_COLOR suppresses them.

    Also suppressed while a prompt_toolkit application owns the terminal
    (concurrent live-input mode): its output is routed through patch_stdout,
    which renders whole lines above the live prompt and is incompatible with
    our \\r carriage-return spinner redraws — they collide and leave fragments
    like 'preparing tool calls ⠙ 11.1scycle:'. Falling back to non-interactive
    (print the prefix once, no redraw thread) renders cleanly through the proxy.
    In the default blocking mode no app is running during processing, so this
    is a no-op there.
    """
    if theme._no_color():
        return False
    try:
        from prompt_toolkit.application import get_app_or_none
        if get_app_or_none() is not None:
            return False
    except Exception:
        pass
    return True


WAITING = "waiting"            # the request is out: queued on the server, or its prompt being read


@contextlib.contextmanager
def busy(label=WAITING, keep=False):
    """A spinner around a call that answers nothing until it is done. Most of a turn on a local
    server can be this: a request gets no headers while another one has the slot, nor while its
    prompt is read, and the screen showed only the input line. With ``keep`` the label stays
    after a success for the next spinner to replace, so the live prompt does not jump;
    ``clear_busy`` is for a turn that ends in between."""
    t0 = time.monotonic()
    if _pt_app() is not None:
        _set_active(label, t0)
        try:
            yield t0
        except BaseException:
            keep = False
            raise
        finally:
            if not keep:
                _clear_active()
        return
    status = StreamStatus(emit=lambda *a: None)
    if status._interactive:
        status.start(theme.dim(label) + " ")
    try:
        yield t0
    finally:
        if status._interactive:
            status.finish()


def clear_busy():
    _clear_active()


_held = threading.Event()


@contextlib.contextmanager
def held():
    """No spinner redraws while something else (a password prompt) has the terminal line."""
    _held.set()
    try:
        time.sleep(0.12)        # a frame being drawn finishes
        yield
    finally:
        _held.clear()


class StreamStatus:
    def __init__(self, emit=None):
        self._stop = threading.Event()
        self._thread = None
        self._start_time = None
        self._first_token_time = None
        self._token_count = 0
        self._prefix = ""
        self._deferred_header = None
        self._interactive = _interactive()
        self._tui_spin = False  # True when this instance published PT state
        self._emit = emit if emit is not None else lambda event, level, msg: print(msg)

    # -- Phase 1: spinner --------------------------------------------------

    def start(self, prefix="", pt_header=True, defer_header=False):
        """Show an animated spinner with elapsed time.

        Any leading newlines in prefix are printed once upfront so the
        spinner thread can use \\r to overwrite the same line.

        pt_header: when a prompt_toolkit app owns the terminal, whether to
        also print the prefix as a one-shot scrollback header. The main
        response stream wants it (streamed lines follow the header); the
        per-tool spinner passes False — its header is printed by
        on_tool_start after the tool completes, and printing both
        duplicated every tool line in live-input mode.

        defer_header: hold the scrollback header until first_token() — the
        header is DATA-DRIVEN: it prints only when message text actually
        arrives, so a tool-only response never prints a bare label (field
        report 2026-08-14). Ignored in classic interactive mode, where the
        spin thread owns the line and repaints the prefix itself.
        """
        stripped = prefix.lstrip("\n")
        leading = prefix[: len(prefix) - len(stripped)]
        self._prefix = stripped
        self._deferred_header = None
        self._start_time = time.monotonic()
        self._stop.clear()
        if self._interactive:
            if leading:
                sys.stdout.write(leading)
                sys.stdout.flush()
            self._thread = threading.Thread(target=self._spin, daemon=True)
            self._thread.start()
        else:
            # A prompt_toolkit app owns the terminal: publish shared state so
            # the bottom toolbar renders the spinner (animated by the ticker).
            if _pt_app() is not None:
                self._tui_spin = True
                label = theme.strip_ansi(self._prefix).strip() or "working"
                _set_active(label, self._start_time)
                if not pt_header:
                    return
            # Non-interactive: just print the prefix once so downstream output
            # still has its header. On a real TTY that a prompt_toolkit app
            # owns, an over-width prefix would wrap across rows in the
            # scrollback — middle-truncate it. Piped output (NO_COLOR /
            # non-TTY) keeps the full line: log files want everything.
            if self._prefix:
                out = self._prefix
                if not theme._no_color():
                    cols = shutil.get_terminal_size((80, 24)).columns
                    out = theme.truncate_middle(out, cols - 1)
                if defer_header:
                    self._deferred_header = leading + out + "\n"
                    return
                with transcript.only("details"):
                    sys.stdout.write(leading + out + "\n")
                    sys.stdout.flush()
            elif leading:
                with transcript.only("details"):
                    sys.stdout.write(leading)
                    sys.stdout.flush()

    def await_reply(self, since):
        """Until something of the reply arrives the toolbar says so, counting from the request."""
        if self._tui_spin:
            self._reply_label = theme.strip_ansi(self._prefix).strip() or "working"
            _set_active(WAITING, since)

    def reply_began(self):
        if self._tui_spin and getattr(self, "_reply_label", None):
            _set_active(self._reply_label, time.monotonic())
            self._reply_label = None

    def _spin(self):
        i = 0
        while not self._stop.is_set():
            if _held.is_set():
                self._stop.wait(0.1)
                continue
            elapsed = time.monotonic() - self._start_time
            frames = _get_frames()
            frame = frames[i % len(frames)]
            color = theme.pulse_escape(elapsed)
            reset = RESET if color else ""
            elapsed_txt = f"{elapsed:.1f}s"
            # Re-query the width every frame (handles resize) and budget the
            # prefix so `prefix + frame + " " + elapsed` can never exceed
            # width-1. A wrapped spinner line defeats \r + CLEAR_LINE — they
            # only reach the last wrapped row, so every redraw scrolls one
            # duplicate line while the counter ticks. Middle truncation keeps
            # the head and tail of the line visible.
            cols = shutil.get_terminal_size((80, 24)).columns
            budget = max(8, cols - 1 - (2 + len(elapsed_txt)))
            prefix = theme.truncate_middle(self._prefix, budget)
            sys.stdout.write(
                f"{CLEAR_LINE}{prefix}{color}{frame}{reset} {theme.dim(elapsed_txt)}"
            )
            sys.stdout.flush()
            i += 1
            self._stop.wait(0.1)

    # -- Phase 2: streaming tokens -----------------------------------------

    def first_token(self):
        """Stop the spinner and print the real header."""
        self._stop.set()
        if self._thread:
            self._thread.join()
            self._thread = None
        self._first_token_time = time.monotonic()
        # Deferred header (defer_header=True in start): text has actually
        # arrived, so the label is earned — print it now, ahead of the first
        # streamed chunk (this runs synchronously before renderer.feed).
        if getattr(self, "_deferred_header", None):
            with transcript.only("details"):       # the chat view has a header of its own
                sys.stdout.write(self._deferred_header)
                sys.stdout.flush()
            self._deferred_header = None
        if self._tui_spin:
            # Keep the toolbar segment alive through streaming — the toolbar
            # appends the live tail of the in-progress line (cb.stream_tail),
            # so the label flips to a streaming indicator, elapsed continues.
            _set_active("streaming", self._start_time)
        if self._interactive:
            cols = shutil.get_terminal_size((80, 24)).columns
            sys.stdout.write(
                f"{CLEAR_LINE}{theme.truncate_middle(self._prefix, cols - 1)}"
            )
            sys.stdout.flush()
        # Non-interactive: prefix was already written in start()

    def count_token(self):
        """Increment token counter and update terminal title (throttled)."""
        self._token_count += 1
        if not self._interactive:
            return
        if self._token_count % 5 == 0:
            elapsed = time.monotonic() - (self._first_token_time or self._start_time)
            tps = self._token_count / elapsed if elapsed > 0 else 0
            sys.stdout.write(f"\033]0;{self._token_count} tokens \u00b7 {tps:.1f} t/s\007")
            sys.stdout.flush()

    # -- Phase 3: done -----------------------------------------------------

    def finish(self):
        """Reset terminal title and print summary stats."""
        self._stop.set()
        if self._thread:
            self._thread.join()
            self._thread = None
        if self._tui_spin:
            self._tui_spin = False
            _clear_active()

        if self._interactive:
            sys.stdout.write("\033]0;\007")
            sys.stdout.flush()

        if self._start_time is None:
            return

        total = time.monotonic() - self._start_time
        if self._token_count > 0:
            tps = self._token_count / total if total > 0 else 0
            # Plain text \u2014 the info level owns the (dim) presentation;
            # pre-dimming here double-styled through TerminalCallbacks._note.
            self._emit("on_notice", "info", f"[{self._token_count} tokens \u00b7 {total:.1f}s \u00b7 {tps:.1f} t/s]")
        elif self._interactive:
            sys.stdout.write(CLEAR_LINE)
            sys.stdout.flush()
