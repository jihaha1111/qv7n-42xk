"""Bounded, temporary file handling on a hosted runner."""

import base64
import hashlib
import http.client
import json
import re
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

from .browser import require_hosted

MAX_SOURCE = 300_000_000
MAX_PIXELS = 56_000_000
FORMATS = {"photo": "image/jpeg", "video": "video/mp4"}


class MediaIssue(Exception):
    pass


def require(ok, code="invalid"):
    if not ok:
        raise MediaIssue(code)


def https(url):
    require(
        isinstance(url, str)
        and len(url) < 9000
        and url.isascii()
        and not re.search(r"[\x00-\x20\x7f\\]", url)
    )
    p = urlsplit(url)
    require(
        p.scheme == "https"
        and p.hostname
        and not p.fragment
        and p.netloc == p.hostname
        and len(p.path) > 1
    )
    return p


def cdn(url):
    p = https(url)
    require(re.fullmatch(r"(?:[a-z0-9-]+\.)+(?:cdninstagram\.com|fbcdn\.net)", p.hostname))
    return p


def target(p):
    return p.path + ("?" + p.query if p.query else "")


def read_public(url, dest):
    require_hosted()
    p = cdn(url)
    conn = http.client.HTTPSConnection(p.hostname, timeout=22)
    try:
        conn.request(
            "GET",
            target(p),
            headers={"Accept": "image/*,video/*", "Accept-Encoding": "identity"},
        )
        response = conn.getresponse()
        code = response.status
        if code != 200:
            raise MediaIssue("http_" + str(code))
        require(
            response.status == 200
            and (response.getheader("Content-Type") or "")
            .split(";")[0]
            .startswith(("image/", "video/", "application/octet-stream")),
            "unavailable",
        )
        size = int(response.getheader("Content-Length") or 0)
        require(0 <= size <= MAX_SOURCE, "oversize")
        start = time.monotonic()
        with dest.open("xb") as fh:
            while True:
                buf = response.read(131072)
                if not buf:
                    break
                require(fh.tell() + len(buf) <= MAX_SOURCE, "oversize")
                require(time.monotonic() - start < 150, "timeout")
                fh.write(buf)
        require(not size or size == dest.stat().st_size, "incomplete")
    finally:
        conn.close()


def inspect(path):
    with path.open("rb") as f:
        prefix = f.read(20)
    if prefix[:3] == b"\xff\xd8\xff":
        fmt = "jpeg_pipe"
    elif prefix[:8] == b"\x89PNG\r\n\x1a\n":
        fmt = "png_pipe"
    elif prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP":
        fmt = "webp_pipe"
    elif prefix[4:8] == b"ftyp":
        fmt = "mov"
    elif prefix[:3] == b"GIF":
        fmt = "gif"
    else:
        raise MediaIssue("format")
    args = ["-v", "error", "-protocol_whitelist", "file", "-f", fmt, "-i", str(path)]
    meta = subprocess.run(
        [
            "ffprobe",
            *args,
            "-show_entries",
            "stream=codec_type,codec_name,width,height,duration:format=duration",
            "-print_format",
            "json",
        ],
        check=True,
        env={"PATH": "/usr/bin:/bin"},
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        timeout=15,
    )
    obj = json.loads(meta.stdout)
    stream = next((s for s in obj.get("streams", []) if s.get("codec_type") == "video"), None)
    require(stream, "format")
    w, h = stream["width"], stream["height"]
    require(0 < w <= 18000 and 0 < h <= 18000 and w * h <= MAX_PIXELS, "oversize")
    photo = fmt in ("jpeg_pipe", "png_pipe", "webp_pipe") or (
        fmt == "mov" and prefix[8:12] in (b"avif", b"heic", b"mif1")
    )
    if not photo:
        duration = float(obj.get("format", {}).get("duration") or stream.get("duration") or 0)
        require(0 < duration <= 900, "duration")
    return ("photo" if photo else "video"), args


def compress(path, base):
    kind, args = inspect(path)
    out = base / ("thumb.jpg" if kind == "photo" else "clip.mp4")

    # The min bounds avoid enlarging small uploads. Transpose metadata is
    # applied by ffmpeg before the aspect-preserving fit.
    def scale(w, h):
        return (
            "scale=w='min(iw,"
            + str(w)
            + ")':h='min(ih,"
            + str(h)
            + ")':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1"
        )

    if kind == "photo":
        options = [
            "-map",
            "0:v:0",
            "-frames:v",
            "1",
            "-vf",
            scale(1280, 1280),
            "-q:v",
            "4",
            "-pix_fmt",
            "yuvj420p",
            "-an",
            "-c:v",
            "mjpeg",
        ]
    else:
        fit = "scale=w='min(iw,if(gt(iw,ih),854,480))':h='min(ih,if(gt(iw,ih),480,854))':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1"
        options = [
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-vf",
            fit,
            "-fpsmax",
            "30",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "26",
            "-maxrate",
            "540k",
            "-bufsize",
            "1080k",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-b:a",
            "64k",
            "-movflags",
            "+faststart",
        ]
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-n",
            "-threads",
            "2",
            "-filter_threads",
            "1",
            *args,
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-sn",
            "-dn",
            *options,
            "-threads",
            "2",
            str(out),
        ],
        check=True,
        env={"PATH": "/usr/bin:/bin"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=210,
    )
    size = out.stat().st_size
    require(24 < size <= (8_000_000 if kind == "photo" else 80_000_000), "oversize")
    digest = hashlib.sha256()
    md = hashlib.md5()
    with out.open("rb") as f:
        for buf in iter(lambda: f.read(131072), b""):
            digest.update(buf)
            md.update(buf)
    return out, {
        "kind": kind,
        "bytes": size,
        "digest": digest.hexdigest(),
        "md5": md.hexdigest(),
    }


def signed_destination(url, attrs, key, bucket):
    require(re.fullmatch("[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket))
    p = https(url)
    require(re.fullmatch(r"[a-f0-9]{32}\.r2\.cloudflarestorage\.com", p.hostname))
    require(re.fullmatch("[a-f0-9]{64}", key))
    ext = ".jpg" if attrs["kind"] == "photo" else ".mp4"
    require(p.path == "/" + bucket + "/v1/" + key + "/" + attrs["digest"] + ext)
    q = parse_qs(p.query)
    require(
        q.get("X-Amz-SignedHeaders")
        == ["content-length;content-md5;content-type;host;if-none-match"]
    )
    require(q.get("X-Amz-Expires") == ["600"] and q.get("X-Amz-Algorithm") == ["AWS4-HMAC-SHA256"])
    require(re.fullmatch("[a-f0-9]{64}", q.get("X-Amz-Signature", [""])[0]))
    return p


def submit(location, path, attrs, key, bucket):
    require_hosted()
    p = signed_destination(location, attrs, key, bucket)
    require(path.stat().st_size == attrs["bytes"])
    with path.open("rb") as fp:
        require(hashlib.file_digest(fp, "sha256").hexdigest() == attrs["digest"])
    headers = {
        "Content-Length": str(attrs["bytes"]),
        "Content-Type": FORMATS[attrs["kind"]],
        "Content-MD5": base64.b64encode(bytes.fromhex(attrs["md5"])).decode("ascii"),
        "If-None-Match": "*",
    }
    conn = http.client.HTTPSConnection(p.hostname, timeout=75)
    try:
        with path.open("rb") as fp:
            conn.request("PUT", target(p), body=fp, headers=headers)
        return conn.getresponse().status
    finally:
        conn.close()
