"""Verify a page-level metric when the requested post is linked on both sides."""

from __future__ import annotations

from datetime import datetime

from .detail_header import (
    TITLES,
    UNSAFE,
    body_nodes,
    caption,
    harmless,
    hidden_rule,
    inside,
    link_key,
    unsafe,
)
from .parse import PATTERNS, display_values


def _heading(layout, expected, start, end):
    headings = [
        n
        for n in layout.elements
        if n.heading() and n.end == n.start + 1 and layout.words[n.start].casefold() in TITLES
    ]
    if len(headings) != 1 or headings[0].end != start:
        return False
    title, value = layout.parents[start - 1], layout.parents[start]
    if not inside(title, headings[0]) or inside(value, headings[0]):
        return False
    # A text node must stand on its own or share a container with just the
    # page title. No requirement on sibling wrappers or non-text controls.
    if value.start not in (start - 1, start) or value.end != end:
        return False
    for node in (title, value):
        for ancestor in node.lineage():
            if (
                ancestor.card()
                or unsafe(ancestor)
                or ancestor.tag in {"p", "pre", "code", "figcaption"}
            ):
                return False
            if ancestor.tag == "a" and link_key(ancestor) != expected:
                return False
    return True


def _card(node):
    return next((parent for parent in node.lineage() if parent.card()), None)


def _dated_link(layout, expected, at, end):
    # A date link may also contain a separator or another UI text node.
    # Never correlate a loose timestamp with an adjacent, unrelated link.
    stamp = next((n for n in layout.elements if n.tag == "time"), None)
    if stamp is None or stamp.start < end:
        return None
    link = next((p for p in stamp.lineage() if p.tag == "a"), None)
    if link is None or link_key(link) != expected or link.start < end:
        return None
    when = datetime.fromisoformat(stamp.attrs.get("datetime") or "")
    if when.tzinfo is None or when.timestamp() * 1000 != at:
        return None
    return link, stamp


def _one_post(layout, expected, owner, stamp, body, start, end):
    # Check actual card boundaries when present. Wrappers without semantics
    # need not line up, but the evidence cannot cross another article.
    card = _card(stamp)
    if _card(owner) is not card or _card(body) is not card:
        return False
    if card and (card.start < end or _card(card.parent) is not None):
        return False
    if any(UNSAFE.search(word) for word in layout.words[end : body.start]):
        return False
    for n in layout.elements:
        if n.card() and n is not card and n.start < body.end and not harmless(n):
            return False
        if n.tag == "time" and n is not stamp:
            anchor = next((p for p in n.lineage() if p.tag == "a"), None)
            if (
                n.start < body.end
                or (anchor and link_key(anchor) == expected)
                or (card and inside(n, card))
            ):
                return False
        if n.tag != "a":
            continue
        key = link_key(n)
        if not key:
            if n.start < body.end and "/post/" in (n.attrs.get("href") or ""):
                return False
            continue
        if not key[1]:
            if end <= n.start < body.end and key[0] != expected[0]:
                return False
            continue
        if key != expected:
            if n.start < body.end or (card and inside(n, card)):
                return False
            continue
        if n.start < start or n.end <= start:
            # Earlier self links qualify only when empty or when
            # wrapping the dedicated title, with or without the metric.
            if n.start != n.end and (n.start != start - 1 or n.end not in (start, end)):
                return False
            if any(unsafe(p) and p.tag != "nav" for p in n.lineage()):
                return False
        elif n.start < end or _card(n) is not card or n.start >= body.end:
            return False
    return True


def corroborated(layout, doc, expected, at, start, end, candidate, signals):
    """Called only for the unique unbound heading label, after normal checks."""
    if (
        not signals
        or signals[:2] != ["layout_ok", "meta_both"]
        or signals[4:]
        != ["prior_same", "first_same", "date_link", "author_ok", "body_ok", "root_explicit"]
    ):
        return False
    if not _heading(layout, expected, start, end):
        return False
    label = layout.words[start]
    if (
        not any(pattern.fullmatch(label) for pattern in PATTERNS)
        or display_values(label) != {candidate}
        or any(display_values(text) for text in doc.labels)
    ):
        return False
    text = caption(doc, expected[1])
    identity = _dated_link(layout, expected, at, end)
    if not text or not identity:
        return False
    link, stamp = identity
    owners = [
        n
        for n in layout.elements
        if n.tag == "a"
        and end <= n.start
        and n.end <= link.start
        and link_key(n) == (expected[0], None)
        and "".join(layout.words[n.start : n.end]).strip().lower().removeprefix("@") == expected[0]
    ]
    bodies = list(body_nodes(layout, text))
    if len(owners) != 1 or len({(n.start, n.end) for n in bodies}) != 1:
        return False
    owner, body = owners[0], bodies[-1]
    if body.start < link.end or any(p.tag == "a" for p in body.lineage()):
        return False
    proof = [
        owner,
        stamp,
        body,
        *layout.parents[owner.start : owner.end],
        *layout.parents[body.start : body.end],
    ]
    if any(unsafe(p) for n in proof for p in n.lineage()):
        return False
    if hidden_rule(layout, [*proof, layout.parents[start - 1], layout.parents[start]]):
        return False
    return _one_post(layout, expected, owner, stamp, body, start, end)
