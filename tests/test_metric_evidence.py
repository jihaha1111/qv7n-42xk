"""Keep independent proof of a count separate from script membership."""

import json
from datetime import UTC, datetime

import pytest

from collector import worker
from collector.model import url

USER, KEY, AT = "writer", "PostKey", 1_700_000_000
LINK = url(USER, KEY)
PROFILE = url(USER)
OTHER = url("reader", "OtherKey")
DATE = datetime.fromtimestamp(AT, UTC).isoformat()
META = f'<link rel="canonical" href="{LINK}"><meta property="og:url" content="{LINK}">'
POST = dict(
    user=dict(username=USER, is_private=False),
    code=KEY,
    taken_at=AT,
    caption=dict(text="Example body"),
    text_post_app_info=dict(is_reply=False),
)
EXTRA = dict(POST, user=dict(username="reader"), code="OtherKey", caption=dict(text="Other"))
JOB = dict(id="first", kind="views", user=USER, code=KEY, at=AT * 1000, slot=6)
BYLINE = f'<a href="{PROFILE}">@{USER}</a><a href="{LINK}"><time datetime="{DATE}">now</time></a>'
BODY = "<p>Example body</p>"
COUNT = f'<a href="{LINK}"><span>120 views</span></a>'
ARTICLE = f"<article>{BYLINE}{BODY}{COUNT}</article>"


def read(content, posts=None, meta=META, job=JOB):
    source = (
        meta + content + "<script>" + json.dumps(POST if posts is None else posts) + "</script>"
    )
    (r,) = worker.run(dict(v=1, jobs=[job]), reader=lambda _: source, clock=lambda: AT + 6 * 3600)[
        "results"
    ]
    return r


def missing(row):
    assert row["status"] == "missing" and "views" not in row and "approx" not in row


@pytest.mark.parametrize(
    "content",
    [
        "<span hidden>42 views</span>",
        '<section class="ad"><span>42 views</span></section>',
        f'<article><a href="{OTHER}">Other</a><span>42 views</span></article>',
        "<p>It says 42 views today.</p>",
        '<meta property="og:description" content="I saw 42 views today">',
        '<meta property="og:description" content="42 views"><span>56 views</span>',
        '<b aria-label="42 views">56 views</b>',
        "<span>42 views</span><span>42 views</span>",
        "<span>−42 views</span>",
        "<span>조회수 12,34</span>",
        "<span>조회수 2.0</span>",
        "<span>조회수 42% 증가</span>",
        '<span class="hidden">42 views</span>',
        '<span aria-hidden="true" aria-label="42 views"></span>',
        '<i aria-label="42 views"></i><b aria-label="42 views"></b>',
        '<meta name="description" content="42 views"><meta name="description" content="54 views">',
        '<div><span id="x">42 views</span></div><style>#x { display:none }</style>',
        '<div><a href="/broken"><span>42 views</span></a></div>',
        '<div><p>Other</p><span>42 views</span><a href="/@other/post/Other">here</a></div>',
        "<button>42 views</button>",
        "<code>42 views</code>",
        "<aside><span>42 views</span></aside>",
        "<template>42 views</template>",
        '<div role="dialog">42 views</div>',
        '<div aria-label="stats for 42 views"></div>',
        "<blockquote>42 views</blockquote>",
        '<nav><i aria-label="42 views"></i></nav>',
    ],
)
def test_unrelated_single_record_metric(content):
    missing(read(content))


@pytest.mark.parametrize(
    "record",
    [
        dict(other=dict(EXTRA, quoted_post=dict(POST, public_view_count=89))),
        dict(thread_items=[dict(post=EXTRA), dict(post=dict(POST, public_view_count=89))]),
        dict(POST, is_ad=True, view_count=101),
        dict(POST, is_sponsored=True, view_count=101),
        dict(POST, text_post_app_info=dict(is_reply=False, is_promoted=True, view_count=12)),
        dict(POST, view_count=41, public_view_count=42),
        dict(main_post=EXTRA, items=[dict(POST, public_view_count=42)]),
    ],
)
def test_non_primary_or_conflicting_structured_counts(record):
    missing(read("", record))


