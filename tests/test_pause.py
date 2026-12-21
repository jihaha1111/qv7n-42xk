import json
import subprocess
import time

import pytest

from collector import pack
from collector.pause import PauseCheck


def test_latched(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "fake")
    p = PauseCheck("a" * 32)
    monkeypatch.setattr(p, "_query", lambda: True)
    assert p.check() == "peer_pause"
    monkeypatch.setattr(p, "_query", lambda: False)
    assert p.check() == "peer_pause"


def test_read_failure(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "fake")
    p = PauseCheck("a" * 32)
    monkeypatch.setattr(time, "sleep", lambda *_: None)

    def failure():
        raise subprocess.TimeoutExpired("fake", 8)

    monkeypatch.setattr(p, "_query", failure)
    assert p.check() == "coordination_unavailable"


@pytest.mark.parametrize("peer,kept", [(True, 0), (False, 1)])
def test_ready_items_preserved(monkeypatch, tmp_path, peer, kept):
    pytest.importorskip("nacl")
    from nacl.public import PrivateKey, SealedBox

    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_SHA", "abc")
    monkeypatch.setenv("GH_TOKEN", "fake")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setattr(PauseCheck, "_query", lambda _: peer)
    monkeypatch.setattr(pack, "read_once", lambda u: (200, u, "demo"))
    monkeypatch.setattr(
        pack, "select", lambda *a, **k: ("ok", {i: ("photo", str(i), "a" * 64) for i in range(3)})
    )
    seen = []

    def read(s, path):
        seen.append(s)
        if s == "1":
            raise pack.MediaIssue("http_429")
        path.write_bytes(b"example")

    def compress(p, base):
        f = base / "encoded"
        f.write_bytes(b"x" * 90)
        return f, dict(kind="photo", bytes=90, digest="1" * 64, md5="2" * 32)

    monkeypatch.setattr(pack, "read_public", read)
    monkeypatch.setattr(pack, "compress", compress)
    monkeypatch.setattr(
        pack.secondary, "descriptor", lambda *_: dict(bytes=7, digest="3" * 64, mime="image/jpeg")
    )
    key = PrivateKey.generate()
    cfg = dict(
        variant="both",
        group="b" * 32,
        width=1,
        public=bytes(key.public_key).hex(),
        entries=[["example", "AbCDefg1234", 3, 0]],
        commit="abc",
        expires=time.time() + 120,
        bucket="sample",
    )
    assert pack.prepare(cfg, tmp_path, "c" * 32) == bool(kept)
    data = json.loads(SealedBox(key).decrypt((tmp_path / "request.bin").read_bytes()))
    assert len(data["items"]) == len(data["inputs"]) == kept
    assert data["halt"] == ("peer_pause" if peer else "http_429")
    assert seen == ([] if peer else ["0", "1"])
    if not peer:
        assert (tmp_path / "hold").read_text() == "1"
        assert (tmp_path / "out").read_text() == "notice=hold-" + cfg["group"] + "\n"
        assert (tmp_path / "files" / ("1" * 64)).exists()
        assert (tmp_path / "secondary" / ("3" * 64)).exists()
