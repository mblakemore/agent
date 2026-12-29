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
    assert P.result(name, args, text) == text and P.diff({"old_string": "a", "new_string": "b"}) == []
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


def test_a_diff_has_only_what_changed(colour):
    args = {"path": "a.py", "old_string": "a = 1\nb = 2\nc = 3", "new_string": "a = 1\nb = 5\nc = 3"}
    assert [theme.strip_ansi(x) for x in P.diff(args)] == ["- b = 2", "+ b = 5"]
    long = P.diff({"old_string": "x", "new_string": "\n".join(map(str, range(40)))})
    assert len(long) == P.DIFF_LINES and "more changed lines" in long[-1]
    assert P.diff({"old_string": None}) == [] and P.diff("x") == []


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
