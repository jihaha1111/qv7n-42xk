"""One v1 request per process. The caller owns scheduling, leases and persistence."""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass

from .access_evidence import (
    EMBEDDED_FIELDS,
    FAILURE_FIELDS,
    LOGIN_TITLES,
    REDIRECT_FIELDS,
    SECONDARY_FIELDS,
    error_signal,
    evidence_objects,
    failed,
    gate_route,
    numeric_reference,
    page_signal,
    resource_signal,
)
from .detail_header import standalone
from .item_evidence import exact_page, notice, outside_caption, single_resource
from .metric_evidence import (
    DESCRIPTIONS,
    consistent,
    header_dispute,
    linked_dispute,
    primary_record,
    publication_conflict,
    supported,
    verified_header,
)
from .model import CODE, ORIGIN, handle, integer, target, url
from .parse import Document, dict_or, display_values, metrics, objects, owner_of, relation
from .post_fields import COUNT_KEYS, readings, sponsored
from .view_structure import classify

MAX_ITEMS = 40
MAX_RESPONSE = 4 * 1024 * 1024
MAX_LINE = 1024 * 1024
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
REDIRECT_KINDS = frozenset(
    {"absent", "multiple", "malformed", "external", "same_target", "other_target", "other_route"}
)
STOP_DETAILS = frozenset(
    {
        "html_invalid",
        "html_refresh",
        "location_mismatch",
        "target_missing",
        "author_mismatch",
        "relation_unknown",
        "time_mismatch",
        "schema_changed",
        "conflicting_data",
        "access_ambiguous",
    }
)
ACCOUNT_ERRORS = frozenset({"account_private", "account_unavailable"})
ROUTE_ATTRIBUTE = {"form": "action", "iframe": "src", "button": "formaction", "input": "formaction"}
IDENTITY_KEYS = frozenset(
    {
        "code",
        "user",
        "username",
        "taken_at",
        "text_post_app_info",
        "thread_items",
        "caption",
        "text",
        "is_reply",
        "reply_to_post_id",
        "reply_to_post",
        "reply_to_author",
        "quoted_post",
        "reposted_post",
        "is_private",
        "text_post_app_is_private",
        "is_deleted",
        "is_unavailable",
        "is_ad",
        "is_promoted",
        "is_sponsored",
    }
)


@dataclass(frozen=True, slots=True, repr=False)
class Received:
    http: int
    source: str


class PreSendTransient(Exception):
    """No target request was sent. The scheduler owns any later check."""


class PostRedirect(Exception):
    """One detail was unavailable despite independent proof of author access."""

    def __init__(self, observed):
        super().__init__()
        self.observed = observed


class SlotExpired(Exception):
    """Only a scheduled reader, before a GET, may omit one elapsed view slot."""

    def __init__(self, checked_at):
        super().__init__()
        self.checked_at = checked_at


class Unverified(ValueError):
    """Never return data from an unverified document."""

    reason = "unverified"

    def __init__(self, detail="schema_changed", *, http=None):
        super().__init__()
        self.http = http
        self.detail = detail if type(detail) is str and detail in STOP_DETAILS else None


class IncompleteRead(Unverified):
    reason = "transport"


class OtherResponse(Unverified):
    reason = "http_other"


class OtherRedirect(Unverified):
    reason = "redirect_other"

    def __init__(self, *, http, kind=None):
        super().__init__(http=http)
        self.kind = kind if type(kind) is str and kind in REDIRECT_KINDS else None


class Expired(Exception):
    """Do not send again after the assigned deadline."""


class Limited(Exception):
    """Stop both job kinds, including on an invalid wait hint."""

    def __init__(self, reason=None, retry="absent", seconds=None, *, http=None):
        super().__init__()
        self.http = http
        # Omit unknown diagnostics without weakening the halt or echoing input.
        self.fields = {}
        if type(reason) is str and reason in LIMIT_REASONS and type(retry) is str:
            if retry in ("absent", "invalid") and seconds is None:
                self.fields = dict(stopReason=reason, retryAfter=retry)
            elif retry in ("seconds", "date") and type(seconds) is int and 0 <= seconds <= MAX_WAIT:
                self.fields = dict(stopReason=reason, retryAfter=retry, retrySeconds=seconds)


