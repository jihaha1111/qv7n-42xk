"""Conservative parsing of incomplete, repeated and contradictory markup."""

import json

import pytest

from collector import worker
from collector.model import url

USER, CODE, SECONDS = "example", "TestPost", 1_700_000_000
P = dict(id="p", user=USER, kind="profile")
V = dict(id="v", user=USER, kind="views", at=SECONDS * 1000, code=CODE, slot=6)
ROOT = dict(
    code=CODE,
    taken_at=SECONDS,
    user=dict(username=USER, is_private=False),
    text_post_app_info=dict(is_reply=False),
    caption=dict(text="sample"),
    public_view_count=0,
    like_count=1,
)


def source(job, post=ROOT):
    loc = url(USER, job.get("code"))
    data = post if job == V else dict(thread_items=[dict(post=post)])
    return (
        f'<link rel="canonical" href="{loc}"><meta property="og:url" content="{loc}">'
        + "<script>"
        + json.dumps(data)
        + "</script>"
    )


def result(job, page):
    (r,) = worker.run(dict(v=1, jobs=[job]), reader=lambda _: page, clock=lambda: SECONDS + 21600)[
        "results"
    ]
    return r


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "add,why",
    [
        ('<link rel="alternate CANONICAL" href="wrong">', "location_mismatch"),
        ('<meta name=" OG:URL " content="wrong">', "location_mismatch"),
        ('<meta property="Og:Url" content="wrong">', "location_mismatch"),
        ('<link rel="canonical" href="wrong" href="/other">', "html_invalid"),
        ('<meta http-equiv=" refresh " http-equiv="never">', "html_refresh"),
        ('<div aria-label="Log in to continue" aria-label="harmless">x</div>', "html_invalid"),
        ('<script>{"unclosed":', "html_invalid"),
        ('<script type="application/json">[{"user":</script>', "html_invalid"),
        ('<script type="application/ld+json;charset=utf-8">{</script>', "html_invalid"),
        ("<style>span{display:none}", "html_invalid"),
    ],
)
def test_incomplete_or_contradictory_markup(job, add, why):
    r = result(job, source(job) + add)
    assert r["status"] == "uncertain" and r["stopDetail"] == why
    assert "views" not in r and "posts" not in r


@pytest.mark.parametrize("job", [P, V])
def test_owner_alone_is_not_a_page_address(job):
    html = source(job)
    r = result(job, html[html.index("<script>") :])
    assert r["status"] == "uncertain" and r["stopDetail"] == "location_mismatch"


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "tag",
    [
        "<input type=password type=text>",
        "<input type=text type=password>",
        '<form action="/login" action="/other"></form>',
        '<button formaction="/challenge">continue</button>',
        '<iframe src="/verify" src="other"></iframe>',
    ],
)
def test_duplicate_attribute_cannot_cover_a_gate(job, tag):
    r = result(job, source(job) + tag)
    assert r["status"] == "limited"
    assert r["stopReason"] in ("page_login", "page_auth", "password_input")
    assert not {"captionSignal", "posts", "views", "itemReason"} & r.keys()


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "field,original,bad",
    [
        ("username", json.dumps(USER), '"different"'),
        ("taken_at", str(SECONDS), "100"),
        ("is_private", "false", "true"),
        ("is_reply", "false", "true"),
        ("code", json.dumps(CODE), '"Other"'),
        ("text", '"sample"', '"untrusted"'),
    ],
)
def test_duplicate_identity_is_indeterminate(job, field, original, bad):
    token = f'"{field}": {original}'
    page = source(job).replace(token, f'"{field}": {bad}, ' + token)
    r = result(job, page)
    assert r["status"] == "uncertain" and r["stopDetail"] == "conflicting_data"
    assert not {"views", "posts", "itemReason"} & r.keys()


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "field,original,bad",
    [
        ("public_view_count", "0", "8"),
        ("like_count", "1", "3"),
    ],
)
def test_duplicate_count_is_quarantined_individually(job, field, original, bad):
    token = f'"{field}": {original}'
    page = source(job).replace(token, f'"{field}": {bad}, ' + token)
    r = result(job, page)
    if job == P:
        assert r["status"] == "ok"
        r = r["posts"][0]
    if field == "like_count":
        assert r["views"] == 0 and "likes" not in r
    else:
        assert "views" not in r and "approx" not in r and r["likes"] == 1
        if job == V:
            assert r["status"] == "missing" and r["viewReason"] == "conflicting"


@pytest.mark.parametrize("job", [P, V])
def test_normalized_metadata_and_plain_javascript(job):
    page = source(job).replace("canonical", "CanoniCal").replace("og:url", "OG:URL")
    page += (
        "<script>function example(){ return false; }</script><script>{ someJavascript(); }</script>"
    )
    r = result(job, page)
    assert r["status"] == "ok"
    assert (r if job == V else r["posts"][0])["views"] == 0


@pytest.mark.parametrize("job", [P, V])
def test_unrelated_page_settings_and_assets_do_not_stop_discovery(job):
    settings = '<script>{"settings":{"scale":2,"scale":1}}</script>'
    r = result(job, source(job) + settings + '<input type=image src="/login-logo.png">')
    assert r["status"] == "ok"
    contradictory = '<script>{"other":{"username":"different"},"other":null}</script>'
    r = result(job, source(job) + contradictory)
    assert r["status"] == "uncertain" and r["stopDetail"] == "conflicting_data"
