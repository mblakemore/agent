"""The chat view: one readable line per step, and the details one key away."""
import io
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
pytest.importorskip("prompt_toolkit")

import chat_view as C  # noqa: E402
import commands  # noqa: E402
import paint  # noqa: E402
import theme  # noqa: E402
import transcript as T  # noqa: E402
import tui  # noqa: E402


@pytest.mark.parametrize("thinking,said", [
    ("The user wants a fix. I need to see the file first. Let me read calc.py now.", "I need to see the file first. Let me read calc.py now"),
    ("Okay, so the test fails.\nNow I'll write the config and clear the old cache.", "The test fails. Now I'll write the config and clear the old cache"),
    ("Good, let me check `a.py` and **b.py**: both matter.", "Good, let me check a.py and b.py: both matter"),
    ("Should I edit first? The edit depends on the read.", "The edit depends on the read"),
    ("I'll read a.py. Let me just call both within the same block.", "I'll read a.py"),
    ("The user wants X. Hmm, what now?", ""), ("", ""), (None, ""), ("ok", ""),
    ("Ahora voy a leer el archivo.", "Ahora voy a leer el archivo")])
def test_the_sentence_that_says_what_comes_next(thinking, said):
    assert C.intent(thinking) == said


@pytest.mark.parametrize("thinking,said", [
    ("Is it there? Let me look at the file.", "Let me look at the file"),               # not a question
    ("It fails on tax. Is it rounding? Let me look at calc.py.", "Let me look at calc.py"),  # only the sentence right before
    ("Hmm, the user wants X. Let me look at calc.py.", "Let me look at calc.py"),
    ("Reason " + "because " * 30 + "so. Let me look at calc.py.", "Let me look at calc.py"),
    # from Qwen4's thinking
    ("Let me think about typical cases: 0.1+0.2.\n\nCheck whether there's a test directory. Only src/. Add tests/test_calc.py. "
     "Check pytest availability (.pytest_cache exists).", "Add tests/test_calc.py. Check pytest availability (.pytest_cache exists)"),
    ("Is it 0.2775? Or 0.27750000001. I need to run the tests to check.", "I need to run the tests to check"),
    ("The file is small. Let me think about it.", "The file is small"),
    ("I'll fix it with round(). I'll add a test file.", "I'll fix it with round(). I'll add a test file")])
def test_the_reason_comes_along_when_it_is_short(thinking, said):
    assert C.intent(thinking) == said


def test_what_the_model_says_with_a_call_is_never_cut(screen):
    screen.on()
    said = "I'll look at the tax function first, because " + "the rounding is off in a few places and " * 5 + "it matters"
    assert C.STEP_CHARS < len(said) <= C.SHORT_CHARS
    step(screen, text=said, calls=READ)
    assert " ".join(screen.chat().split()) == f"→ {said} ✻ [read_file]"


def test_a_long_sentence_is_cut_at_a_word():
    said = C.intent("Let me " + "look into this " * 40)
    assert len(said) <= C.STEP_CHARS + 1 and said.endswith("…") and not said.endswith(" …")


@pytest.mark.parametrize("calls,said", [
    ([("read_file", {"path": "src/calc.py"})], "Reading calc.py"),
    ([("exec_command", {"command": "ls"})], "Running a command"),
    ([("write_file", {"path": "/w/a.json"}), ("exec_command", {})], "Writing a.json and running a command"),
    ([("search_files", {"pattern": "tax"})], "Searching for “tax”"), ([("list_files", {"path": "."})], "Looking through a folder"),
    ([("web_fetch", {"url": "https://a.org/x"})], "Reading a.org"), ([("read_file", {"path": 3})], "Reading a file"),
    ([("my_tool", {})], "Using my_tool"), ([("read_file", "x")], "Reading a file"),
    ([("read_file", {"path": f"{i}.py"}) for i in range(5)], "Reading 0.py, reading 1.py and 3 more things")])
def test_a_step_nobody_put_in_words(calls, said):
    assert C.describe(calls) == said


def test_the_spinner_speaks_plainly():
    assert [C.label(x) for x in ("Agent:", "streaming", "-> exec_command (rm -rf x)", "preparing tool calls", "-> odd", "waiting", "summarizing")] == [
        "thinking", "writing", "running a command", "getting ready", "using odd", "waiting", "summarizing"]


# ── the two records ───────────────────────────────────────────────────────────

