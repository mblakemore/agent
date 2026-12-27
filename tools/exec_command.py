"""Execute shell commands via subprocess.

Each command runs in a fresh bash shell rooted at the agent's working
directory (os.getcwd()). Compound commands like 'cd ../e1 && git log'
work within a single call but do NOT affect future calls — every
invocation starts from the agent's home directory.

Sessions only matter for background processes — they track the Popen
handle and accumulated output so the agent can poll later.
"""

import atexit
import hashlib
import math
import os
import re
import secrets
import subprocess
import threading
from pathlib import Path

from .file import _accessed_files

import sudo_prompt as _sudo

try:
    import monitor_bus as _bus
except ImportError:  # a harness without the bus: sessions are polled, as before
    _bus = None

try:
    import termios
except ImportError:  # Windows
    termios = None


def _terminal_modes():
    """The terminal's modes when stdin is one, else None."""
    if termios is None:
        return None
    try:
        return termios.tcgetattr(0) if os.isatty(0) else None
    except (OSError, termios.error):
        return None


def _prompt_live():
    """True while a prompt_toolkit prompt owns the keyboard (always, in live-input mode)."""
    try:
        import cancel
        return bool(cancel.tui_mode())
    except Exception:  # noqa: BLE001 — no cancel module (standalone tool use)
        return False


def _should_restore(saved, current, prompt_live):
    """Pure: whether the modes snapshotted before a command may be put back.

    A live prompt reads in raw mode but leaves it for a moment every time it prints
    above the prompt (prompt_toolkit's run_in_terminal goes through cooked mode), so
    a snapshot taken at command start can be that cooked moment. Restoring it under
    the prompt forces line mode and echo onto a raw-mode reader: Esc shows as ^[ in
    the input box and nothing reaches the key bindings until Enter (seen live,
    2026-10-29). Under a live prompt only a raw snapshot (ICANON off) is trusted;
    the prompt re-applies its own mode after its next print anyway."""
    if saved is None or current is None or current == saved:
        return False
    if prompt_live and termios is not None and (saved[3] & termios.ICANON):
        return False
    return True


def _restore_terminal_modes(saved):
    """Put the terminal back the way it was before a command ran. A program can
    still reach the terminal through /dev/tty and leave it changed on exit; the
    interactive prompt keeps reading in the mode it set, and a terminal left in
    line mode without CR translation turns Enter into a literal ^M."""
    if saved is None:
        return
    try:
        if _should_restore(saved, termios.tcgetattr(0), _prompt_live()):
            termios.tcsetattr(0, termios.TCSADRAIN, saved)
    except (OSError, termios.error):
        pass


# Sentinel: distinguishes "not resolved yet" from "resolved to None" (no bash
# found on Windows), so a None result is cached and not re-resolved every call.
_UNSET = object()
_BASH_EXE_CACHE = _UNSET


def _bash_exe():
    """Resolve the bash executable used to run exec_command shell strings.

    Returns the path to bash, or ``None`` on Windows when no usable Git-Bash
    can be located (callers must surface :func:`_no_bash_error` instead of
    invoking anything).

    POSIX: plain ``bash`` on PATH. Windows (C1 strategy): Git-Bash's
    ``bash.exe`` so the CICD templates' bash idioms (heredocs, pipes, ``&&``,
    ``/tmp/...`` under the MSYS2 view) run unchanged. Override with the
    ``AGENT_BASH_EXE`` env var.

    On Windows we must NOT trust ``shutil.which('bash')`` blindly: the first
    ``bash.exe`` on PATH is usually the WSL launcher stub at
    ``C:\\Windows\\System32\\bash.exe`` (and there may be a Store alias under
    ``WindowsApps``). If no WSL distro is installed, that stub fails *every*
    command with "Windows Subsystem for Linux has no installed distributions".
    Bare ``bash`` is never used as a fallback: ``CreateProcess`` searches
    System32 before PATH, so it would resolve straight back to that stub.
    """
    global _BASH_EXE_CACHE
    if _BASH_EXE_CACHE is not _UNSET:
        return _BASH_EXE_CACHE
    override = os.environ.get("AGENT_BASH_EXE")
    if override:
        _BASH_EXE_CACHE = override
    elif os.name != "nt":
        _BASH_EXE_CACHE = "bash"
    else:
        _BASH_EXE_CACHE = _resolve_windows_bash()  # str or None
    return _BASH_EXE_CACHE


def _no_bash_error() -> str:
    """Actionable message when no usable bash is found on Windows."""
    exepath = os.environ.get("EXEPATH") or "(unset)"
    return (
        "Error: no usable bash found. The agent runs shell commands through "
        "bash; on Windows that must be Git-Bash. To fix:\n"
        "  - install Git for Windows (https://git-scm.com/download/win) and "
        "launch the agent from a Git-Bash shell, or\n"
        "  - set AGENT_BASH_EXE to the full path of bash.exe, e.g. "
        "C:\\Program Files\\Git\\bin\\bash.exe.\n"
        "Note: C:\\Windows\\System32\\bash.exe is the WSL launcher (not a "
        f"usable shell here). [EXEPATH={exepath}]"
    )


def _is_wsl_stub(path: str) -> bool:
    """True if *path* is the System32 WSL launcher or a WindowsApps Store alias."""
    low = path.lower()
    return any(seg in low for seg in ("system32", "windowsapps"))


def _bash_in(root: str) -> "str | None":
    """Return ``<root>\\bin\\bash.exe`` or ``<root>\\usr\\bin\\bash.exe`` if present."""
    if not root:
        return None
    for rel in (("bin", "bash.exe"), ("usr", "bin", "bash.exe")):
        cand = os.path.join(root, *rel)
        if os.path.exists(cand):
            return cand
    return None


def _resolve_windows_bash() -> "str | None":
    """Locate Git-Bash's bash.exe on Windows, avoiding the WSL stub.

    Order matters: EXEPATH first because when the agent is launched *from*
    Git-Bash (the documented Windows flow), MSYS2 can hand the child a PATH
    full of un-converted POSIX entries (``/usr/bin`` …) that ``shutil.which``
    can't use — but Git-Bash also exports ``EXEPATH`` as a real Windows path
    pointing at the Git install root, which is immune to that mangling.
    """
    import shutil

    # 1. EXEPATH — set by the Git-Bash launcher to the Git install root.
    found = _bash_in(os.environ.get("EXEPATH", ""))
    if found:
        return found

    # 2. Known Git-Bash install roots (system-wide + per-user).
    roots = [r"C:\Program Files\Git", r"C:\Program Files (x86)\Git"]
    localapp = os.environ.get("LOCALAPPDATA")
    if localapp:
        roots.append(os.path.join(localapp, "Programs", "Git"))
    for root in roots:
        found = _bash_in(root)
        if found:
            return found

    # 3. Derive from git.exe on PATH — bash.exe lives in a sibling bin/ of the
    #    Git root. git.exe is typically at <root>\cmd\git.exe (also <root>\bin
    #    or <root>\mingw64\bin), so walk up a few levels.
    git = shutil.which("git")
    if git and not _is_wsl_stub(git):
        d = os.path.dirname(git)
        for _ in range(3):
            d = os.path.dirname(d)
            if not d:
                break
            found = _bash_in(d)
            if found:
                return found

    # 4. which('bash'), but never the WSL stub / Store alias.
    which = shutil.which("bash")
    if which and not _is_wsl_stub(which):
        return which

    # 5. Nothing usable.
    return None

    # 5. No real bash found.
    return None


