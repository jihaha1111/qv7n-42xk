"""A short-lived, version-isolated reader. Communication stays on private pipes."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .browser import RESULTS, next_result, require_hosted, status_of
from .discovery import GATES

VERSION = "0.4.9"


def invoke(link, query, *, fixture=None, capture=False):
    require_hosted()
    if not next_result(link, query):
        raise ValueError("invalid search location")
    root = Path(__file__).resolve().parents[2]
    python = root / "providers/listing/.venv/bin/python"
    if fixture is not None and not fixture_enabled():
        raise PermissionError("generated documents are verification only")
    allowed = "PATH HOME LANG TMPDIR XDG_CACHE_HOME HOST_CLASS RUNNER_OS GITHUB_ACTIONS GITHUB_EVENT_NAME GITHUB_REF GITHUB_RUN_ATTEMPT GITHUB_WORKFLOW RENDER_GENERATED PLAYWRIGHT_BROWSERS_PATH"
    env = {name: os.environ[name] for name in allowed.split() if name in os.environ}
    env.update(PYTHONPATH=str(root / "src"), PYTHONDONTWRITEBYTECODE="1")
    try:
        reply = subprocess.run(
            [str(python), "-m", "collector.listing"],
            input=json.dumps(
                dict(link=link, query=query, fixture=fixture, capture=capture)
            ).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=55,
            env=env,
            check=True,
        )
        result = json.loads(reply.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return dict(state="reader_error", reason=type(error).__name__)
    if result.get("version") != VERSION:
        return dict(state="reader_error", reason="version")
    return result


def fixture_enabled():
    return (
        os.environ.get("RENDER_GENERATED") == "1" and os.environ.get("GITHUB_WORKFLOW") == "Verify"
    )


def capture_view(page, query):
    """Render only the visible search viewport. No raw location, source, or profile content."""
    if not next_result(page.url, query):
        return {"diagnostic": {"location_changed": True}}
    hidden = page.locator(
        "#search:visible, #rso:visible, #rhs:visible, [data-snhf]:visible, "
        "iframe:visible, #footcnt:visible, input[type=password]:visible, "
        "[data-email]:visible, [data-account-index]:visible, [data-ved] h3:visible"
    )
    sensitive = page.get_by_text(
        re.compile(
            r"@|https?://|(?:\d{1,3}\.){3}\d{1,3}|[0-9a-f]{2,4}:[0-9a-f:]{5,}|\d[\d -]{8,}\d", re.I
        )
    )
    frame = page.screenshot(
        type="png",
        full_page=False,
        timeout=7000,
        scale="css",
        mask=[hidden, sensitive],
        mask_color="#394150",
    )
    result = {"viewport": base64.b64encode(frame).decode("ascii")}
    try:
        result["diagnostic"] = page.evaluate(r"""() => {
          const text = document.body.innerText
          const links = [...document.querySelectorAll("a[href]")]
          return {
            text_length: text.trim().length,
            script_notice: /javascript|자바스크립트/i.test(text),
            trouble_notice: /trouble accessing|액세스하는 데 문제|접속하는 데 문제|접속에 문제/i.test(text),
            has_script_help: links.some(a => a.pathname.includes("enablejs")),
            has_search_link: links.some(a => a.pathname === "/search"),
            has_help_link: links.some(a => a.hostname === "support.google.com"),
            has_form: !!document.querySelector("form"),
            has_refresh: !!document.querySelector("meta[http-equiv=refresh i]")
          }
        }""")
    except Exception:
        result["diagnostic"] = {"unavailable": True}
    return result


def numbered_link(current, query, links):
    """Use only the next numbered anchor displayed by this document."""
    position = parse_qs(urlsplit(current).query).get("start", ["0"])[0]
    if not position.isdecimal() or len(position) > 6:
        return None
    offset = int(position)
    for href, label in links:
        if not next_result(href, query):
            continue
        start = parse_qs(urlsplit(href).query).get("start", [])
        if start != [str(offset + 10)]:
            continue
        if label.strip() == str(offset // 10 + 2) or re.fullmatch(
            r"(?i)(?:page\s*)?"
            + str(offset // 10 + 2)
            + r"(?:\s*페이지)?|다음(?: 페이지)?|next(?: page)?",
            label.strip(),
        ):
            return href
    return None


def read(link, query, fixture=None, capture=False):
    require_hosted()
    if not next_result(link, query):
        raise ValueError("invalid search location")
    if fixture is not None and not fixture_enabled():
        raise PermissionError("verification only")
    if version("scrapling") != VERSION:
        raise RuntimeError("unexpected provider version")
    from scrapling.fetchers import StealthyFetcher

    outcome = dict(
        version=VERSION, state="starting", documents=0, requests=0, responses=0, http=None
    )

    def setup(page):
        def sent(_):
            outcome["requests"] += 1

        def received(response):
            outcome["responses"] += 1
            if response.request.resource_type != "document" or response.frame != page.main_frame:
                return
            outcome["documents"] += 1
            if outcome["state"] in GATES:
                return
            outcome["http"] = response.status
            state = status_of(response.url, response.status, "", False)
            if state in GATES:
                outcome["state"] = state

        page.on("request", sent)
        page.on("response", received)
        if fixture is not None:

            def fulfill(route):
                if route.request.url == link:
                    route.fulfill(
                        status=fixture["status"],
                        content_type="text/html; charset=utf-8",
                        body=fixture["html"],
                    )
                else:
                    route.abort()

            page.route("**/*", fulfill)
        outcome["ready"] = True

    def observe(page):
        try:
            inspect_page(page)
        finally:
            doc = outcome.get("doc") or {}
            terminal = capture == "terminal" and (not doc.get("next") or not doc.get("rows"))
            if capture is True or terminal:
                try:
                    if terminal and doc.get("rows") and outcome["state"] == "ok":
                        page.evaluate("window.scrollTo(0,document.body.scrollHeight)")
                    outcome.update(capture_view(page, query))
                except Exception:
                    outcome["diagnostic"] = {"capture_failed": True}

    def inspect_page(page):
        if fixture is not None:
            outcome["observer"] = True
        if not outcome.get("ready") or outcome["state"] in GATES:
            return
        if fixture is None:
            page.wait_for_timeout(4500)
        if outcome["state"] in GATES:
            return
        text = page.locator("body").inner_text(timeout=4000)
        challenge = page.locator(
            '#captcha-form:visible, .g-recaptcha:visible, iframe[src*="recaptcha"]:visible'
        ).count()
        state = status_of(page.url, outcome["http"], text, challenge)
        if state == "ok" and not next_result(page.url, query):
            state = "mismatch"
        if state == "ok":
            outcome["doc"] = page.evaluate(RESULTS)
            if not outcome["doc"] and fixture is None:
                # Observe the same document once more after delayed rendering, no navigation.
                page.wait_for_timeout(3000)
                if outcome["state"] in GATES:
                    return
                state = status_of(
                    page.url,
                    outcome["http"],
                    page.locator("body").inner_text(timeout=4000),
                    page.locator(
                        '#captcha-form:visible, .g-recaptcha:visible, iframe[src*="recaptcha"]:visible'
                    ).count(),
                )
                if state != "ok" or not next_result(page.url, query):
                    outcome["state"] = state if state != "ok" else "mismatch"
                    return
                outcome["doc"] = page.evaluate(RESULTS)
            if outcome["doc"]:
                outcome["layout"] = outcome["doc"].pop("diag", {})
                if capture and not outcome["doc"].get("next") and outcome["doc"]["rows"]:
                    anchors = page.evaluate("""() => Array.from(document.querySelectorAll("a[href]"))
                        .filter(a => a.pathname === "/search" && a.getClientRects().length &&
                            a.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}))
                        .map(a => [a.href, (a.innerText || a.getAttribute('aria-label') || '').trim()])""")
                    outcome["doc"]["next"] = numbered_link(page.url, query, anchors)
                    outcome["layout"]["numbered"] = bool(outcome["doc"]["next"])
            else:
                # Count only structural signals, never return text or a location.
                outcome["layout"] = page.evaluate("""() => {
                  const body = document.body.innerText
                  return {
                    headings: document.querySelectorAll("h3").length,
                    anchors: document.querySelectorAll("a[href]").length,
                    ready: document.readyState === "complete",
                    blank: !body.trim(),
                    omitted: /omitted some entries|일부 결과를 생략|유사한 항목은 생략/i.test(body),
                    needs_script: /enable javascript|자바스크립트를 사용 설정/i.test(body),
                    terminal: /no more results|더 이상 검색결과가 없/i.test(body),
                    next: !!document.querySelector("#pnnext, a[rel=next]")
                  }
                }""")
        if outcome["state"] not in GATES:
            outcome["state"] = state

    options = {"offline": True, "service_workers": "block"} if fixture is not None else {}
    try:
        response = StealthyFetcher.fetch(
            link,
            headless=True,
            locale="ko-KR",
            timeout=20000,
            page_setup=setup,
            page_action=observe,
            google_search=False,
            solve_cloudflare=False,
            retries=1,
            additional_args=options,
        )
        final = status_of(response.url, response.status, "", False)
        if final in GATES and outcome["state"] not in GATES:
            outcome.update(state=final, http=response.status)
    except Exception as exc:
        if outcome["state"] not in GATES:
            outcome.update(state="reader_error", reason=type(exc).__name__)
            if fixture is not None:
                outcome["diagnostic"] = str(exc).splitlines()[0][:300] if str(exc) else "no detail"
    if outcome["state"] == "starting":
        outcome.update(state="reader_error", reason="missing_callback")
    if outcome["state"] != "ok":
        outcome.pop("doc", None)
    return outcome


def main():
    # Some dependency messages can include the requested URL. Keep third-party
    # output out of both the protocol pipe and hosted logs.
    with os.fdopen(os.dup(1), "w", encoding="utf-8") as pipe, open(os.devnull, "w") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
        logging.disable(logging.CRITICAL)
        result = read(**json.load(sys.stdin))
        json.dump(result, pipe)


if __name__ == "__main__":
    main()