@pytest.fixture
def screen(monkeypatch):
    """A session with both views on a fake terminal, live input's prompt pretended."""
    real = io.StringIO()
    real.isatty = lambda: True
    details = T.Transcript()
    rec = T.Recorder(details, real, T.Transcript())
    rec.active = "chat"
    monkeypatch.setattr(T, "_current", details)
    monkeypatch.setattr(T, "_two_views", rec)
    monkeypatch.setattr(theme, "_no_color", lambda: True)
    session = tui.TuiSession(history=[], summary_state={}, config={"llm": {"model": "/models/qwen.gguf"}}, ctx_size=1000,
                             cb=mock.Mock(verbose=False), estimate_tokens=lambda m: 1)
    cb = tui.TuiCallbacks(session)
    monkeypatch.setattr(tui.TuiCallbacks, "_live_app_active", staticmethod(lambda: True))
    s = SimpleNamespace(rec=rec, cb=cb, session=session, real=real,
                        on=lambda: monkeypatch.setattr(sys, "stdout", rec),   # in the test: pytest swaps it after setup
                        chat=lambda: rec.chat.render(200), details=lambda: details.render(200))
    yield s


def step(s, thinking="", text="", calls=(), errors=(), run=True):
    if thinking:
        s.cb.on_thinking(thinking)
    for i in range(0, len(text), 7):
        s.cb.on_stream_chunk(text[i:i + 7])
    s.cb.on_assistant_text(text)
    s.cb.on_reply(text, list(calls))
    if calls:
        s.cb.on_tool_batch_start(len(calls))
        for i, (name, args) in enumerate(calls if run else ()):
            s.cb.on_tool_start(name, args)
            s.cb.on_tool_result(name, args, "Error: no" if i in errors else "result text", i in errors)


READ = [("read_file", {"path": "a.py"})]


def test_a_session_reads_as_a_conversation(screen):
    screen.on()
    step(screen, "The user wants a fix. Let me look at the file.", calls=READ)
    step(screen, text="Now I'll fix it and run the tests.", calls=[("edit_file", {}), ("exec_command", {}), ("exec_command", {})])
    screen.cb.on_notice("info", "[207 tokens · 2.8s]")
    screen.cb.on_notice("info", "")
    screen.cb.on_summary_ready()
    step(screen, text="Done.\n\nThe **tax** is rounded.")
    screen.cb.on_run_end()
    assert screen.chat() == ("\n → Let me look at the file ✻ [read_file]\n"
                             " → Now I'll fix it and run the tests ✻ [edit_file, exec_command ×2]\n"
                             "\nAgent:\nDone.\n\nThe **tax** is rounded.\n")
    d = screen.details()
    assert "Executing 1 tool call" in d and "→ read_file(path='a.py')" in d and "result text" in d
    assert "207 tokens" in d and "summary ready" in d and "The user wants a fix" in d and "✻ [" not in d
    assert screen.real.getvalue() == screen.chat()          # the terminal shows the chat only


def test_a_failure_is_marked_and_words_are_made_up_when_there_are_none(screen):
    screen.on()
    step(screen, calls=READ * 2, errors=(1,))
    assert screen.chat() == "\n → Reading a.py ✻ [read_file, read_file ✗]\n"


def test_a_command_that_ends_with_an_exit_code_is_marked(screen):
    screen.on()
    for result in ("[session: default] exit=1\nno", "[session: default] exit=0\nfine"):
        screen.cb.on_reply("", [("exec_command", {})])
        screen.cb.on_tool_result("exec_command", {}, result, False)
    assert screen.chat() == "\n → Running a command ✻ [exec_command ✗]\n → Running a command ✻ [exec_command]\n"


def test_warnings_and_errors_show_in_both_after_the_step_in_progress(screen):
    screen.on()
    step(screen, "Let me read it.", calls=READ, run=False)
    assert screen.cb.stream_partial == "\n → Let me read it ✻ [read_file]" and not screen.chat().strip()
    screen.cb.on_notice("warn", "[Lost the model server]")
    screen.cb.on_error("broken")
    screen.cb.on_cancelled("x")
    for text in (screen.chat(), screen.details()):
        assert "Lost the model server" in text and "broken" in text and "[cancelled — x]" in text
    assert screen.chat().startswith("\n → Let me read it ✻ [read_file]\n")
    assert screen.cb.stream_partial == ""


