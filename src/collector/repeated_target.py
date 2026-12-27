"""Verify a page-level metric when the requested post is linked on both sides."""

from __future__ import annotations

from datetime import datetime

from .detail_header import (
    TITLES,
    UNSAFE,
    body_nodes,
    caption,
    clean,
    harmless,
    inside,
    link_key,
    unsafe,
)
from .parse import PATTERNS, dict_or, display_values, objects
from .visibility import hidden_evidence


def _unsafe_header(node, start, end):
    # Only an isolated title/metric control can have an interactive role.
    control = (
        node.attrs.get("role") == "button"
        and node.tag in {"div", "span", "button", "a"}
        and start - 1 <= node.start < node.end <= end
        and not node.attrs.get("aria-haspopup")
        and not node.attrs.get("aria-controls")
    )
    return unsafe(node, title_control=control)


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
                or _unsafe_header(ancestor, start, end)
                or ancestor.tag in {"p", "pre", "code", "figcaption"}
            ):
                return False
            if ancestor.tag == "a" and link_key(ancestor) != expected:
                return False
    return True


def _card(node):
    return next((parent for parent in node.lineage() if parent.card()), None)


def _contradiction(layout, doc, expected, stamp, link):
    # Do not require a positive DOM caption match. A different known post's
    # caption or a sponsorship marker in the same card is still a veto.
    foreign = set()
    for post in objects(doc.scripts):
        text = dict_or(post.get("caption")).get("text")
        if post.get("code") not in (None, expected[1]) and isinstance(text, str):
            foreign.add(clean(text))
    card = _card(stamp)
    stop = card.end if card else len(layout.words)
    for i in range(link.end, stop):
        node = layout.parents[i]
        if _card(node) is not card or any(n.tag == "a" for n in node.lineage()):
            break
        text = clean(layout.words[i])
        if text in foreign or UNSAFE.fullmatch(text):
            return True
    return False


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


def _one_post(layout, expected, owner, stamp, link, body, start, end):
    # Check actual card boundaries when present. Wrappers without semantics
    # need not line up, but the evidence cannot cross another article.
    card = _card(stamp)
    if _card(owner) is not card or (body is not None and _card(body) is not card):
        return False
    if card and (card.start < end or _card(card.parent) is not None):
        return False
    # A full caption match is optional. Block contradictory evidence if
    # present; otherwise the verified interval ends at the date.
    cutoff = body.end if body is not None else link.end
    limit = body.start if body is not None else link.end
    if any(UNSAFE.search(word) for word in layout.words[end:limit]):
        return False
    for n in layout.elements:
        if n.card() and n is not card and n.start < cutoff and not harmless(n):
            return False
        if n.tag == "time" and n is not stamp:
            anchor = next((p for p in n.lineage() if p.tag == "a"), None)
            if (
                n.start < cutoff
                or (anchor and link_key(anchor) == expected)
                or (card and inside(n, card))
            ):
                return False
        if n.tag != "a":
            continue
        key = link_key(n)
        if not key:
            if n.start < cutoff and "/post/" in (n.attrs.get("href") or ""):
                return False
            continue
        if not key[1]:
            if end <= n.start < cutoff and key[0] != expected[0]:
                return False
            continue
        if key != expected:
            if n.start < cutoff or (card and inside(n, card)):
                return False
            continue
        if n.start < start or n.end <= start:
            # Earlier self links qualify only when empty or when
            # wrapping the dedicated title, with or without the metric.
            if n.start != n.end and (n.start != start - 1 or n.end not in (start, end)):
                return False
            if any(_unsafe_header(p, start, end) and p.tag != "nav" for p in n.lineage()):
                return False
        elif n.start < end or _card(n) is not card or (n is not link and n.start >= cutoff):
            return False
    return True


def corroborated(layout, doc, expected, at, start, end, candidate, signals):
    """Called only for the unique unbound heading label, after normal checks."""
    if (
        not signals
        or signals[:2] != ["layout_ok", "meta_both"]
        or signals[4:8] != ["prior_same", "first_same", "date_link", "author_ok"]
        or signals[8] not in {"body_ok", "body_other"}
        or signals[9] != "root_explicit"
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
    if len(owners) != 1:
        return False
    owner = owners[0]
    proof = [owner, stamp, *layout.parents[owner.start : owner.end]]
    body = None
    if signals[8] == "body_ok":
        body = list(body_nodes(layout, text))[-1]
        if body.start < link.end or any(p.tag == "a" for p in body.lineage()):
            return False
        proof.extend([body, *layout.parents[body.start : body.end]])
    elif _contradiction(layout, doc, expected, stamp, link):
        return False
    if any(unsafe(p) for n in proof for p in n.lineage()):
        return False
    if hidden_evidence(layout, [*proof, layout.parents[start - 1], layout.parents[start]]):
        return False
    return _one_post(layout, expected, owner, stamp, link, body, start, end)
