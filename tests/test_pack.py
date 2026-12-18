import json
import shutil
import subprocess
import sys
import time

import pytest

from collector.codec import MediaIssue, cdn, compress, read_public, signed_destination, submit
from collector.model import url
from collector.pack import prepare
from collector.sample import doc
from collector.selection import choose, plan, select

ACCOUNT = "sample_test"
KEY = "cid987"
ROW = [ACCOUNT, KEY, 1, 0]
REF = url(ACCOUNT, KEY)
SRC = "https://example.cdninstagram.com/p/a"
IMAGE = dict(image_versions2=dict(candidates=[dict(url=SRC, width=960, height=720)]))
MOVIE = dict(IMAGE, video_versions=[dict(url=SRC + "/clip")], media_type=2)


def record(**extra):
    return dict(code=KEY, user={"username": ACCOUNT}, **extra)


def test_only_author_and_exact_file_slot():
    a = record(carousel_media=[IMAGE, MOVIE], carousel_media_count=2)
    status, d = select([ACCOUNT, KEY, 2, 1], 200, REF, doc(a))
    assert status == "ok" and list(d) == [1] and d[1][:2] == ("video", SRC + "/clip")
    assert select(ROW, 200, REF, doc(a)) == ("count_changed", {})
    assert (
        select(ROW, 200, REF, doc(dict(record(**IMAGE), user={"username": "someone"})))[0]
        == "mismatch"
    )
    assert select(ROW, 200, REF, doc(record(**IMAGE, is_reply=True)))[0] == "relation"
    assert select(ROW, 403, REF, doc(a)) == ("blocked", {})
    assert select(
        ROW, 200, REF, '<link rel="canonical" href="https://example.org/">' + doc(record(**IMAGE))
    ) == ("mismatch", {})
    assert select(ROW, 200, REF, doc(record(**IMAGE)))[1][0][:2] == ("photo", SRC)
    assert not choose(dict(IMAGE, media_type=2))
    assert not choose(dict(video_versions=[dict(url="http://127.0.0.1/a")]))
    assert plan([ROW]) == [ROW]
    for invalid in ([[ACCOUNT, KEY, 1, 1]], [ROW, ROW], [], [[ACCOUNT, KEY, 21, 0]]):
        with pytest.raises(MediaIssue):
            plan(invalid)


def test_destinations_and_environment(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(PermissionError):
        read_public(SRC, tmp_path / "never")
    with pytest.raises(PermissionError):
        submit(None, None, None, None, None)
    for s in (
        "https://cdninstagram.com.evil.test/a",
        "https://user@ex.fbcdn.net/a",
        "http://ex.fbcdn.net/a",
        "https://ex.fbcdn.net:8181/a",
        "https://ex.fbcdn.net/\n",
    ):
        with pytest.raises(MediaIssue):
            cdn(s)
    with pytest.raises(MediaIssue):
        signed_destination(SRC, {"kind": "photo"}, "a" * 64, "demo")


def test_no_stored_source_or_body(tmp_path, monkeypatch):
    pytest.importorskip("nacl")
    from nacl.public import PrivateKey, SealedBox

    monkeypatch.setenv("GITHUB_RUN_ID", "12")
    monkeypatch.setenv("GITHUB_SHA", "abc")
    fake = doc(record(**IMAGE, caption={"text": "fake caption"}))
    monkeypatch.setattr("collector.pack.read_once", lambda k: (200, k, fake))
    monkeypatch.setattr("collector.pack.read_public", lambda s, p: p.write_bytes(b"original"))

    def fake_compress(p, root):
        file = root / "x"
        file.write_bytes(b"d" * 90)
        return file, dict(kind="photo", bytes=90, digest="1" * 64, md5="a" * 32)

    monkeypatch.setattr("collector.pack.compress", fake_compress)
    key = PrivateKey.generate()
    cfg = dict(
        commit="abc",
        public=bytes(key.public_key).hex(),
        entries=[ROW],
        expires=int(time.time()) + 60,
        bucket="example",
    )
    assert prepare(cfg, tmp_path, "ab" * 16)
    packet = SealedBox(key).decrypt((tmp_path / "request.bin").read_bytes())
    assert (
        len(json.loads(packet)["items"]) == 1
        and b"caption" not in packet
        and SRC.encode() not in packet
    )
    record_sizes = json.loads(packet)
    assert record_sizes["input_sizes"] == [8]
    assert record_sizes["items"][0]["bytes"] == 90
    assert "input_sizes" not in record_sizes["items"][0]
    assert all(b"original" not in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())


@pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("ffmpeg", path="/usr/bin:/bin"),
    reason="optional encoder",
)
@pytest.mark.parametrize("ext,kind", [("jpg", "photo"), ("mp4", "video")])
def test_real_synthetic_compression(tmp_path, ext, kind):
    path = tmp_path / ("fake." + ext)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=teal:s=840x1060:d=1",
            "-threads",
            "1",
            "-frames:v",
            "1" if ext == "jpg" else "4",
            str(path),
        ],
        check=True,
    )
    out, attrs = compress(path, tmp_path)
    assert attrs["kind"] == kind and attrs["bytes"] == out.stat().st_size
