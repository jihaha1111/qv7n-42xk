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
    link = url(OWNER, job.get("code"))
    records = [dict(thread_items=[dict(post=p)]) for p in posts] if job == P else posts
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
