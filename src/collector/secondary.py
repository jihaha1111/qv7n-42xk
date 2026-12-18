"""Optional file-specific transfer receipts. No reusable account authorization on workers."""

from __future__ import annotations

import base64
import concurrent.futures as cf
import gzip
import hashlib
import http.client
import io
import json
import re
from urllib.parse import parse_qs, urlsplit

from .browser import require_hosted
from .codec import MediaIssue, require


def descriptor(path, kind):
    with path.open("rb") as fh:
        prefix = fh.read(16)
        fh.seek(0)
        digest = hashlib.file_digest(fh, "sha256").hexdigest()
    if kind == "video":
        require(prefix[4:8] == b"ftyp", "format")
        mime = "video/quicktime" if prefix[8:12] == b"qt  " else "video/mp4"
    elif prefix[:3] == b"\xff\xd8\xff":
        mime = "image/jpeg"
    elif prefix[:8] == b"\x89PNG\r\n\x1a\n":
        mime = "image/png"
    elif prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP":
        mime = "image/webp"
    elif prefix[:3] == b"GIF":
        mime = "image/gif"
    else:
        require(prefix[4:8] == b"ftyp" and prefix[8:12] in (b"avif", b"heic", b"mif1"), "format")
        mime = "image/avif" if prefix[8:12] == b"avif" else "image/heic"
    size = path.stat().st_size
    require(0 < size <= 300_000_000, "oversize")
    return dict(mime=mime, digest=digest, bytes=size)


def destination(value):
    require(isinstance(value, str) and 16 < len(value) <= 4096 and value.isascii())
    require(not any(ord(x) <= 32 or ord(x) > 126 for x in value))
    uri = urlsplit(value)
    require(
        uri.scheme == "https"
        and uri.netloc in {"www.googleapis.com", "drive.googleapis.com", "content.googleapis.com"}
    )
    require(uri.path == "/upload/drive/v3/files" and not uri.fragment)
    fields = parse_qs(uri.query, strict_parsing=True, max_num_fields=15)
    require(fields.get("uploadType") == ["resumable"] and len(fields.get("upload_id", [])) == 1)
    require(not ({"access_token", "oauth_token", "key", "token"} & set(fields)))
    return uri.netloc, uri.path + "?" + uri.query


def read_grant(data, private, job, files):
    from nacl.public import PrivateKey, SealedBox

    sealed = base64.b64decode(data, validate=True)
    require(60 < len(sealed) <= 240000)
    raw = SealedBox(PrivateKey(private)).decrypt(sealed)
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f:
        doc = json.loads(f.read(1800000))
    require(doc["job"] == job and len(doc["entries"]) == len(files))
    for payment, asset in zip(doc["entries"], files, strict=True):
        require(payment[0] == asset["digest"] and re.fullmatch("[a-f0-9]{64}", asset["digest"]))
        if len(payment) == 1:
            continue
        require(len(payment) == 4 and re.fullmatch("[A-Za-z0-9_-]{8,150}", payment[1]))
        require(re.fullmatch("[A-Za-z0-9_-]{8,150}", payment[2]))
        destination(payment[3])
    return doc["entries"]


def transfer(entry, asset, folder):
    require_hosted()
    if len(entry) == 1:
        return ["skip", 0]
    digest, identity, parent, session = entry
    require(digest == asset["digest"] and re.fullmatch("[a-f0-9]{64}", digest))
    path = folder / digest
    host, target = destination(session)
    conn = http.client.HTTPSConnection(host, timeout=145)
    try:
        with path.open("rb") as fh:
            require(
                path.stat().st_size == asset["bytes"]
                and hashlib.file_digest(fh, "sha256").hexdigest() == digest
            )
            fh.seek(0)
            conn.request(
                "PUT",
                target,
                body=fh,
                headers={"Content-Length": str(asset["bytes"]), "Content-Type": asset["mime"]},
            )
        res = conn.getresponse()
        data = res.read(24576)
        if res.status not in (200, 201):
            return ["check", res.status]
        record = json.loads(data)
        require(
            record["id"] == identity
            and record["parents"] == [parent]
            and not record["trashed"]
            and not record["shared"]
        )
        require(int(record["size"]) == asset["bytes"] and record["sha256Checksum"] == digest)
        return ["stored", res.status]
    except (KeyError, TypeError, ValueError, OSError, MediaIssue, http.client.HTTPException):
        return ["check", 0]
    finally:
        conn.close()


def apply(entries, files, folder):
    require_hosted()
    with cf.ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(lambda a, b: transfer(a, b, folder), entries, files))
