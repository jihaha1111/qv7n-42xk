"""Offline runner, clock, TLS transport and service doubles."""

import gzip
import http.client
import io
import json
import socket
import ssl
from email.message import Message
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace

import pytest

from collector import recent, worker

BASE = Path(__file__).parent / "fixtures"
PAGES = json.loads((BASE / "worker.json").read_text())
JOBS = json.loads((BASE / "jobs.json").read_text())
START = recent.START + 12345
# Align the archived sample with the test runner's clock, without mutating
# fixtures used by the standalone, unscheduled reader.
detail = JOBS["jobs"][1]
sample_second = detail["at"] // 1000
detail["at"] = START // 1000 * 1000 - detail["slot"] * 3_600_000
PAGES = {k: v.replace(str(sample_second), str(detail["at"] // 1000)) for k, v in PAGES.items()}
READY = dict(state="ready", batch="one", until=START + 60000, **JOBS)
META = dict(run="123", sha="f" * 40)


@pytest.fixture
def ctx(monkeypatch):
    env = dict(
        GITHUB_ACTIONS="true",
        HOST_CLASS="github-hosted",
        RUNNER_OS="Linux",
        GITHUB_REF="refs/heads/main",
        GITHUB_RUN_ATTEMPT="1",
        GITHUB_REPOSITORY_ID="1500950573",
        GITHUB_ACTOR="test",
        GITHUB_REPOSITORY_OWNER="test",
        GITHUB_REPOSITORY="test/repo",
        GITHUB_WORKFLOW_REF="test/repo/.github/workflows/recent.yml@refs/heads/main",
        GITHUB_EVENT_NAME="workflow_dispatch",
        GITHUB_RUN_ID=META["run"],
        GITHUB_SHA=META["sha"],
        RECENT_URL="https://example.invalid/api",
        RECENT_TOKEN="x" * 64,
    )
    state = SimpleNamespace(env=env, t=START, calls=[], responses=[])
    monkeypatch.setattr(recent, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(recent, "os", SimpleNamespace(environ=env))
    monkeypatch.setattr(recent, "now", lambda: state.t)

    class Fake:
        def __init__(self, host, port, timeout):
            assert 0 < timeout <= 15
            self.host = host

        def connect(self):
            if getattr(state, "expire", False):
                state.t = recent.END
            if self.host != "example.invalid" and getattr(state, "handshakes", []):
                state.t += state.handshakes.pop(0)
            if self.host != "example.invalid" and getattr(state, "connect_errors", []):
                if failure := state.connect_errors.pop(0):
                    raise failure

        def request(self, method, path, headers, body=None):
            state.calls.append(
                (method, self.host, path, headers, json.loads(body) if body else None)
            )
            if method == "GET" and getattr(state, "fail_send", False):
                raise TimeoutError("sensitive")

        def getresponse(self):
            if not state.responses:
                pytest.fail("extra request")
            if self.host != "example.invalid" and getattr(state, "read_times", []):
                state.t += state.read_times.pop(0)
            data = state.responses.pop(0)
            if isinstance(data, http.client.HTTPResponse):
                return data
            if isinstance(data, Exception):
                raise data
            status, data = data if isinstance(data, tuple) else (200, data)
            if isinstance(data, Message):
                return SimpleNamespace(headers=data, status=status, getheader=data.get)
            raw = data if isinstance(data, bytes) else worker.encode(data)
            h = Message()
            h["Content-Type"] = "text/html" if isinstance(data, bytes) else "application/json"
            return SimpleNamespace(
                headers=h, getheader=h.get, status=status, read=lambda n: raw[:n]
            )

        def close(self):
            pass

    monkeypatch.setattr(recent.http.client, "HTTPSConnection", Fake)
    return state


@pytest.mark.parametrize("state", ["idle", "closed", "probe"])
def test_no_work(ctx, state, capsys):
    ctx.responses = [dict(state=state)]
    assert recent.main() == 0
    assert len(ctx.calls) == 1 and ctx.calls[0][4] == dict(op="claim", **META)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("event", ["workflow_dispatch"])
def test_ready(ctx, event, capsys):
    ctx.env.update(GITHUB_EVENT_NAME=event)
    ctx.responses = [READY, *(html.encode() for html in PAGES.values()), dict(state="accepted")]
    assert recent.main() == 0
    assert [item[0] for item in ctx.calls] == ["POST", "GET", "GET", "POST"]
    for method, host, path, headers, _ in ctx.calls:
        if method == "POST":
            assert host == "example.invalid" and path == "/api"
            assert headers == {
                "Authorization": "Bearer " + "x" * 64,
                "Content-Type": "application/json",
            }
        else:
            assert "Authorization" not in headers and "Cookie" not in headers
    data = ctx.calls[-1][-1]
    assert data == dict(op="receive", **META, batch="one", v=1, results=data["results"])
    p, v = data["results"]
    for row in (p, v):
        assert not set(row) & {"stopReason", "retryAfter", "retrySeconds", "getAttempts"}
    assert p["status"] == v["status"] == "ok" and v["views"] == 123
    assert "viewReason" not in p and v["viewReason"] == "matched_id"
    assert "viewStructure" not in p and "viewStructure" not in v
    assert "viewChecks" not in p and "viewChecks" not in v
    assert v["code"] == p["posts"][0]["code"] and v["at"] == p["posts"][0]["at"]
    assert capsys.readouterr() == ("", "")


def test_private_reason_no_extra_read(ctx, capsys):
    page = list(PAGES.values())[1].replace('"public_view_count"', '"unused"')
    page += '<script>{"user":{},"code":"Other"}</script><span>42 views</span>'
    ctx.responses = [dict(READY, jobs=JOBS["jobs"][1:]), page.encode(), dict(state="accepted")]
    assert recent.main() == 0
    assert [item[0] for item in ctx.calls] == ["POST", "GET", "POST"]
    (row,) = ctx.calls[-1][-1]["results"]
    assert row["status"] == "missing" and row["viewReason"] == "mixed_label_unbound"
    assert row["viewStructure"] == "plain_none_unknown_single"
    assert row["viewChecks"] == [
        "layout_ok",
        "meta_single",
        "main_none",
        "title_other",
        "prior_none",
        "first_none",
        "date_none",
        "author_none",
        "body_other",
        "root_explicit",
    ]
    assert "views" not in row and "approx" not in row
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "change",
    [
        {"HOST_CLASS": "self-hosted"},
        {"GITHUB_ACTOR": "other"},
        {"GITHUB_REF": "refs/heads/topic"},
        {"GITHUB_RUN_ATTEMPT": "2"},
        {"GITHUB_EVENT_NAME": "push"},
        {"GITHUB_EVENT_NAME": "schedule", "SCHEDULE": "*"},
        {"GITHUB_EVENT_NAME": "schedule", "SCHEDULE": "4-54/10 * 27-29 12 *"},
        {"GITHUB_REPOSITORY_ID": "0"},
        {"GITHUB_WORKFLOW_REF": "other"},
        {"RUNNER_OS": "macOS"},
        {"RECENT_URL": "http://example.invalid/"},
        {"RECENT_URL": "https://user@example.invalid/path"},
        {"RECENT_TOKEN": ""},
        {"RECENT_URL": "https://example.invalid/\r\nbad"},
        {"GITHUB_RUN_ID": "bad"},
        {"GITHUB_SHA": "bad"},
    ],
)
def test_no_connect(ctx, change, capsys):
    ctx.env.update(change)
    assert recent.main() == 1 and not ctx.calls
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("timestamp", [recent.START - 1, recent.END, recent.END + 1000])
def test_hard_stop(ctx, timestamp):
    ctx.t = timestamp
    assert recent.main() == 1 and not ctx.calls


def test_expiry_during_handshake(ctx):
    ctx.expire = True
    assert recent.main() == 1 and not ctx.calls


def test_expiry_during_batch(ctx):
    calls = []

    def send(data, until):
        calls.append(data["op"])
        return READY

    def read(link, until, *, on_attempt):
        on_attempt()
        calls.append("get")
        ctx.t = until
        return PAGES[link]

    with pytest.raises(worker.Expired):
        recent.exchange(send, read)
    assert calls == ["claim", "get"]


@pytest.mark.parametrize(
    "response",
    [
        (307, {}),
        (429, {}),
        TimeoutError("simulated"),
        dict(READY, until=START),
        dict(READY, v=2),
        dict(READY, batch=""),
        dict(READY, jobs=[]),
        dict(READY, jobs=JOBS["jobs"] * 11),
        dict(state="unexpected"),
        b'{"state":"idle","state":"ready"}',
    ],
)
def test_bad_claim(ctx, response, capsys):
    ctx.responses = [response]
    assert recent.main() == 1 and len(ctx.calls) == 1
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "ack,success",
    [
        (dict(state="accepted"), True),
        (dict(state="ok"), False),
        ((302, {}), False),
        ((503, {}), False),
    ],
)
def test_halt_no_retry(ctx, ack, success, capsys):
    ctx.responses = [READY, (429, b""), ack]
    assert recent.main() == (0 if success else 1)
    assert [item[0] for item in ctx.calls] == ["POST", "GET", "POST"]
    (row,) = ctx.calls[-1][-1]["results"]
    assert row["status"] == "limited"
    assert capsys.readouterr() == ("", "")


def headers(*values, location=None):
    msg = Message()
    for value in values:
        msg["Retry-After"] = value
    if location is not None:
        msg["Location"] = location
    return msg


@pytest.mark.parametrize(
    "status,header,reason,retry,delay",
    [
        (401, headers(), "http_401", "absent", None),
        (403, headers(""), "http_403", "invalid", None),
        (429, headers("0"), "http_429", "seconds", 0),
        (429, headers("  0031\t"), "http_429", "seconds", 31),
        (429, headers("120", "120"), "http_429", "invalid", None),
        (429, headers("sensitive"), "http_429", "invalid", None),
        (429, headers("9" * 5000), "http_429", "invalid", None),
        (403, headers(formatdate(START // 1000 + 45, usegmt=True)), "http_403", "date", 45),
        (200, headers("45"), "retry_header", "seconds", 45),
        (503, headers(formatdate(START // 1000 - 1, usegmt=True)), "retry_header", "date", 0),
        (503, headers("2147483648"), "retry_header", "invalid", None),
        (503, headers("2147483647"), "retry_header", "seconds", 2147483647),
        (503, headers("Sun, 31 Feb 2027 09:09:09 GMT"), "retry_header", "invalid", None),
        (503, headers("Sun, 27 Dec 2026 00:01:59 GMT sensitive"), "retry_header", "invalid", None),
        (307, headers(location="/accounts/%6Cogin?sensitive"), "redirect_login", "absent", None),
        (302, headers(location="/accounts/checkpoint?sensitive"), "redirect_auth", "absent", None),
        (302, headers("7", location="/rate_limit?sensitive"), "redirect_limit", "seconds", 7),
        (302, headers(location="/sign-in"), "redirect_login", "absent", None),
        (302, headers(location="/two-factor"), "redirect_auth", "absent", None),
        (302, headers(location="/@mock?login_required=1"), "redirect_login", "absent", None),
        (
            302,
            headers(location="https://accounts.example.invalid/"),
            "redirect_login",
            "absent",
            None,
        ),
        (307, headers("2", location="/sensitive"), "retry_header", "seconds", 2),
    ],
)
def test_halt_header(ctx, capsys, status, header, reason, retry, delay):
    ctx.responses = [READY, (status, header), dict(state="accepted")]
    assert recent.main() == 0
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
    (row,) = ctx.calls[-1][-1]["results"]
    expected = dict(
        status="limited", stopReason=reason, retryAfter=retry, getAttempts=1, httpStatus=status
    )
    if delay is not None:
        expected["retrySeconds"] = delay
    assert {k: v for k, v in row.items() if k not in {"id", "user", "observedAt"}} == expected
    assert "sensitive" not in json.dumps(ctx.calls[-1][-1])
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "failure,status,why",
    [
        (TimeoutError("sensitive"), "uncertain", "transport"),
        ((302, headers(location="/sensitive")), "uncertain", "redirect_other"),
        ((302, headers(location="/@loginwriter")), "uncertain", "redirect_other"),
        ((302, headers(location="/@writer/post/verify")), "uncertain", "redirect_other"),
        ((404, b"sensitive"), "uncertain", "http_other"),
        (b"<meta http-equiv=refresh>sensitive", "uncertain", "unverified"),
        (b"invalid sensitive", "uncertain", "unverified"),
        (b"<input type=password>sensitive", "limited", "password_input"),
        (b"Log in to continue sensitive", "limited", "page_login"),
        (b"Login required sensitive", "limited", "page_login"),
        (b"<i aria-label='Verify you are human'>sensitive", "limited", "page_auth"),
        (b"captcha sensitive", "limited", "page_auth"),
        (b"this profile is private sensitive", "limited", "page_private"),
        (b"Too many requests sensitive", "limited", "page_limit"),
        ("일시적으로 차단 sensitive".encode(), "limited", "page_limit"),
    ],
)
def test_middle_stop(ctx, capsys, failure, status, why):
    p, v = JOBS["jobs"]
    batch = dict(
        READY,
        jobs=[
            p,
            dict(p, id="dup"),
            dict(v, id="bad", slot=72),
            v,
            dict(p, id="after", user="other"),
        ],
    )
    ctx.responses = [batch, next(iter(PAGES.values())).encode(), failure, dict(state="accepted")]
    assert recent.main() == 0
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "GET", "POST"]
    rows = ctx.calls[-1][-1]["results"]
    assert [r["status"] for r in rows] == ["ok", "error", "error", status]
    assert all("stopReason" not in r and "getAttempts" not in r for r in rows[:-1])
    assert rows[-1]["id"] == v["id"] and rows[-1]["stopReason"] == why
    assert rows[-1]["getAttempts"] == 2 and rows[-1]["retryAfter"] == "absent"
    assert "retrySeconds" not in rows[-1] and "views" not in rows[-1]
    assert "sensitive" not in json.dumps(rows)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "failure",
    [
        OSError("sensitive"),
        ssl.SSLError("sensitive"),
        socket.gaierror(socket.EAI_NONAME, "sensitive"),
    ],
)
def test_transport_before_send(ctx, failure):
    ctx.connect_errors = [failure]
    ctx.responses = [READY, dict(state="accepted")]
    assert recent.main() == 0
    assert [c[0] for c in ctx.calls] == ["POST", "POST"]
    (row,) = ctx.calls[-1][-1]["results"]
    assert row["status"] == "uncertain" and row["stopReason"] == "transport"
    assert row["getAttempts"] == 0 and "sensitive" not in json.dumps(row)


@pytest.mark.parametrize(
    "failure", [TimeoutError("sensitive"), socket.gaierror(socket.EAI_AGAIN, "sensitive")]
)
@pytest.mark.parametrize("index", [0, 1])
def test_proven_pre_send_failure_only(ctx, failure, index):
    ctx.connect_errors = [None] * index + [failure]
    ctx.responses = [READY, list(PAGES.values())[1 - index].encode(), dict(state="accepted")]
    assert recent.main() == 0
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
    rows = ctx.calls[-1][-1]["results"]
    assert rows[1 - index]["status"] == "ok"
    row = rows[index]
    assert row["status"] == "error" and row["itemReason"] == "pre_send_transient"
    assert not set(row) & {
        "posts",
        "views",
        "retryAfter",
        "stopReason",
        "httpStatus",
        "getAttempts",
    }
    assert "sensitive" not in json.dumps(rows)


def test_send_timeout_never_deferred(ctx):
    ctx.fail_send = True
    ctx.responses = [READY, dict(state="accepted")]
    assert recent.main() == 0
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
    (row,) = ctx.calls[-1][-1]["results"]
    assert row["getAttempts"] == 1 and row["stopReason"] == "transport"
    assert row["status"] == "uncertain" and "itemReason" not in row


def test_count_after_mixed_pre_send_and_account_hold(ctx):
    p, v = JOBS["jobs"]
    jobs = [
        dict(p, id="first", user="other"),
        v,
        p,
        dict(p, user="next", id="next"),
        dict(p, user="last", id="last"),
    ]
    link = next(reversed(PAGES))
    signal = (
        f'<link rel="canonical" href="{link}"><meta property="og:url" content="{link}">'
        f"<h1>This profile is private</h1><script>"
        + json.dumps(
            dict(
                code=v["code"],
                taken_at=v["at"] // 1000,
                user=dict(username=v["user"], is_private=True),
            )
        )
        + "</script>"
    )
    ctx.connect_errors = [TimeoutError()]
    ctx.responses = [
        dict(READY, jobs=jobs),
        signal.encode(),
        (429, headers("9")),
        dict(state="accepted"),
    ]
    assert recent.main() == 0
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "GET", "POST"]
    rows = ctx.calls[-1][-1]["results"]
    assert [r.get("itemReason") for r in rows] == [
        "pre_send_transient",
        "account_private",
        "account_held",
        None,
    ]
    assert [r.get("httpStatus") for r in rows] == [None, 200, None, 429]
    assert rows[-1]["getAttempts"] == 2 and rows[-1]["retrySeconds"] == 9
    assert "sensitive" not in json.dumps(rows)


def test_job_scope():
    data = (BASE.parents[1] / ".github/workflows/recent.yml").read_text()
    assert "schedule:" not in data and "workflow_dispatch:" in data
    assert str(recent.START // 1000) in data and str(recent.END // 1000) in data
    assert "cancel-in-progress: false" in data and "contents: read" in data
    assert "persist-credentials: false" in data and "upload-artifact" not in data
    assert "github.actor == github.repository_owner" in data and "github.run_attempt == 1" in data


@pytest.mark.parametrize("slot", [6, 12, 24, 36])
@pytest.mark.parametrize("handshake", [0, 400])
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_only_unsent_expired_slot_skipped(ctx, slot, handshake, offset, capsys):
    v = dict(JOBS["jobs"][1], slot=slot)
    deadline = v["at"] + slot * 3_600_000 + 1_200_000
    ctx.t = deadline - handshake + offset
    ctx.handshakes = [handshake]
    ctx.read_times = [2000]
    ctx.responses = [dict(READY, until=ctx.t + 60_000, jobs=[v])]
    if offset <= 0:
        ctx.responses.append(list(PAGES.values())[1].encode())
    ctx.responses.append(dict(state="accepted"))
    assert recent.main() == 0 and not ctx.responses
    (row,) = ctx.calls[-1][-1]["results"]
    if offset > 0:
        assert [c[0] for c in ctx.calls] == ["POST", "POST"]
        assert ctx.handshakes == ([] if handshake else [0])
        assert row == dict(
            status="error",
            itemReason="slot_expired",
            id=v["id"],
            user=v["user"],
            at=v["at"],
            code=v["code"],
            observedAt=deadline + offset,
        )
    else:
        assert [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
        assert row["status"] == "ok" and row["views"] == 123
        assert row["observedAt"] == deadline + offset + 2000
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("failure", [(429, headers("1")), b"Login required", TimeoutError()])
@pytest.mark.parametrize("skip", [False, True])
def test_deadline_cannot_hide_a_sent_request_or_a_stop(ctx, failure, skip):
    p, v = JOBS["jobs"]
    ctx.t = v["at"] + v["slot"] * 3_600_000 + 1_200_000 + int(skip)
    ctx.read_times = [2000]
    ctx.responses = [
        dict(READY, until=ctx.t + 60_000, jobs=[v, p, dict(p, id="after", user="after")]),
        failure,
        dict(state="accepted"),
    ]
    assert recent.main() == 0
    rows = ctx.calls[-1][-1]["results"]
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
    assert len(rows) == 1 + int(skip)
    if skip:
        assert rows[0]["itemReason"] == "slot_expired"
    stop = rows[-1]
    assert stop["getAttempts"] == 1
    assert stop["id"] == (p if skip else v)["id"]
    assert stop["status"] == ("uncertain" if isinstance(failure, Exception) else "limited")
    assert "itemReason" not in stop


@pytest.mark.parametrize("field", ["slot", "at"])
def test_missing_schedule_metadata_cannot_start_a_target_get(ctx, field):
    v = JOBS["jobs"][1].copy()
    del v[field]
    ctx.responses = [dict(READY, jobs=[v]), dict(state="accepted")]
    assert recent.main() == 0
    assert [c[0] for c in ctx.calls] == ["POST", "POST"]
    (r,) = ctx.calls[-1][-1]["results"]
    assert r["status"] == "error" and "itemReason" not in r


def test_before_slot_or_after_lease_never_start(ctx):
    p, v = JOBS["jobs"]
    early = dict(v, at=v["at"] + 1000)
    ctx.responses = [dict(READY, jobs=[early, p]), dict(state="accepted")]
    assert recent.main() == 0
    assert [c[0] for c in ctx.calls] == ["POST", "POST"]
    (r,) = ctx.calls[-1][-1]["results"]
    assert r["status"] == "uncertain" and r["stopDetail"] == "time_mismatch"
    assert r["getAttempts"] == 0 and "itemReason" not in r


def test_lease_expiration_precedes_slot_expiration(ctx):
    v = JOBS["jobs"][1]
    ctx.t = v["at"] + v["slot"] * 3_600_000 + 1_200_000
    ctx.handshakes = [1]
    ctx.responses = [dict(READY, jobs=[v], until=ctx.t + 1)]
    assert recent.main() == 1
    assert [c[0] for c in ctx.calls] == ["POST"]


def test_account_hold_precedes_slot_expiration(ctx):
    p, v = JOBS["jobs"]
    ctx.t = v["at"] + v["slot"] * 3_600_000 + 1_200_000
    ctx.read_times = [5]
    link = next(iter(PAGES))
    page = (
        f'<link rel="canonical" href="{link}"><meta property="og:url" content="{link}">'
        "<h1>This profile is private</h1><script>"
        + json.dumps(dict(user=dict(username=p["user"], is_private=True)))
        + "</script>"
    )
    ctx.responses = [dict(READY, until=ctx.t + 60_000), page.encode(), dict(state="accepted")]
    assert recent.main() == 0
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
    assert [r.get("itemReason") for r in ctx.calls[-1][-1]["results"]] == [
        "account_private",
        "account_held",
    ]


@pytest.mark.parametrize("kind", ["profile", "views"])
@pytest.mark.parametrize(
    "locations,expected",
    [
        ([], "absent"),
        (["{path}", "{path}"], "multiple"),
        (["{path}", "/sensitive"], "multiple"),
        ([""], "malformed"),
        (["\t \t"], "malformed"),
        (["/sensitive\r\n more"], "malformed"),
        (["//"], "malformed"),
        (["///@sample05"], "malformed"),
        (["https:/{path}"], "malformed"),
        (["https://["], "malformed"),
        (["https://www.threads.com:99999{path}"], "malformed"),
        (["https://sensitive@www.threads.com{path}"], "malformed"),
        (["https://www.threads.com@sensitive.invalid{path}"], "malformed"),
        (["https://www.threads.com\\@sensitive.invalid{path}"], "malformed"),
        (["{path},/sensitive"], "malformed"),
        (["{path}#%GG"], "malformed"),
        (["{path}?" + "s" * 4096], "malformed"),
        (["https://www.threads.com.sensitive.invalid{path}"], "external"),
        (["//sensitive.invalid{path}"], "external"),
        (["{path}"], "same_target"),
        (["https://www.threads.net{path}/"], "same_target"),
        (["https://threads.com{path}"], "same_target"),
        (["//threads.net{path}"], "same_target"),
        ([" \thttps://WWW.THREADS.COM{path}/ \t"], "same_target"),
        (["/@sensitive"], "other_target"),
        (["/@sensitive/post/Example05"], "other_target"),
        (["/@sample05/post/example05"], "other_target"),
        (["/sensitive"], "other_route"),
        (["{path}?next=sensitive"], "other_route"),
        (["{path}#sensitive"], "other_route"),
        (["https://www.threads.com:443{path}"], "other_route"),
        (["http://www.threads.com{path}"], "other_route"),
        (["/%40sample05"], "other_route"),
        (["/@sample05/post/Example05/.."], "other_route"),
        (["/@sample05/post/Example05/sub"], "other_route"),
        (["/@sample05//"], "other_route"),
        (["/@sample..05"], "other_route"),
        (["?next={path}"], "other_route"),
        (["./sensitive"], "other_route"),
    ],
)
def test_redirect_halt(ctx, kind, locations, expected, capsys):
    p, v = JOBS["jobs"]
    job, after = (p, v) if kind == "profile" else (v, p)
    path = "/@sample05" + ("/post/Example05" if kind == "views" else "")
    h = headers()
    for location in locations:
        h["Location"] = location.replace("{path}", path)
    ctx.responses = [dict(READY, jobs=[job, after]), (302, h), dict(state="accepted")]
    assert recent.main() == 0 and not ctx.responses
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
    assert ctx.calls[1][2] == path
    (row,) = ctx.calls[-1][-1]["results"]
    identity = {k: job[k] for k in ("id", "user", "code", "at") if k in job}
    assert row == dict(
        **identity,
        status="uncertain",
        stopReason="redirect_other",
        redirectKind=expected,
        retryAfter="absent",
        getAttempts=1,
        httpStatus=302,
        observedAt=ctx.t,
    )
    assert "sensitive" not in json.dumps(ctx.calls)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("status", [300, 301, 302, 303, 304, 307, 308, 399])
@pytest.mark.parametrize(
    "locations,delay,why",
    [
        (["/@sample05", "/accounts/login"], None, "redirect_login"),
        (["/challenge", "/@sample05"], None, "redirect_auth"),
        (["/login", "/checkpoint", "/blocked"], "0", "redirect_limit"),
        (["/@sample05"], "12", "retry_header"),
        ([], "invalid", "retry_header"),
    ],
)
def test_redirect_restrictions_win(ctx, status, locations, delay, why):
    h = headers()
    for location in locations:
        h["Location"] = location
    if delay is not None:
        h["Retry-After"] = delay
    ctx.responses = [READY, (status, h), dict(state="accepted")]
    assert recent.main() == 0 and not ctx.responses
    (row,) = ctx.calls[-1][-1]["results"]
    assert row["status"] == "limited" and row["stopReason"] == why
    assert row["httpStatus"] == status and row["getAttempts"] == 1
    assert "redirectKind" not in row and "itemReason" not in row
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]


@pytest.mark.parametrize("http,kind", [(200, "other_route"), (302, "sensitive"), (302, [])])
def test_invalid_redirect_diagnostic_omitted(ctx, http, kind):
    def reader(link, job):
        raise worker.OtherRedirect(http=http, kind=kind)

    (row,) = worker.run(JOBS, reader=reader, scheduled=True)["results"]
    assert row["status"] == "uncertain" and "redirectKind" not in row
    assert "sensitive" not in json.dumps(row)


@pytest.mark.parametrize("delay", [32 * 60_000, 37 * 60_000])
@pytest.mark.parametrize("slot", [6, 12, 24, 36])
def test_queue_delay_does_not_replay_expired_get(ctx, delay, slot):
    profile, views = JOBS["jobs"]
    views = dict(views, slot=slot)
    ctx.t = views["at"] + slot * 3_600_000 + delay
    ctx.responses = [
        dict(READY, until=ctx.t + 60_000, jobs=[views, profile]),
        (302, headers(location="/@sample05")),
        dict(state="accepted"),
    ]
    assert recent.main() == 0 and not ctx.responses
    skipped, halted = ctx.calls[-1][-1]["results"]
    assert skipped["itemReason"] == "slot_expired" and "httpStatus" not in skipped
    assert halted["status"] == "uncertain" and halted["getAttempts"] == 1
    assert halted["redirectKind"] == "same_target"
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
    assert ctx.calls[1][2] == "/@sample05"


@pytest.mark.parametrize("ack", [TimeoutError(), (302, headers(location="/sensitive"))])
def test_redirect_receipt_failure_never_resends(ctx, ack, capsys):
    ctx.responses = [READY, (302, headers(location="/@sample05")), ack]
    assert recent.main() == 1 and not ctx.responses
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
    (row,) = ctx.calls[-1][-1]["results"]
    assert row["redirectKind"] == "same_target" and row["getAttempts"] == 1
    assert capsys.readouterr() == ("", "")


def proven(ctx, slot=6):
    ctx.t = START // 1000 * 1000 + recent.PROOF_AGE + 1000
    v = dict(JOBS["jobs"][1], at=ctx.t - slot * 3_600_000, slot=slot)
    return dict(v, authorProof=dict(profileAt=ctx.t - 5000, otherAt=ctx.t - 6000))


@pytest.mark.parametrize(
    "location",
    [
        "/@sample05",
        "/@sample05/",
        "https://www.threads.com/@sample05",
        "https://www.threads.com/@sample05/",
    ],
)
@pytest.mark.parametrize("slot", [6, 12, 24, 36])
def test_one_inaccessible_post_keeps_same_author_eligible(ctx, location, slot, capsys):
    v = proven(ctx, slot)
    p = JOBS["jobs"][0]
    another = dict(v, id="different", code="OtherCode")
    profile, detail = PAGES.values()
    detail = detail.replace(v["code"], another["code"]).replace(
        str(JOBS["jobs"][1]["at"] // 1000), str(v["at"] // 1000)
    )
    ctx.read_times = [10, 20, 30]
    ctx.responses = [
        dict(READY, jobs=[v, another, p], until=ctx.t + 60_000),
        (302, headers(location=location)),
        detail.encode(),
        profile.encode(),
        dict(state="accepted"),
    ]
    observed = ctx.t + 10
    assert recent.main() == 0 and not ctx.responses
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "GET", "GET", "POST"]
    assert [c[2] for c in ctx.calls[1:-1]] == [
        "/@sample05/post/Example05",
        "/@sample05/post/OtherCode",
        "/@sample05",
    ]
    first, second, author = ctx.calls[-1][-1]["results"]
    assert first == dict(
        id=v["id"],
        user=v["user"],
        code=v["code"],
        at=v["at"],
        observedAt=observed,
        status="error",
        itemReason="post_unavailable",
        httpStatus=302,
        redirectKind="author_profile",
    )
    assert second["status"] == "ok" and second["views"] == 123 and author["status"] == "ok"
    assert "authorProof" not in json.dumps(ctx.calls)
    assert capsys.readouterr() == ("", "")


def route_case(ctx, v, h, status=302, latency=0):
    ctx.read_times = [latency]
    ctx.responses = [
        dict(READY, jobs=[v], until=ctx.t + 60_000),
        (status, h),
        dict(state="accepted"),
    ]
    assert recent.main() == 0 and not ctx.responses
    (row,) = ctx.calls[-1][-1]["results"]
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
    assert (
        not {"authorProof", "profileAt", "otherAt", "views", "approx", "likes", "posts"}
        & row.keys()
    )
    assert "sensitive" not in json.dumps(ctx.calls)
    if row["status"] in ("limited", "uncertain"):
        assert row["getAttempts"] == 1 and "itemReason" not in row
    return row


@pytest.mark.parametrize("field", ["profileAt", "otherAt"])
@pytest.mark.parametrize(
    "age,latency,isolate",
    [
        (0, 1, True),
        (recent.PROOF_AGE, 0, True),
        (recent.PROOF_AGE, 1, False),
        (recent.PROOF_AGE + 1, 0, False),
        (-1, 10, False),
    ],
)
def test_proof_checked_at_claim_and_response(ctx, field, age, latency, isolate):
    v = proven(ctx)
    v["authorProof"][field] = ctx.t - age
    row = route_case(ctx, v, headers(location="/@sample05"), latency=latency)
    assert row["status"] == ("error" if isolate else "uncertain")
    assert row["redirectKind"] == ("author_profile" if isolate else "other_target")


@pytest.mark.parametrize("field", ["profileAt", "otherAt"])
@pytest.mark.parametrize(
    "bad", [False, True, None, "sensitive", {}, [], 0, 2**63, "recent", float(START)]
)
def test_invalid_author_proof_keeps_halt(ctx, field, bad):
    v = proven(ctx)
    v["authorProof"][field] = bad
    row = route_case(ctx, v, headers(location="/@sample05"))
    assert row["status"] == "uncertain" and row["stopReason"] == "redirect_other"


@pytest.mark.parametrize(
    "proof",
    [
        None,
        {},
        [],
        True,
        "sensitive",
        {"profileAt": START},
        {"otherAt": START},
        {"profileAt": START, "otherAt": START, "extra": 1},
    ],
)
def test_incomplete_author_proof_keeps_halt(ctx, proof):
    v = proven(ctx)
    v["authorProof"] = proof
    row = route_case(ctx, v, headers(location="/@sample05"))
    assert row["status"] == "uncertain"


@pytest.mark.parametrize(
    "destination",
    [
        "/@sample05/post/Example05",
        "/@sample05/post/OtherCode",
        "/@another",
        "/@Sample05",
        "/@sample05?value=sensitive",
        "/@sample05#sensitive",
        "/@sample05?",
        "/%40sample05",
        "/@sample05/..",
        "//www.threads.com/@sample05",
        "/@sample05//",
        "/@sample05 ",
        "https://threads.com/@sample05",
        "http://www.threads.com/@sample05",
        "https://www.threads.net/@sample05",
        "https://sensitive@www.threads.com/@sample05",
        "https://www.threads.com:443/@sample05",
        "https://www.threads.com.sensitive.invalid/@sample05",
        None,
    ],
)
def test_noncanonical_redirect_never_proves_unavailable(ctx, destination):
    row = route_case(ctx, proven(ctx), headers(location=destination))
    assert row["status"] == "uncertain" and row["stopReason"] == "redirect_other"


@pytest.mark.parametrize("status", [300, 301, 303, 304, 307, 308, 399, 401, 403, 429])
def test_proof_cannot_override_other_http(ctx, status):
    row = route_case(ctx, proven(ctx), headers(location="/@sample05"), status)
    assert row["status"] == ("limited" if status >= 400 else "uncertain")


@pytest.mark.parametrize(
    "field,value,why",
    [
        ("Location", "/@sample05", "redirect_other"),
        ("Location", "/login", "redirect_login"),
        ("Location", "/challenge", "redirect_auth"),
        ("Location", "/blocked", "redirect_limit"),
        ("Retry-After", "0", "retry_header"),
        ("Retry-After", "invalid", "retry_header"),
        ("Refresh", "0; url=/login", "redirect_login"),
        ("Refresh", "0; url=/other", "redirect_other"),
        ("WWW-Authenticate", "sensitive", "redirect_auth"),
        ("Proxy-Authenticate", "sensitive", "redirect_auth"),
        ("Content-Length", "wrong", "redirect_other"),
    ],
)
def test_conflicting_headers_keep_halt(ctx, field, value, why):
    h = headers(location="/@sample05")
    h[field] = value
    row = route_case(ctx, proven(ctx), h)
    assert row["stopReason"] == why and row["status"] == (
        "uncertain" if why == "redirect_other" else "limited"
    )


@pytest.mark.parametrize("latency", [0, 1])
def test_redirect_crossing_slot_deadline(ctx, latency):
    v = proven(ctx)
    ctx.t += recent.SLOT_GRACE
    row = route_case(ctx, v, headers(location="/@sample05"), latency=latency)
    assert row["status"] == ("uncertain" if latency else "error")


@pytest.mark.parametrize("other", ["sample05", "another"])
def test_second_author_redirect_is_ambiguous(ctx, other):
    v = proven(ctx)
    second = dict(v, id="two", code="Second", user=other)
    ctx.responses = [
        dict(READY, until=ctx.t + 60_000, jobs=[v, second, JOBS["jobs"][0]]),
        (302, headers(location="/@sample05")),
        (302, headers(location="/@" + other)),
        dict(state="accepted"),
    ]
    assert recent.main() == 0 and not ctx.responses
    x, y = ctx.calls[-1][-1]["results"]
    assert x["itemReason"] == "post_unavailable"
    assert y["status"] == "uncertain" and y["getAttempts"] == 2
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "GET", "POST"]


def rate_reply(fields=(), body=b"", *, status=429, reason="Too Many Requests", frame=True):
    head = [f"HTTP/1.1 {status} {reason}", *fields]
    if frame:
        head.append(f"Content-Length: {len(body)}")
    raw = ("\r\n".join(head) + "\r\n\r\n").encode() + body
    r = http.client.HTTPResponse(SimpleNamespace(makefile=lambda *args: io.BytesIO(raw)))
    r.begin()
    return r


def stop_row(ctx, reply, index):
    job = READY["jobs"][index]
    ctx.responses = [
        dict(READY, jobs=[job, READY["jobs"][1 - index]]),
        reply,
        dict(state="accepted"),
    ]
    assert recent.main() == 0 and not ctx.responses
    assert [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
    (row,) = ctx.calls[-1][-1]["results"]
    assert row["id"] == job["id"] and row["status"] in {"limited", "uncertain"}
    assert row["getAttempts"] == 1 and row["httpStatus"] == reply.status
    assert not row.keys() & {"views", "posts", "itemReason", "likes"}
    assert "sensitive" not in json.dumps(ctx.calls)
    return row


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize(
    "hint,mode,seconds",
    [
        (None, "absent", None),
        ("0", "seconds", 0),
        ("00091", "seconds", 91),
        ("2147483647", "seconds", 2147483647),
        (formatdate(START // 1000 + 120, usegmt=True), "date", 120),
        (formatdate(START // 1000 - 10, usegmt=True), "date", 0),
    ],
)
@pytest.mark.parametrize(
    "fields,body",
    [
        ([], b""),
        (["Content-Type: text/plain"], b"Too Many Requests\n"),
        (
            ["Content-Type: text/plain; charset=UTF-8", "Content-Encoding: gzip"],
            gzip.compress(b"429 Too Many Requests"),
        ),
    ],
)
def test_plain_429_reports_only_a_hint_and_stops(
    ctx, index, hint, mode, seconds, fields, body, capsys
):
    hs = fields + ([] if hint is None else ["Retry-After: " + hint])
    row = stop_row(ctx, rate_reply(hs, body), index)
    job = READY["jobs"][index]
    expected = {k: job[k] for k in ("id", "user", "code", "at") if k in job}
    expected.update(
        status="limited",
        stopReason="http_429",
        httpStatus=429,
        observedAt=START,
        getAttempts=1,
        retryEligible=True,
        retryAfter=mode,
    )
    if seconds is not None:
        expected["retrySeconds"] = seconds
    assert row == expected
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize(
    "fields",
    [
        ["WWW-Authenticate: sensitive"],
        ["Proxy-Authenticate: sensitive"],
        ["X-Challenge: required"],
        ["X-Reason: login_required"],
        ["Set-Cookie: sensitive"],
        ["Location: /checkpoint"],
        ["Location: /other"],
        ["Refresh: 0;url=/login"],
        ["Content-Encoding: unknown"],
        ["Retry-After: invalid"],
        ["Retry-After: 1", "Retry-After: 1"],
        ["Retry-After: 2147483648"],
        ["Content-Length: 0"],
        ["Content-Length: 8"],
        ["Transfer-Encoding: chunked"],
        ["Trailer: Retry-After"],
        ["CF-Mitigated: challenge"],
        ["X-Status: Access denied"],
        ["X-Response: authentication required"],
        ["X-Response: Sign in"],
        ["X-Captcha: 1"],
    ],
)
def test_conflicting_or_ambiguous_headers_keep_terminal_stop(ctx, index, fields):
    row = stop_row(ctx, rate_reply(fields), index)
    assert row["stopReason"] == "http_429" and "retryEligible" not in row


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize(
    "case",
    [
        dict(frame=False),
        dict(
            frame=False,
            fields=["Content-Length: 40", "Content-Type: text/plain"],
            body=b"Too Many Requests",
        ),
        dict(reason="Login required"),
        dict(body=b"Too Many Requests"),
        dict(fields=["Content-Type: text/plain"], body=b"Too Many Requests\nLogin required"),
        dict(fields=["Content-Type: text/html"], body=b'<input type="password">'),
        dict(fields=["Content-Type: application/json"], body=b'{"message":"challenge_required"}'),
        dict(fields=["Content-Type: text/plain"], body=b"access denied"),
        dict(fields=["Content-Type: text/plain"], body=b"sensitive"),
        dict(fields=["Content-Type: text/plain"], body=b" " * 5000 + b"Too Many Requests"),
        dict(fields=["Content-Type: text/plain", "Content-Encoding: gzip"], body=b"broken"),
        dict(
            fields=["Content-Type: text/plain", "Content-Encoding: gzip"],
            body=gzip.compress(b" " * 10000 + b"Too Many Requests"),
        ),
        dict(
            fields=["Content-Type: text/plain", "Content-Encoding: gzip"],
            body=gzip.compress(b"Too Many Requests") + gzip.compress(b"login required"),
        ),
        dict(
            fields=["Content-Type: text/plain", "Content-Encoding: gzip"],
            body=gzip.compress(b"Too Many Requests")[:-1],
        ),
        dict(status=401),
        dict(status=403),
        dict(status=503, fields=["Retry-After: 1"]),
        dict(status=302, fields=["Location: /login"]),
        dict(status=200, fields=["Retry-After: 60"]),
    ],
)
def test_other_stops_and_incomplete_429_are_not_eligible(ctx, index, case):
    row = stop_row(ctx, rate_reply(**case), index)
    assert "retryEligible" not in row
    if row["httpStatus"] == 429:
        assert row["stopReason"] == "http_429" and row["status"] == "limited"


def test_trial_ceiling(ctx):
    data = (BASE.parents[1] / ".github/workflows/recent.yml").read_text()
    assert recent.END == 1799074800000
    assert formatdate(recent.END // 1000, usegmt=True) == "Mon, 04 Jan 2027 15:00:00 GMT"
    assert "now >= 1798329600 && now < 1799074800" in data
    ctx.t = recent.END - 1
    ctx.responses = [dict(state="closed")]
    assert recent.main() == 0 and len(ctx.calls) == 1
    ctx.t += 1
    with pytest.raises(recent.worker.Expired):
        recent.hosted()


@pytest.mark.parametrize("deadline", [1798642800000, recent.END])
def test_claim_cannot_outlive_shorter_deadline(ctx, deadline):
    ctx.t = deadline - 1
    ctx.handshakes = [1]
    ctx.responses = [dict(READY, until=deadline if deadline < recent.END else deadline + 60_000)]
    assert recent.main() == 1 and [c[0] for c in ctx.calls] == ["POST"]


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("delta,wait", [(-120, 210), (0, 90), (120, 90), (-360, 450)])
def test_wait_for_both_clocks(ctx, index, delta, wait):
    date = formatdate(START // 1000 + delta, usegmt=True)
    retry = formatdate(START // 1000 + 90, usegmt=True)
    row = stop_row(ctx, rate_reply(["Date: " + date, "Retry-After: " + retry]), index)
    assert (row["retryAfter"], row["retrySeconds"], row["retryEligible"]) == ("date", wait, True)


@pytest.mark.parametrize("dates", [["invalid"], ["", ""], [formatdate(0, usegmt=True)] * 2])
def test_invalid_reference_time(ctx, dates):
    hint = "Retry-After: " + formatdate(START // 1000 + 90, usegmt=True)
    row = stop_row(ctx, rate_reply([hint, *("Date: " + d for d in dates)]), 1)
    assert row["retryAfter"] == "invalid" and not {"retryEligible", "retrySeconds"} & row.keys()


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("key", ["message", "error"])
@pytest.mark.parametrize("encoding", ["gzip", "identity"])
def test_only_single_rate_code(ctx, index, key, encoding):
    body = json.dumps({key: "rate_limit_exceeded"}).encode() + b"\r\n"
    fields = [
        'Content-Type: application/json; charset="UTF-8"',
        "Content-Encoding: " + encoding,
        "Retry-After: 181",
    ]
    reply = rate_reply(fields, gzip.compress(body) if encoding == "gzip" else body)
    row = stop_row(ctx, reply, index)
    assert row["retryEligible"] and row["retrySeconds"] == 181 and row["stopReason"] == "http_429"
    assert "rate_limit_exceeded" not in json.dumps(row)


@pytest.mark.parametrize(
    "body",
    [
        b'{"error":"rate_limit_exceeded","message":"login_required"}',
        b'{"error":"challenge_required","error":"rate_limit_exceeded"}',
        b'{"message":"rate_limit_exceeded","message":"rate_limit_exceeded"}',
        b'{"status":"fail","error":"rate_limit_exceeded"}',
        b'{"data":{"message":"rate_limit_exceeded"}}',
        b'{"message":"rate_limit_exceeded"}\x00',
        b'{"error":"rate_limit_exceeded"}{}',
        b'{"error":"rate_limit_exceeded"}\nAccess denied',
        b'{"message":"rate_limit_exceeded "}',
        b'{"message":"feedback_required"}',
        b'{"message":"rate_limit_exceeded"',
        b"429 Too Many Requests",
    ],
)
def test_reject_uncertain_json(ctx, body):
    row = stop_row(ctx, rate_reply(["Content-Type: application/json"], body), 1)
    assert "retryEligible" not in row


@pytest.mark.parametrize(
    "extra",
    [
        "CF-Mitigated: challenge",
        "X-Step: verify",
        "X-Step: two_factor",
        "X-State: MFA",
        "X-Captcha: yes",
        "X-State: password required",
        "X-State: forbidden",
        "X-Step: account locked",
        "X-Step: access_restricted",
        "Trailer: Retry-After",
    ],
)
@pytest.mark.parametrize("status", [429, 302])
def test_contradiction_blocks_both_exceptions(ctx, extra, status):
    if status == 429:
        first = stop_row(ctx, rate_reply([extra]), 1)
        assert "retryEligible" not in first
        return
    job = proven(ctx)
    fields = ["Location: /@sample05", extra]
    ctx.responses = [
        dict(READY, until=ctx.t + 60000, jobs=[job, READY["jobs"][0]]),
        rate_reply(fields, status=302, reason="Found"),
        dict(state="accepted"),
    ]
    assert recent.main() == 0 and [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
    (row,) = ctx.calls[-1][-1]["results"]
    assert row["status"] == "uncertain" and row["getAttempts"] == 1
    assert not {"itemReason", "views", "retryEligible"} & row.keys()


@pytest.mark.parametrize(
    "reason,extra",
    [
        ("Access denied", []),
        ("Found", ["X-Status: rate_limit_exceeded"]),
        ("Found", ["X-Status: Too Many Requests"]),
        ("Login required", []),
        ("Found", ["X-Status: suspended"]),
    ],
)
def test_author_evidence_does_not_clear_ambiguous_status(ctx, reason, extra):
    job = proven(ctx)
    ctx.responses = [
        dict(READY, until=ctx.t + 60000, jobs=[job, READY["jobs"][0]]),
        rate_reply(["Location: /@sample05", *extra], status=302, reason=reason),
        dict(state="accepted"),
    ]
    assert recent.main() == 0 and [c[0] for c in ctx.calls] == ["POST", "GET", "POST"]
    (row,) = ctx.calls[-1][-1]["results"]
    assert row["status"] == "uncertain" and row["stopReason"] == "redirect_other"
    assert row["getAttempts"] == 1 and "itemReason" not in row


def cross_case(
    ctx,
    loc,
    *,
    fields=(),
    body=b"",
    reason="Found",
    status=302,
    frame=True,
    slot=6,
    proof=False,
    profile=False,
    prefix=None,
    delay=0,
    offset=0,
):
    job = proven(ctx, slot)
    if not proof:
        job.pop("authorProof")
    if profile:
        job = JOBS["jobs"][0]
    ctx.t += offset
    paths = [] if loc is None else ["Location: " + loc]
    reply = rate_reply([*paths, *fields], body, status=status, reason=reason, frame=frame)
    reply.read = lambda *args: pytest.fail("redirect must remain unread")
    jobs = [job, dict(JOBS["jobs"][0], id="after", user="another")]
    before = []
    if prefix:
        other = dict(job, id="first", code="Another05")
        jobs.insert(0, other)
        if prefix == "isolated":
            other["authorProof"] = dict(profileAt=ctx.t - 100, otherAt=ctx.t - 1000)
            before = [rate_reply(["Location: /@sample05"], status=302, reason="Found")]
        elif prefix == "pre":
            ctx.connect_errors = [TimeoutError()]
        else:
            before = [
                list(PAGES.values())[1]
                .replace("Example05", "Another05")
                .replace(str(JOBS["jobs"][1]["at"] // 1000), str(other["at"] // 1000))
                .encode()
            ]
    ctx.responses = [
        dict(READY, jobs=jobs, until=ctx.t + 60_000),
        *before,
        reply,
        dict(state="accepted"),
    ]
    ctx.read_times = [0] * len(before) + [delay]
    assert recent.main() == 0 and not ctx.responses
    assert [c[0] for c in ctx.calls] == ["POST", *(["GET"] * (1 + len(before))), "POST"]
    for call, issued in zip(ctx.calls[1:-1], jobs[1:] if prefix == "pre" else jobs, strict=False):
        assert call[2] == recent.url(issued["user"], issued.get("code")).removeprefix(recent.ORIGIN)
    rows = ctx.calls[-1][-1]["results"]
    row = rows[-1]
    assert len(rows) == 1 + int(bool(prefix))
    assert row["status"] in ("uncertain", "limited") and row["getAttempts"] == len(before) + 1
    assert not {"views", "posts", "itemReason", "retryEligible", "authorProof"} & row.keys()
    assert all("crossCheck" not in x for x in rows[:-1])
    assert all(
        s not in json.dumps(ctx.calls) for s in ("sensitive", "utm_source", "Location", "profileAt")
    )
    return row


@pytest.mark.parametrize("slot", [6, 12, 24, 36])
@pytest.mark.parametrize(
    "dest,proof,kind",
    [
        ("/@sample05", False, "other_target"),
        ("https://www.threads.com/@sample05/", False, "other_target"),
        ("/@sample05#profile", False, "other_route"),
        ("/@sample05/?utm_source=threads", True, "other_route"),
        (
            "https://www.threads.com/@sample05?utm_source=instagram&utm_medium=share#top",
            True,
            "other_route",
        ),
        ("/@sample05?utm_source=threads&utm_medium=social", False, "other_route"),
    ],
)
def test_cross_check_is_hint_only(ctx, slot, dest, proof, kind, capsys):
    row = cross_case(
        ctx, dest, slot=slot, proof=proof, fields=["Content-Type: text/html; charset=utf-8"]
    )
    assert row["crossCheck"] is True and row["redirectKind"] == kind
    assert row["status"] == "uncertain" and row["stopReason"] == "redirect_other"
    assert row["retryAfter"] == "absent" and row["httpStatus"] == 302
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "dest",
    [
        None,
        "/",
        "/@another",
        "/@sample05/post/Another05",
        "/@sample05/post/Example05",
        "/@sample05?next=/@sample05",
        "/@sample05?utm_source=threads&next=/login",
        "/@sample05?utm_source=threads&utm_source=threads",
        "/@sample05?utm_source=threads&state=sensitive",
        "/@sample05?utm_source=%74hreads",
        "/@sample05?utm_source=threads%23top",
        "/@sample05?utm_source=login",
        "/@sample05#top#top",
        "/@sample05#verify",
        "/@sample05#sensitive",
        "/@sample05#",
        "/@sample05?",
        "/@sample05?xmt=sensitive",
        "/@@sample05",
        "/%40sample05",
        "/@Sample05",
        "/@sample05//",
        "http://www.threads.com/@sample05",
        "https://www.threads.net/@sample05",
        "https://threads.com/@sample05",
        "//www.threads.com/@sample05",
        "https://www.threads.com:443/@sample05",
        "https://www.threads.com@external.invalid/@sample05",
        "https://www.threads.com.invalid/@sample05",
        "https://www.threads.com/other/../@sample05",
        "/@sample05?utm_source=instagram&utm_medium=share#login",
        "/@sample05?redirect_uri=sensitive",
    ],
)
def test_cross_check_rejects_ambiguous_destinations(ctx, dest):
    assert "crossCheck" not in cross_case(ctx, dest)


@pytest.mark.parametrize(
    "extra",
    [
        "Set-Cookie: sensitive",
        "WWW-Authenticate: sensitive",
        "Proxy-Authenticate: sensitive",
        "Location: /@sample05",
        "Location: /login",
        "Trailer: Retry-After",
        "Transfer-Encoding: chunked",
        "Refresh: 0;url=/login",
        "Retry-After: 0",
        "Retry-After: invalid",
        "Content-Length: 0",
        "X-Captcha: 1",
        "X-Redirect: sensitive",
        "X-Step: checkpoint",
        "X-Whatever: sensitive",
        "Server: authentication-required",
        "Server: access_denied",
        "Server: blocked",
        "Vary: Login",
        "Cache-Control: rate-limit",
        "Cache-Control: challenge",
        "Cache-Control: redirect",
        "Cache-Control: consent",
        "Server: verify",
        "Server: suspended",
    ],
)
def test_cross_check_rejects_ambiguous_headers(ctx, extra):
    assert "crossCheck" not in cross_case(ctx, "/@sample05?utm_source=threads", fields=[extra])


@pytest.mark.parametrize(
    "options",
    [
        dict(status=301),
        dict(status=303),
        dict(status=307),
        dict(status=308),
        dict(status=401),
        dict(status=403),
        dict(status=429),
        dict(reason="Login required"),
        dict(frame=False),
        dict(body=b"challenge_required"),
        dict(profile=True),
        dict(prefix="isolated"),
        dict(offset=recent.SLOT_GRACE, delay=1),
    ],
)
def test_cross_check_excludes_other_states(ctx, options):
    assert "crossCheck" not in cross_case(ctx, "/@sample05#top", **options)


@pytest.mark.parametrize("prefix", ["pre", "ok"])
def test_cross_check_keeps_position_separate_from_attempts(ctx, prefix):
    row = cross_case(ctx, "/@sample05", prefix=prefix)
    assert ("crossCheck" in row) == (prefix == "ok")
    assert row["getAttempts"] == (1 if prefix == "pre" else 2)


@pytest.mark.parametrize(
    "extra",
    [
        "Date: invalid",
        "Expires: invalid",
        "Vary: *",
        "X-Frame-Options: redirect",
        "Content-Type: text/html; next=sensitive",
        "Cache-Control: private, locked",
    ],
)
def test_unknown_review_metadata(ctx, extra):
    assert "crossCheck" not in cross_case(ctx, "/@sample05", fields=[extra])


def test_passive_headers_are_never_forwarded(ctx):
    fields = [
        "Date: " + formatdate(START // 1000, usegmt=True),
        "Cache-Control: private, no-cache, no-store, must-revalidate",
        "Strict-Transport-Security: max-age=3600; includeSubDomains; preload",
        "X-Frame-Options: DENY",
        "Content-Type: text/html; charset=UTF-8",
    ]
    row = cross_case(ctx, "/@sample05", fields=fields)
    assert row["crossCheck"] is True and "private" not in json.dumps(row)
