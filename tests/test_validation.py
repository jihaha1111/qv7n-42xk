import json
from urllib.parse import quote_plus

import pytest

from collector.browser import Browser, follower, next_result, status_of
from collector.discovery import Page, destination, evidence, explore, ranked_terms, token
from collector.envelope import publish
from collector.model import url
from collector.run import check
from collector.sample import OWNER, fixture, mock


def spec():
    salt = "01" * 32
    return dict(
        salt=salt,
        existing=[token(salt, "already")],
        queries=["alpha", "beta"],
        rules={
            "strong": ["physics"],
            "related": ["star"],
            "technical": ["space", "atom"],
            "aliases": ["planet"],
            "negative": ["farming"],
            "expand": ["moon"],
        },
        min_support=1,
        pages=8,
        profiles=8,
    )


def test_no_browser_locally(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(PermissionError):
        Browser()


@pytest.mark.parametrize(
    "http,text,state",
    [
        (200, "unusual traffic", "challenge"),
        (429, "", "rate_limited"),
        (403, "", "blocked"),
        (200, "log in to continue", "login"),
        (200, "로그인 또는 가입", "ok"),
        (200, "this profile is private", "private"),
    ],
)
def test_stops(http, text, state):
    assert status_of(url(OWNER), http, text, False) == state


def test_destinations():
    g = "https://www.google.com/"
    assert destination(g + "url?q=" + quote_plus(url("aa.bb", "Code"))) == "aa.bb"
    assert destination(g + "url?url=" + quote_plus(url("a_b"))) == "a_b"
    assert destination("https://threads.com.fake/@x") is None
    assert destination(url(OWNER)) == OWNER
    assert next_result(g + "search?q=abc&start=10", "abc")
    assert not next_result(g + "search?q=bca", "abc")
    assert not next_result("https://example.invalid/search?q=abc", "abc")
    assert follower("팔로워 1,234명") == dict(followers=1234, approx=False)


def test_evidence():
    rules = spec()["rules"]
    assert evidence({"user": "planet"}, rules)[0] == "review"
    assert evidence({"bio": "Farming"}, rules)[0] == "unrelated"
    assert evidence({"name": "Physics"}, rules)[0] == "confirmed"
    assert evidence({"name": "Physics", "status": "login"}, rules)[0] == "review"
    assert evidence({"posts": [{"text": "physics", "kind": "reply"}] * 2}, rules)[0] == "review"
    assert (
        evidence({"posts": [{"text": "space atom", "kind": "original"}] * 2}, rules)[0]
        == "confirmed"
    )


def test_explore():
    calls = []

    def load(u):
        calls.append(u)
        return {"user": u, "bio": "physics moon" if u == "new" else "hello"}

    data = {
        ("alpha", 1): Page(["Already", "new", "NEW"], True),
        ("alpha", 2): Page(["new", "other"]),
        ("beta", 1): Page(["new", "@already", "u2"]),
        ("moon", 1): Page(["new"]),
    }
    out = explore(spec(), lambda q, n: data[q, n], load)
    assert out["unique"] == 4 and out["existing"] == 1 and len(calls) == 3
    assert out["candidates"]["new"]["first"] == 0 and out["counts"] == {"confirmed": 1, "review": 2}
    assert len(out["pages"]) == 4 and sum(x["confirmed"] for x in out["pages"]) == 1
    assert out["stop"] == "finished"


def test_gate():
    calls = []

    def search(q, n):
        calls.append(q)
        return Page(state="challenge")

    out = explore(spec(), search, None)
    assert out["stop"] == "challenge" and len(calls) == 1


def test_profile_stop():
    out = explore(spec(), lambda *a: Page(["x", "y"]), lambda u: {"user": u, "status": "blocked"})
    assert out["stop"] == "blocked" and out["unique"] == 2 and out["waiting"] == ["y"]


def test_id_preserves_punctuation():
    assert token("00", "A.b") != token("00", "A_b")
    assert token("00", "A.b") == token("00", "@a.B")


def test_terms():
    rows = [(f"alpha_{i}", 1) for i in range(4)] + [(f"bravo_{i}", 0) for i in range(4)]
    assert ranked_terms(rows + [rows[0]], 1)[0]["word"] == "alpha"
    assert ranked_terms(rows + [rows[0]], 1)[0]["positive"] == 4


def test_envelope(tmp_path):
    nacl = pytest.importorskip("nacl.public")
    from nacl.exceptions import CryptoError

    key = nacl.PrivateKey.generate()
    f = tmp_path / "data.bin"
    r = {"data": "private fixture"}
    publish(r, key.public_key.encode().hex(), f)
    assert b"private fixture" not in f.read_bytes()
    assert json.loads(nacl.SealedBox(key).decrypt(f.read_bytes())) == r
    with pytest.raises(CryptoError):
        nacl.SealedBox(nacl.PrivateKey.generate()).decrypt(f.read_bytes())


class Demo:
    def load(self, owner):
        return dict(fixture(), status="ok")

    def read(self, link):
        return mock(link)


def test_end_to_end():
    result = check({"owner": OWNER}, Demo(), "verify")
    assert result["metrics"]["ok"] == 3 and result["recheck_calls"] == 0
    assert result["likes"]["equal"] == 3
    assert "Fixture 0" not in json.dumps(result)
    assert check({"owner": OWNER}, Demo(), "profile")["profile"]["posts"] == 6
    assert check({"urls": [url(OWNER, "S00001")]}, Demo(), "views")["metrics"]["ok"] == 1


def test_private_reuse():
    x = check({"owner": OWNER, "measure": 1}, Demo(), "profile")
    assert "text" not in x["snapshot"]["posts"][0]
    assert len(x["snapshot"]["posts"]) == 6
    assert "Fixture" not in json.dumps(x)
    old = [dict(x["readings"][0], secret="leave out")]
    urls = [old[0]["url"], url(OWNER, "S00002")]
    y = check({"previous": old, "urls": urls}, Demo(), "views")
    assert y["metrics"]["requests"] == 1 and y["metrics"]["cached"] == 1
    assert y["readings"][0]["measured"] == old[0]["measured"] and "secret" not in y["readings"][0]
    for change in ({"measured": 0}, {"measured": 1e14}, {"status": "missing"}):
        out = check({"previous": [dict(old[0], **change)], "urls": urls}, Demo(), "views")
        assert out["metrics"]["cached"] == 0
    with pytest.raises(ValueError):
        check({"previous": [dict(old[0], url=urls[1])], "urls": urls}, Demo(), "views")


def test_provided_and_pending():
    cfg = dict(
        spec(),
        provided={"alpha": ["new", "NEW", "existing", "already", "other"], "beta": ["unseen"]},
        profiles=1,
    )
    cfg["processed"] = [token(cfg["salt"], "existing")]
    data = explore(cfg, None, lambda name: dict(user=name, bio="physics moon"))
    assert data["source"] == "provided" and data["stop"] == "profile_budget"
    assert data["pending_queries"] == 1 and data["waiting"] == ["other"]
    assert data["unique"] == 3 and data["existing"] == 1
    assert data["counts"] == {"confirmed": 1} and data["pages"][0]["duplicates"] == 2


def test_expansion_requires_independent_evidence():
    cfg = dict(spec(), min_support=2)
    called = []

    def query(q, n):
        called.append(q)
        return Page([q, q])

    explore(cfg, query, lambda n: dict(user=n, name="physics moon"))
    assert called == ["alpha", "beta", "moon"]
    called.clear()
    explore(dict(cfg, queries=["alpha"]), query, lambda n: dict(user=n, name="physics moon"))
    assert called == ["alpha"]


def test_ambiguous_identity():
    rules = dict(spec()["rules"], ignore=["metaphysics"], ambiguous=["not physics"])
    assert evidence({"name": "metaphysics"}, rules)[0] == "review"
    assert evidence({"name": "not physics"}, rules)[0] == "review"
    data = explore(spec(), lambda *a: Page(["x", "y", "z"]), lambda n: dict(user=n, status="login"))
    assert data["stop"] == "login" and data["waiting"] == ["y", "z"]
    assert data["unique"] == 3 and len(data["candidates"]) == 1


def test_bounded_progress():
    saved = []
    check({"urls": [url(OWNER, "S00000"), url(OWNER, "S00001")]}, Demo(), "views", saved.append)
    assert [len(v["readings"]) for v in saved] == [0, 1, 2]
    assert "Fixture" not in json.dumps(saved)
    assert explore(spec(), lambda *a: Page(state="time_budget"), None)["stop"] == "time_budget"


def test_measurement_state():
    limited = explore(spec(), lambda *args: Page(state="rate_limited"), None)
    assert limited["coverage"] == "unmeasured" and limited["readable"] == 0
    empty = explore(spec(), lambda *args: Page(state="empty"), None)
    assert empty["coverage"] == "observed" and empty["readable"] == 2
    partial = explore(spec(), lambda *args: Page(["x"], unresolved=1), lambda n: dict(user=n))
    assert partial["coverage"] == "partial"


def test_isolated_listing_is_not_local(monkeypatch):
    from collector.listing import invoke, read

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    for run in [invoke, read]:
        with pytest.raises(PermissionError):
            run("https://www.google.com/search?q=fixture", "fixture")


def test_prior_and_exact_plan():
    cfg = spec()
    cfg.update(expand=False, processed=[token(cfg["salt"], "old")])
    called = []

    def query(q, n):
        called.append(q)
        return Page(["new", "old", "@OLD", "already", "other"], False)

    out = explore(cfg, query, lambda name: dict(user=name, name="physics moon"))
    assert called == cfg["queries"]
    assert out["prior_matches"] == 1 and out["unique"] == 3 and out["existing"] == 1
    assert [v["prior_matches"] for v in out["pages"]] == [1, 0]
    assert out["counts"] == {"confirmed": 2}


def test_reader_failure_stops():
    calls = []

    def broken(q, n):
        calls.append((q, n))
        return Page(state="reader_error")

    out = explore(spec(), broken, None)
    assert len(calls) == 1 and out["coverage"] == "unmeasured"
