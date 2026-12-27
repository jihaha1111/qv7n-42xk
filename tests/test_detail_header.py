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
        (PAGE.replace(META, META.split("<meta")[0]), 123, False),
        (PAGE.replace(META, '<meta property="og:url" content="' + SELF + '">'), 123, False),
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
        (NAV, '<a href="' + OTHER + '"></a>'),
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


# One location now suffices. A separate conflicting marker keeps the
# diagnostics fixture unresolved without changing its metadata or date.
SINGLE = (
    PAGE.replace(META, META.split("<meta")[0]).replace(NAV, "").replace(LINK, "Sponsored" + LINK)
)
ALLOWED = [
    {"layout_ok", "layout_bad"},
    {"meta_both", "meta_single", "meta_other"},
    {"main_ok", "main_none", "main_many"},
    {"title_clean", "title_outside", "title_other"},
    {"prior_empty", "prior_card", "prior_same", "prior_other", "prior_none"},
    {"first_same", "first_other", "first_none"},
    {"date_link", "date_same", "date_other", "date_none"},
    {"author_ok", "author_other", "author_none"},
    {"body_ok", "body_shared", "body_other", "body_none"},
    {"root_explicit", "root_verified", "root_other"},
]


def evidence(page, posts=None):
    row = evaluate(page, posts)
    assert row["status"] == "missing" and row["viewReason"] == "mixed_label_unbound"
    assert "views" not in row and "approx" not in row
    items = row["viewChecks"]
    assert isinstance(items, list) and len(items) == 10
    assert all(v in allowed for v, allowed in zip(items, ALLOWED, strict=True))
    return items


def test_independent_observations_even_when_layout_and_metadata_fail():
    base = evidence(SINGLE)
    assert base == [
        "layout_ok",
        "meta_single",
        "main_ok",
        "title_clean",
        "prior_none",
        "first_same",
        "date_link",
        "author_ok",
        "body_ok",
        "root_explicit",
    ]
    assert evidence(SINGLE + "<div>") == ["layout_bad", *base[1:]]
    assert evidence(SINGLE.replace("<main>", "<div>").replace("</main>", "</div>")) == [
        *base[:2],
        "main_none",
        "title_outside",
        *base[4:],
    ]
    assert evidence(SINGLE + META)[1] == "meta_other"
    assert evidence(SINGLE + "<main></main>")[2] == "main_many"
    assert evidence(SINGLE.replace(TITLE, ""))[3] == "title_other"


@pytest.mark.parametrize(
    "slot",
    [
        "<li></li>",
        "<li>  </li>",
        '<div role="listitem"></div>',
        "<li><div><span></span></div></li>",
    ],
)
def test_blank_scaffolding_only(slot):
    assert evidence(slot + SINGLE)[4] == "prior_empty"
    for page in (PAGE, PAGE.replace(TAIL, "")):
        row = evaluate(page.replace(NAV, slot))
        assert row["status"] == "ok" and row["views"] == 123 and row["viewReason"] == "label"
        assert "viewChecks" not in row and "viewStructure" not in row


@pytest.mark.parametrize(
    "prior,reason",
    [
        ('<li><a href="' + OTHER + '"></a></li>', "prior_other"),
        ('<li><a href="' + SELF + '"></a></li>', "prior_same"),
        ('<li><a href="' + SELF + '"></a><a href="' + OTHER + '"></a></li>', "prior_other"),
        ('<li><a href="/other"></a></li>', "prior_card"),
        ("<li><span><img></span></li>", "prior_card"),
        ("<li><time></time></li>", "prior_card"),
        ('<li><span aria-label="example"></span></li>', "prior_card"),
        ('<li><div onclick="ignored"></div></li>', "prior_card"),
        ('<li><span class="ad"></span></li>', "prior_card"),
        ('<li role="article"></li>', "prior_card"),
        ("<li>item</li>", "prior_card"),
        ("<article></article>", "prior_card"),
        ("<blockquote></blockquote>", "prior_card"),
        ("<li><span>text</span></li>", "prior_card"),
        ('<div role="listitem"><svg></svg></div>', "prior_card"),
    ],
)
def test_prior_boundaries_are_not_empty_shells(prior, reason):
    items = evidence(PAGE.replace(NAV, prior))
    assert items[1] == "meta_both" and items[4:6] == [reason, "first_same"]


