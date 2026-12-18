import json

import pytest

from collector.direct import Reader, evaluate, expand_groups, process
from collector.model import target, url
from collector.sample import OWNER, doc, post

KEY = url(OWNER, "S00000")


@pytest.mark.parametrize(
    "groups",
    [
        {},
        [],
        {OWNER: []},
        {OWNER: "abc"},
        {OWNER: [0]},
        {"bad/no": ["abc"]},
        {OWNER: ["xxx"], "sample02": ["xxx"]},
        {OWNER: ["xxx/abc"]},
        {OWNER: ["xxx"] * 2501},
    ],
)
def test_scope(groups):
    with pytest.raises(ValueError):
        expand_groups(groups)


@pytest.mark.parametrize(
    ("status", "uri", "html", "reason"),
    [
        (429, KEY, "", "rate_limited"),
        (403, KEY, "", "blocked"),
        (302, "https://www.threads.com/login/", "", "login"),
        (301, KEY, "", "redirect"),
        (404, KEY, "", "unavailable"),
        (200, KEY, "unusual traffic", "challenge"),
        (200, KEY, "15 views", "unverified"),
        (200, KEY, doc(dict(post(0), user={"username": "wrong"}, view_count=9)), "mismatch"),
        (
            200,
            KEY,
            '<link rel="canonical" href="'
            + KEY
            + '">'
            + doc(dict(post(0), caption={"text": "22 views"}))
            + "22 views",
            "missing",
        ),
    ],
)
def test_status(status, uri, html, reason):
    row = evaluate(KEY, status, uri, html)
    assert row["status"] == reason and "views" not in row


def test_positive():
    row = evaluate(KEY, 200, KEY, doc(dict(post(0), public_view_count=0)))
    assert row["status"] == "ok" and row["views"] == 0 and row["approx"] is False
    row = evaluate(
        KEY,
        200,
        KEY,
        '<link rel="canonical" href="' + KEY + '"><meta name="description" content="1.3K views">',
    )
    assert row["views"] == 1300 and row["approx"]


def fake(monkeypatch, fn, parallel=1, n=32):
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_SHA", "123")
    out = []
    process(
        dict(groups={OWNER: ["S00000"] + [post(i)["code"] for i in range(n)]}, parallel=parallel),
        out.append,
        Reader(fn, interval=0),
    )
    return out


def test_cached_order_privacy(monkeypatch):
    def respond(key):
        i = int(target(key)[1][1:])
        return 200, key, doc(dict(post(i), public_view_count=i))

    pages = fake(monkeypatch, respond, 2)
    rows = pages[-1]["data"]["readings"]
    assert len(pages[1]["data"]["readings"]) == 25 and len(rows) == 32
    assert [r["views"] for r in rows] == list(range(32))
    assert pages[-1]["data"]["metrics"]["duplicates"] == 1
    assert pages[-1]["requests"] == pages[-1]["responses"] == 32
    assert "Fixture" not in json.dumps(pages)


def test_stop(monkeypatch):
    r = fake(monkeypatch, lambda key: (429, key, ""))[-1]
    assert (
        r["requests"] == 1
        and r["halt"] == "rate_limited"
        and r["data"]["status"]["not_attempted"] == 31
    )


def test_cap(monkeypatch):
    def timeout(_):
        raise TimeoutError

    r = fake(monkeypatch, timeout)[-1]
    assert r["requests"] == 6 and r["halt"] == "reader_error"
    with pytest.raises(ValueError):
        fake(monkeypatch, timeout, 3)


@pytest.mark.parametrize(
    ("other", "issue"),
    [
        ("https://invalid.example/path", "invalid_location"),
        (KEY.split("/post/")[0], "profile_location"),
        (url(OWNER, "other01"), "different_key"),
        (url("another01", "S00000"), "different_owner"),
    ],
)
def test_identity_categories(other, issue):
    html = f'<link rel="canonical" href="{other}">10 views'
    row = evaluate(KEY, 200, KEY, html)
    assert row["status"] == "mismatch" and row["issue"] == issue
    assert "views" not in row and other not in row.values()


