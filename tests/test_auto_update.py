"""The startup updater, on real git checkouts: it moves forward, and never loses a user's file."""
import os
import subprocess
import sys

import pytest

import agent
import auto_update as U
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
    monkeypatch.setitem(agent._config["preferences"], "auto_update", setting)
    monkeypatch.setenv("AGENTPY_RESTART_BY", by)
    monkeypatch.setattr(agent, "_AUTO_MODE", False)
    try:
        agent.main()
    except SystemExit:
        pass
    assert seen == expected and "AGENTPY_RESTART_BY" not in os.environ


def test_a_restart_says_who_asked(monkeypatch):
    monkeypatch.setenv("AGENTPY_RESTART_BY", "")
    monkeypatch.setitem(restart_state.STATE, "by", "tool")
    monkeypatch.setattr(restart_state.logging, "shutdown", lambda: None)
    monkeypatch.setattr(restart_state.os, "execv", lambda *a: None)
    restart_state.exec_restart()
    assert os.environ["AGENTPY_RESTART_BY"] == "tool"
