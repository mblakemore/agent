"""The recall index: sources, refresh, what is never indexed, and search.

A small invented corpus stands in for an agent's stores (notes, a decision log, documents,
a commit history); the question set at the bottom is the measure the ranking is held to.
"""

import datetime
import json
import os
import subprocess
import time

import pytest

import recall_index


def _write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


NOTES = [
    {"id": "n1", "at": 1790000000, "note": "The owner picked the Harbor theme for the dashboard; the default wallpaper is lighthouse.jpg."},
    {"id": "n2", "at": 1790100000, "note": "Quarterly review is on March 9th; the dry run is due two days before."},
    {"id": "n3", "at": 1790200000, "note": "When the build server stalls, check that the cache disk is not full before restarting it."},
    {"id": "n4", "at": 1790300000, "note": "Dana arranged the onboarding session; Priya also presents."},
    {"id": "n5", "note": "Deploys to staging are routine; production deploys need a second reviewer."},
]
DECISIONS = [
    {"id": "d1", "created": "2026-03-01T10:00:00Z", "decision": "Store credit as a currency amount, not as tokens", "why": "amounts survive a price change"},
    {"id": "d2", "created": "2026-03-02T10:00:00Z", "decision": "Keep the footer line and drop the banner", "why": "the banner read as an advert", "people": ["Dana", "Lee"]},
]
GUIDE = """# Operations guide

Intro text about the guide.

## Relay machine

The relay is the machine named ORCHID-7. The helper listens on port 9143.

## Joining a call

Run `join_call.py LINK`, wait for the tone, then say hello.

### Leaving

Say goodbye first, then `join_call.py --leave`.

```
# not a heading: inside a fence
```
"""
REPORT = "Trial 14 result\n\nRecall was 8 of 10 with the shorter instructions file.\n\nTrial 15 is pending."


@pytest.fixture
def corpus(tmp_path):
    root = str(tmp_path)
    _write(root, "state/notes.jsonl", "".join(json.dumps(n) + "\n" for n in NOTES) + "not json\n")
    _write(root, "state/decisions.jsonl", "".join(json.dumps(d) + "\n" for d in DECISIONS))
    _write(root, "docs/guide.md", GUIDE)
    _write(root, "reports/trial.txt", REPORT)
    return root


def _index(root, sources=None, **cfg):
    sources = sources if sources is not None else [
        {"name": "notes", "kind": "jsonl", "path": "state/notes.jsonl", "text": ["note"]},
        {"name": "decisions", "kind": "jsonl", "path": "state/decisions.jsonl"},
        {"name": "docs", "kind": "markdown", "path": "docs"},
        {"name": "reports", "kind": "text", "path": "reports/*.txt"},
    ]
    ix = recall_index.Index({"sources": sources, "db": ":memory:", "refresh_s": 0, **cfg}, cwd=root)
    ix.refresh(force=True)
    return ix


# ── off by default ────────────────────────────────────────────────────────
def test_nothing_is_indexed_or_created_without_sources(tmp_path):
    ix = recall_index.Index({}, cwd=str(tmp_path))
    assert not ix.enabled and ix.refresh(force=True) == 0 and ix.search("anything") == []
    assert os.listdir(str(tmp_path)) == []


def test_a_bad_source_entry_is_skipped_not_fatal(corpus):
    ix = _index(corpus, sources=[{"name": "x", "kind": "spreadsheet", "path": "a"}, "nonsense",
                                 {"name": "docs", "kind": "markdown", "path": "docs"}])
    assert list(ix.status()["records"]) == ["docs"]


# ── readers ───────────────────────────────────────────────────────────────
def test_markdown_is_split_by_heading_and_cited_by_it(corpus):
    ix = _index(corpus)
    hit = ix.search("which machine is the relay")[0]
    assert hit.source == "docs" and hit.cite == "docs/guide.md#Relay machine"
    assert "ORCHID-7" in hit.text and "Operations guide > Relay machine" in hit.text
    leaving = ix.search("goodbye leave")[0]
    assert leaving.cite.endswith("#Leaving") and "Joining a call > Leaving" in leaving.text
    assert not any("not a heading" in h.cite for h in ix.search("heading fence"))


