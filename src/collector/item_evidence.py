"""Narrow evidence for excluding a single resource or verifying a caption.

Only inspect the existing response. A generic error page, an HTTP status, and a
string in a post are insufficient to establish the scope of an access failure.
"""

from __future__ import annotations

from datetime import datetime

from .access_evidence import EMBEDDED_FIELDS, evidence_objects
from .detail_header import clean, inside, link_key, unsafe
from .model import target
from .parse import dict_or, objects, owner_of, relation
from .post_fields import sponsored
from .view_structure import Layout
from .visibility import hidden_evidence

# An exact, independent heading must agree with machine-readable target data.
NOTICES = {
    "account_private": {
        "this profile is private",
        "this account is private",
        "비공개 계정",
        "비공개 프로필",
        "비공개 프로필입니다",
        "비공개 계정입니다",
        "이 계정은 비공개입니다",
        "이 프로필은 비공개입니다",
    },
    "account_unavailable": {
        "this account isn't available",
        "this account is unavailable",
        "this profile isn't available",
        "this profile is unavailable",
        "이 계정을 이용할 수 없습니다",
        "이 프로필을 이용할 수 없습니다",
    },
    "post_deleted": {
        "this post has been deleted",
        "this thread has been deleted",
        "이 게시물은 삭제되었습니다",
        "삭제된 게시물입니다",
    },
    "post_unavailable": {
        "this post isn't available",
        "this post is unavailable",
        "this thread isn't available",
        "this thread is unavailable",
        "이 게시물을 이용할 수 없습니다",
        "이 게시물을 사용할 수 없습니다",
    },
}
GENERIC = {
    "something went wrong",
    "this content isn't available",
    "this content isn't available right now",
    "this content is unavailable",
    "일시적인 오류가 발생했습니다",
    "이 콘텐츠를 이용할 수 없습니다",
    "page not found",
    "this page isn't available",
    "this page isn't available right now",
    "이 페이지를 이용할 수 없습니다",
    "페이지를 이용할 수 없습니다",
}
NOTICE_KINDS = {text: reason for reason, variants in NOTICES.items() for text in variants}


def normalized(value):
    return clean(value).casefold().replace("’", "'").removesuffix(".")


def notice(value):
    text = normalized(value)
    if text in GENERIC:
        return "unknown"
    return NOTICE_KINDS.get(text)


def exact_page(doc, expected):
    return (
        not doc.has_base
        and not doc.bad_links
        and doc.active_link is None
        and len(doc.locations) == 2
        and all(target(doc.meta.get(k)) == expected for k in ("canonical", "og:url"))
    )


def _heading(layout):
    headings = [n for n in layout.elements if n.heading() and n.end > n.start]
    found = [
        (n, reason) for n in headings if (reason := notice(" ".join(layout.words[n.start : n.end])))
    ]
    if not found:
        return None
    if len(found) != 1 or len(headings) != 1 or layout.ambiguous:
        return "unknown"
    node, reason = found[0]
    if (
        any(unsafe(n) or n.card() or n.tag == "a" for n in node.lineage())
        or hidden_evidence(layout, [node, *layout.parents[node.start : node.end]])
        or any(n.card() or n.tag in {"form", "dialog", "time"} for n in layout.elements)
        or any(
            unsafe(n) for child in layout.parents[node.start : node.end] for n in child.lineage()
        )
    ):
        return "unknown"
    return reason


def identity_matches(post, owner, expected_at):
    return (
        owner_of(post.get("user")) == owner
        and type(post.get("taken_at")) is int
        and post["taken_at"] * 1000 == expected_at
    )


def _positive(obj, *keys):
    flags = [obj[k] for k in keys if k in obj]
    return bool(flags) and all(flag is True for flag in flags)


def _blocked(obj):
    return any(obj.get(k) for k in ("is_deleted", "is_unavailable"))


