"""Synthetic single-resource evidence. No transport and no external fixtures."""

import json
from datetime import UTC, datetime

import pytest

from collector import worker
from collector.model import url

NAME, CODE, TIME = "writer", "Example", 1_700_000_000
WHEN = datetime.fromtimestamp(TIME, UTC).isoformat()
AT, NOW = TIME * 1000, TIME + 21600
P = dict(id="profile", kind="profile", user=NAME)
V = dict(id="views", kind="views", user=NAME, code=CODE, at=AT, slot=6)
U = dict(P, id="other", user="next")
A = dict(username=NAME, is_private=False)
POST = dict(code=CODE, user=A, taken_at=TIME, text_post_app_info=dict(is_reply=False))
CAPTION = "Synthetic note about too many requests."
VISIBLE = dict(POST, caption=dict(text=CAPTION), public_view_count=12)
OTHER = dict(POST, user=dict(username=U["user"]), code="Other", caption=dict(text="next"))
KEY = url(NAME, CODE)
AUTHOR = url(NAME)
CARD = (
    f'<article><a href="{AUTHOR}">@{NAME}</a>'
    f'<a href="{KEY}"><time datetime="{WHEN}">today</time></a>'
    f"<p>{CAPTION}</p></article>"
)
TEXT = {
    "post_deleted": "This post has been deleted.",
    "post_unavailable": "이 게시물을 이용할 수 없습니다.",
    "account_private": "This profile is private.",
    "account_unavailable": "이 계정을 이용할 수 없습니다.",
}


def metadata(link):
    return f'<link rel="canonical" href="{link}"><meta property="og:url" content="{link}">'


def script(record):
    return "<script>" + json.dumps(record, ensure_ascii=False) + "</script>"


def public(job, post=VISIBLE, card=CARD):
    data = post if job["kind"] == "views" else dict(thread_items=[dict(post=post)])
    return metadata(url(job["user"], job.get("code"))) + card + script(data)


def blocked(reason, job=V):
    owner = dict(A)
    post = dict(POST, user=owner)
    if reason == "account_private":
        owner["is_private"] = True
    elif reason == "account_unavailable":
        owner["is_unavailable"] = True
    elif reason == "post_unavailable":
        post["is_unavailable"] = True
    elif reason == "post_deleted":
        post["is_deleted"] = True
    data = post if job["kind"] == "views" else dict(user=owner)
    return metadata(url(NAME, job.get("code"))) + f"<h1>{TEXT[reason]}</h1>" + script(data)


def run(jobs, pages):
    calls = []

    def read(link):
        calls.append(link)
        return pages[len(calls) - 1]

    result = worker.run(dict(v=1, jobs=jobs), reader=read, clock=lambda: NOW)
    assert result["v"] == 1
    return calls, result["results"]


@pytest.mark.parametrize("status", [200, 404, 410])
@pytest.mark.parametrize("reason", list(TEXT))
def test_views_isolation(status, reason):
    account = reason.startswith("account")
    calls, rows = run(
        [V, P, U],
        [
            worker.Received(status, blocked(reason)),
            *([] if account else [public(P)]),
            public(U, OTHER, ""),
        ],
    )
    assert calls == [KEY, *([] if account else [AUTHOR]), url(U["user"])]
    assert rows[0] == dict(
        id=V["id"],
        user=NAME,
        observedAt=NOW * 1000,
        status="error",
        code=CODE,
        at=AT,
        itemReason=reason,
        httpStatus=status,
    )
    if account:
        assert rows[1] == dict(
            id=P["id"], user=NAME, observedAt=NOW * 1000, status="error", itemReason="account_held"
        )
    else:
        assert rows[1]["status"] == "ok"
    assert rows[-1]["status"] == "ok"


@pytest.mark.parametrize("reason", ["account_private", "account_unavailable"])
def test_account_hold_crosses_kinds(reason):
    jobs = [P, V, dict(V, code="NextPost", id="third"), U]
    calls, rows = run(jobs, [blocked(reason, P), public(U, OTHER, "")])
    assert calls == [AUTHOR, url(U["user"])]
    assert [r.get("itemReason") for r in rows] == [reason, "account_held", "account_held", None]
    for row, job in zip(rows[1:3], jobs[1:3], strict=True):
        assert row["code"] == job["code"] and row["at"] == job["at"]
        assert row["status"] == "error" and "views" not in row and "httpStatus" not in row


