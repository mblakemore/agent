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


NOTES = ("write_file", {"path": "go-addon/NOTES.md"})
WIRE = run("sed -n '1,80p' pkg/wire.go")


def warned(patience_used=0):
    c = C.Circling()
    assert drive(c, 12)
    drive(c, patience_used, start=12)
    return c


def test_reading_on_after_the_note_closes_those_files():
    c = warned(5)
    assert c.refuse(*WIRE) is None
    drive(c, 1, start=17)
    assert c.refuse(*WIRE) == ["wire.go"]
    assert c.refuse(*run("grep -n Op pkg/*.go")) == ["wire.go"] == c.refuse(*run("grep -rn Op --include='*.go' ."))
    assert c.refuse("read_file", {"path": "pkg/wire.go"}) and "CHECK" in C.refusal(["wire.go"])
    for ok in (run("cat other.go"), run("cat NOTES.md"), run("go build ./..."), run("sed -i s/a/b/ pkg/wire.go"), run("ls *")):
        assert c.refuse(*ok) is None


@pytest.mark.parametrize("notes", [NOTES, run("cat >> NOTES.md <<'EOF'\na > b\nEOF")])
def test_notes_alone_do_not_open_them_and_work_does(notes):
    c = warned(3)
    assert c.note(16, 4, [notes]) is None
    drive(c, 3, start=16)
    assert c.refuse(*WIRE)
    assert c.note(20, 5, [("write_file", {"path": "main.go"})]) is None
    assert c.refuse(*WIRE) is None


def test_it_gives_in_at_the_end():
    c = warned(6)
    assert all(c.refuse(*WIRE) for _ in range(C.REFUSALS)) and c.refuse(*WIRE) is None and c.refuse(*WIRE) is None


def test_the_user_saying_something_gives_it_time():
    c = warned(6)
    c.heard()
    assert c.refuse(*WIRE) is None
    drive(c, 12, start=18)
    assert c.refuse(*WIRE)
    fresh = C.Circling()
    fresh.heard()
    assert fresh.ignored is None


def test_its_own_notes_are_for_reading_again():
    assert C.files(*run("cat go-addon/NOTES.md notes_docs.md annotate.py")) == {"annotate.py"}
    assert not C.writes(*run("mkdir -p out"))


def test_off():
    assert not drive(C.Circling(0), 50)


@pytest.mark.parametrize("cmd", [
    "cat > main.go <<'EOF'\npackage main\nEOF", "echo hi >> NOTES.md", "sed -i 's/a/b/' x.py", "go build ./... 2>&1 | tail",
    "tee x.txt", "cd a && make", "python3 -c \"open('x','w').write('1')\"", "git commit -m x", "cp a b", "cat > /tmp/x.py <<EOF\nprint(1)\nEOF"])
def test_what_counts_as_writing(cmd):
    assert C.writes(*run(cmd))


@pytest.mark.parametrize("cmd", [
    "ssh -i ~/.ssh/k root@10.0.0.9 'cat > /data/x/app.json <<\"EOF\"\n{}\nEOF'", "cat bin/app | ssh h 'cat > /data/app'",
    "ssh h 'kill 757; sleep 4; pgrep -f \"app run\" || echo DEAD'", "SSH=\"ssh h\"\n$SSH 'chmod 755 /data/app'",
    "ssh h \"systemctl restart app\"", "adb push a /sdcard/a", "adb shell 'rm /sdcard/a'", "systemctl --user restart app",
    "docker compose up -d", "ssh h 'kill $(ps | grep \"app run\" | awk \"{print \\$1}\")'"])
def test_work_on_another_machine_or_a_service_is_work(cmd):
    assert C.writes(*run(cmd)) and not C.only_notes(*run(cmd))


@pytest.mark.parametrize("cmd", [
    "ssh h 'cat /data/app.json 2>/dev/null; ls /run'", "ssh h 'ps | grep -E \"app|run > 3\" ; echo ===='", "adb shell 'cat /x.json'",
    "systemctl status app", "docker ps", "kill -0 77", "grep -rn 'kill(\\|restart' src/a.go", "grep -n 'ssh h > x' notes.go"])
def test_looking_is_not(cmd):
    assert not C.writes(*run(cmd))


def test_another_machine_and_saved_output_are_never_closed():
    c = warned(6)
    assert c.refuse(*WIRE)
    assert c.refuse(*run("ssh h 'cat /data/wire.go'")) is None
    assert c.refuse(*run("grep -n x .agent/spill/0047-wire.go")) is None
    assert C.files(*run("grep x /p/.agent/spill/0047-exec_command-17.txt a.go")) == {"a.go"}


@pytest.mark.parametrize("cmd", [
    "grep -rn 'a -> b' src 2>/dev/null", "cat x.go 2>&1 | head", "grep '=> foo' a.js", "find . -name '*.go' > /dev/null",
    "sed -n '10,20p' x.go", "sed -n 1,9p a.py > /tmp/a.txt; cat /tmp/a.txt", "cat a.py | tee /tmp/b | head", "awk '$1 > 5' t.txt", "ls -la"])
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
