"""One v1 request per process. The caller owns scheduling, leases and persistence."""

from __future__ import annotations

import json
import re
import sys
import time

from .browser import status_of
from .model import CODE, ORIGIN, handle, integer, target, url
from .parse import PATTERNS, Document, dict_or, display_values, metrics, objects, relation, values
from .view_structure import classify

MAX_ITEMS = 40
MAX_RESPONSE = 4 * 1024 * 1024
MAX_LINE = 1024 * 1024
BLOCK = re.compile(
    r"(?P<page_auth>captcha|본인 확인)|"
    r"(?P<page_limit>access denied|too many requests|temporarily blocked|try again later|"
    r"나중에 다시 시도|잠시 후 다시 시도|너무 자주)|"
    r"(?P<page_login>로그인해야|로그인이\s*필요|로그인\s*필수|로그인한 사용자만|"
    r"(?:보려면|보시려면|확인하려면|계속하려면)\s*로그인|"
    r"로그인\s*(?:후|하면|하고|해서|하여|하시면|한 뒤)\s*(?!더\s*(?:보기|많은))"
    r"(?:계속|.{0,35}?(?:조회|열람|접근|확인|볼 수|이용))|"
    r"(?:sign|log)\s*in(?: or sign up)? (?:to (?:continue|unlock|check|show|reveal|"
    r"(?:see|view|access)\b(?! more\b))|(?:is )?required)|"
    r"(?:must|need to) (?:log|sign) in|(?:views?|metrics?)\s+requires?\s+(?:a\s+)?login)",
    re.I,
)
GATE_PATH = re.compile(
    r"(?P<redirect_login>login|signin|accounts)|"
    r"(?P<redirect_auth>challenge|checkpoint|consent|captcha|verify|two_factor|authwall)|"
    r"(?P<redirect_limit>blocked|suspended|rate[-_]limit|too_many_requests|access_denied)",
    re.I,
)
LIMIT_REASONS = frozenset(
    {
        "http_401",
        "http_403",
        "http_429",
        "retry_header",
        "redirect_login",
        "redirect_auth",
        "redirect_limit",
        "password_input",
        "page_login",
        "page_auth",
        "page_private",
        "page_limit",
        "private_flag",
    }
)
MAX_WAIT = 2_147_483_647


class Unverified(ValueError):
    """Never return data from an unverified document."""

    reason = "unverified"


class OtherResponse(Unverified):
    reason = "http_other"


class OtherRedirect(Unverified):
    reason = "redirect_other"


class Expired(Exception):
    """Do not send again after the assigned deadline."""


class Limited(Exception):
    """Stop both job kinds, including on an invalid wait hint."""

    def __init__(self, reason=None, retry="absent", seconds=None):
        super().__init__()
        # Omit unknown diagnostics without weakening the halt or echoing input.
        self.fields = {}
        if type(reason) is str and reason in LIMIT_REASONS and type(retry) is str:
            if retry in ("absent", "invalid") and seconds is None:
                self.fields = dict(stopReason=reason, retryAfter=retry)
            elif retry in ("seconds", "date") and type(seconds) is int and 0 <= seconds <= MAX_WAIT:
                self.fields = dict(stopReason=reason, retryAfter=retry, retrySeconds=seconds)


class Page(Document):
    def __init__(self, source, *, track_links=True):
        self.locations = []
        self.track_links = track_links
        self.links = []
        self.active_link = None
        self.bad_links = False
        self.has_base = False
        super().__init__(source)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "input" and (a.get("type") or "").lower() == "password":
            raise Limited("password_input")
        if tag == "meta" and (a.get("http-equiv") or "").lower() == "refresh":
            raise Unverified
        if tag == "link" and a.get("rel") == "canonical":
            self.locations.append(a.get("href"))
        if tag == "meta" and a.get("property") == "og:url":
            self.locations.append(a.get("content"))
        if tag == "base":
            self.has_base = True
        if self.track_links and tag == "a" and not self.mode:
            if self.active_link is not None or len(a) != len(attrs):
                self.bad_links = True
            self.active_link = (a.get("href"), len(self.text), len(self.labels))
        super().handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "a" and not self.mode and self.active_link is not None:
            href, start, label = self.active_link
            self.links.append((href, start, len(self.text), label, len(self.labels)))
            self.active_link = None
        super().handle_endtag(tag)

    def label_scope(self, expected, candidate, basis):
        # Only a closed link with a standalone metric is a binding hint. Never
        # infer ownership from the page URL, script order or a nearby timestamp.
        if self.bad_links or self.active_link is not None:
            return "unbound"
        bound = set()
        same_source = False
        for href, start, end, first, last in self.links:
            if not href:
                continue
            if href.startswith("/") and not self.has_base:
                href = ORIGIN + href
            try:
                link = target(href)
            except ValueError:
                continue
            if not link[1]:
                continue
            sources = [("label", " ".join(self.text[start:end]))]
            sources.extend(("accessibility", value) for value in self.labels[first:last])
            for field, text in sources:
                if not any(p.fullmatch(text.strip()) for p in PATTERNS):
                    continue
                counts = display_values(text)
                if counts and counts != {candidate}:
                    return "conflict"
                if counts:
                    bound.add(link)
                    if field == basis:
                        same_source = True
        if not bound:
            return "unbound"
        if len(bound) > 1 or (not same_source and expected not in bound):
            return "conflict"
        if not same_source:
            return "unbound"
        return "target" if expected in bound else "other"

    def missing_reason(self):
        # metrics() already removed all matches also present in captions.
        fields = ("description", "og:description", "twitter:description", "og:title")
        if (
            any(display_values(self.meta.get(k, "")) for k in fields)
            or any(display_values(label) for label in self.labels)
            or display_values(" ".join(self.text))
        ):
            return "caption_only"
        return "absent"