@pytest.mark.parametrize("reason", list(TEXT))
@pytest.mark.parametrize(
    "extra",
    [
        "<form action='/accounts/login'></form>",
        "<input type=password>",
        "<i aria-label='Sign in to continue'></i>",
        "<iframe src='/captcha'></iframe>",
        "<p>Too many requests</p>",
        "<p>Verify you are human</p>",
        "<div>로그인이 필요합니다.</div>",
    ],
)
def test_global_gate_wins_over_local_notice(reason, extra):
    calls, rows = run([V, P], [blocked(reason) + extra])
    assert calls == [KEY]
    assert rows[0]["status"] == "limited" and "itemReason" not in rows[0]


@pytest.mark.parametrize("reason", list(TEXT))
@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.replace(KEY, AUTHOR, 1),
        lambda p: p.replace(KEY, "https://example.invalid/", 1),
        lambda p: p.replace('<meta property="og:url"', '<meta property="other"'),
        lambda p: p.replace("<h1>", "<h1 hidden>"),
        lambda p: p.replace("<h1>", "<h1 role='alert'>"),
        lambda p: p.replace(str(TIME), str(TIME + 1)),
        lambda p: p.split("<script>")[0],
        lambda p: p.replace('"username": "writer"', '"username": "other"'),
        lambda p: p + "<h2>Second title</h2>",
        lambda p: p + script(VISIBLE),
        lambda p: p + "<article>Ambiguous</article>",
        lambda p: p.replace("<h1>", "<a><h1>") + "</a>",
    ],
)
def test_ambiguous_resource_never_isolated(reason, change):
    calls, rows = run([V, U], [worker.Received(404, change(blocked(reason)))])
    assert calls == [KEY]
    assert rows[0]["status"] in ("limited", "uncertain")
    assert "itemReason" not in rows[0] and "views" not in rows[0]


@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.parametrize("page", ["missing", "<h1>Page not found</h1>", public(V), metadata(KEY)])
def test_bare_http_is_not_proof(status, page):
    calls, rows = run([V, U], [worker.Received(status, page)])
    assert calls == [KEY]
    assert rows[0]["status"] in ("uncertain", "limited") and "itemReason" not in rows[0]


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "body", [CAPTION, "비공개 계정 안내", "로그인 후 확인 안내", "About CAPTCHA prompts"]
)
def test_confirmed_public_caption_only(job, body):
    page = public(job, dict(VISIBLE, caption=dict(text=body)), CARD.replace(CAPTION, body))
    calls, rows = run([job, U], [page, public(U, OTHER, "")])
    assert calls == [url(NAME, job.get("code")), url(U["user"])]
    assert rows[0]["status"] == "ok" and rows[0]["captionSignal"] is True
    assert rows[-1]["status"] == "ok" and "captionSignal" not in rows[-1]
    if job == V:
        assert rows[0]["views"] == 12 and body not in json.dumps(rows[0], ensure_ascii=False)
    else:
        assert rows[0]["posts"][0]["body"] == body


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.replace(CAPTION, "Too many requests", 1),
        lambda p: p.replace("<article>", "<article hidden>"),
        lambda p: p.replace("<p>", "<p role='alert'>"),
        lambda p: p.replace("<p>", "<p class='offscreen'>"),
        lambda p: p.replace("@writer</a>", "@writer</a>") + "<style>p{display:none}</style>",
        lambda p: p.replace("<p>", "<button>").replace("</p>", "</button>"),
        lambda p: p.replace(WHEN, "invalid"),
        lambda p: p.replace(WHEN, "2026-12-01T02:00:00Z"),
        lambda p: p.replace(f'href="{KEY}"><time', f'href="{AUTHOR}"><time'),
        lambda p: p.replace("<article>", "<div>").replace("</article>", "</div>"),
        lambda p: p.replace('"is_private": false', '"is_private": true'),
        lambda p: p.replace('"is_reply": false', '"is_reply": true'),
        lambda p: p.replace('"is_reply": false', '"is_reply": false, "is_promoted": true'),
        lambda p: p.replace('"is_reply": false', '"is_reply": false, "is_unavailable": true'),
        lambda p: p.replace('"is_reply": false', '"is_reply": false, "is_private": true'),
        lambda p: p.replace("og:url", "og:title"),
        lambda p: p + "<p>Too many requests</p>",
        lambda p: p + "<span aria-label='CAPTCHA'></span>",
        lambda p: p + "<input type=password>",
        lambda p: p + "<form action='/login'></form>",
        lambda p: p + script(VISIBLE),
        lambda p: p + "<div>로그인해야 계속</div>",
        lambda p: p + script(dict(VISIBLE, code="other")),
    ],
)
def test_body_must_never_hide_other_signals(job, change):
    calls, rows = run([job, U], [change(public(job))])
    assert len(calls) == 1
    assert rows[0]["status"] in ("limited", "uncertain") and "captionSignal" not in rows[0]
    assert "views" not in rows[0] and "posts" not in rows[0]


