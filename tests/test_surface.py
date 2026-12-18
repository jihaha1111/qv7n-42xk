"""Generated inputs only. A listing match must be attributable and traceable."""

import json
import os

import pytest

from collector.browser import RESULTS, Browser, status_of
from collector.discovery import Page, explore, token
from collector.model import url
from collector.surface import PUBLIC_HEADER, result_hint

RULES = {
    "strong": ["physics"],
    "aliases": ["atom"],
    "negative": ["farming"],
    "ambiguous": ["no physics"],
}
NAME = "atom_example"
CARD = dict(
    user=NAME, href=url(NAME), title="Physics school (@atom_example)", excerpt="Confidential"
)


def spec(**kwargs):
    return dict(
        salt="ab" * 24,
        existing=[],
        queries=["science"],
        pages=1,
        profiles=8,
        rules=RULES,
        visible_cards=True,
        **kwargs,
    )


def grade(card=CARD, **options):
    cfg = spec(**options)
    owner = card["user"]
    hint = result_hint(card, owner)
    page = Page([owner], hints={owner: [hint] if hint else []})
    called = []

    def read(name):
        called.append(name)
        return dict(user=name, status="ok", name="Unrelated")

    result = explore(cfg, lambda *_: page, read)
    assert "Confidential" not in json.dumps(result)
    return result["candidates"][owner], called


@pytest.mark.parametrize(
    "change",
    [
        {"href": url(NAME, "CODE")},
        {"href": url("another")},
        {"href": "https://example.invalid"},
        {"href": "", "paired": False},
        {"title": "Physics"},
        {"title": "Physics (@another)"},
        {"post": True},
        {"title": "No physics (@atom_example)"},
        {"excerpt": "farming"},
        {"title": "Unclear (@atom_example)"},
    ],
)
def test_no_false_result_match(change):
    row, called = grade(dict(CARD, **change))
    assert called == [NAME] and row["label"] == "review"


def test_confirm_only_supported_cards():
    for row in (CARD, dict(CARD, href="", paired=True)):
        result, called = grade(row)
        assert not called and result["status"] == "listing" and result["label"] == "confirmed"
        assert set(result["basis"]) == {"id", "name"} and result["checked_at"] is None
    weak, called = grade(dict(CARD, title="Confidential (@atom_example)"), listings_only=True)
    assert not called and weak["status"] == "unverified" and weak["basis"] == []


def test_exclusions_and_gate():
    cfg = spec()
    cfg["existing"] = [token(cfg["salt"], "registered")]
    cfg["processed"] = [token(cfg["salt"], "visited")]
    page = Page(
        ["registered", "visited", NAME, NAME, "unknown", "next"],
        hints={NAME: [result_hint(CARD, NAME)]},
    )
    opened = []

    def load(name):
        opened.append(name)
        return dict(user=name, status="login", surface="dialog")

    report = explore(cfg, lambda *_: page, load)
    assert opened == ["unknown"] and report["existing"] == 1 and report["prior_matches"] == 1
    assert report["stop"] == "login" and report["waiting"] == ["next"]
    assert report["candidates"]["unknown"]["surface"] == "dialog"
    assert report["candidates"][NAME]["status"] == "listing"


def test_invitations_are_not_sign_in_pages():
    assert status_of(url(NAME), 200, "Join or log in", False) == "ok"
    assert status_of(url(NAME), 200, "Log in to continue", False) == "login"
    assert status_of("https://www.threads.com/login", 200, "", False) == "login"


@pytest.mark.skipif(os.getenv("RENDER_GENERATED") != "1", reason="hosted renderer check")
def test_visible_only():
    from playwright.sync_api import sync_playwright

    client = Browser()
    with sync_playwright() as pw:
        chrome = pw.chromium.launch()
        try:
            ctx = chrome.new_context(offline=True, service_workers="block")
            page = ctx.new_page()
            page.set_content(
                f'<div id="search"><div class="MjjYud">Threads · {NAME}<a href="{url(NAME)}"><h3>{CARD["title"]}</h3></a><div class="VwiC3b">Visible display</div></div></div>'
            )
            doc = page.evaluate(RESULTS)
            assert doc["rows"][0]["excerpt"] == "Visible display"
            client._listing = lambda *a, **kw: ("ok", doc)
            result = explore(
                spec(listings_only=True), client.search, lambda _: pytest.fail("unexpected load")
            )
            assert result["candidates"][NAME]["status"] == "listing"
            assert "Visible display" not in json.dumps(result)
            html = f"<main><h1>Physics</h1><span>{NAME}</span><p>Visible bio</p><p hidden>Secret</p><p>45 followers</p><article>Other</article></main><aside>Log in to continue</aside>"
            page.set_content(html)
            header = page.evaluate(PUBLIC_HEADER, NAME)
            assert header == dict(state="visible", name="Physics", bio="Visible bio")
            assert page.evaluate(PUBLIC_HEADER, "other")["state"] == "not_visible"
            for extra, reason in [
                ('<div role="dialog">Log in</div>', "dialog"),
                ('<div style="position:fixed;inset:0;background:black"></div>', "not_visible"),
            ]:
                page.set_content(html + extra)
                assert page.evaluate(PUBLIC_HEADER, NAME) == dict(state=reason)
        finally:
            chrome.close()
