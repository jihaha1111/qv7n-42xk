"""Single-use hosted bridge. No inputs, responses or exception details on stdout."""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import sys
import time
import zlib
from contextlib import closing
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import urlsplit

from . import worker
from .access_evidence import gate_route
from .direct import MAX_BYTES, read_html
from .model import HOSTS, ORIGIN, target, url

START = 1798329600000  # 2026-12-27 00:00 UTC
END = 1799074800000  # 2027-01-04 15:00 UTC, exclusive. Server sets the shorter trial.
SLOT_GRACE = 20 * 60_000
PROOF_AGE = 6 * 3_600_000


def check(condition):
    if not condition:
        raise ValueError


def now():
    return time.time_ns() // 1_000_000


def checked_now(until):
    t = now()
    if not START <= t < min(until, END):
        raise worker.Expired
    return t


def remaining(until):
    t = checked_now(until)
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
    check(event == "workflow_dispatch")
    check(re.fullmatch(r"[1-9][0-9]*", env["GITHUB_RUN_ID"]))
    check(re.fullmatch(r"[0-9a-f]{40}", env["GITHUB_SHA"]))
    remaining(END)


def connect(parts, until):
    hosted()
    return http.client.HTTPSConnection(parts.hostname, port=parts.port, timeout=remaining(until))


def http_second(value):
    if not re.fullmatch(r"[A-Z][a-z]{2}, [0-9]{2} [A-Z][a-z]{2} [0-9]{4} [0-9:]{8} GMT", value):
        raise ValueError
    stamp = parsedate_to_datetime(value)
    if format_datetime(stamp, usegmt=True) != value:
        raise ValueError
    return int(stamp.timestamp())


def wait_hint(headers):
    """Summarize one delay or canonical HTTP date without keeping the header."""
    values = headers.get_all("Retry-After", [])
    if not values:
        return "absent", None
    if len(values) != 1 or not isinstance(values[0], str):
        return "invalid", None
    value = values[0].strip(" \t")
    if re.fullmatch("[0-9]+", value):
        digits = value.lstrip("0") or "0"
        if len(digits) <= 10 and int(digits) <= worker.MAX_WAIT:
            return "seconds", int(digits)
    else:
        try:
            target_time = http_second(value)
            dates = headers.get_all("Date", [])
            if len(dates) > 1:
                return "invalid", None
            # A runner ahead of the origin must not shorten its requested wait.
            base = now() // 1000
            if dates:
                base = min(base, http_second(dates[0].strip(" \t")))
            delay = max(0, target_time - base)
            if delay <= worker.MAX_WAIT:
                return "date", delay
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return "invalid", None


def valid_framing(headers):
    """Check the response boundary before trusting a bounded read."""
    lengths = headers.get_all("Content-Length", [])
    transfer = headers.get_all("Transfer-Encoding", [])
    if transfer:
        return not lengths and len(transfer) == 1 and transfer[0].strip().lower() == "chunked"
    return not lengths or (
        len(lengths) == 1 and re.fullmatch(r"[0-9]{1,20}", lengths[0].strip()) is not None
    )


def redirect_kind(locations, link):
    """Classify a halted response. Never resolve an ambiguous reference or visit it."""
    if not locations:
        return "absent"
    if len(locations) != 1:
        return "multiple"
    raw = locations[0]
    if not isinstance(raw, str) or len(raw) > 4096:
        return "malformed"
    raw = raw.strip(" \t")
    if (
        not raw
        or not re.fullmatch(r"[A-Za-z0-9._~:/?#\[\]@!$&'()*+;=%-]+", raw)
        or re.search(r"%(?![0-9a-fA-F]{2})", raw)
        or raw.startswith("///")
    ):
        return "malformed"
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("/"):
        raw = ORIGIN + raw
    try:
        parts = urlsplit(raw)
        if not parts.scheme and not parts.netloc:
            return "other_route"
        if (
            parts.scheme not in ("https", "http")
            or not parts.hostname
            or parts.username is not None
            or parts.netloc.endswith(":")
            or parts.port == 0
            or "%" in parts.netloc
        ):
            return "malformed"
    except ValueError:
        return "malformed"
    if parts.hostname not in HOSTS:
        return "external"
    # Require a complete, explicit route. Query, fragment, port, dot segments
    # and encoded path components cannot establish the identity of a resource.
    if (
        parts.scheme != "https"
        or parts.port is not None
        or "?" in raw
        or "#" in raw
        or not re.fullmatch(r"/@[a-zA-Z0-9_.]+(?:/post/[a-zA-Z0-9_-]+)?/?", parts.path)
    ):
        return "other_route"
    try:
        return "same_target" if target(raw) == target(link) else "other_target"
    except ValueError:
        return "other_route"


