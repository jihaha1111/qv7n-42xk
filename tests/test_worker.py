import json
import subprocess
import sys
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest

from collector import recent, worker
from collector.model import url

HERE = Path(__file__).parent / "fixtures"
JOBS = json.loads((HERE / "jobs.json").read_text())
P, V = JOBS["jobs"]
NAME = P["user"]
KEY = V["code"]
AT = V["at"]
NOW = AT + 3600000 * 6
ROOT = dict(
    code=KEY,
    user=dict(username=NAME),
    taken_at=AT // 1000,
    text_post_app_info=dict(is_reply=False),
    caption=dict(text="example\nline"),
)


def html(*posts, detail=False, notice="", location=True):
    data = list(posts) if detail else [dict(thread_items=[dict(post=x)]) for x in posts]
    tag = f'<link rel="canonical" href="{url(NAME, KEY if detail else None)}">' if location else ""
    return tag + notice + "<script>" + json.dumps(data) + "</script>"


def execute(jobs, *pages):
    requested = []

    def read(link):
        page = pages[len(requested)]
        requested.append(link)
        if isinstance(page, Exception):
            raise page
        return page

    result = worker.run(dict(v=1, jobs=jobs), reader=read, clock=lambda: NOW / 1000)
    assert result["v"] == 1 and len(result["results"]) == len(requested)
    assert all(r["observedAt"] == NOW for r in result["results"])
    return result["results"]


def test_profiles():
    data = dict(
        ROOT,
        like_count=0,
        public_view_count=0,
        text_post_app_info=dict(
            is_reply=False,
            pinned_post_info=dict(is_pinned_to_profile=True),
            direct_reply_count=1,
            repost_count=2,
            quote_count=3,
        ),
    )
    reply = dict(ROOT, code="Reply", text_post_app_info=dict(is_reply=True))
    other = dict(ROOT, code="Other", user=dict(username="other"))
    repost = dict(ROOT, text_post_app_info=dict(is_reply=False, reposted_post=other))
    group = dict(thread_items=[dict(post=data), dict(post=reply), dict(post=other)])
    page = (
        html(data, reply, repost, notice="Log in to see more")
        + f"<script>{json.dumps(group)}</script>"
    )
    (row,) = execute([P], page)
    assert row["posts"] == [
        dict(
            code=KEY,
            at=AT,
            body="example\nline",
            likes=0,
            views=0,
            approx=False,
            replies=1,
            reposts=2,
            quotes=3,
        )
    ]


