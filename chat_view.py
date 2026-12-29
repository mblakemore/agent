"""The chat view: the session as a conversation, one readable line per step.

    You: fix the tax rounding
     → Let me look through this file ✻ [read_file]
    Agent:
    Done.

The details view is everything callbacks.TerminalCallbacks prints. Both are recorded all the
time (transcript.Recorder) and F5 or `/view` shows the other one. A step's words are what the
model said with its tool calls, else a sentence or two of its thinking, else a line made from the calls.
"""
import os
import re
import shutil

import paint
import theme
import transcript

STEP_CHARS = 160        # one sentence of the thinking, at most
TWO_CHARS = 240         # the two of them: why, and what comes next
SHORT_CHARS = 280       # a reply longer than this (or of several lines) is a message at once

_INTENT = re.compile(
    r"^(?:(?:ok(?:ay)?|now|so|then|next|first|good|great|alright|right|perfect|done|yes)[,.:!—–-]*\s+)*"
    r"(?:let me|let's|let us|i'll|i will|i'm going to|i am going to|i need to|i should|i can now|i want to|"
    r"i have to|now|next|time to|going to|continue|continuing|moving on|start(?:ing)? (?:with|by)|"
    # and the short commands a model gives itself: "Add a test. Run it."
    r"(?:add|check|create|edit|find|fix|install|inspect|list|look|open|read|rename|remove|replace|rerun|run|search|see|"
    r"test|try|update|use|verify|write)(?= ))\b(?! (?:just )?(?:think|consider|recall|reason)\b)", re.I)
_ASIDE = re.compile(r"^(?:the user|user |they (?:want|ask|said)|we (?:are|were) asked|hmm|wait|actually|but |however|"
                    r"or |and |the instructions?|the (?:system|prompt))", re.I)
_MECHANICS = re.compile(r"\b(?:tool calls?|call (?:both|them|all)|(?:in|within) (?:one|the same|a single) \w+|in parallel)\b", re.I)
_LEAD = re.compile(r"^(?:(?:ok(?:ay)?|so|hmm+|alright|well|wait|actually)[,.:!—–-]*\s+)+", re.I)


def _tidy(text, limit=STEP_CHARS):
    text = " ".join(paint.plain_markdown(text).split())
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    else:
        text = text.rstrip(" .:")
    return text[:1].upper() + text[1:]


def intent(thinking):
    """What the model's thinking says it is about to do, "" when it does not: the last sentence
    that announces something, with the one before it (mostly the reason) when both are short;
    else the first plain statement."""
    parts = re.split(r"(?<=[.!?])\s+|\n+", str(thinking or ""))
    good = []
    for part in parts:
        part = part.strip().lstrip("-*•># ").strip()
        if part:                    # "" keeps the place of one that does not suit
            suits = (len(part) >= 8 and not part.endswith("?") and not part.startswith("```")
                     and not _MECHANICS.search(part))
            good.append(part if suits else "")
    for i in range(len(good) - 1, -1, -1):
        if _INTENT.match(good[i]):
            what = _tidy(_LEAD.sub("", good[i]))
            why = _LEAD.sub("", good[i - 1]) if i else ""
            if why and not _ASIDE.match(good[i - 1]) and not _ASIDE.match(why):
                why = _tidy(why, TWO_CHARS)
                both = why + (" " if why.endswith(("!", "…")) else ". ") + what
                if len(both) <= TWO_CHARS:
                    return both
            return what
    for part in good:
        if part and not _ASIDE.match(part):
            return _tidy(_LEAD.sub("", part))
    return ""


def _name(args, *keys):
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return os.path.basename(value.strip().rstrip("/")) or value.strip()
    return ""


def _host(args):
    m = re.match(r"https?://([^/\s]+)", str(args.get("url") or ""))
    return m.group(1) if m else ""


# tool: (while it runs, with what it is about or "")
_WORDS = {
    "read_file": ("reading a file", lambda a: _name(a, "path")), "read_pdf": ("reading a PDF", lambda a: _name(a, "path")),
    "write_file": ("writing a file", lambda a: _name(a, "path")), "edit_file": ("editing a file", lambda a: _name(a, "path")),
    "append_file": ("adding to a file", lambda a: _name(a, "path")), "check_file": ("checking a file", lambda a: _name(a, "path")),
    "file": ("working on a file", lambda a: _name(a, "path")),
    "list_files": ("looking through a folder", lambda a: _name(a, "path").strip(".")),
    "search_files": ("searching the files", lambda a: str(a.get("pattern") or "")[:40]),
    "find_symbol": ("finding code", lambda a: str(a.get("symbol") or a.get("name") or "")[:40]),
    "exec_command": ("running a command", lambda a: ""), "web_fetch": ("reading a web page", _host),
    "browser_check": ("checking a page in the browser", lambda a: ""), "think": ("thinking it through", lambda a: ""),
    "make_plan": ("making a plan", lambda a: ""), "task_tracker": ("updating the task list", lambda a: ""),
    "goal": ("updating the goals", lambda a: ""), "subagent": ("asking a helper agent", lambda a: ""),
    "consult_advisor": ("asking the advisor", lambda a: ""), "monitor": ("setting up a monitor", lambda a: ""),
    "schedule": ("updating the schedule", lambda a: ""), "wait": ("waiting", lambda a: ""), "sleep": ("waiting", lambda a: ""),
    "recall": ("looking through its notes", lambda a: ""), "tool_search": ("looking for a tool", lambda a: ""),
}


