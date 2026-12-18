import copy

import pytest

from collector.direct import Reader, expand_groups
from collector.model import target
from collector.partition import Cooperative, combine, shard, split_keys
from collector.sample import doc


@pytest.mark.parametrize("width", [1, 4, 8, 10, 16, 18, 19, 20])
def test_units_disjoint_and_complete(width):
    groups = {
        "demo01": [f"p{i}" for i in range(100, 1241)],
        "demo02": [f"q{i}" for i in range(101, 1459)],
    }
    keys = expand_groups(groups)
    assert len(keys) == 2499
    for i in range(width):
        assert expand_groups(split_keys(groups, width, i)) == keys[i::width]
    with pytest.raises(ValueError):
        split_keys({"demo01": ["123"], "demo02": ["123"]}, 2, 0)
    with pytest.raises(ValueError):
        split_keys(groups, 21, 1)
    with pytest.raises(ValueError):
        split_keys(groups, width, width)


def fake(key):
    user, code = target(key)
    return 200, key, doc(dict(user={"username": user}, code=code, public_view_count=int(code[1:])))


def test_integrity_and_stops(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "101")
    monkeypatch.setenv("GITHUB_SHA", "demo")
    groups = {
        "demo01": [f"p{i}" for i in range(100, 211)],
        "demo02": [f"q{i}" for i in range(101, 150)],
    }
    cfg = dict(groups=groups, width=20, parallel=1, spread=True)
    bundles = []
    for i in range(20):
        results = []
        shard(cfg, results.append, i, 20, Reader(fake, interval=0))
        bundles.append(results[-1])
    r = combine(groups, bundles[::-1])
    assert [x["url"] for x in r["data"]["readings"]] == expand_groups(groups)
    assert r["data"]["status"] == {"ok": 160}
    assert not r["halt"] and r["requests"] == 160
    for k in ["index", "run", "version", "width", "requests", "completed"]:
        bad = copy.deepcopy(bundles)
        bad[2][k] = 0
        with pytest.raises(ValueError):
            combine(groups, bad)
    with pytest.raises(ValueError):
        combine(groups, bundles[:-1])
    calls = []

    def blocked(key):
        calls.append(key)
        return 429, key, ""

    results = []
    assert shard(cfg, results.append, 3, 20, Reader(blocked, interval=0)) == "rate_limited"
    assert len(calls) == 1
    bundles[3] = results[-1]
    stopped = combine(groups, bundles)
    assert stopped["halt"] == "rate_limited" and stopped["requests"] == 153
    assert stopped["data"]["status"]["not_attempted"] == 7


def test_peer_stops(monkeypatch):
    monkeypatch.setattr("collector.partition.signalled", lambda: True)
    reader = Cooperative(fake, interval=0)
    reader.calls = 25
    assert not reader._admit() and reader.halt == "peer_stop" and reader.calls == 25


def test_network_marker_is_scoped_to_this_run_and_never_a_literal():
    from collector.partition import marker

    sample = b"1.1.1.1"
    m = marker(sample, "ab" * 32)
    assert len(m) == 64 and "." not in m
    assert m == marker(sample + b"\n", "ab" * 32) and m != marker(sample, "ba" * 32)
    for invalid in (b"", b"127.0.0.1", b"invalid", b"192.168.1.2"):
        with pytest.raises(ValueError):
            marker(invalid, "ab" * 32)


def test_control_read_recovers_without_extra_work(monkeypatch):
    events = iter([OSError(), False])

    def probe():
        e = next(events)
        if isinstance(e, Exception):
            raise e
        return e

    waited = []
    monkeypatch.setattr("collector.partition.signalled", probe)
    reader = Cooperative(fake, interval=0, sleep=waited.append)
    reader.calls = 25
    assert reader._admit() and reader.calls == 26 and not reader.halt and waited == [2]

    def broken():
        raise OSError()

    monkeypatch.setattr("collector.partition.signalled", broken)
    reader.calls = 50
    assert not reader._admit() and reader.calls == 50 and reader.halt == "signal_error"
    assert waited == [2, 2, 6]


def test_large_manifests_are_scoped_and_independently_verified():
    from collector.partition import packed, unpack

    groups = {
        "demo1": [f"q{i:06}" for i in range(3911)],
        "demo2": [f"q{i:06}" for i in range(3911, 6451)],
    }
    with pytest.raises(ValueError):
        expand_groups(groups)
    hashes, parts = packed(groups, 8)
    keys = expand_groups(groups, workers=8)
    for i, raw in enumerate(parts):
        assert expand_groups(unpack(i, 8, hashes, raw)) == keys[i::8]
    with pytest.raises(ValueError):
        unpack(0, 8, hashes, parts[1])
    with pytest.raises(ValueError):
        unpack(0, 8, hashes, parts[0] + b" ")
    with pytest.raises(ValueError):
        packed({**groups, "demo3": ["q000000"]}, 8)
    with pytest.raises(ValueError):
        packed(groups, 2)


def test_large_selection_boundaries():
    from collector.partition import packed, unpack

    groups = {"demo1": [f"a{i:010}" for i in range(48000)]}
    hashes, parts = packed(groups, 20)
    assert len(hashes) == 20 and len(set(hashes)) == 20
    assert all(len(unpack(i, 20, hashes, r)["demo1"]) == 2400 for i, r in enumerate(parts))
    groups["demo1"].append("a1000000000")
    with pytest.raises(ValueError):
        packed(groups, 20)
