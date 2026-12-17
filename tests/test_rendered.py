"""Exercise the result-page renderer without Internet access or user input."""

import os

import pytest

from collector.browser import RESULTS, Browser
from collector.model import url


@pytest.mark.skipif(os.getenv("RENDER_GENERATED") != "1", reason="hosted renderer check")
def test_rendered_results():
    # The host check runs before browser import or launch.
    client = Browser()
    from playwright.sync_api import sync_playwright

    requests = []
    with sync_playwright() as driver:
        chrome = driver.chromium.launch()
        try:
            ctx = chrome.new_context(offline=True, service_workers="block")
            ctx.on("request", lambda req: requests.append(req.resource_type))
            client.page = ctx.new_page()

            def mock_open(link, *, query):
                if "start=10" in link:
                    client.page.set_content('<div id="search">did not match any documents</div>')
                    return "ok", client.page.evaluate(RESULTS)
                client.page.set_content(f'''<div id="search">
                 <div id="tads"><a href="{url("ad")}"><h3>Threads</h3></a></div>
                 <a href="{url("item.a")}"><h3>Example</h3></a>
                 <a href="{url("hidden")}" style="display:none"><h3>Threads</h3></a>
                 <a href="https://www.google.com/url?q={url("item_b", "SKU")}">Threads<h3>Example</h3></a>
                 <a href="https://www.google.com/url?x=0">Threads · item_c<h3>Example</h3></a>
                 <a href="https://www.google.com/url?x=1">Threads<h3>Example (@item_d)</h3></a>
                 <a href="https://www.google.com/url?x=2">Threads<h3>Example</h3></a>
                 <div><a href="https://www.google.com/search?q=word#1"><h3>Example (@item_f)</h3></a><div>Threads</div></div>
                 <div class="MjjYud"><a href="https://www.google.com/search?q=word#2"><h3>Example</h3></a><div>Threads · item_g</div></div>
                 <div><a href="https://www.google.com/search?q=word#3">Unrelated<h3>Example (@ignored)</h3></a></div>
                 <div><a data-url="{url("item_h")}" href="https://www.google.com/search?q=word#4">Threads<h3>Example</h3></a></div>
                 <a href="https://example.invalid">Threads · decoy<h3>Other</h3></a>
                 <div class="MjjYud">Threads · unrelated<a href="https://www.google.com/url?x=3">Threads<h3>Example (@other)</h3></a></div>
                 <div class="tF2Cxc">Threads · item_e<a href="https://www.google.com/url?x=4"><h3>Example</h3></a></div>
                </div><a id="pnnext" href="https://www.google.com/search?q=word+site%3Athreads.com&amp;start=10">Next</a>''')
                return "ok", client.page.evaluate(RESULTS)

            client._listing = mock_open
            first = client.search("word", 1)
            assert first.owners == [
                "item.a",
                "item_b",
                "item_c",
                "item_d",
                "item_f",
                "item_g",
                "item_h",
                "item_e",
            ]
            assert first.unresolved == 2 and first.more
            assert client.search("word", 2).state == "empty"
            assert client.search("word", 2).state == "repeat"
            assert client.search("word", 1).state == "repeat"
            assert not requests
        finally:
            chrome.close()


@pytest.mark.skipif(os.getenv("RENDER_GENERATED") != "1", reason="hosted renderer check")
def test_isolated_reader():
    from collector.listing import invoke

    query = "word site:threads.com"
    link = "https://www.google.com/search?q=word+site%3Athreads.com&hl=ko"
    for status, html, state in [
        (200, f'<div id="search"><a href="{url("item.a")}"><h3>Item</h3></a></div>', "ok"),
        (429, "unavailable", "rate_limited"),
        (200, '<form id="captcha-form">check</form>', "challenge"),
    ]:
        out = invoke(link, query, fixture={"html": html, "status": status})
        assert out["state"] == state, str(out)
        assert out["version"] == "0.4.9"
        assert out["http"] == status
        assert out["documents"] == 1
        if state == "ok":
            assert out["doc"]["rows"] == [dict(user="item.a", href=url("item.a"))]
        else:
            assert "doc" not in out
