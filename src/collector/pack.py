"""Move only authorized, matching files, with independent confirmations."""

from __future__ import annotations

import base64
import concurrent.futures as cf
import gzip
import hmac
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections import Counter
from pathlib import Path

from . import secondary
from .browser import require_hosted
from .codec import MediaIssue, compress, inspect, read_public, require, submit
from .direct import read_once
from .discovery import GATES
from .envelope import publish
from .model import url
from .pause import PauseCheck
from .selection import plan, select


def decode_packet(packet, private, job):
    from nacl.bindings import crypto_aead_chacha20poly1305_ietf_decrypt, crypto_scalarmult

    buf = base64.b64decode(packet, validate=True)
    require(60 < len(buf) <= 240000)
    aad = ("v1/tickets/" + job).encode()
    shared = crypto_scalarmult(private, buf[:32])
    prk = hmac.digest(bytes.fromhex(job), shared, "sha256")
    key = hmac.digest(prk, aad + b"\x01", "sha256")
    compressed = crypto_aead_chacha20poly1305_ietf_decrypt(buf[44:], aad, buf[32:44], key)
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as f:
        item = json.loads(f.read(512000))
    require(
        item["job"] == job
        and re.fullmatch("[0-9a-f]{64}", item["scope"])
        and isinstance(item["files"], list)
        and len(item["files"]) <= 120
    )
    return item


def lookup(output, name, job, *, wide=False):
    """Only accept an artifact of our peer workflow, matching owner, commit and run."""
    require_hosted()
    require(re.fullmatch("reply-[a-f0-9]{32}", name) and name == "reply-" + job)
    prefix = "repos/" + os.environ["GITHUB_REPOSITORY"] + "/actions/"

    def fetch(path):
        return subprocess.check_output(
            ["gh", "api", prefix + path], timeout=25, stderr=subprocess.DEVNULL
        )

    # Several peers share one return channel. Give a slow peer time to
    # finish without re-running the initial stage or prolonging any grant.
    end = time.monotonic() + (2100 if wide else 1200)
    while time.monotonic() < end:
        try:
            arts = json.loads(fetch("artifacts?per_page=3&name=" + name))["artifacts"]
            for a in arts:
                if a["name"] != name or a["expired"] or a["size_in_bytes"] > 600000:
                    continue
                r = json.loads(fetch("runs/" + str(int(a["workflow_run"]["id"]))))
                if (
                    r["path"] != ".github/workflows/return.yml"
                    or r["head_sha"] != os.environ["GITHUB_SHA"]
                    or r["actor"]["login"] != os.environ["GITHUB_REPOSITORY_OWNER"]
                    or r["event"] != "workflow_dispatch"
                    or r["run_attempt"] != 1
                ):
                    continue
                buf = fetch("artifacts/" + str(int(a["id"])) + "/zip")
                with zipfile.ZipFile(io.BytesIO(buf)) as z:
                    require(
                        z.namelist() == ["answer.bin"]
                        and z.getinfo("answer.bin").file_size < 550000
                    )
                    reply = json.loads(z.read("answer.bin"))
                require(reply["job"] == job and isinstance(reply["packets"], list))
                output.write_text(json.dumps(reply))
                return
        except (OSError, subprocess.SubprocessError, zipfile.BadZipFile):
            pass
        time.sleep(min(9, max(0, end - time.monotonic())))
    raise TimeoutError


