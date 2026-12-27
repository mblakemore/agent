"""
Double-escape cancellation for streaming responses.

Two Escape presses within 400ms aborts the current streaming operation.
Single escapes and ANSI sequences (arrow keys, etc.) are ignored.

When a richer TUI host owns the keyboard (see set_tui_mode), the cbreak
capture + monitor are suppressed; the host is expected to call
request_cancel() on its own keybinding.

The escape-monitor thread starts on the first cancellable() region that
arms it, not at import. Importing this module in a test run therefore
starts no thread: a test that patches _read_byte and sets _monitor_active
drives _monitor_loop alone, with nobody racing it for the scripted bytes
(the flaky test_monitor_loop_double_escape of 2026-10-29). A test that does
enter cancellable() on a tty-like stdin can still isolate itself by swapping
_monitor_active for a fresh Event, as tests/test_tui_stdin_race.py does.
"""

import atexit
import contextlib
import io
import os
import select
import sys
import threading
import time

# termios/tty are POSIX-only — they raise ImportError on Windows. select
# itself imports fine everywhere, but select.select() on os.pipe()/stdin fds
# raises OSError on Windows (WinError 10038 — not a socket), which would
# busy-loop the monitor. So we gate the whole cbreak+monitor machinery on a
# capability flag: on non-POSIX, double-Escape cancel degrades to a no-op
# (CICD runs are non-interactive, and TUI hosts cancel via request_cancel()).
try:
    import termios
    import tty
    _POSIX_TTY = True
except ImportError:  # Windows / non-POSIX
    termios = None
    tty = None
    _POSIX_TTY = False


class CancelledError(Exception):
    """Raised when the user cancels a streaming operation."""
    pass


# Global state for terminal restoration
_cancel_event = threading.Event()
_monitor_active = threading.Event()
_original_termios = None
_tui_mode = False
_tui_used = False   # this process ran the prompt_toolkit TUI at some point

# Self-pipe for waking the escape-monitor thread out of a pending select() when
# monitoring is disabled (end of a cancellable region, or a TUI host taking
# over the keyboard). Without this, the monitor can sit in a select() with up
# to 100ms of timeout remaining AFTER _monitor_active is cleared — and if the
# user starts typing into the reappearing TUI prompt in that window, the
# monitor's select wins the race and silently swallows the first character
# (line-166 "consume it" path). Writing a byte to _wake_w makes the select
# return immediately; the reader drains the pipe and returns None without
# consuming stdin.
if _POSIX_TTY:
    try:
        _wake_r, _wake_w = os.pipe()
    except OSError:
        # Restricted POSIX environment — fall back to race-prone behaviour.
        _wake_r, _wake_w = None, None
else:
    # Non-POSIX: the monitor is never activated (see cancellable.__enter__),
    # so the wake pipe is unnecessary — and select() on these fds would raise
    # on Windows. Leave both ends None.
    _wake_r, _wake_w = None, None


def _wake_monitor():
    """Unblock a pending _read_byte() select. Safe to call any time."""
    if _wake_w is None:
        return
    try:
        os.write(_wake_w, b"!")
    except OSError:
        pass


def is_cancelled():
    """Check whether cancellation has been requested."""
    return _cancel_event.is_set()


def check_cancelled():
    """Raise CancelledError if cancellation has been requested."""
    if _cancel_event.is_set():
        raise CancelledError()


def reset():
    """Clear the cancellation flag."""
    _cancel_event.clear()


def request_cancel():
    """Set the cancel flag from an external source (e.g. TUI keybinding)."""
    _cancel_event.set()


def set_tui_mode(enabled):
    """Enable or disable TUI mode.

    When enabled, the cancellable context manager skips cbreak capture and
    the background escape monitor — a prompt_toolkit host (or equivalent)
    is expected to own the keyboard and call request_cancel() itself.
    """
    global _tui_mode, _tui_used
    _tui_mode = bool(enabled)
    if _tui_mode:
        _tui_used = True
        _monitor_active.clear()
        _wake_monitor()


def tui_mode():
    """Return True when TUI mode is active."""
    return _tui_mode


class cbreak_mode:
    """Context manager that switches the terminal to cbreak mode.

    Individual keypresses become readable, Ctrl+C still raises KeyboardInterrupt.
    Original terminal settings are restored on exit.
    """

    def __init__(self):
        self.saved = None

    def __enter__(self):
        global _original_termios
        if not _POSIX_TTY or not sys.stdin.isatty():
            return self
        self.saved = termios.tcgetattr(sys.stdin)
        _original_termios = self.saved
        tty.setcbreak(sys.stdin.fileno())
        return self

    def __exit__(self, *exc):
        global _original_termios
        if self.saved is not None:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, self.saved)
            _original_termios = None
        return False


def _read_byte(timeout):
    """Read a single byte from stdin with timeout. Returns byte or None.

    Watches a wake pipe alongside stdin. If the pipe fires or _monitor_active
    was cleared while we were in select, returns None without consuming any
    stdin byte — lets the real keyboard owner (prompt_toolkit, etc.) pick up
    the next keypress.
    """
    if not _POSIX_TTY:
        return None
    try:
        if not hasattr(sys.stdin, 'fileno'):
            return None
        watch_fds = [sys.stdin]
        if _wake_r is not None:
            watch_fds.append(_wake_r)
        ready, _, _ = select.select(watch_fds, [], [], timeout)
        if sys.stdin in ready and _monitor_active.is_set():
            return sys.stdin.read(1)
        if _wake_r is not None and _wake_r in ready:
            try:
                os.read(_wake_r, 4096)
            except OSError:
                pass
        return None
    except (io.UnsupportedOperation, ValueError, select.error, TypeError):
        return None


