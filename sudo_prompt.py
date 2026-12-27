"""The agent's own prompt for a sudo password.

exec_command's commands run without a controlling terminal (`detached_argv`), so nothing they
start can read the keyboard behind the input box: sudo used to open /dev/tty itself, share the
keys with the live prompt, and leave no sign of which command was asking.

A `sudo` found first on such a command's PATH adds `-A`, which makes sudo run an askpass
helper: this file, as a script. The helper connects to the broker's socket, the broker asks
the user in a masked prompt that shows what sudo will run and the command it is part of, and
the answer goes back to sudo. The password is never logged, printed or put in the
conversation. The broker answers only a helper whose parent is a sudo process running as
root, so a command cannot run the helper itself and read the password from its output.
"""
import os
import sys

_TOKEN = "AGENT_SUDO_TOKEN"


def _client(sock_path):
    """The askpass helper: print the password, or exit 1 when there is none."""
    import socket
    reply = b""
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(sock_path)
            s.sendall((os.environ.get(_TOKEN, "") + "\n" + (sys.argv[3] if len(sys.argv) > 3 else "")
                       ).encode() + b"\0")
            while chunk := s.recv(4096):
                reply += chunk
    except OSError:
        pass
    if reply[:1] != b"+":
        sys.stderr.write(reply[1:].decode(errors="replace") or "the agent could not ask for a password\n")
        return 1
    sys.stdout.buffer.write(reply[1:] + b"\n")
    return 0


def _detach(argv):
    """Give up the controlling terminal, then become ``argv``. Unlike setsid this keeps the
    process group, so Ctrl-C, a hangup and `timeout agent.py …` still reach the command."""
    import fcntl
    import termios
    try:
        fd = os.open("/dev/tty", os.O_RDWR)
        fcntl.ioctl(fd, termios.TIOCNOTTY)
        os.close(fd)
    except OSError:
        pass
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    if sys.argv[1] == "--detach":
        _detach(sys.argv[2:])
    sys.exit(_client(sys.argv[2]))


import atexit  # noqa: E402 — the script modes above start on every command: keep them light
import contextlib  # noqa: E402
import secrets  # noqa: E402
import select  # noqa: E402
import shlex  # noqa: E402
import shutil  # noqa: E402
import socket  # noqa: E402
import struct  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import unicodedata  # noqa: E402

ANSWER_S = 300.0          # an unanswered prompt refuses after this long
_MAX_LINES, _MAX_CHARS = 12, 1500


def detached_argv(argv):
    """``argv`` run without a controlling terminal; unchanged when there is none to give up."""
    if os.name != "posix" or not sys.executable:
        return argv
    try:
        os.close(os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY))
    except OSError:
        return argv
    return [sys.executable, "-I", "-S", os.path.abspath(__file__), "--detach", *argv]


# ── what the user is shown ───────────────────────────────────────────────────

def _visible(text):
    """Control and invisible formatting characters spelled out: a command must not be able
    to repaint or reorder the prompt that describes it."""
    return "".join(c if c == "\n" or unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp")
                   else repr(c)[1:-1] for c in text.replace("\t", "    "))


def _shorten(text):
    out = _visible(text.strip())
    if len(out) > _MAX_CHARS:
        cut = len(out) - _MAX_CHARS
        out = f"{out[:_MAX_CHARS - 500]}\n… [{cut} characters not shown] …\n{out[-500:]}"
    lines = out.split("\n")
    if len(lines) > _MAX_LINES:
        cut = len(lines) - _MAX_LINES
        lines = lines[:_MAX_LINES - 4] + [f"… [{cut} lines not shown] …"] + lines[-4:]
    return "\n".join(lines)


def describe(argv, command, cwd, background=False, again=False):
    """The text above the password field."""
    pad = "\n             "
    if len(argv) > 1 and argv[1] == "-A":     # ours, not the command's
        argv = [argv[0], *argv[2:]]
    asked = _shorten(shlex.join(["sudo", *argv[1:]])).replace("\n", pad)
    out = ["A command the agent is running needs your password for sudo.",
           f"  sudo call: {asked}"]
    whole = _shorten(command).replace("\n", pad)
    if whole != asked:
        out.append(f"  part of:   {whole}")
    out.append(f"  folder:    {_visible(cwd)}" + ("   (running in the background)" if background else ""))
    if again:
        out.append("  That password was not accepted. Try again.")
    out.append("Only sudo gets it; the model never sees it. To refuse: Enter on an empty line, or Ctrl-C.")
    return "\n".join(out)