def _find_git_root(start_dir: str) -> str | None:
    """Walk up from start_dir and return the first directory containing a .git entry."""
    try:
        path = Path(start_dir).resolve()
    except (OSError, ValueError):
        path = Path(start_dir)
    for candidate in [path] + list(path.parents):
        if (candidate / ".git").exists():
            return str(candidate)
    return None


def _build_env_with_pythonpath(cwd: str) -> dict | None:
    """Return an env dict with PYTHONPATH set to the git root if not already set.

    Searches for a .git directory starting from *cwd*. When *cwd* is outside
    the repo tree (e.g. /tmp), no .git is found there, so the search falls back
    to the agent's home directory (os.getcwd()), which is always inside the repo.

    Returns None if no auto-injection is needed (PYTHONPATH already set or no git root found).
    """
    if os.environ.get("PYTHONPATH"):
        return None
    git_root = _find_git_root(cwd)
    if git_root is None:
        # cwd may be outside the repo (e.g. /tmp); fall back to the agent's home
        git_root = _find_git_root(os.getcwd())
    if git_root is None:
        return None
    env = os.environ.copy()
    env["PYTHONPATH"] = git_root
    return env


_SHELL_META_TOKENS = frozenset(('>', '>>', '<', '<<', '|', '&', ';', '&&', '||'))


def _extract_write_target(command):
    """Extract target file path from a shell write command, or None if not a write."""
    # Heredoc: cat > file.ext <<'EOF'  or  cat > file.ext << EOF
    m = re.search(r'>\s*(\S+\.(?:py|json|md|txt|sh|yaml|yml|toml|cfg|jsonl))\b.*<<', command)
    if m:
        return m.group(1)
    # Redirect: echo/printf/cat ... > file.ext  (but not 2> or >>)
    m = re.match(r'^\s*(?:cat|echo|printf)\s+.*?[^2]>\s*(\S+)', command)
    if m:
        target = m.group(1)
        # Skip /dev/null and friends
        if target.startswith('/dev/'):
            return None
        # Skip shell metacharacters that got captured as "target" — happens
        # on malformed redirect chains like `cat > > foo.json`. that agent
        # write-loop detector cried wolf on '>' as a filename (audit FP).
        if target in _SHELL_META_TOKENS:
            return None
        return target
    return None


# Max temporary sessions per agent
_MAX_TEMP_SESSIONS = 4

# Maximum bytes of stdout returned to the LLM.  Beyond this the output is
# truncated and a notice is appended so the model knows the cap was hit.
_MAX_OUTPUT_BYTES = 32_768

# Commands run in the foreground unless they are still going after this many
# seconds; then they are detached into a background session (poll with
# session_id) instead of blocking the loop. Pass background=false to opt out.
_DETACH_AFTER_S = 10.0

# Background sessions: {session_id: {"bg_proc": Popen|None, "bg_output": str,
#   "log_path": str|None, "last_rc": int|None}}. bg_output and last_rc survive
# until the next command in that session, so a result whose first return was
# compressed away in the conversation can be read again.
_sessions = {}
_main_session_id = None
_temp_session_ids = []

# Every command that runs in the background (background=true, or detached
# after _DETACH_AFTER_S) streams its complete output to a file as well, so a
# long run can be grepped after its tool result has been compressed or
# truncated. Files live under <agent home>/.agent/exec/; the newest
# _EXEC_LOG_KEEP are kept.
_EXEC_LOG_DIR = os.path.join(".agent", "exec")
_EXEC_LOG_KEEP = 30


class _LogSink:
    """A file receiving a background command's output as it arrives.

    Opened at the moment a command goes to the background (so a short
    foreground `ls` never touches the disk); the output already collected is
    written first. All writes are serialised by the session's reader thread
    and the attach site under one lock, so lines never interleave."""

    def __init__(self, path):
        self.path = path
        self._fh = open(path, "a", encoding="utf-8", errors="replace")

    def write(self, text):
        try:
            self._fh.write(text)
            self._fh.flush()
        except (OSError, ValueError):
            pass

    def close(self):
        try:
            self._fh.close()
        except (OSError, ValueError):
            pass


def _open_log_sink(sid, home_cwd):
    """A sink under home_cwd/.agent/exec for session sid, or None when the
    directory cannot be made (read-only home, odd permissions): the command
    still runs, only the file is missing. Prunes to _EXEC_LOG_KEEP files."""
    try:
        d = os.path.join(home_cwd, _EXEC_LOG_DIR)
        os.makedirs(d, exist_ok=True)
        gi = os.path.join(d, ".gitignore")
        if not os.path.exists(gi):
            with open(gi, "w") as fh:
                fh.write("*\n")
        logs = sorted(
            (p for p in Path(d).glob("*.log")),
            key=lambda p: p.stat().st_mtime,
        )
        for old in logs[: max(0, len(logs) - (_EXEC_LOG_KEEP - 1))]:
            try:
                old.unlink()
            except OSError:
                pass
        import time as _t
        name = f"{sid}-{_t.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}.log"
        return _LogSink(os.path.join(d, name))
    except OSError:
        return None


def _wait_for_exit(proc, seconds):
    """Block until proc exits or seconds pass; a double-Escape cancels the
    wait (not the process). Returns True when the process has exited."""
    import time as _t
    try:
        import cancel as _c
    except ImportError:
        _c = None
    deadline = _t.monotonic() + seconds
    while proc.poll() is None:
        if _c is not None and _c.is_cancelled():
            raise _c.CancelledError()
        if _t.monotonic() >= deadline:
            return False
        _t.sleep(0.05)
    return True


