"""Generated detail pages which share a coarse layout but not the same evidence."""

import json
from datetime import UTC, datetime

import pytest

from collector import worker
from collector.model import url

NAME, KEY, TS = "example", "SamplePost", 1700000000
NOW = TS + 21600
WHEN = datetime.fromtimestamp(TS, UTC).isoformat()
SELF = url(NAME, KEY)
OTHER = url(NAME, "Another")
BODY = "Synthetic sample text"
POST = dict(
    code=KEY,
    user=dict(username=NAME),
    taken_at=TS,
    caption={"text": BODY},
    text_post_app_info=dict(is_reply=False),
    like_count=0,
)
REPLY = dict(
    POST, code="Another", text_post_app_info=dict(is_reply=True), caption={"text": "reply"}
)
META = f'<link rel="canonical" href="{SELF}"><meta property="og:url" content="{SELF}">'
NAV = "<nav><ul><li></li></ul></nav>"
TITLE = "<h1>Thread</h1>"
VALUE = "<span>123 views</span>"
HEAD = f"<div>{TITLE}<div>{VALUE}</div></div>"
AUTHOR = f'<a href="/@{NAME}">@{NAME}</a>'
LINK = f'<a href="{SELF}"><time datetime="{WHEN}">today</time></a>'
TEXT = f"<p>{BODY}</p>"
ARTICLE = f"<article>{AUTHOR}{LINK}{TEXT}</article>"
TAIL = f'<article><a href="{OTHER}">reply</a></article>'
PAGE = f"{META}{NAV}<main>{HEAD}{ARTICLE}{TAIL}</main>"
JOB = dict(id="example", kind="views", user=NAME, code=KEY, slot=6, at=TS * 1000)


def evaluate(page=PAGE, posts=None, job=JOB):
    calls = []
    html = page + "<script>" + json.dumps([POST, REPLY] if posts is None else posts) + "</script>"

    def read(key):
        calls.append(key)
        return html

    (row,) = worker.run(dict(v=1, jobs=[job]), reader=read, clock=lambda: NOW)["results"]
    assert calls == [SELF]
    return row


@pytest.mark.parametrize(
    "page,views,approx",
    [
        (PAGE, 123, False),
        (PAGE.replace("123 views", "0 views"), 0, False),
        (PAGE.replace("Thread", "스레드").replace("123 views", "조회수 1.2만"), 12000, True),
        (PAGE.replace("123 views", "1.3K views"), 1300, True),
        (PAGE.replace(TITLE, '<div role="heading"><span>Thread</span></div>'), 123, False),
        (PAGE.replace(ARTICLE, ARTICLE.replace("article", "div")), 123, False),
        (PAGE.replace(NAV, ""), 123, False),
        (PAGE.replace(LINK, LINK.replace(SELF, f"/@{NAME}/post/{KEY}")), 123, False),
        (PAGE.replace(BODY, "Synthetic <span>sample</span> text"), 123, False),
    ],
)
def test_detail_only_when_independently_confirmed(page, views, approx):
    assert evaluate(page) == dict(
        id=JOB["id"],
        user=NAME,
        status="ok",
        viewReason="label",
        code=KEY,
        at=TS * 1000,
        likes=0,
        views=views,
        approx=approx,
        observedAt=NOW * 1000,
    )


