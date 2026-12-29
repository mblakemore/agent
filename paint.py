"""Colour for what the session prints: code by its language, tool lines, search hits, diffs and
the agent's markdown, all from the aurora palette (theme.py).

Only the look changes. Without colour (NO_COLOR, a pipe) every function gives its text back, and
a line that already carries escape codes is left alone. The one thing taken out is markdown's
`**` and leading `#`, which the bold and the colour replace.
"""
import functools
import os
import re

import theme

# The palette's softer companions: code needs more shades than the five with a meaning.
LILAC = (178, 153, 255)     # keywords, tool arrows
PINK  = (255, 143, 199)     # numbers, constants
FOAM  = (140, 240, 200)     # strings
ICE   = (150, 215, 255)     # the chat view's step marks: → ✻ [ ]
SLATE = (122, 132, 158)     # comments, line numbers, punctuation

DIFF_LINES = 12             # changed lines shown for one edit


def on():
    return not theme._no_color()


def _italic(rgb, text):
    return f"{theme.escape(rgb)}\033[3m{text}{theme.RESET or chr(27) + '[0m'}"


# ── code ────────────────────────────────────────────────────────────────

@functools.lru_cache(maxsize=64)
def _lexer_for(ext, name):
    """The Pygments lexer for a file name, None when there is none or no Pygments."""
    try:
        from pygments.lexers import get_lexer_for_filename
        return get_lexer_for_filename(name, stripnl=False, ensurenl=False)
    except Exception:  # noqa: BLE001 - not installed, or an unknown type
        return None


@functools.lru_cache(maxsize=64)
def _lexer_named(name):
    try:
        from pygments.lexers import get_lexer_by_name
        return get_lexer_by_name(name, stripnl=False, ensurenl=False)
    except Exception:  # noqa: BLE001
        return None


def lexer_for(path):
    base = os.path.basename(str(path or ""))
    ext = os.path.splitext(base)[1].lower()
    if ext in (".txt", ".log", ""):
        if base.lower() not in ("dockerfile", "makefile"):
            return None
    return _lexer_for(ext, "x" + ext if ext else base)


@functools.lru_cache(maxsize=512)
def _shade(token):
    """(colour or None, italic) for a Pygments token type."""
    from pygments.token import Comment, Generic, Keyword, Literal, Name, Number, Operator, Punctuation, String
    for kind, look in (
            (Comment, (SLATE, True)), (String.Doc, (SLATE, True)),
            (Keyword.Constant, (PINK, False)), (Keyword.Type, (theme.SKY, False)), (Keyword, (LILAC, False)),
            (Operator.Word, (LILAC, False)), (Number, (PINK, False)), (String, (FOAM, False)),
            (Literal, (FOAM, False)),
            (Name.Function, (theme.SKY, False)), (Name.Class, (theme.SKY, False)),
            (Name.Decorator, (LILAC, False)), (Name.Tag, (theme.SKY, False)),
            (Name.Attribute, (LILAC, False)), (Name.Builtin, (theme.SKY, False)),
            (Name.Variable, (PINK, False)), (Name.Constant, (PINK, False)),
            (Generic.Heading, (theme.HEADING, False)), (Generic.Subheading, (theme.HEADING, False)),
            (Generic.Deleted, (theme.ERR, False)), (Generic.Inserted, (theme.GOOD, False)),
            (Punctuation, (SLATE, False))):
        if token in kind:
            return look
    return (None, False)


def code(text, lexer):
    """``text`` coloured by ``lexer``, each line closed on its own so it can be cut apart."""
    if lexer is None or not text or not on() or "\x1b" in text:
        return text
    try:
        out = []
        for token, value in lexer.get_tokens(text):
            rgb, italic = _shade(token)
            for i, part in enumerate(value.split("\n")):
                if i:
                    out.append("\n")
                if part:
                    out.append(part if rgb is None or not part.strip()
                               else _italic(rgb, part) if italic else theme.c(rgb, part))
        painted = "".join(out)
    except Exception:  # noqa: BLE001 - a lexer's bug costs the colour, not the output
        return text
    return painted if theme.strip_ansi(painted) == text else text


# ── tool lines ──────────────────────────────────────────────────────────

def _value(text, name, key):
    if name == "exec_command" and key == "command":
        return code(text, _lexer_named("bash"))
    if text[:1] in "'\"":
        return theme.c(FOAM, text)
    return theme.c(PINK, text)


def call(name, parts, text):
    """``  → name(key=value, …)``. ``parts``: [(key, shown value)], or None for ``text`` as is."""
    if not on():
        return f"  → {name}({text})"
    if parts is None:
        inner = text
    else:
        inner = theme.c(SLATE, ", ").join(theme.c(SLATE, f"{k}=") + _value(v, name, k) for k, v in parts)
    return (f"  {theme.c(theme.CHROME, '→')} {theme.c(theme.SKY, name, bold=True)}"
            f"{theme.c(SLATE, '(')}{inner}{theme.c(SLATE, ')')}")


_EXIT = re.compile(r"^\[session: [^\]]*\] exit=(-?\d+)")