def test_remaining_checks_distinguish_sources():
    assert evidence(SINGLE.replace(LINK, LINK.replace(SELF, OTHER)))[5:7] == [
        "first_other",
        "date_same",
    ]
    assert evidence(SINGLE.replace(LINK, "").replace(TAIL, ""))[5:7] == ["first_none", "date_none"]
    assert evidence(SINGLE.replace(WHEN, "not-a-date"))[6] == "date_other"
    assert evidence(SINGLE.replace(LINK, LINK + LINK))[6] == "date_other"
    assert evidence(SINGLE.replace(AUTHOR, AUTHOR.replace(NAME, "other")))[7] == "author_other"
    assert evidence(SINGLE.replace(AUTHOR, ""))[7] == "author_none"
    assert evidence(SINGLE.replace(TEXT, TEXT + TEXT))[8] == "body_shared"
    assert evidence(SINGLE, [POST, dict(REPLY, caption=POST["caption"])])[8] == "body_shared"
    assert evidence(SINGLE.replace(TEXT, ""))[8] == "body_other"
    assert evidence(SINGLE, [dict(POST, caption=None), REPLY])[8] == "body_none"
    assert (
        evidence(SINGLE, [dict(POST, text_post_app_info={"reply_to_post_id": None}), REPLY])[9]
        == "root_verified"
    )
    assert evidence(SINGLE, [dict(REPLY, quoted_post=POST)])[9] == "root_other"


@pytest.mark.parametrize(
    "page",
    [
        PAGE,
        SINGLE + VALUE,
        SINGLE + "<div>345 views</div>",
        SINGLE.replace(VALUE, ""),
        SINGLE.replace(VALUE, '<span aria-label="123 views"></span>'),
        SINGLE + '<input type="password">',
        SINGLE + '<a href="bad">',
        SINGLE.replace(VALUE, "<div>" * 130 + VALUE + "</div>" * 130),
    ],
)
def test_no_partial_checks(page):
    row = evaluate(page)
    if (
        row.get("viewStructure") not in ("duplicate", "invalid")
        and row.get("viewReason") == "mixed_label_unbound"
    ):
        assert row["viewChecks"][0] == "layout_bad"
    else:
        assert "viewChecks" not in row


@pytest.mark.parametrize(
    "page",
    [
        PAGE.replace(META, META + META),
        PAGE.replace("<main>", "").replace("</main>", ""),
        PAGE + "<main></main>",
        PAGE.replace("<main>", "<main><nav>Navigation</nav>"),
        PAGE.replace(NAV, '<ul role="menu"><li>Settings</li></ul>'),
        PAGE.replace(
            HEAD,
            HEAD.replace(
                TITLE, '<button aria-label="Back"><svg><path></path></svg></button>' + TITLE
            ),
        ),
        PAGE.replace("<main>" + HEAD, "<header>" + HEAD + "</header><main>"),
        PAGE.replace(LINK, LINK + f'<a href="{SELF}"></a>'),
        PAGE.replace(TEXT, TEXT + f'<a href="{SELF}">More</a>'),
        PAGE.replace(LINK, f'<time datetime="{WHEN}">today</time>'),
        PAGE.replace(LINK, f'<a href="{SELF}"></a>'),
        PAGE.replace("<main>", "<div>")
        .replace("</main>", "</div>")
        .replace(META, META.split("<meta")[0])
        .replace(LINK, f'<time datetime="{WHEN}">today</time>'),
    ],
)
def test_layout_independent_evidence(page):
    row = evaluate(page)
    assert row["status"] == "ok" and row["viewReason"] == "label"
    assert row["views"] == 123 and row["approx"] is False
    assert "viewChecks" not in row and "viewStructure" not in row


@pytest.mark.parametrize(
    "page",
    [
        PAGE.replace(LINK, f'<a href="{SELF}">wrong time</a>'),
        PAGE.replace(LINK, f'<time datetime="{WHEN}">today</time>').replace(AUTHOR, ""),
        PAGE.replace(LINK, f'<time datetime="{WHEN}">today</time>').replace(TEXT, ""),
        PAGE.replace(ARTICLE, TAIL + ARTICLE).replace(
            LINK, f'<time datetime="{WHEN}">today</time>'
        ),
        PAGE.replace(LINK, ""),
        PAGE.replace(LINK, LINK + f'<a href="{OTHER}"></a>'),
        PAGE.replace(LINK, LINK + f'<a href="{SELF}" hidden></a>'),
        PAGE.replace(ARTICLE, "<main>" + ARTICLE + "</main>"),
        PAGE.replace(HEAD, '<div role="menu">' + HEAD + "</div>"),
        PAGE.replace(NAV, '<ul role="menu"><li>' + TAIL + "</li></ul>"),
        PAGE.replace(NAV, '<ul role="menu"><li><a href="' + OTHER + '"></a></li></ul>'),
        PAGE.replace(NAV, '<nav><li role="article">Post</li></nav>'),
        PAGE.replace(HEAD, HEAD.replace(VALUE, "<button>" + VALUE + "</button>")),
        PAGE.replace(TITLE, TITLE + "<span>456 views</span>"),
        PAGE.replace(META, META + '<meta property="og:url" content="' + OTHER + '">'),
    ],
)
def test_layout_variants_do_not_override_conflicts(page):
    row = evaluate(page)
    assert row["status"] in {"missing", "uncertain"} and "views" not in row


