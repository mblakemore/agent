"""Update the checkout at startup (`preferences.auto_update`, off unless the user says yes).

An interactive start fetches the branch's upstream; if it is ahead, the checkout is
fast-forwarded and agent.py re-executes itself with the same arguments. The user's own
changes to the source are the thing to protect:

- a changed file the update does not touch stays as it is;
- a changed file the update also touches is never decided for the user: they choose to skip
  the update, to have their changes merged into the new version (offered only when that
  works without conflicts), or to set them aside. A copy goes to `git stash` first;
- a file git does not track that the update would overwrite, or commits of the user's own on
  the branch, stop the update.

If the new version does not start, everything is put back. No failure here stops a session.

While a session runs, a background thread (`watch`) does the same now and then, but only what
needs no one: no questions, no package installs. It also compares the code on disk with the code
this process started from, because another agent running from the same checkout may have been the
one that pulled. `notice()` is what the footer then says.
"""
import contextlib
import importlib
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MARK = "AGENTPY_UPDATED"        # set for the re-executed process: "<old>..<new>"
FETCH_TIMEOUT_S = 15
LOOK_S = 600                    # between looks at the checkout (local, cheap); fetches are rarer
MIN_HOURS = 5 / 60              # a shorter interval is taken as this one
APPLIED = "Updates applied, use /restart"
WAITING = "Update available, use /restart"

on_change = None                # called from the thread when notice() changes; the TUI redraws
log = logging.getLogger("agent")
_notice = ""
_failed = set()                 # versions that did not start here: the background leaves them be
_applying = threading.Event()   # the checkout is being moved
_stop = threading.Event()
_wake = threading.Event()       # look now rather than at the next LOOK_S
_paused = False                 # /autoupdates off: the thread stays, and leaves the checkout alone
_hours = 6
_started = None                 # the commit this process runs
_thread = None


class Stop(Exception):
    """No update this time; the text says why ("" = nothing worth saying)."""


class NeedsPerson(Stop):
    """An update is there, but the user has to be asked something first."""


def _env():
    # A GIT_DIR and the like from the caller (a git hook) would point at another repository.
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(*args, timeout=60, env=None):
    """(return code, stdout bytes, stderr text). Never prompts."""
    try:
        p = subprocess.run(["git", "-C", str(ROOT), *args], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, env=env or _env())
    except subprocess.TimeoutExpired:
        return 124, b"", "timed out"
    except OSError as e:
        return 127, b"", str(e)
    return p.returncode, p.stdout, p.stderr.decode("utf-8", "replace").strip()


def _need(*args, why="git failed", **kw):
    rc, out, err = _git(*args, **kw)
    if rc != 0:
        raise Stop(f"{why}: {err.splitlines()[-1] if err else 'exit ' + str(rc)}")
    return out


def _text(*args, **kw):
    return _need(*args, **kw).decode("utf-8", "replace").strip()


def _paths(*args):
    return [os.fsdecode(p) for p in _need(*args).split(b"\0") if p]


def available():
    """The program runs from its own git checkout (not a zip, not a copy inside another repo)."""
    return (ROOT / ".git").exists()


def _names(files, limit=4):
    return ", ".join(files[:limit]) + (f" and {len(files) - limit} more" if len(files) > limit else "")


# ── what there is to do ───────────────────────────────────────────────────────

def _incoming():
    """(old, new, number of commits) of a waiting fast-forward, or None."""
    rc, out, _ = _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if rc != 0:
        raise Stop("this checkout is not on a branch that follows a remote one")
    for state in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD"):
        if (ROOT / _text("rev-parse", "--git-path", state)).exists():
            raise Stop("a git merge or rebase is in progress in the checkout")
    env = _env()
    if "GIT_SSH_COMMAND" not in env and _git("config", "core.sshCommand")[0] != 0:
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o ConnectTimeout=5"
    _need("fetch", "--quiet", timeout=FETCH_TIMEOUT_S, env=env, why="could not reach the git remote")
    ahead, behind = map(int, _text("rev-list", "--left-right", "--count", "HEAD...@{u}").split())
    if not behind:
        return None
    if ahead:
        raise Stop(f"{behind} new commit(s), but the checkout has {ahead} of its own; "
                   f"bring them together by hand (git -C {ROOT} pull --rebase)")
    return _text("rev-parse", "HEAD"), _text("rev-parse", "@{u}"), behind