def doing(name):
    """What a running tool does, in plain words."""
    return _WORDS[name][0] if name in _WORDS else f"using {name}"


def describe(calls):
    """A step nobody put in words: "Reading calc.py and running a command"."""
    said = []
    for name, args in calls:
        what = doing(name)
        try:
            about = _WORDS[name][1](args) if name in _WORDS and isinstance(args, dict) else ""
        except Exception:  # noqa: BLE001 - odd arguments: the plain words do
            about = ""
        if about:
            what = {"search_files": f"searching for “{about}”", "find_symbol": f"finding “{about}”"}.get(
                name, re.sub(r" (?:a|the) (?:file|folder|PDF|web page)$", " ", what).rstrip() + " " + about)
        if what not in said:
            said.append(what)
    if len(said) > 3:
        said = said[:2] + [f"{len(said) - 2} more things"]
    text = said[0] if len(said) == 1 else ", ".join(said[:-1]) + " and " + said[-1] if said else "working"
    return text[:1].upper() + text[1:]


def label(text):
    """The spinner's label in plain words."""
    m = re.match(r"\s*->\s*(\w+)", text)
    if m:
        return doing(m.group(1))
    if "preparing tool calls" in text:
        return "getting ready"
    if text in ("waiting", "summarizing"):
        return text
    return "writing" if text == "streaming" else "thinking"


class ChatView:
    """Turns the loop's events into chat lines. All of its output is on the "chat" channel."""

    def __init__(self):
        self._md = paint.Markdown()
        self._last = "user"         # what the last lines were: user | step | agent | note
        self._thought = ""
        self._owed = False          # the user said something the agent has not answered yet
        self._reset_reply()
        self._step = None           # {"text", "tools": [[name, state]], "left"} until its tools are done

    def _reset_reply(self):
        self._buf = ""              # reply text not printed yet
        self._message = False       # the reply is a message: its header is printed
        self._had_text = False
        self._reasoning = False

    # -- output ----------------------------------------------------------

    def _out(self, text):
        with transcript.only("chat"):
            print(text, flush=True)

    def _begin(self, kind):
        if self._last != kind:
            self._out("")
        self._last = kind

    # -- what is in progress ----------------------------------------------

    @property
    def partial(self):
        """For the live area above the spinner: the step at work, or the reply's last line."""
        if self._step is not None:
            return ("" if self._last == "step" else "\n") + theme.strip_ansi(self._step_line(self._step))
        text = "".join(ch for ch in theme.strip_ansi(self._buf) if ch >= " " or ch in "\n\t")
        text = text.lstrip("\n")[-4000:]
        return "\n" + text if text and not self._message else text

    # -- events ------------------------------------------------------------

    def heard(self):
        """The model gets something the user typed: its answer is a message, also when it goes
        on with tool calls in the same reply."""
        self._owed = True

    def thinking(self, text):
        self._thought = text

    def text(self, chunk):
        """A piece of the reply."""
        mark = theme.strip_ansi(chunk).strip()
        if mark in ("[Reasoning]", "[/Reasoning]"):       # a <think> block inside the reply
            self._reasoning = mark == "[Reasoning]"
            return
        if self._reasoning:
            self._thought += theme.strip_ansi(chunk)
            return
        if self._step is not None:
            self._commit_step()
        self._buf += chunk
        self._had_text = self._had_text or bool(chunk.strip())
        if not self._message:
            body = self._buf.strip()
            if len(body) <= SHORT_CHARS and "\n" not in body:
                return              # may turn out to be the words of a step
        self._print_lines()

    def _print_lines(self, rest=False):
        """The complete lines of the reply; with ``rest`` the last one too."""
        if not self._message:
            self._buf = self._buf.lstrip("\n")
            if not self._buf.strip():
                return
            self._last = "agent"
            self._out("\n" + theme.c(theme.SKY, "Agent:", bold=True))
            self._message = True
            self._owed = False
        if rest:
            done, self._buf = self._buf.rstrip("\n"), ""
        elif "\n" in self._buf:
            done, self._buf = self._buf.rsplit("\n", 1)
        else:
            return
        if done or not rest:
            self._out("\n".join(self._md.line(row) for row in done.split("\n")))

    def reply_done(self, text, calls):
        """The reply is complete: a message, or the words of the step its ``calls`` make."""
        if not self._had_text and text:         # it did not stream
            self._buf = text
        said = "" if self._message else self._buf.strip()
        if not calls:
            self._print_lines(rest=True)
        else:
            if self._message:
                self._print_lines(rest=True)
                said = ""
            elif "\n" in said or len(said) > SHORT_CHARS or (self._owed and said and not _INTENT.match(said)):
                self._print_lines(rest=True)
                said = ""
            self._commit_step()
            self._step = {"text": _tidy(said, SHORT_CHARS) if said else intent(self._thought) or describe(calls),
                          "tools": [[name, None] for name, _args in calls]}
        self._thought = ""
        self._md.reset()
        self._reset_reply()

    def tool_result(self, name, is_error, result=""):
        if self._step is None:
            return
        for tool in self._step["tools"]:
            if tool[0] == name and tool[1] is None:
                bad = name == "exec_command" and paint.exit_code(result)    # may be fine: grep, a failing test
                tool[1] = "error" if is_error else "exit" if bad else "ok"
                break
        if all(state for _name, state in self._step["tools"]):
            self._commit_step()

    def flush(self):
        """Something else is about to print: what is in progress goes first."""
        self._commit_step()
        if self._buf.strip():
            self._print_lines(rest=True)
        self._last = "note"

    def run_end(self):
        """The agent is done, or was stopped: nothing stays behind in the live area."""
        self.flush()
        self._thought = ""
        self._reset_reply()
        self._last = "user"

    def _step_line(self, step):
        shown, bad = [], {"error": theme.ERR, "exit": theme.WARN}
        colour = {"ok": theme.GOOD, **bad}      # one that never finished stays grey
        for name, state in step["tools"]:
            if shown and shown[-1][:2] == [name, state]:
                shown[-1][2] += 1
            else:
                shown.append([name, state, 1])
        tools = theme.c(paint.SLATE, ", ").join(
            theme.c(colour.get(state, paint.SLATE), name) + (theme.c(paint.SLATE, f" ×{n}") if n > 1 else "")
            + (theme.c(bad[state], " ✗") if state in bad else "")
            for name, state, n in shown)
        return (f" {theme.c(paint.ICE, '→')} {step['text']} {theme.c(paint.ICE, '✻')} "
                f"{theme.c(paint.ICE, '[')}{tools}{theme.c(paint.ICE, ']')}")

    def _commit_step(self):
        step, self._step = self._step, None
        if step is not None:
            self._begin("step")
            self._out(self._step_line(step))

    # -- the banner and the past --------------------------------------------

    @staticmethod
    def banner(info):
        """The session's first lines: who answers, what is wrong, where to go from here."""
        sha = theme.dim(f" ({info['sha']})") if info.get("sha") else ""
        rows = [theme.c(theme.HEADING, "agent", bold=True) + f" v{info.get('version', '')}{sha}"]
        model = os.path.basename(str(info.get("model") or "").rstrip("/")) or "the model"
        if info.get("api_ok"):
            rows.append(f"{theme.c(theme.GOOD, '●')} {model}")
        else:
            rows.append(theme.c(theme.WARN, f"⚠ {model} does not answer: {info.get('api_detail', '')}"))
        for role, then in (("summary", "the main model does its work"), ("advisor", "going on without it")):
            if info.get(f"{role}_enabled") and not info.get(f"{role}_ok"):
                rows.append(theme.c(theme.WARN, f"⚠ the {role} model does not answer ({info.get(f'{role}_detail', '')}); {then}"))
        rows += ["", theme.dim("Type what you want done. F5 shows every step in detail, /help lists the commands.")]
        return "\n".join(rows)