@pytest.mark.parametrize("reason", list(TEXT))
@pytest.mark.parametrize("flag", ["is_unavailable", "is_deleted", "is_private", "is_ad"])
def test_secondary_status_disagrees_with_notice(reason, flag):
    page = blocked(reason).replace('"is_reply": false', f'"is_reply": false, "{flag}": true')
    assert page != blocked(reason)
    calls, (row,) = run([V, P], [page])
    assert calls == [KEY]
    assert row["status"] in ("limited", "uncertain") and "itemReason" not in row


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "invitation",
    [
        "로그인하면 더 많은 내용을 볼 수 있습니다.",
        "로그인 후 더 많은 게시물을 확인할 수 있어요.",
        "로그인하시면 더 많은 콘텐츠를 볼 수 있습니다.",
        "로그인하면더많은글을볼 수 있습니다.",
        "Log in to see more",
        "Log in to see more posts",
        "Sign in to view more",
        "로그인",
    ],
)
def test_invitation_still_needs_public_record(job, invitation):
    page = public(job, dict(POST, public_view_count=0), f"<div>{invitation}</div>")
    calls, rows = run([job, U], [page, public(U, OTHER, "")])
    assert len(calls) == 2 and rows[0]["status"] == "ok"
    assert "captionSignal" not in rows[0]
    assert (rows[0] if job == V else rows[0]["posts"][0])["views"] == 0
    _, (unknown,) = run([job, U], [f"<div>{invitation}</div>"])
    assert unknown["status"] == "uncertain" and "views" not in unknown


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "block,reason",
    [
        ("<p>Log in to see more metrics</p>", "page_login"),
        ("<p>로그인하면 더 많은 조회수를 확인할 수 있습니다.</p>", "page_login"),
        ("<p>이 게시글에 접근하려면 로그인하세요.</p>", "page_login"),
        ("<p>계속하려면 로그인</p>", "page_login"),
        ("<h1>Verify your identity</h1>", "page_auth"),
        ("<p>Confirm it’s you</p>", "page_auth"),
        ("<p>Verify that you are human.</p>", "page_auth"),
        ("<i aria-label='Authentication required'></i>", "page_auth"),
        ("<p>보안 확인이 필요합니다.</p>", "page_auth"),
        ("<p>추가 인증이 필요합니다.</p>", "page_auth"),
        ("<input autocomplete='one-time-code'>", "page_auth"),
        ("<input autocomplete='section-form current-password'>", "page_auth"),
        ("<p>Rate limit exceeded</p>", "page_limit"),
        ("<p>Request limit reached</p>", "page_limit"),
        ("<p>요청 한도를 초과했습니다.</p>", "page_limit"),
        ("<p>Too many attempts</p>", "page_limit"),
        ("<p>This account is private.</p>", "page_private"),
        ("<p>이 계정은 비공개입니다.</p>", "page_private"),
    ],
)
def test_gate_with_stale_public_data_halts(job, block, reason):
    page = public(job, dict(POST, public_view_count=7), block)
    calls, (r,) = run([job, U], [page])
    assert len(calls) == 1 and r["status"] == "limited" and r["stopReason"] == reason
    assert not {"views", "posts", "captionSignal", "itemReason"} & r.keys()


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "tag", ["<h1>로그인</h1>", "<h2>Log in</h2>", "<div role='heading'>Sign in</div>"]
)
def test_login_title_alone_is_not_proof_of_a_gate(job, tag):
    calls, (r,) = run([job, U], [public(job, dict(POST, public_view_count=7), tag)])
    assert len(calls) == 1 and r["status"] == "uncertain" and r["stopDetail"] == "access_ambiguous"
    assert not {"views", "posts", "itemReason"} & r.keys()
    calls, (r,) = run(
        [job, U], [public(job, dict(POST, public_view_count=7), tag + "<p>Rate limit exceeded</p>")]
    )
    assert len(calls) == 1 and r["status"] == "limited" and r["stopReason"] == "page_limit"


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "text",
    [
        "Something went wrong.",
        "This page isn’t available.",
        "This post has been deleted.",
        "This content is unavailable.",
        "일시적인 오류가 발생했습니다.",
        "이 게시물은 삭제되었습니다.",
    ],
)
def test_weak_notice_does_not_authorize_item_hold_or_use_stale_counts(job, text):
    page = public(job, dict(POST, public_view_count=42), f"<div role='alert'>{text}</div>")
    calls, (r,) = run([job, U], [page])
    assert len(calls) == 1 and r["status"] == "uncertain" and r["stopDetail"] == "access_ambiguous"
    assert not {"views", "posts", "captionSignal", "itemReason"} & r.keys()


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize(
    "text",
    [
        "Verify your identity",
        "Rate limit exceeded",
        "이 게시물은 삭제되었습니다.",
        "이 계정은 비공개입니다.",
        "Something went wrong.",
        "Authentication required",
    ],
)
def test_verified_caption_does_not_become_a_gate_or_mute_a_real_gate(job, text):
    page = public(job).replace(CAPTION, text)
    calls, rows = run([job, U], [page, public(U, OTHER, "")])
    assert len(calls) == 2 and rows[0]["status"] == "ok" and rows[0]["captionSignal"] is True
    calls, (r,) = run([job, U], [page + "<i aria-label='Authentication required'></i>"])
    assert len(calls) == 1 and r["status"] in ("uncertain", "limited") and "captionSignal" not in r


