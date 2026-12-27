"""Check independent access responses without interpreting authors' words."""

import json

import pytest

from collector import worker
from collector.model import url

USER, CODE, STAMP = "example", "Example", 1_700_000_000
P = dict(id="p", kind="profile", user=USER)
V = dict(id="v", kind="views", user=USER, code=CODE, at=STAMP * 1000, slot=6)
ROOT = dict(
    user=dict(username=USER, is_private=False),
    code=CODE,
    taken_at=STAMP,
    text_post_app_info=dict(is_reply=False),
    caption=dict(text="sample"),
    public_view_count=0,
)


def script(value):
    if not isinstance(value, str):
        value = json.dumps(value)
    return '<script type="application/json">' + value + "</script>"


def page(job, root=ROOT):
    link = url(USER, job.get("code"))
    data = root if job == V else dict(thread_items=[dict(post=root)])
    return (
        f'<link rel="canonical" href="{link}"><meta property="og:url" content="{link}">'
        + script(data)
    )


def run(job, sample):
    other = P if job == V else V
    hits = []

    def reader(link):
        hits.append(link)
        return worker.Received(200, sample if len(hits) == 1 else page(other))

    rows = worker.run(dict(v=1, jobs=[job, other]), reader=reader, clock=lambda: STAMP + 21600)[
        "results"
    ]
    assert len(hits) == sum(r.get("itemReason") != "account_held" for r in rows)
    return rows


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize(
    "signal,reason",
    [
        (dict(user=dict(username=USER, is_private=True)), "private_flag"),
        (dict(username="@EXAMPLE", text_post_app_is_private=True), "private_flag"),
        (dict(account=dict(username=USER, is_unavailable=True)), "access_ambiguous"),
        (dict(username=USER, is_deleted=True), "access_ambiguous"),
        (dict(username=USER, is_private=0), "access_ambiguous"),
        (dict(ROOT, is_deleted=True), "access_ambiguous"),
        (
            dict(ROOT, text_post_app_info=dict(is_reply=False, is_unavailable=True)),
            "access_ambiguous",
        ),
        (dict(status="fail", message="login_required"), "page_login"),
        ([dict(status="FAILED", error_code=" CHALLENGE_REQUIRED ")], "page_auth"),
        (dict(status="error", error_type="two_factor_required"), "page_auth"),
        (dict(status="fail", error="rate_limit_exceeded", description="example"), "page_limit"),
        (dict(status="fail", message="too_many_requests"), "page_limit"),
        (dict(status="fail", message="internal_error"), "access_ambiguous"),
        (dict(status="fail", errors=[]), "access_ambiguous"),
        (dict(status="fail"), "access_ambiguous"),
        (
            dict(status="fail", message="login_required", error_type="rate_limited"),
            "access_ambiguous",
        ),
        (dict(redirect="/accounts/login/"), "access_ambiguous"),
        ('{"status":"fail","message":"login_required","status":"ok"}', "conflicting_data"),
        ('{"message":"login_required","message":"other","status":"fail"}', "conflicting_data"),
    ],
)
def test_foreground_content_does_not_grant_access(job, first, signal, reason):
    normal, block = page(job), script(signal)
    (row,) = run(job, block + normal if first else normal + block)
    assert row["httpStatus"] == 200 and row["retryAfter"] == "absent"
    if reason in {"access_ambiguous", "conflicting_data"}:
        assert row["status"] == "uncertain" and row["stopReason"] == "unverified"
        assert row["stopDetail"] == reason
    else:
        assert row["status"] == "limited" and row["stopReason"] == reason
    assert not {"posts", "views", "approx", "itemReason", "viewReason"} & row.keys()


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "extra",
    [
        dict(suggestions=[dict(username="other", is_private=True)]),
        dict(user=dict(username="another", is_unavailable=True)),
        dict(user=dict(username=USER, is_private=None)),
        dict(status="ok", message="login_required"),
        dict(message="rate_limit_exceeded"),
        dict(status="ok", translations=[dict(status="fail", message="login_required")]),
        dict(login_button=dict(redirect="/accounts/login/")),
        dict(redirect="/@loginwriter"),
        dict(caption=dict(username=USER, is_private=True)),
        dict(ROOT, code="OtherPost", is_deleted=True),
    ],
)
def test_unrelated_metadata_does_not_implicate_the_target(job, extra):
    body = json.dumps({"status": "fail", "message": "login_required"})
    rows = run(job, page(job, dict(ROOT, caption=dict(text=body))) + script(extra))
    assert [r["status"] for r in rows] == ["ok", "ok"]
    for row in rows:
        assert (row if row["id"] == V["id"] else row["posts"][0])["views"] == 0


