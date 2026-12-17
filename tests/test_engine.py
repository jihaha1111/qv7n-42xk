import json

import pytest

from collector import sample
from collector.batch import collect, journal, split, unique
from collector.model import handle, parse_number, target, url
from collector.parse import metrics, profile
from collector.sample import OWNER, doc, mock, post

a, b, c = [url(OWNER, f"S{i:05}") for i in range(3)]


def test_targets():
    assert handle("@A.b_2") == "a.b_2"
    assert unique([a, a + "?foo=bar", a.replace(".com", ".net")]) == [a]
    assert target(a.replace("@", "%40")) == (OWNER, "S00000")
    with pytest.raises(ValueError):
        unique([a, url("different", "S00000")])


@pytest.mark.parametrize(
    "bad",
    [
        "http://www.threads.com/@x",
        "https://www.threads.com@foo/@x",
        "https://threads.com.evil/@x",
        "https://threads.net/@../post/aaa",
        "https://threads.net/@user%2Fpost%2Fabc",
        "https://threads.com/@user/post/aa",
        "https://threads.com/@x/? a",
    ],
)
def test_untrusted(bad):
    with pytest.raises(ValueError):
        target(bad)


@pytest.mark.parametrize(
    "label,want",
    [
        ("1.5K views", 1500),
        ("조회수 1.2만", 12000),
        ("0 views", 0),
        ("2,501 views", 2501),
        ("3천 조회", 3000),
    ],
)
def test_numeric(label, want):
    assert metrics(label, OWNER, "S00000")["views"] == want


def test_missing():
    assert parse_number("9,88") is None
    assert metrics("10 likes", OWNER, "S00000")["status"] == "missing"
    assert metrics("1 view 2 views", OWNER, "S00000")["status"] == "ambiguous"
    assert metrics(doc([dict(post(1), view_count=44)]), OWNER, "S00000")["status"] == "missing"
    assert metrics(doc(dict(post(0), view_count=0)) + "2K views", OWNER, "S00000")["views"] == 0
    assert metrics(doc(dict(post(0), play_count=43)), OWNER, "S00000")["status"] == "missing"
    assert (
        metrics(f'<link rel="canonical" href="{a}">2 views', OWNER, "S00001")["status"]
        == "mismatch"
    )


def test_profile():
    p = profile(
        doc([post(1, True), post(0), post(0), dict(post(4), user={"username": "xyz"})]),
        OWNER,
        [a, c],
    )
    assert [r["kind"] for r in p["posts"]] == ["self_reply", "original", "unknown"]
    assert p["followers"] == 12
    assert p["posts"][0]["replies"] == 0
    assert "reshares" not in p["posts"][0]
    assert "shares" not in p["posts"][0]


def test_journal(tmp_path):
    path = tmp_path / "cache"
    with journal(path) as db:
        first = collect([a, b, a], mock, db, clock=lambda: 100)
        assert first.calls == 2 and first.total == 3
        with pytest.raises(BlockingIOError):
            with journal(path):
                pass
    with journal(path) as db:
        again = collect([c, b, a], mock, db, clock=lambda: 150)
        assert again.calls == 1 and again.cached == 2
        assert again.rows[2]["measured"] == 100
        assert collect([b], mock, db, clock=lambda: 1900).calls == 1
        assert collect([b], mock, db, clock=lambda: 1900, ttl=0).calls == 1


def test_retry(tmp_path):
    calls = []

    def once(k):
        calls.append(k)
        if k == a and calls.count(k) == 1:
            raise TimeoutError
        return mock(k)

    with journal(tmp_path / "db") as db:
        r = collect([a, b], once, db, retry=1)
        assert r.retries == 1 and calls == [a, b, a] and r.summary()["ok"] == 2
        r = collect([a, b, c], lambda k: {"status": "blocked"}, db, ttl=0, retry=1)
        assert r.calls == 1 and r.stop == "blocked" and r.rows[-1]["status"] == "not_attempted"


def test_resume(tmp_path):
    def crash(k):
        if k == b:
            raise RuntimeError
        return mock(k)

    with pytest.raises(RuntimeError), journal(tmp_path / "db") as db:
        collect([a, b, c], crash, db)
    with journal(tmp_path / "db") as db:
        assert collect([a, b, c], mock, db).calls == 2


@pytest.mark.parametrize("n", [1, 2, 4, 8, 10, 20])
def test_partition(n):
    r = sample.benchmark(n, unit_ms=0)
    assert sorted(r["ids"]) == list(range(240))
    assert r["cold"] == 240 and r["delta"] == 1 and r["warm"] == 0
    jobs = [url(OWNER, f"S{i:05}") for i in range(240)]
    buckets = split(jobs, n, sample.cost)
    assert (
        max(sum(map(sample.cost, g)) for g in buckets)
        - min(sum(map(sample.cost, g)) for g in buckets)
        <= 9
    )


def test_compat():
    data = sample.example()
    assert len(data["batches"]) == 3 and len(data["batches"][1]["rows"]) == 3
    assert data["batches"][2]["rows"][0]["views"] == 0
    assert len(data["csv"].splitlines()) == 4
    assert "Fixture 1" not in json.dumps(data)


def test_navigation_metadata_and_caption_safety():
    body = doc([post(0)])
    first = f'<meta name="description" content="2 replies. 1.5K views."><link rel="canonical" href="{a}">'
    r = metrics(body, OWNER, "S00000", "empty", initial=first)
    assert (r["views"], r["approx"], r["basis"]) == (1500, True, "description")
    assert (
        metrics(body, OWNER, "S00000", "", initial='<button aria-label="조회 341회"></button>')[
            "views"
        ]
        == 341
    )
    assert (
        metrics(body, OWNER, "S00000", "", initial=f'<link rel="canonical" href="{b}">1 view')[
            "status"
        ]
        == "mismatch"
    )
    assert (
        metrics(
            doc(dict(post(0), caption={"text": "my 222 views"})), OWNER, "S00000", "my 222 views"
        )["status"]
        == "missing"
    )
    assert metrics("", OWNER, "S00000", "555 views", initial="")["status"] == "unverified"
    assert (
        metrics(doc(dict(post(0), user={"username": "another"})), OWNER, "S00000", "22 views")[
            "status"
        ]
        == "mismatch"
    )


def test_write_limits_and_multibyte():
    from collector.export import sample_batches

    def pack(n, size):
        p = dict(
            user=OWNER,
            posts=[
                dict(kind="original", user=OWNER, code=f"X{i:06d}", text="글" * size)
                for i in range(n)
            ],
        )
        return [len(b["rows"]) for b in sample_batches(p, [], 100)[1:]]

    assert pack(325, 2) == [320, 5]
    assert pack(7, 4600) == [6, 1]
    with pytest.raises(ValueError):
        pack(1, 30000)


def test_checkpoint_policy(tmp_path):
    with journal(tmp_path / "sample") as db:
        for n in [True, 0, -1, 1.5]:
            with pytest.raises(ValueError, match="checkpoint"):
                collect([], mock, db, checkpoint_every=n)
        snapshots = []
        collect(
            [url(OWNER, "S00001"), url(OWNER, "S00002")],
            mock,
            db,
            on_row=lambda rows: snapshots.append(len(rows)),
        )
        assert snapshots == [1, 2]