def verify_root(post, owner, now):
    author = post["user"]
    if author["username"].lower() != owner:
        raise Unverified
    if author.get("is_private") or author.get("text_post_app_is_private"):
        raise Limited("private_flag")
    info = dict_or(post.get("text_post_app_info"))
    if any(
        obj.get("reply_to_post_id") is not None
        or obj.get("reply_to_author")
        or obj.get("reply_to_post")
        or obj.get("reposted_post") is not None
        for obj in (post, info)
    ):
        raise Unverified
    if relation(post, owner, set()) != "original":
        raise Unverified
    if not CODE.fullmatch(post["code"]):
        raise Unverified
    ts = post["taken_at"]
    if type(ts) is not int or not 0 < ts * 1000 <= now:
        raise Unverified
    return ts * 1000


def thread_groups(scripts):
    # Do not treat a quoted thread nested inside a card as another profile card.
    stack = [scripts]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(reversed(node))
        elif isinstance(node, dict):
            if "thread_items" in node:
                yield node
            else:
                stack.extend(reversed(node.values()))


def roots(doc, owner, now):
    rows = {}
    for group in thread_groups(doc.scripts):
        items = group.get("thread_items")
        if not isinstance(items, list) or not items:
            continue
        post = items[0]["post"]
        info = dict_or(post.get("text_post_app_info"))
        if info.get("reposted_post") is not None or relation(post, owner, set()) in (
            "self_reply",
            "reply",
            "reply_unknown",
        ):
            continue
        at = verify_root(post, owner, now)
        code = post["code"]
        body = dict_or(post.get("caption")).get("text")
        if body is None:
            body = ""
        if not isinstance(body, str) or len(body.encode("utf-16-le")) > 10000:
            raise Unverified
        row = dict(code=code, at=at, body=body, **values(post))
        counts = {
            v
            for obj in (post, info)
            for k in ("public_view_count", "view_count")
            if (v := integer(obj.get(k))) is not None
        }
        if len(counts) == 1:
            row.update(views=counts.pop(), approx=False)
        if not body.strip() and not row.keys() & {"views", "likes", "replies", "reposts", "quotes"}:
            raise Unverified
        if rows.setdefault(code, row) != row or len(rows) > 12:
            raise Unverified
    if not rows:
        raise Unverified
    return {"status": "ok", "posts": list(rows.values())}


def detail(doc, owner, code, expected, now, *, source=None):
    matches = [p for p in objects(doc.scripts) if p.get("code") == code]
    if not matches or not doc.locations:
        raise Unverified
    times = {verify_root(p, owner, now) for p in matches}
    if len(times) != 1 or (expected is not None and expected not in times):
        raise Unverified
    at = times.pop()
    result = dict(code=code, at=at)
    for p in matches:
        for k, v in values(p).items():
            if result.setdefault(k, v) != v:
                raise Unverified
    m = metrics(doc, owner, code, initial=doc)
    if m["status"] == "missing":
        return dict(result, status="missing", viewReason=doc.missing_reason())
    if m["status"] == "ambiguous":
        return dict(result, status="missing", viewReason="conflicting")
    if m["status"] != "ok" or integer(m["views"]) is None:
        raise Unverified
    basis = "label" if m["basis"] == "document" else m["basis"]
    if basis in ("label", "accessibility"):
        mixed = any(p.get("code") not in (None, code) and "user" in p for p in objects(doc.scripts))
        scope = doc.label_scope((owner, code), (m["views"], m["approx"]), basis)
        if mixed or scope in ("other", "conflict"):
            row = dict(result, status="missing", viewReason=f"mixed_{basis}_{scope}")
            if basis == "label" and scope == "unbound" and source is not None:
                candidate = (m["views"], m["approx"])
                shape, value, checks = classify(source, doc, (owner, code), at, candidate)
                if value is not None and value == candidate and expected == at:
                    return dict(
                        result,
                        status="ok",
                        viewReason="label",
                        views=m["views"],
                        approx=m["approx"],
                    )
                row["viewStructure"] = shape or "invalid"
                if checks is not None:
                    row["viewChecks"] = checks
            return row
    elif basis not in ("matched_id", "description"):
        raise Unverified
    return dict(result, status="ok", views=m["views"], approx=m["approx"], viewReason=basis)