@pytest.mark.parametrize("job", [P, V])
def test_page_error_preempts_single_account_hold(job):
    key = url(USER, job.get("code"))
    author = dict(user=dict(username=USER, is_private=True))
    if job == V:
        author.update(code=CODE, taken_at=STAMP)
    sample = (
        f'<link rel="canonical" href="{key}"><meta property="og:url" content="{key}">'
        "<h1>This profile is private</h1>" + script(author)
    )
    held = run(job, sample)
    assert [r["itemReason"] for r in held] == ["account_private", "account_held"]
    (r,) = run(job, sample + script(dict(status="fail", message="challenge_required")))
    assert r["status"] == "limited" and r["stopReason"] == "page_auth"


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("first", [False, True])
@pytest.mark.parametrize(
    "error,expected",
    [
        (dict(status="error", data=None), "access_ambiguous"),
        (dict(status="failed", code=403), "access_ambiguous"),
        (dict(status="fail", redirect="/challenge/", extra=True), "access_ambiguous"),
        (dict(status="fail", error=dict(message="checkpoint_required")), "page_auth"),
        (dict(data=None, errors=[dict(message="login_required")]), "page_login"),
        (dict(errors=[dict(message="login_required")]), "page_login"),
        (dict(errors=[dict(message="unknown")], extensions={}), "access_ambiguous"),
        (dict(data=None, errors=[dict(error_type="rate_limited")]), "page_limit"),
        (dict(data={}, errors=[dict(message="unknown")]), "access_ambiguous"),
        (dict(data={}, errors="invalid"), "access_ambiguous"),
        (dict(data=None, errors=[None]), "access_ambiguous"),
        (
            dict(
                data=None,
                errors=[dict(message="login_required"), dict(error_type="challenge_required")],
            ),
            "access_ambiguous",
        ),
        (
            dict(data=None, errors=[dict(message="login_required"), dict(message="unknown")]),
            "access_ambiguous",
        ),
        (dict(data=None, errors=[dict(message="login_required")], status="ok"), "access_ambiguous"),
        ('{"data":null,"errors":[{"message":"login_required"}],"errors":[]}', "conflicting_data"),
    ],
)
def test_independent_failure_envelopes(job, first, error, expected):
    html, extra = page(job), script(error)
    (row,) = run(job, extra + html if first else html + extra)
    assert row["httpStatus"] == 200 and row["retryAfter"] == "absent"
    assert row["status"] == ("limited" if expected.startswith("page_") else "uncertain")
    assert row.get("stopDetail", row.get("stopReason")) == expected
    assert not {"posts", "views", "approx", "itemReason", "viewReason"} & row.keys()


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "metadata",
    [
        dict(data={}, errors=[]),
        dict(data={}, errors=None, status="ok"),
        dict(data={}, message="login_required"),
        dict(caption=dict(status="fail", error="login_required")),
        dict(translations=dict(data=None, errors=[dict(message="login_required")])),
        dict(error=dict(message="login_required")),
        dict(errors=["login_required"], language="test"),
    ],
)
def test_ordinary_metadata_without_a_failed_response(job, metadata):
    assert [r["status"] for r in run(job, page(job) + script(metadata))] == ["ok", "ok"]


CONTAINERS = (
    "caption",
    "text",
    "body",
    "description",
    "biography",
    "suggestions",
    "recommended_posts",
    "related_posts",
    "suggested_users",
    "recommendations",
)


def wrap(job, record, key):
    grouped = record if job == V else dict(thread_items=[dict(post=record)])
    return script({key: [grouped]})


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("key", CONTAINERS)
def test_secondary_record_alone_is_not_a_verified_target(job, key):
    markup = page(job).split("<script", 1)[0] + wrap(job, ROOT, key)
    (row,) = run(job, markup)
    assert row["status"] == "uncertain"
    assert not {"posts", "views", "likes", "itemReason"} & row.keys()


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("key", CONTAINERS)
@pytest.mark.parametrize("before", [True, False])
def test_secondary_copy_cannot_supply_a_metric_or_create_an_original(job, key, before):
    target = dict(ROOT)
    target.pop("public_view_count")
    real = page(job, target)
    extra = wrap(job, dict(ROOT, like_count=1), key)
    current, other = run(job, extra + real if before else real + extra)
    assert other["status"] == "ok"
    if job == V:
        assert current["status"] == "missing"
        record = current
    else:
        assert current["status"] == "ok"
        (record,) = current["posts"]
    assert not {"views", "approx", "likes"} & record.keys()


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("key", CONTAINERS)
def test_other_author_in_a_secondary_container_does_not_block_a_verified_target(job, key):
    other = dict(ROOT, user=dict(username="another"), code="Another", public_view_count=77)
    row, following = run(job, wrap(job, other, key) + page(job))
    assert row["status"] == following["status"] == "ok"
    if job == P:
        (row,) = row["posts"]
    assert row["views"] == 0 and row["code"] == CODE


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "mime", ["", "application/json", "application/ld+json", "APPLICATION/JSON; charset=utf-8"]
)
@pytest.mark.parametrize("prefix", ["\ufeff", " \t\ufeff\n"])
@pytest.mark.parametrize(
    "message,reason",
    [
        ("login_required", "page_login"),
        ("rate_limited", "page_limit"),
        ("challenge_required", "page_auth"),
    ],
)
def test_byte_order_mark_must_not_mask_a_gate(job, mime, prefix, message, reason):
    body = json.dumps({"status": "fail", "message": message})
    (row,) = run(job, page(job) + f'<script type="{mime}">{prefix}{body}</script>')
    assert row["status"] == "limited" and row["stopReason"] == reason
    assert row["httpStatus"] == 200


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("payload", ["not a document", "<broken>", "[", "false extra", "'invalid'"])
def test_invalid_declared_data_block_is_not_evidence_of_access(job, payload):
    (row,) = run(job, page(job) + script(payload))
    assert row["status"] == "uncertain" and row["stopDetail"] == "html_invalid"
    assert "posts" not in row and "views" not in row


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "extra",
    [
        '<script type="text/javascript">ordinaryCode()</script>',
        '<script>var label = "login_required";</script>',
        script(""),
        script("null"),
        script("123"),
        script('"login_required"'),
        script('\ufeff{"translations":{"message":"login_required"}}'),
    ],
)
def test_ordinary_script_or_literal_does_not_imply_a_gate(job, extra):
    first, second = run(job, page(job) + extra)
    assert first["status"] == second["status"] == "ok"