@pytest.mark.parametrize(
    "gate",
    [
        "<input autocomplete='one-time-code'>",
        "<h1>Sign in to continue</h1>",
        "<p>Rate limit reached</p>",
        "<p>Log in to see more metrics</p>",
        "<p>Verify your identity</p>",
    ],
)
def test_account_hold_cannot_hide_additional_authentication_or_limit(gate):
    calls, (r,) = run([V, P], [blocked("account_private") + gate])
    assert calls == [KEY] and r["status"] == "limited" and "itemReason" not in r


@pytest.mark.parametrize(
    "page,detail",
    [
        ("", "html_invalid"),
        ("<meta http-equiv=refresh>", "html_refresh"),
        (metadata(AUTHOR), "location_mismatch"),
        (metadata(KEY), "target_missing"),
        (metadata(KEY) + script(OTHER | {"code": CODE}), "author_mismatch"),
        (metadata(KEY) + script(POST | {"is_reply": True}), "relation_unknown"),
        (metadata(KEY) + script(POST | {"taken_at": TIME + 1}), "time_mismatch"),
        (metadata(KEY) + script({"code": CODE}), "schema_changed"),
        (metadata(KEY) + "<h1>Page not found</h1>", "access_ambiguous"),
    ],
)
def test_stop_details_are_closed_and_nonidentifying(page, detail):
    calls, rows = run([V, P], [worker.Received(200, page)])
    assert calls == [KEY] and rows[0]["stopReason"] == "unverified"
    assert rows[0]["httpStatus"] == 200 and rows[0]["stopDetail"] == detail
    assert rows[0]["status"] == "uncertain" and "itemReason" not in rows[0]