@pytest.mark.parametrize(
    "value,expected,rounded",
    [
        ("0 views", 0, False),
        ("1 view", 1, False),
        ("2.6K views", 2600, True),
        ("조회수 1.2만", 12000, True),
        ("조회수 12,345회", 12345, False),
        ("조회 3천", 3000, True),
        ("1.5M views", 1500000, True),
    ],
)
@pytest.mark.parametrize("channel", ["label", "accessibility"])
def test_owned_count_survives_unrelated_script(value, expected, rounded, channel):
    markup = (
        COUNT.replace("120 views", value)
        if channel == "label"
        else f'<a href="{LINK}" aria-label="{value}"></a>'
    )
    row = read(ARTICLE.replace(COUNT, markup), [POST, EXTRA])
    assert row["status"] == "ok" and row["views"] == expected and row["approx"] == rounded
    assert row["viewReason"] == channel


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c.replace(PROFILE, "/@notwriter", 1),
        lambda c: c.replace(COUNT, COUNT.replace(LINK, OTHER)),
        lambda c: c.replace(COUNT, COUNT.replace(LINK, "/relative")),
        lambda c: c.replace(COUNT, COUNT + COUNT),
        lambda c: c.replace(COUNT, COUNT.replace("<span>", '<span aria-hidden="true">')),
        lambda c: c.replace(COUNT, COUNT.replace("<span>", '<span class="promoted">')),
        lambda c: c.replace(COUNT, COUNT.replace("<span>", '<span style="display:none">')),
        lambda c: c.replace(COUNT, COUNT.replace("120 views", "120 views today")),
        lambda c: c.replace(COUNT, COUNT.replace("120 views", "It got 120 views")),
        lambda c: c.replace(COUNT, '<div role="dialog">' + COUNT + "</div>"),
        lambda c: c.replace(BYLINE, BYLINE.replace(LINK, OTHER)),
        lambda c: c.replace(BYLINE, ""),
        lambda c: c.replace(BODY, ""),
        lambda c: c.replace(BODY, BODY + BODY),
        lambda c: c.replace(BODY, BODY + f'<a href="{OTHER}">other</a>'),
        lambda c: c.replace(BODY, BODY + "<article>another</article>"),
        lambda c: c.replace("<article>", '<article data-sponsored="true">'),
        lambda c: "<article>other</article>" + c,
        lambda c: c.replace("<article>", '<article class="recommendation">'),
        lambda c: c + '<span aria-label="122 views"></span>',
        lambda c: c + '<meta name="description" content="122 views">',
    ],
)
def test_owned_count_needs_each_anchor(change):
    missing(read(change(ARTICLE), [POST, EXTRA]))


@pytest.mark.parametrize(
    "record",
    [
        dict(POST, caption=dict(text="120 views")),
        dict(POST, caption=dict(text="0.12K views")),
        dict(POST, caption=None),
        dict(POST, text_post_app_info=dict(reply_to_post_id=None)),
    ],
)
def test_weak_body_or_ambiguous_caption_number(record):
    missing(read(ARTICLE, [record, EXTRA]))


def test_count_needs_identity_and_requested_date():
    missing(read(ARTICLE, [POST, EXTRA], META.split("<meta")[0]))
    missing(read(ARTICLE, [POST, EXTRA], job={k: v for k, v in JOB.items() if k != "at"}))


@pytest.mark.parametrize("label", ["조회수 12,345회", "조회 12,345 회", "조회수: 12,345회"])
def test_header_suffix_with_repeated_target(label):
    head = f'<a href="{LINK}"><h1>Thread</h1><span>{label}</span></a>'
    page = head + f"<article>{BYLINE}{BODY}</article>"
    row = read(page, [POST, EXTRA])
    assert row["status"] == "ok" and row["views"] == 12345 and row["approx"] is False
    for extra in (" 안내", "회", "!", "2", "증가"):
        missing(read(page.replace(label, label + extra), [POST, EXTRA]))


@pytest.mark.parametrize("field", ["quoted_post", "reply_to_post", "reposted_post"])
def test_profile_only_discovers_independent_thread_roots(field):
    root = dict(POST, public_view_count=0)
    tail = dict(POST, code="tail", view_count=99)

    def group(p):
        return dict(thread_items=[dict(post=p)])

    posts = [
        dict(thread_items=[dict(post=root), dict(post=tail)]),
        {field: group(tail)},
        group(dict(tail, is_sponsored=True)),
        group(dict(tail, is_reply=True)),
    ]
    source = f'<link rel="canonical" href="{PROFILE}"><script>' + json.dumps(posts) + "</script>"
    request = dict(v=1, jobs=[dict(id="profile", user=USER, kind="profile")])
    (r,) = worker.run(request, reader=lambda _: source, clock=lambda: AT + 1000)["results"]
    assert r["status"] == "ok" and [p["code"] for p in r["posts"]] == [KEY]
    assert r["posts"][0]["views"] == 0


