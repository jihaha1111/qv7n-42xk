"""Exercise the result-page renderer without Internet access or user input."""

import os

import pytest

from collector.browser import Browser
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
                    return "ok"
                client.page.set_content(f'''<div id="search">
                 <div id="tads"><a href="{url("ad")}"><h3>Threads</h3></a></div>
                 <a href="{url("item.a")}"><h3>Example</h3></a>
                 <a href="{url("hidden")}" style="display:none"><h3>Threads</h3></a>
                 <a href="https://www.google.com/url?q={url("item_b", "SKU")}">Threads<h3>Example</h3></a>
                 <a href="https://www.google.com/url?x=0">Threads · item_c<h3>Example</h3></a>
                 <a href="https://www.google.com/url?x=1">Threads<h3>Example (@item_d)</h3></a>
                 <a href="https://www.google.com/url?x=2">Threads<h3>Example</h3></a>
                 <a href="https://example.invalid"><h3>Other</h3></a>
                </div><a id="pnnext" href="https://www.google.com/search?q=word+site%3Athreads.com&amp;start=10">Next</a>''')
                return "ok"

            client.open = mock_open
            first = client.search("word", 1)
            assert first.owners == ["item.a", "item_b", "item_c", "item_d"]
            assert first.unresolved == 1 and first.more
            assert client.search("word", 2).state == "empty"
            assert client.search("word", 2).state == "repeat"
            assert client.search("word", 1).state == "repeat"
            assert not requests
        finally:
            chrome.close()
