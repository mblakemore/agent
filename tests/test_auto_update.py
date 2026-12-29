"""The startup updater, on real git checkouts: it moves forward, and never loses a user's file."""
import os
import subprocess
import sys
import threading
import time

import pytest

import agent
import auto_update as U
import commands
import restart_state
from wizard_ui import PlainUI

LINES = [f"x{i} = {i}\n" for i in range(12)]


def git(where, *args):
    return subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """(upstream work tree, the user's clone); agent.py in it is a stub that starts."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)     # no identity, as on a new machine
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.delenv(U.MARK, raising=False)
    up, mine = tmp_path / "up", tmp_path / "mine"
    up.mkdir()
    git(up, "init", "-q", "-b", "main")
    (up / "agent.py").write_text("import mod\n")
    (up / "mod.py").write_text("".join(LINES))
    (up / "other.py").write_text("a = 1\n")
    (up / "requirements.txt").write_text("requests\n")
    (up / ".gitignore").write_text("local.txt\n__pycache__/\n")
    commit(up)
    subprocess.run(["git", "clone", "-q", str(up), str(mine)], check=True)
    monkeypatch.setattr(U, "ROOT", mine)
    return up, mine


def commit(up, **files):
    for name, text in files.items():
        (up / name.replace("__", ".")).write_text(text)
    git(up, "add", "-f", ".")
    git(up, "commit", "-qm", "c")


def edit(n, text):
    return "".join(text if i == n else line for i, line in enumerate(LINES))


def go(answer="", ask=True):
    said = []

    def read(_prompt):
        assert ask, "asked with no one there"
        return answer
    return U.run(ask=ask, ui=PlainUI(read, said.append), say=said.append), "\n".join(said)


def head(where):
    return git(where, "rev-parse", "HEAD")


def test_nothing_new_is_silent(repo):
    assert go() == (None, "")


def test_a_clean_checkout_moves_forward(repo):
    up, mine = repo
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    moved, said = go(ask=False)
    assert moved and "Restarting" in said
    assert head(mine) == head(up) and git(mine, "status", "--porcelain") == ""


def test_changes_the_update_does_not_touch_stay_without_a_question(repo):
    up, mine = repo
    (mine / "other.py").write_text("a = 'mine'\n")
    (mine / "notes.txt").write_text("mine")
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    moved, said = go(ask=False)
    assert moved and "other.py are untouched" in said
    assert (mine / "other.py").read_text() == "a = 'mine'\n" and (mine / "notes.txt").read_text() == "mine"


@pytest.mark.parametrize("answer,ask", [("", True), ("1", True), ("", False)])
def test_a_file_both_changed_is_skipped_by_default(repo, answer, ask):
    up, mine = repo
    (mine / "mod.py").write_text(edit(11, "x11 = 'mine'\n"))
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    before = head(mine)
    assert go(answer, ask)[0] is None
    assert head(mine) == before and (mine / "mod.py").read_text() == edit(11, "x11 = 'mine'\n")
    assert git(mine, "stash", "list") == ""


@pytest.mark.parametrize("staged", [False, True])
def test_keep_my_changes_merges_them_in(repo, staged):
    up, mine = repo
    (mine / "mod.py").write_text(edit(11, "x11 = 'mine'\n"))
    if staged:
        git(mine, "add", "mod.py")
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    assert go("2")[0]
    text = (mine / "mod.py").read_text()
    assert head(mine) == head(up) and "x0 = 'new'" in text and "x11 = 'mine'" in text
    assert "x11 = 'mine'" in git(mine, "show", "stash@{0}:mod.py")


def test_set_aside_takes_the_new_version_and_keeps_a_copy(repo):
    up, mine = repo
    (mine / "mod.py").write_text(edit(11, "x11 = 'mine'\n"))
    (mine / "other.py").write_text("a = 'mine'\n")
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    assert go("3")[0]
    assert (mine / "mod.py").read_text() == edit(0, "x0 = 'new'\n")
    assert (mine / "other.py").read_text() == "a = 'mine'\n"
    assert "x11 = 'mine'" in git(mine, "show", "stash@{0}:mod.py")


def test_a_conflict_offers_no_merge(repo):
    up, mine = repo
    (mine / "mod.py").write_text(edit(0, "x0 = 'mine'\n"))
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    moved, said = go("1")
    assert moved is None and "conflict" in said and "keep my changes" not in said
    assert go("2")[0]                                       # now "set aside"
    assert "x0 = 'mine'" in git(mine, "show", "stash@{0}:mod.py")


def test_a_deleted_file_is_a_conflict_and_comes_back_deleted_when_undone(repo):
    up, mine = repo
    (mine / "other.py").unlink()
    commit(up, other__py="a = 2\n", agent__py="raise SystemExit(1)\n")
    moved, said = go("2")
    assert moved is None and "did not start" in said and "back as it was" in said
    assert not (mine / "other.py").exists() and git(mine, "status", "--porcelain").split() == ["D", "other.py"]


@pytest.mark.parametrize("name", ["brought.txt", "local.txt"])      # untracked, and ignored
def test_an_untracked_file_in_the_way_stops_it(repo, name):
    up, mine = repo
    (mine / name).write_text("mine")
    commit(up, **{name.replace(".", "__"): "theirs"})
    before = head(mine)
    moved, said = go("2")
    assert moved is None and name in said
    assert head(mine) == before and (mine / name).read_text() == "mine"


def test_own_commits_stop_it(repo):
    up, mine = repo
    commit(mine, other__py="a = 'mine'\n")
    before = head(mine)
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    moved, said = go()
    assert moved is None and "1 of its own" in said and head(mine) == before


def test_a_version_that_does_not_start_is_undone(repo):
    up, mine = repo
    (mine / "mod.py").write_text(edit(11, "x11 = 'mine'\n"))
    (mine / "other.py").write_text("a = 'mine'\n")
    before = head(mine), git(mine, "diff")
    commit(up, mod__py=edit(0, "x0 = 'new'\n"), agent__py="import not_there\n")
    moved, said = go("2")
    assert moved is None and "did not start" in said
    assert (head(mine), git(mine, "diff")) == before


def test_new_packages_that_do_not_install_stop_it(repo, monkeypatch):
    up, mine = repo
    commit(up, requirements__txt="requests\nnew-thing\n")
    before = head(mine)
    monkeypatch.setattr(sys, "prefix", sys.base_prefix)
    moved, said = go()
    assert moved is None and "Python packages" in said and head(mine) == before


def test_no_remote_and_no_branch_do_not_stop_a_session(repo):
    up, mine = repo
    git(mine, "remote", "set-url", "origin", str(up / "gone"))
    assert "could not reach" in go()[1]
    git(mine, "checkout", "-q", "--detach")
    assert "not on a branch" in go()[1]


def test_ctrl_c_at_the_question_changes_nothing(repo):
    up, mine = repo
    (mine / "mod.py").write_text(edit(11, "x11 = 'mine'\n"))
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    before = head(mine)

    def stop(_):
        raise KeyboardInterrupt
    assert U.run(ui=PlainUI(stop, lambda s: None), say=lambda s: None) is None
    assert head(mine) == before


# ── the startup hook ──────────────────────────────────────────────────────────

def test_the_hook_re_executes_once_with_the_same_arguments(monkeypatch):
    calls = []
    monkeypatch.delenv(U.MARK, raising=False)
    monkeypatch.setattr(U, "run", lambda **k: "a..b")
    monkeypatch.setattr(U.os, "execv", lambda exe, argv: calls.append(argv))
    monkeypatch.setattr(sys, "argv", ["agent.py", "-c", "--rollback", "2"])
    U.at_startup(False)
    assert calls == []
    U.at_startup(True)
    assert calls == [[sys.executable, "agent.py", "-c", "--rollback", "2"]]
    U.at_startup(True)                  # the new process: no second check
    assert len(calls) == 1 and U.MARK not in os.environ


@pytest.mark.parametrize("argv,tty,setting,by,expected", [
    ([], True, True, "", [(True, True)]),
    ([], True, False, "", [(False, True)]),
    (["-c"], True, True, "tool", [(True, False)]),
    (["-c"], True, True, "command", [(True, True)]),
    (["-a", "hi"], True, True, "", []),
    (["-r", "1", "hi"], True, True, "", []),
    ([], False, True, "", []),
])
def test_main_checks_only_at_a_terminal(monkeypatch, argv, tty, setting, by, expected):
    seen = []
    monkeypatch.setattr(sys, "argv", ["agent.py", "--no-tui", *argv])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: tty, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty, raising=False)
    monkeypatch.setattr(agent, "run_agent_interactive", lambda **k: None)
    monkeypatch.setattr(U, "at_startup", lambda on, ask, say: seen.append((on, ask)))
    watched = []
    monkeypatch.setattr(U, "watch", watched.append)
    monkeypatch.setitem(agent._config["preferences"], "auto_update", setting)
    monkeypatch.setenv("AGENTPY_RESTART_BY", by)
    monkeypatch.setattr(agent, "_AUTO_MODE", False)
    try:
        agent.main()
    except SystemExit:
        pass
    assert seen == expected and "AGENTPY_RESTART_BY" not in os.environ
    assert watched == ([6] if expected and setting else [])


def test_a_restart_says_who_asked(monkeypatch):
    monkeypatch.setenv("AGENTPY_RESTART_BY", "")
    monkeypatch.setitem(restart_state.STATE, "by", "tool")
    monkeypatch.setattr(restart_state.logging, "shutdown", lambda: None)
    monkeypatch.setattr(restart_state.os, "execv", lambda *a: None)
    restart_state.exec_restart()
    assert os.environ["AGENTPY_RESTART_BY"] == "tool"


# ── in the background ─────────────────────────────────────────────────────────

@pytest.fixture
def bg(repo, monkeypatch):
    monkeypatch.setattr(U, "_notice", "")
    monkeypatch.setattr(U, "_failed", set())
    monkeypatch.setattr(U, "on_change", None)
    monkeypatch.setattr(U, "_paused", False)
    monkeypatch.setattr(U, "_hours", 6)
    monkeypatch.setattr(U, "_started", None)
    monkeypatch.setattr(U, "_thread", None)
    monkeypatch.setattr(U, "_stop", threading.Event())
    monkeypatch.setattr(U, "_wake", threading.Event())
    monkeypatch.setattr(U, "_load_the_rest", lambda: None)
    yield repo
    U.finish(lambda _text: None)
    if U._thread is not None:
        U._thread.join(10)


def test_a_due_look_pulls_and_says_so(bg):
    up, mine = bg
    started = head(mine)
    changes = []
    U.on_change = lambda: changes.append(U.notice())
    U.look(started, 6)
    assert U.notice() == ""
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    U.look(started, 6)                              # fetched a moment ago: not due
    assert head(mine) == started and U.notice() == ""
    U.look(started, 1e-9)
    assert head(mine) == head(up) and U.notice() == U.APPLIED
    U.look(started, 6)
    assert changes == [U.APPLIED]


def test_what_another_agent_pulled_is_noticed_without_a_fetch(bg):
    up, mine = bg
    started = head(mine)
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    git(mine, "pull", "-q")
    U.look(started, 0)
    assert U.notice() == U.APPLIED
    U.look(head(mine), 0)                           # an agent started since runs the new code
    assert U.notice() == ""


def test_a_docs_only_update_says_nothing(bg):
    up, mine = bg
    started = head(mine)
    commit(up, README__md="new")
    U.look(started, 1e-9)
    assert head(mine) == head(up) and U.notice() == ""


@pytest.mark.parametrize("change", [{"mod__py": edit(0, "x0 = 'new'\n")}, {"requirements__txt": "requests\nmore\n"}])
def test_an_update_that_needs_the_user_waits_for_the_restart(bg, change):
    up, mine = bg
    started = head(mine)
    (mine / "mod.py").write_text(edit(11, "x11 = 'mine'\n"))
    commit(up, **change)
    U.look(started, 1e-9)
    assert U.notice() == U.WAITING and head(mine) == started
    assert (mine / "mod.py").read_text() == edit(11, "x11 = 'mine'\n")
    U.look(started, 6)
    assert U.notice() == U.WAITING                  # and it stays until something changes


def test_a_version_that_does_not_start_is_tried_once(bg, monkeypatch):
    up, mine = bg
    started = head(mine)
    commit(up, agent__py="import not_there\n")
    tries, real = [], U._starts
    monkeypatch.setattr(U, "_starts", lambda: tries.append(1) or real())
    U.look(started, 1e-9)
    U.look(started, 1e-9)
    assert len(tries) == 1 and head(mine) == started and U.notice() == ""


def test_a_look_during_another_agents_update_changes_nothing(bg):
    fcntl = pytest.importorskip("fcntl")
    up, mine = bg
    started = head(mine)
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    git(mine, "pull", "-q")
    with open(mine / ".git" / "agent-update.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        U.look(started, 0)
        assert U.notice() == ""
    U.look(started, 0)
    assert U.notice() == U.APPLIED


def test_the_thread_looks_and_an_exit_waits_only_for_a_move(bg, monkeypatch):
    _up, mine = bg
    looked, said = threading.Event(), []
    monkeypatch.setattr(U, "LOOK_S", 0.01)

    def slow(started, hours):
        assert started == head(mine) and hours == 6
        U._applying.set()
        looked.set()
        time.sleep(0.2)
        U._applying.clear()
    monkeypatch.setattr(U, "look", slow)
    U.began()
    U.watch(6)
    assert looked.wait(10)
    U._thread.join(0)
    U.finish(said.append)
    U._thread.join(10)
    assert not U._thread.is_alive() and not U._applying.is_set() and len(said) <= 1


# ── /autoupdates ──────────────────────────────────────────────────────────────

def command(line, prefs):
    """Type it; what it said, as (level, text)."""
    from types import SimpleNamespace
    from unittest import mock
    ctx = SimpleNamespace(cb=mock.MagicMock(), log=mock.MagicMock(), config={"preferences": prefs},
                          set_auto_update=lambda v, key="auto_update": prefs.update({key: v}))
    assert commands.handle_command(line, ctx)
    return ctx.cb.on_notice.call_args.args


def until(what):
    end = time.time() + 10
    while not what() and time.time() < end:
        time.sleep(0.01)
    assert what()


def test_the_command_switches_and_sets(bg):
    prefs = {}
    level, text = command("/autoupdates", prefs)
    assert prefs["auto_update"] is True and level == "success" and "every 6 hours" in text
    command("/autoupdates", prefs)
    assert prefs["auto_update"] is False
    command("/autoupdates off", prefs)
    assert prefs["auto_update"] is False
    assert command("/autoupdates maybe", prefs)[0] == "warn" and prefs["auto_update"] is False
    assert U._thread is None                        # piped input: nothing runs in the background


def test_on_needs_a_git_checkout(bg, monkeypatch):
    monkeypatch.setattr(U, "available", lambda: False)
    prefs = {}
    assert command("/autoupdates on", prefs)[0] == "warn" and prefs == {}


def test_on_looks_at_once_and_off_stops(bg, monkeypatch):
    up, mine = bg
    U.began()
    prefs = {"auto_update_hours": 1e-9}
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    command("/autoupdates on", prefs)
    until(lambda: U.notice() == U.APPLIED)
    assert head(mine) == head(up)
    command("/autoupdates off", prefs)
    assert U.notice() == U.APPLIED                  # still true: the code on disk is newer
    looks = []
    monkeypatch.setattr(U, "look", lambda *a: looks.append(a))
    U._wake.set()
    until(lambda: not U._wake.is_set())
    time.sleep(0.05)
    assert looks == []
    command("/autoupdates on", prefs)               # the same thread takes it up again
    until(lambda: looks)


def test_on_notices_a_pull_from_earlier_in_the_session(bg, monkeypatch):
    up, mine = bg
    loaded = []
    monkeypatch.setattr(U, "_load_the_rest", lambda: loaded.append(1))
    U.began()
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    git(mine, "pull", "-q")
    command("/autoupdates on", {})
    until(lambda: U.notice() == U.APPLIED)
    assert loaded == []                             # they would be the new version's


def test_off_takes_back_an_update_that_waits_for_a_restart(bg, monkeypatch):
    up, mine = bg
    monkeypatch.setattr(U, "_notice", U.WAITING)
    command("/autoupdates off", {"auto_update": True})
    assert U.notice() == ""
    started = head(mine)
    commit(up, mod__py=edit(0, "x0 = 'new'\n"))
    U.look(started, 1e-9)                           # a look that was already under way
    assert head(mine) == started and U.notice() == ""


def test_the_setting_is_kept(tmp_path, monkeypatch):
    import json
    import agent_config
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agent, "_config", {"preferences": {"verbose": True}})
    (tmp_path / ".agent").mkdir()
    (tmp_path / ".agent" / "config.json").write_text('{"preferences": {"verbose": true}}')
    agent_config.set_auto_update(True)
    assert json.loads((tmp_path / ".agent" / "config.json").read_text())["preferences"] == {
        "verbose": True, "auto_update": True}
    assert agent._config["preferences"]["auto_update"] is True


def test_every_late_module_is_loaded_before_an_update(monkeypatch):
    code = ("import sys, agent, auto_update as U; U._load_the_rest(); "
            "print([f.stem for f in U.ROOT.glob('*.py') if f.stem not in sys.modules])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert out.stdout.strip().splitlines()[-1] == "[]", out.stderr[-500:]


@pytest.mark.parametrize("columns", [160, 60])
def test_the_footer_shows_it(monkeypatch, columns):
    from unittest import mock
    pytest.importorskip("prompt_toolkit")
    import tui
    from prompt_toolkit.formatted_text import to_formatted_text
    monkeypatch.setattr(U, "_notice", U.APPLIED)
    monkeypatch.setattr(tui, "_shorten_cwd", lambda p: "/long" * 9 + "/echo")
    monkeypatch.setattr(os, "get_terminal_size", lambda *a: os.terminal_size((columns, 24)))
    s = tui.TuiSession(history=[], summary_state={"text": "", "up_to": 0}, config={}, ctx_size=1000,
                       cb=mock.Mock(verbose=False), estimate_tokens=lambda m: 1)
    line = "".join(t[1] for t in to_formatted_text(s._toolbar())).split("\n")[1]
    assert "/echo | Updates applied, use /restart " in line and len(line) <= max(columns, 160)
    assert ("enter submit" in line) == (columns == 160)
    if columns == 60:
        assert len(line.rstrip()) <= 60


# ── the interval, and the restart that needs no one ───────────────────────────

@pytest.mark.parametrize("text,hours", [("30m", 0.5), ("6h", 6), ("1d", 24), ("2", 2), ("90 min", 1.5), ("0", 0),
                                        ("1m", U.MIN_HOURS), ("soon", None), ("", None), ("-1", None), ("5x", None)])
def test_intervals(text, hours):
    got = U.parse_interval(text)
    assert got == (hours if hours is None else pytest.approx(hours, abs=1e-3))


@pytest.mark.parametrize("text", ["5m", "20m", "30m", "1h", "6h"])
def test_an_interval_is_shown_as_it_was_typed(text):
    assert U.interval_text(U.parse_interval(text), short=True) == text


def test_the_command_sets_the_interval_and_the_restart(bg):
    prefs = {"auto_update": True}
    assert "every 30 minutes" in command("/autoupdates every 30m", prefs)[1]
    assert prefs["auto_update_hours"] == 0.5 and U._hours == 0.5
    assert "restarts by itself" in command("/autoupdates restart on", prefs)[1]
    assert prefs == {"auto_update": True, "auto_update_hours": 0.5, "auto_update_restart": True}
    command("/autoupdates restart off", prefs)
    assert prefs["auto_update_restart"] is False
    for bad in ("every", "every soon", "restart", "restart maybe", "on off"):
        assert command("/autoupdates " + bad, prefs)[0] == "warn"
    off = {}
    assert "once they are on" in command("/autoupdates every 1h", off)[1]
    assert off == {"auto_update_hours": 1} and "auto_update" not in off


@pytest.fixture
def ready(monkeypatch):
    """A new version is in and everything allows the restart."""
    state = dict(agent._RESTART)
    agent._RESTART.update(requested=False, by="", recent=[], cut=False)
    monkeypatch.setattr(U, "_notice", U.APPLIED)
    monkeypatch.setitem(sys.modules, "auto_update", U)
    prefs = {**agent._config["preferences"], "auto_update": True, "auto_update_restart": True}
    monkeypatch.setattr(agent, "_config", {**agent._config, "preferences": prefs})
    monkeypatch.setattr(agent, "_live_background_work", lambda: [])
    monkeypatch.setattr(agent, "_UNSENT", {"text": lambda: " "})
    yield monkeypatch
    agent._RESTART.clear()
    agent._RESTART.update(state)


@pytest.mark.parametrize("cut", [True, False])
def test_a_new_version_restarts_the_session(ready, cut):
    assert agent._restart_for_update(cut)
    assert agent._RESTART["requested"] and agent._RESTART["by"] == "update" and agent._RESTART["cut"] is cut


@pytest.mark.parametrize("why", ["off", "updates off", "waits for the user", "nothing new", "background", "typing", "loop"])
def test_what_holds_the_restart_back(ready, why):
    prefs = agent._config["preferences"]
    if why == "off":
        prefs["auto_update_restart"] = False
    elif why == "updates off":
        prefs["auto_update"] = False
    elif why in ("waits for the user", "nothing new"):
        ready.setattr(U, "_notice", U.WAITING if "user" in why else "")
    elif why == "background":
        ready.setattr(agent, "_live_background_work", lambda: [("s1", "make")])
    elif why == "typing":
        ready.setattr(agent, "_UNSENT", {"text": lambda: "half a li"})
    else:
        agent._RESTART["recent"] = [time.time()] * 3
    assert not agent._restart_for_update(True) and not agent._RESTART["requested"]


def test_a_run_restarts_between_two_turns(ready, agent_loop_mocks):
    call = {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "t", "type": "function",
                                                   "function": {"name": "exec_command", "arguments": '{"command": "ls"}'}}]}}]}
    agent_loop_mocks.stub_tool("exec_command", "listed")
    agent_loop_mocks.script([call])
    h = [{"role": "user", "content": "go"}]
    assert agent.run_agent_single(h, {"text": "", "up_to": 0}, [], __import__("logging").getLogger("t")) == "restart"
    assert h[-1]["content"].startswith("listed") and agent._RESTART["cut"]


def test_the_resumed_model_is_told_it_was_an_update():
    import system_prompt
    assert "an automatic update" in system_prompt.restart_line({"by": "update", "cut": True})
