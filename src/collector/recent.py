"""Single-use hosted bridge. No inputs, responses or exception details on stdout."""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import time
from contextlib import closing
from urllib.parse import unquote, urlsplit

from . import worker
from .direct import read_html
from .model import target, url

START = 1798329600000  # 2026-12-27 00:00 UTC
END = 1798588800000  # 2026-12-30 00:00 UTC, exclusive
CRON = "4,14,24,34,44,54 * 27-29 12 *"


def check(condition):
    if not condition:
        raise ValueError


def now():
    return time.time_ns() // 1_000_000


def remaining(until):
    t = now()
    if not START <= t < min(until, END):
        raise worker.Expired
    return min(15, (min(until, END) - t) / 1000)


def hosted():
    env = os.environ
    required = {
        "GITHUB_ACTIONS": "true",
        "HOST_CLASS": "github-hosted",
        "RUNNER_OS": "Linux",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_REPOSITORY_ID": "1500950573",
    }
    check(sys.platform == "linux" and all(env.get(k) == v for k, v in required.items()))
    repo = env["GITHUB_REPOSITORY"]
    check(env["GITHUB_ACTOR"] == env["GITHUB_REPOSITORY_OWNER"] == repo.split("/")[0])
    check(env["GITHUB_WORKFLOW_REF"] == repo + "/.github/workflows/recent.yml@refs/heads/main")
    event = env["GITHUB_EVENT_NAME"]
    check(event == "workflow_dispatch" or (event == "schedule" and env["SCHEDULE"] == CRON))
    check(re.fullmatch(r"[1-9][0-9]*", env["GITHUB_RUN_ID"]))
    check(re.fullmatch(r"[0-9a-f]{40}", env["GITHUB_SHA"]))
    remaining(END)


def connect(parts, until):
    hosted()
    return http.client.HTTPSConnection(parts.hostname, port=parts.port, timeout=remaining(until))


def fetch(link, until):
    parts = urlsplit(link)
    check(link == url(*target(link)))
    with closing(connect(parts, until)) as conn:
        conn.connect()
        conn.auto_open = 0
        remaining(until)
        conn.request(
            "GET",
            parts.path,
            headers={
                "Accept": "text/html",
                "Accept-Encoding": "gzip",
                "User-Agent": "qv7n-42xk/1.0",
            },
        )
        r = conn.getresponse()
        if r.status in (401, 403, 429) or r.headers.get_all("Retry-After", []):
            raise worker.Limited
        if 300 <= r.status < 400 and worker.GATE_PATH.search(
            unquote(r.getheader("Location") or "")
        ):
            raise worker.Limited
        if r.status != 200:
            raise worker.Unverified
        html = read_html(r)
        if not html or "\ufffd" in html:
            raise worker.Unverified
        return html


def post(endpoint, token, message, until):
    check(endpoint.isascii() and all(32 < ord(c) < 127 for c in endpoint) and "\\" not in endpoint)
    parts = urlsplit(endpoint)
    check(
        parts.scheme == "https" and parts.hostname and parts.username is None and not parts.fragment
    )
    check(parts.path.startswith("/") and not parts.path.startswith("//"))
    check(token.isascii() and all(32 < ord(c) < 127 for c in token) and token)
    path = parts.path + ("?" + parts.query if parts.query else "")
    body = worker.encode(message)
    with closing(connect(parts, until)) as conn:
        conn.connect()
        conn.auto_open = 0
        remaining(until)
        conn.request(
            "POST",
            path,
            body=body,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
        )
        response = conn.getresponse()
        check(response.status == 200 and not response.headers.get_all("Retry-After", []))
        raw = response.read(worker.MAX_LINE + 1)
        check(len(raw) <= worker.MAX_LINE)
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=worker.unique_fields)
    check(isinstance(data, dict))
    return data


def exchange(send, read):
    hosted()
    meta = dict(run=os.environ["GITHUB_RUN_ID"], sha=os.environ["GITHUB_SHA"])
    reply = send(dict(op="claim", **meta), END)
    if reply["state"] in ("idle", "probe", "closed"):
        return
    check(reply["state"] == "ready")
    batch, until = reply["batch"], reply["until"]
    check(isinstance(batch, str) and 0 < len(batch) <= 512)
    check(type(until) is int and isinstance(reply["jobs"], list) and 1 <= len(reply["jobs"]) <= 20)
    remaining(until)

    def reader(link):
        remaining(until)
        return read(link, until)

    result = worker.run({"v": reply["v"], "jobs": reply["jobs"]}, reader=reader)
    remaining(until)
    ack = send(dict(op="receive", batch=batch, **meta, **result), until)
    check(ack.get("state") == "accepted")


def main():
    try:
        hosted()
        endpoint = os.environ.pop("RECENT_URL")
        token = os.environ.pop("RECENT_TOKEN")
        exchange(lambda data, until: post(endpoint, token, data, until), fetch)
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(main())
