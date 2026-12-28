"""Conversation checkpoints: the file `-c` resumes from, and the `.agent/` directories
it and the session logs live in (agent.py's `_save_checkpoint` / `_load_checkpoint`).

The checkpoint holds the history (older thinking pruned, reads of the file itself
stripped), the summary state, the turn, the lead files by text and by name, the loaded
tools and skills, and the restart record. `load` restores the registries that other
modules keep (tools, skills, the lead, the restart state) before handing the history back.
`ensure_agent_dirs` makes the directories and, inside a git repo, keeps `.agent/` and
`config.json` out of commits; agent.py calls it once at import.
"""
import json
import logging
import os
import shutil
import subprocess
import sys

import lead as _lead
import restart_state as _restart
import skills as _skills
import tools as _registry

# What else a resumed session needs to go on as it was: agent.py registers name -> callable
# (JSON-able value) in CARRY; what the loaded checkpoint had is in RESUMED.
CARRY, RESUMED = {}, {}
CKPT_TURN = {"turn": 0}         # the turn the newest checkpoint carries (for a boundary save)

AGENT_DIR = os.path.join(os.getcwd(), ".agent")
STATE_DIR = os.path.join(AGENT_DIR, "state")
HISTORY_DIR = os.path.join(AGENT_DIR, "history")


def state_path(*parts):
    """Return a path inside .agent/state under the current working directory."""
    return os.path.join(STATE_DIR, *parts)


def in_git_repo(start=None) -> bool:
    """True if *start* (default cwd) is inside a git working tree."""
    d = os.path.abspath(start or os.getcwd())
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return True
        parent = os.path.dirname(d)
        if parent == d:
            return False
        d = parent


def ensure_gitignored(entries) -> None:
    """Best-effort: ensure each of *entries* is a line in ./.gitignore — but
    only when inside a git repo, so we never litter a .gitignore into a plain
    working directory. Matches whole lines (a substring check would be fooled
    by comments or longer paths).
    """
    if not in_git_repo():
        return
    gitignore = os.path.join(os.getcwd(), ".gitignore")
    try:
        existing = (
            open(gitignore, encoding="utf-8", errors="replace").read()
            if os.path.exists(gitignore) else ""
        )
        present = set(existing.splitlines())
        missing = [e for e in entries if e not in present]
        if not missing:
            return
        with open(gitignore, "a", encoding="utf-8") as f:
            if not existing:
                f.write("# agent runtime state & local config\n")
            elif not existing.endswith("\n"):
                f.write("\n")
            f.write("\n".join(missing) + "\n")
    except OSError:
        pass  # non-fatal; best-effort only


def warn_if_config_tracked():
    """Loud warning when a config file is TRACKED by git — .gitignore does
    not untrack, so a key-bearing config that was committed before the
    ignore line landed keeps committing forever. Warning only (never
    auto-untrack: rewriting the user's index is their call), with the
    exact fix command. stderr as well as the log: this is
    actively-leaking-keys severity, not a hygiene note.
    """
    if not in_git_repo():
        return
    try:
        out = subprocess.run(
            ["git", "ls-files", "--", ".agent/config.json", "config.json"],
            capture_output=True, text=True, timeout=5, cwd=os.getcwd(),
        ).stdout.strip()
    except Exception:
        return  # git absent/hung — the ignore-append above still ran
    for path in out.splitlines():
        msg = (f"{path} is TRACKED by git — .gitignore does not untrack it, "
               f"so a key-bearing config keeps committing. "
               f"Fix: git rm --cached {path}")
        logging.getLogger("agent").warning(msg)
        print(f"⚠ {msg}", file=sys.stderr)


def ensure_agent_dirs():
    """Create .agent/state and .agent/history on first use, and — when inside a
    git repo — gitignore .agent/ and config.json so runtime state and the
    (possibly key-bearing) local config never land in commits.
    """
    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(HISTORY_DIR, exist_ok=True)
    ensure_gitignored((".agent/", "config.json"))
    warn_if_config_tracked()