def script_record(pairs):
    """Do not silently replace evidence with the last occurrence of a key."""
    record = {}
    for key, value in pairs:
        if key in record:
            if (
                key == "pk"
                and numeric_reference(record[key]) != numeric_reference(value)
                and any(k in ("username", "code") for k, _ in pairs)
            ):
                raise Unverified("conflicting_data")
            if key in COUNT_KEYS:
                # A local count dispute cannot overwrite a verified identity.
                # integer() rejects this sentinel. It never leaves the worker.
                value = object()
            elif key == "errors" and any(k == "data" for k, _ in pairs):
                raise Unverified("conflicting_data")
            elif key in ("status", "errors", *FAILURE_FIELDS, *REDIRECT_FIELDS) and any(
                k == "status" and failed(v) for k, v in pairs
            ):
                raise Unverified("conflicting_data")
            elif key in IDENTITY_KEYS or any(
                IDENTITY_KEYS.intersection(obj) for obj in objects([record[key], value])
            ):
                raise Unverified("conflicting_data")
        record[key] = value
    return record


class Page(Document):
    def __init__(self, source, *, track_links=True):
        self.locations = []
        self.descriptions = []
        self.track_links = track_links
        self.links = []
        self.active_link = None
        self.linked_dates = set()
        self.bad_links = False
        self.has_base = False
        self.headings = []
        self.heading_stack = []
        self.structured = False
        super().__init__(source)
        if self.mode:
            raise Unverified("html_invalid")

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "input" and any(
            k == "type" and (v or "").strip().lower() == "password" for k, v in attrs
        ):
            raise Limited("password_input")
        if tag == "input" and any(
            k == "autocomplete"
            and {"one-time-code", "current-password"} & set((v or "").lower().split())
            for k, v in attrs
        ):
            raise Limited("page_auth")
        if tag in ROUTE_ATTRIBUTE:
            for key, route in attrs:
                if key == ROUTE_ATTRIBUTE[tag] and (gate := gate_route(route or "")):
                    raise Limited(gate.replace("redirect_", "page_"))
        if tag == "meta" and any(
            k == "http-equiv" and (v or "").strip().lower() == "refresh" for k, v in attrs
        ):
            raise Unverified("html_refresh")
        if len(a) != len(attrs) and (
            tag in {"meta", "link", "input", "form", "iframe", "script"}
            or sum(k == "aria-label" for k, _ in attrs) > 1
        ):
            raise Unverified("html_invalid")
        if tag == "script":
            self.structured = (a.get("type") or "").partition(";")[0].strip().lower() in {
                "application/json",
                "application/ld+json",
            }
        if tag == "link" and "canonical" in (a.get("rel") or "").lower().split():
            a["rel"] = "canonical"
            self.locations.append(a.get("href"))
        if tag == "meta":
            for k in ("name", "property"):
                if k in a:
                    a[k] = (a[k] or "").strip().lower()
            kind = a.get("property") or a.get("name")
            if kind == "og:url":
                self.locations.append(a.get("content"))
            if kind in DESCRIPTIONS:
                self.descriptions.append(a.get("content") or "")
        if tag == "base":
            self.has_base = True
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"} or a.get("role") == "heading":
            if len(self.heading_stack) >= 16:
                raise Unverified("html_invalid")
            self.heading_stack.append((tag, len(self.text)))
        elif self.heading_stack and self.heading_stack[-1][0] == tag:
            self.heading_stack.append((tag, None))
        if self.track_links and tag == "a" and not self.mode:
            if self.active_link is not None or len(a) != len(attrs):
                self.bad_links = True
            self.active_link = (a.get("href"), len(self.text), len(self.labels))
        if tag == "time" and self.active_link and a.get("datetime"):
            self.linked_dates.add(a["datetime"])
        super().handle_starttag(tag, list(a.items()))

    def handle_endtag(self, tag):
        if tag == self.mode == "script":
            # A leading byte order mark must not conceal a failed JSON response.
            # Empty scripts and ordinary application code are not page evidence.
            payload = "".join(self.buf).strip().removeprefix("\ufeff").strip()
            if payload and (self.structured or payload.startswith(("{", "["))):
                try:
                    value = json.loads(payload, object_pairs_hook=script_record)
                    if isinstance(value, (dict, list)):
                        self.scripts.append(value)
                except Unverified:
                    raise
                except (ValueError, RecursionError):
                    # Unrelated JavaScript need not be JSON. A declared JSON
                    # data block that cannot be read is structurally unverified.
                    if self.structured:
                        raise Unverified("html_invalid") from None
            self.mode = None
            self.buf = []
            self.structured = False
            return
        if self.heading_stack and self.heading_stack[-1][0] == tag:
            _, start = self.heading_stack.pop()
            if start is not None:
                self.headings.append(" ".join(self.text[start:]))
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
                if not standalone(text):
                    continue
                if display_values(text) != {candidate}:
                    return "conflict"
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
        raise Unverified("author_mismatch")
    info = dict_or(post.get("text_post_app_info"))
    if any(
        obj.get(key)
        for obj in (author, post, info)
        for key in ("is_private", "text_post_app_is_private")
    ):
        raise Limited("private_flag")
    if any(
        obj.get(key) for obj in (author, post, info) for key in ("is_deleted", "is_unavailable")
    ):
        raise Unverified("access_ambiguous")
    if any(
        obj.get("is_reply") is not None and type(obj["is_reply"]) is not bool
        for obj in (post, info)
    ):
        raise Unverified("relation_unknown")
    if any(
        obj.get("reply_to_post_id") is not None
        or obj.get("reply_to_author")
        or obj.get("reply_to_post")
        or obj.get("reposted_post") is not None
        for obj in (post, info)
    ):
        raise Unverified("relation_unknown")
    if relation(post, owner, set()) != "original":
        raise Unverified("relation_unknown")
    if not CODE.fullmatch(post["code"]):
        raise Unverified
    ts = post["taken_at"]
    if type(ts) is not int or not 0 < ts * 1000 <= now:
        raise Unverified("time_mismatch")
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
                stack.extend(v for k, v in reversed(node.items()) if k not in EMBEDDED_FIELDS)


