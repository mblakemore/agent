"""What the agent does, step by step, on the telemetry receiver (`/telemetry steps on`).

The metrics in telemetry.py count; they cannot say that the same command ran nine times. While
this is on, every tool call, what the model said and thought, each summary and what the user
typed is sent as one sample of the gauge `agentpy_step`, its words in the labels and its value
the event's number. What a tool returned is not sent, only its size and whether it was the same
as last time. Values that look like credentials are masked. Each event is a series of its own,
so it is meant for a while of looking, not for always.

Events go straight to the OTLP endpoint as JSON: the SDK keeps every label set it ever saw and
sends them all again. Read them with

    python3 step_trace.py --url http://localhost:9090 --instance NAME --since 1h
"""
import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, deque

import telemetry

logger = logging.getLogger(__name__)

METRIC = "agentpy_step"
CLIP = {"call": 300, "say": 600, "user": 600, "think": 600, "summary": 8000, "note": 900}
_SEND_EVERY = 3.0       # seconds between posts
_KEEP = 1000            # events kept while the receiver does not answer

_KEY_NAME = r"[\w-]*(?:api[_-]?key|token|secret|passw(?:or)?d|passwd|credential)[\w-]*"
_SECRETS = (
    re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghs|github_pat|glpat|xox[abprs]|hf|glsa)[-_][A-Za-z0-9_-]{12,}"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bAIza[\w-]{30,}|\beyJ[\w-]{10,}\.[\w-]{10,}(?:\.[\w-]*)?"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
)
_NAMED = re.compile(rf"(?i)((?:--{_KEY_NAME}\s+|\b{_KEY_NAME}[\"']?\s*[=:]\s*)[\"']?)(?!\d+\b)([^\s\"'&,;]{{4,}})")
_BEARER = re.compile(r"(?i)\b(bearer|basic)(\s+)[\w.+/=~-]{8,}")
_URL_LOGIN = re.compile(r"(://[^/\s:@]+:)[^@\s/]+@")


def mask(text):
    """``text`` without what looks like a credential, and without the values this process holds
    in environment variables named like one."""
    for name, value in os.environ.items():
        if len(value) >= 8 and re.fullmatch(rf"(?i){_KEY_NAME}", name):
            text = text.replace(value, "***")
    for pattern in _SECRETS:
        text = pattern.sub("***", text)
    text = _BEARER.sub(r"\1\2***", text)
    text = _URL_LOGIN.sub(r"\1***@", text)
    return _NAMED.sub(r"\1***", text)


def _clip(text, limit):
    """The start and, when it is long, more of the end: that is where a thought arrives."""
    text = mask(str(text or "")).strip()
    if len(text) <= limit:
        return text
    head = limit // 3
    return text[:head] + " … " + text[-(limit - head):]