CHECKPOINT_PATH = state_path("conversation_checkpoint.json")


def strip_checkpoint_reads(conversation_history):
    """Remove tool results that contain conversation_checkpoint.json content.

    Prevents recursive self-inclusion: when the agent reads its own checkpoint
    file, the full conversation history gets embedded in the tool result, causing
    exponential growth on each subsequent checkpoint save.
    """
    cleaned = []
    for msg in conversation_history:
        if msg.get("role") == "tool":
            content = msg.get("content", "")
            if isinstance(content, str) and "conversation_checkpoint.json" in content and len(content) > 10_000:
                msg = dict(msg, content="[conversation_checkpoint.json content stripped — internal runtime file]")
        cleaned.append(msg)
    return cleaned


def prune_old_thinking(conversation_history):
    """A copy of the history in which only the newest assistant message keeps its stored
    thinking blocks, for the checkpoint file. The live list is untouched and the wire
    replays every block it still has (anthropic_wire.openai_to_anthropic), so within a
    run the prefix is stable; after a `-c` resume the older turns simply have no
    thinking, consistently from the first request on. Off with AGENT_PRUNE_OLD_THINKING=0."""
    from anthropic_wire import THINKING_KEY, prune_old_thinking_enabled
    if not prune_old_thinking_enabled():
        return conversation_history
    last = max((i for i, m in enumerate(conversation_history) if m.get("role") == "assistant"),
               default=None)
    out = []
    for i, msg in enumerate(conversation_history):
        if msg.get("role") == "assistant" and i != last and THINKING_KEY in msg:
            msg = {k: v for k, v in msg.items() if k != THINKING_KEY}
        out.append(msg)
    return out


def _files_read():
    """[path, mtime] of every file read or written this session: editing one needs that."""
    from tools.file import _accessed_files
    out = []
    for path in list(_accessed_files):
        try:
            out.append([path, os.stat(path).st_mtime_ns])
        except OSError:
            pass
    return out


def _restore_files_read(items):
    """Files that did not change since count as read again; a changed one must be read first."""
    from tools.file import _accessed_files
    for item in items if isinstance(items, list) else []:
        try:
            path, mtime = item
            if os.stat(path).st_mtime_ns == mtime:
                _accessed_files.add(path)
        except (OSError, TypeError, ValueError):
            pass


def _carried():
    out = {}
    for name, get in CARRY.items():
        try:
            out[name] = get()
        except Exception:  # noqa: BLE001 - an extra must not cost the checkpoint
            pass
    return out