def _merged(path, old, new):
    """The new version of ``path`` with the user's changes on top, or None when that does not
    work cleanly (a conflict, a deletion, a binary or a link, Python that no longer compiles)."""
    mine = ROOT / path
    if mine.is_symlink() or not mine.is_file():
        return None
    rc_b, base, _ = _git("show", f"{old}:{path}")
    rc_t, theirs, _ = _git("show", f"{new}:{path}")
    if rc_b or rc_t:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        files = []
        for name, data in (("mine", mine.read_bytes()), ("base", base), ("theirs", theirs)):
            files.append(os.path.join(tmp, name))
            Path(files[-1]).write_bytes(data)
        rc, out, _ = _git("merge-file", "-p", *files)
    if rc != 0:
        return None
    if path.endswith(".py"):
        try:
            compile(out, path, "exec")
        except (SyntaxError, ValueError):
            return None
    return out


# ── doing it ──────────────────────────────────────────────────────────────────

def _install_requirements(old, new):
    """Install changed requirements before the code that needs them arrives."""
    if _git("diff", "--quiet", old, new, "--", "requirements.txt")[0] == 0:
        return
    rc, text, _ = _git("show", f"{new}:requirements.txt")
    if rc != 0:
        return
    by_hand = f"run it by hand: git -C {ROOT} pull, then {ROOT / 'install.sh'} (with --user if you installed that way)"
    if sys.prefix == sys.base_prefix:       # not a venv: installing there is the user's call
        raise Stop(f"the new version changes its Python packages; {by_hand}")
    with tempfile.TemporaryDirectory() as tmp:
        req = Path(tmp) / "requirements.txt"
        req.write_bytes(text)
        try:
            p = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--timeout", "60",
                                "-r", str(req)], stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
            ok = p.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
    if not ok:
        raise Stop(f"the new version's Python packages did not install; {by_hand}")


