"""A short-lived, version-isolated reader. Communication stays on private pipes."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

from .browser import RESULTS, next_result, require_hosted, status_of
from .discovery import GATES

VERSION = "0.4.9"


def invoke(link, query, *, fixture=None):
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
            input=json.dumps(dict(link=link, query=query, fixture=fixture)).encode(),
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


def read(link, query, fixture=None):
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