def test_caption_and_parser_disagreement_are_not_promoted(monkeypatch):
    original = worker.metrics

    def different(*args, **kwargs):
        return dict(original(*args, **kwargs), views=234)

    monkeypatch.setattr(worker, "metrics", different)
    assert evaluate()["status"] == "missing"
    assert evaluate(posts=[dict(POST, caption={"text": "123 views"}), REPLY])["status"] == "missing"


def test_no_identity_location_still_halts():
    assert evaluate(PAGE.replace(META, ""))["status"] == "uncertain"


def repeated_page(mode, href=SELF):
    def wrap(contents):
        return f'<a href="{href}">{contents}</a>'

    icon = '<button aria-label="Back"><svg><path></path></svg></button>'
    heads = {
        "title": wrap(TITLE) + VALUE,
        "both": wrap(TITLE + VALUE),
        "blank": wrap("") + TITLE + VALUE,
        "icon": wrap(TITLE) + icon + "<div>" + VALUE + "</div>",
        "nested": "<div>" + wrap(TITLE) + "</div><div>" + VALUE + "</div>",
    }
    # Neutral UI words may separate author, date and body.
    content = AUTHOR + "<span>·</span>" + LINK + "<span>Language</span>" + TEXT
    return META + "<div>" + heads[mode] + "</div><article>" + content + "</article>" + TAIL


@pytest.mark.parametrize("mode", ["title", "both", "blank", "icon", "nested"])
@pytest.mark.parametrize(
    "metric,count,approx",
    [("123 views", 123, False), ("0 views", 0, False), ("조회수 1.2만", 12000, True)],
)
def test_repeated_self_reference(mode, metric, count, approx):
    page = repeated_page(mode).replace("123 views", metric)
    row = evaluate(page)
    assert row["status"] == "ok" and row["viewReason"] == "label"
    assert row["views"] == count and row["approx"] is approx
    assert "viewChecks" not in row and "viewStructure" not in row


def test_same_identity_in_blank_control():
    assert evaluate(PAGE.replace(NAV, f'<a href="{SELF}"></a>'))["status"] == "ok"


@pytest.mark.parametrize("mode", ["title", "both", "blank", "icon", "nested"])
@pytest.mark.parametrize(
    "href", [OTHER, url("other", KEY), "https://example.invalid/@example/post/SamplePost"]
)
def test_non_target_heading_link_rejected(mode, href):
    row = evaluate(repeated_page(mode, href))
    assert row["status"] == "missing" and "views" not in row


