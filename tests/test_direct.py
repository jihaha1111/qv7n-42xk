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