def test_jsonl_reads_named_fields_or_every_string_and_the_stamp(corpus):
    ix = _index(corpus)
    hit = ix.search("footer banner")[0]
    assert hit.cite == "state/decisions.jsonl:d2" and hit.day == "2026-03-02"
    assert "Lee" in hit.text and "advert" in hit.text          # lists and other fields are read
    assert ix.search("who was there with Lee")[0].cite.endswith(":d2")
    undated = ix.search("production deploys second reviewer")[0]
    assert undated.cite.endswith(":n5") and undated.at is None and undated.day == ""
    assert ix.status()["records"]["notes"] == 5                 # the broken line is passed over


def test_text_files_are_read_by_paragraph(corpus):
    ix = _index(corpus, max_record_chars=60)
    hit = ix.search("recall instructions file")[0]
    assert hit.source == "reports" and hit.cite.startswith("reports/trial.txt:")


def test_git_history_is_indexed_and_follows_new_commits(tmp_path):
    repo = str(tmp_path)
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    run = lambda *a: subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True, env=env)
    run("init", "-q")
    _write(repo, "a.txt", "1")
    run("add", "a.txt")
    run("commit", "-q", "-m", "parser: accept trailing commas\n\nThe lenient reader was rejecting them.")
    ix = _index(repo, sources=[{"name": "commits", "kind": "git", "path": "."}])
    hit = ix.search("trailing commas")[0]
    assert len(hit.cite) == 7 and "lenient reader" in hit.text and hit.at
    _write(repo, "a.txt", "2")
    run("commit", "-q", "-am", "scheduler: retry a timed-out job once")
    assert ix.refresh(force=True) == 1
    assert ix.search("timed-out job")[0].text.startswith("scheduler:")
    assert ix.status()["records"]["commits"] == 2
    assert ix.refresh(force=True) == 0                          # same head: nothing to read


# ── refresh ───────────────────────────────────────────────────────────────
def test_a_changed_file_is_read_again_and_a_removed_one_leaves(corpus):
    ix = _index(corpus)
    assert ix.refresh(force=True) == 0
    path = os.path.join(corpus, "docs/guide.md")
    _write(corpus, "docs/guide.md", GUIDE.replace("ORCHID-7", "TULIP-2"))
    os.utime(path, (time.time() + 5, time.time() + 5))
    assert ix.refresh(force=True) == 1
    text = ix.search("which machine is the relay")[0].text
    assert "TULIP-2" in text and "ORCHID-7" not in text
    os.remove(os.path.join(corpus, "reports/trial.txt"))
    assert ix.refresh(force=True) == 1 and ix.status()["records"]["reports"] == 0


def test_refresh_is_throttled(corpus):
    ix = _index(corpus, refresh_s=3600)
    _write(corpus, "docs/new.md", "# Fresh\n\nA pangolin fact.\n")
    assert ix.refresh() == 0 and ix.search("pangolin") == []
    assert ix.refresh(force=True) == 1 and ix.search("pangolin")


def test_a_source_taken_out_of_the_config_leaves_the_index(corpus, tmp_path):
    db = str(tmp_path / "ix" / "index.db")
    both = [{"name": "docs", "kind": "markdown", "path": "docs"},
            {"name": "reports", "kind": "text", "path": "reports/*.txt"}]
    a = recall_index.Index({"sources": both, "db": db}, cwd=corpus)
    a.refresh(force=True)
    a.close()
    assert oct(os.stat(db).st_mode & 0o777) == "0o600"
    b = recall_index.Index({"sources": both[:1], "db": db}, cwd=corpus)
    b.refresh(force=True)
    assert b.search("recall instructions") == [] and b.search("relay machine")


def test_the_oldest_records_go_first_over_the_cap(corpus):
    ix = _index(corpus, sources=[{"name": "notes", "kind": "jsonl", "path": "state/notes.jsonl",
                                  "text": ["note"], "max_records": 2}])
    assert ix.status()["records"]["notes"] == 2
    assert ix.search("onboarding session") and not ix.search("Harbor theme")


# ── what is never indexed ─────────────────────────────────────────────────
@pytest.mark.parametrize("line", [
    "the service key is sk-" + "a1B2c3D4e5F6g7H8i9J0",
    "api_key = " + "Zx9" * 6,
    "Authorization: Bearer " + "abc123DEF456ghi789JKL0",
    "-" * 5 + "BEGIN RSA PRIVATE " + "KEY" + "-" * 5,     # built here: the repo's own scan refuses the literal
    "password: " + "hunter2hunter2hunter2",
    "digest " + "0f" * 20,
])
def test_a_record_shaped_like_a_credential_is_dropped_whole(tmp_path, line):
    root = str(tmp_path)
    _write(root, "notes.md", f"# Setup\n\nFirst do the thing.\n\n## Access\n\n{line}\n")
    ix = _index(root, sources=[{"name": "n", "kind": "markdown", "path": "notes.md"}])
    assert ix.status()["records"]["n"] == 1 and ix.status()["dropped_for_secrets"] == {"n": 1}
    assert all("Access" not in h.cite for h in ix.search("access setup thing"))


