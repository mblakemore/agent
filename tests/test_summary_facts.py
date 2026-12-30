"""The summary keeps what was learned, and is checked against what the user said."""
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


HEAD = "GOAL: g\nNEXT: n"
ANSWER = "GOAL: g2\nNEXT: n2"


def summarized(monkeypatch, old, messages, answer=None, reply=HEAD, earlier=()):
    """One summary: the model writes ``reply``, the check answers ``answer`` (None: it fails)."""
    asked = []

    def request(prompt, **k):
        asked.append(prompt)
        if answer is None:
            raise ValueError("down")
        return answer
    monkeypatch.setattr(S, "generate_summary", lambda *a: reply)
    monkeypatch.setattr(S, "summary_request", request)
    history = list(earlier) + messages
    state = {"text": old, "up_to": len(earlier), "asked": asked}
    assert S.maybe_resummarize(history, state, len(history), LOG, force=True)
    return state["text"], asked


def lines(monkeypatch, old, messages, answer=None, **k):
    return S.split_said(summarized(monkeypatch, old, messages, answer, **k)[0])[1]


def test_a_new_request_becomes_the_goal_whatever_the_summary_kept(monkeypatch):
    old = S.join_said("GOAL: per-key colours", ["control each key"])
    text, asked = summarized(monkeypatch, old, [typed("yeah blue. make the ROG key cycle colours")],
                             "OPEN W1\nM1 REQUEST: make the ROG key cycle colours\n**GOAL:** per-key colours\nNEXT: find the key's code",
                             reply="## Summary\n**GOAL:** per-key colours\n\n**NEXT:** try\nagain\n**STATE:** blue works")
    body, said = S.split_said(text)
    assert body == ("## Summary\n**GOAL:** make the ROG key cycle colours\n\n**NEXT:** find the key's code\n\n**STATE:** blue works")
    assert said == ["make the ROG key cycle colours", "control each key"] and len(asked) == 1


def test_a_request_leaves_only_when_named_closed(monkeypatch):
    old = S.join_said("x", ["b", "a"])
    assert lines(monkeypatch, old, [tool("x")], ANSWER) == ["b", "a"]                       # not accounted for: stays
    assert lines(monkeypatch, old, [tool("x")], "W1 CLOSED: b.py passes\nW9 CLOSED: x\n" + ANSWER) == ["a"]
    assert lines(monkeypatch, old, [tool("x")], "W1 OPEN: still open, same failure\n" + ANSWER) == ["b", "a"]    # its own words


def test_with_nothing_open_the_check_words_the_goal(monkeypatch):
    text, _ = summarized(monkeypatch, S.join_said("x", ["a"]), [tool("x")], "W1 CLOSED: done\n" + ANSWER)
    assert text.split() == "**GOAL:** g2 **NEXT:** n2".split()


def test_a_rule_is_never_closed_and_never_the_goal(monkeypatch):
    text, _ = summarized(monkeypatch, S.join_said("x", ["b"]), [typed("Fix c. Never push it! ok?")], "W1 CLOSED: x\nM1 REQUEST: fix c, don't push\n" + ANSWER)
    assert S.split_said(text)[1] == ["fix c, don't push", S._RULE + "Never push it!"]
    text, _ = summarized(monkeypatch, text, [tool("x")], "W1 CLOSED: x\nW2 CLOSED: x\n" + ANSWER)
    assert S.split_said(text)[1] == [S._RULE + "Never push it!"] and "GOAL:** g2" in text


def test_only_the_users_own_words_count_as_told(monkeypatch):
    said = lines(monkeypatch, "", [typed("ok, it is BLUE now")], "TOLD: \"it is blue\"\nTOLD: logind grabs the keys\nM1 REQUEST: none\n" + ANSWER)
    assert said == [S._TOLD + "it is blue"]
    p = summarized(monkeypatch, S.join_said("x", ["a"] + said), [tool("x")], ANSWER)[1][0]
    assert "W1: a\n\n" in p and S._TOLD not in p                                                   # named anew each time


