"""Real stdlib HTTP parsers over BytesIO only, with no sockets or network."""

import gzip
import http.client
import io
import json
from types import SimpleNamespace

import pytest

from collector import recent, worker
from collector.model import url

NOW = recent.START + 1_000_000
DEADLINE = NOW + 5_000
USER, CODE = "fixture", "MockPost"
TARGET = url(USER, CODE)
POST = dict(
    code=CODE,
    taken_at=(NOW - 21_600_000) // 1000,
    user={"username": USER},
    text_post_app_info={"is_reply": False},
    public_view_count=0,
)
BODY = (
    f'<link rel="canonical" href="{TARGET}">' + "<script>" + json.dumps(POST) + "</script>"
).encode()
JOBS = [
    dict(kind="views", id="one", user=USER, code=CODE, at=POST["taken_at"] * 1000, slot=6),
    dict(kind="profile", id="two", user=USER),
]


def frame(monkeypatch, raw, headers, status=200, mime="text/html"):
    # Using a real HTTPResponse matters: a bounded read can succeed on a short body.
    data = f"HTTP/1.1 {status} Test\r\nContent-Type: {mime}\r\n".encode()
    data += b"".join(f"{k}: {v}\r\n".encode() for k, v in headers) + b"\r\n" + raw
    wire = SimpleNamespace(makefile=lambda *args: io.BytesIO(data))
    msg = http.client.HTTPResponse(wire)
    msg.begin()
    calls = []
    conn = SimpleNamespace(
        connect=lambda: None,
        request=lambda method, *a, **k: calls.append(method),
        close=msg.close,
        getresponse=lambda: msg,
    )
    monkeypatch.setattr(recent, "connect", lambda *args: conn)
    monkeypatch.setattr(recent, "now", lambda: NOW)
    return calls


def get(monkeypatch, raw, headers, status=200, include_next=False):
    calls = frame(monkeypatch, raw, headers, status)
    started = []
    rows = worker.run(
        dict(v=1, jobs=JOBS if include_next else JOBS[:1]),
        reader=lambda link: recent.fetch(link, DEADLINE, on_attempt=lambda: started.append(True)),
        clock=lambda: NOW / 1000,
    )["results"]
    assert calls == ["GET"] and started == [True] and len(rows) == 1
    return rows[0]


@pytest.mark.parametrize("status", [200, 404, 410])
@pytest.mark.parametrize("encoding", ["identity", "gzip"])
@pytest.mark.parametrize("raw", [b"", BODY])
def test_short_transfer_stops_before_another_read(monkeypatch, status, encoding, raw):
    data = gzip.compress(raw) if encoding == "gzip" else raw
    headers = [("Content-Length", len(data) + 12), ("Content-Encoding", encoding)]
    r = get(monkeypatch, data, headers, status, include_next=True)
    assert r["status"] == "uncertain" and r["stopReason"] == "transport"
    assert r["httpStatus"] == status and "views" not in r and "itemReason" not in r


@pytest.mark.parametrize(
    "headers",
    [
        [("Content-Length", len(BODY)), ("Content-Length", len(BODY) + 1)],
        [("Content-Length", len(BODY)), ("Content-Length", len(BODY))],
        [("Content-Length", len(BODY)), ("Transfer-Encoding", "chunked")],
        [("Content-Length", "not-a-number")],
        [("Content-Length", "-2")],
        [("Transfer-Encoding", "unrecognized")],
        [("Content-Length", recent.MAX_BYTES + 1)],
    ],
)
def test_invalid_framing_must_not_be_used(monkeypatch, headers):
    row = get(monkeypatch, BODY, headers, include_next=True)
    assert row["status"] == "uncertain" and row["stopDetail"] == "html_invalid"
    assert row["httpStatus"] == 200 and "views" not in row


@pytest.mark.parametrize("status", [401, 403, 429])
def test_http_limit_has_priority(monkeypatch, status):
    row = get(monkeypatch, BODY, [("Content-Length", "bad"), ("Retry-After", "8")], status, True)
    assert row["status"] == "limited" and row["stopReason"] == f"http_{status}"
    assert row["retrySeconds"] == 8 and row["httpStatus"] == status


@pytest.mark.parametrize("encoding", ["gzip", "identity", "close", "chunked"])
def test_valid_transfer_keeps_observed_zero(monkeypatch, encoding):
    data = gzip.compress(BODY) if encoding == "gzip" else BODY
    if encoding == "chunked":
        headers = [("Transfer-Encoding", "chunked")]
        data = f"{len(data):x}\r\n".encode() + data + b"\r\n0\r\n\r\n"
    elif encoding == "close":
        headers = [("Connection", "close")]
    else:
        headers = [("Content-Length", len(data)), ("Content-Encoding", encoding)]
    row = get(monkeypatch, data, headers)
    assert row["status"] == "ok" and row["views"] == 0 and row["approx"] is False


def test_short_chunk_is_unknown_transport(monkeypatch):
    data = f"{len(BODY) + 12:x}\r\n".encode() + BODY
    row = get(monkeypatch, data, [("Transfer-Encoding", "chunked")], include_next=True)
    assert row["status"] == "uncertain" and row["stopReason"] == "transport"


@pytest.mark.parametrize("op", ["claim", "receive"])
def test_partial_assignment_or_receipt_must_fail_closed(monkeypatch, op):
    raw = b'{"state":"ready"}' if op == "claim" else b'{"state":"accepted"}'
    calls = frame(monkeypatch, raw, [("Content-Length", len(raw) + 5)], mime="application/json")
    with pytest.raises(ValueError):
        recent.post("https://example.invalid/synthetic", "dummy", dict(op=op), DEADLINE)
    assert calls == ["POST"]