@pytest.mark.parametrize(
    "doc",
    [
        html(ROOT, dict(ROOT, taken_at=AT // 1000 - 1)),
        html(dict(ROOT, user={})),
        html(dict(ROOT, taken_at=NOW // 1000 + 1)),
        html(dict(ROOT, text_post_app_info={})),
        html(dict(ROOT, caption=dict(text="😀" * 2501))),
        html(dict(ROOT, caption=None)),
        html(dict(ROOT, text_post_app_info=dict(is_reply=True))),
        html(ROOT).replace(NAME, "other"),
        "Log in",
        "",
        TimeoutError("no response"),
    ],
)
def test_uncertain_profile_stops_detail(doc):
    (row,) = execute([P, V], doc)
    assert row["status"] == "uncertain" and "posts" not in row


@pytest.mark.parametrize(
    "notice",
    [
        "Login required",
        "Log in to see this post",
        "Sign in to continue",
        "로그인 후 확인 가능합니다",
        "보려면 로그인",
        "로그인해야 계속",
        "Too many requests",
        "비공개 계정",
        '<input type="password">',
        '<div aria-label="Verify you are human">',
    ],
)
def test_access_stops_profile(notice):
    (row,) = execute([V, P], html(ROOT, detail=True, notice=notice))
    assert row["status"] == "limited" and "views" not in row
    assert "viewReason" not in row


@pytest.mark.parametrize(
    "doc",
    [
        html(ROOT, detail=True, location=False),
        html(ROOT, detail=True).replace(KEY, "Wrong", 1),
        html(dict(ROOT, taken_at=AT // 1000 + 1), detail=True),
        html(ROOT, dict(ROOT, user=dict(username="other")), detail=True),
        html(dict(ROOT, text_post_app_info=dict(is_reply=True)), detail=True),
        html(dict(ROOT, user={"username": NAME, "is_private": True}), detail=True),
        html(dict(ROOT, code="other"), detail=True),
        html(ROOT, detail=True) + '<link rel="canonical" href="/wrong">',
    ],
)
def test_invalid_detail_stops_profile(doc):
    (row,) = execute([V, P], doc)
    assert row["status"] in ("limited", "uncertain")
    assert row["code"] == KEY and row["at"] == AT and "views" not in row
    assert "viewReason" not in row


@pytest.mark.parametrize(
    "doc,reason",
    [
        (html(ROOT, detail=True), "absent"),
        (html(dict(ROOT, public_view_count=1, view_count=2), detail=True), "conflicting"),
        (
            html(dict(ROOT, caption=dict(text="123 views")), notice="123 views", detail=True),
            "caption_only",
        ),
        (html(ROOT, detail=True, notice="123 views 789 views"), "conflicting"),
    ],
)
def test_missing_isolated(doc, reason):
    row, profile = execute([V, P], doc, html(ROOT))
    assert row == dict(
        id=V["id"], user=NAME, status="missing", code=KEY, at=AT, observedAt=NOW, viewReason=reason
    )
    assert profile["status"] == "ok" and "viewReason" not in profile


@pytest.mark.parametrize(
    "page,count,approx,reason",
    [
        (html(dict(ROOT, view_count=0), detail=True), 0, False, "matched_id"),
        (html(ROOT, detail=True, notice="조회수 1.2만"), 12000, True, "label"),
        (html(ROOT, detail=True, notice="123 views"), 123, False, "label"),
        (
            html(ROOT, detail=True, notice='<span aria-label="123 views"></span>'),
            123,
            False,
            "accessibility",
        ),
        (
            html(ROOT, detail=True, notice='<meta property="og:description" content="123 views">'),
            123,
            False,
            "description",
        ),
    ],
)
def test_views_no_expected_time(page, count, approx, reason):
    job = {k: v for k, v in V.items() if k not in ("slot", "at")}
    (row,) = execute([job], page)
    assert row == dict(
        id=V["id"],
        user=NAME,
        status="ok",
        code=KEY,
        at=AT,
        observedAt=NOW,
        views=count,
        approx=approx,
        viewReason=reason,
    )


def test_bad_jobs_and_duplicates():
    jobs = [
        dict(V, id="a", at=AT // 1000),
        dict(V, id="b", slot=72),
        dict(V, id="c", code="../bad"),
        dict(P, id="d", user="not/a/path"),
        P,
        dict(P, id="e"),
        V,
        dict(V, id="f", slot=12),
    ]
    calls = []

    def read(link):
        calls.append(link)
        return html(ROOT, detail=link.endswith(KEY))

    rows = worker.run(dict(v=1, jobs=jobs), reader=read)["results"]
    assert [r["status"] for r in rows] == ["error"] * 4 + ["ok", "error", "missing", "error"]
    assert calls == [url(NAME), url(NAME, KEY)]


@pytest.mark.parametrize(
    "status,headers,expected",
    [
        (429, {}, "limited"),
        (200, {"Retry-After": ""}, "limited"),
        (503, {"Retry-After": "bad"}, "limited"),
        (302, {"Location": "/accounts/login"}, "limited"),
        (302, {"Location": "/elsewhere"}, "uncertain"),
        (403, {}, "limited"),
        (404, {}, "uncertain"),
        (200, {}, "ok"),
    ],
)
def test_transport(monkeypatch, status, headers, expected):
    calls = []

    class Mock:
        def __init__(self, host, timeout, port=None):
            assert host == "www.threads.com" and timeout > 0

        def connect(self):
            pass

        def request(self, method, path, headers):
            calls.append((method, path))

        def getresponse(self):
            msg = Message()
            msg["Content-Type"] = "text/html"
            for key, v in headers.items():
                msg[key] = v
            return SimpleNamespace(
                headers=msg, status=status, getheader=msg.get, read=lambda n: html(ROOT).encode()
            )

        def close(self):
            calls.append("closed")

    monkeypatch.setattr(recent, "hosted", lambda: None)
    monkeypatch.setattr(recent, "now", lambda: recent.START + 1)
    monkeypatch.setattr(recent.http.client, "HTTPSConnection", Mock)
    jobs = [P] if expected == "ok" else [P, V]
    rows = worker.run(dict(v=1, jobs=jobs), reader=lambda link: recent.fetch(link, recent.END))[
        "results"
    ]
    assert [r["status"] for r in rows] == [expected]
    assert calls == [("GET", "/@" + NAME), "closed"]


def cli(args, line):
    env = {"PYTHONPATH": str(HERE.parents[1] / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
    p = subprocess.run(
        [sys.executable, "-m", "collector.worker", *args],
        input=line,
        capture_output=True,
        env=env,
        timeout=5,
    )
    assert not p.stderr and len(p.stdout.splitlines()) == 1
    return p.returncode, json.loads(p.stdout)


def test_fixture_cli():
    rc, r = cli(["--fixture", str(HERE / "worker.json")], (HERE / "jobs.json").read_bytes())
    assert rc == 0 and [x["status"] for x in r["results"]] == ["ok", "ok"]
    assert r["results"][1]["views"] == 123
    assert r["results"][0]["posts"][0]["at"] == AT


@pytest.mark.parametrize(
    "s",
    [
        b'{"v":1,"v":1,"jobs":[]}',
        b"{",
        b'{"v":true,"jobs":[]}',
        json.dumps(dict(v=1, jobs=[P, P])).encode(),
        b"x" * (worker.MAX_LINE + 1),
    ],
)
def test_invalid_cli(s):
    assert cli(["--fixture", str(HERE / "worker.json")], s) == (2, {"v": 1, "results": []})


def test_no_live_default():
    assert cli([], json.dumps(JOBS).encode()) == (2, {"v": 1, "results": []})


def test_fixture_does_not_fallback(tmp_path):
    path = tmp_path / "empty.json"
    path.write_text("{}")
    rc, r = cli(["--fixture", str(path)], (HERE / "jobs.json").read_bytes())
    assert rc == 0 and [x["status"] for x in r["results"]] == ["uncertain"]


def test_nested_quote_not_another_profile_root():
    quoted = dict(ROOT, code="Quoted")
    source = html(dict(ROOT, extra=dict(thread_items=[dict(post=quoted)])))
    (row,) = execute([P], source)
    assert [x["code"] for x in row["posts"]] == [KEY]


def test_unscoped_visible_label_on_multi_post_document():
    (row,) = execute([V], html(ROOT, dict(ROOT, code="extra"), detail=True, notice="42 views"))
    assert row["status"] == "missing" and "views" not in row
    assert row["viewReason"] == "mixed_label_unbound"


@pytest.mark.parametrize("basis", ["label", "accessibility"])
@pytest.mark.parametrize("scope", ["target", "other", "unbound", "conflict"])
def test_mixed_scope_never_promotes(basis, scope):
    def link(href):
        if basis == "accessibility":
            return f'<a href="{href}" aria-label="1.2K views"></a>'
        return f'<a href="{href}"><span>1.2K</span> views</a>'

    current = link(f"/@{NAME}/post/{KEY}")
    other = link(url(NAME, "reply"))
    notices = dict(target=current, other=other, unbound=link("/"), conflict=current + other)
    reply = dict(ROOT, code="reply", text_post_app_info=dict(is_reply=True))
    page = html(dict(ROOT, like_count=0), reply, detail=True, notice=notices[scope])
    row, profile = execute([V, P], page, html(ROOT))
    assert row["status"] == "missing" and row["likes"] == 0
    assert row["viewReason"] == f"mixed_{basis}_{scope}"
    assert "views" not in row and "approx" not in row
    assert profile["status"] == "ok"


@pytest.mark.parametrize(
    "notice",
    [
        f'<a href="{url(NAME, KEY)}">time</a>123 views',
        f'<a href="{url(NAME, KEY)}">123 views',
        f'<a href="{url(NAME, KEY)}">text 123 views</a>',
        f'<a href="{url(NAME, KEY)}" href="/">123 views</a>',
        f'<a href="{url(NAME, KEY)}"><a>123 views</a></a>',
        f'<base href="https://example.invalid/"><a href="/@{NAME}/post/{KEY}">123 views</a>',
        f'<a href="https://example.invalid/@{NAME}/post/{KEY}">123 views</a>',
    ],
)
def test_unbound_link(notice):
    (row,) = execute([V], html(ROOT, dict(ROOT, code="extra"), detail=True, notice=notice))
    assert row["viewReason"] == "mixed_label_unbound"


def test_foreign_metric_link_even_without_secondary_script():
    notice = f'<a href="{url("other", KEY)}">123 views</a>'
    (row,) = execute([V], html(ROOT, detail=True, notice=notice))
    assert row["viewReason"] == "mixed_label_other" and "views" not in row


@pytest.mark.parametrize(
    "owner,count,scope",
    [(NAME, 123, "unbound"), ("other", 123, "conflict"), (NAME, 789, "conflict")],
)
def test_different_source_is_not_a_binding(owner, count, scope):
    notice = '<span aria-label="123 views"></span>'
    notice += f'<a href="{url(owner, KEY)}">{count} views</a>'
    (row,) = execute([V], html(ROOT, dict(ROOT, code="extra"), detail=True, notice=notice))
    assert row["viewReason"] == f"mixed_accessibility_{scope}" and "views" not in row


@pytest.mark.parametrize(
    "notice", ['<meta name="description" content="123 views">', '<span aria-label="123 views">']
)
def test_caption_only_in_other_channels(notice):
    page = html(dict(ROOT, caption=dict(text="123 views")), detail=True, notice=notice)
    (row,) = execute([V], page)
    assert row["viewReason"] == "caption_only" and "views" not in row


def test_structured_zero_is_not_another_cards_label():
    notice = f'<a href="{url(NAME, "reply")}">123 views</a>'
    page = html(dict(ROOT, view_count=0), dict(ROOT, code="reply"), detail=True, notice=notice)
    (row,) = execute([V], page)
    assert row["viewReason"] == "matched_id" and row["views"] == 0


def test_response_limit_stops_before_next_job(monkeypatch):
    monkeypatch.setattr(worker, "MAX_RESPONSE", 8500)
    (row,) = execute([P, V], html(dict(ROOT, caption=dict(text="x" * 500))))
    assert row["status"] == "uncertain" and "posts" not in row
    assert row["stopReason"] == "response_size"


@pytest.mark.parametrize("detail", [False, True])
def test_private_author_halts_both(detail):
    post = dict(ROOT, user=dict(username=NAME, is_private=True))
    (row,) = execute([V, P] if detail else [P, V], html(post, detail=detail))
    assert row["status"] == "limited" and row["stopReason"] == "private_flag"
    assert "getAttempts" not in row and "viewReason" not in row


@pytest.mark.parametrize(
    "error",
    [
        worker.Limited("sensitive"),
        worker.Limited("http_429", "sensitive"),
        worker.Limited("http_429", "seconds", "sensitive"),
        worker.Limited("http_429", "seconds", True),
        worker.Limited(),
    ],
)
def test_unknown_diagnostics_preserve_stop(error):
    (row,) = execute([V, P], error)
    assert row["status"] == "limited" and "sensitive" not in json.dumps(row)
    assert not set(row) & {"stopReason", "retryAfter", "retrySeconds"}


@pytest.mark.parametrize("job", [P, V])
@pytest.mark.parametrize("age_offset", [-1, 0, 1, 1200])
@pytest.mark.parametrize("delay_ms", [1, 500, 5000])
def test_observation_is_response_time_before_parsing(monkeypatch, job, age_offset, delay_ms):
    deadline = NOW + 20 * 60_000
    arrival = deadline + age_offset
    clock_ms = arrival - 200
    original = worker.parse

    def read(_):
        nonlocal clock_ms
        clock_ms = arrival
        return html(dict(ROOT, view_count=0), detail=job == V)

    def slow_parse(*args, **kwargs):
        nonlocal clock_ms
        clock_ms += delay_ms
        return original(*args, **kwargs)

    monkeypatch.setattr(worker, "parse", slow_parse)
    (r,) = worker.run(dict(v=1, jobs=[job]), reader=read, clock=lambda: clock_ms / 1000)["results"]
    assert r["observedAt"] == arrival and clock_ms == arrival + delay_ms
    assert r["status"] == "ok" and (r if job == V else r["posts"][0])["views"] == 0


def test_parse_and_transport_time_of_one_job_do_not_leak_into_another(monkeypatch):
    clock_ms = NOW
    original = worker.parse

    def read(link):
        nonlocal clock_ms
        clock_ms += 100
        if link.endswith(KEY):
            raise TimeoutError
        return html(ROOT)

    def slow_parse(*args, **kwargs):
        nonlocal clock_ms
        clock_ms += 2000
        return original(*args, **kwargs)

    monkeypatch.setattr(worker, "parse", slow_parse)
    first, second = worker.run(dict(v=1, jobs=[P, V]), reader=read, clock=lambda: clock_ms / 1000)[
        "results"
    ]
    assert first["observedAt"] == NOW + 100 and second["observedAt"] == NOW + 2200
    assert first["status"] == "ok" and second["stopReason"] == "transport"