def test_no_request_is_found_where_the_user_wrote_nothing_new(monkeypatch):
    assert lines(monkeypatch, S.join_said("x", ["a"]), [tool("x")], "M1 REQUEST: b\n" + ANSWER) == ["a"]


def test_the_check_reads_the_real_messages(monkeypatch):
    _, asked = summarized(monkeypatch, "", [typed("new one")], ANSWER, earlier=[typed(f"line {i}.") for i in range(20)])
    assert "- (earlier) line 9.\n" in asked[0] and "line 8." not in asked[0] and asked[0].index("line 19.") < asked[0].index("M1 (NEW): new one")


@pytest.mark.parametrize("answer", [None, "", "I cannot say", "OPEN W1\nGOAL: only"])
def test_a_failed_check_drops_nothing(monkeypatch, answer):
    text, _ = summarized(monkeypatch, S.join_said("x", ["a", S._TOLD + "hm"]), [typed("b"), typed("c")], answer)
    assert S.split_said(text) == (HEAD, ["c", "b", "a"])


def test_no_check_when_off_when_there_is_no_user_or_no_new_summary(monkeypatch):
    assert summarized(monkeypatch, "", [{"role": "user", "content": "[SYSTEM NOTICE]"}], ANSWER) == (HEAD, [])
    old = S.join_said(HEAD, ["a"])
    assert summarized(monkeypatch, old, [typed("b")], ANSWER, reply=old) == (S.join_said(HEAD, ["b", "a"]), [])
    monkeypatch.setitem(S.DEPS, "config", lambda: {"context": {"summary_check": False}})
    assert summarized(monkeypatch, old, [typed("b")], ANSWER) == (S.join_said(HEAD, ["b", "a"]), [])


def test_the_list_stays_short(monkeypatch):
    said = lines(monkeypatch, S.join_said("x", [f"w{i}" for i in range(9)]), [typed("n " + "z" * 900)], "M1 REQUEST: " + "do it " * 200 + "\n" + ANSWER)
    assert len(said) == 5 and len(said[0]) <= 301
    assert len(lines(monkeypatch, "", [typed(f"line {i}") for i in range(9)])) == 5


def test_the_summarizer_is_told_what_the_user_wants():
    p = S.build_summary_prompt(S.join_said("GOAL: g", ["do x"]), [typed("do y")])
    assert "- (NEW) do y\n- (earlier) do x\n" in p and S._WANTS not in p


def test_cutting_a_summary_leaves_the_list(monkeypatch):
    monkeypatch.setattr(S, "SUMMARY_MAX_CHARS", 300)
    long = S.join_said("GOAL: g\nNEXT: n\nDONE:\n" + "\n".join(f"- step {i}" for i in range(400)), ["do x"])
    assert S.split_said(S.condense_summary(long, LOG))[1] == ["do x"]
    assert S.split_said(S.shrink_summary(long))[1] == ["do x"]


def test_the_background_summary_is_checked_too(monkeypatch):
    asked = []
    monkeypatch.setattr(S, "request_summary", lambda *a, **k: HEAD)
    monkeypatch.setattr(S, "summary_request", lambda p, **k: asked.append(p) or "M1 REQUEST: do y\n" + ANSWER)
    a = S.AsyncSummarizer({"llm": {"model": "m"}}, LOG)
    history = [typed("long ago"), typed("do y"), typed("not yet summarized")]
    assert a.kick(S.join_said("old", ["do x"]), history[1:2], 2, history=history)
    a._thread.join(5)
    assert S.split_said(a._pending_result)[1] == ["do y", "do x"]
    assert "(earlier) long ago" in asked[0] and "not yet summarized" not in asked[0]


def test_a_checkpoint_from_before_is_still_read():
    old = "GOAL: g\n\nWHAT THE USER SAID so far, word for word, newest last. Whatever:\n> do x\n> do y"
    assert S.split_said(old + "\n> never z") == ("GOAL: g", [S._RULE + "never z", "do y", "do x"])