def test_continuation_repeated_as_group_head_cannot_become_original():
    p = dict(POST, code="Tail")
    groups = [dict(thread_items=[dict(post=POST), dict(post=p)]), dict(thread_items=[dict(post=p)])]
    page = f'<link rel="canonical" href="{PROFILE}"><script>' + json.dumps(groups) + "</script>"
    r = worker.parse(page, USER, None, None, (AT + 1000) * 1000)
    assert [post["code"] for post in r["posts"]] == [KEY]


@pytest.mark.parametrize("posts", [[POST], [POST, EXTRA]])
@pytest.mark.parametrize(
    "markup,n,approx",
    [
        ("<span>0</span><span>views</span>", 0, False),
        ("<bdi>123</bdi> views", 123, False),
        ("<span>1.2</span><strong>K</strong> views", 1200, True),
        ("<span>조회수</span><b>1.2만</b><span>회</span>", 12000, True),
        ("<span>조회수:</span><span>2,123</span>", 2123, False),
        ("<span>2,123</span><span>회 조회</span>", 2123, False),
    ],
)
def test_split_label_in_verified_link(posts, markup, n, approx):
    link = f'<a href="{LINK}">{markup}</a>'
    row = read(ARTICLE.replace(COUNT, link), posts)
    assert row["status"] == "ok" and row["viewReason"] == "label"
    assert row["views"] == n and row["approx"] == approx
    missing(read(link, posts))
    missing(read(ARTICLE.replace(COUNT, link.replace(LINK, OTHER)), posts))


@pytest.mark.parametrize("posts", [[POST], [POST, EXTRA]])
@pytest.mark.parametrize(
    "markup",
    [
        "<span>1</span><span>20 views</span>",
        "<span>120</span><span hidden>views</span>",
        "<span>120</span><strong role='button'>views</strong>",
        "<span>120</span><i>views</i>",
        "<span>120</span><span class='ad'>views</span>",
        "<span>120</span><span aria-label='120 views'>views</span>",
        "<span>120</span><span>views</span> today",
        "<span>120</span><span>views</span><img src='x'>",
        "<span>120</span><span>views</span><span>120</span><span>views</span>",
        "<span>120</span><button>views</button>",
        "<span>120</span></a><a>views",
    ],
)
def test_split_count_cannot_cross_an_ambiguous_boundary(posts, markup):
    link = f'<a href="{LINK}">{markup}</a>'
    missing(read(ARTICLE.replace(COUNT, link), posts))


@pytest.mark.parametrize(
    "markup",
    [
        f'<a href="{OTHER}">120 views</a>',
        "<p hidden>120 views</p>",
        "<blockquote>120 views</blockquote>",
        '<div class="recommendation">120 views</div>',
        '<span aria-label="120 views" aria-hidden="true"></span>',
        "<span>120 views</span><span>120 views</span>",
    ],
)
def test_matching_description_does_not_override_unsafe_ownership(markup):
    missing(read('<meta property="og:description" content="120 views">' + markup))


@pytest.mark.parametrize(
    "markup",
    [
        '<meta property="og:description" content="120 views"><span>120 views</span>',
        '<span aria-label="120 views">120 views</span>',
    ],
)
def test_clean_agreeing_channels(markup):
    row = read(markup)
    assert row["status"] == "ok" and row["views"] == 120


@pytest.mark.parametrize(
    "value,n", [("120 views", 0), ("0 views", 123), ("1.2K views", 0), ("123 views", 120)]
)
@pytest.mark.parametrize("channel", ["label", "accessibility"])
def test_same_target_link_can_disprove_structured_number(value, n, channel):
    link = (
        f'<a href="{LINK}">{value}</a>'
        if channel == "label"
        else f'<a href="{LINK}" aria-label="{value}"></a>'
    )
    posts = [dict(POST, public_view_count=n), EXTRA]
    missing(read(link, posts))
    row = read(link.replace(LINK, OTHER), posts)
    assert row["status"] == "ok" and row["views"] == n


def test_exact_count_agrees_with_rounded_surface():
    row = read(f'<a href="{LINK}">1.2K views</a>', [dict(POST, public_view_count=1214)])
    assert row["status"] == "ok" and row["views"] == 1214 and row["approx"] is False