def only_replies(doc, owner, groups, now):
    """An independently verified reply-only profile isn't an empty history."""
    if not groups or not exact_page(doc, (owner, None)):
        return False
    for group in groups:
        items = group.get("thread_items")
        if not items or not isinstance(items, list):
            return False
        for item in items:
            p = dict_or(dict_or(item).get("post"))
            author = dict_or(p.get("user"))
            info = dict_or(p.get("text_post_app_info"))
            if any(
                obj.get(k)
                for obj in (author, p, info)
                for k in ("is_private", "text_post_app_is_private")
            ):
                raise Limited("private_flag")
            ts = p.get("taken_at")
            parent = info.get("reply_to_post_id")
            if (
                author.get("is_private") is not False
                or (author.get("username") or "").lower() != owner
                or not CODE.fullmatch(p.get("code") or "")
                or type(ts) is not int
                or not 0 < ts * 1000 <= now
                or sponsored(p)
                or (p.get("is_reply") is not None and p["is_reply"] is not True)
                or info.get("is_reply") is not True
                or type(parent) not in (int, str)
                or not str(parent).isascii()
                or not str(parent).isdecimal()
                or not 0 < len(str(parent)) <= 32
                or not int(parent)
                or any(
                    x.get(k)
                    for x in (author, p, info)
                    for k in ("is_deleted", "is_unavailable", "reposted_post")
                )
            ):
                return False
    return True