def test_an_answer_to_the_user_is_a_message_even_with_a_tool_call(screen):
    screen.on()
    step(screen, text="Yes, tests next.", calls=READ)                   # nobody asked: a step
    screen.cb.on_user_heard()
    step(screen, "Let me go on.", calls=READ)                           # no words yet: still owed
    step(screen, text="Let me finish this file first.", calls=READ)     # says what it does: a step
    step(screen, "Let me go on.", text="Yes, I got your note. Continuing the port.", calls=READ)
    step(screen, text="Two files left.", calls=READ)                    # answered: a step again
    assert screen.chat() == ("\n → Yes, tests next ✻ [read_file]\n → Let me go on ✻ [read_file]\n"
                             " → Let me finish this file first ✻ [read_file]\n"
                             "\nAgent:\nYes, I got your note. Continuing the port.\n"
                             "\n → Let me go on ✻ [read_file]\n → Two files left ✻ [read_file]\n")


def test_a_line_typed_while_it_works_is_heard_when_it_is_delivered(monkeypatch):
    import agent
    said = []
    monkeypatch.setattr(agent, "_emit", lambda event, *a: said.append(event))
    for items, heard in (([("user", "hi")], ["on_user_heard"]), ([("event", "job done")], [])):
        said.clear()
        monkeypatch.setattr(agent.monitor_bus, "drain_items", lambda: items)
        assert agent._drain_monitor_injections([]) and said == heard


def test_a_line_typed_mid_task_asks_for_an_answer_and_an_event_does_not(monkeypatch):
    import agent

    def body(*items):
        history = []
        monkeypatch.setattr(agent.monitor_bus, "drain_items", lambda: list(items))
        agent._drain_monitor_injections(history, framing=agent._BTW_FRAMING)
        return history[0]["content"]
    assert body(("user", "how far?")) == agent._TYPED_FRAMING + "\n\nhow far?"
    assert body(("event", "job done")) == agent._BTW_FRAMING + "\n\njob done"
    both = body(("user", "how far?"), ("event", "job done"))
    assert both == f"{agent._BTW_FRAMING}\n\njob done\n\n{agent._TYPED_FRAMING}\n\nhow far?"
    assert C.replay([{"role": "user", "content": both}]).split() == ["You:", "how", "far?"]


def test_a_message_that_waits_is_shown_until_it_is_read(screen):
    screen.on()
    import live_input

    def prompt():
        with mock.patch.object(tui._spinner, "get_active", return_value=("-> exec_command (x)", time.monotonic())):
            return "".join(t for _s, t in screen.session._prompt_message())
    lines = iter(["hello", "/tools", "more", "exit"])
    bus = mock.Mock()
    screen.session.prompt_line = lambda: next(lines)
    live = live_input.LiveInput(screen.session, bus, mock.Mock(), patch_stdout=mock.MagicMock())
    assert "reads" not in prompt()
    live.busy = True
    live.run()
    assert "the agent reads your 2 messages after this step\nYou: " in prompt()
    screen.cb.on_user_heard()
    assert "reads" not in prompt()
    screen.session.waiting = 1
    assert "reads your message after" in prompt()
    screen.cb.on_run_end()
    assert screen.session.waiting == 0
    lines, live.busy = iter(["idle", "exit"]), False        # read at once: nothing to say
    live.run()
    assert screen.session.waiting == 0


def test_a_run_that_stops_leaves_no_step_behind(screen):
    screen.on()
    step(screen, "Let me read it.", calls=READ, run=False)
    screen.cb.on_run_end()
    assert "[read_file]" in screen.chat() and screen.cb.stream_partial == ""


def test_a_short_text_waits_and_a_long_one_is_a_message_at_once(screen):
    screen.on()
    screen.cb.on_stream_chunk("Let me see")
    assert screen.cb.stream_partial == "\nLet me see" and not screen.chat().strip()
    screen.cb.on_stream_chunk(" what is here.\nThere are\nthr")
    assert screen.chat() == "\nAgent:\nLet me see what is here.\nThere are\n" and screen.cb.stream_partial == "thr"
    screen.cb.on_assistant_text("x")
    screen.cb.on_reply("x", READ)
    assert screen.chat().endswith("There are\nthr\n")
    screen.cb.on_tool_result("read_file", {}, "ok", False)
    assert screen.chat().endswith("thr\n\n → Reading a.py ✻ [read_file]\n")