@pytest.mark.parametrize(
    "label,count,valid",
    [
        ("1.2K views", 1150, True),
        ("1.2K views", 1149, False),
        ("1.2K views", 1299, True),
        ("1.2K views", 1300, False),
        ("조회수 1.20만 회", 12053, True),
        ("조회수 1.20만 회", 13000, False),
        ("조회수 1.2만", 11999, True),
        ("조회수 1.2만", 1200, False),
        ("1.2K views", 0, False),
        ("0.0K views", 1, False),
        ("0.0K views", 0, True),
        ("1.2M views", 1200, False),
        ("1.2M views", 1210000, True),
    ],
)
def test_reject_incompatible_units(label, count, valid):
    row = read(f'<a href="{LINK}">{label}</a>', [dict(POST, view_count=count)])
    if valid:
        assert row["status"] == "ok" and row["views"] == count and row["approx"] is False
    else:
        missing(row)


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("wrap", ["both", "title", "empty"])
@pytest.mark.parametrize(
    "display,actual,valid",
    [
        ("120 views", 0, False),
        ("0 views", 120, False),
        ("120 views", 119, False),
        ("120 views", 120, True),
        ("조회수 1.2천 회", 1234, True),
        ("조회수 1.2천 회", 0, False),
        ("1.2K views", 1149, False),
        ("1.2K views", 1150, True),
        ("1.2K views", 1299, True),
        ("1.2K views", 1300, False),
    ],
)
def test_conflicting_verified_heading_never_becomes_zero_or_overwrites_exact(
    mixed, wrap, display, actual, valid
):
    title = "<h1>Thread</h1>"
    counter = f"<span>{display}</span>"
    start = f'<a href="{LINK}">'
    head = {
        "both": start + title + counter + "</a>",
        "title": start + title + "</a>" + counter,
        "empty": start + "</a>" + title + counter,
    }[wrap]
    page = head + f"<article>{BYLINE}{BODY}</article>"
    extra = [EXTRA] if mixed else []
    # The independent display must itself be attributable to this post.
    assert read(page, [POST, *extra])["status"] == "ok"
    row = read(page, [dict(POST, public_view_count=actual, like_count=7), *extra])
    assert row["likes"] == 7
    if valid:
        assert row["status"] == "ok" and row["views"] == actual and row["approx"] is False
    else:
        missing(row)
        assert row["viewReason"] == "conflicting"


@pytest.mark.parametrize(
    "head",
    [
        f'<a href="{OTHER}"><h1>Thread</h1><span>120 views</span></a>',
        f'<a href="{LINK}"><h1>Thread</h1><p>120 views in my post</p></a>',
        f'<a href="{LINK}"><h1>Thread</h1><span hidden>120 views</span></a>',
        f'<div class="sponsored"><a href="{LINK}"><h1>Thread</h1><span>120 views</span></a></div>',
        "<section><h2>Other title</h2><span>120 views</span></section>",
        f'<a href="{LINK}"><h1>Thread</h1><span>120 views</span></a><span>120 views</span>',
    ],
)
@pytest.mark.parametrize("mixed", [False, True])
def test_other_or_unverified_heading_cannot_override_a_target_record(head, mixed):
    page = head + f"<article>{BYLINE}{BODY}</article>"
    extra = [EXTRA] if mixed else []
    missing(read(page, [POST, *extra]))
    row = read(page, [dict(POST, public_view_count=23), *extra])
    assert row["status"] == "ok" and row["views"] == 23 and not row["approx"]


@pytest.mark.parametrize("counter", ["<span>120 views</span>", '<i aria-label="120 views"></i>'])
@pytest.mark.parametrize(
    "region",
    [
        "<h2>Suggested authors</h2>{}",
        '<div role="heading">Account stats</div>{}',
        "<section><h2>Other</h2><p>statistics</p>{}</section>",
        '<section aria-label="Account">{}</section>',
        '<div role="region" aria-labelledby="unrelated">{}</div>',
        "<h2>{}</h2>",
        '<section aria-labelledby="bad"><h2 id="bad">Another post</h2>{}</section>',
    ],
)
def test_single_record_does_not_own_an_unrelated_section(counter, region):
    missing(read(region.format(counter)))
    assert read(region.format(counter), [dict(POST, view_count=44)])["views"] == 44


@pytest.mark.parametrize("heading", ["Thread", "스레드"])
def test_page_heading_without_a_competing_section(heading):
    page = f'<section aria-labelledby="title"><h1 id="title">{heading}</h1><span>120 views</span></section>'
    assert read(page)["views"] == 120


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.replace(LINK, OTHER, 1),
        lambda s: s.replace(PROFILE + '">', url("other") + '">'),
        lambda s: s.replace("Thread", "Other"),
        lambda s: s.replace("120 views", "120 views today"),
        lambda s: s.replace("120 views", "<span hidden>120 views</span>"),
        lambda s: s.replace("<h1>", "<h1 hidden>"),
        lambda s: s.replace("<article>", "<article data-ad='true'>"),
        lambda s: s.replace("<article>", "<article aria-hidden='true'>"),
        lambda s: s.replace(BYLINE, ""),
        lambda s: s.replace(BYLINE, BYLINE + BYLINE),
        lambda s: s.replace("<span>", "<span role='alert'>"),
    ],
)
def test_combined_title_and_counter_need_the_same_proof_without_suggestions(mutate):
    text = f'<a href="{LINK}"><h1>Thread</h1><span>120 views</span></a><article>{BYLINE}{BODY}</article>'
    missing(read(mutate(text)))


