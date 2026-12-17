"""Hosted document reader and independent, versioned results adapter."""

from __future__ import annotations

import os
import re
import sys
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from .discovery import GATES, Page, destination
from .model import NUMBER, handle, parse_number, target, url
from .parse import metrics, profile


def require_hosted():
    required = {
        "GITHUB_ACTIONS": "true",
        "HOST_CLASS": "github-hosted",
        "RUNNER_OS": "Linux",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
    }
    if sys.platform != "linux" or any(os.getenv(k) != v for k, v in required.items()):
        raise PermissionError("manual hosted run required")
    if os.getenv("GITHUB_RUN_ATTEMPT") != "1":
        raise PermissionError("use a fresh approved input")


def status_of(link, http, text, challenge):
    path = urlsplit(link)
    if http == 429:
        return "rate_limited"
    if http in (401, 403):
        return "blocked"
    if (
        challenge
        or path.path.startswith(("/sorry", "/challenge", "/checkpoint"))
        or re.search(
            r"unusual traffic|비정상적인 트래픽|automated queries|verify you are human|일시적으로 차단",
            text,
            re.I,
        )
    ):
        return "challenge"
    if path.hostname == "consent.google.com" or "Before you continue to Google" in text:
        return "consent"
    if (
        path.hostname == "accounts.google.com"
        or re.match(r"^/(accounts/)?login(?:/|$)", path.path)
        or re.search(r"로그인해야 계속|log in to continue", text, re.I)
    ):
        return "login"
    if http == 404:
        return "unavailable"
    if not http or http >= 400:
        return "transient"
    if re.search(r"this profile is private|비공개 프로필|비공개 계정", text, re.I):
        return "private"
    return "ok"


def next_result(link, query):
    try:
        u = urlsplit(link)
        return (
            u.scheme == "https"
            and u.netloc in ("www.google.com", "google.com")
            and u.path == "/search"
            and parse_qs(u.query).get("q") == [query]
        )
    except ValueError:
        return False


def follower(text):
    for regex in (r"팔로워\s*(" + NUMBER + r")", r"(" + NUMBER + r")\s+followers?\b"):
        m = re.search(regex, text, re.I)
        if m and (value := parse_number(m[1])):
            return {"followers": value[0], "approx": value[1]}
    return {}


RESULTS = r"""() => {
 const root=document.querySelector('#search,#rso,[role="main"]')
 if(!root)return /did not match any documents|일치하는 검색결과가 없습니다/i.test(document.body.innerText)?{rows:[],next:null,empty:true}:null
 const shown=e=>e.getClientRects().length&&e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})
 const rows=[]
 for(const h of root.querySelectorAll('h3')){
    const a=h.closest('a[href]')||h.querySelector('a[href]')
    if(!a||!shown(h)||a.closest('#tads,#bottomads,[data-text-ad]'))continue
    const direct=/^(www\.)?threads\.(com|net)$/.test(a.hostname)
    const redirect=/^(www\.)?google\.com$/.test(a.hostname)&&a.pathname==='/url'
    if(a.protocol!=='https:'||(!direct&&!redirect))continue
    // A shared parent or grid can contain several unrelated authors.
    const box=a.closest('.tF2Cxc,.MjjYud,[data-snhf],[data-hveid]')||a.parentElement
    const isolated=box&&box!==root&&box.querySelectorAll('h3').length===1&&box.contains(h)
    const info=isolated?box.innerText:a.innerText
    const identity=h.innerText.match(/\(@([a-zA-Z0-9_\.]{1,30})\)/)
    const brand=info.match(/Threads\s*[·•]\s*@?([a-zA-Z0-9_\.]{1,30})(?=\s|$)/i)
    const printed=info.match(/threads\.(?:com|net)\/(?:@|%40)([a-zA-Z0-9_\.]{1,30})(?=[/\s]|$)/i)
    const labels=new Set([brand?.[1],identity?.[1],printed?.[1]].filter(Boolean).map(x=>x.toLowerCase()))
    rows.push({href:a.href,user:labels.size===1?[...labels][0]:null})
 }
 const next=[...document.querySelectorAll('a[href]')].find(a=>shown(a)&&(a.id=='pnnext'||a.rel=='next'||/^(next|next page|다음|다음 페이지)$/i.test((a.getAttribute('aria-label')||a.innerText||'').trim())))
 return {rows,next:next?.href,empty:/did not match any documents|일치하는 검색결과가 없습니다/i.test(document.body.innerText)}
}"""