def test_a_tool_that_streams_and_a_think_block_are_not_the_reply(screen):
    screen.on()
    step(screen, "Let me think.", calls=[("think", {})], run=False)
    screen.cb.on_stream_chunk("deep thoughts\nmore\nand more\n")
    screen.cb.on_tool_result("think", {}, "ok", False)
    for chunk in ("\n[Reasoning]\n", "Let me go on.", "\n[/Reasoning]\n", "Done."):
        screen.cb.on_stream_chunk(chunk)
    screen.cb.on_assistant_text("Done.")
    screen.cb.on_reply("Done.", [])
    assert screen.chat() == "\n → Let me think ✻ [think]\n\nAgent:\nDone.\n"
    assert "deep thoughts" in screen.details() and "Let me go on." in screen.details()


def test_a_reply_that_did_not_stream(screen):
    screen.on()
    screen.cb.on_reply("All good.", [])
    assert screen.chat() == "\nAgent:\nAll good.\n"


def test_command_output_and_typed_lines_are_in_both(screen):
    screen.on()
    print("Commands: …")
    screen.cb._print("a table")
    screen.rec.record("\nYou: hi\n")
    assert screen.chat() == screen.details() and "a table" in screen.chat() and "You: hi" in screen.chat()


def test_switching_shows_the_whole_session_in_the_other_view(screen):
    screen.on()
    step(screen, "Let me look.", calls=READ)
    screen.session.switch_view(wait=True)
    assert screen.session.view() == "details"
    shown = screen.real.getvalue().split("\x1b[3J")[-1]
    assert shown == screen.details() and "result text" in shown
    step(screen, "Let me look again.", calls=READ)
    assert "Let me look again ✻" not in screen.real.getvalue() and "Let me look again ✻" in screen.chat()
    screen.session.switch_view("chat", wait=True)
    assert screen.real.getvalue().split("\x1b[3J")[-1] == screen.chat()
    screen.session.switch_view("chat", wait=True)               # already there
    assert screen.real.getvalue().count("\x1b[3J") == 2


def test_nothing_is_lost_or_doubled_while_switching(screen):
    screen.on()
    stop = threading.Event()

    def work():
        i = 0
        while not stop.is_set():
            print(f"line {i}")
            i += 1
            time.sleep(0.0005)
    t = threading.Thread(target=work)
    t.start()
    for _ in range(6):
        time.sleep(0.02)
        screen.session.switch_view(wait=True)
    stop.set()
    t.join()
    lines = screen.real.getvalue().split("\x1b[3J")[-1].split()[1::2]
    assert lines == [str(i) for i in range(len(lines))] and len(lines) > 50


def test_the_toolbar_names_the_other_view_and_the_model_by_its_file(screen, monkeypatch):
    screen.on()
    from prompt_toolkit.formatted_text import to_formatted_text
    monkeypatch.setattr(os, "get_terminal_size", lambda *a: os.terminal_size((160, 24)))

    def bar():
        return "".join(x[1] for x in to_formatted_text(screen.session._toolbar()))
    assert "F5 details" in bar() and " qwen.gguf " in bar() and "/models" not in bar()
    screen.session.switch_view(wait=True)
    assert "F5 chat" in bar()


def test_a_narrow_toolbar_keeps_the_view_key_and_one_row(screen, monkeypatch):
    screen.on()
    from prompt_toolkit.formatted_text import to_formatted_text
    screen.session.config["llm"]["model"] = "/m/Qwen4-35B-A3B-Uncensored-HauhauCS-Aggressive-Q6_K_P.gguf"
    monkeypatch.chdir("/")
    for width in (70, 80, 100, 130, 180):
        monkeypatch.setattr(os, "get_terminal_size", lambda *a: os.terminal_size((width, 24)))
        first = "".join(x[1] for x in to_formatted_text(screen.session._toolbar())).split("\n")[0]
        assert "F5 details" in first and len(first) <= width, (width, first)
    assert "F4 last message" in first and "…" not in first


def test_boot_lines_take_one_row_each(screen, monkeypatch):
    screen.on()
    monkeypatch.setenv("COLUMNS", "60")
    screen.cb.on_boot_progress("checking main backend — llamacpp " + "/long/path" * 20)
    assert len(screen.details().strip("\n")) < 60


def test_view_and_verbose(screen):
    screen.on()
    ctx = SimpleNamespace(cb=screen.cb, log=mock.Mock())
    screen.cb.verbose = False

    def until(view):
        end = time.time() + 5
        while screen.session.view() != view and time.time() < end:
            time.sleep(0.01)
        assert screen.session.view() == view
    commands.handle_command("/view", ctx)
    until("details")
    commands.handle_command("/view chat", ctx)
    until("chat")
    commands.handle_command("/verbose", ctx)
    until("details")
    commands.handle_command("/view sideways", ctx)
    assert "usage: /view" in screen.details() and commands.timing("/view") == "now"