@pytest.mark.parametrize(
    "change",
    [
        (META, META.split("<meta")[0]),
        (META, '<meta property="og:url" content="' + SELF + '">'),
        (NAV, '<a href="' + OTHER + '"></a>'),
        (NAV, '<a href="' + SELF + '"></a>'),
        (NAV, TAIL),
        (NAV, "<article></article>"),
        (NAV, "<aside>" + HEAD + "</aside>"),
        (NAV, "<header hidden>" + TITLE + "</header>"),
        (NAV, "<style>h1{display:none}</style>"),
        (NAV, "<style>main span {visibility:hidden}</style>"),
        (TITLE, "<h1>Profile</h1>"),
        (TITLE, "<div>Thread</div>"),
        (HEAD, TITLE + "<div>" + VALUE + "</div>"),
        (HEAD, "<div>" + TITLE + "<p>" + VALUE + "</p></div>"),
        (HEAD, '<div class="sponsored">' + HEAD + "</div>"),
        (HEAD, "<aside>" + HEAD + "</aside>"),
        (HEAD, '<div role="article">' + HEAD + "</div>"),
        (HEAD, "<div hidden>" + HEAD + "</div>"),
        (HEAD, '<div aria-hidden="true">' + HEAD + "</div>"),
        (HEAD, '<div style="display:none">' + HEAD + "</div>"),
        (HEAD, '<div data-ad="true">' + HEAD + "</div>"),
        (HEAD, '<div aria-label="광고">' + HEAD + "</div>"),
        (HEAD, "<button>" + HEAD + "</button>"),
        (HEAD, "<main>" + HEAD + "</main>"),
        (VALUE, '<div class="hidden">' + VALUE + "</div>"),
        (VALUE, "<div>copy 123 views</div>"),
        (VALUE, "<span>123</span><span>views</span>"),
        (VALUE, "<span>123 views</span><span>1</span>"),
        (VALUE, '<a href="' + OTHER + '">' + VALUE + "</a>"),
        (VALUE, '<a href="' + SELF + '">' + VALUE + "</a>"),
        (VALUE, '<span style="opacity:0!important">123 views</span>'),
        (TAIL, TAIL + VALUE),
        (TAIL, TAIL + "<span>999 views</span>"),
        (TAIL, "<article>" + LINK + "</article>"),
        (WHEN, "2001-02-03T00:00:00Z"),
        (WHEN, "2023-11-14T22:13:20"),
        (LINK, LINK.replace(SELF, OTHER)),
        (LINK, LINK.replace(SELF, url("other", KEY))),
        (LINK, LINK + LINK),
        (LINK, LINK.replace("<time", "<time hidden")),
        (AUTHOR, ""),
        (AUTHOR, AUTHOR.replace(NAME, "other")),
        (AUTHOR, AUTHOR + AUTHOR),
        (TEXT, ""),
        (TEXT, TEXT + TEXT),
        (TEXT, TEXT.replace("text", "text extended")),
        (TEXT, "<blockquote>" + TEXT + "</blockquote>"),
        (TEXT, "<div hidden>" + TEXT + "</div>"),
        (TEXT, "<div>" + TEXT + "</div><article>unrelated</article>"),
        (ARTICLE, ARTICLE.replace(TEXT, "") + TAIL.replace("reply", BODY)),
        (ARTICLE, ARTICLE.replace("<article>", '<article class="ad">')),
        (ARTICLE, ARTICLE.replace("<article>", '<article aria-hidden="true">')),
        (ARTICLE, TAIL + ARTICLE),
        (ARTICLE, '<div role="feed">' + ARTICLE + "</div>"),
        (ARTICLE, ARTICLE.replace(AUTHOR, "") + AUTHOR),
        (ARTICLE, ARTICLE.replace(AUTHOR, AUTHOR.replace("href=", "hidden href="))),
    ],
)
def test_false_binding_stays_missing(change):
    row = evaluate(PAGE.replace(*change))
    assert row["status"] == "missing" and "views" not in row and "approx" not in row
    assert row["likes"] == 0


@pytest.mark.parametrize(
    "posts",
    [
        [dict(POST, caption=None), REPLY],
        [dict(POST, caption={"text": "123 views"}), REPLY],
        [POST, dict(REPLY, caption=POST["caption"])],
        [POST, dict(POST, caption={"text": "contradiction"}), REPLY],
        [dict(POST, is_ad=True), REPLY],
        [dict(POST, is_sponsored=True), REPLY],
        [dict(REPLY, quoted_post=POST)],
        [dict(main_post=REPLY, items=[POST])],
    ],
)
def test_ambiguous_record(posts):
    row = evaluate(posts=posts)
    assert row["status"] == "missing" and "views" not in row


def test_requires_requested_publication_time():
    row = evaluate(job={k: v for k, v in JOB.items() if k != "at"})
    assert row["status"] == "missing" and "views" not in row


@pytest.mark.parametrize(
    "note,status",
    [
        ('<input type="password">', "limited"),
        ("Too many requests", "limited"),
        ('<meta property="og:url" content="' + OTHER + '">', "uncertain"),
    ],
)
def test_access_still_stops(note, status):
    row = evaluate(PAGE + note)
    assert row["status"] == status and "views" not in row and "viewReason" not in row


@pytest.mark.parametrize(
    "page",
    [
        PAGE.replace(LINK, "Sponsored" + LINK),
        PAGE.replace(LINK, LINK + "unrelated"),
        PAGE.replace(LINK, LINK.replace("</a>", "<time></time></a>")),
        PAGE.replace(TITLE, "<h4>Thread</h4>"),
        PAGE.replace(HEAD, "<h1>Other</h1>" + HEAD),
        PAGE.replace(TEXT, "<p><span hidden>" + BODY + "</span></p>"),
        PAGE.replace(NAV, NAV + "<style>time {display:none}</style>"),
        PAGE.replace(ARTICLE, '<div data-sponsored="yes">' + ARTICLE + "</div>"),
        PAGE.replace(ARTICLE, '<div role="article">' + ARTICLE + "</div>"),
        PAGE.replace(
            ARTICLE,
            ARTICLE.replace("article", "div").replace(
                AUTHOR, AUTHOR + '<a href="/@other">other</a>'
            ),
        ),
        PAGE.replace(HEAD, "<span>text</span>" + HEAD),
        PAGE.replace(HEAD, "<section>" + HEAD + "</section>").replace(
            ARTICLE, "<section>more</section>" + ARTICLE
        ),
    ],
)
def test_boundary_veto(page):
    row = evaluate(page)
    assert row["status"] == "missing" and "views" not in row


def test_before_is_not_an_admission_rule():
    # Navigation scaffolding and a real preceding post had the same legacy classification.
    assert evaluate()["status"] == "ok"
    for page, expected in [
        (PAGE.replace(AUTHOR, ""), "heading_first_unknown_single"),
        (PAGE.replace(NAV, '<a href="' + OTHER + '"></a>'), "heading_before_unknown_single"),
        (PAGE.replace(NAV, "<article></article>"), "heading_before_unknown_single"),
    ]:
        row = evaluate(page)
        assert row["viewStructure"] == expected and row["status"] == "missing"