def mixed_access(headers, *, redirect=False):
    # Exclude the exact profile path from free-text matching. A username can
    # contain words like "login". Other ambiguous hints veto both exceptions.
    return any(
        re.search(
            r"auth|challenge|captcha|checkpoint|log[-_ ]?in|sign[-_ ]?in|mitigated|blocked|"
            r"denied|suspended|consent|verif|two[-_ ]?factor|[2m]fa\b|password|forbidden|"
            r"access[-_ ]?(?:restricted|required)|account[-_ ]?locked|[\r\n]",
            k + " " + str(v),
            re.I,
        )
        for k, v in headers.items()
        if not (redirect and k.lower() == "location")
    )


def simple_rate_response(response):
    """Positive evidence only. Never visit another location or parse a site document."""
    h = response.headers
    if (
        h.defects
        or not valid_framing(h)
        or response.reason.lower() not in ("", "too many requests")
        or any(
            h.get_all(k)
            for k in ("Location", "Refresh", "Transfer-Encoding", "Trailer", "Set-Cookie")
        )
        or mixed_access(h)
    ):
        return False
    # A missing boundary, duplicate length or unread trailer might hide
    # additional instructions. Bound compressed and decoded bytes separately.
    lengths = h.get_all("Content-Length", [])
    encodings = h.get_all("Content-Encoding", ["identity"])
    if len(lengths) != 1 or len(encodings) != 1 or len(h.get_all("Content-Type", [])) > 1:
        return False
    length = int(lengths[0])
    encoding = encodings[0].strip().lower()
    if not length:
        return encoding == "identity"
    if (
        length > 4096
        or encoding not in ("identity", "gzip")
        or not h.get_all("Content-Type")
        or not re.fullmatch(
            r'(?:text/plain|application/json)(?:[ \t]*;[ \t]*charset=(?:utf-8|us-ascii|"utf-8"|"us-ascii"))?',
            h["Content-Type"].strip(" \t"),
            re.I | re.ASCII,
        )
    ):
        return False
    body = response.read(length)
    if len(body) != length:
        return False
    if encoding == "gzip":
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        body = decoder.decompress(body, 4097)
        if not decoder.eof or decoder.unused_data or len(body) > 4096:
            return False
    if h.get_content_type() == "application/json":
        # A single literal code only. No nested or duplicate keys, HTML,
        # arbitrary messages or extra fields carrying a different instruction.
        return (
            re.fullmatch(
                rb'[ \r\n\t]*\{[ \r\n\t]*"(?:error|message)"[ \r\n\t]*:[ \r\n\t]*'
                rb'"rate_limit_exceeded"[ \r\n\t]*\}[ \r\n\t]*',
                body,
            )
            is not None
        )
    return body.strip().lower() in (
        b"too many requests",
        b"429 too many requests",
        b"rate limit exceeded",
    )


class AuthorProfileRedirect(worker.OtherRedirect):
    """Uncertain unless the scheduler also attests to independent recent access."""

    def __init__(self, *, exact=True, review=False):
        super().__init__(http=302, kind="other_target" if exact else "other_route")
        self.exact = exact
        self.review = review


def exact_author_profile(link, locations, headers):
    if (
        len(locations) != 1
        or not isinstance(locations[0], str)
        or headers.defects
        or headers.get_all("Refresh")
        or headers.get_all("Trailer")
        or mixed_access(headers, redirect=True)
        or any(
            re.search(r"rate[-_ ]?limit|too[-_ ]?many[-_ ]?requests", k + " " + str(v), re.I)
            for k, v in headers.items()
            if k.lower() != "location"
        )
        or not valid_framing(headers)
    ):
        return False
    owner, code = target(link)
    if not code:
        return False
    profile = url(owner)
    path = profile.removeprefix(ORIGIN)
    return locations[0] in (profile, profile + "/", path, path + "/")