def _consume_ansi_sequence():
    """Consume the remainder of an ANSI escape sequence after ESC."""
    ch = _read_byte(0.05)
    if ch is None:
        return  # bare ESC, not an ANSI sequence
    if ch == '[':
        # CSI sequence: read until a letter (@ through ~)
        while True:
            ch = _read_byte(0.05)
            if ch is None or ('\x40' <= ch <= '\x7e'):
                break
    elif ch == 'O':
        # SS3 sequence (e.g. arrow keys in some terminals): one more byte
        _read_byte(0.05)
    # else: two-char escape sequence, already consumed


def _monitor_loop():
    """Background thread that watches for double-escape."""
    last_esc_time = None

    while True:
        _monitor_active.wait()

        ch = _read_byte(0.1)
        if ch is None:
            continue

        if ch == '\x1b':
            # Check if this is the start of an ANSI sequence
            next_ch = _read_byte(0.05)
            if next_ch is not None:
                # ANSI sequence — consume it and ignore
                if next_ch == '[':
                    while True:
                        c = _read_byte(0.05)
                        if c is None or ('\x40' <= c <= '\x7e'):
                            break
                    # Note: this was duplicated in _consume_ansi_sequence,
                    # but we keep the logic for the loop's primary read.
                elif next_ch == 'O':
                    _read_byte(0.05)
                # else: two-char sequence, consumed
                continue

            # Bare escape — check for double-escape
            now = time.monotonic()
            if last_esc_time is not None and (now - last_esc_time) < 0.4:
                _cancel_event.set()
                last_esc_time = None
            else:
                last_esc_time = now
        else:
            # Non-escape keypress — consume it (prevent buffer leakage)
            last_esc_time = None
# The monitor thread is a daemon started on first use (see module docstring).
_monitor_thread = None
_monitor_thread_lock = threading.Lock()


def _ensure_monitor_thread():
    """Start the escape-monitor daemon if this process has none running."""
    global _monitor_thread
    with _monitor_thread_lock:
        if _monitor_thread is None or not _monitor_thread.is_alive():
            _monitor_thread = threading.Thread(
                target=_monitor_loop, daemon=True, name="esc-monitor")
            _monitor_thread.start()


class cancellable:
    """Context manager that enables double-escape cancellation.

    Combines reset + cbreak mode + monitor activation.
    Gracefully degrades when stdin isn't a terminal.
    """

    def __init__(self):
        self._cbreak = None

    def __enter__(self):
        if _tui_mode:
            # A TUI host owns the keyboard; it will call request_cancel().
            # Do NOT reset here: in live-input mode a turn opens several
            # cancellable regions (stream, tool batch, retry), and a
            # per-region reset silently erases an esc-esc that landed
            # between regions — the flag's lifetime is the TURN, so the
            # host calls reset() once per turn dispatch instead.
            return self
        reset()
        if _POSIX_TTY and sys.stdin.isatty():
            self._cbreak = cbreak_mode()
            self._cbreak.__enter__()
            _ensure_monitor_thread()
            _monitor_active.set()
        return self

    def __exit__(self, *exc):
        _monitor_active.clear()
        _wake_monitor()
        if self._cbreak is not None:
            self._cbreak.__exit__(*exc)
            self._cbreak = None
        return False


@contextlib.contextmanager
def suspended():
    """Leave the keyboard to someone else (a password prompt) inside a cancellable region:
    the double-Escape reader stops and the terminal goes back to its normal modes."""
    active, cbreak = _monitor_active.is_set(), None
    _monitor_active.clear()
    _wake_monitor()
    if _POSIX_TTY and _original_termios is not None:
        cbreak = termios.tcgetattr(sys.stdin)
        termios.tcsetattr(sys.stdin, termios.TCSADRAIN, _original_termios)
    try:
        yield
    finally:
        if cbreak is not None:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, cbreak)
        if active:
            _monitor_active.set()


def _restore_terminal():
    """atexit handler — restore terminal settings if we crashed in cbreak mode."""
    global _original_termios
    if not _POSIX_TTY:
        return
    if _original_termios is not None:
        try:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, _original_termios)
            # Use a try-except here as well because we might be in a weird state
        except Exception:
            pass
    elif _tui_used:
        # Fallback: save current settings (canonical + echo), then restore them.
        # This handles the case where cbreak was never applied but prompt_toolkit
        # or another library left the terminal in a non-canonical state on exit.
        # Only for a process that ran the TUI: any other process that imports this
        # module (a subagent, a test run) shares the terminal with a live prompt,
        # and forcing line mode on it left that prompt unable to read Enter.
        # Non-tty stdin (pytest, pipes): nothing to restore — without this guard
        # every test run ended with an ignored 'Inappropriate ioctl' traceback.
        try:
            if not sys.stdin.isatty():
                return
        except (ValueError, OSError):
            return  # stdin already closed at interpreter exit
        cur = termios.tcgetattr(sys.stdin)
        # Force canonical mode (ICANON) and echo (ECHO | ECHOCTL | ECHOKE)
        cur[3] = cur[3] | termios.ICANON | termios.ECHO | termios.ECHOCTL | termios.ECHOKE
        cur[0] = cur[0] | termios.ICRNL    # Enter ends the line again
        try:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, cur)
        except Exception:
            pass


atexit.register(_restore_terminal)
