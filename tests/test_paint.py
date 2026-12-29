"""paint.py: colour changes the look of the output and never its text."""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import activity  # noqa: E402
import callbacks  # noqa: E402
import paint as P  # noqa: E402
import theme  # noqa: E402


@pytest.fixture
def colour(monkeypatch):
    monkeypatch.setattr(theme, "_no_color", lambda: False)
    monkeypatch.setattr(theme, "RESET", "\033[0m")
    monkeypatch.setattr(theme, "BOLD", "\033[1m")
    monkeypatch.setattr(callbacks.shutil, "get_terminal_size", lambda *a: os.terminal_size((90, 24)))


def esc(rgb):
    return theme.escape(rgb)


READ = '[a.py: lines 1-6 of 6]\n   1  import os\n   2  \n   3  def f(x):\n   4      """two\n   5      lines"""\n   6      return x + 1  # one'
SEARCH = "[Searched '/w' (1 files, 1 matched, 1 results)]\n/w/src/a-b.py:4-     x = 1\n/w/src/a-b.py:5:     Return x"
DIFF = "Edited 'a.py'.\n\nDiff:\n--- \n+++ \n@@ -10,3 +10,4 @@\n a = 1\n-b = 2\n+b = 5\n+    --x\n c = 3"
CASES = [("read_file", {"path": "a.py"}, READ), ("read_file", {"path": "x.unknown"}, READ), ("read_file", {}, "Binary"),
         ("read_file", {"path": "a.py"}, READ[:70]), ("search_files", {"pattern": "return"}, SEARCH),
         ("search_files", {"pattern": "("}, SEARCH), ("list_files", {}, "src/\nsrc/a.py\nREADME.md\nx"),
         ("web_fetch", {}, '{"a": [1, true, "x"]}'), ("web_fetch", {}, "plain"), ("read_file", None, READ)]


@pytest.mark.parametrize("name,args,text", CASES)
def test_the_text_stays_the_same(colour, name, args, text):
    painted = P.result(name, args, text)
    assert theme.strip_ansi(painted) == text
    for line in painted.split("\n"):                    # each line stands alone: they are cut apart
        assert "\x1b[" not in line or line.rstrip().endswith("\x1b[0m") or re.search(r"\x1b\[0m[^\x1b]*$", line)


@pytest.mark.parametrize("name,args,text", CASES)
def test_without_colour_nothing_is_added(monkeypatch, name, args, text):
    monkeypatch.setattr(theme, "_no_color", lambda: True)
    assert P.result(name, args, text) == text and P.change(DIFF, {}) is None
    assert P.Markdown().line("# **x** `y`") == "# **x** `y`"
    assert P.call("f", [("a", "1")], "a=1") == "  → f(a=1)"


def test_code_is_coloured_by_the_files_type(colour):
    out = P.result("read_file", {"path": "src/a.py"}, READ).split("\n")
    assert esc(P.LILAC) + "import" in out[1] and esc(P.SLATE) in out[1]
    assert esc(P.SLATE) in out[5].split("5", 1)[1]        # the docstring's second line is still one
    assert P.lexer_for("notes.txt") is None and P.lexer_for("a.json") is not None and P.lexer_for("Makefile") is not None


def test_the_match_stands_out(colour):
    out = P.result("search_files", {"pattern": "return"}, SEARCH).split("\n")
    assert theme.c(P.PINK, "Return", bold=True) in out[2] and esc(P.PINK) not in out[1]
    assert theme.c(theme.SKY, "a-b.py") in out[1]


def test_an_escape_code_in_the_output_is_left_alone(colour):
    assert P.result("read_file", {"path": "a.py"}, "\x1b[31mx") == "\x1b[31mx"


def test_a_change_shows_its_lines_with_their_numbers(colour):
    rows = theme.strip_ansi(P.change(DIFF, {"path": "a.py"})).split("\n")
    assert rows == ["Edited 'a.py'.", "  11 - b = 2", "  11 + b = 5", "  12 +     --x"]
    many = "Wrote 'x'\n\nDiff:\n--- \n+++ \n@@ -0,0 +1,40 @@\n" + "\n".join(f"+{i}" for i in range(40))
    short = P.change(many, {}).split("\n")
    assert len(short) == 1 + P.DIFF_LINES and "29 more changed lines" in short[-1]
    assert len(P.change(many, {}, None).split("\n")) == 41 and P.change("Wrote 'x'", {}) is None


def test_the_tools_own_diff_is_plain_and_has_no_doubled_lines(colour):
    from tools.file import _get_diff
    got = _get_diff("a\nb\nc\n", "a\nB\nc\n")
    assert "\x1b" not in got and got.split("\n")[2:] == ["@@ -1,3 +1,3 @@", " a", "-b", "+B", " c"]
    assert theme.strip_ansi(P.change("Edited\n\nDiff:\n" + got, None)).split("\n")[1:] == ["   2 - b", "   2 + B"]


def test_search_hits_are_named_from_the_agents_folder(colour, monkeypatch):
    monkeypatch.chdir("/tmp")
    assert P.shorten("search_files", "/tmp/a.py:1: x\n/tmpx/b:1: y") == "a.py:1: x\n/tmpx/b:1: y"
    assert P.shorten("exec_command", "/tmp/a") == "/tmp/a"