def replay(history, limit=40):
    """The last messages of a resumed session as chat lines, so F5 does not lose them."""
    out, md, last = [], paint.Markdown(), None
    for m in list(history)[-limit:]:
        role, text, calls = m.get("role"), m.get("content"), m.get("tool_calls") or []
        text = theme.strip_ansi(text).strip() if isinstance(text, str) else ""
        if role == "user" and "[The user typed this while" in text:     # typed mid-task: without the note
            text = text.split("[The user typed this while", 1)[1].partition("]")[2].strip()
        if role == "user" and text and not text.startswith(("[", "SYSTEM", "<")):
            text = text.split("\n[SYSTEM CONTEXT", 1)[0].strip()
            text = text if len(text) <= 600 else text[:600] + "…"
            out += ["", theme.c(theme.GOOD, "You:") + " " + text]
            last = "user"
        elif role == "assistant" and calls:
            names = [str((c.get("function") or {}).get("name") or "?") for c in calls if isinstance(c, dict)]
            view = ChatView()
            step = {"text": _tidy(text, SHORT_CHARS) if text and "\n" not in text else describe([(n, {}) for n in names]),
                    "tools": [[n, "ok"] for n in names]}
            out += ([""] if last != "step" else []) + [view._step_line(step)]
            last = "step"
        elif role == "assistant" and text:
            out += ["", theme.c(theme.SKY, "Agent:", bold=True)] + [md.line(row) for row in text.split("\n")]
            md.reset()
            last = "agent"
    return "\n".join(out)


def wrapped(text, width=None):
    """``text`` broken at words for the terminal, colours kept, continuation lines indented."""
    if "\r" in text or re.search(r"\x1b(?!\[[0-9;]*m)", text):
        return text                 # it moves the cursor: not prose
    width = width or shutil.get_terminal_size((80, 24)).columns
    return "\n".join(paint.wrap_line(line, width - 1) for line in text.split("\n"))
