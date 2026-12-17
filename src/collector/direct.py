"""Bounded, one-request-per-key document reader for manually supplied groups."""

from __future__ import annotations

import gzip
import http.client
import io
import os
import tempfile
import threading
import time
import zlib
from collections import Counter
from functools import partial
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .batch import collect, journal, unique
from .browser import require_hosted, status_of
from .discovery import GATES
from .model import handle, target, url
from .parse import Document, metrics

MAX_BYTES = 8 * 1024 * 1024
MAX_ITEMS = 2500
PARALLEL = 2


def expand_groups(groups):
    if not isinstance(groups, dict) or not 1 <= len(groups) <= MAX_ITEMS:
        raise ValueError("invalid groups")
    result = []
    for name, codes in groups.items():
        if handle(name) != name or not isinstance(codes, list) or not codes:
            raise ValueError("invalid group")
        for code in codes:
            if not isinstance(code, str) or not code:
                raise ValueError("invalid key")
            key = url(name, code)
            if target(key) != (name, code) or len(result) >= MAX_ITEMS:
                raise ValueError("invalid size or key")
            result.append(key)
    unique(result)  # reject a shared key across authors before any request
    return result


def read_html(res, record=None):
    """Bound both transfer and expanded sizes. Never re-fetch on a decode error."""
    if res.headers.get_content_type() != "text/html":
        return ""
    encoding = (res.getheader("Content-Encoding") or "identity").strip().lower()
    if encoding not in ("gzip", "identity"):
        return ""
    buf = res.read(MAX_BYTES + 1)
    if len(buf) > MAX_BYTES:
        return ""
    if encoding == "gzip":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(buf)) as stream:
                body = stream.read(MAX_BYTES + 1)
        except (gzip.BadGzipFile, EOFError, zlib.error):
            return ""
    else:
        body = buf
    if len(body) > MAX_BYTES:
        return ""
    if record is not None:
        record(encoding, len(buf), len(body))
    return body.decode("utf-8", "replace")


def read_once(key, *, record=None):
    require_hosted()
    parts = urlsplit(key)
    if key != url(*target(key)):
        raise ValueError("unexpected location")
    conn = http.client.HTTPSConnection(parts.hostname, timeout=14)
    try:
        conn.request(
            "GET",
            parts.path,
            headers={
                "Accept": "text/html",
                "Accept-Encoding": "gzip",
                "User-Agent": "qv7n-42xk/1.0",
            },
        )
        res = conn.getresponse()
        if res.status != 200:
            loc = urljoin(key, res.getheader("Location", "")) if 300 <= res.status < 400 else key
            return res.status, loc, ""
        return res.status, key, read_html(res, record)
    finally:
        conn.close()


def evaluate(key, status, location, html):
    owner, code = target(key)
    doc = Document(html)
    state = status_of(location, status, " ".join(doc.text), False)
    if state != "ok":
        return {"status": state}
    if status != 200 or location != key:
        return {"status": "redirect"}
    if not html or not code:
        return {"status": "unverified"}
    return metrics(doc, owner, code, initial=doc)


class Reader:
    def __init__(self, fetch=read_once, *, interval=1, clock=time.monotonic, sleep=time.sleep):
        self.interval = interval
        self.volume = Counter()
        self.fetch = partial(read_once, record=self._record) if fetch is read_once else fetch
        self.lock = threading.Lock()
        self.clock = clock
        self.sleep = sleep
        self.start = self.clock()
        self.local = threading.local()
        self.halt = None
        self.calls = 0
        self.codes = Counter()
        self.issues = Counter()
        self.consecutive = 0

    def _record(self, encoding, wire, expanded):
        with self.lock:
            self.volume[encoding] += 1
            self.volume["wire_bytes"] += wire
            self.volume["expanded_bytes"] += expanded

    def read(self, key):
        self.sleep(max(0, getattr(self.local, "available", 0) - self.clock()))
        with self.lock:
            if self.clock() - self.start > 2480 and self.halt is None:
                self.halt = "time_budget"
            if self.halt:
                return {"status": "not_attempted"}
            self.calls += 1
        try:
            response = self.fetch(key)
            with self.lock:
                self.codes[response[0]] += 1
            row = evaluate(key, *response)
        except (OSError, http.client.HTTPException):
            row = {"status": "transient"}
        except (ValueError, RecursionError, UnicodeError):
            row = {"status": "reader_error"}
        finally:
            self.local.available = self.clock() + self.interval
        with self.lock:
            state = row["status"]
            if state == "mismatch":
                # Aggregate a fixed parser category only, never a foreign address.
                self.issues[row.pop("issue", "other")] += 1
            # A verified document may legitimately omit its public counter.
            # Missing is a terminal result, not a failed fetch or an invitation to retry.
            if state in ("ok", "missing"):
                self.consecutive = 0
            else:
                self.consecutive += 1
            if state in GATES:
                self.halt = state
            elif self.consecutive >= 6 and not self.halt:
                # Keep the original sixth failure for diagnosis while still stopping.
                self.halt = "reader_error"
        return row


def process(config, save, reader=None):
    items = expand_groups(config["groups"])
    parallel = config.get("parallel", 1)
    if type(parallel) is not int or not 1 <= parallel <= PARALLEL:
        raise ValueError("invalid parallelism")
    if reader is None:
        require_hosted()
        reader = Reader()
    base = dict(mode="batch", run=os.environ["GITHUB_RUN_ID"], version=os.environ["GITHUB_SHA"])

    def checkpoint(rows, report=None):
        final = report is not None
        counts = dict(Counter(x["status"] for x in rows))
        data = dict(readings=rows, status=counts, http=dict(reader.codes))
        if final:
            data["issues"] = dict(reader.issues)
            data["volume"] = dict(reader.volume)
            data["metrics"] = dict(report.summary(), requests=reader.calls, stop=reader.halt)
        save(
            dict(
                base,
                completed=final,
                elapsed=round(reader.clock() - reader.start, 3),
                requests=reader.calls,
                responses=sum(reader.codes.values()),
                halt=reader.halt,
                data=data,
            )
        )

    with tempfile.TemporaryDirectory() as tmp, journal(Path(tmp) / "state") as db:
        checkpoint([])
        report = collect(
            items, reader.read, db, parallel=parallel, on_row=checkpoint, checkpoint_every=25
        )
        checkpoint(report.rows, report)