def parse(source, owner, code, expected, now):
    doc = Page(source, track_links=code is not None)
    text = " ".join(" ".join(doc.text + doc.labels).split())
    status = status_of(url(owner, code), 200, text, False)
    if status != "ok":
        if status == "challenge" and "일시적으로 차단" in text:
            raise Limited("page_limit")
        raise Limited(
            {
                "login": "page_login",
                "private": "page_private",
                "challenge": "page_auth",
                "consent": "page_auth",
            }.get(status, "page_limit")
        )
    if match := BLOCK.search(text):
        raise Limited(match.lastgroup)
    if any(target(link) != (owner, code) for link in doc.locations):
        raise Unverified
    if code is None:
        return roots(doc, owner, now)
    return detail(doc, owner, code, expected, now, source=source)


def valid_job(job):
    try:
        if handle(job["user"]) != job["user"]:
            return False
        if job.get("kind") == "profile":
            return not job.keys() - {"id", "kind", "user"}
        if job.get("kind") != "views" or job.keys() - {"id", "kind", "user", "code", "at", "slot"}:
            return False
        if "at" in job and (type(job["at"]) is not int or not 10**12 <= job["at"] < 10**13):
            return False
        if "slot" in job and (type(job["slot"]) is not int or job["slot"] not in (6, 12, 24, 36)):
            return False
        return bool(CODE.fullmatch(job["code"]))
    except (KeyError, TypeError, ValueError):
        return False


def encode(data):
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
        "utf-8"
    )


def run(request, *, reader, clock=time.time):
    if not isinstance(request, dict) or set(request) != {"v", "jobs"}:
        raise ValueError
    jobs = request["jobs"]
    if (
        type(request["v"]) is not int
        or request["v"] != 1
        or not isinstance(jobs, list)
        or len(jobs) > MAX_ITEMS
    ):
        raise ValueError
    ids = set()
    for job in jobs:
        if not isinstance(job, dict) or not isinstance(job.get("user"), str):
            raise ValueError
        key = job.get("id")
        if not isinstance(key, str) or not key or key in ids:
            raise ValueError
        if len(key.encode("utf-8")) > 512 or len(job["user"].encode("utf-8")) > 128:
            raise ValueError
        ids.add(key)

    results = []
    size = len(encode({"v": 1, "results": []}))
    seen = set()
    for job in jobs:
        owner, code = job["user"], job.get("code")
        row = dict(id=job["id"], user=owner, status="error")
        if valid_job(job):
            if code is not None:
                row["code"] = code
                if "at" in job:
                    row["at"] = job["at"]
            key = ("views", code) if code else ("profile", owner)
            if key not in seen:
                seen.add(key)
                stage = "transport"
                try:
                    source = reader(url(owner, code))
                    stage = "unverified"
                    row.update(parse(source, owner, code, job.get("at"), int(clock() * 1000)))
                except Expired:
                    raise
                except Limited as exc:
                    row.update(status="limited", **exc.fields)
                except Unverified as exc:
                    row.update(status="uncertain", stopReason=exc.reason, retryAfter="absent")
                except Exception:
                    # Unknown access, malformed HTML and transport failures all halt the batch.
                    row.update(status="uncertain", stopReason=stage, retryAfter="absent")
        row["observedAt"] = int(clock() * 1000)
        size += len(encode(row)) + 1
        # Leave room for one final halt row so prior results survive a full pipe.
        if size > MAX_RESPONSE - 8192 and row["status"] not in ("limited", "uncertain"):
            row = dict(
                id=row["id"],
                user=owner,
                status="uncertain",
                observedAt=row["observedAt"],
                stopReason="response_size",
                retryAfter="absent",
            )
        results.append(row)
        if row["status"] in ("limited", "uncertain"):
            break
    return {"v": 1, "results": results}


def unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def main():
    try:
        line = sys.stdin.buffer.readline(MAX_LINE + 1)
        if len(line) > MAX_LINE:
            raise ValueError
        request = json.loads(line.decode("utf-8"), object_pairs_hook=unique_fields)
        args = sys.argv[1:]
        if len(args) == 2 and args[0] == "--fixture":
            with open(args[1], encoding="utf-8") as f:
                pages = json.load(f, object_pairs_hook=unique_fields)
            if not isinstance(pages, dict) or not all(isinstance(s, str) for s in pages.values()):
                raise ValueError
            response = run(request, reader=pages.__getitem__)
        else:
            raise ValueError
    except Exception:
        print('{"v":1,"results":[]}')
        return 2
    sys.stdout.buffer.write(encode(response) + b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