def save(conversation_history, summary_state, turn, initial_files,
                     clean_exit=False):
    """Save conversation state so the session can be resumed with -c.

    clean_exit=True means the session ended normally (text-only stop or
    completion signal).  False means mid-turn (tool loop) or cancelled.
    -c uses this flag to pick an appropriate resume message.

    Written beside the old file and moved over it, so a process killed half way leaves
    the last good one. False when it could not be written.
    """
    tmp = f"{CHECKPOINT_PATH}.tmp"
    try:
        checkpoint = {
            "conversation_history": prune_old_thinking(strip_checkpoint_reads(conversation_history)),
            "summary_state": summary_state,
            "turn": turn,
            "initial_files": initial_files,
            "initial_file_refs": list(_lead.LEAD["refs"]),
            "clean_exit": clean_exit,
            "loaded_tools": list(_registry.LOADED),
            "loaded_skills": list(_skills.LOADED),
            "restart": ({"by": _restart.STATE["by"], "reason": _restart.STATE["reason"], "at": _restart.STATE["at"],
                         "cut": bool(_restart.STATE.get("cut")), "monitors": _restart.STATE.get("monitors") or [],
                         "recent": list(_restart.STATE["recent"])} if _restart.STATE["requested"]
                        else {"recent": list(_restart.STATE["recent"])}),
            "files_read": _files_read(),
            "carry": _carried(),
        }
        CKPT_TURN["turn"] = turn
        os.makedirs(os.path.dirname(CHECKPOINT_PATH), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(checkpoint, f, default=str)
        os.replace(tmp, os.path.realpath(CHECKPOINT_PATH))
        return True
    except Exception as e:  # noqa: BLE001 - don't crash the agent
        logging.getLogger("agent").error("checkpoint not written: %s: %s", type(e).__name__, e)
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def load():
    """Load a saved conversation checkpoint.
    Returns (history, summary, turn, files, clean_exit) or None."""
    if not os.path.exists(CHECKPOINT_PATH):
        return None
    try:
        with open(CHECKPOINT_PATH, encoding="utf-8", errors="replace") as f:
            cp = json.load(f)
        _registry.RESUME_LOADED[:] = [n for n in (cp.get("loaded_tools") or []) if isinstance(n, str)]
        # The skill text is in the history; the names are restored for the catalog and
        # the picker until the first window sync re-derives them.
        _skills.RESUME_LOADED[:] = [n for n in (cp.get("loaded_skills") or []) if isinstance(n, str)]
        _skills.LOADED[:] = [n for n in _skills.RESUME_LOADED if n in _skills.SKILLS]
        _skills.STATE["started"] = bool(cp.get("conversation_history"))
        _lead.LEAD["refs"] = [r for r in (cp.get("initial_file_refs") or []) if isinstance(r, str)]
        _rs = cp.get("restart") if isinstance(cp.get("restart"), dict) else {}
        _restart.STATE["recent"] = [t for t in (_rs.get("recent") or []) if isinstance(t, (int, float))]
        _restart.STATE["resumed"] = _rs if _rs.get("at") else None
        _restore_files_read(cp.get("files_read"))
        RESUMED.clear()
        RESUMED.update(cp["carry"] if isinstance(cp.get("carry"), dict) else {})
        return (
            cp["conversation_history"],
            cp["summary_state"],
            cp.get("turn", 0),
            cp.get("initial_files"),
            cp.get("clean_exit", False),
        )
    except Exception:
        return None


def rollback_cut(history, n):
    """Where the history ends once its last `n` messages are taken off: moved further back
    when the cut would leave a tool call without all its results. 0 means nothing is left."""
    cut = max(0, len(history) - n)
    while cut > 0:
        i = next((j for j in range(cut - 1, -1, -1) if history[j].get("tool_calls")), None)
        if i is None:
            break
        wanted = {t.get("id") for t in history[i]["tool_calls"]}
        have = {m.get("tool_call_id") for m in history[i + 1:cut] if m.get("role") == "tool"}
        if wanted <= have:
            break
        cut = i
    return cut


def rollback(history, summary_state, n):
    """Take the last `n` messages (rollback_cut) off a loaded session, in place, and bring the
    summary's positions back inside it. Returns (dropped messages, whether the summary text
    already covers some of them), or None, with nothing changed, when no message would be left."""
    cut = rollback_cut(history, n)
    if cut <= 0:
        return None
    dropped = history[cut:]
    del history[cut:]
    in_summary = bool(summary_state.get("text")) and (summary_state.get("up_to") or 0) > cut
    for key in ("up_to", "_head"):
        if isinstance(summary_state.get(key), int):
            summary_state[key] = min(summary_state[key], cut)
    if (summary_state.get("_cache_head") or 0) >= cut:
        summary_state.pop("_cache_head", None)   # the next window build picks a new one
    pending = summary_state.get("_pending")      # made ahead: it may cover what was dropped
    if isinstance(pending, dict) and (pending.get("up_to") or 0) > cut:
        summary_state.pop("_pending", None)
    return dropped, in_summary


def backup_for_rollback():
    """Copy the checkpoint aside before a rollback rewrites it; returns the copy's path."""
    root, ext = os.path.splitext(CHECKPOINT_PATH)
    path = f"{root}.before-rollback{ext}"
    shutil.copy2(CHECKPOINT_PATH, path)
    return path


def delete():
    """Remove checkpoint after a clean exit."""
    try:
        if os.path.exists(CHECKPOINT_PATH):
            os.remove(CHECKPOINT_PATH)
    except Exception:
        pass