def test_words_about_secrets_are_ordinary_text(tmp_path):
    root = str(tmp_path)
    _write(root, "notes.md", "# Phone\n\nThe phone app asks for a passcode on connect; the token expired once.\n")
    ix = _index(root, sources=[{"name": "n", "kind": "markdown", "path": "notes.md"}])
    assert ix.search("passcode") and ix.status()["dropped_for_secrets"] == {}


def test_key_files_and_excluded_paths_are_never_read(tmp_path):
    root = str(tmp_path)
    for rel in (".env", "config.json", "deploy.pem", "private/diary.md", "ok.md"):
        _write(root, rel, "# T\n\nzebra crossing\n")
    ix = _index(root, sources=[{"name": "all", "kind": "text", "path": "**/*", "exclude": ["private/*"]},
                               {"name": "dot", "kind": "text", "path": ".env"}])
    assert {h.path for h in ix.search("zebra crossing")} == {"ok.md"}
    assert ix.status()["files_skipped"] == {"all": 3, "dot": 1}


def test_skip_keeps_matching_records_out(corpus):
    ix = _index(corpus, sources=[{"name": "notes", "kind": "jsonl", "path": "state/notes.jsonl",
                                  "text": ["note"], "skip": r"(?i)\bdana\b"}])
    assert ix.status()["records"]["notes"] == 4 and ix.search("onboarding") == []


def test_a_file_over_the_size_limit_is_skipped(corpus):
    _write(corpus, "docs/huge.md", "# Big\n\n" + "walrus " * 400)
    ix = _index(corpus, max_file_bytes=1000)
    assert ix.search("walrus") == [] and ix.status()["files_skipped"]["docs"] == 1


# ── search ────────────────────────────────────────────────────────────────
def test_stemming_and_number_words(corpus):
    ix = _index(corpus)
    assert ix.search("stalled builds")[0].cite.endswith(":n3")       # stalls / build
    assert "8 of 10" in ix.search("what did trial fourteen show")[0].text
    assert recall_index.query_terms("What did Trial Fourteen show, and why?") == ["trial", "14", "show"]


def test_filters_sources_since_and_private(corpus):
    ix = _index(corpus, sources=[
        {"name": "notes", "kind": "jsonl", "path": "state/notes.jsonl", "text": ["note"], "private": True},
        {"name": "docs", "kind": "markdown", "path": "docs"}])
    assert {h.source for h in ix.search("relay wallpaper machine")} == {"notes", "docs"}
    assert {h.source for h in ix.search("relay wallpaper machine", private=False)} == {"docs"}
    assert {h.source for h in ix.search("relay wallpaper machine", sources=["notes"])} == {"notes"}
    late = ix.search("review onboarding wallpaper", sources=["notes"], since=1790250000)
    assert [h.cite.split(":")[-1] for h in late] == ["n4"]


def test_weight_lifts_a_source(corpus):
    _write(corpus, "docs/extra.md", "# Wallpaper\n\nThe default wallpaper is set in the theme file.\n")
    plain = _index(corpus)
    lifted = _index(corpus, sources=[
        {"name": "notes", "kind": "jsonl", "path": "state/notes.jsonl", "text": ["note"], "weight": 5},
        {"name": "docs", "kind": "markdown", "path": "docs"}])
    assert lifted.search("default wallpaper")[0].source == "notes"
    assert {h.source for h in plain.search("default wallpaper")[:2]} == {"notes", "docs"}


def test_coverage_tells_a_real_match_from_one_shared_word(corpus):
    ix = _index(corpus)
    real = ix.search("default wallpaper")[0]
    assert real.coverage == pytest.approx(1.0)
    stray = ix.search("when is my dentist appointment review")
    assert stray and all(h.coverage < 0.5 for h in stray)          # only "review" is anywhere
    assert ix.search("dentist appointment") == []                  # no word of it is anywhere
    assert ix.search("the of and") == [] and ix.search("") == []