@pytest.mark.parametrize(
    "before,after",
    [
        (TITLE, TITLE + TITLE),
        (TITLE, "<h1>Profile</h1>"),
        (TITLE, "<span>Thread</span>"),
        (TITLE, "<div hidden>" + TITLE + "</div>"),
        (TITLE, '<div class="sponsored">' + TITLE + "</div>"),
        (TITLE, '<div role="article">' + TITLE + "</div>"),
        (VALUE, "<p>" + VALUE + "</p>"),
        (VALUE, '<span aria-hidden="true">' + VALUE + "</span>"),
        (VALUE, '<div style="display:none">' + VALUE + "</div>"),
        (VALUE, '<div data-ad="yes">' + VALUE + "</div>"),
        (VALUE, "<article>" + VALUE + "</article>"),
        (VALUE, "<aside>" + VALUE + "</aside>"),
        (VALUE, "<span>sample 123 views</span>"),
        (VALUE, "<div>123 views<span>more</span></div>"),
        (VALUE, "<span>123</span><span>views</span>"),
        (VALUE, VALUE + VALUE),
        (VALUE, VALUE + "<span>234 views</span>"),
        (VALUE, VALUE + '<span aria-label="234 views"></span>'),
        (VALUE, '<a href="' + OTHER + '">' + VALUE + "</a>"),
        (VALUE, "<style>span{display:none}</style>" + VALUE),
        (META, META + TAIL),
        (META, META + f'<a href="{OTHER}"></a>'),
        (META, META + f'<a href="{SELF}">different card</a>'),
        (META, META.split("<meta")[0]),
        (AUTHOR, AUTHOR.replace(NAME, "other")),
        (AUTHOR, ""),
        (LINK, LINK.replace(SELF, OTHER)),
        (LINK, LINK + LINK),
        (LINK, LINK + '<a href="' + OTHER + '">other</a>'),
        (LINK, LINK + "Sponsored"),
        (LINK, LINK + '<time datetime="2001-01-01T00:00:00Z"></time>'),
        (TEXT, TEXT + TEXT),
        (TEXT, TEXT.replace(BODY, "reply")),
        (TEXT, "</article><article>" + TEXT),
        (TEXT, "<div hidden>" + TEXT + "</div>"),
        (TAIL, "<article>" + LINK + "</article>"),
        (TAIL, TAIL + "<span>123 views</span>"),
    ],
)
def test_repeated_heading_veto(before, after):
    page = repeated_page("title")
    assert before in page
    row = evaluate(page.replace(before, after, 1))
    assert row["status"] == "missing" and "views" not in row and "approx" not in row


def test_repeated_heading_date_disagrees_with_the_same_verified_post():
    page = repeated_page("title")
    assert LINK in page
    row = evaluate(page.replace(LINK, LINK.replace(WHEN, "2001-01-01T00:00:00Z"), 1))
    assert row["status"] == "uncertain" and row["stopDetail"] == "time_mismatch"
    assert not {"views", "approx", "likes", "replies", "itemReason"} & row.keys()


@pytest.mark.parametrize(
    "data",
    [
        [POST, dict(REPLY, caption={"text": "123 views"})],
        [POST, dict(REPLY, caption=POST["caption"])],
        [dict(POST, is_sponsored=True), REPLY],
        [dict(REPLY, quoted_post=POST)],
        [dict(POST, text_post_app_info={"reply_to_post_id": None}), REPLY],
        [POST, dict(POST, taken_at=TS - 1), REPLY],
        [POST, dict(POST, user={"username": "other"}), REPLY],
    ],
)
def test_repeated_structured_conflict(data):
    row = evaluate(repeated_page("both"), data)
    assert row["status"] in {"missing", "uncertain"} and "views" not in row


def test_repeated_parser_agreement(monkeypatch):
    original = worker.metrics

    def altered(*args, **kwargs):
        return dict(original(*args, **kwargs), approx=True)

    monkeypatch.setattr(worker, "metrics", altered)
    assert evaluate(repeated_page("both"))["status"] == "missing"


def test_decorations_and_unmarked_containers_do_not_supply_identity():
    page = (
        repeated_page("nested").replace("article", "div").replace("<time", "<span>·</span><time", 1)
    )
    row = evaluate(page)
    assert row["status"] == "ok" and row["views"] == 123
    for conflict in [
        page.replace(WHEN, "not-a-timestamp"),
        page.replace(WHEN, "2000-01-01T00:00:00Z"),
        page.replace(f'{SELF}"><span>·', f'{OTHER}"><span>·'),
        page.replace(TEXT, '<div class="ad">' + TEXT + "</div>"),
        page.replace(TEXT, "<blockquote>" + TEXT + "</blockquote>"),
    ]:
        assert evaluate(conflict)["status"] == "missing"


def partial_page(mode="both"):
    return repeated_page(mode).replace(TEXT, "<p>Synthetic sample…</p>")


@pytest.mark.parametrize("mode", ["title", "both", "blank", "icon", "nested"])
@pytest.mark.parametrize("body", ["", "other", "<span>short…</span>", "different line breaks"])
def test_page_metric_no_dom_caption_dependency(mode, body):
    row = evaluate(repeated_page(mode).replace(TEXT, body))
    assert row["status"] == "ok" and row["viewReason"] == "label"
    assert row["views"] == 123 and row["approx"] is False
    assert "viewChecks" not in row and "viewStructure" not in row


