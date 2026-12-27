"""Only synthesized markup. No network or retained responses."""

import json
from datetime import UTC, datetime

import pytest

from collector import worker
from collector.model import url

WHO = "example"
KEY = "Example"
T = 1700000000
AT = T * 1000
NOW = AT + 21600000
SELF = url(WHO, KEY)
OTHER = url(WHO, "Another")
ROOT = dict(code=KEY, taken_at=T, user=dict(username=WHO), text_post_app_info=dict(is_reply=False))
EXTRA = dict(ROOT, code="Another", text_post_app_info=dict(is_reply=True))
GROUP = dict(thread_items=[dict(post=ROOT), dict(post=EXTRA)])
DATA = dict(containing_thread=GROUP)
STAMP = datetime.fromtimestamp(T, UTC).isoformat()
LINK = f'<a href="{SELF}"><time datetime="{STAMP}"></time></a>'
BAD = LINK.replace(SELF, OTHER)
HEAD = '<header><h1 id="t">Thread</h1><span id="v">123 views</span></header>'
ARTICLE = f'<article aria-labelledby="t" aria-describedby="v">{LINK}</article>'
PAGE = f"<main>{HEAD}{ARTICLE}</main>"


def run(body, data=DATA):
    source = (
        f'<link rel="canonical" href="{SELF}">' + body + "<script>" + json.dumps(data) + "</script>"
    )
    return worker.parse(source, WHO, KEY, AT, NOW)


def structure(body, data=DATA):
    row = run(body, data)
    assert set(row) - {"viewChecks"} == {"code", "at", "status", "viewReason", "viewStructure"}
    assert row["status"] == "missing" and row["viewReason"] == "mixed_label_unbound"
    return row["viewStructure"]


@pytest.mark.parametrize(
    "metric", ["123 views", "조회수 1.2만", "0 views", "<span>123</span> views"]
)
def test_strong_signal_is_still_missing(metric):
    assert structure(PAGE.replace("123 views", metric)) == "bound"


@pytest.mark.parametrize(
    "page",
    [
        PAGE.replace('aria-describedby="v"', ""),
        PAGE.replace('aria-labelledby="t"', ""),
        PAGE.replace('id="v"', 'id="other"'),
        PAGE.replace("Thread", "Profile"),
        PAGE.replace("<main>", '<div id="t"></div><main>'),
        PAGE.replace("<main>", "<aside><main>").replace("</main>", "</main></aside>"),
        PAGE.replace("<main>", "<main></main><main>"),
        PAGE.replace("<main>", "<article><main>").replace("</main>", "</main></article>"),
        PAGE.replace("<span", "<span hidden"),
        PAGE.replace(SELF, OTHER),
        PAGE.replace(SELF, url("other", KEY)),
        PAGE.replace(STAMP, "2001-02-03T00:00:00Z"),
        PAGE.replace(LINK, BAD + LINK),
        PAGE.replace(LINK, LINK + LINK),
        PAGE.replace(LINK, "<blockquote>" + LINK + "</blockquote>"),
        PAGE.replace(LINK, "<aside>" + LINK + "</aside>"),
        PAGE.replace(LINK, "<article>" + LINK + "</article>"),
        PAGE.replace(LINK, "<div>sample</div>" + LINK),
        PAGE + '<article aria-describedby="v"></article>',
        PAGE + '<article aria-labelledby="v"></article>',
        PAGE + "<style>header {display:none}</style>",
        PAGE + "<h2>More</h2>",
        PAGE.replace("<header>", '<header role="article">'),
        PAGE.replace("</a>", "sample</a>"),
        PAGE + "<div>123 views</div>",
        PAGE + "<div>",
        PAGE + '<base href="/">',
    ],
)
def test_weak_or_conflicting_bindings(page):
    assert structure(page) != "bound"


@pytest.mark.parametrize(
    ("body", "shape"),
    [
        ("<h1>Thread</h1><span>123 views</span>" + LINK, "heading_first_root_single"),
        (
            '<div role="heading">스레드</div><span>조회수 123</span>' + LINK + "more",
            "heading_first_root_single",
        ),
        ('<div aria-label="Thread">123 views</div>' + BAD + LINK, "named_later_root_single"),
        (
            '<div aria-labelledby="x">123 views</div><h2 id="x">Thread</h2>',
            "named_none_root_single",
        ),
        ("<span>Thread</span><span>123</span><span>views</span>" + BAD, "near_other_root_split"),
        ("<header>123 views</header>", "header_none_root_single"),
        ("<div>123 views</div>", "plain_none_root_single"),
        ("<div>example 123 views</div>" + LINK, "prose_first_root_inline"),
        ("<p>123 views</p>", "prose_none_root_single"),
        ("<article>123 views</article>" + BAD, "card_other_root_single"),
        (BAD + '<div role="article">123 views</div>', "card_before_root_single"),
        (LINK + HEAD, "heading_before_root_single"),
        ('<a href="/@example">example</a><span>123 views</span>', "plain_none_root_single"),
        ("<span>123 views</span><aside>123 views</aside>", "duplicate"),
        ("<aside>123 views</aside>", "excluded"),
        ('<span style="display: none">123 views</span>', "excluded"),
        ('<div aria-hidden="true">123 views</div>', "excluded"),
        ("<div>" * 130 + "123 views" + "</div>" * 130, "invalid"),
    ],
)
def test_closed_output(body, shape):
    assert structure(body) == shape


@pytest.mark.parametrize(
    ("data", "position"),
    [
        ([ROOT, EXTRA], "unknown"),
        (GROUP, "start"),
        (dict(focal_post=ROOT, posts=[EXTRA]), "root"),
        (dict(target_post=EXTRA, posts=[ROOT]), "nested"),
        (dict(thread_items=[dict(post=EXTRA), dict(post=ROOT)]), "nested"),
        (dict(quoted_post=ROOT, post=EXTRA), "nested"),
        (dict(EXTRA, related=DATA), "nested"),
        (dict(quoted_post=DATA), "nested"),
        ([DATA, dict(main_post=EXTRA)], "nested"),
        ([dict(thread_items=[dict(post=EXTRA)]), GROUP], "nested"),
    ],
)
def test_json_context(data, position):
    assert structure(HEAD, data) == f"heading_none_{position}_single"


@pytest.mark.parametrize(
    ("body", "data"),
    [
        ("", DATA),
        ("123 views 456 views", DATA),
        ("123 views", [ROOT]),
        ("123 views", [dict(ROOT, view_count=0), EXTRA]),
        ("123 views", [dict(ROOT, caption=dict(text="123 views")), EXTRA]),
        (f'<a href="{SELF}">123 views</a>', DATA),
        (f'<a href="{OTHER}">123 views</a>', DATA),
        ('<div aria-label="123 views"></div>', DATA),
    ],
)
def test_unrelated_path_unchanged(body, data, monkeypatch):
    monkeypatch.setattr(worker, "classify", lambda *_: pytest.fail("unexpected classification"))
    row = run(body, data)
    assert "viewStructure" not in row and "viewChecks" not in row