@pytest.mark.parametrize("key", ["is_deleted", "is_unavailable"])
@pytest.mark.parametrize("job", [P, V])
def test_machine_flag_without_notice_is_not_success(job, key):
    page = public(job, dict(POST, view_count=42, **{key: True}), "")
    _, (row,) = run([job, U], [page])
    assert row["status"] == "uncertain" and row["stopDetail"] == "access_ambiguous"


def test_conflicting_profile_identity_halts():
    page = public(P, dict(POST, like_count=1), "") + script(
        dict(thread_items=[dict(post=dict(POST, taken_at=TIME - 1, like_count=1))])
    )
    calls, (row,) = run([P, V], [page])
    assert (
        calls == [AUTHOR]
        and row["status"] == "uncertain"
        and row["stopDetail"] == "conflicting_data"
    )


@pytest.mark.parametrize("views", [None, 0, 123])
def test_changing_reaction_is_not_an_access_failure(views):
    p = dict(POST, view_count=views, like_count=2, direct_reply_count=0)
    page = metadata(KEY) + script([p, dict(p, like_count=3)])
    calls, (row, other) = run([V, U], [page, public(U, OTHER, "")])
    assert len(calls) == 2 and row["replies"] == 0 and "likes" not in row
    assert other["status"] == "ok" and row["status"] == ("missing" if views is None else "ok")
    assert row.get("views") == views and "stopReason" not in row


def test_confirmed_reply_only_has_no_originals_and_no_recheck_command():
    p = dict(
        POST, text_post_app_info=dict(is_reply=True, reply_to_post_id="123", reply_to_author=A)
    )
    page = public(P, p, "")
    calls, (row, other) = run([P, U], [page, public(U, OTHER, "")])
    assert len(calls) == 2 and other["status"] == "ok"
    assert row == dict(id=P["id"], user=NAME, status="missing", observedAt=NOW * 1000)


@pytest.mark.parametrize(
    "patch",
    [
        {"user": dict(username="other", is_private=False)},
        {"user": dict(username=NAME)},
        {"user": dict(username=NAME, is_private=True)},
        {"is_reply": False},
        {"taken_at": NOW + 123},
        {"is_sponsored": True},
        {"is_unavailable": True},
        {"text_post_app_info": dict(is_reply=True)},
        {"text_post_app_info": dict(is_reply=True, reply_to_post_id="0")},
    ],
)
def test_uncertain_reply_only_keeps_halt(patch):
    p = dict(POST, text_post_app_info=dict(is_reply=True, reply_to_post_id="123")) | patch
    calls, (row,) = run([P, U], [public(P, p, "")])
    assert calls == [AUTHOR] and row["status"] in {"limited", "uncertain"}


def test_split_notice_heading_and_ordinary_nested_div():
    text = (
        blocked("post_deleted")
        .replace("<h1>This post", '<div role="heading"><div>This post</div>')
        .replace("</h1>", "</div>")
    )
    calls, rows = run([V, P], [text, public(P)])
    assert calls == [KEY, AUTHOR] and rows[0]["itemReason"] == "post_deleted"
    assert rows[1]["status"] == "ok"
    text = text.replace("<div>This", "<div hidden>This")
    calls, rows = run([V, P], [text])
    assert calls == [KEY] and rows[0]["status"] == "uncertain"


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("name", ["suggestions", "caption", "quoted_post"])
def test_embedded_evidence_never_confirms_a_recipient_hold_or_mutes_a_warning(job, name):
    for markup in (blocked("account_private", job), public(job)):
        front, content = markup.split("<script>")
        page = front + script({name: json.loads(content.removesuffix("</script>"))})
        calls, rows = run([job, U], [page, public(U)])
        assert len(calls) == len(rows) == 1
        assert rows[0]["status"] in {"uncertain", "limited"}
        assert not {"itemReason", "captionSignal", "posts", "views"} & rows[0].keys()