def test_line_is_one_cited_line(corpus):
    line = _index(corpus).search("relay machine")[0].line(40)
    assert line.startswith("[docs · docs/guide.md#Relay machine · ") and "\n" not in line and line.endswith("…")


def test_dates_in_reads_iso_and_month_names():
    import datetime
    ref = datetime.date(2026, 11, 20)
    assert recall_index.dates_in("due 2026-12-04, demo on December 7th, was Mar 3, 2025", ref) == \
        ["2025-03-03", "2026-12-04", "2026-12-07"]
    assert recall_index.dates_in("see you Jan 5", ref) == ["2027-01-05"]   # the next one
    assert recall_index.dates_in("may 5 pm, may 12:30, version 1.2.3", ref) == []


def test_module_level_configure_and_search(corpus):
    ix = recall_index.configure({"sources": [{"name": "docs", "kind": "markdown", "path": "docs"}],
                                 "db": ":memory:"}, cwd=corpus)
    try:
        assert recall_index.index() is ix and recall_index.search("relay machine")[0].source == "docs"
    finally:
        recall_index.configure({})
    assert recall_index.search("relay machine") == []


# ── the question set: the answer must be in the first three records ───────────────
QUESTIONS = [
    ("Which theme did I pick for the dashboard?", "Harbor"),
    ("What is the default wallpaper?", "lighthouse"),
    ("When is the quarterly review?", "March 9th"),
    ("What should I check when the build server stalls?", "cache disk"),
    ("Who arranged the onboarding session?", "Dana"),
    ("How do we store credit?", "currency amount"),
    ("Why did we drop the banner?", "advert"),
    ("Which machine is the relay?", "ORCHID-7"),
    ("What port does the helper listen on?", "9143"),
    ("How do I join a call?", "join_call.py LINK"),
    ("What did trial fourteen show?", "8 of 10"),
    ("Do production deploys need a reviewer?", "second reviewer"),
]


@pytest.mark.parametrize("question,answer", QUESTIONS)
def test_question_set(corpus, question, answer):
    hits = _index(corpus).search(question, limit=3)
    assert any(answer in h.text for h in hits), [h.line(80) for h in hits]


def test_the_config_defaults_are_the_module_defaults():
    import agent_config
    assert agent_config.DEFAULTS["recall"] == recall_index.DEFAULTS


# ── date words ────────────────────────────────────────────────────────────
def test_date_words():
    import datetime
    wed = datetime.date(2026, 12, 2)
    day = lambda n: wed + datetime.timedelta(days=n)
    dw = recall_index.date_words
    assert dw("what are we doing Monday?", wed) == {day(5)}
    assert dw("next Monday", wed) == {day(5), day(12)}
    assert dw("anything tomorrow", wed) == {day(1)}
    assert dw("what did we do yesterday", wed) == {day(-1)}
    assert dw("on Wednesday", wed) == {wed}
    assert dw("last Friday", wed) == {day(-5)}
    assert dw("December 7th", wed) == {day(5)}
    assert dw("the 7th", wed) == {day(5)}
    assert dw("the 1st", wed) == {datetime.date(2027, 1, 1)}
    assert len(dw("next week", wed)) == 7 and day(5) in dw("next week", wed)
    assert dw("this weekend", wed) == {day(3), day(4)}
    assert dw("I'm doing great", wed) == set()


def test_today_in_takes_a_timezone_and_survives_a_bad_one():
    import datetime
    assert isinstance(recall_index.today_in("Pacific/Kiritimati"), datetime.date)
    assert recall_index.today_in("Not/AZone") == datetime.date.today()


def test_a_question_about_a_day_finds_the_record_that_names_it(tmp_path):
    import datetime
    root = str(tmp_path)
    _write(root, "notes.jsonl", "".join(json.dumps(n) + "\n" for n in [
        {"id": "a", "at": 1796000000, "note": "Team offsite is on December 7th at the lake house."},
        {"id": "b", "at": 1796000000, "note": "Every Monday the backup job runs before sunrise."},
        {"id": "c", "at": 1796000000, "note": "Invoice run happens on 2026-12-15."},
    ]))
    ix = _index(root, sources=[{"name": "notes", "kind": "jsonl", "path": "notes.jsonl"}])
    wed = datetime.date(2026, 12, 2)
    hits = ix.search("what are we doing Monday?", today=wed)
    assert hits[0].cite.endswith(":a") and hits[0].on == "2026-12-07" and hits[0].coverage >= 0.8
    assert "names 2026-12-07" in hits[0].line()
    assert all(h.on == "" for h in hits[1:])                 # "Monday" as a word is not searched
    assert [h.cite[-1] for h in ix.search("anything planned for the 15th?", today=wed) if h.on] == ["c"]
    assert ix.search("what about tomorrow?", today=wed) == []            # nothing names Dec 3


