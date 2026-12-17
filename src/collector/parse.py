"""Read only the returned document. Unknown fields stay absent."""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from .model import CODE, HOSTS, NUMBER, handle, integer, parse_number, target, url


class Document(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.scripts = []
        self.meta = {}
        self.text = []
        self.labels = []
        self.mode = None
        self.buf = []
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("aria-label"):
            self.labels.append(a["aria-label"])
        if tag == "meta":
            self.meta[a.get("property") or a.get("name")] = a.get("content") or ""
        if tag == "link" and a.get("rel") == "canonical":
            self.meta["canonical"] = a.get("href") or ""
        if tag in ("script", "style", "noscript"):
            self.mode = tag
            self.buf = []

    def handle_endtag(self, tag):
        if self.mode != tag:
            return
        if tag == "script":
            payload = "".join(self.buf).strip()
            if payload.startswith(("{", "[")):
                try:
                    self.scripts.append(json.loads(payload))
                except (ValueError, RecursionError):
                    pass
        self.mode = None

    def handle_data(self, data):
        if self.mode:
            self.buf.append(data)
        elif data.strip():
            self.text.append(data.strip())


def objects(root):
    stack = [root]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            yield o
            stack.extend(reversed(list(o.values())))
        elif isinstance(o, list):
            stack.extend(reversed(o))


def first(*items):
    return next((x for x in items if x is not None), None)


def owner_of(x):
    if isinstance(x, dict):
        try:
            return handle(x.get("username"))
        except ValueError:
            pass
    return None


def safe_link(raw):
    if not isinstance(raw, str):
        return None
    try:
        u = urlsplit(raw)
        if u.scheme in ("http", "https") and u.hostname and not u.username and not u.password:
            return u._replace(query="", fragment="").geturl()[:512]
    except ValueError:
        pass
    return None


def dict_or(x):
    return x if isinstance(x, dict) else {}


def values(post):
    extra = dict_or(post.get("text_post_app_info"))
    specs = {
        "likes": "like_count",
        "replies": "direct_reply_count",
        "reposts": "repost_count",
        "quotes": "quote_count",
        "reshares": "reshare_count",
        "shares": "share_count",
    }
    out = {}
    for field, key in specs.items():
        n = first(integer(post.get(key)), integer(extra.get(key)))
        if n is not None:
            out[field] = n
    return out


def photo_info(post):
    count = post.get("carousel_media_count")
    media = post.get("carousel_media")
    if not isinstance(media, list):
        media = [post]
    images = videos = 0
    for entry in media:
        if not isinstance(entry, dict):
            continue
        if entry.get("video_versions"):
            videos += 1
        elif dict_or(entry.get("image_versions2")).get("candidates"):
            images += 1
    return {
        "attachments": max(images + videos, integer(count) or 0),
        "images": images,
        "videos": videos,
    }


def relation(post, owner, mine):
    ap = dict_or(post.get("text_post_app_info"))
    parent = first(ap.get("reply_to_post_id"), post.get("reply_to_post_id"))
    user = first(
        owner_of(ap.get("reply_to_author")), owner_of(dict_or(ap.get("reply_to_post")).get("user"))
    )
    if parent is not None or user or ap.get("is_reply") is True or post.get("is_reply") is True:
        if user:
            return "self_reply" if user == owner else "reply"
        key = str(parent).split("_")[0]
        return "self_reply" if key in mine else "reply_unknown"
    if (
        ap.get("is_reply") is False
        or post.get("is_reply") is False
        or "reply_to_post_id" in ap
        or "reply_to_post_id" in post
    ):
        return "original"
    return "unknown"


def profile(source, owner, links=(), header=None):
    owner = handle(owner)
    doc = Document(source)
    head = header or {}
    result = {"user": owner, "posts": []}
    users = []
    by_code = {}
    mine = set()
    for o in objects(doc.scripts):
        if owner_of(o) == owner:
            users.append(o)
        if (
            owner_of(o.get("user")) != owner
            or not isinstance(o.get("code"), str)
            or not CODE.fullmatch(o["code"])
        ):
            continue
        if dict_or(o.get("text_post_app_info")).get("reposted_post"):
            continue
        for k in ["pk", "id", "code"]:
            if o.get(k):
                mine.add(str(o[k]).split("_")[0])
        code = o["code"]
        if code not in by_code or len(o) > len(by_code[code]):
            by_code[code] = o
    for k, field in [
        ("full_name", "name"),
        ("biography", "bio"),
        ("follower_count", "followers"),
        ("bio_link", "link"),
    ]:
        v = first(*(x.get(k) for x in users if x.get(k) not in [None, ""]), head.get(field))
        if field == "followers":
            v = integer(v)
        elif field == "link":
            v = safe_link(v)
        elif not isinstance(v, str):
            v = None
        if v is not None:
            result[field] = v
    if head.get("approx") and not any(integer(x.get("follower_count")) is not None for x in users):
        result["approx"] = True
    result["photo_present"] = bool(
        head.get("photo") or any(x.get("profile_pic_url") for x in users)
    )
    for code, post in by_code.items():
        row = {
            "code": code,
            "user": owner,
            "url": url(owner, code),
            "kind": relation(post, owner, mine),
            **values(post),
            **photo_info(post),
        }
        caption = dict_or(post.get("caption")).get("text")
        if isinstance(caption, str):
            row["text"] = caption
        if integer(post.get("taken_at")):
            row["at"] = int(post["taken_at"]) * 1000
        result["posts"].append(row)
    for href in links:
        try:
            u, code = target(href)
        except ValueError:
            continue
        if u == owner and code and code not in by_code:
            by_code[code] = None
            result["posts"].append(
                {"user": u, "code": code, "url": url(u, code), "kind": "unknown"}
            )
    return result


PATTERNS = [
    re.compile(r"(?<![\w.,])(" + NUMBER + r")\s+views?\b", re.I),
    re.compile(r"(?<!\w)조회(?:수)?\s*[:：]?\s*(" + NUMBER + r")(?![\d,.a-zA-Z])"),
    re.compile(r"(?<![\w.,])(" + NUMBER + r")\s*(?:회\s*)?조회(?!수)"),
]


def display_values(text):
    return {parsed for p in PATTERNS for item in p.findall(text) if (parsed := parse_number(item))}


def location_issue(raw):
    """Return a fixed shape label only. Never accept or follow an invalid link."""
    try:
        parts = urlsplit(raw)
        if not parts.netloc and not parts.scheme and parts.path.startswith("/"):
            return "relative_location"
        if parts.scheme == "https" and parts.netloc.lower() in HOSTS:
            path = parts.path.strip("/")
            if not path:
                return "root_location"
            if path.startswith("t/"):
                return "short_location"
            if "/post/" in path and len(path.split("/")) > 3:
                return "suffix_location"
            return "other_location"
    except ValueError:
        pass
    return "invalid_location"


def metrics(source, owner, code, visible=None, *, initial=None):
    # The static reader already parsed this document to check the response state.
    doc = source if isinstance(source, Document) else Document(source)
    owner = handle(owner)
    expected = (owner, code)
    result = {"user": owner, "code": code, "url": url(owner, code)}
    original = doc
    if initial and initial != source:
        original = initial if isinstance(initial, Document) else Document(initial)
    docs = [doc] if original is doc else [doc, original]
    for current in docs:
        for k in ["canonical", "og:url"]:
            if current.meta.get(k):
                try:
                    match = target(current.meta[k])
                except ValueError:
                    match = None
                if match != expected:
                    if match is None:
                        reason = location_issue(current.meta[k])
                    elif match[1] is None:
                        reason = "profile_location"
                    elif match[1] != code:
                        reason = "different_key"
                    else:
                        reason = "different_owner"
                    return {**result, "status": "mismatch", "issue": reason}
    counts = set()
    captions = set()
    matched = False
    conflicting = False
    for o in objects([d.scripts for d in reversed(docs)]):
        caption = dict_or(o.get("caption")).get("text")
        if isinstance(caption, str):
            captions.update(display_values(caption))
        if o.get("code") != code:
            continue
        if owner_of(o.get("user")) not in (None, owner):
            conflicting = True
            continue
        matched = matched or owner_of(o.get("user")) == owner
        result.update(values(o))
        for fields in [o, dict_or(o.get("text_post_app_info"))]:
            for k in ["public_view_count", "view_count"]:
                if (v := integer(fields.get(k))) is not None:
                    counts.add(v)
    if conflicting:
        return {**result, "status": "mismatch", "issue": "conflicting_record"}
    if len(counts) > 1:
        return {**result, "status": "ambiguous"}
    if counts:
        return {
            **result,
            "status": "ok",
            "views": counts.pop(),
            "approx": False,
            "basis": "matched_id",
        }
    # A literal count in an author's text is not a measurement. Never scan
    # arbitrary embedded JSON for labels belonging to other posts.
    if (
        initial is not None
        and not matched
        and not any(d.meta.get(k) for d in docs for k in ("canonical", "og:url"))
    ):
        return {**result, "status": "unverified"}
    for field, texts in [
        (
            "description",
            [
                d.meta.get(k, "")
                for d in docs
                for k in ("description", "og:description", "twitter:description", "og:title")
            ],
        ),
        ("accessibility", [label for d in docs for label in d.labels]),
        ("label", [visible] if visible is not None else [" ".join(doc.text)]),
        ("document", [" ".join(original.text)]),
    ]:
        matches = {m for text in texts for m in display_values(text)} - captions
        if len(matches) > 1:
            return {**result, "status": "ambiguous"}
        if matches:
            v, approx = matches.pop()
            return {**result, "status": "ok", "views": v, "approx": approx, "basis": field}
    return {**result, "status": "missing"}
