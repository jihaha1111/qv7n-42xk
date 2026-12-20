import io
import json
import zipfile
from types import SimpleNamespace

import pytest

from collector import pack


@pytest.fixture
def peer(monkeypatch):
    job = "b" * 32
    clock = SimpleNamespace(seconds=0.0, available=720, owner="example", reads=0)

    def sleep(seconds):
        assert 0 < seconds <= 9
        clock.seconds += seconds

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("answer.bin", json.dumps({"job": job, "packets": []}))

    def api(args, **options):
        assert args[:2] == ["gh", "api"]
        if "artifacts?" in args[2]:
            data = []
            if clock.seconds >= clock.available:
                data.append(
                    {
                        "name": "reply-" + job,
                        "expired": False,
                        "size_in_bytes": 200,
                        "workflow_run": {"id": 1},
                        "id": 2,
                    }
                )
            return json.dumps({"artifacts": data}).encode()
        if args[2].endswith("/runs/1"):
            return json.dumps(
                {
                    "path": ".github/workflows/return.yml",
                    "head_sha": "test",
                    "actor": {"login": clock.owner},
                    "event": "workflow_dispatch",
                    "run_attempt": 1,
                }
            ).encode()
        assert args[2].endswith("/artifacts/2/zip")
        clock.reads += 1
        return buf.getvalue()

    monkeypatch.setattr(pack, "require_hosted", lambda: None)
    monkeypatch.setattr(pack, "time", SimpleNamespace(monotonic=lambda: clock.seconds, sleep=sleep))
    monkeypatch.setattr(pack.subprocess, "check_output", api)
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/sample")
    monkeypatch.setenv("GITHUB_REPOSITORY_OWNER", "example")
    monkeypatch.setenv("GITHUB_SHA", "test")
    return clock, job


def test_slow_response_is_consumed_once(tmp_path, peer):
    clock, job = peer
    out = tmp_path / "received"
    pack.lookup(out, "reply-" + job, job)
    assert clock.seconds == 720 and clock.reads == 1
    assert json.loads(out.read_text()) == {"job": job, "packets": []}


@pytest.mark.parametrize("available,owner", [(1300, "example"), (9, "unexpected")])
def test_missing_or_wrong_response_has_a_bounded_wait(tmp_path, peer, available, owner):
    clock, job = peer
    clock.available = available
    clock.owner = owner
    out = tmp_path / "received"
    with pytest.raises(TimeoutError):
        pack.lookup(out, "reply-" + job, job)
    assert clock.seconds == 1200 and clock.reads == 0
    assert not out.exists()


@pytest.mark.parametrize("available,received", [(1500, True), (2200, False)])
def test_wide_channel_is_bounded(tmp_path, peer, available, received):
    clock, job = peer
    clock.available = available
    out = tmp_path / "received"
    if received:
        pack.lookup(out, "reply-" + job, job, wide=True)
        assert clock.seconds >= available and clock.reads == 1
    else:
        with pytest.raises(TimeoutError):
            pack.lookup(out, "reply-" + job, job, wide=True)
        assert clock.seconds == 2100 and clock.reads == 0
    assert out.exists() == received


def test_distinct_channels():
    from pathlib import Path

    data = (Path(__file__).parents[1] / ".github/workflows/package.yml").read_text()
    assert "options: [" + ",".join(repr(str(i)) for i in range(19)) + "]" in data
    assert "group: package-${{ inputs.track }}" in data
    assert "secrets[format('PACK_REQUEST_{0}', inputs.track)]" in data