# ── reading it ───────────────────────────────────────────────────────────────

def _read_with_prompt_toolkit(text, field, gone):
    from prompt_toolkit import PromptSession
    over = []

    def message():
        if over:
            return [("bold", "\nNo longer needed: the command stopped waiting. Press Enter to go back.\n")]
        return [("bold", "\n" + text.split("\n", 1)[0]), ("", "\n" + text.split("\n", 1)[1] + "\n"),
                ("bold", field)]

    session = PromptSession(message=message, is_password=True, erase_when_done=True)
    done = threading.Event()

    def watch():
        while not done.wait(0.1):
            app = session.app
            if not gone() or not app.is_running or app.loop is None:
                continue

            def close():
                # Half a password typed: keep the field until Enter, or the rest of it would
                # land in the chat box and go to the model.
                over.append(True)
                if app.is_running and not app.current_buffer.text:
                    app.exit(result="")
                else:
                    app.invalidate()
            app.loop.call_soon_threadsafe(close)
            return
    threading.Thread(target=watch, name="sudo-prompt-watch", daemon=True).start()
    try:
        answer = session.prompt()
    except (KeyboardInterrupt, EOFError):
        return None
    finally:
        done.set()
    return None if over else answer or None


def _read_plain(text, field, gone):
    import getpass
    print("\n" + text, file=sys.__stdout__, flush=True)
    try:
        answer = getpass.getpass(field)
    except (KeyboardInterrupt, EOFError):
        return None
    return None if gone() else answer or None


def read_password(text, field, gone):
    try:
        import prompt_toolkit  # noqa: F401
    except ImportError:
        return _read_plain(text, field, gone)
    return _read_with_prompt_toolkit(text, field, gone)


@contextlib.contextmanager
def _classic_terminal():
    """The keyboard without a live prompt: hold the spinner and the double-Escape reader."""
    import cancel
    import spinner
    with spinner.held(), cancel.suspended():
        yield True


# ── who is asking ────────────────────────────────────────────────────────────

def _peer_pid(conn):
    if hasattr(socket, "SO_PEERCRED"):
        return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
    return struct.unpack("i", conn.getsockopt(0, 2, 4))[0]      # macOS: SOL_LOCAL, LOCAL_PEERPID


def _ps(pid, field):
    return subprocess.run(["ps", "-ww", "-o", f"{field}=", "-p", str(pid)], capture_output=True,
                          text=True, timeout=5).stdout.strip()


def _asking_sudo(pid):
    """(pid, argv) of the root-owned sudo that started helper ``pid``, or None."""
    try:
        if os.path.exists(f"/proc/{pid}/status"):
            def status(p):
                with open(f"/proc/{p}/status", encoding="utf-8", errors="replace") as f:
                    return dict(ln.rstrip("\n").split(":\t", 1) for ln in f if ":\t" in ln)
            parent = int(status(pid)["PPid"])
            st = status(parent)
            euid, name = int(st["Uid"].split()[1]), st["Name"]
            with open(f"/proc/{parent}/cmdline", "rb") as f:
                argv = f.read().decode("utf-8", errors="replace").rstrip("\0").split("\0")
        else:
            parent = int(_ps(pid, "ppid"))
            euid, name = int(_ps(parent, "uid")), os.path.basename(_ps(parent, "comm"))
            argv = _ps(parent, "args").split()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None
    return (parent, argv) if euid == 0 and name.startswith("sudo") else None


# ── the broker ───────────────────────────────────────────────────────────────