def exit_code(result):
    """The exit code an exec_command result starts with, 0 when it names none."""
    m = _EXIT.match(result or "")
    return int(m.group(1)) if m else 0


def outcome(result, seconds=None):
    """The end of an exec_command line: OK or the exit code, and how long it took."""
    code_ = exit_code(result)
    text = theme.c(theme.GOOD, "OK", bold=True) if code_ == 0 else theme.c(theme.WARN, f"exit {code_}", bold=True)
    if seconds is not None and seconds >= 0.95:
        text += theme.c(SLATE, f" {seconds:.0f}s" if seconds < 60 else f" {seconds // 60:.0f}m{seconds % 60:02.0f}s")
    return text


# ── results ─────────────────────────────────────────────────────────────

_NUMBERED = re.compile(r"^(\s*\d+)(  )(.*)$")
_HIT = re.compile(r"^(.+?)([:-])(\d+)([:-])(\s?)(.*)$")


def _read(lines, args):
    """read_file: the gutter in slate, the code by the file's type. The code is coloured in one
    piece, so a string or comment over several lines keeps its colour."""
    rows = [_NUMBERED.match(line) for line in lines]
    body = code("\n".join(m.group(3) for m in rows if m), lexer_for(args.get("path"))).split("\n")
    if len(body) != sum(1 for m in rows if m):
        return lines
    left = iter(body)
    return [theme.c(SLATE, m.group(1)) + m.group(2) + next(left) if m
            else theme.c(theme.HEADING, line) if line.startswith("[") else line
            for line, m in zip(lines, rows)]


def shorten(name, text):
    """search_files names every hit by its full path; the part everybody knows, the folder the
    agent runs in, is left out on the screen."""
    if name != "search_files" or not on():
        return text
    here = os.path.join(os.getcwd(), "")
    return "\n".join(line[len(here):] if line.startswith(here) else line for line in text.split("\n"))


def _search(lines, args):
    """search_files: file, line number, the code, and the match itself in bold pink."""
    try:
        want = re.compile(str(args.get("pattern") or "(?!)"), 0 if args.get("case_sensitive") else re.I)
    except re.error:
        want = None
    out = []
    for line in lines:
        m = _HIT.match(line)
        if line.startswith("[") or not m:
            out.append(theme.c(theme.HEADING, line) if line.startswith("[") else line)
            continue
        path, _, number, mark, gap, text = m.groups()
        folder, base = os.path.split(path)
        where = (theme.c(SLATE, folder + "/") if folder else "") + theme.c(theme.SKY, base)
        if mark == ":":
            hit = want.search(text) if want else None
            if hit and hit.group():
                a, b = hit.span()
                text = text[:a] + theme.c(PINK, text[a:b], bold=True) + text[b:]
        else:
            text = theme.c(SLATE, text) if text else text
        out.append(f"{where}{theme.c(SLATE, m.group(2))}{theme.c(LILAC, number)}{theme.c(SLATE, mark)}{gap}{text}")
    return out