def test_issues_are_counts_and_stop_is_lossless(monkeypatch):
    def mismatch(key):
        row = dict(post(0), code=target(key)[1], user={"username": "outside_83"}, view_count=12)
        return 200, key, doc(row)

    r = fake(monkeypatch, mismatch)[-1]
    assert r["halt"] == "reader_error" and r["requests"] == 6
    assert r["data"]["issues"] == {"conflicting_record": 6}
    assert r["data"]["status"] == {"mismatch": 6, "not_attempted": 26}
    assert "outside_83" not in json.dumps(r)


def test_parse_once(monkeypatch):
    from collector.parse import Document

    calls = []
    original = Document.feed

    def count(self, data):
        calls.append(1)
        return original(self, data)

    monkeypatch.setattr(Document, "feed", count)
    assert evaluate(KEY, 200, KEY, doc(dict(post(0), view_count=8)))["views"] == 8
    assert len(calls) == 1


def test_partial_checkpoints_remain_ordered(monkeypatch):
    def data(key):
        i = int(target(key)[1][1:])
        return 200, key, doc(dict(post(i), view_count=i))

    reports = fake(monkeypatch, data, 2, 57)
    assert [len(r["data"]["readings"]) for r in reports] == [0, 25, 50, 57]
    for r in reports:
        indices = [row["views"] for row in r["data"]["readings"]]
        assert indices == sorted(set(indices))
    assert reports[-1]["data"]["issues"] == {}


def test_confirmed_without_counter_does_not_retry_or_drop_next(monkeypatch):
    def data(key):
        i = int(target(key)[1][1:])
        if i < 9:
            return 200, key, doc(post(i))
        return 200, key, doc(dict(post(i), view_count=0))

    result = fake(monkeypatch, data, n=10)[-1]
    assert result["halt"] is None and result["requests"] == 10
    assert result["data"]["status"] == {"missing": 9, "ok": 1}
    assert result["data"]["readings"][-1]["views"] == 0
    assert all("views" not in row for row in result["data"]["readings"][:-1])


def test_unverified_stops_and_distinct_from_missing(monkeypatch):
    result = fake(monkeypatch, lambda k: (200, k, "<p>Other</p>"))[-1]
    assert result["halt"] == "reader_error" and result["requests"] == 6
    assert result["data"]["status"] == {"unverified": 6, "not_attempted": 26}


@pytest.mark.parametrize(
    "status,issue", [(403, "blocked"), (429, "rate_limited"), (401, "blocked")]
)
def test_missing_cannot_mask_restriction(monkeypatch, status, issue):
    def data(key):
        i = int(target(key)[1][1:])
        return (200, key, doc(post(i))) if i < 7 else (status, key, "")

    result = fake(monkeypatch, data, n=12)[-1]
    assert result["halt"] == issue and result["requests"] == 8
    assert result["data"]["status"] == {"missing": 7, issue: 1, "not_attempted": 4}


@pytest.mark.parametrize(
    ("path", "issue"),
    [
        ("/", "root_location"),
        ("/t/sample01", "short_location"),
        ("/@sample01/post/other/extra", "suffix_location"),
        ("/other", "other_location"),
        ("relative", "relative_location"),
    ],
)
def test_location_shape_does_not_relax_identity_validation(path, issue):
    page = KEY.split("/@")[0] + path if path.startswith("/") else "/@another"
    r = evaluate(KEY, 200, KEY, f'<meta property="og:url" content="{page}">53 views')
    assert r["status"] == "mismatch" and r["issue"] == issue and "views" not in r