class Trace:
    def __init__(self):
        self.on = False
        self._lock = threading.Lock()
        self._post_lock = threading.Lock()
        self._queue = deque(maxlen=_KEEP)
        self._seen = {}             # call -> [times, hash of its last result]
        self._n = 0
        self._thread = None
        self._wake = threading.Event()
        self.error = ""             # why the newest post failed, "" when it did not

    # -- events, from the loop's threads; none of them raises -------------------

    def start(self):
        if self.on or not telemetry.enabled():
            return self.on
        self.on = True
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="step-trace", daemon=True)
            self._thread.start()
        return True

    def stop(self):
        self.on = False
        self._wake.set()

    def _add(self, kind, turn, **labels):
        with self._lock:
            self._n += 1
            labels = {"kind": kind, "n": str(self._n), "turn": str(turn if turn is not None else ""), **labels}
            self._queue.append((time.time_ns(), self._n, {k: v for k, v in labels.items() if v != ""}))

    def text(self, kind, text, turn=None):
        """What the model said ("say") or thought, a summary, what the user typed."""
        if self.on and text:
            try:
                self._add(kind, turn, text=_clip(text, CLIP.get(kind, 600)))
            except Exception:  # noqa: BLE001 - telemetry never breaks the agent
                logger.debug("step_trace.text failed", exc_info=True)

    def call(self, tool, args, result, turn=None, how=""):
        """A tool call with its result; ``how`` for one that did not run ("deduped")."""
        if not self.on:
            return
        try:
            result = str(result or "")
            full = json.dumps(args, sort_keys=True, default=str, ensure_ascii=False)
            sig = hashlib.md5(f"{tool}{full}".encode()).hexdigest()
            digest = hashlib.md5(result.encode("utf-8", "replace")).hexdigest()
            seen = self._seen.setdefault(sig, [0, ""])
            before, same = seen[0], seen[0] and seen[1] == digest
            seen[0] += 1
            if not how:
                seen[1] = digest
                m = re.match(r"\[session: [^\]]*\] exit=(-?\d+)", result)
                how = f"exit {m.group(1)}" if m and m.group(1) != "0" else (
                    "error" if result.lstrip().lower().startswith("error") else "ok")
            shown = args
            if isinstance(args, dict):
                # A file's whole content is not what tells one step from another.
                shown = " ".join(str(v) if k in ("command", "path") else f"{k}={v}" for k, v in args.items()
                                 if k not in ("content", "new_string", "old_string"))
            self._add("call", turn, tool=tool, call=_clip(shown, CLIP["call"]), out=how, chars=str(len(result)),
                      before=str(before), same="yes" if same else "", sig=sig[:8])
        except Exception:  # noqa: BLE001
            logger.debug("step_trace.call failed", exc_info=True)

    # -- sending ------------------------------------------------------------------

    def _run(self):
        while True:
            self._wake.wait(_SEND_EVERY)
            self._wake.clear()
            self.flush()
            if not self.on:
                return

    def flush(self, timeout=5):
        """Post what is queued. What the receiver does not take stays queued, except when it
        answers that the request is wrong: that would not get better."""
        with self._post_lock:
            with self._lock:
                batch = list(self._queue)[:200]
            if not batch:
                return True
            url, resource = telemetry.target()
            points = [{"attributes": [{"key": k, "value": {"stringValue": v}} for k, v in labels.items()],
                       "timeUnixNano": str(ns), "asDouble": n} for ns, n, labels in batch]
            # No service.version here: with only the names no second target_info is written.
            body = {"resourceMetrics": [{
                "resource": {"attributes": [{"key": k, "value": {"stringValue": v}} for k, v in resource.items()]},
                "scopeMetrics": [{"scope": {"name": "agentpy"}, "metrics": [
                    {"name": METRIC, "description": "one step of the agent", "gauge": {"dataPoints": points}}]}]}]}
            try:
                req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=timeout).close()
                self.error = ""
            except urllib.error.HTTPError as e:
                self.error = f"HTTP {e.code}: {e.read(200).decode('utf-8', 'replace').strip()}"
                if e.code >= 500 or e.code == 429:
                    return False
            except Exception as e:  # noqa: BLE001 - not reachable: the next round tries again
                self.error = str(e)
                return False
            with self._lock:
                sent = {n for _ns, n, _l in batch}
                self._queue = deque((x for x in self._queue if x[1] not in sent), maxlen=_KEEP)
            return not self.error


TRACE = Trace()
call, text = TRACE.call, TRACE.text


# ── reading it back ───────────────────────────────────────────────────────────

def fetch(url, instance="", since="1h", kinds=()):
    """The events of the last ``since``, oldest first: [(unix time, labels)]."""
    match = [f'instance="{instance}"'] if instance else []
    query = f"{METRIC}{{{','.join(match)}}}[{since}]"
    with urllib.request.urlopen(f"{url.rstrip('/')}/api/v1/query?" + urllib.parse.urlencode({"query": query}), timeout=20) as r:
        found = json.load(r)["data"]["result"]
    rows = [(t, float(v), s["metric"]) for s in found for t, v in s["values"]]
    return [(t, m) for t, _v, m in sorted(rows, key=lambda r: r[:2]) if not kinds or m.get("kind") in kinds]


def report(rows, top=10):
    """Lines: the timeline, then the calls made most often."""
    out, times = [], Counter()
    for t, m in rows:
        at, kind = time.strftime("%H:%M:%S", time.localtime(t)), m.get("kind", "")
        if kind == "call":
            times[m.get("tool", ""), m.get("call", "")] += 1
            again = f"  [made {m['before']}x before{', same result' if m.get('same') else ''}]" if m.get("before", "0") != "0" else ""
            out.append(f"{at} t{m.get('turn', '?'):<4} {m.get('tool')}: {m.get('call', '')}  -> {m.get('out')}, {m.get('chars')} chars{again}")
        else:
            out.append(f"{at} t{m.get('turn', '?'):<4} {kind.upper()}: {m.get('text', '')}")
    repeated = [(n, c) for c, n in times.most_common(top) if n > 1]
    if repeated:
        total = sum(times.values())
        out += ["", f"{total} calls, {len(times)} different. Made most often:"]
        out += [f"  {n:4}x {tool}: {what}" for n, (tool, what) in repeated]
    return out


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(description="Print the steps an agent sent with `/telemetry steps on`.")
    p.add_argument("--url", default="http://localhost:9090", help="the Prometheus server")
    p.add_argument("--instance", default="", help="only this agent (<host>-<folder>)")
    p.add_argument("--since", default="1h", help="how far back: 30m, 2h, 1d")
    p.add_argument("--kind", action="append", default=[], help="only these: call, say, think, summary, user")
    p.add_argument("--top", type=int, default=10, help="how many repeated calls to list")
    a = p.parse_args(argv)
    print("\n".join(report(fetch(a.url, a.instance, a.since, a.kind), a.top)) or "no steps in that time")


if __name__ == "__main__":
    main()