def prepare(cfg, root, job):
    from nacl.public import PrivateKey

    entries = plan(cfg["entries"])
    state = dict(job=job, run=os.environ["GITHUB_RUN_ID"], version=os.environ["GITHUB_SHA"])
    require(
        re.fullmatch("[a-f0-9]{32}", job)
        and cfg["commit"] == state["version"]
        and int(cfg["expires"]) >= time.time()
    )
    private = PrivateKey.generate()
    dest = root / "files"
    dest.mkdir()
    variant = cfg.get("variant", "single")
    require(variant in ("single", "both", "source"))
    secondary_dir = root / "secondary"
    if variant != "single":
        secondary_dir.mkdir()
    expected = cfg.get("expected", {})
    if variant == "source":
        require(len(expected) == sum(r[2] - r[3].bit_count() for r in entries))
    else:
        require(not expected)
    lock = threading.Lock()
    pace = threading.Lock()
    stop = threading.Event()
    report = dict(
        **state,
        recipient=bytes(private.public_key).hex(),
        items=[],
        input_sizes=[],
        inputs=[],
        rows=[],
        errors=Counter(),
        http=Counter(),
        observed=Counter(),
        halt=None,
    )
    guard = PauseCheck(cfg["group"]) if cfg.get("group") else None
    next_read = 0
    started = time.monotonic()

    def halt(reason):
        with lock:
            stop.set()
            report["halt"] = report["halt"] or reason

    def paused():
        if not stop.is_set() and guard:
            reason = guard.check()
            if reason:
                halt(reason)
        return stop.is_set()

    def read_one(row):
        nonlocal next_read
        user, code, n, mask = row
        result = dict(code=code, status="not_attempted", saved=0)
        with pace:
            if time.monotonic() - started > 2100 or shutil.disk_usage(root).free < 1500000000:
                halt("resource")
            if stop.wait(max(0, next_read - time.monotonic())):
                return result
            if paused():
                return result
            next_read = time.monotonic() + (max(1, cfg["width"] / 2.5) if guard else 0.65)
        try:
            status, loc, html = read_once(url(user, code))
            with lock:
                report["http"][str(status)] += 1
            reason, items = select(row, status, loc, html, largest=variant != "single")
            result["status"] = reason
            if reason in GATES or status in (401, 403, 429) or status >= 500:
                halt(reason)
            for slot, (kind, source, origin) in items.items():
                if paused():
                    break
                try:
                    with tempfile.TemporaryDirectory(dir=root) as tmp:
                        base = Path(tmp)
                        raw = base / "original"
                        if variant == "source":
                            require(expected.get(code + "/" + str(slot)) == origin, "changed")
                        read_public(source, raw)
                        input_size = raw.stat().st_size
                        if variant == "source":
                            require(inspect(raw)[0] == kind, "type")
                            attrs = {"kind": kind}
                        else:
                            result_file, attrs = compress(raw, base)
                            require(kind == attrs["kind"], "type")
                        if variant != "single":
                            original = secondary.descriptor(raw, kind)
                        with lock:
                            if variant != "source":
                                final = dest / attrs["digest"]
                                if not final.exists():
                                    result_file.replace(final)
                            if variant != "single":
                                local = secondary_dir / original["digest"]
                                if not local.exists():
                                    raw.replace(local)
                                report["inputs"].append(original)
                            report["items"].append(
                                dict(user=user, code=code, slot=slot, origin=origin, **attrs)
                            )
                            report["input_sizes"].append(input_size)
                        result["saved"] += 1
                except MediaIssue as exc:
                    why = str(exc)
                    if not re.fullmatch("[a-z0-9_]{1,26}", why):
                        why = "source"
                    if why in ("http_401", "http_403", "http_429", "denied") or why.startswith(
                        "http_5"
                    ):
                        halt(why)
                    with lock:
                        report["errors"][why] += 1
                except (
                    ValueError,
                    KeyError,
                    OSError,
                    http.client.HTTPException,
                    subprocess.SubprocessError,
                ):
                    with lock:
                        report["errors"]["encoding"] += 1
        except (ValueError, KeyError, MediaIssue, RecursionError, TypeError):
            result["status"] = "invalid"
        except (OSError, http.client.HTTPException):
            result["status"] = "network"
        return result

    with cf.ThreadPoolExecutor(max_workers=2) as executor:
        report["rows"] = list(executor.map(read_one, entries))
    if guard and report["halt"] in ("rate_limited", "http_429"):
        (root / "hold").write_text("1")
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            print("notice=" + guard.name, file=out)
    report["observed"].update(x["status"] for x in report["rows"])
    report["elapsed"] = round(time.monotonic() - started, 2)
    publish(report, cfg["public"], root / "request.bin")
    (root / "private").write_bytes(bytes(private))
    # Kept on this runner's temporary disk only, never included in artifacts.
    (root / "state").write_text(
        json.dumps(
            dict(
                public=cfg["public"],
                wide=cfg.get("wide") is True,
                **state,
                items=report["items"],
                bucket=cfg["bucket"],
                variant=variant,
                inputs=report["inputs"],
            )
        )
    )
    return bool(report["items"])


def send(root):
    state = json.loads((root / "state").read_text())
    answer = json.loads((root / "answer.bin").read_text())
    key = (root / "private").read_bytes()
    job = state["job"]
    require(
        answer["job"] == job
        and state["version"] == os.environ["GITHUB_SHA"]
        and state["run"] == os.environ["GITHUB_RUN_ID"]
    )
    variant = state.get("variant", "single")
    grants = None
    if variant != "single":
        require(len(state["inputs"]) == len(state["items"]))
        grants = secondary.read_grant(answer["packets"].pop(), key, job, state["inputs"])
    files = {x["digest"]: x for x in state["items"]} if variant != "source" else {}
    if variant == "source":
        require(not answer["packets"])
    tickets = {}
    scope = None
    for packet in answer["packets"]:
        data = decode_packet(packet, key, job)
        require(scope in (None, data["scope"]))
        scope = data["scope"]
        for digest, source in data["files"]:
            require(digest in files)
            tickets[digest] = source

    def deliver(d):
        try:
            code = submit(tickets[d], root / "files" / d, files[d], scope, state["bucket"])
        except (ValueError, MediaIssue, OSError, http.client.HTTPException):
            code = 0
        return [d, code]

    with cf.ThreadPoolExecutor(max_workers=5) as executor:
        receipt = list(executor.map(deliver, tickets))
    result = dict(job=job, run=state["run"], version=state["version"], receipts=receipt)
    if grants is not None:
        result["secondary"] = secondary.apply(grants, state["inputs"], root / "secondary")
    publish(result, state["public"], root / "receipt.bin")


def main(command):
    require_hosted()
    os.umask(0o077)
    root = Path(os.environ["RUNNER_TEMP"]) / "transfer"
    if command == "first":
        root.mkdir(mode=0o700)
        cfg = json.loads(os.environ.pop("REQUEST"))
        pending = prepare(cfg, root, cfg["job"])
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            print("pending=" + str(int(pending)), file=out)
    elif command == "wait":
        state = json.loads((root / "state").read_text())
        job = state["job"]
        lookup(root / "answer.bin", "reply-" + job, job, wide=state.get("wide") is True)
    elif command == "send":
        send(root)
    else:
        raise ValueError()


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:
        # Never stringify upstream errors, URLs, object keys, or environment values.
        print("Stopped", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
