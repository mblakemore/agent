"""A search result fits the harness's limit instead of going to a file: it gives up repeated
paths, then context, then matches, and says per file what it left out."""
import re

import agent
import pytest
import tools
from tools import search_files


@pytest.fixture
def limit(monkeypatch):
    def set_to(n):
        monkeypatch.setitem(tools.RUNTIME, "result_max_chars", lambda: n)
    return set_to


@pytest.fixture(autouse=True)
def in_the_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)     # the tool only searches the working directory


def tree(root, files, matches, pad=40):
    for i in range(files):
        (root / f"f{i:02d}.py").write_text(
            "".join(f"above {j}\nNEEDLE {j} {'x' * pad}\nbelow {j}\n" + "gap\n" * 9 for j in range(matches)))


def test_a_result_that_fits_is_unchanged(tmp_path, limit):
    tree(tmp_path, 2, 2)
    limit(0)
    plain = search_files.fn("NEEDLE", path=str(tmp_path))
    limit(20000)
    assert search_files.fn("NEEDLE", path=str(tmp_path)) == plain
    assert "Showing" not in plain and f"{tmp_path}/f00.py:2: NEEDLE 0" in plain


def test_the_path_goes_first_then_the_context(tmp_path, limit):
    tree(tmp_path, 2, 6)
    limit(0)
    plain = search_files.fn("NEEDLE", path=str(tmp_path), context=1)
    limit(len(plain) - 1)
    out = search_files.fn("NEEDLE", path=str(tmp_path), context=1)
    assert out.count(str(tmp_path / "f00.py")) == 1 and "1- above 0" in out and "Showing" not in out
    limit(len(out) - 1)
    out = search_files.fn("NEEDLE", path=str(tmp_path), context=1)
    assert "above" not in out and len(re.findall(r"^\d+: NEEDLE", out, re.M)) == 12
    assert "Showing 12 of 12 matches; context lines left out to fit" in out


@pytest.mark.parametrize("cap", [1500, 4000, 9000])
def test_every_file_keeps_its_first_matches_and_the_rest_is_counted(tmp_path, limit, cap):
    tree(tmp_path, 5, 18, pad=200)
    limit(cap)
    out = search_files.fn("NEEDLE", path=str(tmp_path), context=2)
    assert len(out) <= cap
    shown = len(re.findall(r"^\d+: NEEDLE", out, re.M))
    left = sum(int(n) for n in re.findall(r"\.py \((\d+) of its 18\)", out))
    assert f"Showing {shown} of 90 matches" in out and shown + left == 90
    if cap > 1500:
        assert all(f"f{i:02d}.py\n2: NEEDLE 0" in out for i in range(5))


def test_matches_past_the_hundredth_are_counted(tmp_path, limit):
    tree(tmp_path, 4, 60)
    limit(6000)
    out = search_files.fn("NEEDLE", path=str(tmp_path), context=0)
    assert len(out) <= 6000 and "of 240 matches" in out and "f03.py (60 of its 60)" in out
    one = search_files.fn("NEEDLE", path=str(tmp_path / "f00.py"), context=0)
    assert "Not shown" not in one
    (tmp_path / "big.py").write_text("NEEDLE\n" * 250)
    assert "of 250 matches" in search_files.fn("NEEDLE", path=str(tmp_path / "big.py"), context=0)


def test_the_counting_stops_in_time(tmp_path, monkeypatch):
    tree(tmp_path, 4, 60)
    monkeypatch.setattr(search_files, "_COUNT_ON_S", -1)
    assert "100 results) (truncated)" in search_files.fn("NEEDLE", path=str(tmp_path), context=0)


def test_a_long_line_is_cut_around_its_match(tmp_path, limit):
    for i in range(30):
        (tmp_path / f"m{i}.js").write_text("a" * 600 + "NEEDLE" + "b" * 600 + "\n")
    limit(12000)
    out = search_files.fn("NEEDLE", path=str(tmp_path))
    assert len(out) <= 12000 and out.count("NEEDLE") == 30


def test_the_harness_limit_stays_under_the_spill(monkeypatch):
    assert tools.RUNTIME["result_max_chars"]() >= 4000
    monkeypatch.setattr(agent, "_tool_result_spill_cap", lambda: 20000)
    monkeypatch.setattr(agent, "_local_prefix_backend", lambda: False)
    assert agent._search_result_cap() == 20000
    monkeypatch.setattr(agent, "_local_prefix_backend", lambda: True)
    monkeypatch.setattr(agent._cw, "context_budget", lambda *a: 16600)
    assert agent._search_result_cap() == 11620
