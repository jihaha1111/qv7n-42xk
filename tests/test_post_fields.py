"""Conflicting fields in duplicate public records must not broaden their scope."""

import json

import pytest

from collector import worker
from collector.model import url

OWNER, KEY, STAMP = "example", "MockPost", 1_700_000_000
ROOT = dict(
    code=KEY,
    user=dict(username=OWNER, is_private=False),
    taken_at=STAMP,
    text_post_app_info=dict(is_reply=False),
    caption=dict(text="example"),
)
P = dict(id="profile", kind="profile", user=OWNER)
V = dict(id="sample", kind="views", user=OWNER, code=KEY, at=STAMP * 1000, slot=6)


def source(job, posts, markup=""):
    link = url(job["user"], job.get("code"))
    records = (
        [dict(thread_items=[dict(post=p)]) for p in posts] if job["kind"] == "profile" else posts
    )
    return (
        f'<link rel="canonical" href="{link}"><meta property="og:url" content="{link}">'
        + markup
        + "<script>"
        + json.dumps(records)
        + "</script>"
    )


def read(job, posts, markup=""):
    page = source(job, posts, markup)
    return worker.run(dict(v=1, jobs=[job]), reader=lambda _: page, clock=lambda: STAMP + 6 * 3600)[
        "results"
    ][0]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("job", [P, V])
def test_repeated_numbers_without_identity_conflict(reverse, job):
    a = dict(ROOT, public_view_count=0, like_count=1, direct_reply_count=0)
    b = dict(ROOT, view_count="0", like_count=2, repost_count="0", quote_count=None)
    posts = [a, b, ROOT]
    row = read(job, posts[::-1] if reverse else posts)
    assert row["status"] == "ok"
    if job == P:
        assert len(row["posts"]) == 1
        row = row["posts"][0]
    assert row["views"] == row["replies"] == row["reposts"] == 0
    assert row["approx"] is False
    assert "likes" not in row and "quotes" not in row


@pytest.mark.parametrize("bad", [-1, False, True, 1.2, "0.0", "1,000", "1k", 10**15, [], {}])
@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("where", ["extra", "duplicate", "only"])
def test_zero_requires_a_consistent_measurement(bad, job, where):
    first = dict(ROOT, public_view_count=0, like_count=2)
    if where == "duplicate":
        posts = [first, dict(ROOT, public_view_count=bad)]
    elif where == "extra":
        posts = [dict(first, text_post_app_info=dict(is_reply=False, view_count=bad))]
    else:
        posts = [dict(first, public_view_count=bad)]
    row = read(job, posts, "<span>0 views</span>")
    if job == P:
        assert row["status"] == "ok" and len(row["posts"]) == 1
        row = row["posts"][0]
    else:
        assert row["status"] == "missing" and row["viewReason"] == "conflicting"
    assert row["likes"] == 2 and "views" not in row and "approx" not in row


@pytest.mark.parametrize("job", [P, V])
def test_null_is_absence_of_evidence(job):
    row = read(job, [dict(ROOT, view_count=None, public_view_count="0")])
    assert row["status"] == "ok"
    assert (row["posts"][0] if job == P else row)["views"] == 0


@pytest.mark.parametrize("job", [P, V])
def test_valid_identity_conflicting_numbers(job):
    first = dict(ROOT, view_count="8", direct_reply_count=0, like_count=2)
    other = dict(ROOT, public_view_count=9, direct_reply_count=True)
    row = read(job, [first, other])
    if job == P:
        assert row["status"] == "ok" and len(row["posts"]) == 1
        row = row["posts"][0]
    else:
        assert row["status"] == "missing" and row["viewReason"] == "conflicting"
    assert row["likes"] == 2
    assert not {"views", "approx", "replies"} & row.keys()


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "field", ["is_private", "text_post_app_is_private", "is_unavailable", "is_deleted"]
)
def test_secondary_flags_must_not_authorize_access(job, field):
    info = dict(is_reply=False, **{field: True})
    row = read(job, [dict(ROOT, public_view_count=12, text_post_app_info=info)])
    assert row["status"] in ("limited", "uncertain")
    assert row.get("stopDetail") == "access_ambiguous" or row.get("stopReason") == "private_flag"
    assert "views" not in row and "posts" not in row


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("malformed", ["false", 0, 1, [], {}])
def test_unknown_relation(job, malformed):
    row = read(job, [dict(ROOT, is_reply=malformed, public_view_count=0)])
    assert row["status"] == "uncertain" and row["stopDetail"] == "relation_unknown"


@pytest.mark.parametrize("reverse", [False, True])
def test_same_code_looks_like_a_reply_too(reverse):
    posts = [ROOT, dict(ROOT, text_post_app_info=dict(is_reply=True, reply_to_post_id="42"))]
    row = read(P, posts[::-1] if reverse else posts)
    assert row["status"] == "uncertain" and row["stopDetail"] == "relation_unknown"
    assert "posts" not in row


def test_only_conflicting_field_is_removed_across_jobs():
    records = [dict(ROOT, like_count=12, public_view_count=n) for n in (1, 2)]
    pages = iter([source(V, records), source(P, records)])
    first, second = worker.run(
        dict(v=1, jobs=[V, P]), reader=lambda _: next(pages), clock=lambda: STAMP + 6 * 3600
    )["results"]
    assert first["status"] == "missing" and second["status"] == "ok"
    assert "views" not in first and "views" not in second["posts"][0]
    assert first["likes"] == second["posts"][0]["likes"] == 12


