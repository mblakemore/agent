"""Which commit an agent runs is on its telemetry resource (target_info in Prometheus)."""
import subprocess

import telemetry


def _repo(path):
    def git(*a):
        subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                       check=True, capture_output=True)
    git("init", "-q")
    (path / "telemetry.py").write_text("x\n")
    git("add", ".")
    git("commit", "-qm", "one")
    git("tag", "-a", "v1", "-m", "v1")
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def test_the_commit_and_whether_it_was_changed(tmp_path, monkeypatch):
    head = _repo(tmp_path)
    monkeypatch.setattr(telemetry, "__file__", str(tmp_path / "telemetry.py"))
    v = telemetry._version()
    assert len(v) >= 7 and head.startswith(v)       # the commit, not the tag
    (tmp_path / "telemetry.py").write_text("y\n")
    assert telemetry._version() == v + "-dirty"


def test_outside_a_checkout_or_without_git(tmp_path, monkeypatch):
    monkeypatch.setattr(telemetry, "__file__", str(tmp_path / "telemetry.py"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert telemetry._version() == "unknown"
    monkeypatch.setattr(telemetry.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("git")))
    assert telemetry._version() == "unknown"
