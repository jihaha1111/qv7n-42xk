"""Offline runner, clock, TLS transport and service doubles."""

import json
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest

from collector import recent, worker

BASE = Path(__file__).parent / "fixtures"
PAGES = json.loads((BASE / "worker.json").read_text())
JOBS = json.loads((BASE / "jobs.json").read_text())
START = recent.START + 12345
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

        def request(self, method, path, headers, body=None):
            state.calls.append(
                (method, self.host, path, headers, json.loads(body) if body else None)
            )

        def getresponse(self):
            if not state.responses:
                pytest.fail("extra request")
            data = state.responses.pop(0)
            if isinstance(data, Exception):
                raise data
            status, data = data if isinstance(data, tuple) else (200, data)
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


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_ready(ctx, event, capsys):
    ctx.env.update(GITHUB_EVENT_NAME=event, SCHEDULE=recent.CRON)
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

    def read(link, until):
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


def test_job_scope():
    data = (BASE.parents[1] / ".github/workflows/recent.yml").read_text()
    assert recent.CRON in data and "workflow_dispatch:" in data
    assert str(recent.START // 1000) in data and str(recent.END // 1000) in data
    assert "cancel-in-progress: false" in data and "contents: read" in data
    assert "persist-credentials: false" in data and "upload-artifact" not in data
    assert "github.actor == github.repository_owner" in data and "github.run_attempt == 1" in data