def single_resource(source, doc, owner, code, expected_at):
    """Return a fixed reason, 'unknown' on conflicting evidence or None."""
    if not any(notice(value) for value in doc.headings):
        return None
    layout = Layout(source, doc.text)
    reason = _heading(layout)
    if reason in (None, "unknown"):
        return reason
    if not exact_page(doc, (owner, code)) or (code and expected_at is None):
        return "unknown"

    authors = []
    matches = []
    for obj in objects(doc.scripts):
        if owner_of(obj) == owner:
            authors.append(obj)
        if obj.get("code") == code and code is not None and "user" not in obj:
            return "unknown"
        if "code" in obj and "user" in obj:
            if (
                code is None
                or obj.get("code") != code
                or not identity_matches(obj, owner, expected_at)
            ):
                return "unknown"
            info = dict_or(obj.get("text_post_app_info"))
            if (
                obj.get("caption")
                or sponsored(obj)
                or _blocked(info)
                or any(
                    part.get(k)
                    for part in (obj, info)
                    for k in ("is_private", "text_post_app_is_private")
                )
                or any(
                    part.get(k) is not None
                    for part in (obj, info)
                    for k in ("public_view_count", "view_count")
                )
                or any(part.get("reposted_post") is not None for part in (obj, info))
                or relation(obj, owner, set()) in ("reply", "reply_unknown", "self_reply")
            ):
                return "unknown"
            matches.append(obj)
    if not authors or (code and not matches):
        return "unknown"
    if not any(
        (obj.get("code") == code if code else owner_of(obj) == owner)
        for obj in evidence_objects(doc.scripts, omit=EMBEDDED_FIELDS)
    ):
        return "unknown"
    private = ("is_private", "text_post_app_is_private")
    if reason == "account_private":
        if all(_positive(a, *private) and not _blocked(a) for a in authors) and not any(
            _blocked(p) for p in matches
        ):
            return reason
        return "unknown"
    if any(a.get(k) for a in authors for k in private):
        return "unknown"
    if reason == "account_unavailable":
        if all(
            a.get("is_unavailable") is True or a.get("is_deleted") is True for a in authors
        ) and not any(_blocked(p) for p in matches):
            return reason
        return "unknown"
    if not matches or any(_blocked(a) for a in authors):
        return "unknown"
    key = "is_deleted" if reason == "post_deleted" else "is_unavailable"
    alternate = "is_unavailable" if key == "is_deleted" else "is_deleted"
    if all(p.get(key) is True and not p.get(alternate) for p in matches):
        return reason
    return "unknown"


def _owned_word(layout, index, owner, key, at):
    node = layout.parents[index]
    if node.tag not in {"p", "span", "div", "bdi"} or node.start != index or node.end != index + 1:
        return False
    cards = [n for n in node.lineage() if n.tag == "article" or n.attrs.get("role") == "article"]
    if len(cards) != 1 or any(
        unsafe(n) or n.heading() or n.tag in {"a", "blockquote", "time"} for n in node.lineage()
    ):
        return False
    card = cards[0]
    links, times = [], []
    for n in layout.elements:
        if not inside(n, card):
            continue
        if n is not card and (n.card() or n.tag in {"form", "dialog"}):
            return False
        if n.tag == "a":
            links.append(n)
        elif n.tag == "time":
            times.append(n)
    if len(times) != 1 or len(links) != 2:
        return False
    author, permalink = links
    if (
        link_key(author) != (owner, None)
        or link_key(permalink) != (owner, key)
        or not inside(times[0], permalink)
        or not author.end <= permalink.start <= permalink.end <= index
        or any(unsafe(n) for el in [*links, *times] for n in el.lineage())
        or hidden_evidence(layout, [node, *links, *times])
    ):
        return False
    stamp = datetime.fromisoformat(times[0].attrs.get("datetime") or "")
    return stamp.tzinfo is not None and stamp.timestamp() * 1000 == at


def outside_caption(source, doc, owner, code, expected_at, signal):
    """Exclude just one independently verified word range, never controls or labels."""
    if not exact_page(doc, (owner, code)) or (code and expected_at is None):
        return False
    indices = [i for i, word in enumerate(doc.text) if signal(clean(word))]
    if len(indices) != 1:
        return False
    i = indices[0]
    body = clean(doc.text[i])
    # Leave the rest intact, including all accessibility labels.
    rest = clean(" ".join(doc.text[:i] + doc.text[i + 1 :] + doc.labels))
    if signal(rest):
        return False
    matches = []
    for post in objects(doc.scripts):
        text = dict_or(post.get("caption")).get("text")
        if not isinstance(text, str) or clean(text) != body:
            continue
        matches.append(post)
    if len(matches) != 1:
        return False
    post = matches[0]
    if not any(obj is post for obj in evidence_objects(doc.scripts, omit=EMBEDDED_FIELDS)):
        return False
    key = post.get("code")
    when = post.get("taken_at")
    if not key or type(when) is not int or (code and key != code):
        return False
    at = when * 1000
    author = dict_or(post.get("user"))
    info = dict_or(post.get("text_post_app_info"))
    if (
        not identity_matches(post, owner, expected_at if code else at)
        or author.get("is_private") is not False
        or author.get("text_post_app_is_private")
        or _blocked(post)
        or _blocked(author)
        or sponsored(post)
        or _blocked(info)
        or post.get("reposted_post") is not None
        or info.get("is_reply") is not False
        or info.get("reposted_post") is not None
        or relation(post, owner, set()) != "original"
    ):
        return False
    layout = Layout(source, doc.text)
    if (
        layout.ambiguous
        or any(
            n.tag in {"form", "dialog", "iframe"}
            or n.attrs.get("role") in {"alert", "dialog", "alertdialog"}
            for n in layout.elements
        )
        or not _owned_word(layout, i, owner, key, at)
    ):
        return False
    return key
