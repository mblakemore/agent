"""sudo in the agent's commands: no command can read the terminal, and the password is asked
for in the agent's own prompt, which says what it is for. A stand-in `sudo` runs the askpass
helper as the real one does with -A."""
import os
import sys
import threading
import time
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sudo_prompt  # noqa: E402
from tools import exec_command  # noqa: E402

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX only")

REAL_CHECK = sudo_prompt._asking_sudo
SUDO = '''#!/bin/sh
if [ "$1" != -A ]; then echo "plain: $*"; exit; fi
shift
pw=$("$SUDO_ASKPASS" "[sudo] password for me: ") || { echo "sudo: no password was provided"; exit 1; }
[ "$pw" = secret ] && echo "ran: $*" || echo "wrong"
'''


@pytest.fixture
def broker(tmp_path, monkeypatch):
    stub = tmp_path / "sudo"
    stub.write_text(SUDO)
    stub.chmod(0o755)
    b = sudo_prompt.Broker()
    b.enabled = True
    b.asked = []

    def read(text, field, gone):
        b.asked.append((text, field))
        return "secret"
    b.read = read
    monkeypatch.setattr(sudo_prompt, "BROKER", b)
    monkeypatch.setattr(sudo_prompt.shutil, "which", lambda name: str(stub))
    monkeypatch.setattr(sudo_prompt, "_asking_sudo", lambda pid: (1, ["sudo", "-A", "apt", "install x"]))
    return b


def test_the_password_reaches_sudo_and_nothing_else(broker):
    out = exec_command.fn("echo hi; sudo apt")
    assert "ran: apt" in out and "secret" not in out
    text, field = broker.asked[0]
    assert "sudo call: sudo apt 'install x'" in text      # what sudo said it runs, without our -A
    assert "part of:   echo hi; sudo apt" in text
    assert field == "[sudo] password for me: "
    assert not broker._commands                           # finished: it can no longer ask


def test_a_refusal_is_told_to_the_model(broker):
    broker.read = lambda *a: None
    out = exec_command.fn("sudo apt")
    assert "the user refused" in out and "ran:" not in out


def test_only_a_root_sudo_may_ask(broker, monkeypatch):
    """A command that runs the helper itself must not get the password in its output."""
    monkeypatch.setattr(sudo_prompt, "_asking_sudo", REAL_CHECK)
    out = exec_command.fn('"$SUDO_ASKPASS" hello; echo rc $?')
    assert "only sudo itself" in out and "rc 1" in out and "secret" not in out
    assert broker.asked == []
    assert sudo_prompt._asking_sudo(os.getpid()) is None   # the parent is no sudo


def test_the_command_clock_stops_while_the_user_is_asked(broker):
    def slow(*a):
        time.sleep(1.5)
        return "secret"
    broker.read = slow
    assert "ran: apt" in exec_command.fn("sudo apt", timeout=1)


def test_a_password_on_stdin_is_left_alone(broker):
    assert "plain: -S id" in exec_command.fn("sudo -S id")
    assert "plain: -kS id" in exec_command.fn("sudo -kS id")
    assert "ran: grep -S x" in exec_command.fn("sudo grep -S x")     # grep's option, not sudo's
    assert len(broker.asked) == 1


def test_background_needs_a_live_prompt(broker):
    """Without one the main loop may be reading the keyboard itself."""
    env = {"PATH": "/bin"}
    assert broker.register("c", "/", env, foreground=False) == (None, env)
    broker.borrow = mock.Mock()
    assert broker.register("c", "/", env, foreground=False)[0]


def test_disabled_changes_nothing(broker):
    broker.enabled = False
    assert broker.register("c", "/", None) == (None, None)


def test_the_description_cannot_be_repainted_by_the_command():
    text = sudo_prompt.describe(["sudo", "-A", "rm"], "sudo rm\x1b[2K\r\u202e x\nsecond", "/w", again=True)
    assert "\x1b" not in text and "\r" not in text and "\u202e" not in text
    assert "\\x1b[2K\\r\\u202e x" in text and "second" in text and "not accepted" in text
    long = sudo_prompt.describe(["sudo", "id"], "\n".join(f"line{i}" for i in range(90)) + "; sudo id", "/w")
    assert "line0" in long and "sudo id" in long.split("part of:")[1] and "lines not shown" in long


def test_a_command_has_no_terminal_but_keeps_the_process_group():
    import pty
    pid, fd = pty.fork()
    if pid == 0:
        try:
            out = exec_command.fn("(: < /dev/tty) 2>/dev/null && echo has-tty; ps -o pgid= -p $$")
            os.write(1, f"<{'has-tty' in out},{str(os.getpgrp()) in out.split()}>".encode())
        finally:
            os._exit(0)
    seen = b""
    try:
        while chunk := os.read(fd, 4096):
            seen += chunk
    except OSError:
        pass
    os.waitpid(pid, 0)
    assert b"<False,True>" in seen


@pytest.mark.parametrize("typed,then", [("", None), ("half", "\r")])
def test_a_prompt_nobody_waits_for_never_leaks_into_the_chat(typed, then):
    """The command dies while the user types: with a half-typed password the field stays until
    Enter, so the rest of it cannot land in the input box and go to the model."""
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    dead, result = threading.Event(), []
    with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
        import contextvars
        t = threading.Thread(target=contextvars.copy_context().run, daemon=True, args=(
            lambda: result.append(sudo_prompt._read_with_prompt_toolkit("a\nb", "pw: ", dead.is_set)),))
        t.start()
        inp.send_text(typed)
        time.sleep(0.5)
        dead.set()
        t.join(1.0 if then else 10)
        assert t.is_alive() == bool(then)
        if then:
            inp.send_text(then)
            t.join(10)
    assert result == [None]