def reviewable_profile(link, locations, headers):
    """An optional hint for an independent check. Never follow or return the URL."""
    if len(locations) != 1 or not isinstance(locations[0], str) or len(locations[0]) > 256:
        return False
    # Do not inspect a redirect document or assume an unframed response is empty.
    if headers.get_all("Content-Length") != ["0"]:
        return False
    cache = r"(?:no-cache|no-store|private|must-revalidate|max-age=[0-9]+|s-maxage=[0-9]+)"
    allowed = {
        "content-length": "0",
        "cache-control": rf"{cache}(?:, *{cache})*",
        "pragma": "no-cache",
        "content-type": r"text/(?:html|plain)(?:; *charset=utf-8)?",
        "connection": r"close|keep-alive",
        "vary": r"accept-encoding",
        "strict-transport-security": r"max-age=[0-9]+(?:; *includesubdomains)?(?:; *preload)?",
        "x-content-type-options": "nosniff",
        "x-frame-options": "deny|sameorigin",
        "referrer-policy": "no-referrer|same-origin|strict-origin-when-cross-origin",
    }
    names = [k.lower() for k in headers.keys()]
    if len(names) != len(set(names)):
        return False
    for key, value in headers.items():
        key = key.lower()
        if key == "location":
            continue
        if key in ("date", "expires"):
            try:
                http_second(value)
            except (ValueError, TypeError, OverflowError, OSError):
                return False
            continue
        if key not in allowed or not re.fullmatch(allowed[key], value, re.ASCII | re.I):
            return False
    # Exact origin and owner, literal path, no opaque values or URL normalization.
    match = re.fullmatch(
        r"([^?#]+)(?:\?utm_source=(?:threads|instagram)(?:&utm_medium=(?:social|share))?)?"
        r"(?:#(?:top|profile))?",
        locations[0],
    )
    return bool(match and exact_author_profile(link, [match[1]], headers))


def recent_access(proof, claimed, observed):
    # The authenticated scheduler binds both observations to this author and
    # experiment, excludes this post and rechecks them when receiving the row.
    return (
        type(proof) is dict
        and proof.keys() == {"profileAt", "otherAt"}
        and claimed <= observed
        and all(
            type(t) is int and max(START, observed - PROOF_AGE) <= t <= claimed
            for t in proof.values()
        )
    )


