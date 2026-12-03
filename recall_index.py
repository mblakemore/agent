"""Recall index: a local full-text index of what the agent already keeps.

An agent that runs for weeks accumulates notes, decision logs, reports, documents and a
commit history, each in its own file and format. This module reads the sources the
config names into one SQLite FTS5 table, so a single search answers "what do I have on
X" with short cited records, whichever store holds them.

Sources (`recall.sources`, a list of objects; nothing is indexed until one is named):

  kind "markdown"  one record per heading section; the citation is `file#Heading`
  kind "jsonl"     one record per line; `text` names the fields to index (default: every
                   string in the object), `at` the timestamp field (default: the first of
                   at, created, date, ts, time, start, saved that is present)
  kind "git"       one record per commit of the repository at `path` (subject and body);
                   `since` (a date git understands) limits it; the citation is the hash
  kind "text"      paragraphs of plain files, merged up to `max_record_chars`

Each entry: `name`, `kind`, `path` (a file, a directory or a glob, relative to the
working directory), and optionally `exclude` (globs), `skip` (a regex: a record it
matches is not indexed), `weight` (default 1), `private` (true: returned only to a
search that asks for private records), `max_records`.

Refresh is by file size and modification time, and by the repository's head commit; a
changed file is read again whole. `refresh()` runs at most every `refresh_s` seconds.

Never indexed: a file whose name looks like key material, and any record whose text has
the shape of a credential (it is dropped whole, not masked; the count is in `status()`).

Search (`search()`): the query's content words, stemmed, any of them; ranked by BM25
times the source's weight with a small boost for recent records. Each hit carries
`coverage`, the share of the query's rare-word weight the record matched (0 to 1), so a
caller can tell a real match from one common word in common.
"""

import datetime
import fnmatch
import glob
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import threading
import time

_log = logging.getLogger("agent")

DEFAULTS = {
    "sources": [],              # what to index; empty turns the feature off
    "db": ".agent/recall/index.db",
    "max_records": 50000,       # over this the oldest records go first
    "max_record_chars": 2000,   # a longer section is split
    "max_file_bytes": 2000000,  # a bigger file is skipped
    "refresh_s": 60,            # how often a search may re-check the sources
}
KINDS = ("markdown", "jsonl", "git", "text")

# File names that are key material whatever the source's globs say.
_NEVER_FILES = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*",
                "*credentials*", "*secret*", "*.keystore", "config.json")