def polled_session(args):
    """The id of the still-running background session this call only looks at: a poll by
    session_id, or a command that reads the session's log file. Else None."""
    if not isinstance(args, dict):
        return None
    command, sid = args.get("command"), args.get("session_id")

    def live(session):
        p = session.get("bg_proc")
        return p is not None and p.poll() is None
    if not command:
        return sid if isinstance(sid, str) and sid in _sessions and live(_sessions[sid]) else None
    if isinstance(command, str):
        for sid, session in list(_sessions.items()):
            path = session.get("log_path")
            if path and os.path.basename(path) in command and live(session):
                return sid
    return None


def _poll_note(session, wait):
    """A line for the 3rd, 6th, 12th … look at a job that is still running, by a caller that
    does not block for it: each look is a whole model request."""
    if wait >= 30:
        session["polls"] = 0
        return ""
    n = session["polls"] = session.get("polls", 0) + 1
    if n % 3 or (n // 3) & (n // 3 - 1):
        return ""
    return (f"\n[checked {n} times without waiting. To block until it exits, call this again with "
            f"wait=300; or go on with other work, its exit arrives by itself. If it should be "
            f"done by now, look at what it is stuck on.]")


def _log_note(session):
    p = session.get("log_path")
    return f"; full output: {p}" if p else ""


_FINISHED_TAIL = 1500


def _track_session(sid, command):
    """A background session is a bus source from the moment it detaches."""
    if _bus is None:
        return
    try:
        _bus.source_started(sid, "session", note=command)
    except Exception:  # noqa: BLE001 — tracking is best effort
        pass


def _own_session_if_busy(sid, session):
    """A command going to the background while `session` still runs an earlier one gets a
    session of its own. Otherwise the new process overwrote the old record: the old reader
    thread kept writing its output and exit code over the new job's, and the finished item
    on the bus named the wrong command. Returns (sid, session, note); the note is "" when
    the session was free. A split session is temporary, cleaned up at exit, and is allowed
    past the temp-session cap, since the alternative is a corrupted record."""
    bg = session.get("bg_proc")
    if bg is None or bg.poll() is not None:
        return sid, session, ""
    new_sid = f"agent-tmp-{secrets.token_hex(4)}"
    _sessions[new_sid] = {"bg_proc": None, "bg_output": ""}
    _temp_session_ids.append(new_sid)
    return new_sid, _sessions[new_sid], (f" (session {sid} is still running its earlier "
                                        f"command, so this one has its own session)")


def _session_reported(sid):
    """The model read this session's exit from a poll: the bus item for it is redundant.
    Take it back if it is queued, forget the source."""
    if _bus is None:
        return
    try:
        _bus.retract(sid)
        _bus.forget(sid)
    except Exception:  # noqa: BLE001
        pass


def _session_finished(sid, session, rc):
    """One bus item when a background process exits, so the agent needs no poll:
    the exit code and the output tail, with the log pointer for the rest."""
    if _bus is None or session.get("killed"):
        return   # killed by cleanup at exit: nobody is waiting for that exit code
    out = session.get("bg_output", "") or ""
    tail = out[-_FINISHED_TAIL:]
    if len(out) > _FINISHED_TAIL:
        tail = "…" + tail
    try:
        _bus.source_finished(sid, f"[session: {sid}] exit={rc} (background process finished"
                                  f"{_log_note(session)})\n{tail}".rstrip())
    except Exception:  # noqa: BLE001
        pass

# Config-based command guards — loaded once from config.json on first use.
_command_guards: list | None = None
_command_guards_loaded = False


def _load_command_guards() -> list:
    """Load command_guards from CWD/config.json. Returns compiled guard list, cached."""
    global _command_guards, _command_guards_loaded
    if _command_guards_loaded:
        return _command_guards or []
    _command_guards_loaded = True
    try:
        import json as _json
        config_path = Path(os.getcwd()) / "config.json"
        if not config_path.exists():
            return []
        with open(config_path, "r", encoding="utf-8") as _f:
            cfg = _json.load(_f)
        raw = cfg.get("command_guards", [])
        if not isinstance(raw, list):
            return []
        compiled = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            pattern = entry.get("pattern")
            message = entry.get("message")
            if not pattern or not message:
                continue
            try:
                compiled.append({
                    "regex": re.compile(str(pattern), re.IGNORECASE | re.DOTALL),
                    "message": str(message),
                })
            except re.error:
                pass  # skip malformed patterns
        _command_guards = compiled
    except Exception:
        pass
    return _command_guards or []


# ── Always-on catastrophic-command guard (accidental system-wipe protection) ──
# Independent of config (unlike command_guards) so it protects even an
# unconfigured agent. Conservative by design — blocks only UNAMBIGUOUS
# system-destroyers, never legit `rm -rf ./build` / `/tmp/...`. Override only via
# env AGENT_ALLOW_CATASTROPHIC=1 or config "allow_catastrophic_commands": true.
_SYSTEM_DIRS = ("/", "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib64",
                "/proc", "/root", "/run", "/sbin", "/sys", "/usr", "/var", "/opt")
_ROOT_TARGETS = {"/", "/*", "~", "~/", "$HOME", "${HOME}", "$HOME/", "*"}


def _catastrophic_allowed() -> bool:
    if str(os.environ.get("AGENT_ALLOW_CATASTROPHIC", "")).lower() in ("1", "true", "yes"):
        return True
    try:
        import json as _json
        for p in (Path(os.getcwd()) / ".agent" / "config.json",
                  Path(os.getcwd()) / "config.json"):
            if p.exists():
                with open(p, encoding="utf-8") as _f:
                    return bool(_json.load(_f).get("allow_catastrophic_commands", False))
    except Exception:
        pass
    return False


def _is_catastrophic(command: str):
    """Return a short reason string if `command` is unambiguously system-
    destroying, else None. Splits on shell separators and inspects each simple
    command; conservative — targets must be root/home/system paths, not subdirs."""
    for part in re.split(r"&&|\|\||[;\n|&]", command):
        toks = part.strip().split()
        i = 0
        while i < len(toks) and (toks[i] in ("sudo", "env", "nohup", "time", "doas")
                                 or ("=" in toks[i] and not toks[i].startswith("-"))):
            i += 1
        if i >= len(toks):
            continue
        cmd = os.path.basename(toks[i].strip("\"'"))
        args = toks[i + 1:]
        pos = [a.strip("\"'") for a in args if not a.startswith("-")]
        flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
        longs = [a for a in args if a.startswith("--")]
        if cmd == "rm":
            has_r = "r" in flags or "R" in flags or "--recursive" in longs
            has_f = "f" in flags or "--force" in longs
            if has_r and has_f:
                for t in pos:
                    tnorm = t.rstrip("/") or "/"
                    if t in _ROOT_TARGETS or tnorm in _SYSTEM_DIRS or t.startswith("/*"):
                        return f"rm -rf on {t}"
        elif cmd == "dd":
            if any(re.match(r"of=/dev/(sd|hd|nvme|vd|mmcblk|disk|xvd)", a) for a in args):
                return "dd writing to a raw block device"
        elif cmd == "mkfs" or cmd.startswith("mkfs."):
            if any(a.startswith("/dev/") for a in pos):
                return "mkfs on a device"
        elif cmd in ("wipefs", "shred", "fdisk", "sgdisk", "parted") and \
                any(a.startswith("/dev/") for a in pos):
            return f"{cmd} on a device"
    # whole-command patterns
    if re.search(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:?\s*&\s*\}\s*;?\s*:", command):
        return "fork bomb"
    if re.search(r">\s*/dev/(sd|hd|nvme|vd|mmcblk|xvd)", command):
        return "redirect to a raw block device"
    if re.search(r"\b(chmod|chown)\s+(-[a-zA-Z]*R[a-zA-Z]*|--recursive)\b[^\n;|&]*\s/(\s|$|;|\|)", command):
        return "recursive chmod/chown on /"
    return None


def _derive_main_session():
    """Derive a stable main session name from the agent's working directory."""
    cwd = os.getcwd()
    agent_name = os.path.basename(cwd)
    path_hash = hashlib.md5(cwd.encode()).hexdigest()[:6]
    return f"agent-{agent_name}-{path_hash}"


def _session_for_log_name(name):
    """The live session whose log file (basename, with or without .log, or full path)
    or id-plus-suffix `name` is; None when it is none of them. The longest id wins so
    'agent-x' never claims 'agent-x-y-…'."""
    base = os.path.basename(str(name))
    if base.endswith(".log"):
        base = base[:-4]
    for sid in sorted(_sessions, key=len, reverse=True):
        if base == sid or base.startswith(sid + "-"):
            return sid
    return None


def _get_or_create_session(session_id=None, new_session=False):
    """Get an existing session or create a new one. Returns (session_id, error)."""
    global _main_session_id

    if session_id:
        if session_id not in _sessions:
            # The detach note names the session and its log file, whose basename is
            # the session id plus a timestamp and a suffix; a model that polls with
            # the basename (or the path) means the session, so resolve it (observed
            # 2026-11-02: one wasted poll and a session left unread).
            resolved = _session_for_log_name(session_id)
            if resolved:
                return resolved, None
            return None, (
                f"Error: session '{session_id}' does not exist — it either "
                f"expired or belongs to a previous agent.py process. "
                f"Omit session_id to start a fresh default session."
            )
        return session_id, None

    if new_session:
        # Clean up finished temp sessions
        _temp_session_ids[:] = [s for s in _temp_session_ids if s in _sessions]
        if len(_temp_session_ids) >= _MAX_TEMP_SESSIONS:
            return None, (
                f"Error: temporary session limit reached ({_MAX_TEMP_SESSIONS}). "
                f"Active temp sessions: {', '.join(_temp_session_ids)}. "
                f"Use an existing session_id or wait for one to be cleaned up."
            )
        sid = f"agent-tmp-{secrets.token_hex(4)}"
        _sessions[sid] = {"bg_proc": None, "bg_output": ""}
        _temp_session_ids.append(sid)
        return sid, None

    # Main session
    if _main_session_id and _main_session_id in _sessions:
        return _main_session_id, None

    sid = _derive_main_session()
    _sessions[sid] = {"bg_proc": None, "bg_output": ""}
    _main_session_id = sid
    return sid, None


def _read_bg_output(proc, session, sink=None, sid=None):
    """Background thread: read process output incrementally, mirroring every
    line to the session's log file when there is one. Tells the bus at exit."""
    parts = []
    try:
        for line in proc.stdout:
            parts.append(line)
            session["bg_output"] = "".join(parts)
            if sink is not None:
                sink.write(line)
        proc.wait()
    except Exception as e:
        parts.append(f"\nError reading output: {e}\n")
    session["bg_output"] = "".join(parts)
    session["last_rc"] = proc.returncode
    if sink is not None:
        sink.close()
    if sid:
        _session_finished(sid, session, proc.returncode)


def cleanup_temp_sessions():
    """Kill all temporary sessions and their background processes."""
    for sid in _temp_session_ids[:]:
        session = _sessions.pop(sid, None)
        if session and session.get("bg_proc"):
            session["killed"] = True
            try:
                session["bg_proc"].kill()
            except Exception:
                pass
    _temp_session_ids.clear()


# Clean up if the process exits unexpectedly
atexit.register(cleanup_temp_sessions)


def fn(command: str = "", session_id: str = "", timeout: float = 120,
       background: bool | None = None, new_session: bool = False,
       cwd: str = "", env: dict | None = None, wait: float = 0) -> str:
    """Execute a shell command in the agent's working directory.

    Args:
        command: Shell command to execute. If empty, checks on a background session.
        wait: With no command: block up to this many seconds for the session's
             background process to finish before answering (0 = answer at once).
        session_id: Existing session to reuse (only for background process polling).
        timeout: Max seconds to wait (default 120). LLM-calling scripts may need 300+.
        background: If true, start the command and return immediately. If omitted,
             the command is waited on for up to 10 seconds and then continues in the
             background (poll with session_id). If false, wait for the full timeout.
        new_session: If true, create a new temporary session for parallel work.
        cwd: Working directory for this invocation. If empty, uses the agent's home
             directory. Must be an existing directory. This is the clean alternative
             to 'cd /abs/path && cmd' for running commands outside the repo tree.
        env: Optional dict of extra environment variables to set for this command.
             Merged on top of the inherited process environment (including any
             auto-injected PYTHONPATH). Does not replace the full environment.
    """
    if command is None:
        command = ""
    elif not isinstance(command, str):
        return f"Error: command must be a string, got {type(command).__name__!r}"
    if not isinstance(session_id, str):
        if session_id is None:
            session_id = ""
        else:
            return f"Error: session_id must be a string, got {type(session_id).__name__!r}"
    if '\x00' in session_id:
        return "Error: session_id contains a null byte, which is not allowed"
    if not command.strip() and not session_id:
        return "Error: command cannot be empty"
    if '\x00' in command:
        return "Error: command contains a null byte, which is not allowed"

    if timeout is None:
        timeout = 120
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
        return f"Error: timeout must be a number, got {type(timeout).__name__!r}"
    if not math.isfinite(timeout) or timeout <= 0:
        return "Error: timeout must be a finite positive number"
    if wait is None:
        wait = 0
    if not isinstance(wait, (int, float)) or isinstance(wait, bool):
        return f"Error: wait must be a number, got {type(wait).__name__!r}"
    if not math.isfinite(wait) or wait < 0:
        return "Error: wait must be a finite non-negative number"

    # background and new_session must be actual booleans (or 0/1 integers).
    # Strings like "false" are non-empty and therefore truthy — an LLM passing
    # background="false" would silently start a background process (#885).
    _auto_detach = background is None
    if background is None:
        background = False
    if new_session is None:
        new_session = False
    for _param_name, _param_val in (("background", background), ("new_session", new_session)):
        if isinstance(_param_val, bool):
            pass  # correct type
        elif isinstance(_param_val, int) and _param_val in (0, 1):
            pass  # 0/1 integer is an accepted boolean stand-in
        else:
            _hint = " Pass true or false without quotes." if isinstance(_param_val, str) else ""
            return (
                f"Error: '{_param_name}' must be a boolean, "
                f"got {type(_param_val).__name__!r}: {_param_val!r}.{_hint}"
            )

    if env is not None and not isinstance(env, dict):
        return f"Error: env must be a dict or None, got {type(env).__name__!r}"
    if env is not None:
        for k, v in env.items():
            if not isinstance(k, str):
                return (
                    f"Error: env keys must be strings, "
                    f"got {type(k).__name__!r}: {k!r}"
                )
            if not re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', k):
                return (
                    f"Error: env key {k!r} is not a valid environment variable name "
                    f"(letters, digits, underscores, not starting with a digit)"
                )
            if not isinstance(v, str):
                return (
                    f"Error: env values must be strings; "
                    f"key {k!r} has type {type(v).__name__!r}"
                )
            if '\x00' in v:
                return (
                    f"Error: env value for key {k!r} contains a null byte, "
                    f"which is not allowed in environment variable values"
                )
            if '\n' in v or '\r' in v:
                return (
                    f"Error: env value for key {k!r} contains a newline character, "
                    f"which is not allowed in environment variable values"
                )

    if cwd is None:
        cwd = ""
    elif not isinstance(cwd, str):
        return f"Error: cwd must be a string, got {type(cwd).__name__!r}"
    if cwd:
        if '\x00' in cwd:
            return "Error: cwd contains a null byte, which is not allowed"
        cwd_path = Path(cwd)
        if not cwd_path.exists():
            return f"Error: cwd '{cwd}' does not exist"
        if not cwd_path.is_dir():
            return f"Error: cwd '{cwd}' is not a directory"

    sid, err = _get_or_create_session(session_id, new_session)
    if err:
        return err
    session = _sessions[sid]

    # ── Polling (no command) ──────────────────────────────────────────
    if not command:
        bg = session.get("bg_proc")
        if bg:
            if wait > 0 and bg.poll() is None:
                _wait_for_exit(bg, wait)
            if bg.poll() is not None:
                # The reader thread publishes the last lines a moment after
                # the process exits; give it that moment.
                _wait_for_exit(bg, 0)
                for _ in range(20):
                    if session.get("last_rc") is not None:
                        break
                    __import__("time").sleep(0.05)
                output = session.get("bg_output", "")
                rc = bg.returncode
                session["bg_proc"] = None
                session["last_rc"] = rc
                _session_reported(sid)
                return (f"[session: {sid}] exit={rc} (background process finished"
                        f"{_log_note(session)})\n{output}")
            output = session.get("bg_output", "")
            tail = output[-4000:] if len(output) > 4000 else output
            return (f"[session: {sid}] (still running) wait=N blocks up to N s for it "
                    f"to finish{_log_note(session)}\n{tail}{_poll_note(session, wait)}")
        if session.get("last_rc") is not None:
            # Finished on an earlier poll: the result stays readable (a tool
            # result compressed away in the conversation is not lost).
            output = session.get("bg_output", "")
            tail = output[-4000:] if len(output) > 4000 else output
            return (f"[session: {sid}] exit={session['last_rc']} (finished earlier"
                    f"{_log_note(session)})\n{tail}")
        return f"[session: {sid}] (idle)"

    if session.get("bg_proc") is None:
        # A new command in this session supersedes the kept result.
        session["last_rc"] = None
        session["log_path"] = None
        session["bg_output"] = ""
        session["polls"] = 0

    # ── Guards ────────────────────────────────────────────────────────

    # Every command runs from the agent's home directory, unless cwd overrides it
    home_cwd = os.getcwd()
    run_cwd = str(Path(cwd).resolve()) if cwd else home_cwd

    # Catch /home/user path hallucination before the shell wastes a round-trip.
    # /home/user is a training-data placeholder that doesn't exist on this system.
    if '/home/user' in command and not os.path.exists('/home/user'):
        return (
            f"Error: '/home/user' does not exist on this system. "
            f"Your working directory is '{home_cwd}'. "
            f"Use relative paths or absolute paths under '{home_cwd}'."
        )

    # Rewrite bare `python` to `python3` when `python` is not on PATH.
    # Many systems only have python3; `python` is a training-data default that
    # generates "command not found" on the first try and wastes a round-trip.
    if re.search(r'(?<![/\w])python\s', command) and not os.path.exists('/usr/bin/python'):
        import shutil
        if not shutil.which('python') and shutil.which('python3'):
            command = re.sub(r'(?<![/\w])python(\s)', r'python3\1', command)

    # Always-on catastrophic-command guard (accidental system-wipe protection).
    # Runs BEFORE config guards and independent of any config, so an unconfigured
    # agent still can't `rm -rf /` etc. Override only via env
    # AGENT_ALLOW_CATASTROPHIC=1 or config "allow_catastrophic_commands": true.
    if not _catastrophic_allowed():
        _cat = _is_catastrophic(command)
        if _cat:
            return (
                f"Error: BLOCKED — refusing to run what looks like a "
                f"catastrophic command ({_cat}) that could irreversibly wipe "
                f"the system. If this is genuinely intended, set "
                f"'allow_catastrophic_commands': true in config.json (or export "
                f"AGENT_ALLOW_CATASTROPHIC=1) and re-run."
            )

    # Config-based command guards: patterns from config.json["command_guards"].
    for _guard in _load_command_guards():
        if _guard["regex"].search(command):
            return _guard["message"]

    # Detect trailing shell `&` (background operator) in a foreground exec_command call.
    # When a command ends with `&`, bash forks the child but the child process inherits
    # exec_command's stdout pipe.  Bash exits immediately, but exec_command's reader
    # thread blocks on that pipe until the child exits — which for a server means
    # blocking for the full timeout (120s) even though the process started successfully.
    # Solution: use background=true in exec_command instead of `&` in the command.
    # Guard: match `&` at end of last non-empty line, excluding `&&`, `2>&1`, `>&`, `&>`.
    if not background:
        _last_line = command.rstrip().split('\n')[-1].rstrip()
        if re.search(r'(?<![&>])(?<!\d>)&\s*$', _last_line) and not re.search(r'&&\s*$', _last_line):
            _bg_example = re.sub(r'\s*&\s*$', '', _last_line).strip()
            return (
                "Error: command ends with '&' (shell background operator) but "
                "exec_command is in foreground mode. The backgrounded process inherits "
                "exec_command's stdout pipe, so exec_command blocks for the full timeout "
                "waiting for that pipe to close — even though the process started fine.\n"
                "Use background=true in exec_command instead:\n"
                f"  exec_command(command='{_bg_example}', background=true)\n"
                "Then poll with the returned session_id to check output."
            )

    # Block cd to paths outside the repo tree.
    # Relative cd (cd ../shared && ...) is fine — only block absolute paths and ~ expansion
    # that leave the repo.
    # We use a more flexible regex to catch 'cd path && cmd' even with varied spacing
    cd_match = re.search(r'^cd\s+(\S+)\s*&&\s*(.+)', command)
    if cd_match:
        target_dir = cd_match.group(1)
        # Expand ~ so we can check the resolved path
        expanded = os.path.expanduser(target_dir)
        # Only check absolute paths (relative ones are fine — they stay in the repo)
        if os.path.isabs(expanded):
            # Resolve symlinks to avoid blocking valid in-tree paths accessed via symlinks
            resolved_expanded = os.path.realpath(expanded)
            
            # To determine the repo root, we look at the current working directory.
            # In this environment, the agent is always in a worktree directory.
            # The repo root is the parent of the worktree.
            repo_root = os.path.realpath(os.path.dirname(home_cwd))
            
            # Use os.sep to ensure we match whole path components and avoid prefix collisions
            # (e.g., /foo-other should not be seen as starting with /foo)
            norm_resolved = resolved_expanded.rstrip(os.sep)
            norm_root = repo_root.rstrip(os.sep)
            
            # We allow cd if the resolved path is the repo root or is inside the repo root.
            # We check for norm_root + os.sep to ensure we are matching a directory component.
            if not (norm_resolved == norm_root or norm_resolved.startswith(norm_root + os.sep)):
                return (
                    f"Error: You are trying to cd to '{target_dir}' which is outside "
                    f"your repo tree ('{repo_root}'). Your working directory is "
                    f"'{home_cwd}'. Use relative paths — the session is already in "
                    f"the correct directory."
                )

    # Worktree path guard: ensure worktrees are created in WORKTREE_ROOT
    # Anchored to shell separators so heredoc bodies/quoted strings don't false-positive.
    wt_match = re.search(r'(?:^|&&\s*|;\s*|\|\|?\s*)git\s+worktree\s+add\s+(\S+)', command)
    if wt_match:
        wt_root = os.environ.get("WORKTREE_ROOT")
        if wt_root:
            wt_path = wt_match.group(1)
            if not wt_path.startswith(wt_root):
                return (
                    f"ERROR: Worktree must be created under {wt_root}, not {wt_path}. "
                    f"Use: git worktree add {wt_root}/<branch-slug> -b <branch-name>"
                )

    # Pre-merge validation: ensure PR has a valid linked issue (CICD mode)
    # Cycle 96: skip for python3/python invocations — guard regexes match
    # CICD keywords appearing as string literals inside python -c scripts.
    # Cycle 98: anchor to shell separators so `cd path && python3 -c "...gh pr
    # merge N..."` patterns (reviewer verification scripts) don't trigger.
    if os.environ.get("CICD_MODE") and not re.match(r'\s*python3?\s', command):
        merge_match = re.search(
            r'(?:^|&&\s*|;\s*|\|\|?\s*|\n\s*)gh\s+pr\s+merge\s+(\d+)', command
        )
        if merge_match:
            import subprocess as _sp
            pr_num = merge_match.group(1)
            check_cmd = f"gh pr view {pr_num} --json body --jq '.body'"
            check_result = _sp.run(
                check_cmd, shell=True, capture_output=True, text=True, cwd=home_cwd
            )
            body = check_result.stdout.strip()
            closes_match = re.search(r'Closes\s+#(\d+)', body)
            if not closes_match:
                return (
                    f"BLOCKED: PR #{pr_num} body does not contain 'Closes #N' "
                    f"with a valid issue number. "
                    f"Per decision matrix, CICD PRs without a linked issue "
                    f"must be CLOSE'd, not merged."
                )
            issue_num = closes_match.group(1)
            verify_cmd = f"gh issue view {issue_num} --json number,state"
            verify_result = _sp.run(
                verify_cmd, shell=True, capture_output=True, text=True, cwd=home_cwd
            )
            if verify_result.returncode != 0:
                return (
                    f"BLOCKED: PR #{pr_num} references issue #{issue_num} "
                    f"but that issue does not exist or cannot be read. "
                    f"Per decision matrix, CICD PRs without a valid linked "
                    f"issue must be CLOSE'd."
                )

    # Shell write guard: if writing to an existing file that hasn't been
    # read or written yet this session, require a read first.
    write_target = _extract_write_target(command)
    if write_target:
        target_path = Path(write_target)
        if not target_path.is_absolute():
            target_path = Path(run_cwd) / target_path
        try:
            resolved = str(target_path.resolve())
        except (OSError, ValueError):
            resolved = str(target_path)
        if target_path.exists() and resolved not in _accessed_files:
            return (
                f"'{write_target}' exists but you haven't read it this session. "
                f"Read the file first (file tool or cat) to verify your changes "
                f"won't overwrite important content, then retry."
            )
        # Track the write so subsequent commands know it's been touched
        _accessed_files.add(resolved)

    # ── Auto-inject PYTHONPATH if a git root is found and PYTHONPATH not set ──
    _auto_env = _build_env_with_pythonpath(run_cwd)

    # ── Merge caller-supplied env vars on top of the base environment ──
    if env:
        base = _auto_env if _auto_env is not None else os.environ.copy()
        # Special-case PYTHONPATH: if the caller supplies their own PYTHONPATH *and*
        # the base env already contains an auto-injected git-root PYTHONPATH, prepend
        # the caller's value so both paths are available.  Without this, a caller
        # that passes env={'PYTHONPATH': '/extra'} would silently clobber the auto-
        # injected repo root, breaking project-local imports inside the subprocess.
        merged_env = dict(env)
        caller_pp = merged_env.get("PYTHONPATH", "")
        base_pp = base.get("PYTHONPATH", "")
        if caller_pp and base_pp and base_pp not in caller_pp:
            merged_env["PYTHONPATH"] = caller_pp + os.pathsep + base_pp
        _auto_env = {**base, **merged_env}

    # Resolve bash once for both execution paths. None (Windows-only) means no
    # usable Git-Bash — surface a clear error rather than invoking the WSL stub.
    _bash = _bash_exe()
    if _bash is None:
        return _no_bash_error()

    # ── Background execution ──────────────────────────────────────────
    # No command may read the keyboard behind the input box: it gives up the terminal, and
    # its sudo asks through the agent's own prompt (sudo_prompt.py).
    _argv = _sudo.detached_argv([_bash, '-c', f'exec 2>&1; {command}'])
    _ask_token, _auto_env = _sudo.BROKER.register(command, run_cwd, _auto_env,
                                                  foreground=not background)
    if background:
        try:
            proc = subprocess.Popen(
                _argv,
                cwd=run_cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding='utf-8',
                errors='replace',
                env=_auto_env,
            )
        except Exception as e:
            _sudo.BROKER.forget(_ask_token)
            return f"Error: starting background command: {e}"
        sid, session, split_note = _own_session_if_busy(sid, session)
        sink = _open_log_sink(sid, home_cwd)
        session["bg_proc"] = proc
        session["bg_output"] = ""
        session["last_rc"] = None
        session["log_path"] = sink.path if sink else None
        _track_session(sid, command)
        def _read_then_forget():
            _read_bg_output(proc, session, sink, sid)
            _sudo.BROKER.forget(_ask_token)

        t = threading.Thread(target=_read_then_forget, daemon=True)
        t.start()
        return (f"[session: {sid}]{split_note}\nCommand started in background. Its exit "
                f"arrives by itself; wait() blocks until it (or anything else) does. Poll "
                f"with session_id to read output meanwhile{_log_note(session)}.")

    # ── Foreground execution ──────────────────────────────────────────
    # Collect stdout in a background reader thread so the main thread
    # can poll the cancel flag (double-Escape) and deadline without
    # blocking on subprocess.run(). When cancel fires, the subprocess
    # is killed immediately and CancelledError propagates to the caller.
    try:
        import cancel as _cancel_mod
        _cancel_available = True
    except ImportError:
        _cancel_available = False

    import time as _time

    _saved_modes = _terminal_modes()
    try:
        proc = subprocess.Popen(
            _argv,
            cwd=run_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding='utf-8',
            errors='replace',
            env=_auto_env,
        )
    except Exception as e:
        _sudo.BROKER.forget(_ask_token)
        return f"Error: running command: {e}"

    deadline = _time.monotonic() + timeout
    output_parts: list = []
    _reader_done = threading.Event()

    # _COLLECT_CAP is slightly larger than _MAX_OUTPUT_BYTES so we can still
    # detect truncation and append a notice.  Reading stops as soon as the
    # accumulated byte count exceeds this limit, preventing OOM on commands
    # that produce many megabytes of output (e.g. `yes`, `python -c "print('x'*10_000_000)"`).
    _COLLECT_CAP = _MAX_OUTPUT_BYTES * 4  # 128 KB hard read limit

    # The log sink is attached only if the command is detached; the reader
    # and the attach site share this lock so the backlog and later lines
    # land in the file in order.
    _sink_lock = threading.Lock()
    _sink_box: list = [None]
    _capped = [False]

    def _collect_stdout():
        bytes_collected = 0
        try:
            for chunk in iter(proc.stdout.readline, ''):
                with _sink_lock:
                    if not _capped[0]:
                        output_parts.append(chunk)
                    if _sink_box[0] is not None:
                        _sink_box[0].write(chunk)
                if _capped[0]:
                    continue  # past the in-memory cap: file only, pipe kept drained
                bytes_collected += len(chunk.encode('utf-8', errors='replace'))
                if bytes_collected > _COLLECT_CAP:
                    _capped[0] = True
        except Exception:
            pass
        finally:
            with _sink_lock:
                if _sink_box[0] is not None:
                    _sink_box[0].close()
            _reader_done.set()

    reader_thread = threading.Thread(target=_collect_stdout, daemon=True)
    reader_thread.start()

    timed_out = False
    detached = False
    _POLL_INTERVAL = 0.05  # 50 ms — responsive to double-Escape
    _detach_at = _time.monotonic() + _DETACH_AFTER_S if (_auto_detach and timeout > _DETACH_AFTER_S) else None

    _tick = _time.monotonic()
    try:
        while not _reader_done.wait(timeout=_POLL_INTERVAL):
            if _cancel_available and _cancel_mod.is_cancelled():
                proc.kill()
                proc.wait()
                reader_thread.join(timeout=1.0)
                raise _cancel_mod.CancelledError()
            if _sudo.BROKER.asking(_ask_token):     # the user is typing: the clock stops
                _now = _time.monotonic()
                deadline += _now - _tick
                _detach_at = _detach_at + _now - _tick if _detach_at is not None else None
            _tick = _time.monotonic()
            if _detach_at is not None and _time.monotonic() > _detach_at:
                # Still running: hand the process to the session and return.
                detached = True
                break
            if _time.monotonic() > deadline:
                proc.kill()
                proc.wait()
                reader_thread.join(timeout=1.0)
                timed_out = True
                break
    finally:
        # Ensure the reader thread always finishes before we proceed.
        if detached:
            _sudo.BROKER.detached(_ask_token)
        else:
            _sudo.BROKER.forget(_ask_token)
            reader_thread.join(timeout=2.0)
        _restore_terminal_modes(_saved_modes)

    if detached:
        sid, session, split_note = _own_session_if_busy(sid, session)
        with _sink_lock:
            sink = _open_log_sink(sid, home_cwd)
            if sink is not None:
                sink.write("".join(output_parts))
                if _capped[0]:
                    sink.write("\n[output between the 128 KB cap and detaching was not kept]\n")
                _sink_box[0] = sink
        session["bg_proc"] = proc
        session["bg_output"] = "".join(output_parts)
        session["last_rc"] = None
        session["log_path"] = sink.path if sink else None

        _track_session(sid, command)

        def _mirror():
            while reader_thread.is_alive():
                session["bg_output"] = "".join(output_parts)
                reader_thread.join(timeout=0.1)
            proc.wait()
            session["bg_output"] = "".join(output_parts)
            session["last_rc"] = proc.returncode
            _sudo.BROKER.forget(_ask_token)
            _session_finished(sid, session, proc.returncode)

        threading.Thread(target=_mirror, daemon=True).start()
        tail = session["bg_output"][-4000:]
        return (
            f"[session: {sid}]{split_note} (still running after {_DETACH_AFTER_S:g}s — continuing in background; "
            f"its exit arrives by itself, or wait() blocks until it does; poll with "
            f"session_id=\"{sid}\", wait=N to read output meanwhile{_log_note(session)})\n{tail}"
        )

    if timed_out:
        partial = "".join(output_parts).rstrip('\n')
        _is_pytest = 'pytest' in command or 'py.test' in command
        _pytest_hint = (
            " If running a large test suite, split into per-file runs "
            "(e.g. `python3 -m pytest tests/test_foo.py`) or add `-x` to stop on first failure."
            if _is_pytest else ""
        )
        if partial:
            return (
                f"[session: {sid}] (timed out after {timeout}s — partial output below)\n"
                f"{partial}\n"
                f"The command is no longer running. Try a shorter operation or "
                f"use background=true for long-running commands.{_pytest_hint}"
            )
        return (
            f"[session: {sid}] (timed out after {timeout}s)\n"
            f"The command is no longer running. Try a shorter operation or "
            f"use background=true for long-running commands.{_pytest_hint}"
        )

    proc.wait()

    class _Result:
        returncode = proc.returncode
        stdout = "".join(output_parts)

    result = _Result()
    raw = result.stdout.rstrip('\n')
    if len(raw) > _MAX_OUTPUT_BYTES:
        output = (
            raw[:_MAX_OUTPUT_BYTES]
            + f"\n[output truncated: {len(raw)} bytes total, showing first {_MAX_OUTPUT_BYTES}]"
        )
    else:
        output = raw

    # Post-write sanitizer: strip trailing EOF/heredoc junk from written files.
    # Qwen generates heredocs like: cat > file << 'EOF'\n...\nEOF 2>&1
    # The "EOF 2>&1" sometimes ends up as literal file content.
    if result.returncode == 0 and write_target:
        try:
            wt = Path(write_target)
            if not wt.is_absolute():
                wt = Path(run_cwd) / wt
            if wt.exists() and wt.is_file():
                text = wt.read_text(encoding='utf-8', errors='replace')
                # Strip trailing heredoc terminators: EOF, EOF 2>&1, JSONEOF 2>&1, etc.
                cleaned = re.sub(r'\n\s*(?:JSON|YAML|SH|PY)?EOF(?:\s+2>&1)?\s*$', '\n', text)
                if cleaned != text:
                    wt.write_text(cleaned, encoding='utf-8')
        except Exception:
            pass

    # Track shell reads (cat/head/tail <file>) so they count toward access
    if result.returncode == 0:
        read_match = re.match(r'^\s*(?:cat|head|tail|less|more)\s+(\S+)', command)
        if read_match:
            read_target = read_match.group(1)
            if not read_target.startswith('-'):  # skip flags like -n
                rp = Path(read_target)
                if not rp.is_absolute():
                    rp = Path(run_cwd) / rp
                try:
                    _accessed_files.add(str(rp.resolve()))
                except (OSError, ValueError):
                    pass

    return f"[session: {sid}] exit={result.returncode}\n{output}"


definition = {
    "type": "function",
    "function": {
        "name": "exec_command",
        "description": (
            "Execute a shell command. "
            "Every command starts from the agent's home directory by default — "
            "pass cwd='/abs/path' to run in a different directory. "
            "Set new_session=true to create a temporary session for background work "
            "(e.g., running a server). "
            "Temp sessions are cleaned up at end of cycle. "
            "Commands that call the LLM or do heavy computation may take minutes — "
            "the default timeout is 120s. For long-running commands (a full test suite, a build), "
            "use background=true, then call again with only session_id and wait=<seconds>: that one "
            "call blocks until the command finishes and returns its exit code and output, instead of "
            "a sleep/poll loop. Every background or detached command also streams its complete output "
            "to a file under .agent/exec/ (the path is in the result), so it can be grepped after the "
            "tool result has been compressed; the finished result stays readable from a later poll of "
            "the same session. "
            "To write a file, use `file(action=\"write\", ...)` instead of echo redirects or heredocs — it handles special characters correctly. "
            "You can write files via shell (cat >, heredocs). "
              "For existing files, you must read them first (cat or file tool) in this session. "
              "Worktrees must be created under WORKTREE_ROOT. "
              "When running `python3 -c` or a Python script that imports project-local modules, "
              "prepend `PYTHONPATH=<repo_root>` to the command, "
              "e.g. `PYTHONPATH=<repo> python3 -c 'import tools; ...'`. "
              "Without this, imports of project modules will fail with ModuleNotFoundError. "
              "Note: PYTHONPATH is auto-injected when a .git directory is found in an ancestor "
              "of the working directory and PYTHONPATH is not already set. "
              "For listing directory contents, use `file(action=\"list\", ...)` instead of `ls` — "
              "it returns structured, filtered output. Reserve `exec_command` for operations that have no dedicated tool."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Shell command to execute. If empty, checks on a background session.",
                    "default": "",
                },
                "session_id": {
                    "type": "string",
                    "description": "Existing session ID for polling a background process.",
                    "default": "",
                },
                "timeout": {
                    "type": "number",
                    "description": "Max seconds to wait for the command to finish (default 120). LLM-calling scripts may need 300+.",
                    "default": 120,
                },
                "background": {
                    "type": "boolean",
                    "description": "If true, start the command and return immediately. If omitted, waits up to 10s then continues in the background (poll with session_id). If false, waits for the full timeout.",
                },
                "wait": {
                    "type": "number",
                    "description": "With no command: block up to this many seconds for the session's background process to finish, then return its exit code and output. One call replaces a sleep/poll loop. Default 0 (answer at once).",
                    "default": 0,
                },
                "new_session": {
                    "type": "boolean",
                    "description": "If true, create a new temporary session instead of using the main one. Use for parallel tasks like running a server.",
                    "default": False,
                },
                "cwd": {
                    "type": "string",
                    "description": (
                        "Working directory for this command. Must be an absolute path to an existing directory. "
                        "Use this instead of 'cd /abs/path && cmd' when you need to run a command outside the "
                        "agent's home directory — the cd-guard blocks absolute 'cd X && cmd' for paths outside "
                        "the repo tree, but cwd has no such restriction. "
                        "If omitted, the command runs from the agent's home directory."
                    ),
                    "default": "",
                },
                "env": {
                    "type": "object",
                    "description": (
                        "Optional dict of extra environment variables to inject for this command. "
                        "Merged on top of the inherited process environment (including auto-injected PYTHONPATH) — "
                        "does not replace the full environment. "
                        "Example: {\"MY_VAR\": \"value\", \"DEBUG\": \"1\"}."
                    ),
                    "additionalProperties": {"type": "string"},
                    "default": None,
                },
            },
            "required": [],
        },
    },
}

# Registry hints (tools/__init__.py): catalog phrase, other harnesses' names, search words.
_aliases = ['bash', 'shell', 'run_command', 'execute', 'run', 'terminal', 'Bash']
_short = 'run a shell command'
_keywords = ['shell', 'command', 'terminal', 'background', 'session']
