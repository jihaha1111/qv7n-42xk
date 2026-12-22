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
from .surface import PUBLIC_HEADER, result_hint, visible_record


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
 const root=document.querySelector('#search')||document.querySelector('#rso')||document.querySelector('[role="main"]')
 const empty=/did not match any documents|일치하는 검색결과가 없습니다|검색어와 일치하는 검색결과를 찾을 수 없/i.test(document.body.innerText)
 if(!root)return empty?{rows:[],next:null,empty:true}:null
 const shown=e=>e.getClientRects().length&&e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})
 const clean=s=>(s||'').normalize('NFKC').replace(/[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]/g,'').trim()
 const headings=[...root.querySelectorAll('h3')].filter(shown)
 const diag={visible:headings.length,ads:0,noAnchor:0,direct:0,redirect:0,otherGoogle:0,outside:0,attributed:0,conflicts:0,unresolved:0,unbranded:0}
 const rows=[], used=new Set()
 const isTarget=u=>u?.protocol==='https:' && /^(www\.)?threads\.(com|net)$/.test(u.hostname)
 const isGoogle=u=>u?.protocol==='https:' && /^(www\.)?google\.com$/.test(u.hostname)
 const parsed=s=>{try{return new URL(s,location.href)}catch{return null}}
 for(const h of headings){
    const a=h.closest('a[href]')||h.querySelector('a[href]')
    if(!a){diag.noAnchor++;continue}
    if(used.has(a))continue
    used.add(a)
    if(a.closest('#tads,#bottomads,[data-text-ad]')){diag.ads++;continue}
    const link=parsed(a.href)
    if(isTarget(link))diag.direct++
    else if(isGoogle(link))link.pathname==='/url'?diag.redirect++:diag.otherGoogle++
    else {diag.outside++;continue}
    // Never infer identity from a neighbouring result or from free-form snippets.
    let box=a
    for(let p=a.parentElement,n=0;p&&p!==root&&n<6;p=p.parentElement,n++){
        if(p.querySelectorAll('h3').length!==1)break
        box=p
        if(p.matches('.MjjYud,.tF2Cxc,[data-snhf]'))break
    }
    const title=clean(h.innerText)
    const visible=clean(box.innerText)
    const heading=clean(a.innerText)
    const source=clean(heading+'\n'+visible)
    const branded=/\bthreads(?:\.(?:com|net))?\b|스레드|쓰레드/i.test(source)
    const candidates=[link]
    for(const key of ['data-url','data-href','data-amp-cur','data-original-url']){
        const v=a.getAttribute(key)
        if(v)candidates.push(parsed(v))
    }
    if(isGoogle(link)&&link.pathname==='/url'){
        for(const key of ['url','q']){
            const v=link.searchParams.get(key)
            if(v)candidates.push(parsed(v))
        }
    }
    const targets=candidates.filter(isTarget)
    const direct=targets.filter(u=>/^\/(?:@|%40)[a-zA-Z0-9_.]{1,30}(?:\/post\/[a-zA-Z0-9_-]+)?\/?$/.test(u.pathname))
    if(!targets.length&&!branded&&link.pathname!=='/url'){diag.unbranded++;continue}
    const labels=new Set()
    const add=s=>{if(s)labels.add(s.toLowerCase())}
    direct.forEach(u=>add(decodeURIComponent(u.pathname).split('/')[1].slice(1)))
    if(branded){
        add(title.match(/\(@([a-zA-Z0-9_.]{1,30})\)\s*$/)?.[1])
        const tag=/(?:\bthreads|스레드|쓰레드)\s*[·•∙⋅‧・]\s*@?([a-zA-Z0-9_.]{1,30})(?=\s|$|[·•])/ig
        for(const m of source.matchAll(tag))add(m[1])
        const cite=clean([...box.querySelectorAll('cite')].filter(shown).map(el=>el.innerText).join('\n'))
        for(const m of (heading+'\n'+cite).matchAll(/threads\.(?:com|net)\s*(?:\/|›)\s*(?:@|%40)([a-zA-Z0-9_.]{1,30})(?=[/\s›]|$)/ig))add(m[1])
    }
    if(labels.size>1){diag.conflicts++;rows.push({href:'',user:null});continue}
    if(labels.size)diag.attributed++
    else diag.unresolved++
    const row={href:direct.length?direct[0].origin+direct[0].pathname:'',user:[...labels][0]||null}
    if(row.user && /\(@[a-zA-Z0-9_.]{1,30}\)\s*$/.test(title)){
        const badge=source.match(/(?:\bthreads|스레드|쓰레드)\s*[·•∙⋅‧・]\s*@?([a-zA-Z0-9_.]{1,30})(?=\s|$|[·•])/i)
        const snippet=[...box.querySelectorAll('.VwiC3b,.IsZvec,[data-sncf],.s3v9rd')].find(el=>shown(el)&&!el.contains(h)&&!a.contains(el))
        row.title=title.slice(0,180)
        row.paired=badge?.[1]?.toLowerCase()===row.user
        row.excerpt=clean(snippet?.innerText).slice(0,480)
        row.post=direct.some(u=>u.pathname.includes('/post/'))||/(?:^|\s)(?:좋아요|likes?|replies|답글)\s*[\d,]+/i.test(source)
    }
    rows.push(row)
 }
 const next=[...document.querySelectorAll('a[href]')].find(a=>shown(a)&&(a.id==='pnnext'||a.rel==='next'||/^(next|next page|다음|다음 페이지)$/i.test(clean(a.getAttribute('aria-label')||a.innerText))))
 return {rows,next:next?.href,empty,diag}
}"""


class Browser:
    def __init__(self):
        require_hosted()
        self.halt = None
        self.calls = 0
        self.listing_calls = []
        self.capture_page = None
        self.requests = 0
        self.documents = 0
        self.responses = 0
        self.pages = {}
        self.visited = set()
        self.positions = None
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

    def open(self, link, *, public_header=False):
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
            code = response.status if response else None
            state = status_of(page.url, code, text, challenge)
            if public_header and state in ("ok", "login"):
                # Only a matching public document may expose a header beside an invitation.
                # Dedicated sign-in URLs, controls covering the page and challenges always stop.
                try:
                    same = target(page.url) == target(link)
                except ValueError:
                    same = False
                if (
                    same
                    and code == 200
                    and not re.search(
                        r"this profile is private|비공개 프로필|비공개 계정", text, re.I
                    )
                ):
                    self.header = page.evaluate(PUBLIC_HEADER, target(link)[0])
                    if self.header.get("state") == "visible":
                        self.invite = state == "login"
                        state = "ok"
                    elif self.header.get("state") == "dialog" and re.search(
                        r"log in|sign up|로그인|가입", text, re.I
                    ):
                        state = "login"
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

        capture = self.capture_page == len(self.listing_calls) + 1
        if self.capture_page and not capture:
            capture = "terminal"
        result = invoke(link, query, capture=capture)
        for metric in ("documents", "requests", "responses"):
            setattr(self, metric, getattr(self, metric) + result.get(metric, 0))
        self.listing_calls.append(
            {
                k: v
                for k, v in result.items()
                if k
                in (
                    "version",
                    "state",
                    "requests",
                    "responses",
                    "documents",
                    "http",
                    "reason",
                    "layout",
                    "viewport",
                    "diagnostic",
                )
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
        position = parse_qs(urlsplit(link).query).get("start", ["0"])[0]
        if self.positions is not None and position.isdecimal():
            self.positions.add((query, int(position)))
        state, doc = self._listing(link, query=query)
        if state != "ok":
            return Page(state=state)
        if not doc:
            return Page(state="no_region")
        names = []
        hints = {}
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
            if hint := result_hint(row, name):
                hints.setdefault(name, []).append(hint)
        more = doc.get("next")
        end = ""
        if more and not next_result(more, query):
            end = "invalid_next"
        elif more:
            offset = parse_qs(urlsplit(more).query).get("start", [""])[0]
            if more in self.visited or (
                self.positions is not None
                and offset.isdecimal()
                and (query, int(offset)) in self.positions
            ):
                end = "repeat"
        available = bool(more and not end)
        if available:
            self.pages[(query, number + 1)] = more
        return Page(
            names,
            available,
            "ok" if names else "empty" if doc["empty"] else "unresolved",
            missing,
            hints,
            end,
        )

    def visible(self, name):
        name = handle(name)
        self.header = {}
        self.invite = False
        state = self.open(url(name), public_header=True)
        row = (
            visible_record(self.header, name) if state == "ok" else {"user": name, "status": state}
        )
        row["checked_at"] = int(time.time())
        row["surface"] = (
            "invitation"
            if self.invite
            else self.header.get("state", "restricted" if state in GATES else "unknown")
        )
        return row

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
