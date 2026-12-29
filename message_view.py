"""The F4 view: what the agent last wrote to the user, over the whole screen until esc.

It is an application of its own on the terminal's alternate screen, run inside the prompt's
`in_terminal()`: the agent keeps working, what it prints meanwhile queues behind the view, and
closing brings back the scrollback and a half-typed line as they were.
"""
import re

import paint
import theme

_THINK = re.compile(r"<think>.*?</think>\s*", re.S)


def messages(history):
    """[(text, working)] of the assistant's messages with words in them, oldest first;
    ``working``: said on the way, with tool calls, and not as a reply."""
    out = []
    for m in list(history):
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        text = m.get("content")
        if isinstance(text, list):
            text = "\n".join(b["text"] for b in text if isinstance(b, dict) and isinstance(b.get("text"), str))
        text = clean(text) if isinstance(text, str) else ""
        if text:
            out.append((text, bool(m.get("tool_calls"))))
    return out


def clean(text):
    """Without thinking tags, escape codes and control characters; tabs as spaces."""
    text = theme.strip_ansi(_THINK.sub("", text)).replace("\r\n", "\n").expandtabs(4)
    return "".join(ch for ch in text if ch == "\n" or (ch >= " " and ch != "\x7f")).strip("\n").rstrip()


def wrap(text, width):
    """Lines of at most ``width`` columns, broken at spaces where there are any; a wrapped
    line keeps its indentation."""
    return [indent + line[a:b] for line in text.split("\n") for indent, a, b in _spans(line, width)]


def styled(text, width):
    """The same lines as prompt_toolkit fragments, with the markdown and code in colour."""
    from prompt_toolkit.formatted_text import ANSI, to_formatted_text
    md, out = paint.Markdown(), []
    for line in text.split("\n"):
        chars = [(f[0], ch) for f in to_formatted_text(ANSI(md.line(line))) for ch in f[1]]
        for indent, a, b in _spans("".join(ch for _style, ch in chars), width):
            out.append([("", indent)] + chars[a:b])
    return out


def _spans(line, width, hang=None):
    """[(indent, start, end)]: where ``line`` is cut, and what goes before each piece."""
    from prompt_toolkit.utils import get_cwidth
    width = max(4, width)
    line = line.rstrip()
    indent = line[:len(line) - len(line.lstrip())][:width // 2] if hang is None else hang
    out, start, lead = [], 0, ""
    while True:
        used, at, space = len(lead), start, None
        while at < len(line):
            used += max(0, get_cwidth(line[at]))
            if used > width:
                break
            at += 1
            if line[at - 1] == " " and line[start:at].strip():
                space = at
        if at >= len(line):
            return out + [(lead, start, at)]
        if line[at] == " ":                 # the word ends exactly at the edge
            space = at
        at = space if space is not None else max(start + 1, at)
        out.append((lead, start, start + len(line[start:at].rstrip())))
        while at < len(line) and line[at] == " ":
            at += 1
        start, lead = at, indent


class View:
    """The state of an open view: which message, and how far it is scrolled."""

    def __init__(self, msgs):
        self.msgs = msgs
        self.at = len(msgs) - 1
        self.top = 0
        self._rows = (None, [])     # the message wrapped and coloured, for one width

    def step(self, by):
        """An earlier (-1) or later (+1) message, from its start."""
        at = min(max(0, self.at + by), len(self.msgs) - 1)
        if at != self.at:
            self.at, self.top = at, 0

    def lines(self, width, height):
        """The lines in view, as fragments; the scroll position is put back in range first."""
        key = (self.at, width)
        if self._rows[0] != key:
            self._rows = (key, styled(self.msgs[self.at][0], width))
        rows = self._rows[1]
        self.total, self.height = len(rows), height
        self.top = min(max(0, self.top), max(0, len(rows) - height))
        return rows[self.top:self.top + height]

    def title(self):
        name = "Last message" if self.at == len(self.msgs) - 1 else "Earlier message"
        return (f" {name} ({self.at + 1} of {len(self.msgs)})"
                + (", said while working " if self.msgs[self.at][1] else " "))

    def hint(self):
        more = f"{min(self.top + self.height, self.total)}/{self.total} lines   " if self.total > self.height else ""
        return f" {more}esc close   ↑↓ PgUp PgDn scroll   ← → earlier, later "


def application(msgs, *, input=None, output=None, style=None):  # noqa: A002 - prompt_toolkit's names
    """The full-screen application; it ends on esc, q, F4 or ctrl-C."""
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import HSplit, Layout, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.widgets import Frame

    view = View(msgs)

    def size():
        s = app.output.get_size()
        return max(4, s.columns - 4), max(1, s.rows - 3)      # the frame, a margin, the hint line

    def body():
        return [f for line in view.lines(*size()) for f in [("", " "), *line, ("", "\n")]][:-1]

    kb = KeyBindings()

    @kb.add("escape", eager=True)
    @kb.add("q")
    @kb.add("f4")
    @kb.add("c-c")
    def _(event):
        event.app.exit()

    def scroll(*keys, by):
        def handler(event):
            view.top += by(size()[1])
        for k in keys:
            kb.add(k)(handler)
    scroll("up", "k", by=lambda page: -1)
    scroll("down", "j", "enter", by=lambda page: 1)
    scroll("pageup", "b", by=lambda page: -max(1, page - 2))
    scroll("pagedown", "space", by=lambda page: max(1, page - 2))
    scroll("home", "g", by=lambda page: -10 ** 9)
    scroll("end", "G", by=lambda page: 10 ** 9)

    @kb.add("left")
    def _(event):
        view.step(-1)

    @kb.add("right")
    def _(event):
        view.step(1)

    root = HSplit([Frame(Window(FormattedTextControl(body, focusable=True, show_cursor=False)), title=view.title),
                   Window(FormattedTextControl(view.hint), height=1, style="class:message-hint")])
    app = Application(layout=Layout(root), key_bindings=kb, full_screen=True, style=style,
                      input=input, output=output)
    app.ttimeoutlen = 0.05      # esc closes at once; an arrow key's bytes arrive together
    app.view = view
    return app


async def show(parent, msgs, style=None):
    """Run the view over ``parent``, the prompt's running application."""
    from prompt_toolkit.application import create_app_session, in_terminal
    async with in_terminal():
        # A session of its own: the prompt stays "the" application for other threads, so what
        # they print waits for in_terminal() to end instead of drawing into the view.
        with create_app_session(input=parent.input, output=parent.output):
            app = application(msgs, input=parent.input, output=parent.output, style=style)

            # The prompt was told to end (a sudo question, an exit): it waits for in_terminal(),
            # so the view has to go first.
            def _prompt_ended(_f):
                if app.is_running and not app.is_done:
                    app.exit()
            ended = parent.future
            if ended is None or ended.done():
                return
            ended.add_done_callback(_prompt_ended)
            try:
                await app.run_async(handle_sigint=False, set_exception_handler=False)
            finally:
                ended.remove_done_callback(_prompt_ended)