@pytest.mark.parametrize(
    "css",
    [
        "[hidden]{display:none}",
        ".unrelated * {display:none}",
        '[aria-hidden="true"] > * {visibility:hidden}',
        ".card[hidden] span {opacity:0}",
        "[data-absent] .control{display:none}",
        "button[disabled] *{display:none}",
        "span.unrelated, .ghost *{display:none}",
        "@media screen{.unrelated span {display:none}}",
        'div[data-other="unmatched"]{display:none}',
        '[role="menu"] *{visibility:hidden}',
    ],
)
def test_unrelated_hiding_rule(css):
    page = partial_page().replace(VALUE, '<div class="control"><span>123 views</span></div>')
    assert evaluate(page + f"<style>{css}</style>")["status"] == "ok"


@pytest.mark.parametrize(
    "css",
    [
        "*",
        ".control *",
        "[data-widget]",
        '[data-widget="stat"]',
        '[class="control"] span',
        ".control > span",
        "div.control",
        "h1",
        "time",
        "article",
        ".unrelated, .control",
        "[role=button] *",
        "div[data-widget] > *",
    ],
)
def test_applicable_hiding_rule(css):
    page = partial_page().replace(
        VALUE, '<div data-widget="stat" class="control" role="button"><span>123 views</span></div>'
    )
    assert (
        evaluate(page + f"<style>{css} {{ display: none !important }}</style>")["status"]
        == "missing"
    )


@pytest.mark.parametrize(
    "old,new",
    [
        (TITLE, '<div role="button">' + TITLE + "</div>"),
        (VALUE, '<span role="button">123 views</span>'),
        (VALUE, '<div role="button"><span>123 views</span></div>'),
        (TITLE + VALUE, '<div role="button">' + TITLE + VALUE + "</div>"),
        (
            TITLE + VALUE,
            '<div class="a b c d e f"><div>'
            + TITLE
            + '</div><div role="button">'
            + VALUE
            + "</div></div>",
        ),
        ('<a href="' + SELF + '">' + TITLE, '<a role="button" href="' + SELF + '">' + TITLE),
    ],
)
def test_isolated_heading_control(old, new):
    page = partial_page()
    assert old in page
    assert evaluate(page.replace(old, new, 1))["status"] == "ok"


@pytest.mark.parametrize(
    "old,new",
    [
        (VALUE, '<span role="button" hidden>123 views</span>'),
        (VALUE, '<span role="button" aria-haspopup="menu">123 views</span>'),
        (VALUE, '<span role="button" class="ad">123 views</span>'),
        (VALUE, '<span role="button" style="display:none">123 views</span>'),
        (VALUE, '<span role="button" aria-hidden="true">123 views</span>'),
        (VALUE, '<span role="button" data-ad="1">123 views</span>'),
        (VALUE, '<div role="button">' + VALUE + "more</div>"),
        (VALUE, "<article>" + VALUE + "</article>"),
        (VALUE, '<div role="button"><p>' + VALUE + "</p></div>"),
        (TITLE, "<h1>Profile</h1>"),
        (TITLE, TITLE + TITLE),
        (VALUE, VALUE + VALUE),
        (VALUE, VALUE + " 456 views"),
        (META, META + TAIL),
        (META, META.split("<meta")[0]),
        (LINK, LINK.replace(SELF, OTHER)),
        (LINK, LINK + LINK),
        (LINK, LINK.replace(WHEN, "2010-01-01T00:00:00Z")),
        (LINK, LINK + "Sponsored"),
        (LINK, LINK + '<a href="' + OTHER + '">other</a>'),
        (LINK, "</article><article>" + LINK),
        (AUTHOR, AUTHOR.replace(NAME, "other")),
        (AUTHOR, ""),
        ('<a href="' + SELF + '">' + TITLE, '<a href="' + OTHER + '">' + TITLE),
    ],
)
def test_partial_body_vetoes(old, new):
    page = partial_page()
    assert old in page
    row = evaluate(page.replace(old, new, 1))
    assert row["status"] == "missing" and "views" not in row


@pytest.mark.parametrize(
    "posts",
    [
        [dict(POST, caption={"text": "123 views"}), REPLY],
        [dict(POST, caption={"text": "777 views"}), REPLY],
        [POST, dict(REPLY, caption={"text": "123 views"})],
        [POST, dict(POST, caption={"text": "different"}), REPLY],
        [POST, dict(REPLY, caption=POST["caption"])],
        [dict(POST, is_ad=True), REPLY],
        [dict(POST, caption=None), REPLY],
        [dict(POST, text_post_app_info={"reply_to_post_id": None}), REPLY],
    ],
)
def test_partial_body_never_ignores_script_conflicts(posts):
    assert evaluate(partial_page(), posts)["status"] == "missing"
