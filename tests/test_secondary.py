import base64
import gzip
import hashlib
import json
import time

import pytest

from collector import pack, secondary
from collector.codec import MediaIssue
from collector.selection import choose

HOST = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=sample"
JOB = "42" * 16
BODY = b"\xff\xd8\xff" + b"example" * 52
DIGEST = hashlib.sha256(BODY).hexdigest()
SOURCE = {"mime": "image/jpeg", "digest": DIGEST, "bytes": len(BODY)}
EXAMPLE = [DIGEST, "example-test-id", "sample-parent", HOST]


def test_highest_valid_option():
    a = "https://example.cdninstagram.com/test"
    obj = {
        "image_versions2": {
            "candidates": [{"url": a + str(n), "width": n, "height": n} for n in (360, 1920, 1280)]
        }
    }
    assert choose(obj) == ("photo", a + "1280")
    assert choose(obj, True) == ("photo", a + "1920")


@pytest.mark.parametrize(
    "invalid",
    [
        HOST.replace("www.", "other."),
        HOST.replace("https:", "http:"),
        HOST + "#test",
        HOST.replace("www.", "person@www."),
        HOST + "&key=temp",
        HOST + "&upload_id=bad",
        HOST.replace("files?", "files/other?"),
        HOST.replace("resumable", "media"),
        HOST.replace("googleapis.com", "googleapis.com.other.invalid"),
        HOST.replace("upload_id=", "id="),
    ],
)
def test_reject_other_targets(invalid):
    with pytest.raises(MediaIssue):
        secondary.destination(invalid)


def test_raw_hash_and_session_identity(tmp_path):
    pytest.importorskip("nacl")
    from nacl.public import PrivateKey, SealedBox

    path = tmp_path / "input"
    path.write_bytes(BODY)
    assert secondary.descriptor(path, "photo") == SOURCE
    key = PrivateKey.generate()

    def wrap(file):
        doc = {"job": JOB, "entries": [file]}
        return base64.b64encode(
            SealedBox(key.public_key).encrypt(gzip.compress(json.dumps(doc).encode()))
        )

    sealed = wrap(EXAMPLE)
    assert b"googleapis" not in sealed
    assert secondary.read_grant(sealed, bytes(key), JOB, [SOURCE]) == [EXAMPLE]
    with pytest.raises(MediaIssue):
        secondary.read_grant(sealed, bytes(key), "12" * 16, [SOURCE])
    with pytest.raises(MediaIssue):
        secondary.read_grant(sealed, bytes(key), JOB, [dict(SOURCE, digest="0" * 64)])
    with pytest.raises(MediaIssue):
        secondary.read_grant(sealed, bytes(key), JOB, [SOURCE, SOURCE])
    assert secondary.read_grant(wrap([DIGEST]), bytes(key), JOB, [SOURCE]) == [[DIGEST]]


@pytest.mark.parametrize(
    "bad", ["size", "sha256Checksum", "shared", "trashed", "id", "parents", None]
)
def test_closed_upload(tmp_path, monkeypatch, bad):
    monkeypatch.setattr(secondary, "require_hosted", lambda: None)
    (tmp_path / DIGEST).write_bytes(BODY)

    class TestLink:
        def __init__(self, host, timeout):
            assert host == "www.googleapis.com"

        def request(self, method, target, body, headers):
            assert method == "PUT" and target.startswith("/upload/drive/v3/files?")
            assert body.read() == BODY and set(headers) == {"Content-Length", "Content-Type"}

        def getresponse(self):
            return self

        status = 200

        def read(self, n):
            data = dict(
                id=EXAMPLE[1],
                size=len(BODY),
                parents=[EXAMPLE[2]],
                sha256Checksum=DIGEST,
                trashed=False,
                shared=False,
            )
            if bad:
                data[bad] = True
            return json.dumps(data).encode()

        def close(self):
            pass

    monkeypatch.setattr(secondary.http.client, "HTTPSConnection", TestLink)
    assert secondary.transfer(EXAMPLE, SOURCE, tmp_path) == (
        ["check", 0] if bad else ["stored", 200]
    )


@pytest.mark.parametrize("variant", ["both", "source", "changed"])
def test_signed_input_is_local_and_ordered(monkeypatch, tmp_path, variant):
    pytest.importorskip("nacl")
    from nacl.public import PrivateKey, SealedBox

    key = PrivateKey.generate()
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_SHA", "abc")
    monkeypatch.setattr(pack, "read_once", lambda k: (200, k, b"demo"))
    monkeypatch.setattr(
        pack,
        "select",
        lambda *_, **kw: (
            ("ok", {0: ("photo", "test-url", DIGEST)}) if kw["largest"] else ("bad", {})
        ),
    )
    monkeypatch.setattr(pack, "read_public", lambda s, p: p.write_bytes(BODY))
    monkeypatch.setattr(pack, "inspect", lambda p: ("photo", []))

    def encode(p, root):
        assert variant == "both"
        x = root / "a"
        x.write_bytes(b"converted")
        return x, dict(kind="photo", bytes=9, digest="0" * 64)

    monkeypatch.setattr(pack, "compress", encode)
    cfg = dict(
        public=bytes(key.public_key).hex(),
        commit="abc",
        expires=int(time.time()) + 100,
        bucket="example",
        entries=[["demo", "test89", 1, 0]],
        variant="both" if variant == "both" else "source",
    )
    if variant != "both":
        cfg["expected"] = {"test89/0": DIGEST if variant == "source" else "f" * 64}
    assert pack.prepare(cfg, tmp_path, JOB) == (variant != "changed")
    packet = SealedBox(key).decrypt((tmp_path / "request.bin").read_bytes())
    assert BODY not in packet and b"test-url" not in packet
    result = json.loads(packet)
    if variant == "changed":
        assert result["errors"] == {"changed": 1} and not result["inputs"]
        assert not list((tmp_path / "secondary").iterdir())
    else:
        assert result["inputs"] == [SOURCE]
        assert (tmp_path / "secondary" / DIGEST).read_bytes() == BODY
        assert bool(list((tmp_path / "files").iterdir())) == (variant == "both")