def fetch(link, until, *, on_attempt=None):
    parts = urlsplit(link)
    check(link == url(*target(link)))
    with closing(connect(parts, until)) as conn:
        # Only these failures happen before request() can send any GET bytes.
        # Never retry here. A timeout in send/read is an unknown access state.
        try:
            conn.connect()
        except TimeoutError:
            raise worker.PreSendTransient from None
        except socket.gaierror as exc:
            if exc.errno == socket.EAI_AGAIN:
                raise worker.PreSendTransient from None
            raise
        conn.auto_open = 0
        remaining(until)
        if on_attempt is not None:
            on_attempt()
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
        retry, seconds = wait_hint(r.headers)
        if r.status in (401, 403, 429):
            stop = worker.Limited(f"http_{r.status}", retry, seconds, http=r.status)
            if r.status == 429 and retry in ("absent", "seconds", "date"):
                try:
                    if simple_rate_response(r):
                        # The server alone owns the wait, attempt cap and next assignment.
                        stop.fields["retryEligible"] = True
                except (
                    AttributeError,
                    OSError,
                    ValueError,
                    TypeError,
                    http.client.HTTPException,
                    zlib.error,
                ):
                    # A broken hint/body must not downgrade an observed HTTP stop.
                    pass
            raise stop
        if 300 <= r.status < 400:
            locations = r.headers.get_all("Location", [])
            routes = locations + r.headers.get_all("Refresh", [])
            signals = {gate_route(v.strip(" \t")) for v in routes if isinstance(v, str)}
            for reason in ("redirect_limit", "redirect_auth", "redirect_login"):
                if reason in signals:
                    raise worker.Limited(reason, retry, seconds, http=r.status)
            if r.headers.get_all("WWW-Authenticate") or r.headers.get_all("Proxy-Authenticate"):
                raise worker.Limited("redirect_auth", retry, seconds, http=r.status)
            if retry == "absent":
                if r.status == 302 and getattr(r, "reason", "").lower() in (
                    "",
                    "found",
                    "moved temporarily",
                ):
                    exact = exact_author_profile(link, locations, r.headers)
                    review = reviewable_profile(link, locations, r.headers)
                    if exact or review:
                        raise AuthorProfileRedirect(exact=exact, review=review)
                raise worker.OtherRedirect(http=r.status, kind=redirect_kind(locations, link))
        if retry != "absent":
            raise worker.Limited("retry_header", retry, seconds, http=r.status)
        if r.status not in (200, 404, 410):
            raise worker.OtherResponse(http=r.status)
        if not valid_framing(r.headers) or (getattr(r, "length", None) or 0) > MAX_BYTES:
            raise worker.Unverified("html_invalid", http=r.status)
        try:
            html = read_html(r)
        except (OSError, http.client.HTTPException):
            raise worker.IncompleteRead(http=r.status) from None
        # HTTPResponse.read(limit) can return a valid-looking prefix without
        # raising IncompleteRead, even when Content-Length promises more.
        if (
            getattr(r, "length", None) not in (None, 0)
            and r.headers.get_content_type() == "text/html"
            and (r.getheader("Content-Encoding") or "identity").strip().lower()
            in ("gzip", "identity")
        ):
            raise worker.IncompleteRead(http=r.status)
        if not html or "\ufffd" in html:
            if r.status != 200:
                raise worker.OtherResponse(http=r.status)
            raise worker.Unverified("html_invalid", http=r.status)
        return worker.Received(r.status, html)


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
        check(valid_framing(response.headers))
        raw = response.read(worker.MAX_LINE + 1)
        check(len(raw) <= worker.MAX_LINE and getattr(response, "length", None) in (None, 0))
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
    claimed = checked_now(until)

    attempts = 0
    isolated = False
    candidate = None

    def reader(link, job):
        nonlocal isolated, candidate
        prior = attempts

        def check_slot():
            t = checked_now(until)
            if job["kind"] == "views":
                due = job["at"] + job["slot"] * 3_600_000
                if t < due:
                    raise worker.Unverified("time_mismatch")
                if t > due + SLOT_GRACE:
                    raise worker.SlotExpired(t)

        def count_get():
            nonlocal attempts
            # A slow handshake can cross the boundary. Never classify the
            # response as skipped once the GET has started.
            check_slot()
            attempts += 1

        check_slot()
        try:
            return read(link, until, on_attempt=count_get)
        except AuthorProfileRedirect as redirect:
            observed = checked_now(until)
            if (
                job["kind"] == "views"
                and not isolated
                and attempts == prior + 1
                and 0 <= observed - job["at"] - job["slot"] * 3_600_000 <= SLOT_GRACE
            ):
                proof = recent_access(job.get("authorProof"), claimed, observed)
                if redirect.exact and proof:
                    # The existing individual hold requires a bare profile and both proofs.
                    isolated = True
                    raise worker.PostRedirect(observed) from None
                if redirect.review and ("authorProof" not in job or proof):
                    candidate = job
            raise

    result = worker.run(
        {"v": reply["v"], "jobs": reply["jobs"]},
        reader=reader,
        clock=lambda: now() / 1000,
        scheduled=True,
    )
    rows = result["results"]
    if rows and rows[-1]["status"] in ("limited", "uncertain"):
        stop = rows[-1]
        stop["getAttempts"] = attempts
        if (
            candidate is not None
            and candidate is reply["jobs"][len(rows) - 1]
            and all(stop.get(k) == candidate[k] for k in ("id", "user", "at", "code"))
            and stop["status"] == "uncertain"
            and stop.get("stopReason") == "redirect_other"
            and stop.get("httpStatus") == 302
            and stop.get("retryAfter") == "absent"
            and stop.get("redirectKind") in ("other_target", "other_route")
            and claimed <= stop["observedAt"] < min(until, END)
            and 0
            <= stop["observedAt"] - candidate["at"] - candidate["slot"] * 3_600_000
            <= SLOT_GRACE
            and attempts == len(rows)
            and all(r["status"] in ("ok", "missing") for r in rows[:-1])
        ):
            stop["crossCheck"] = True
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
