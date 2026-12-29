"""Notices an agent that goes in circles: it reads, the reading leaves the window with the next
summary, and it reads the same files again, without ever writing anything down.

The repeat-read and tool-loop checks compare whole calls. This one happens with calls that all
differ (another line range, another grep), so it looks at the files they name instead, and only
counts a file as read again when a summary lies between the two times.

First it says so. An agent that writes its notes and goes back to reading, or takes no notice, is
then refused the files it keeps reading, until it writes something that is not its notes.
"""
import fnmatch
import json
import re

TURNS = 12          # turns without a write before it is worth saying, and between two notes
REFUSALS = 10       # then the files are open again: a check that can deadlock is worse than none
_NOTES = re.compile(r"notes?\b|notes?[_.-]|[_-]notes?|findings|scratch", re.I)     # NOTES.md, notes_api.md
_FILE = re.compile(r"(?<![\w.])(?:[\w.~-]*/)*([\w-][\w.-]*\.[A-Za-z][A-Za-z0-9]{0,5})(?![\w/])")
_NOT_READ = re.compile(r"\.(?:log|out|pid|lock|sock|com|org|net|io)$", re.I)      # polled, or a host
_WRITES = re.compile(
    r"(?<![-=<0-9&>])>>?\s*(?!/dev/|&|\s|=)[\"']?[\w./~$]"
    r"|\b(?:tee|scp|rsync|patch|install)\s|\bsed\s+(?:-\w+\s+)*-\w*i|\b(?:cp|mv|rm)\s+\S"
    r"|\bgit\s+(?:commit|add|apply|checkout|merge|clone)\b|\b(?:go|cargo|npm|yarn|gradle|dotnet)\s+(?:build|run|install|test)\b"
    r"|(?:^|[;&|]\s*)(?:make|cmake|ninja|pytest)\b|\bopen\([^)]*,\s*[\"'][wax]|\.write_(?:text|bytes)\(")
_RANGE = re.compile(r"\b(\d+),\s*(\d+)p")            # sed -n '80,160p'
# Changes to what runs, not to a file: a restart, a signal, a mode; and a copy sent to another machine.
_ACTS = re.compile(
    r"\b(?:kill(?!\s+-0\b)|pkill|killall|chmod|chown|reboot)\s*(?:\s\S|$)|\b(?:systemctl|service|rc-service|supervisorctl|docker|podman)\b"
    r"[^|;&]*\s(?:start|stop|restart|reload|enable|disable|up|down|run|build)\b|\badb\s+(?:-\S+\s+\S+\s+)?(?:push|install|reboot)\b"
    r"|\|\s*(?:ssh|adb)\s")
# The rest of the work happens inside the quotes of these: ssh host '...', $SSH '...', adb shell "..."
_REMOTE = re.compile(r"(?:^|[;&|(\s])(?:ssh|adb\s+(?:-s\s+\S+\s+)?shell|(?:docker|podman|kubectl)\s+exec)\s|\$\{?SSH\b")
_SPILL = re.compile(r"\S*\.agent/spill/\S*")          # its own earlier output, put aside by the harness
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_WRITE_TOOLS = {"write_file", "edit_file", "append_file", "delete_file"}
_READ_TOOLS = {"read_file", "search_files", "exec_command", "file", "read_pdf", "find_symbol"}


def writes(name, args):
    """Whether a call leaves something behind: a file, a build, a commit."""
    if name in _WRITE_TOOLS:
        return True
    if name == "file":
        return args.get("action") not in (None, "read", "list", "search")
    if name != "exec_command":
        return False
    command = str(args.get("command") or "")
    if "<<" not in command:         # what it read, put aside in /tmp to read from there
        command = re.sub(r">>?\s*/tmp/\S+|\|\s*tee\s+/tmp/\S+", "", command)
    # A ">" inside quotes is a pattern, not a redirection; a script passed in quotes still counts.
    bare = _QUOTED.sub("''", command)
    if _WRITES.search(bare) or _ACTS.search(bare):
        return True
    if _REMOTE.search(command) and any(
            _WRITES.search(inner) or _ACTS.search(inner)
            for inner in (_QUOTED.sub("''", q[1:-1]) for q in _QUOTED.findall(command))):
        return True
    return bool(re.search(r"\bopen\([^)]*,\s*[\"'][wax]|\.write_(?:text|bytes)\(", command))


def only_notes(name, args):
    """Whether a call that writes only writes the agent's own notes."""
    if name != "exec_command":
        return bool(_NOTES.search(str(args.get("path") or "").rsplit("/", 1)[-1]))
    line = str(args.get("command") or "").split("\n", 1)[0]
    to = [t.rsplit("/", 1)[-1] for t in re.findall(r"(?<![-=<0-9&>])>>?\s*[\"']?([\w./~$-]+)", _QUOTED.sub("''", line)) if t != "/dev/null"]
    return bool(to) and all(_NOTES.search(t) for t in to)


def _said(name, args):
    return str(args.get("command") or "") if name == "exec_command" else str(args.get("path") or "")


