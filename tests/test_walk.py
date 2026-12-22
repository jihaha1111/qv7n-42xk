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


def test_capture_only_to_selected_page():
    calls = []

    def read(q, n):
        calls.append(n)
        return Page(["example"], True)

    result = walk(dict(CFG, capture_page=4), read, lambda _: None)
    assert calls == [1, 2, 3, 4] and result["stop"] == "capture_limit"
    assert result["pages"][-1]["more"]


@pytest.mark.parametrize("value", [True, 0, -1, 1.5, "2"])
def test_invalid_capture(value):
    with pytest.raises(ValueError):
        walk(dict(CFG, capture_page=value), None, None)


def test_capture_error_has_precedence():
    report = walk(dict(CFG, capture_page=1), lambda *_: Page(state="no_region"), lambda _: None)
    assert report["stop"] == "no_region"


def test_capture_is_masked_and_scope_checked():
    from collector.listing import capture_view

    class Fake:
        url = "https://www.google.com/search?q=word"

        def locator(self, selector):
            assert "#search" in selector
            return "regions"

        def get_by_text(self, pattern):
            assert pattern.search("192.0.2.1")
            return "private"

        def screenshot(self, **options):
            assert options["mask"] == ["regions", "private"]
            assert options["full_page"] is False and "path" not in options
            return b"abc"

    assert capture_view(Fake(), "word") == dict(viewport="YWJj", diagnostic={"unavailable": True})

    class WithMetrics(Fake):
        def evaluate(self, expression):
            return {"has_form": False}

    assert capture_view(WithMetrics(), "word") == dict(
        viewport="YWJj", diagnostic={"has_form": False}
    )
    assert "viewport" not in capture_view(Fake(), "other")


def test_capture_requested_once(monkeypatch):
    flags = []

    def reader(link, query, capture):
        flags.append(capture)
        return dict(state="ok", doc=None)

    monkeypatch.setattr("collector.listing.invoke", reader)
    client = Browser.__new__(Browser)
    client._begin = lambda: None
    client.requests = client.responses = client.documents = 0
    client.listing_calls = []
    client.capture_page = 4
    for _ in range(4):
        client._listing("", "")
    assert flags == ["terminal", "terminal", "terminal", True]


def test_accept_only_displayed_adjacent_same_query_link():
    from collector.listing import numbered_link

    base = "https://www.google.com/search?q=word"
    current = base + "&start=20"
    nxt = base + "&start=30&hl=ko"
    wrong = [
        (current, "3"),
        (base + "&start=40", "5"),
        (nxt, "6"),
        (nxt.replace("word", "other"), "4"),
    ]
    assert numbered_link(current, "word", wrong) is None
    for label in ("4", "Page 4", "4페이지", "다음"):
        assert numbered_link(current, "word", wrong + [(nxt, label)]) == nxt
