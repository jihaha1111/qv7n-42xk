import pytest

from collector.browser import Browser
from collector.discovery import Page, walk

CFG = dict(salt="ff" * 32, queries=["term"], listings_only=True, expand=False)


def test_walk_continues_after_repeats_and_old_limits():
    saved = []

    def read(q, n):
        assert q == "term" and n <= 102
        return Page(["example"] * 5, n < 102)

    report = walk(CFG, read, lambda obj: saved.append(len(obj["pages"])))
    assert report["stop"] == "no_next" and len(report["pages"]) == 102
    assert saved == list(range(1, 102)) and "example" not in str(report)
    assert report["pages"][0]["owners"] == report["pages"][-1]["owners"]


@pytest.mark.parametrize(
    "state",
    [
        "challenge",
        "consent",
        "blocked",
        "rate_limited",
        "no_region",
        "unresolved",
        "reader_error",
        "login",
    ],
)
def test_stop_once(state):
    def read(q, n):
        assert n <= 4
        return Page(["user"], True) if n < 4 else Page(state=state)

    data = walk(CFG, read, lambda _: None)
    assert data["stop"] == state
    assert data["pages"][-1] == dict(page=4, state=state)


@pytest.mark.parametrize(
    "change",
    [dict(queries=["a", "b"]), dict(expand=True), dict(listings_only=False), dict(provided={})],
)
def test_refuse_scope(change):
    with pytest.raises(ValueError):
        walk(dict(CFG, **change), None, None)


def test_time_is_not_exhaustion():
    report = walk(
        CFG, lambda *_: Page(["item"], True), lambda _: None, clock=iter([0, 1, 1500]).__next__
    )
    assert report["stop"] == "time_budget" and len(report["pages"]) == 1


@pytest.mark.parametrize("suffix,reason", [("start=0", "repeat"), ("q=other", "invalid_next")])
def test_next_validation(suffix, reason):
    client = Browser.__new__(Browser)
    client.visited = set()
    client.positions = set()
    client.pages = {}

    def listing(link, query):
        return "ok", dict(rows=[dict(href="", user="item")], next=link + "&" + suffix, empty=False)

    client._listing = listing
    data = walk(CFG, client.search, lambda _: None)
    assert data["stop"] == reason and len(data["pages"]) == 1