class Broker:
    """One per process: the socket the helper talks to and the commands allowed to ask."""

    def __init__(self):
        self.enabled = False          # set by the session once someone is at the keyboard
        self.borrow = None            # the live prompt's borrowed_terminal, when there is one
        self.read = read_password
        self._lock = threading.Lock()         # _commands, _dir
        self._one = threading.Lock()          # one prompt at a time
        self._commands = {}           # token -> {"command", "cwd", "foreground", "asking", "tried"}
        self._dir = None

    def _start(self):
        real = shutil.which("sudo")
        if real is None:
            return None
        d = tempfile.mkdtemp(prefix="agent-sudo-")       # 0700: only this user can connect
        try:
            sock = os.path.join(d, "s")
            srv = socket.socket(socket.AF_UNIX)
            srv.bind(sock)
            srv.listen(8)
            os.mkdir(os.path.join(d, "bin"))
            q = shlex.quote
            self._script(os.path.join(d, "askpass"),
                         f'exec {q(sys.executable)} -I -S {q(os.path.abspath(__file__))} --ask {q(sock)} "$1"\n')
            # -A and -S (password on stdin) exclude each other, so a command using -S is left alone.
            self._script(os.path.join(d, "bin", "sudo"), f'''for a in "$@"; do
  case "$a" in
    --stdin) exec {q(real)} "$@" ;;
    --) break ;;
    --*) ;;
    -*S*) exec {q(real)} "$@" ;;
    -*|*=*) ;;
    *) break ;;
  esac
done
exec {q(real)} -A "$@"
''')
        except OSError:
            shutil.rmtree(d, ignore_errors=True)
            return None
        atexit.register(shutil.rmtree, d, ignore_errors=True)
        threading.Thread(target=self._serve, args=(srv,), name="sudo-prompt", daemon=True).start()
        return d

    @staticmethod
    def _script(path, body):
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o700)

    def register(self, command, cwd, env, foreground=True):
        """(token, env) for a command about to start; (None, env) when it may not ask."""
        if not self.enabled or os.name != "posix" or not (foreground or self.borrow):
            return None, env
        with self._lock:
            if self._dir is None:
                self._dir = self._start()
            if self._dir is None:
                return None, env
            token = secrets.token_hex(16)
            self._commands[token] = {"command": command, "cwd": cwd, "foreground": foreground,
                                     "asking": 0, "tried": set()}
        env = dict(os.environ if env is None else env)
        env["PATH"] = os.path.join(self._dir, "bin") + os.pathsep + env.get("PATH", os.defpath)
        env["SUDO_ASKPASS"] = os.path.join(self._dir, "askpass")
        env[_TOKEN] = token
        return token, env

    def asking(self, token):
        """True while the user is being asked for this command: its clock should not run."""
        rec = self._commands.get(token)
        return bool(rec and rec["asking"])

    def detached(self, token):
        """The command went to the background. Without a live prompt to step aside, the main
        loop may be reading the keyboard from now on, so it can no longer ask."""
        rec = self._commands.get(token)
        if rec:
            rec["foreground"] = False

    def forget(self, token):
        self._commands.pop(token, None)

    def _serve(self, srv):
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), name="sudo-prompt-ask",
                             daemon=True).start()

    def _handle(self, conn):
        with conn:
            try:
                conn.settimeout(5)
                data = b""
                while not data.endswith(b"\0") and len(data) < 8192:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    data += chunk
                conn.settimeout(None)
                token, _, field = data[:-1].decode("utf-8", errors="replace").partition("\n")
                conn.sendall(self._answer(conn, token, field))
            except (OSError, ValueError):
                pass

    def _answer(self, conn, token, field):
        rec = self._commands.get(token)
        if rec is None:
            return b"-no running agent command is asking for this password\n"
        who = _asking_sudo(_peer_pid(conn))
        if who is None:
            return b"-only sudo itself may ask for the password\n"
        pid, argv = who
        deadline = time.monotonic() + ANSWER_S

        def gone():
            return (token not in self._commands or time.monotonic() > deadline
                    or bool(select.select([conn], [], [], 0)[0]))     # the helper died with sudo

        rec["asking"] += 1
        try:
            with self._one:
                if gone():
                    return b"-nobody answered the password prompt\n"
                if not (rec["foreground"] or self.borrow):
                    return b"-a command in the background cannot ask for a password here\n"
                text = describe(argv, rec["command"], rec["cwd"], not rec["foreground"],
                                again=pid in rec["tried"])
                rec["tried"].add(pid)
                with (self.borrow or _classic_terminal)() as mine:
                    if not mine:
                        return b"-the agent could not take the keyboard to ask for a password\n"
                    answer = self.read(text, _visible(field).replace("\n", " ") or "Password: ", gone)
        finally:
            rec["asking"] -= 1
        if answer is None:
            return (b"-nobody answered the password prompt\n" if gone() else
                    b"-the user refused to give the password for this command\n")
        return b"+" + answer.encode()


BROKER = Broker()