# Shapes of a credential, not words about one: "the token expired" is an ordinary note.
_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\bsk-[A-Za-z0-9_-]{16,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bgh[pousr]_[A-Za-z0-9]{30,}"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\bBearer\s+[A-Za-z0-9._~+/-]{20,}"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|(?i:\b(?:api[_ -]?key|secret|token|passw(?:or)?d|passcode|authorization)\b[\"']?\s*[:=]\s*[\"']?"
    r"[A-Za-z0-9+/_.~-]{12,})"
    r"|\b[0-9a-f]{40,}\b"
    r"|\b[A-Za-z0-9+/]{48,}={0,2}(?![A-Za-z0-9+/])")
_GIT_HASH = re.compile(r"\b[0-9a-f]{40}\b")

_STOP = frozenset("""a about above after again all also am an and any are aren't as at be because
been before being below between both but by can can't could did didn't do does doesn't doing don't
down during each else ever every few for from further had has have having he her here hers him his
how i if in into is isn't it its it's just let's like me more most my no nor not of off on once
only or other our ours out over own please same she should so some such than that the their them
then there these they this those through to too under until up us very was we were what when where
which while who whom why will with would yes you your yours okay ok hey hi hello tell know think
thing things get got say said want need make made use used using go going""".split())
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_'.-]*")
# A spoken question says "trial fourteen" where the record says "Trial 14".
_NUMBERS = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen twenty".split())}
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_ISO_DATE = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
_WORD_DATE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b"
    r"(?!\s*(?::|am\b|pm\b|%))(?:,?\s+(20\d\d))?", re.I)
_AT_FIELDS = ("at", "created", "date", "ts", "time", "start", "saved")
_RECENT_BOOST, _RECENT_DAYS = 0.25, 60.0


class Hit:
    __slots__ = ("source", "cite", "at", "text", "path", "private", "score", "coverage")

    def __init__(self, source, cite, at, text, path, private, score, coverage):
        self.source, self.cite, self.at, self.text = source, cite, at, text
        self.path, self.private, self.score, self.coverage = path, private, score, coverage

    @property
    def day(self):
        return time.strftime("%Y-%m-%d", time.gmtime(self.at)) if self.at else ""

    def line(self, chars=200):
        """`[source · cite · day] text…`, the text on one line and cut to `chars`."""
        head = " · ".join(p for p in (self.source, self.cite, self.day) if p)
        body = " ".join(self.text.split())
        return f"[{head}] {body[:chars]}{'…' if len(body) > chars else ''}"


# ── text helpers ─────────────────────────────────────────────────────────
def has_secret(text, allow_hashes=False):
    """True when the text carries something shaped like a credential. `allow_hashes`
    lets 40-character commit hashes through (a commit message cites them)."""
    return bool(_SECRET.search(_GIT_HASH.sub(" ", text) if allow_hashes else text))


def query_terms(query):
    """The content words of a query, in order, without repeats. A number word is searched
    as its digits ("fourteen" -> "14"), since records are written with digits."""
    out = []
    for raw in _WORD.findall(str(query or "")):
        w = re.sub(r"'s$", "", raw).strip("'.-_").lower()
        w = _NUMBERS.get(w, w)
        if (len(w) < 2 and not w.isdigit()) or w in _STOP or w in out:
            continue
        out.append(w)
    return out[:16]


def dates_in(text, ref=None):
    """ISO dates a text names, as a sorted list of 'YYYY-MM-DD'. A month and day without a
    year means the next such day on or after `ref` (a date; today when omitted)."""
    ref = ref or datetime.date.today()
    found = set()
    for m in _ISO_DATE.finditer(text):
        try:
            found.add(datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    for m in _WORD_DATE.finditer(text):
        month, day, year = _MONTHS[m.group(1).lower()[:3]], int(m.group(2)), m.group(3)
        try:
            if year:
                found.add(datetime.date(int(year), month, day))
            else:
                d = datetime.date(ref.year, month, day)
                found.add(d if d >= ref else datetime.date(ref.year + 1, month, day))
        except ValueError:
            pass
    return sorted(d.isoformat() for d in found)


def _epoch(value):
    """Seconds since the epoch from a number, a numeric string or an ISO date; else None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v / 1000.0 if v > 1e11 else (v if v > 1e8 else None)
    s = str(value).strip()
    try:
        return _epoch(float(s))
    except ValueError:
        pass
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _strings(value, out):
    if isinstance(value, str):
        if value.strip():
            out.append(value.strip())
    elif isinstance(value, dict):
        for v in value.values():
            _strings(v, out)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _strings(v, out)


def _chunks(text, limit):
    """Paragraphs of `text` merged into pieces of at most `limit` characters."""
    out, cur = [], ""
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        while len(para) > limit:                    # one huge paragraph: cut at a line or a space
            cut = max(para.rfind("\n", 0, limit), para.rfind(" ", 0, limit))
            cut = cut if cut > limit // 2 else limit
            if cur:
                out.append(cur)
                cur = ""
            out.append(para[:cut].strip())
            para = para[cut:].strip()
        if cur and len(cur) + len(para) + 2 > limit:
            out.append(cur)
            cur = ""
        cur = (cur + "\n\n" + para) if cur else para
    if cur:
        out.append(cur)
    return out


# ── readers: each yields (cite, at, text) for one file or repository ─────────
def _read_markdown(path, text, mtime, limit):
    trail, body, start = [], [], [None]
    out = []

    def flush():
        joined = "\n".join(body).strip()
        if joined:
            head = " > ".join(t for _lvl, t in trail)
            for piece in _chunks(joined, max(200, limit - len(head) - 2)):
                out.append((f"{path}#{trail[-1][1]}" if trail else path, mtime,
                            (head + "\n" + piece) if head else piece))
        del body[:]

    fenced = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        m = None if fenced else _HEADING.match(line)
        if m:
            flush()
            level = len(m.group(1))
            while trail and trail[-1][0] >= level:
                trail.pop()
            trail.append((level, m.group(2)))
        else:
            body.append(line)
    flush()
    return out


def _read_jsonl(path, text, mtime, limit, fields=None, at_field=None):
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        parts = []
        if fields:
            for f in fields:
                _strings(obj.get(f), parts)
        else:
            _strings({k: v for k, v in obj.items() if k != "id"}, parts)
        body = "\n".join(parts)[:limit]
        if not body.strip():
            continue
        at = None
        for f in ([at_field] if at_field else _AT_FIELDS):
            at = _epoch(obj.get(f))
            if at:
                break
        ident = obj.get("id")
        cite = f"{path}:{ident}" if isinstance(ident, (str, int)) and str(ident) else f"{path}:{n}"
        out.append((cite, at, body))      # no stamp: no date, rather than the file's
    return out


def _read_text(path, text, mtime, limit):
    return [(f"{path}:{i}", mtime, piece) for i, piece in enumerate(_chunks(text, limit), 1)]


def _git(repo, *args, timeout=30):
    try:
        r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                           timeout=timeout, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _read_git(repo, limit, since=None, after=None, max_count=None):
    args = ["log", "--no-color", "--format=%H%x1f%ct%x1f%s%x1f%b%x1e"]
    if since:
        args.append(f"--since={since}")
    if max_count:
        args.append(f"--max-count={int(max_count)}")
    if after:
        args.append(f"{after}..HEAD")
    raw = _git(repo, *args, timeout=120)
    out = []
    for entry in (raw or "").split("\x1e"):
        bits = entry.strip("\n").split("\x1f")
        if len(bits) < 4:
            continue
        sha, ct, subject, body = bits[0].strip(), bits[1], bits[2].strip(), bits[3].strip()
        text = (subject + ("\n" + body if body else ""))[:limit]
        if sha and text.strip():
            out.append((sha[:7], _epoch(ct), text))
    return out


# ── the index ────────────────────────────────────────────────────────────
class Index:
    def __init__(self, cfg=None, cwd=None):
        self.cfg = dict(DEFAULTS)
        for k, v in (cfg or {}).items():
            if k in DEFAULTS and v is not None:
                self.cfg[k] = v
        self.cwd = os.path.realpath(cwd or os.getcwd())
        self.sources = [s for s in (self._source(e) for e in self.cfg["sources"] or []) if s]
        self._lock = threading.RLock()
        self._db = None
        self._checked = 0.0
        self.skipped = {}        # source -> files passed over at the last refresh

    @property
    def enabled(self):
        return bool(self.sources)

    def _source(self, entry):
        if not isinstance(entry, dict):
            return None
        name, kind, path = (str(entry.get(k) or "").strip() for k in ("name", "kind", "path"))
        if not name or kind not in KINDS or not path:
            _log.warning("recall: source %r skipped: it needs a name, a path and a kind of %s",
                         entry.get("name") or entry, "/".join(KINDS))
            return None
        try:
            skip = re.compile(entry["skip"]) if entry.get("skip") else None
        except re.error as e:
            _log.warning("recall: source %s: bad skip pattern (%s); ignored", name, e)
            skip = None
        excl = entry.get("exclude") or []
        fields = entry.get("text")
        return {
            "name": name, "kind": kind, "path": path, "skip": skip,
            "exclude": [excl] if isinstance(excl, str) else [str(x) for x in excl],
            "fields": [fields] if isinstance(fields, str) else (list(fields) if fields else None),
            "at": entry.get("at") or None, "since": entry.get("since") or None,
            "weight": float(entry.get("weight") or 1.0), "private": bool(entry.get("private")),
            "max_records": int(entry.get("max_records") or 0),
        }

    # ── storage ──────────────────────────────────────────────────────────
    def _conn(self):
        if self._db is None:
            path = self.cfg["db"]
            if path != ":memory:":
                path = path if os.path.isabs(path) else os.path.join(self.cwd, path)
                os.makedirs(os.path.dirname(path), exist_ok=True)
            db = sqlite3.connect(path, check_same_thread=False, timeout=10)
            db.execute("create virtual table if not exists rec using fts5("
                       "text, source unindexed, cite unindexed, at unindexed, path unindexed, "
                       "private unindexed, weight unindexed, dates unindexed, "
                       "tokenize='porter unicode61')")
            db.execute("create table if not exists seen("
                       "source text, path text, sig text, dropped integer default 0, "
                       "primary key (source, path))")
            if path != ":memory:":
                try:
                    os.chmod(path, 0o600)      # it holds what the sources hold
                except OSError:
                    pass
            self._db = db
        return self._db

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def _rel(self, path):
        rel = os.path.relpath(path, self.cwd)
        return path if rel.startswith("..") else rel

    def _files(self, src):
        """The files a source names now, after its excludes and the key-material names."""
        pattern = src["path"] if os.path.isabs(src["path"]) else os.path.join(self.cwd, src["path"])
        if os.path.isdir(pattern):
            ext = {"markdown": "*.md", "jsonl": "*.jsonl"}.get(src["kind"], "*")
            pattern = os.path.join(pattern, "**", ext)
        out = []
        for path in sorted(glob.glob(pattern, recursive=True)):
            if not os.path.isfile(path):
                continue
            base, rel = os.path.basename(path), self._rel(path)
            if any(fnmatch.fnmatch(base.lower(), pat) for pat in _NEVER_FILES) or \
                    any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(base, pat) for pat in src["exclude"]):
                self.skipped[src["name"]] = self.skipped.get(src["name"], 0) + 1
                continue
            out.append(path)
        return out

    def _put(self, db, src, path, rows):
        """Replace a path's records. Returns how many were dropped for a credential shape."""
        db.execute("delete from rec where source=? and path=?", (src["name"], path))
        dropped = 0
        for cite, at, text in rows:
            if src["skip"] is not None and src["skip"].search(text):
                continue
            if has_secret(text, allow_hashes=src["kind"] == "git"):
                dropped += 1
                continue
            ref = datetime.date.fromtimestamp(at) if at else None
            db.execute("insert into rec(text, source, cite, at, path, private, weight, dates) "
                       "values (?,?,?,?,?,?,?,?)",
                       (text, src["name"], cite, at, path, int(src["private"]), src["weight"],
                        " ".join(dates_in(text, ref))))
        return dropped

    def _refresh_files(self, db, src):
        changed = 0
        known = dict(db.execute("select path, sig from seen where source=?", (src["name"],)))
        now = {}
        for path in self._files(src):
            try:
                st = os.stat(path)
            except OSError:
                continue
            rel = self._rel(path)
            now[rel] = f"{st.st_mtime_ns}:{st.st_size}"
            big = st.st_size > int(self.cfg["max_file_bytes"])
            if big:
                self.skipped[src["name"]] = self.skipped.get(src["name"], 0) + 1
            if known.get(rel) == now[rel]:
                continue
            if big:
                _log.info("recall: %s skipped, %d bytes is over max_file_bytes", rel, st.st_size)
                rows = []
            else:
                try:
                    with open(path, encoding="utf-8", errors="replace") as f:
                        text = f.read()
                except OSError:
                    continue
                limit = int(self.cfg["max_record_chars"])
                if src["kind"] == "markdown":
                    rows = _read_markdown(rel, text, st.st_mtime, limit)
                elif src["kind"] == "jsonl":
                    rows = _read_jsonl(rel, text, st.st_mtime, limit, src["fields"], src["at"])
                else:
                    rows = _read_text(rel, text, st.st_mtime, limit)
            dropped = self._put(db, src, rel, rows)
            db.execute("insert or replace into seen values (?,?,?,?)", (src["name"], rel, now[rel], dropped))
            changed += 1
        for rel in set(known) - set(now):
            db.execute("delete from rec where source=? and path=?", (src["name"], rel))
            db.execute("delete from seen where source=? and path=?", (src["name"], rel))
            changed += 1
        return changed

    def _refresh_git(self, db, src):
        repo = src["path"] if os.path.isabs(src["path"]) else os.path.join(self.cwd, src["path"])
        head = (_git(repo, "rev-parse", "HEAD") or "").strip()
        if not head:
            return 0
        key = self._rel(repo)
        row = db.execute("select sig, dropped from seen where source=? and path=?",
                         (src["name"], key)).fetchone()
        last, dropped = (row[0], row[1] or 0) if row else (None, 0)
        if last == head:
            return 0
        limit = int(self.cfg["max_record_chars"])
        cap = src["max_records"] or None
        ancestor = bool(last) and _git(repo, "merge-base", "--is-ancestor", last, head) is not None
        if ancestor:
            for cite, at, text in _read_git(repo, limit, after=last):
                dropped += self._put(db, src, f"{key}@{cite}", [(cite, at, text)])
        else:                                   # first read, or history was rewritten
            db.execute("delete from rec where source=?", (src["name"],))
            dropped = 0
            for cite, at, text in _read_git(repo, limit, since=src["since"], max_count=cap):
                dropped += self._put(db, src, f"{key}@{cite}", [(cite, at, text)])
        db.execute("insert or replace into seen values (?,?,?,?)", (src["name"], key, head, dropped))
        return 1

    def _trim(self, db):
        for src in self.sources:
            if src["max_records"]:
                self._drop_oldest(db, src["max_records"], src["name"])
        self._drop_oldest(db, int(self.cfg["max_records"]))

    def _drop_oldest(self, db, cap, source=None):
        where, args = ("where source=?", (source,)) if source else ("", ())
        n = db.execute(f"select count(*) from rec {where}", args).fetchone()[0]
        if n > cap:
            db.execute(f"delete from rec where rowid in (select rowid from rec {where} "
                       f"order by coalesce(at, 0) asc limit ?)", args + (n - cap,))
            _log.info("recall: %s over its cap of %d records, dropped the %d oldest",
                      source or "the index", cap, n - cap)

    def refresh(self, force=False):
        """Bring the index up to date with its sources. Returns how many files or
        repositories were read again; 0 when nothing changed or the last check is recent."""
        if not self.enabled:
            return 0
        with self._lock:
            if not force and time.monotonic() - self._checked < float(self.cfg["refresh_s"]):
                return 0
            db, changed = self._conn(), 0
            self.skipped = {}
            live = [s["name"] for s in self.sources]
            for (name,) in db.execute("select distinct source from seen").fetchall():
                if name not in live:            # a source taken out of the config
                    db.execute("delete from rec where source=?", (name,))
                    db.execute("delete from seen where source=?", (name,))
                    changed += 1
            for src in self.sources:
                try:
                    changed += (self._refresh_git if src["kind"] == "git" else self._refresh_files)(db, src)
                except Exception:  # noqa: BLE001 — one bad source must not stop the rest
                    _log.warning("recall: source %s could not be read", src["name"], exc_info=True)
            if changed:
                self._trim(db)
            db.commit()
            self._checked = time.monotonic()
            return changed

    def status(self):
        """{source: records} plus what was left out, for a status line or a test."""
        with self._lock:
            if not self.enabled:
                return {"records": {}, "dropped_for_secrets": {}, "files_skipped": {}}
            db = self._conn()
            counts = dict(db.execute("select source, count(*) from rec group by source"))
            dropped = dict(db.execute("select source, sum(dropped) from seen group by source "
                                      "having sum(dropped) > 0"))
            return {"records": {s["name"]: counts.get(s["name"], 0) for s in self.sources},
                    "dropped_for_secrets": dropped, "files_skipped": dict(self.skipped)}

    # ── search ───────────────────────────────────────────────────────────
    def search(self, query, sources=None, since=None, limit=8, private=True, refresh=True):
        """The best records for a query, as Hit objects, best first.

        `sources`: names to search (default all). `since`: epoch seconds or an ISO date;
        older records are left out. `private=False` leaves out sources marked private.
        """
        terms = query_terms(query)
        if not self.enabled or not terms:
            return []
        if refresh:
            self.refresh()
        floor = _epoch(since)
        wanted = {str(s) for s in sources} if sources else None
        with self._lock:
            db = self._conn()
            total = db.execute("select count(*) from rec").fetchone()[0]
            if not total:
                return []
            # Which records hold each term (stemmed by the tokenizer), for the term's rarity
            # and each record's coverage of the query.
            holds, idf = {}, {}
            for t in terms:
                phrase = '"' + t.replace('"', '""') + '"'
                try:
                    rows = {r[0] for r in db.execute("select rowid from rec where rec match ?", (phrase,))}
                except sqlite3.OperationalError:
                    rows = set()
                holds[t] = rows
                idf[t] = math.log((total - len(rows) + 0.5) / (len(rows) + 0.5) + 1.0)
            weight_all = sum(idf.values()) or 1.0
            live = [t for t in terms if holds[t]]
            if not live:
                return []
            match = " OR ".join('"' + t.replace('"', '""') + '"' for t in live)
            rows = db.execute(
                "select rowid, bm25(rec), text, source, cite, at, path, private, weight "
                "from rec where rec match ? order by bm25(rec) limit 400", (match,)).fetchall()
        now, hits = time.time(), []
        for rowid, rank, text, source, cite, at, path, priv, weight in rows:
            if wanted is not None and source not in wanted:
                continue
            if priv and not private:
                continue
            if floor and (not at or at < floor):
                continue
            age_days = max(0.0, (now - at) / 86400.0) if at else 3650.0
            score = -rank * float(weight or 1.0) * (1.0 + _RECENT_BOOST * math.exp(-age_days / _RECENT_DAYS))
            coverage = sum(idf[t] for t in live if rowid in holds[t]) / weight_all
            hits.append(Hit(source, cite, at, text, path, bool(priv), score, coverage))
        hits.sort(key=lambda h: (-h.score * (0.5 + h.coverage), h.cite))
        return hits[:max(1, int(limit))]


# ── module-level instance (agent.py configures it once) ──────────────────────
_INDEX = Index()


def configure(cfg=None, cwd=None):
    """Harness wiring: the `recall` config block and the working directory."""
    global _INDEX
    _INDEX.close()
    _INDEX = Index(cfg, cwd)
    return _INDEX


def index():
    return _INDEX


def search(query, **kw):
    return _INDEX.search(query, **kw)


def main(argv=None):
    """`python3 recall_index.py QUERY…` searches with the working directory's config;
    `--status` prints what is indexed."""
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    cfg = {}
    try:
        with open(os.path.join(".agent", "config.json"), encoding="utf-8") as f:
            cfg = json.load(f).get("recall") or {}
    except (OSError, ValueError):
        pass
    ix = configure(cfg)
    if not ix.enabled:
        print("recall: no sources configured (recall.sources in .agent/config.json)")
        return 1
    ix.refresh(force=True)
    if not argv or argv == ["--status"]:
        print(json.dumps(ix.status(), indent=2))
        return 0
    for h in ix.search(" ".join(argv)):
        print(f"{h.coverage:.2f} {h.line()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
