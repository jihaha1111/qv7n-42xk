"""Deduplicate before partitioning, with one writer and a restartable item journal."""

from __future__ import annotations

import fcntl
import json
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .discovery import GATES
from .model import integer, target, url

CAP = 20


def workers(n):
    if type(n) is not int or not 1 <= n <= CAP:
        raise ValueError("worker count must be 1..20")
    return n


def unique(items):
    ids = {}
    for raw in items:
        owner, code = target(raw)
        if not code:
            raise ValueError("post expected")
        if ids.setdefault(code, owner) != owner:
            raise ValueError("conflicting authors")
    return [url(user, code) for code, user in ids.items()]


def split(items, count, cost):
    """Greedy largest-first scheduling with stable tie-breaking."""
    buckets = [[] for _ in range(min(workers(count), len(items)))]
    load = [0] * len(buckets)
    for item in sorted(items, key=lambda x: (-cost(x), x)):
        k = min(range(len(load)), key=lambda i: (load[i], i))
        buckets[k].append(item)
        load[k] += max(1, cost(item))
    return buckets


@contextmanager
def journal(path):
    dbpath = Path(path)
    dbpath.parent.mkdir(parents=True, exist_ok=True)
    with open(str(dbpath) + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = sqlite3.connect(dbpath)
        try:
            db.execute(
                "CREATE TABLE IF NOT EXISTS readings (key TEXT PRIMARY KEY, ts REAL, payload TEXT)"
            )
            yield db
        finally:
            db.close()


@dataclass
class Report:
    total: int
    distinct: int
    calls: int = 0
    cached: int = 0
    retries: int = 0
    stop: str | None = None
    rows: list[dict] = field(default_factory=list)

    def summary(self):
        return {
            "total": self.total,
            "distinct": self.distinct,
            "duplicates": self.total - self.distinct,
            "cached": self.cached,
            "requests": self.calls,
            "retries": self.retries,
            "ok": sum(r["status"] == "ok" for r in self.rows),
            "stop": self.stop,
        }


def collect(
    items,
    fetch: Callable,
    db,
    *,
    parallel=1,
    ttl=1800,
    retry=0,
    clock=time.time,
    on_row=None,
    checkpoint_every=1,
):
    """Retry transient failures only. All live sessions run sequentially."""
    workers(parallel)
    if type(checkpoint_every) is not int or checkpoint_every < 1:
        raise ValueError("invalid checkpoint stride")
    if ttl < 0 or retry not in (0, 1):
        raise ValueError("invalid cache or retry policy")
    items = list(items)
    urls = unique(items)
    report = Report(len(items), len(urls))
    known = {}
    todo = []
    now = clock()
    for key in urls:
        row = db.execute("SELECT ts,payload FROM readings WHERE key=?", (key,)).fetchone()
        if row and 0 <= now - row[0] < ttl:
            known[key] = dict(json.loads(row[1]), reused=True)
            report.cached += 1
        else:
            todo.append((key, 0))

    def accept(key, r, attempt):
        if r.get("status") in GATES:
            report.stop = r["status"]
        if r.get("status") == "transient" and attempt < retry and not report.stop:
            todo.append((key, attempt + 1))
            return
        if r.get("status") == "ok" and (
            integer(r.get("views")) is None or (r.get("user"), r.get("code")) != target(key)
        ):
            r = {"status": "invalid"}
        ts = clock()
        filtered = {
            k: v
            for k, v in r.items()
            if k
            in (
                "status",
                "likes",
                "reposts",
                "quotes",
                "shares",
                "reshares",
                "replies",
                "views",
                "approx",
                "basis",
            )
        }
        u, c = target(key)
        value = dict(filtered, user=u, code=c, url=key, measured=ts, reused=False)
        if r["status"] == "ok":
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO readings VALUES(?,?,?)", (key, ts, json.dumps(value))
                )
        known[key] = value
        if on_row and len(known) % checkpoint_every == 0:
            on_row([known[k] for k in urls if k in known])

    def run(key):
        try:
            return fetch(key)
        except (TimeoutError, ConnectionError):
            return {"status": "transient"}

    def next_task():
        key, attempt = todo.popleft()
        report.calls += 1
        report.retries += attempt
        return key, attempt

    from collections import deque

    todo = deque(todo)
    if parallel == 1:
        # Playwright owns the current thread.
        while todo and not report.stop:
            key, attempt = next_task()
            accept(key, run(key), attempt)
    else:
        pending = {}
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            while pending or (todo and not report.stop):
                while todo and len(pending) < parallel and not report.stop:
                    key, attempt = next_task()
                    pending[pool.submit(run, key)] = (key, attempt)
                for future in wait(pending, return_when=FIRST_COMPLETED).done:
                    key, attempt = pending.pop(future)
                    accept(key, future.result(), attempt)
    report.rows = [
        known.get(
            k, {"status": "not_attempted", "url": k, "user": target(k)[0], "code": target(k)[1]}
        )
        for k in urls
    ]
    return report
