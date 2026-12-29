"""Notices an agent that goes in circles: it reads, the reading leaves the window with the next
summary, and it reads the same files again, without ever writing anything down.

The repeat-read and tool-loop checks compare whole calls. This one happens with calls that all
differ (another line range, another grep), so it looks at the files they name instead, and only
counts a file as read again when a summary lies between the two times.
"""
import json
import re

TURNS = 12          # turns without a write before it is worth saying, and between two notes
_FILE = re.compile(r"(?<![\w.])(?:[\w.~-]*/)*([\w-][\w.-]*\.[A-Za-z][A-Za-z0-9]{0,5})(?![\w/])")
_NOT_READ = re.compile(r"\.(?:log|out|pid|lock|sock|com|org|net|io)$", re.I)      # polled, or a host
_WRITES = re.compile(
    r"(?<![-=<0-9&>])>>?\s*(?!/dev/|&|\s|=)[\"']?[\w./~$]"
    r"|\b(?:tee|scp|rsync|patch|mkdir|touch|install)\s|\bsed\s+(?:-\w+\s+)*-\w*i|\b(?:cp|mv|rm)\s+\S"
    r"|\bgit\s+(?:commit|add|apply|checkout|merge|clone)\b|\b(?:go|cargo|npm|yarn|gradle|dotnet)\s+(?:build|run|install|test)\b"
    r"|(?:^|[;&|]\s*)(?:make|cmake|ninja|pytest)\b|\bopen\([^)]*,\s*[\"'][wax]|\.write_(?:text|bytes)\(")
_RANGE = re.compile(r"\b(\d+),\s*(\d+)p")            # sed -n '80,160p'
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
    # A ">" inside quotes is a pattern, not a redirection; a script passed in quotes still counts.
    return bool(_WRITES.search(_QUOTED.sub("''", command)) or re.search(r"\bopen\([^)]*,\s*[\"'][wax]|\.write_(?:text|bytes)\(", command))


def files(name, args):
    """The names of the files a call looks at."""
    if name not in _READ_TOOLS:
        return set()
    said = str(args.get("command") or "") if name == "exec_command" else str(args.get("path") or "")
    return {f for f in _FILE.findall(said) if not _NOT_READ.search(f)}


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
        self._reset(0)

    def _reset(self, turn):
        self.since = turn       # the turn of the last write, or of the last note
        self.dry = 0            # turns without a write
        self.read = {}          # file -> the summaries (their edges) it was read under
        self.reached = {}       # file -> the last line read of it

    def note(self, turn, edge, calls):
        """One batch of [(tool, args)], with ``edge`` = how far the summary reaches. Returns the
        files read again and the turns without a write when it is time to say so, else None."""
        if not self.turns:
            return None
        if any(writes(name, args) for name, args in calls):
            self._reset(turn)
            return None
        self.dry += 1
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
        again = sorted((f for f, edges in self.read.items() if len(edges) > 1), key=lambda f: (-len(self.read[f]), f))
        if self.dry < self.turns or turn - self.since < self.turns or len(again) < 2:
            return None
        self.since = turn
        return again[:4], self.dry


MARK = "[SYSTEM NOTICE: you are going in circles."


def message(again, dry):
    return (f"{MARK} For {dry} turns you have only read, and you have read "
            f"{', '.join(again)} again after what you had learned from them left your context. That will keep "
            "happening: you will never have all of it in view at once. Do this now: (1) write what you know to a notes "
            "file: exact definitions, formats, values and paths, copied, not described; (2) write the first small piece of the "
            "work to its file, even if it is incomplete. Look up a detail only when the piece you are writing needs it, "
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