@pytest.mark.parametrize("mixed", [True, False])
def test_independent_publication_time_disagreement_even_without_a_machine_counter(mixed):
    if mixed:
        text = ARTICLE.replace(BYLINE, BYLINE.replace(DATE, "2026-01-01T00:00:00Z"))
        row = read(text, [POST, EXTRA])
    else:
        text = f'<a href="{LINK}"><h1>Thread</h1><span>120 views</span></a><article>{BYLINE}{BODY}</article>'
        row = read(text.replace(DATE, "2000-01-01T00:00:00Z"))
    assert row["status"] == "uncertain" and row["stopDetail"] == "time_mismatch"
    assert not {"views", "approx", "likes", "replies", "itemReason"} & row.keys()


@pytest.mark.parametrize("field", ["public_view_count", "view_count", "like_count"])
@pytest.mark.parametrize("seconds", [-3600, -1, 1, 3600])
@pytest.mark.parametrize("mixed", [False, True])
def test_dedicated_article_time_conflict_blocks_a_structured_measurement(field, seconds, mixed):
    altered = datetime.fromtimestamp(AT + seconds, UTC).isoformat()
    value = 120 if field == "view_count" else 0
    data = dict(POST, **{field: value})
    page = ARTICLE.replace(DATE, altered).replace("120 views", f"{value} views")
    if field == "like_count":
        page = page.replace(COUNT, "")
    r = read(page, [data, EXTRA] if mixed else [data])
    assert r["status"] == "uncertain" and r["stopDetail"] == "time_mismatch"
    assert r["stopReason"] == "unverified"
    assert not {"views", "approx", "likes", "replies", "itemReason", "viewReason"} & r.keys()


@pytest.mark.parametrize(
    "value",
    [
        DATE,
        DATE.replace("+00:00", "Z"),
        DATE.replace("+00:00", ".999999+00:00"),
        "2023-11-15T07:13:20+09:00",
        "2023-11-14T14:13:20-0800",
        "2023-11-14T22:13Z",
        "2023-11-14T23:15:20+09:60",
        "2023-11-15",
        "2023-11-15T07:13:20",
        "unstructured",
        "",
    ],
)
def test_absolute_time_precision_or_unknown_value_is_not_a_conflict(value):
    r = read(ARTICLE.replace(DATE, value), [dict(POST, public_view_count=120)])
    assert r["status"] == "ok" and r["views"] == 120


@pytest.mark.parametrize(
    "variant",
    [
        lambda s: s.replace(LINK, OTHER),
        lambda s: s.replace(PROFILE, url("other"), 1),
        lambda s: s.replace(BODY, "<p>other</p>"),
        lambda s: s.replace("<article>", "<article hidden>"),
        lambda s: s.replace("<article>", '<article class="recommendation">'),
        lambda s: s.replace("<article>", '<article data-ad="true">'),
        lambda s: s.replace("<time ", '<time aria-hidden="true" '),
        lambda s: s.replace("<time ", '<time itemprop="dateModified" '),
        lambda s: s.replace("<time ", '<time aria-label="edited" '),
        lambda s: s.replace("<time ", '<time title="수정됨" '),
        lambda s: s.replace("now</time>", "Edited yesterday</time>"),
        lambda s: s.replace(f"@{USER}</a>", "@someone_else</a>"),
        lambda s: s.replace("<time ", '<time class="last-updated" '),
        lambda s: s.replace("<time ", '<time style="display:none" '),
        lambda s: s.replace("now</time>", "</time>"),
        lambda s: (
            s.replace("<time ", '<time class="irrelevant" ')
            + "<style>.irrelevant{display:none}</style>"
        ),
        lambda s: "<article>not the target</article>" + s,
        lambda s: ARTICLE + s.replace(BODY, "<p>other</p>"),
    ],
)
def test_other_hidden_or_edited_time_cannot_veto_a_valid_counter(variant):
    page = variant(ARTICLE.replace(DATE, "2023-11-14T23:13:20Z"))
    r = read(page, [dict(POST, public_view_count=120)])
    assert r["status"] == "ok" and r["views"] == 120
