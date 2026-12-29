"""F4: the agent's last message in a view of its own, while the agent goes on."""
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
pytest.importorskip("prompt_toolkit")

import message_view as V  # noqa: E402


def test_only_what_the_agent_said_counts():
    got = V.messages([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "Let me look.", "tool_calls": [{"id": "1"}]},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "2"}]},
        {"role": "tool", "content": "out"},
        {"role": "assistant", "content": "  \n"},
        {"role": "assistant", "content": [{"type": "text", "text": "Done."}, {"type": "image"}]},
        {"role": "assistant", "content": "<think>hm\nhm</think>\n\x1b[31mred\x1b[0m\tx\x07"}])
    assert [t for t, _ in got] == ["Let me look.", "Done.", "red x"] and [w for _, w in got] == [True, False, False]


@pytest.mark.parametrize("text,width,lines", [
    ("one two three", 7, ["one two", "three"]), ("  - ab cd ef", 7, ["  - ab", "  cd ef"]), ("abcdefghij", 4, ["abcd", "efgh", "ij"]),
    ("a\n\nb", 9, ["a", "", "b"]), ("日本語日本", 6, ["日本語", "日本"]), ("abcd  efgh", 4, ["abcd", "efgh"]), ("", 9, [""])])
def test_wrapping(text, width, lines):
    assert V.wrap(text, width) == lines


def test_wrapping_loses_no_word_and_ends():
    words = [("w%d" % i) * (i % 9 + 1) for i in range(200)]
    for width in (1, 5, 13, 80):
        rows = V.wrap("      " + " ".join(words), width)
        assert "".join("".join(rows).split()) == "".join(words)


def test_scrolling_stays_in_range_and_a_step_starts_at_the_top():
    v = V.View([("\n".join(map(str, range(50))), False), ("x", True)])

    def lines(*a):
        return ["".join(ch for _style, ch in row) for row in v.lines(*a)]
    assert lines(20, 10) == ["x"] and "said while working" in v.title()
    v.step(-1)
    v.top = 10 ** 9
    assert lines(20, 10)[-1] == "49" and "50/50" in v.hint() and "1 of 2" in v.title()
    v.step(-1)
    assert v.top == 40                      # already the first one: nothing moves
    v.step(1)
    assert v.top == 0


class _Host:
    """A prompt running on a pipe, as the live input has it, with patch_stdout around it."""

    def __init__(self, history):
        self.history = history

    def run(self, script):
        from unittest import mock
        import tui
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.data_structures import Size
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output.vt100 import Vt100_Output
        out = self

        class Raw:
            encoding, text = "utf-8", ""

            def write(self, s):
                self.text += s

            def flush(self):
                pass

            def isatty(self):
                return True

            def fileno(self):
                raise OSError
        self.raw = Raw()
        with create_pipe_input() as inp, create_app_session(
                input=inp, output=Vt100_Output(self.raw, lambda: Size(rows=20, columns=60))):
            s = tui.TuiSession(history=out.history, summary_state={}, config={}, ctx_size=1000, cb=mock.Mock(verbose=False),
                               estimate_tokens=lambda m: 1, enable_cancel_key=True)
            self.session, self.send = s, inp.send_text
            self.error = None

            def drive():
                try:
                    self.until(lambda: s._session.app.is_running)
                    script(self)
                except BaseException as e:  # noqa: BLE001
                    self.error = e
                finally:
                    s.exit_app()
            t = threading.Thread(target=drive, daemon=True)
            t.start()
            try:
                self.line = s.prompt_line()
            except EOFError:
                self.line = None
            t.join(10)
        if self.error:
            raise self.error
        return self.line

    @staticmethod
    def until(what, seconds=5):
        end = time.time() + seconds
        while not what() and time.time() < end:
            time.sleep(0.01)
        assert what()


F4, ESC = "\x1bOS", "\x1b"


def test_f4_opens_it_and_esc_closes_it_with_the_typed_text_kept(monkeypatch):
    import cancel
    cancelled = []
    monkeypatch.setattr(cancel, "request_cancel", lambda: cancelled.append(1))
    host = _Host([{"role": "assistant", "content": "All six files are done."}])

    def script(h):
        h.send("half")
        h.until(lambda: h.session.unsent() == "half")
        h.send(F4)
        h.until(lambda: "All six files" in h.raw.text)
        assert h.session.reading and h.session.unsent()          # an update's restart waits
        assert "\x1b[?1049h" in h.raw.text
        h.send(ESC)
        h.until(lambda: not h.session.reading)
        assert "\x1b[?1049l" in h.raw.text
        h.until(lambda: h.session.unsent() == "half")
        h.send(" a line\r")
        time.sleep(0.3)
    assert host.run(script) == "half a line" and not cancelled


def test_a_prompt_that_is_interrupted_takes_the_view_with_it():
    host = _Host([{"role": "assistant", "content": "Reading this."}])

    def script(h):
        h.send(F4)
        h.until(lambda: "Reading this." in h.raw.text)
        assert h.session.interrupt_prompt("BORROW")               # a sudo prompt, an exit
        h.until(lambda: not h.session.reading)
    assert host.run(script) == "BORROW"
    assert host.raw.text.count("\x1b[?1049h") == host.raw.text.count("\x1b[?1049l")


def test_nothing_said_yet_is_a_line_not_an_empty_view():
    host = _Host([{"role": "user", "content": "hi"}])

    def script(h):
        h.send(F4)
        h.until(lambda: h.session.cb.on_notice.called)
    host.run(script)
    assert "no message" in host.session.cb.on_notice.call_args.args[1] and "\x1b[?1049h" not in host.raw.text