def profile_evidence(doc, owner, rows, cards):
    """Supplementary records may veto a card, never introduce a new post or metric."""
    evidence = {code: [] for code in rows}
    for post in evidence_objects(doc.scripts):
        code = post.get("code")
        if not isinstance(code, str) or code not in rows or id(post) in cards:
            continue
        author = dict_or(post.get("user"))
        if author.get("username") is not None and owner_of(author) != owner:
            raise Unverified("author_mismatch")
        ts = post.get("taken_at")
        if ts is not None and (type(ts) is not int or ts * 1000 != rows[code]["at"]):
            raise Unverified("time_mismatch")
        info = dict_or(post.get("text_post_app_info"))
        if any(
            (obj.get("is_reply") is not None and obj["is_reply"] is not False)
            or obj.get("reply_to_post_id") is not None
            or obj.get("reply_to_post")
            or obj.get("reply_to_author")
            or obj.get("reposted_post") is not None
            for obj in (post, info)
        ):
            raise Unverified("relation_unknown")
        evidence[code].append(post)
    return evidence


def roots(doc, owner, now):
    rows = {}
    copies = {}
    cards = set()
    reply_codes = set()
    groups = list(thread_groups(doc.scripts))
    tails = {
        key
        for g in groups
        if isinstance(g.get("thread_items"), list)
        for item in g["thread_items"][1:]
        if isinstance(key := dict_or(dict_or(item).get("post")).get("code"), str)
    }
    for group in groups:
        items = group.get("thread_items")
        if not isinstance(items, list) or not items:
            continue
        post = items[0]["post"]
        # The first item is already classified here. A separate repost or
        # sponsored card is not a second measurement of an accepted root.
        cards.add(id(post))
        info = dict_or(post.get("text_post_app_info"))
        if (
            post.get("code") in tails
            or sponsored(post)
            or post.get("reposted_post") is not None
            or info.get("reposted_post") is not None
        ):
            continue
        if relation(post, owner, set()) in ("self_reply", "reply", "reply_unknown"):
            reply_codes.add(post.get("code"))
            continue
        at = verify_root(post, owner, now)
        code = post["code"]
        body = dict_or(post.get("caption")).get("text")
        if body is None:
            body = ""
        if not isinstance(body, str) or len(body.encode("utf-16-le")) > 10000:
            raise Unverified
        row = dict(code=code, at=at, body=body)
        if rows.setdefault(code, row) != row or len(rows) > 12:
            raise Unverified("conflicting_data")
        copies.setdefault(code, []).append(post)
    if rows.keys() & reply_codes:
        raise Unverified("relation_unknown")
    extra = profile_evidence(doc, owner, rows, cards) if rows else {}
    for code, row in rows.items():
        fields, _ = readings(copies[code])
        if extra[code]:
            common, _ = readings(copies[code] + extra[code])
            fields = {k: v for k, v in fields.items() if common.get(k) == v}
        if not row["body"].strip() and not fields:
            raise Unverified
        row.update(fields)
        if "views" in fields:
            row["approx"] = False
    if not rows:
        if only_replies(doc, owner, groups, now):
            return dict(status="missing")
        raise Unverified
    return {"status": "ok", "posts": list(rows.values())}