class Browser:
    def __init__(self):
        require_hosted()
        self.halt = None
        self.calls = 0
        self.listing_calls = []
        self.requests = 0
        self.documents = 0
        self.responses = 0
        self.pages = {}
        self.visited = set()
        self.profile_cache = {}
        self.measure_cache = {}
        self.failures = 0
        self.last = 0
        self.initial = None
        self.deadline = time.monotonic() + 39 * 60

    def __enter__(self):
        require_hosted()
        from playwright.sync_api import sync_playwright

        self.pw = sync_playwright().start()
        self.chrome = self.pw.chromium.launch(headless=True)
        self.context = self.chrome.new_context(locale="ko-KR", accept_downloads=False)
        self.page = self.context.new_page()

        def counted(response):
            self.responses += 1
            if (
                response.request.resource_type == "document"
                and response.frame == self.page.main_frame
            ):
                self.documents += 1
                if response.status in (403, 429):
                    self.halt = "rate_limited" if response.status == 429 else "blocked"

        def requested(_request):
            self.requests += 1

        self.page.on("request", requested)
        self.page.on("response", counted)
        return self

    def __exit__(self, *exc):
        self.chrome.close()
        self.pw.stop()

    def _begin(self):
        require_hosted()
        if time.monotonic() >= self.deadline and not self.halt:
            self.halt = "time_budget"
        if self.halt:
            return self.halt
        delay = self.last + 2 - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self.last = time.monotonic()
        self.calls += 1
        return None

    def open(self, link):
        target(link)
        if state := self._begin():
            return state
        from playwright.sync_api import Error

        page = self.page
        try:
            self.initial = None
            response = page.goto(link, wait_until="domcontentloaded", timeout=20000)
            if self.halt:
                return self.halt
            page.wait_for_timeout(2500)
            text = page.locator("body").inner_text(timeout=4000)
            challenge = page.locator(
                '#captcha-form:visible, .g-recaptcha:visible, iframe[src*="recaptcha"]:visible'
            ).count()
            state = status_of(page.url, response.status if response else None, text, challenge)
            if state in GATES:
                self.halt = state
            if self.halt:
                return self.halt
            if state == "ok":
                if target(page.url) != target(link):
                    return "mismatch"
                elif response and target(link)[1]:
                    # Reuse the main navigation body without another request.
                    try:
                        self.initial = response.text()
                    except Error:
                        pass
            return state
        except (Error, ValueError):
            self.failures += 1
            return self.halt or "transient"

    def _listing(self, link, query):
        if state := self._begin():
            return state, None
        from .listing import invoke

        result = invoke(link, query)
        for metric in ("documents", "requests", "responses"):
            setattr(self, metric, getattr(self, metric) + result.get(metric, 0))
        self.listing_calls.append(
            {
                k: v
                for k, v in result.items()
                if k in ("version", "state", "requests", "responses", "documents", "http", "reason")
            }
        )
        state = result["state"]
        if state == "reader_error":
            self.failures += 1
        if state in GATES:
            self.halt = state
        return state, result.get("doc") if state == "ok" else None

    def search(self, phrase, number):
        query = phrase.strip() + " site:threads.com"
        if not phrase or len(phrase) > 96 or any(c in phrase for c in "\n\r:/"):
            raise ValueError("bad term")
        if number == 1:
            link = "https://www.google.com/search?" + urlencode({"q": query, "hl": "ko"})
        else:
            link = self.pages.pop((query, number), None)
        if not link or link in self.visited:
            return Page(state="repeat")
        self.visited.add(link)
        state, doc = self._listing(link, query=query)
        if state != "ok":
            return Page(state=state)
        if not doc:
            return Page(state="no_region")
        names = []
        missing = 0
        for row in doc["rows"]:
            name = destination(row["href"])
            if not name:
                try:
                    name = handle(row.get("user"))
                except ValueError:
                    missing += 1
                    continue
            names.append(name)
        more = doc.get("next")
        available = bool(more and more not in self.visited and next_result(more, query))
        if available:
            self.pages[(query, number + 1)] = more
        return Page(
            names, available, "ok" if names else "empty" if doc["empty"] else "unresolved", missing
        )

    def load(self, name):
        name = handle(name)
        if name in self.profile_cache:
            return self.profile_cache[name]
        state = self.open(url(name))
        row = {"user": name, "status": state}
        if state == "ok":
            head = self.page.evaluate("""() => {
             const h=document.querySelector('h1,h2')
             return {name:h?.innerText,photo:!!document.querySelector('header img'),
              text:document.body.innerText.slice(0,850),
              links:[...document.querySelectorAll('a[href*="/post/"]')].filter(a=>a.querySelector("time")).map(a=>a.href)}
            }""")
            head.update(follower(head.pop("text")))
            row.update(profile(self.page.content(), name, head.pop("links"), head))
            if not row.get("posts") and not any(row.get(k) for k in ("name", "bio", "followers")):
                row["status"] = "unverified"
        row["checked_at"] = int(time.time())
        self.profile_cache.clear()
        self.profile_cache[name] = row
        return row

    def read(self, key):
        owner, code = target(key)
        if not code:
            raise ValueError("post required")
        link = url(owner, code)
        if link in self.measure_cache:
            return self.measure_cache[link]
        state = self.open(link)
        r = {"status": state}
        if state == "ok":
            r = metrics(
                self.page.content(),
                owner,
                code,
                self.page.locator("body").inner_text(timeout=3000),
                initial=self.initial or "",
            )
        self.measure_cache[link] = r
        return r