def independent(job, original, extra, *, before=False):
    markup = source(job, [original])
    data = json.dumps(extra) if not isinstance(extra, str) else extra
    script = f'<script type="application/json">{data}</script>'
    text = script + markup if before else markup + script
    another = dict(P, id="after", user="another")
    request = dict(v=1, jobs=[job, another])
    hits = []

    def get(link):
        hits.append(link)
        if len(hits) == 1:
            return text
        return source(another, [dict(ROOT, code="Fresh", user=dict(username="another"))])

    rows = worker.run(request, reader=get, clock=lambda: STAMP + 6 * 3600)["results"]
    assert len(hits) == len(rows)
    assert "pk" not in json.dumps(rows)
    return rows


WITH_REFS = dict(ROOT, pk="456", user=dict(ROOT["user"], pk=123), public_view_count=0, like_count=7)


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize(
    "edit,detail",
    [
        (dict(user=dict(username="someone")), "author_mismatch"),
        (dict(user=dict(username=OWNER, pk=124)), "author_mismatch"),
        (dict(taken_at=STAMP + 1), "time_mismatch"),
        (dict(pk=457), "conflicting_data"),
        (dict(is_reply=True), "relation_unknown"),
        (dict(text_post_app_info=dict(reply_to_post_id=333)), "relation_unknown"),
        (dict(text_post_app_info=dict(reply_to_author=dict(username=OWNER))), "relation_unknown"),
        (dict(reposted_post=dict(code="other")), "relation_unknown"),
    ],
)
def test_card_and_standalone_record_must_identify_same_original(job, before, edit, detail):
    (r,) = independent(job, WITH_REFS, WITH_REFS | edit, before=before)
    assert r["status"] == "uncertain" and r["stopDetail"] == detail
    assert not {"posts", "views", "approx", "likes", "itemReason"} & r.keys()


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize(
    "other",
    [
        dict(WITH_REFS, pk=456, user=dict(username=OWNER, pk="123")),
        dict(WITH_REFS, pk="0000456", user=dict(username=OWNER, pk="00123")),
        dict(WITH_REFS, id="not_the_same_field", pk=None),
        dict(WITH_REFS, pk="opaque"),
        dict(
            WITH_REFS,
            pk=789,
            user=dict(username="other", pk=321),
            code="Another",
            public_view_count=7,
        ),
        dict(WITH_REFS, pk=789, code="Another", public_view_count=7),
    ],
)
def test_unrelated_or_unconfirmed_ids_cannot_redirect_a_post(job, before, other):
    r, following = independent(job, WITH_REFS, other, before=before)
    assert r["status"] == following["status"] == "ok"
    row = r["posts"][0] if job == P else r
    assert row["views"] == 0 and row["approx"] is False and row["likes"] == 7


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize(
    "change,field",
    [
        (dict(like_count=8), "likes"),
        (dict(public_view_count=17), "views"),
        (dict(text_post_app_info=dict(is_reply=False, view_count=9)), "views"),
        (dict(text_post_app_info=dict(is_reply=False, like_count=-1)), "likes"),
    ],
)
def test_outer_repeat_can_only_disprove_an_individual_measurement(job, before, change, field):
    r, next_row = independent(job, WITH_REFS, WITH_REFS | change, before=before)
    assert next_row["status"] == "ok"
    data = r["posts"][0] if job == P else r
    assert field not in data
    if field == "views":
        assert data["likes"] == 7 and "approx" not in data
        if job == V:
            assert r["status"] == "missing" and r["viewReason"] == "conflicting"
        else:
            assert r["status"] == "ok" and data["body"] == ROOT["caption"]["text"]
    else:
        assert data["views"] == 0 and data["approx"] is False


def test_standalone_copy_never_adds_metrics_to_a_profile_card():
    r, _ = independent(P, ROOT, dict(ROOT, like_count=9, view_count=10))
    assert set(r["posts"][0]) == {"code", "at", "body"}


@pytest.mark.parametrize("job", [P, V])
def test_intra_object_duplicate_numeric_handle(job):
    obj = json.dumps(WITH_REFS).replace('"pk": "456"', '"pk": 777,"pk": "456"')
    (r,) = independent(job, WITH_REFS, obj)
    assert r["status"] == "uncertain" and r["stopDetail"] == "conflicting_data"


@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize(
    "wrapper",
    [
        dict(is_ad=True),
        dict(text_post_app_info=dict(is_reply=False, reposted_post={"code": "OtherKey"})),
    ],
)
def test_excluded_card_cannot_supply_or_refute_an_originals_metric(before, wrapper):
    excluded = dict(WITH_REFS, **wrapper, public_view_count=999, direct_reply_count=25)
    r = read(P, [excluded, WITH_REFS] if before else [WITH_REFS, excluded])
    assert r["status"] == "ok" and len(r["posts"]) == 1
    (post,) = r["posts"]
    assert post["views"] == 0 and post["likes"] == 7 and "replies" not in post