@pytest.mark.parametrize("variant", ["both", "source"])
def test_dispatch_does_not_export_any_session_or_data(tmp_path, monkeypatch, variant):
    pytest.importorskip("nacl")
    from nacl.public import PrivateKey, SealedBox

    private = PrivateKey.generate()
    destination = PrivateKey.generate()
    monkeypatch.setenv("GITHUB_RUN_ID", "119")
    monkeypatch.setenv("GITHUB_SHA", "commit")
    converted = [dict(digest="a" * 64)] if variant == "both" else [{"kind": "photo"}]
    data = dict(
        job=JOB,
        version="commit",
        run="119",
        items=converted,
        inputs=[SOURCE],
        variant=variant,
        public=bytes(destination.public_key).hex(),
    )
    (tmp_path / "state").write_text(json.dumps(data))
    (tmp_path / "private").write_bytes(bytes(private))
    payload = gzip.compress(json.dumps(dict(job=JOB, entries=[EXAMPLE])).encode())
    packet = base64.b64encode(SealedBox(private.public_key).encrypt(payload)).decode()
    (tmp_path / "answer.bin").write_text(json.dumps(dict(job=JOB, packets=[packet])))

    def send_secondary(entries, files, folder):
        assert entries == [EXAMPLE] and files == [SOURCE]
        return [["stored", 200]]

    monkeypatch.setattr(secondary, "apply", send_secondary)
    pack.send(tmp_path)
    result = SealedBox(destination).decrypt((tmp_path / "receipt.bin").read_bytes())
    assert b"upload_id" not in result and b"example-test-id" not in result
    assert json.loads(result)["secondary"] == [["stored", 200]]


@pytest.mark.parametrize(
    ("steps", "expected", "offsets"),
    [
        ([(503, None), (200, None)], ["stored", 200], [0, None]),
        ([(0, None), (308, "bytes=0-31"), (201, None)], ["stored", 201], [0, None, 32]),
        ([(502, None), (308, None), (200, None)], ["stored", 200], [0, None, 0]),
        ([(504, None), (308, "bytes=1-10")], ["check", 0], [0, None]),
        ([(500, None), (308, "bytes=0-999")], ["check", 0], [0, None]),
        ([(503, None)] * 4, ["check", 503], [0, None, None, None]),
        ([(403, None)], ["check", 403], [0]),
        ([(429, None)], ["check", 429], [0]),
        ([(0, None), (404, None)], ["check", 404], [0, None]),
        ([(503, None), (301, None)], ["check", 301], [0, None]),
        ([(308, "bytes=0-1")] * 2, ["check", 0], [0, 2]),
        ([(308, "bytes=0-3"), (308, "bytes=0-1")], ["check", 0], [0, 4]),
        ([(308, None), (308, None)], ["check", 0], [0, 0]),
        ([(308, f"bytes=0-{n}") for n in range(7)], ["check", 0], list(range(7))),
    ],
)
def test_recover_same_session(tmp_path, monkeypatch, steps, expected, offsets):
    monkeypatch.setattr(secondary, "require_hosted", lambda: None)
    monkeypatch.setattr(secondary.time, "sleep", lambda _: None)
    (tmp_path / DIGEST).write_bytes(BODY)
    calls = []

    class Session:
        def __init__(self, host, timeout):
            assert host == "www.googleapis.com"

        def request(self, method, target, body, headers):
            assert method == "PUT" and "https://www.googleapis.com" + target == HOST
            offset = offsets[len(calls)]
            self.status, self.received = steps[len(calls)]
            calls.append(offset)
            if offset is None:
                assert body == b"" and headers == {
                    "Content-Length": "0",
                    "Content-Range": f"bytes */{len(BODY)}",
                }
            else:
                assert body.read() == BODY[offset:]
                assert headers["Content-Length"] == str(len(BODY) - offset)
                if offset:
                    assert headers["Content-Range"] == f"bytes {offset}-{len(BODY) - 1}/{len(BODY)}"
            if not self.status:
                raise TimeoutError()

        def getresponse(self):
            return self

        def read(self, n):
            return json.dumps(
                dict(
                    id=EXAMPLE[1],
                    size=len(BODY),
                    parents=[EXAMPLE[2]],
                    sha256Checksum=DIGEST,
                    trashed=False,
                    shared=False,
                )
            ).encode()

        def getheader(self, name):
            assert name == "Range"
            return self.received

        def close(self):
            pass

    monkeypatch.setattr(secondary.http.client, "HTTPSConnection", Session)
    assert secondary.transfer(EXAMPLE, SOURCE, tmp_path) == expected
    assert calls == offsets
