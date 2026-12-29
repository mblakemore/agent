"""An agent that reads the same files again after every summary and writes nothing is told so."""
import pytest

import circling as C


def run(cmd):
    return "exec_command", {"command": cmd}


READS = ["sed -n '1,80p' /p/pkg/wire.go", "grep -n 'type Frame' pkg/wire.go", "cat docs/api.md | head -50", "ls pkg"]


def drive(c, turns, edge_every=4, start=0, calls=None):
    said = []
    for t in range(start + 1, start + turns + 1):
        out = c.note(t, t // edge_every, [run((calls or READS)[t % len(calls or READS)])])
        if out:
            said.append((t, out[0]))
    return said


def test_varied_reads_of_the_same_files_are_noticed_and_said_again_later():
    said = drive(C.Circling(), 24)
    assert [t for t, _ in said] == [12, 24] and said[0][1] == ["wire.go", "api.md"]


def test_reading_on_is_not_circling():
    c = C.Circling()
    assert not drive(c, 40, calls=[f"cat src/part{i}.py" for i in range(41)])       # always a new file
    assert not drive(C.Circling(), 40, edge_every=1000)                             # nothing left the window
    assert not drive(C.Circling(), 40, calls=["cat src/only.py"])                   # one file, looked up


def test_the_next_part_of_a_long_file_is_not_the_file_again():
    on = [f"sed -n '{i * 80 + 1},{i * 80 + 80}p' src/{f}.py" for f in ("a", "b", "c") for i in range(10)]
    assert not drive(C.Circling(), 30, calls=on[:1] + on)
    assert drive(C.Circling(), 30, calls=on[:2] + on[10:12])                      # the same parts, over and over


def test_a_write_starts_over():
    c = C.Circling()
    assert not drive(c, 11)
    assert c.note(12, 3, [("write_file", {"path": "NOTES.md", "content": "x"})]) is None
    assert not drive(c, 11, start=12) and drive(c, 1, start=23)


def test_off():
    assert not drive(C.Circling(0), 50)


@pytest.mark.parametrize("cmd", [
    "cat > main.go <<'EOF'\npackage main\nEOF", "echo hi >> NOTES.md", "sed -i 's/a/b/' x.py", "go build ./... 2>&1 | tail",
    "tee x.txt", "cd a && make", "python3 -c \"open('x','w').write('1')\"", "git commit -m x", "cp a b"])
def test_what_counts_as_writing(cmd):
    assert C.writes(*run(cmd))


@pytest.mark.parametrize("cmd", [
    "grep -rn 'a -> b' src 2>/dev/null", "cat x.go 2>&1 | head", "grep '=> foo' a.js", "find . -name '*.go' > /dev/null",
    "sed -n '10,20p' x.go", "awk '$1 > 5' t.txt", "ls -la"])
def test_what_does_not(cmd):
    assert not C.writes(*run(cmd))


def test_the_files_a_call_names():
    assert C.files(*run("sed -n '1,9p' /a/b/wire.go; cat docs/addon-api.md build.log")) == {"wire.go", "addon-api.md"}
    assert C.files("read_file", {"path": "~/x/manager.go"}) == {"manager.go"}
    assert C.files("write_file", {"path": "a.go"}) == set()
    assert C.files(*run("curl https://example.com/ ; sleep 1.5")) == set()


def test_calls_that_do_not_parse_are_left_out():
    good = {"function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}
    assert C.calls_of([good, {"function": {"name": "x", "arguments": "{"}}, {}]) == [("read_file", {"path": "a.py"})]


def test_the_note_names_the_files():
    note = C.message(["wire.go", "api.md"], 12)
    assert "wire.go, api.md" in note and "notes file" in note and "12 turns" in note