def test_a_resumed_session_starts_with_its_last_messages(screen):
    screen.on()
    history = [{"role": "user", "content": "fix it\n[SYSTEM CONTEXT: x]"},
               {"role": "assistant", "content": None, "tool_calls": [{"function": {"name": "read_file", "arguments": "{}"}}]},
               {"role": "tool", "content": "out"}, {"role": "user", "content": "[note] engine"},
               {"role": "assistant", "content": "Fixed."}]
    screen.cb.seed(history)
    assert screen.chat() == "\nYou: fix it\n\n → Reading a file ✻ [read_file]\n\nAgent:\nFixed.\n\n"
    assert screen.real.getvalue() == ""                         # already on the terminal, above


def test_the_banner_is_short_and_says_what_is_wrong(screen):
    screen.on()
    info = {"version": "1", "sha": "abc", "api_ok": True, "model": "/m/qwen.gguf", "summary_enabled": True, "summary_ok": False,
            "summary_detail": "timeout", "advisor_enabled": True, "advisor_ok": True, "main_kind": "llamacpp"}
    screen.cb.on_session_start(info)
    chat = screen.chat()
    assert "● qwen.gguf" in chat and "/m/" not in chat and "summary model does not answer (timeout)" in chat
    assert "advisor" not in chat and "F5" in chat and "/m/qwen.gguf" in screen.details()


def test_without_two_views_nothing_changes(monkeypatch, capsys):
    monkeypatch.setattr(theme, "_no_color", lambda: True)
    session = tui.TuiSession(history=[], summary_state={}, config={}, ctx_size=1000, cb=mock.Mock(verbose=False),
                             estimate_tokens=lambda m: 1)
    cb = tui.TuiCallbacks(session)
    assert cb.chat is None and session.view() is None
    cb.on_reply("x", [])
    cb.on_tool_batch_start(1)
    cb.on_run_end()
    cb.seed([{"role": "user", "content": "x"}])
    assert "Executing 1 tool call" in capsys.readouterr().out


# ── wrapping ──────────────────────────────────────────────────────────────────

def test_wrapped_lines_keep_their_colours_and_line_up():
    red, off = "\x1b[31m", "\x1b[0m"
    assert paint.wrap_line(f"- one {red}two three{off} four", 11) == f"- one {red}two{off}\n  {red}three{off}\n  four"
    assert paint.wrap_line(f"{red}short{off}", 40) == f"{red}short{off}"
    assert C.wrapped("\x1b[2Aup " * 30, 20) == "\x1b[2Aup " * 30        # it moves the cursor
    long = " → " + "word " * 30
    rows = C.wrapped(long, 24).split("\n")
    assert all(len(r) < 24 for r in rows) and all(r.startswith("   word") for r in rows[1:])
    assert " ".join(C.wrapped(long, 24).split()) == long.strip()


def test_a_cancelled_tool_stops_its_spinner(monkeypatch):
    import agent
    status = mock.Mock()
    monkeypatch.setattr(agent, "StreamStatus", lambda emit=None: status)
    monkeypatch.setattr(theme, "_no_color", lambda: False)
    run = mock.Mock(func_name="exec_command", func_args={"command": "sleep 9"}, raw_args="{}", tool_id="1", _call_idx_counter=0)
    run._dedup_hit.return_value = False
    run._circling_refused.return_value = False
    run._gate_and_execute.side_effect = agent.CancelledError()
    with pytest.raises(agent.CancelledError):
        agent._Run._dispatch_parsed_call(run)
    status.finish.assert_called_once()


def test_step_colours(monkeypatch):
    monkeypatch.setattr(theme, "_no_color", lambda: False)
    line = C.ChatView()._step_line({"text": "Go", "tools": [["a", "ok"], ["b", "error"], ["c", "exit"], ["d", None]]})
    for colour, text in ((paint.ICE, "→"), (paint.ICE, "✻"), (paint.ICE, "["), (paint.ICE, "]"), (theme.GOOD, "a"),
                         (theme.ERR, "b"), (theme.WARN, "c"), (paint.SLATE, "d")):
        assert theme.c(colour, text) in line
