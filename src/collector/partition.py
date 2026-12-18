"""Fix each input's slot before starting the bounded worker pool."""

from __future__ import annotations

import hmac
import http.client
import ipaddress
import json
import os
import subprocess
import time
from collections import Counter

from .direct import Reader, expand_groups, process
from .model import target


def split_keys(groups, n, i):
    if type(n) is not int or not 1 <= n <= 20 or type(i) is not int or not 0 <= i < n:
        raise ValueError("partition")
    keys = expand_groups(groups, workers=n)
    if not n <= len(keys):
        raise ValueError("empty partition")
    # Validation of the full list rejects duplicate keys, including cross-owner duplicates.
    result = {}
    for key in keys[i::n]:
        user, code = target(key)
        result.setdefault(user, []).append(code)
    return result


def distribute(groups, width):
    """One validated, independently addressed work list per participant."""
    if type(width) is not int or not 2 <= width <= 20:
        raise ValueError("width")
    keys = expand_groups(groups, workers=width)
    if len(keys) < width:
        raise ValueError("empty partition")
    result = [{} for _ in range(width)]
    for pos, key in enumerate(keys):
        user, code = target(key)
        result[pos % width].setdefault(user, []).append(code)
    return result


def packed(groups, width):
    from hashlib import sha256

    buckets = distribute(groups, width)
    parts = [json.dumps(p, separators=(",", ":")).encode() for p in buckets]
    if any(len(p) >= 46500 for p in parts):
        raise ValueError("reduce batch size")
    return [sha256(p).hexdigest() for p in parts], parts


def unpack(index, width, fingerprints, raw):
    from hashlib import sha256

    if (
        type(width) is not int
        or not 2 <= width <= 20
        or type(index) is not int
        or not 0 <= index < width
        or not isinstance(fingerprints, list)
        or len(fingerprints) != width
        or len(set(fingerprints)) != width
        or not 0 < len(raw) < 46500
        or not hmac.compare_digest(sha256(raw).hexdigest(), fingerprints[index])
    ):
        raise ValueError("unexpected input")
    groups = json.loads(raw)
    if len(expand_groups(groups)) > 2400:
        raise ValueError("unexpected size")
    return groups


def signalled():
    path = (
        "repos/"
        + os.environ["GITHUB_REPOSITORY"]
        + "/actions/runs/"
        + os.environ["GITHUB_RUN_ID"]
        + "/artifacts?per_page=50"
    )
    raw = subprocess.check_output(["gh", "api", path], stderr=subprocess.DEVNULL, timeout=12)
    return any(r["name"].startswith("halt-") for r in json.loads(raw)["artifacts"])


class Cooperative(Reader):
    def _admit(self):
        if not self.halt and self.calls and self.calls % 25 == 0:
            for delay in (0, 2, 6):
                if delay:
                    self.sleep(delay)
                try:
                    if signalled():
                        self.halt = "peer_stop"
                    break
                except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                    continue
            else:
                self.halt = "signal_error"
        return super()._admit()


def marker(raw, salt):
    value = ipaddress.ip_address(raw.strip().decode("ascii"))
    if not value.is_global:
        raise ValueError("not an external address")
    return hmac.digest(bytes.fromhex(salt), value.packed, "sha256").hex()


def network_marker(salt):
    from .browser import require_hosted

    require_hosted()
    conn = http.client.HTTPSConnection("api.ipify.org", timeout=5)
    try:
        conn.request("GET", "/", headers={"Accept": "text/plain"})
        response = conn.getresponse()
        if response.status == 200:
            return marker(response.read(64), salt)
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return None


def shard(config, save, index, count, reader=None):
    if (
        config.get("width") != count
        or config.get("parallel") != 1
        or config.get("spread") is not True
    ):
        raise ValueError("unapproved pool")
    raw = os.environ.pop("SLOT_INPUT", "").encode()
    if "fingerprints" in config:
        if "groups" in config:
            raise ValueError("ambiguous input")
        groups = unpack(index, count, config["fingerprints"], raw)
    else:
        groups = split_keys(config["groups"], count, index)
    network = None
    if reader is None:
        from .browser import require_hosted

        require_hosted()
        network = network_marker(config["public"])
        time.sleep(index / count)
        reader = Cooperative()

    def emit(r):
        save(dict(r, width=count, index=index, network=network))

    process(dict(config, groups=groups), emit, reader)
    return reader.halt


def combine(groups, parts):
    n = len(parts)
    expected = expand_groups(groups, workers=n)
    if not parts or n > 20:
        raise ValueError("workers")
    ordered = sorted(parts, key=lambda a: a["index"])
    first = ordered[0]
    counts = Counter()
    http = Counter()
    volume = Counter()
    reasons = Counter()
    data = {}
    attempts = 0
    duration = 0
    stops = []
    located = [r["network"] for r in ordered if r.get("network")]
    for i, p in enumerate(ordered):
        keys = expected[i::n]
        d = p["data"]
        rows = d["readings"]
        if (
            p.get("width") != n
            or p["index"] != i
            or not p["completed"]
            or p["version"] != first["version"]
            or p["run"] != first["run"]
            or p["mode"] != "batch"
            or d.get("spread") is not True
            or [r["url"] for r in rows] != keys
            or p["requests"] != sum(r["status"] != "not_attempted" for r in rows)
            or p["responses"] != sum(d["http"].values())
            or d["metrics"]["duplicates"]
            or d["metrics"]["retries"]
            or d["metrics"]["requests"] != p["requests"]
            or Counter(r["status"] for r in rows) != d["status"]
        ):
            raise ValueError("inconsistent partition")
        for r in rows:
            data[r["url"]] = r
        attempts += p["requests"]
        duration = max(duration, p["elapsed"])
        counts.update(d["status"])
        http.update(d["http"])
        volume.update(d["volume"])
        reasons.update(d["issues"])
        if p["halt"]:
            stops.append(p["halt"])
    if len(data) != len(expected):
        raise ValueError("incomplete coverage")
    stop = next(
        (s for s in stops if s not in ("reader_error", "peer_stop")), next(iter(stops), None)
    )
    summary = dict(
        requests=attempts,
        ok=counts["ok"],
        total=len(expected),
        duplicates=0,
        retries=0,
        distinct=len(expected),
        cached=0,
        stop=stop,
    )
    return dict(
        mode="batch",
        run=first["run"],
        version=first["version"],
        completed=True,
        width=n,
        elapsed=duration,
        network=dict(
            checked=len(located), distinct=len(set(located)), unavailable=n - len(located)
        ),
        requests=attempts,
        responses=sum(http.values()),
        halt=stop,
        data=dict(
            readings=[data[x] for x in expected],
            status=dict(counts),
            spread=True,
            metrics=summary,
            http=dict(http),
            volume=dict(volume),
            issues=dict(reasons),
        ),
    )