def test_results_sit_under_their_call_in_whole_lines(colour, capsys):
    cb = callbacks.TerminalCallbacks()
    cb.on_tool_result("list_files", {}, "a.py\nb.py", False)
    assert shown(capsys) == ["    Result: a.py", "    b.py"]
    cb.on_tool_result("web_fetch", {}, "\n".join(["word " * 5] * 40), False)
    rows = shown(capsys)
    assert all(r.strip().endswith("word") for r in rows[:-1])
    assert int(re.search(r"truncated (\d+)", rows[-1]).group(1)) == 40 * 26 - 1 - (len(rows) - 1) * 26 + 1


def test_markdown(colour):
    md = P.Markdown()
    plain = lambda s: theme.strip_ansi(md.line(s))  # noqa: E731
    assert plain("## A **title**") == "A title"
    assert plain("- **bold** and `x = 1`") == "- bold and `x = 1`"
    assert plain("2 ** 3 and a * b, snake_case_name") == "2 ** 3 and a * b, snake_case_name"
    assert plain("```python") == "```python" and plain("# a **comment**") == "# a **comment**"
    assert esc(P.LILAC) in md.line("return 1")
    assert plain("```") == "```" and plain("# out") == "out"
    md.line("```")
    md.reset()
    assert plain("# out") == "out"


# ── the tool lines ────────────────────────────────────────────────────────────

def run(result="[session: s] exit=0\nhi", seconds=None, between=None, verbose=False, command="ls -la", monkeypatch=None):
    cb = callbacks.TerminalCallbacks(verbose=verbose)
    monkeypatch.setitem(activity.STATE, "last_tool", ("exec_command", 1, 0))
    monkeypatch.setitem(activity.STATE, "last_tool_s", seconds)
    cb.on_tool_start("exec_command", {"command": command})
    if between:
        cb.on_notice("info", between)
    cb.on_tool_result("exec_command", {"command": command}, result, result.startswith("Error"))


def shown(capsys):
    return [x for x in theme.strip_ansi(capsys.readouterr().out).replace("\r", "").split("\n") if x]


@pytest.mark.parametrize("result,seconds,end", [
    ("[session: s] exit=0\nhi", 0.2, "OK"), ("[session: s] exit=0", 12.4, "OK 12s"), ("[session: s] exit=2\nno", None, "exit 2"),
    ("[session: s] exit=0", 125, "OK 2m05s"), ("started in the background", None, "OK")])
def test_ok_ends_the_command_line(colour, capsys, monkeypatch, result, seconds, end):
    run(result, seconds, monkeypatch=monkeypatch)
    assert shown(capsys) == [f"  → exec_command(command='ls -la')  {end}"]


def test_a_long_command_is_cut_and_keeps_its_ok(colour, capsys, monkeypatch):
    run(command="x" * 500, monkeypatch=monkeypatch)
    line, = shown(capsys)
    assert len(line) <= 89 and line.endswith("OK")


def test_something_printed_between_sends_the_line_out_first(colour, capsys, monkeypatch):
    run(between="a notice", monkeypatch=monkeypatch)
    assert shown(capsys) == ["  → exec_command(command='ls -la')", "  a notice", "    OK"]


def test_a_failure_to_run_and_verbose_show_the_result(colour, capsys, monkeypatch):
    run("Error: no bash", monkeypatch=monkeypatch)
    assert shown(capsys) == ["  → exec_command(command='ls -la')", "    Result: Error: no bash"]
    run(verbose=True, monkeypatch=monkeypatch)
    assert shown(capsys)[1:] == ["    Result: [session: s] exit=0", "hi"]


def test_a_pipe_gets_the_two_lines_it_always_got(capsys, monkeypatch):
    monkeypatch.setattr(theme, "_no_color", lambda: True)
    run("[session: s] exit=1\nx", monkeypatch=monkeypatch)
    assert capsys.readouterr().out == "  → exec_command(command='ls -la')\n    OK\n"


def test_streamed_text_does_not_overtake_a_held_line(colour, capsys):
    cb = callbacks.TerminalCallbacks()
    cb.on_tool_start("exec_command", {"command": "ls"})
    cb.on_stream_chunk("text")
    assert shown(capsys) == ["  → exec_command(command='ls')", "text"]


def test_a_long_file_shows_its_first_lines_coloured_as_part_of_the_whole(colour, capsys):
    body = ['"""One'] + ["long docstring line " * 3] * 20 + ['"""', "x = 1"]
    text = "\n".join(["[a.py: lines 1-23 of 23]"] + [f"{i:>4}  {row}" for i, row in enumerate(body, 1)])
    callbacks.TerminalCallbacks().on_tool_result("read_file", {"path": "a.py"}, text, False)
    raw = capsys.readouterr().out
    rows = theme.strip_ansi(raw).rstrip("\n").split("\n")
    assert len(rows) == callbacks._FILE_LINES + 1 and rows[1] == '   1  """One' and "truncated" in rows[-1]
    assert esc(P.FOAM) not in raw           # seen as the docstring it is, not an unclosed string