_KINDS = (((".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".c", ".h", ".cc", ".cpp", ".java", ".rb", ".php",
            ".sh", ".lua", ".swift", ".kt", ".cs", ".html", ".css"), FOAM),
          ((".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".env", ".xml", ".sql", ".csv"), PINK),
          ((".md", ".rst", ".txt", ".pdf"), LILAC))


def _listing(lines, _args):
    """list_files: folders in sky, files by what they are."""
    out = []
    for line in lines:
        folder, base = os.path.split(line)
        if line.startswith("["):
            out.append(theme.c(theme.HEADING, line))
        elif line.endswith("/"):
            out.append(theme.c(theme.SKY, line))
        else:
            ext = os.path.splitext(base)[1].lower()
            rgb = next((c for exts, c in _KINDS if ext in exts), None)
            out.append((theme.c(SLATE, folder + "/") if folder else "") + (theme.c(rgb, base) if rgb and base else base))
    return out


_PAINTERS = {"read_file": _read, "search_files": _search, "list_files": _listing}


def result(name, args, text):
    """A tool's (possibly shortened) result, line for line the same text."""
    if not on() or "\x1b" in text:
        return text
    painter = _PAINTERS.get(name)
    args = args if isinstance(args, dict) else {}
    try:
        if painter is not None:
            return "\n".join(painter(text.split("\n"), args))
        if text.lstrip()[:1] in "{[" and text.rstrip()[-1:] in "}]":
            return code(text, _lexer_named("json"))
    except Exception:  # noqa: BLE001
        pass
    return text


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def change(text, args, limit=DIFF_LINES):
    """The result of a tool that changed a file: what it did, then the changed lines with their
    numbers and `-`/`+`, at most ``limit`` of them (None: all). None when it has no diff."""
    head, found, diff = text.partition("\n\nDiff:\n")
    if not found or not on() or "\x1b" in text:
        return None
    rows, old, new = [], 0, 0           # (number, sign, line)
    for line in diff.split("\n"):
        m = _HUNK.match(line)
        if m:
            old, new = int(m.group(1)), int(m.group(2))
        elif not old and not new:
            continue                    # the --- and +++ lines
        elif line.startswith("-"):
            rows.append((old, "-", line[1:]))
            old += 1
        elif line.startswith("+"):
            rows.append((new, "+", line[1:]))
            new += 1
        else:
            rows.append((new, " ", line[1:]))
            old, new = old + 1, new + 1
    # The new side is coloured in one piece, so a string over several lines keeps its colour.
    after = iter(code("\n".join(r[2] for r in rows if r[1] != "-"),
                      lexer_for(args.get("path") if isinstance(args, dict) else "")).split("\n"))
    out = []
    for number, sign, line in rows:
        shown = line if sign == "-" else next(after, line)
        if sign == " ":
            continue
        rgb = theme.ERR if sign == "-" else theme.GOOD
        out.append(f"{theme.c(SLATE, f'{number:>4}')} {theme.c(rgb, sign, bold=True)} "
                   + (theme.c(rgb, shown) if sign == "-" else shown))
    if limit and len(out) > limit:
        out = out[:limit - 1] + [theme.c(SLATE, f"     … {len(out) - limit + 1} more changed lines")]
    return "\n".join([head] + out)


# ── the agent's markdown ────────────────────────────────────────────────

_FENCE = re.compile(r"^\s*(```+|~~~+)\s*([\w+#.-]*)")
_HEAD = re.compile(r"^(#{1,6})\s+(.*)$")
_ITEM = re.compile(r"^(\s*)([-*+•]|\d+[.)])(\s+)(.*)$")
_INLINE = re.compile(r"(`+)(.+?)\1|\*\*(\S(?:.*?\S)?)\*\*|(https?://[^\s)>\]]+)")


def _inline(text):
    def look(m):
        if m.group(2):
            return theme.c(FOAM, m.group(0))
        if m.group(3):
            return f"\033[1m{re.sub(r'`([^`]+)`', lambda c: theme.c(FOAM, c.group(0)) + chr(27) + '[1m', m.group(3))}\033[0m"
        return f"{theme.escape(theme.SKY)}\033[4m{m.group(4)}\033[0m"
    return _INLINE.sub(look, text)


class Markdown:
    """Line by line, as the reply streams in; it remembers an open code block."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.fence, self.lexer = None, None

    def line(self, text):
        if not on() or "\x1b" in text:
            return text
        try:
            return self._line(text)
        except Exception:  # noqa: BLE001
            return text

    def _line(self, text):
        m = _FENCE.match(text)
        if m and (self.fence is None or (text.strip().startswith(self.fence) and not m.group(2))):
            if self.fence is None:
                self.fence, self.lexer = m.group(1), _lexer_named(m.group(2).lower()) if m.group(2) else None
            else:
                self.reset()
            return theme.c(SLATE, text)
        if self.fence is not None:
            return code(text, self.lexer)
        m = _HEAD.match(text)
        if m:
            return theme.c(theme.HEADING, m.group(2).replace("**", ""), bold=True)
        if text.startswith(">"):
            return theme.c(theme.CHROME, "▌") + theme.c(SLATE, text[1:])
        if re.fullmatch(r"\s*([-*_])\1{2,}\s*", text):
            return theme.c(theme.CHROME, "─" * 40)
        if text.lstrip().startswith("|") and text.rstrip().endswith("|"):
            if set(text) <= set("|-: "):
                return theme.c(SLATE, text)
            return theme.c(SLATE, "|").join(_inline(cell) for cell in text.split("|"))
        m = _ITEM.match(text)
        if m:
            return m.group(1) + theme.c(LILAC, m.group(2)) + m.group(3) + _inline(m.group(4))
        return _inline(text)


def plain_markdown(text):
    """``text`` without the marks for bold and code, for a line that is not rendered."""
    return re.sub(r"\*\*(\S(?:.*?\S)?)\*\*", r"\1", str(text)).replace("`", "")


_SGR = re.compile(r"(\x1b\[[0-9;]*m)")
_HANG = re.compile(r"^\s*(?:[-*+•→▌]|\d+[.)])\s+|^\s+")


def wrap_line(line, width):
    """One coloured line broken at spaces into rows of at most ``width`` columns. The rows after
    the first line up with the text behind a bullet or an arrow."""
    plain = _SGR.sub("", line)
    if len(plain) * 2 <= width:
        return line
    import message_view             # it needs prompt_toolkit, as the views do
    hang = _HANG.match(plain)
    spans = message_view._spans(plain, width, " " * min(len(hang.group()), width // 2) if hang else "")
    if len(spans) < 2:
        return line
    chars, active = [], ""          # every visible character with the colours it has
    for part in _SGR.split(line):
        if _SGR.fullmatch(part):
            active = "" if part in ("\x1b[0m", "\x1b[m") else active + part
        else:
            chars += [(active, ch) for ch in part]
    rows = []
    for indent, a, b in spans:
        row, was = indent, ""
        for style, ch in chars[a:b]:
            if style != was:
                row += ("\x1b[0m" if was else "") + style
                was = style
            row += ch
        rows.append(row + ("\x1b[0m" if was else ""))
    return "\n".join(rows)