def detail(doc, owner, code, expected, now, *, source=None):
    if not doc.locations:
        raise Unverified("location_mismatch")
    direct = [
        p for p in evidence_objects(doc.scripts, omit=SECONDARY_FIELDS) if p.get("code") == code
    ]
    if not direct:
        raise Unverified("target_missing")
    # Content is not a record. Suggestions can contradict identity or
    # measurements but must never provide a value missing on the target.
    matches = [p for p in evidence_objects(doc.scripts) if p.get("code") == code]
    times = {verify_root(p, owner, now) for p in matches}
    if len(times) != 1 or (expected is not None and expected not in times):
        raise Unverified("time_mismatch")
    at = times.pop()
    primary = primary_record(doc, code, direct)
    if primary and expected == at and publication_conflict(source, doc, (owner, code), at):
        raise Unverified("time_mismatch")
    result = dict(code=code, at=at)
    fields, disputed = readings(matches)
    if len(matches) != len(direct):
        own, _ = readings(direct)
        fields = {k: v for k, v in fields.items() if own.get(k) == v}
    if primary:
        result.update({k: v for k, v in fields.items() if k != "views"})
    if disputed:
        return dict(result, status="missing", viewReason="conflicting")
    m = metrics(doc, owner, code, initial=doc)
    if m["status"] == "missing":
        return dict(result, status="missing", viewReason=doc.missing_reason())
    if m["status"] == "ambiguous":
        return dict(result, status="missing", viewReason="conflicting")
    if m["status"] != "ok" or integer(m["views"]) is None:
        raise Unverified
    basis = "label" if m["basis"] == "document" else m["basis"]
    approved = dict(result, status="ok", views=m["views"], approx=m["approx"], viewReason=basis)
    withheld = dict(result, status="missing", viewReason="conflicting")
    if basis == "matched_id":
        if (
            not primary
            or fields.get("views") != m["views"]
            or linked_dispute(doc, (owner, code), m["views"])
        ):
            return withheld
        if header_dispute(source, doc, (owner, code), expected, m["views"]):
            return withheld
        return approved
    if basis not in ("description", "accessibility", "label"):
        raise Unverified
    candidate = (m["views"], m["approx"])
    mixed = any(
        p.get("code") not in (None, code)
        and any(k in p for k in ("user", "taken_at", "text_post_app_info", "caption"))
        for p in objects(doc.scripts)
    )
    coherent = primary and consistent(doc, candidate)
    if basis in ("label", "accessibility"):
        scope = doc.label_scope((owner, code), candidate, basis)
        if mixed or scope in ("other", "conflict"):
            withheld["viewReason"] = f"mixed_{basis}_{scope}"
            if basis == "label" and scope == "unbound" and source is not None:
                shape, value, checks = classify(source, doc, (owner, code), at, candidate)
                if coherent and value == candidate and expected == at:
                    return approved
                withheld["viewStructure"] = shape or "invalid"
                if checks is not None:
                    withheld["viewChecks"] = checks
            if scope != "target" or expected != at:
                return withheld
    if not coherent:
        return withheld
    if supported(source, doc, (owner, code), expected, candidate, basis, mixed):
        return approved
    # A single-record page can wrap its title and count in the same link,
    # just like the independently verified multi-record page above.
    if (
        basis == "label"
        and not mixed
        and scope == "unbound"
        and expected == at
        and verified_header(source, doc, (owner, code), at, candidate, combined_link=True)
    ):
        return approved
    return withheld


def parse(source, owner, code, expected, now, *, http=200):
    if http not in (200, 404, 410):
        raise OtherResponse
    if not source or not isinstance(source, str) or "\ufffd" in source:
        raise Unverified("html_invalid")
    doc = Page(source, track_links=code is not None)
    link = url(owner, code)
    if denial := error_signal(doc.scripts):
        if denial == "access_ambiguous":
            raise Unverified(denial)
        raise Limited(denial)
    text = " ".join(" ".join(doc.text + doc.labels).split())
    login_title = any(h.strip().casefold() in LOGIN_TITLES for h in doc.headings)
    signal = page_signal(link, text)
    notices = {kind for word in doc.text + doc.labels if (kind := notice(word))}
    caption = None
    if (signal or notices) and http == 200 and not any(notice(word) for word in doc.labels):
        try:
            caption = outside_caption(
                source, doc, owner, code, expected, lambda s: page_signal(link, s) or notice(s)
            )
        except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError):
            caption = None
    if signal and not caption and signal != "page_private":
        raise Limited(signal)
    # A generic page heading alone neither proves mandatory sign-in nor
    # confirms that a neighboring cached card is publicly accessible.
    if login_title:
        raise Unverified("access_ambiguous")
    try:
        same = all(target(location) == (owner, code) for location in doc.locations)
    except ValueError:
        same = False
    if not same:
        raise Unverified("location_mismatch")
    if doc.heading_stack:
        raise Unverified("html_invalid")
    reason = single_resource(source, doc, owner, code, expected)
    if signal and not caption and reason != "account_private":
        raise Limited(signal)
    if reason == "unknown" or (not caption and notices - {reason}):
        raise Unverified("access_ambiguous")
    if reason:
        return dict(status="error", itemReason=reason)
    if http != 200:
        raise OtherResponse
    if code is None:
        if not doc.locations:
            raise Unverified("location_mismatch")
        result = roots(doc, owner, now)
        if caption and not any(p["code"] == caption for p in result.get("posts", [])):
            if signal:
                raise Limited(signal)
            raise Unverified("access_ambiguous")
    else:
        result = detail(doc, owner, code, expected, now, source=source)
    codes = {code} if code else {p["code"] for p in result.get("posts", ())}
    if denial := resource_signal(doc.scripts, owner, codes):
        if denial == "private_flag":
            raise Limited(denial)
        raise Unverified(denial)
    if caption:
        result["captionSignal"] = True
    return result