# ── entities ──────────────────────────────────────────────────────────────
def test_about_filters_by_a_configured_entity_and_its_aliases(corpus):
    ents = [{"name": "Dana", "aliases": ["D. Okafor"]}, "Priya", "relay"]
    _write(corpus, "docs/people.md", "# Contacts\n\nD. Okafor runs facilities.\n\n## Other\n\nDanalytics is a vendor.\n")
    ix = _index(corpus, entities=ents)
    cites = {h.cite for h in ix.search("", about="Dana")}
    assert cites == {"state/notes.jsonl:n4", "state/decisions.jsonl:d2", "docs/people.md#Contacts"}
    assert {h.cite for h in ix.search("", about="d. okafor")} == cites          # an alias, any case
    assert [h.cite for h in ix.search("footer", about="Dana")] == ["state/decisions.jsonl:d2"]
    assert ix.search("footer", about="Priya") == [] and ix.search("footer", about="Nobody") == []
    assert ix.entity("RELAY") == "relay" and ix.entity("someone") is None


def test_changing_the_entities_rebuilds_a_saved_index(corpus, tmp_path):
    db = str(tmp_path / "ix" / "index.db")
    src = [{"name": "notes", "kind": "jsonl", "path": "state/notes.jsonl", "text": ["note"]}]
    a = recall_index.Index({"sources": src, "db": db}, cwd=corpus)
    a.refresh(force=True)
    assert a.search("", about="Dana") == []
    a.close()
    b = recall_index.Index({"sources": src, "db": db, "entities": ["Dana"]}, cwd=corpus)
    assert b.refresh(force=True) == 1                         # read again, unchanged file or not
    assert [h.cite for h in b.search("", about="Dana")] == ["state/notes.jsonl:n4"]


def test_one_long_document_does_not_fill_the_result(tmp_path):
    root = str(tmp_path)
    _write(root, "docs/long.md", "# Long\n\n" + "".join(f"## Part {i}\n\nThe heron migration study, part {i}.\n\n" for i in range(6)))
    _write(root, "docs/short.md", "# Short\n\nA heron was seen.\n")
    _write(root, "notes.jsonl", "".join(json.dumps({"id": f"n{i}", "note": f"heron note {i}"}) + "\n" for i in range(3)))
    ix = _index(root, sources=[{"name": "docs", "kind": "markdown", "path": "docs"},
                               {"name": "notes", "kind": "jsonl", "path": "notes.jsonl"}])
    top = ix.search("heron migration study", limit=5)
    assert sum(h.path == "docs/long.md" for h in top) == 2 and len(top) == 5
    assert sum(h.source == "notes" for h in top) >= 2            # lines of one jsonl file are separate records
    only = ix.search("heron migration study", sources=["docs"], limit=6)
    assert len(only) == 6 and sum(h.path == "docs/long.md" for h in only) == 5   # room left: the rest follow


def test_last_week_is_the_week_before_and_ranks_what_was_written_then(tmp_path):
    wed = datetime.date(2026, 12, 2)
    days = recall_index.date_words("what changed last week", wed)
    assert min(days) == datetime.date(2026, 11, 23) and max(days) == datetime.date(2026, 11, 29) and len(days) == 7
    stamp = lambda d: datetime.datetime(2026, d[0], d[1], 12, tzinfo=datetime.timezone.utc).timestamp()
    rows = [{"id": "old", "at": stamp((10, 5)), "note": "the lantern colour was changed to green"},
            {"id": "then", "at": stamp((11, 25)), "note": "the lantern colour was changed to amber"},
            {"id": "new", "at": stamp((12, 1)), "note": "the lantern colour was changed to blue"}]
    with open(os.path.join(str(tmp_path), "n.jsonl"), "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    ix = recall_index.Index({"db": ":memory:", "sources": [{"name": "n", "kind": "jsonl", "path": "n.jsonl",
                                                             "text": ["note"]}]}, cwd=str(tmp_path))
    hits = ix.search("what lantern colour changed last week", today=wed)
    assert hits[0].cite.endswith(":then") and not hits[0].on
    assert ix.search("what lantern colour changed", today=wed)[0].cite.endswith(":new")
