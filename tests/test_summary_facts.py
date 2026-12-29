"""The summary keeps what was learned, and what the user said, word for word."""
import logging
import types

import pytest

import summarize as S

LOG = logging.getLogger("test")
FACT = "type Frame struct { Len uint32; Body []byte }"


@pytest.fixture
def same_server(monkeypatch):
    b = types.SimpleNamespace(kind="llamacpp", base_url="http://x")
    monkeypatch.setitem(S.DEPS, "summary_backend", lambda: b)
    monkeypatch.setitem(S.DEPS, "main_backend", lambda: b)
    monkeypatch.setitem(S.DEPS, "config", lambda: {"context": {"ctx_size": 27852}})
    return b


def tool(text):
    return {"role": "tool", "name": "exec_command", "content": text}


def typed(text):
    return {"role": "user", "content": "[framing] " + text, "_typed": text}


def test_the_summarizer_sees_the_middle_of_a_file(same_server):
    assert FACT in S.format_for_summary([tool("x\n" * 1000 + FACT + "\ny" * 1000), tool("short")])


def test_many_results_share_the_room(same_server):
    out = S.format_for_summary([tool("x" * 20000)] * 10 + [tool("a short one, whole")])
    assert 20000 < len(out) < 27000 and "a short one, whole" in out


@pytest.mark.parametrize("change", [
    lambda mp: mp.setitem(S.DEPS, "main_backend", lambda: types.SimpleNamespace(kind="bedrock")),
    lambda mp: mp.setitem(S.DEPS, "config", lambda: {"context": {"summary_input_chars": 0}})])
def test_a_small_summary_model_gets_what_it_got(same_server, monkeypatch, change):
    change(monkeypatch)
    assert len(S.format_for_summary([tool("x" * 9000)])) < 600


def test_the_detected_context_wins(same_server, monkeypatch):
    monkeypatch.setitem(S.DEPS, "n_ctx", lambda: 4096)
    assert S._input_chars() == 3686


def test_the_prompt_asks_for_facts_with_room_for_them(monkeypatch):
    monkeypatch.setattr(S, "SUMMARY_MAX_CHARS", 3000)
    monkeypatch.setattr(S, "SUMMARY_FACTS_CHARS", 3000)
    p = S.build_summary_prompt("", [typed("hi")])
    assert "at most 4800 characters" in p and p.index("STATE:") < p.index("FACTS:") < p.index("DONE:")


def test_finished_work_goes_before_facts_and_the_last_facts_first():
    text = ("GOAL: g\nNEXT: n\nSTATE: s\nFACTS:\n" + "\n".join(f"- fact {i} " + "f" * 40 for i in range(20))
            + "\nDONE:\n" + "\n".join(f"- done {i} " + "d" * 40 for i in range(20)) + "\nFAILED:\n- no")
    some = S.fit_summary(text, 1500)
    assert "- fact 19 " in some and "- done 0 " in some and "- done 19 " not in some
    few = S.fit_summary(text, 700)
    assert len(few) <= 700 and "- fact 0 " in few and "- fact 19 " not in few and few.endswith("FAILED:\n- no")


def summarized(monkeypatch, old, messages, reply="GOAL: g\nNEXT: n"):
    monkeypatch.setattr(S, "generate_summary", lambda *a: reply)
    state = {"text": old, "up_to": 0}
    assert S.maybe_resummarize(messages, state, len(messages), LOG, force=True)
    return state["text"]


def test_what_the_user_said_survives_every_summary(monkeypatch):
    line = "write what you have, you'll never get it all in context"
    text = summarized(monkeypatch, "", [typed(line)])
    for _ in range(3):
        text = summarized(monkeypatch, text, [tool("x")])
    assert S.split_said(text) == ("GOAL: g\nNEXT: n", [line])


def test_the_newest_five_once_each_and_not_endless(monkeypatch):
    text = summarized(monkeypatch, "", [typed(f"line {i}") for i in range(7)] + [typed("line 3"), typed("a\n\nb " + "z" * 900)])
    said = S.split_said(text)[1]
    assert said[:4] == ["line 4", "line 5", "line 6", "line 3"] and len(said) == 5
    assert said[4].startswith("a b zz") and len(said[4]) <= 501


def test_what_the_harness_put_in_is_not_the_user(monkeypatch):
    assert S.split_said(summarized(monkeypatch, "", [{"role": "user", "content": "[SYSTEM NOTICE]"}]))[1] == []


def test_the_model_sees_the_lines_but_not_as_summary_text():
    p = S.build_summary_prompt(S.join_said("GOAL: g", ["do x"]), [typed("do y")])
    assert "1. (earlier) do x\n2. (NEW) do y\n" in p and S._SAID not in p


def test_cutting_a_summary_leaves_the_users_lines(monkeypatch):
    monkeypatch.setattr(S, "SUMMARY_MAX_CHARS", 300)
    long = S.join_said("GOAL: g\nNEXT: n\nDONE:\n" + "\n".join(f"- step {i}" for i in range(400)), ["do x"])
    assert S.split_said(S.condense_summary(long, LOG))[1] == ["do x"]
    assert S.split_said(S.shrink_summary(long))[1] == ["do x"]


def test_the_background_summary_keeps_them_too(monkeypatch):
    monkeypatch.setattr(S, "request_summary", lambda *a, **k: "GOAL: g")
    a = S.AsyncSummarizer({"llm": {"model": "m"}}, LOG)
    assert a.kick(S.join_said("old", ["do x"]), [typed("do y")], 1)
    a._thread.join(5)
    assert S.split_said(a._pending_result) == ("GOAL: g", ["do x", "do y"])


def test_finished_orders_go_and_new_ones_stay(monkeypatch):
    old = S.join_said("GOAL: g", ["write main.go", "never push"])
    text = summarized(monkeypatch, old, [typed("now the home screen")], reply="GOAL: g\nNEXT: n\n**USER DONE:** 1, 3")
    assert S.split_said(text) == ("GOAL: g\nNEXT: n", ["never push", "now the home screen"]) and "USER DONE" not in text
    text = summarized(monkeypatch, text, [tool("x")], reply="GOAL: g\n- USER DONE: 1, 2, 9")
    assert S.split_said(text) == ("GOAL: g", ["never push"])       # a rule is not finished, whatever the model says


@pytest.mark.parametrize("reply", ["GOAL: g", "GOAL: g\nUSER DONE: none"])
def test_nothing_goes_unless_named(monkeypatch, reply):
    assert S.split_said(summarized(monkeypatch, S.join_said("old", ["do x"]), [tool("x")], reply)) == ("GOAL: g", ["do x"])


def test_a_failed_summary_keeps_every_line(monkeypatch):
    old = S.join_said("GOAL: g", ["do x"])
    assert summarized(monkeypatch, old, [tool("x")], reply=old) == old


def test_lines_under_the_older_heading_are_still_read():
    old = "GOAL: g\n\nWHAT THE USER SAID while this was going on, word for word, newest last. Whatever:\n> do x\n> do y"
    assert S.split_said(old) == ("GOAL: g", ["do x", "do y"])