def _starts():
    """The checkout's agent.py gets as far as its --help."""
    try:
        return subprocess.run([sys.executable, str(ROOT / "agent.py"), "--help"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _put_back(stash, files):
    """The user's version of ``files`` from the backup, unstaged."""
    for f in files:
        if _git("cat-file", "-e", f"{stash}:{f}")[0] == 0:
            _need("checkout", stash, "--", f, why=f"could not restore {f} (it is in git stash)")
        else:                                   # they had deleted it
            with contextlib.suppress(FileNotFoundError):
                (ROOT / f).unlink()
    if files:
        _need("reset", "--quiet", "--", *files)


def _apply(old, new, files, merged):
    """Fast-forward to ``new``. ``files`` are the user's changed files that it also changes:
    backed up, then replaced by ``merged`` ({path: bytes}) or by the new version."""
    stash = None
    if files:
        stash = _text("stash", "create", why="could not back up your changes")
        if not stash:
            raise Stop("could not back up your changes")
        _need("stash", "store", "-m", f"agent.py update {old[:7]}..{new[:7]}: your changes", stash,
              why="could not back up your changes")
    moved = False
    try:
        if files:
            _need("checkout", "HEAD", "--", *files)
        # A file git ignores that the update would overwrite stops it too.
        _need("merge", "--quiet", "--ff-only", "--no-overwrite-ignore", new, why="git could not update")
        moved = True
        for f, data in (merged or {}).items():
            (ROOT / f).write_bytes(data)
        if not _starts():
            _failed.add(new)
            raise Stop("the new version did not start here"
                       + (" with your changes" if merged else ""))
    except BaseException as e:
        if moved:
            if files:
                _need("checkout", "HEAD", "--", *files)
            _need("reset", "--quiet", "--keep", old, why=f"could not go back to {old[:7]}")
        if files:
            _put_back(stash, files)
        if isinstance(e, Stop):
            raise Stop(f"{e}; everything is back as it was") from None
        raise


@contextlib.contextmanager
def _lock():
    """One updater per checkout: several agents may start at once."""
    try:
        import fcntl
    except ImportError:             # Windows: git's own index lock has to do
        yield
        return
    with open(ROOT / _text("rev-parse", "--git-path", "agent-update.lock"), "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Stop("another agent is updating this checkout") from None
        yield


def _update(ask, ui, say, background=False):
    waiting = _incoming()
    if not waiting:
        return None
    old, new, count = waiting
    if background and new in _failed:
        raise Stop("the new version did not start here before")
    theirs = set(_paths("diff", "--name-only", "--no-renames", "-z", old, new))
    mine = _paths("diff", "--name-only", "--no-renames", "-z", "HEAD")
    known = set(_paths("ls-tree", "-r", "--name-only", "-z", "HEAD"))
    in_the_way = sorted(f for f in theirs - known if os.path.lexists(ROOT / f))
    if in_the_way:
        raise Stop(f"the new version brings {_names(in_the_way)}, and you have your own; rename yours first")
    both = sorted(f for f in mine if f in theirs)
    merged, how = None, ""
    if both:
        if not ask:
            raise NeedsPerson(f"{count} new commit(s) change files you changed too ({_names(both)}); "
                       "start the agent at a terminal to choose")
        found = {f: _merged(f, old, new) for f in both}
        clash = [f for f, data in found.items() if data is None]
        options = [("Skip this update", "nothing changes; asked again next time")]
        if clash:
            say(f"Your changes conflict with the new version in {_names(clash)}.")
        else:
            options.append(("Update and keep my changes", "they merge without conflicts"))
        options.append(("Update and set my changes aside", "these files become the new version; yours go to git stash"))
        pick = options[(ui or _make_ui()).radio(
            f"An update ({count} new commit(s)) changes files you have changed: {_names(both)}", options, 0)][0]
        if pick == options[0][0]:
            raise Stop("skipped")
        merged = found if pick == "Update and keep my changes" else None
        how = (f" Your changes to {_names(both)} were " + ("merged in" if merged else "set aside")
               + f"; a copy is in git stash (git -C {ROOT} stash list).")
    if background and _git("diff", "--quiet", old, new, "--", "requirements.txt")[0] != 0:
        raise NeedsPerson("the new version changes its Python packages")
    if background and _paused:
        raise Stop("turned off meanwhile")
    say(f"Updating agent.py ({count} new commit(s))…")
    _install_requirements(old, new)
    _applying.set()
    try:
        _apply(old, new, both, merged)
    finally:
        _applying.clear()
    kept = [f for f in mine if f not in theirs]
    if kept:
        how += f" Your changes to {_names(kept)} are untouched."
    say(f"Updated {old[:7]} → {new[:7]}.{how}" + ("" if background else " Restarting."))
    return f"{old[:7]}..{new[:7]}"


def _make_ui():
    from wizard_ui import make_ui
    return make_ui()


def run(ask=True, ui=None, say=print):
    """Bring the checkout up to date. "<old>..<new>" when it moved (the caller re-executes),
    else None. ``ask`` False: no one is at the keyboard, so a question means no update."""
    if not available():
        say("Update check: agent.py is not running from a git checkout, so it cannot update itself.")
        return None
    try:
        with _lock():
            return _update(ask, ui, say)
    except Stop as e:
        say(f"Not updated: {e}.")
    except (KeyboardInterrupt, EOFError):
        say("\nNot updated: skipped.")
    except Exception as e:  # noqa: BLE001 - an updater bug must not cost the session
        say(f"Not updated: {type(e).__name__}: {e}")
    return None


def at_startup(enabled, ask=True, say=print):
    """The startup hook: update and re-execute with the same arguments. Returns when there is
    nothing new, when it did not work, or in the process the update started."""
    if os.environ.pop(MARK, None) or not enabled:
        return
    moved = run(ask=ask, say=say)
    if not moved:
        return
    os.environ[MARK] = moved
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execv(sys.executable, [sys.executable] + sys.argv)
    except OSError as e:
        os.environ.pop(MARK, None)
        say(f"Could not restart ({e}); this session still runs the old version.")


# ── while a session runs ──────────────────────────────────────────────────────

def notice():
    """What the footer says about updates; "" when there is nothing to do."""
    return _notice


def _set_notice(text):
    global _notice
    if text == _notice:
        return
    _notice = text
    if text:
        log.info("auto_update: %s", text)
    if on_change is not None:
        try:
            on_change()
        except Exception:  # noqa: BLE001 - a broken screen must not end the thread
            log.debug("auto_update.on_change failed", exc_info=True)


def _load_the_rest():
    """Import the modules agent.py loads only when needed. After an update they would come from
    the new version into a process that runs the old one."""
    for f in sorted(ROOT.glob("*.py")):
        if f.stem != "agent" and f.stem not in sys.modules:
            try:
                importlib.import_module(f.stem)
            except Exception:  # noqa: BLE001 - an optional dependency is missing
                log.debug("auto_update: %s not preloaded", f.stem, exc_info=True)


def _fetch_due(hours):
    """No agent on this checkout has fetched within ``hours`` (0 = never fetch)."""
    if hours <= 0:
        return False
    try:
        last = (ROOT / _text("rev-parse", "--git-path", "FETCH_HEAD")).stat().st_mtime
    except OSError:
        return True
    return time.time() - last >= hours * 3600


def _code_moved(started):
    """The program on disk is no longer the one at commit ``started``, whoever moved it."""
    if _text("rev-parse", "HEAD") == started:
        return False
    return _git("diff", "--quiet", started, "HEAD", "--",
                "*.py", ":(exclude)tests", ":(exclude)scripts")[0] == 1


def look(started, hours):
    """One background look: update if a fetch is due, then compare the code on disk with
    ``started``. Another agent's update in progress means: next time."""
    waiting = _notice if _notice == WAITING else ""
    try:
        with _lock():
            if _fetch_due(hours):
                waiting = ""
                try:
                    _update(False, None, lambda text: log.info("auto_update: %s", text), background=True)
                except NeedsPerson as e:
                    log.info("auto_update: %s", e)
                    waiting = WAITING
                except Stop as e:
                    log.info("auto_update: not updated: %s", e)
            _set_notice(APPLIED if _code_moved(started) else "" if _paused else waiting)
    except Stop as e:
        log.debug("auto_update: %s", e)
    except Exception:  # noqa: BLE001 - never the session's problem
        log.debug("auto_update: look failed", exc_info=True)


def hours_of(prefs):
    """`preferences.auto_update_hours`, or the default when it is not a number."""
    hours = prefs.get("auto_update_hours", 6)
    return hours if isinstance(hours, (int, float)) else 6


def parse_interval(text):
    """"30m", "6h", "1d", "2" (hours) or "0" (never) as hours; None when it is none of these."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(m|mins?|minutes?|h|hours?|d|days?)?", str(text).strip().lower())
    if not m:
        return None
    hours = float(m[1]) * {"m": 1 / 60, "h": 1, "d": 24}[(m[2] or "h")[0]]
    hours = max(MIN_HOURS, hours) if hours > 0 else 0
    return int(hours) if hours == int(hours) else round(hours, 4)


def interval_text(hours, short=False):
    """6 -> "6 hours" ("6h"), 0.5 -> "30 minutes" ("30m")."""
    n, unit = (hours, "hour") if hours >= 1 else (round(hours * 60), "minute")
    return f"{n:g}{unit[0]}" if short else f"{n:g} {unit}{'' if n == 1 else 's'}"


def restart_wanted(prefs):
    """A new version is on disk and the user lets it take over by itself. Not for an update
    that has a question for them: that waits for a restart of theirs."""
    return _notice == APPLIED and prefs.get("auto_update") is True and prefs.get("auto_update_restart") is True


def began():
    """Remember the commit this process runs. Called at every start at a terminal: updates may
    be turned on later, when the checkout has already moved."""
    global _started
    if available():
        rc, out, _ = _git("rev-parse", "HEAD")
        _started = out.decode().strip() if rc == 0 else None


def switch(on, hours=6):
    """/autoupdates: turn the background looks on (the first one right away) or off. Without
    ``began`` (piped input) there are none to turn on."""
    global _paused, _hours
    _paused, _hours = not on, hours
    if not on:
        if _notice == WAITING:      # a restart would not fetch it now
            _set_notice("")
    elif _started:
        _wake.set()
        watch(hours)


def watch(hours):
    """Start the background thread. ``hours``: how often to fetch; 0 only notices what others
    pulled."""
    global _thread, _hours
    if _thread is not None or not _started:
        return
    _hours = hours
    started = _started

    def loop():
        with contextlib.suppress(Stop):
            if not _code_moved(started):    # else they would come from the newer version
                _load_the_rest()
        while not _stop.is_set():
            _wake.wait(min(LOOK_S, max(60, _hours * 3600)) if _hours > 0 else LOOK_S)
            _wake.clear()
            if not _stop.is_set() and not _paused:
                look(started, _hours)
    _thread = threading.Thread(target=loop, name="auto-update", daemon=True)
    _thread.start()


def finish(say=print):
    """Before the process ends or re-executes: stop the thread, and let an update that is moving
    the checkout get to its end (or back)."""
    _stop.set()
    _wake.set()
    if _thread is not None and _applying.is_set():
        say("Finishing an update…")
        _thread.join(150)