def files(name, args):
    """The names of the files a call looks at; its own notes are for reading again."""
    if name not in _READ_TOOLS:
        return set()
    return {f for f in _FILE.findall(_SPILL.sub(" ", _said(name, args))) if not _NOT_READ.search(f) and not _NOTES.search(f)}


def lines(name, args):
    """(first, last) line a call asks for, or None when it does not say."""
    if name == "exec_command":
        found = _RANGE.findall(str(args.get("command") or ""))
        return (min(int(a) for a, _ in found), max(int(b) for _, b in found)) if found else None
    try:
        first = int(args["start_line"])
        return first, int(args.get("end_line") or first)
    except (KeyError, TypeError, ValueError):
        return None


class Circling:
    def __init__(self, turns=TURNS):
        self.turns = turns
        self.patience = max(2, turns // 2)      # turns after a note before files are refused
        self._reset(0)

    def _reset(self, turn):
        self.since = turn       # the turn of the last write, or of the last note
        self.dry = 0            # turns without a write
        self.read = {}          # file -> the summaries (their edges) it was read under
        self.reached = {}       # file -> the last line read of it
        self.ignored = None     # turns since the first note without any work written; None = no note yet
        self.refused = 0

    def heard(self):
        """The user said something: what they ask for may well need reading."""
        if self.ignored is not None:
            self.ignored, self.refused = -self.patience, 0

    def note(self, turn, edge, calls):
        """One batch of [(tool, args)], with ``edge`` = how far the summary reaches. Returns the
        files read again and the turns without a write when it is time to say so, else None."""
        if not self.turns:
            return None
        wrote = [(name, args) for name, args in calls if writes(name, args)]
        if wrote and not (self.ignored is not None and all(only_notes(*w) for w in wrote)):
            self._reset(turn)
            return None
        if wrote:
            self.since, self.dry = turn, 0      # its notes, as told; the work is still to come
            return None
        self.dry += 1
        if self.ignored is not None:
            self.ignored += 1
        for name, args in calls:
            span = lines(name, args)
            for f in files(name, args):
                if span and f in self.reached and span[0] >= self.reached[f] - 5:
                    self.reached[f] = span[1]       # reading on in a long file is not reading it again
                    self.read[f] = {edge}
                    continue
                if span:
                    self.reached[f] = max(self.reached.get(f, 0), span[1])
                self.read.setdefault(f, set()).add(edge)
        again = self._again()
        if self.dry < self.turns or turn - self.since < self.turns or len(again) < 2:
            return None
        self.since = turn
        if self.ignored is None:
            self.ignored = 0
        return again[:4], self.dry

    def _again(self):
        return sorted((f for f, edges in self.read.items() if len(edges) > 1), key=lambda f: (-len(self.read[f]), f))

    def refuse(self, name, args):
        """The files because of which a call is not to run, or None."""
        if self.ignored is None or self.ignored < self.patience or name not in _READ_TOOLS or writes(name, args):
            return None
        if name == "exec_command" and _REMOTE.search(_said(name, args)):
            return None         # a look at another machine shows how it is now, not what a file said
        again = self._again()
        named = files(name, args)
        globs = [g.rsplit("/", 1)[-1].strip("\"'") for g in re.findall(r"[^\s=]*\*[^\s]*", _said(name, args))]
        hit = [f for f in again if f in named or any("." in g and fnmatch.fnmatch(f, g) for g in globs)]
        if not hit:
            return None
        self.refused += 1
        if self.refused > REFUSALS:
            self._reset(self.since)
            return None
        return hit[:4]


def refusal(hit):
    return (f"[NOT RUN: you have read {', '.join(hit)} again and again, were told to start writing, and went on reading. "
            "These files are closed until you write a file that is not your notes; that write opens them again. Write "
            "the first small piece of the work now, from the summary and your notes. Where you are not sure of a "
            "name or a value, put your best guess and mark it CHECK; look those up one by one afterwards. If "
            "the task is only to find something out, answer now with what you have.]")


MARK = "[SYSTEM NOTICE: you are going in circles."


def message(again, dry):
    return (f"{MARK} For {dry} turns you have only read, and you have read "
            f"{', '.join(again)} again after what you had learned from them left your context. That will keep "
            "happening: you will never have all of it in view at once. Do this now: (1) write what you know to a notes "
            "file: exact definitions, formats, values and paths, copied, not described; (2) write the first small piece of the "
            "work to its file, even if it is incomplete; put a best guess marked CHECK where you are not sure. Look up a detail only when the piece you are writing needs it, "
            "and add it to the notes. After a summary, read the notes first. If the task is only to find something "
            "out, give your answer with what you have.]")


def calls_of(tool_calls):
    """[(name, args)] of a batch as the model sent it; arguments that do not parse are {}."""
    out = []
    for call in tool_calls:
        try:
            args = json.loads(call["function"]["arguments"] or "{}")
            out.append((call["function"]["name"], args if isinstance(args, dict) else {}))
        except Exception:  # noqa: BLE001 - only looked at
            continue
    return out