def valid_job(job, *, scheduled=False):
    try:
        if handle(job["user"]) != job["user"]:
            return False
        if job.get("kind") == "profile":
            return not job.keys() - {"id", "kind", "user"}
        allowed = {"id", "kind", "user", "code", "at", "slot"}
        if scheduled:
            allowed.add("authorProof")
        if job.get("kind") != "views" or job.keys() - allowed:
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


def run(request, *, reader, clock=time.time, scheduled=False):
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
    held = set()
    for job in jobs:
        received_at = None
        owner, code = job["user"], job.get("code")
        row = dict(id=job["id"], user=owner, status="error")
        if valid_job(job, scheduled=scheduled) and (
            not scheduled or code is None or {"at", "slot"} <= job.keys()
        ):
            if code is not None:
                row["code"] = code
                if "at" in job:
                    row["at"] = job["at"]
            key = ("views", code) if code else ("profile", owner)
            if owner in held:
                row["itemReason"] = "account_held"
            elif key not in seen:
                seen.add(key)
                stage = "transport"
                http = None
                try:
                    link = url(owner, code)
                    source = reader(link, job) if scheduled else reader(link)
                    # Measure when the response was available, before any HTML
                    # and attribution work. Never replace a late observation
                    # with the scheduled timestamp.
                    received_at = int(clock() * 1000)
                    if isinstance(source, Received):
                        http, source = source.http, source.source
                    stage = "unverified"
                    row.update(
                        parse(
                            source,
                            owner,
                            code,
                            job.get("at"),
                            received_at,
                            http=http if http is not None else 200,
                        )
                    )
                    if row.get("itemReason") in ACCOUNT_ERRORS:
                        held.add(owner)
                except Expired:
                    raise
                except PostRedirect as exc:
                    if not scheduled or not code or stage != "transport":
                        raise
                    received_at = exc.observed
                    http = 302
                    row.update(itemReason="post_unavailable", redirectKind="author_profile")
                except SlotExpired as exc:
                    if not scheduled or not code or stage != "transport":
                        raise
                    received_at = exc.checked_at
                    row["itemReason"] = "slot_expired"
                except PreSendTransient:
                    row["itemReason"] = "pre_send_transient"
                except Limited as exc:
                    if exc.http is not None:
                        http = exc.http
                    row.update(status="limited", **exc.fields)
                except Unverified as exc:
                    if exc.http is not None:
                        http = exc.http
                    row.update(status="uncertain", stopReason=exc.reason, retryAfter="absent")
                    if exc.reason == "unverified" and exc.detail:
                        row["stopDetail"] = exc.detail
                    if (
                        isinstance(exc, OtherRedirect)
                        and exc.kind
                        and type(http) is int
                        and 300 <= http < 400
                        and scheduled
                    ):
                        row["redirectKind"] = exc.kind
                except Exception:
                    # Unknown access, malformed HTML and transport failures all halt the batch.
                    row.update(status="uncertain", stopReason=stage, retryAfter="absent")
                    if stage == "unverified":
                        row["stopDetail"] = "schema_changed"
                if (
                    row["status"] in ("limited", "uncertain", "error")
                    and type(http) is int
                    and 100 <= http <= 599
                ):
                    row["httpStatus"] = http
        row["observedAt"] = received_at if received_at is not None else int(clock() * 1000)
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