def test_compression_is_optional_and_bounded(monkeypatch):
    import gzip
    from email.message import Message
    from io import BytesIO

    from collector import direct

    class Response(BytesIO):
        def __init__(self, payload, encoding="", mime="text/html"):
            super().__init__(payload)
            self.headers = Message()
            self.headers["Content-Type"] = mime
            if encoding:
                self.headers["Content-Encoding"] = encoding

        def getheader(self, k):
            return self.headers.get(k)

    raw = b"example" * 10
    zipped = gzip.compress(raw)
    obs = []
    monkeypatch.setattr(direct, "MAX_BYTES", len(raw))
    for packet, enc in [(zipped, "gzip"), (raw, ""), (raw, "identity")]:
        assert direct.read_html(Response(packet, enc), lambda *x: obs.append(x)) == raw.decode()
    assert len(obs) == 3 and obs[0] == ("gzip", len(zipped), len(raw))
    for packet, encoding in [
        (zipped[:-2], "gzip"),
        (b"broken", "gzip"),
        (raw, "br"),
        (raw + b"x", ""),
        (gzip.compress(raw + b"xx"), "gzip"),
        (zipped + zipped, "gzip"),
    ]:
        assert direct.read_html(Response(packet, encoding), lambda *x: obs.append(x)) == ""
    assert direct.read_html(Response(zipped, "gzip", "application/json")) == ""
    assert len(obs) == 3


def test_compressed_page_count_and_zero_are_preserved(monkeypatch):
    import gzip
    from email.message import Message
    from io import BytesIO

    from collector.direct import read_html

    def fetch(key):
        body = doc(dict(post(0), public_view_count=0)).encode()
        packet = BytesIO(gzip.compress(body))
        packet.headers = Message()
        packet.headers["Content-Type"] = "text/html; charset=utf-8"
        packet.getheader = lambda _: "GZip"
        return 200, key, read_html(packet, reader._record)

    reader = Reader(fetch, interval=0)
    monkeypatch.setenv("GITHUB_RUN_ID", "test")
    monkeypatch.setenv("GITHUB_SHA", "test")
    reports = []
    process(dict(groups={OWNER: ["S00000"]}), reports.append, reader)
    final = reports[-1]
    volume = final["data"]["volume"]
    assert volume["gzip"] == 1 and volume["wire_bytes"] < volume["expanded_bytes"]
    assert final["requests"] == 1 and final["data"]["readings"][0]["views"] == 0


def test_opt_in_pacing_reuses_response_time_without_bursts():
    import threading

    t = [0.0]
    starts = []

    def sleep(seconds):
        t[0] += seconds

    def mock(key):
        starts.append(t[0])
        sleep(0.75)
        return 200, key, doc(dict(post(0), public_view_count=1))

    reader = Reader(mock, clock=lambda: t[0], sleep=sleep)
    for _ in range(3):
        reader.read(KEY)
    assert starts == [0.0, 1.75, 3.5]
    t[0] = 0.0
    starts.clear()
    r = Reader(mock, clock=lambda: t[0], sleep=sleep)
    r.spacing = 0.5
    for _ in range(3):
        r.read(KEY)
    assert starts == [0.0, 1.0, 2.0]
    # Simulate two fresh workers after an idle stretch: no catch-up burst.
    sleep(10)
    workers = [threading.local(), threading.local()]
    known = []
    for k in [0, 1, 0, 1]:
        r.local = workers[k]
        assert r._admit()
        known.append(t[0])
    assert known == [12.75, 13.25, 13.75, 14.25]


def test_waiting_worker_rechecks_halt_before_network():
    def wait(seconds):
        assert seconds > 0
        with reader.lock:
            reader.halt = "rate_limited"

    reader = Reader(lambda _: pytest.fail("sent after stop"), clock=lambda: 0, sleep=wait)
    reader.spacing = 0.5
    reader.next_start = 0.5
    assert reader.read(KEY) == {"status": "not_attempted"}
    assert not reader.calls


def test_pacing_option_and_elapsed_budget(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_SHA", "abc")
    config = dict(groups={OWNER: ["S00000"]}, parallel=2)
    now = [0]
    reader = Reader(lambda _: pytest.fail("late request"), clock=lambda: now[0])
    for invalid in (1, "yes", None):
        with pytest.raises(ValueError):
            process(dict(config, spread=invalid), lambda _: None, reader)
    now[0] = 2500
    events = []
    process(dict(config, spread=True), events.append, reader)
    r = events[-1]
    assert r["halt"] == "time_budget" and r["requests"] == 0
    assert r["data"]["spread"] is True and reader.spacing == 0.5
    assert r["data"]["status"] == {"not_attempted": 1}
