"""Cross-check visible metrics before admitting a public detail observation."""

from __future__ import annotations

from datetime import datetime

from .detail_header import caption, clean, inside, link_key, standalone, unsafe
from .item_evidence import exact_page
from .parse import dict_or, display_values, objects
from .view_structure import Layout, script_position
from .visibility import hidden_evidence

DESCRIPTIONS = ("description", "og:description", "twitter:description", "og:title")


def sponsored(post):
    return any(
        p.get(key)
        for p in (post, dict_or(post.get("text_post_app_info")))
        for key in ("is_ad", "is_sponsored", "is_promoted")
    )


def primary_record(doc, code, matches):
    return not any(sponsored(p) for p in matches) and script_position(doc.scripts, code) != "nested"


def consistent(doc, candidate):
    """A caption or a different channel cannot substantiate a display number."""
    for post in objects(doc.scripts):
        body = dict_or(post.get("caption")).get("text")
        if isinstance(body, str) and any(n == candidate[0] for n, _ in display_values(body)):
            return False
    for text in (*doc.descriptions, *doc.labels, " ".join(doc.text)):
        if display_values(text) - {candidate}:
            return False
    return True


def _source(layout, basis, candidate):
    if basis == "accessibility":
        nodes = [n for n in layout.elements if display_values(n.attrs.get("aria-label") or "")]
        if len(nodes) != 1 or not standalone(nodes[0].attrs["aria-label"], candidate):
            return None
        return nodes[0]
    # A sentence containing a matching substring is not a standalone metric.
    nodes = [(i, word) for i, word in enumerate(layout.words) if display_values(word)]
    if len(nodes) != 1 or not standalone(nodes[0][1], candidate):
        return None
    pos = nodes[0][0]
    node = layout.parents[pos]
    if node.start != pos or node.end != pos + 1:
        return None
    return node


def _owned_link(layout, node, doc, expected, at):
    """A permalink alone can be a recommendation. Require the target article too."""
    if not exact_page(doc, expected) or not at:
        return False
    parent_link = next((n for n in node.lineage() if n.tag == "a"), None)
    cards = [n for n in node.lineage() if n.card()]
    if not parent_link or link_key(parent_link) != expected or len(cards) != 1:
        return False
    card = cards[0]
    if card.tag != "article" and card.attrs.get("role") != "article":
        return False
    body = caption(doc, expected[1])
    if not body:
        return False
    indices = [i for i, w in enumerate(layout.words) if clean(w) == body]
    if len(indices) != 1 or not card.start <= indices[0] < card.end:
        return False
    body_node = layout.parents[indices[0]]
    if inside(body_node, parent_link) or inside(node, body_node):
        return False
    author, times = [], []
    for n in layout.elements:
        if n is card:
            continue
        if n.card() and (inside(n, card) or n.start < card.start):
            return False
        if n.tag == "a" and n.start < card.start:
            link = link_key(n)
            if link and link[1] and link != expected:
                return False
        if not inside(n, card):
            continue
        if n.tag == "time":
            times.append(n)
        if n.tag == "a":
            link = link_key(n)
            if link == (expected[0], None):
                author.append(n)
            elif link != expected:
                return False
    if len(times) != 1 or len(author) != 1:
        return False
    stamp = times[0]
    date_link = next((n for n in stamp.lineage() if n.tag == "a"), None)
    if not date_link or date_link is parent_link or link_key(date_link) != expected:
        return False
    when = datetime.fromisoformat(stamp.attrs.get("datetime") or "")
    if not when.tzinfo or when.timestamp() * 1000 != at:
        return False
    if not (author[0].end <= date_link.start <= date_link.end <= indices[0] < parent_link.start):
        return False
    proof = [body_node, node, stamp, author[0]]
    return not any(unsafe(n) for part in proof for n in part.lineage()) and not hidden_evidence(
        layout, proof
    )


def supported(source, doc, expected, at, candidate, basis, mixed):
    """Confirm a lone UI value or a metric explicitly tied to the target card."""
    if not source or doc.bad_links or doc.active_link is not None or doc.has_base:
        return False
    if basis == "description":
        labels = [v for v in doc.descriptions if display_values(v)]
        return bool(labels) and all(standalone(v, candidate) for v in labels) and not mixed
    try:
        layout = Layout(source, doc.text)
        if layout.ambiguous:
            return False
        node = _source(layout, basis, candidate)
        if node is None or any(
            unsafe(n) or n.tag in {"pre", "code", "blockquote", "textarea", "q"}
            for n in node.lineage()
        ):
            return False
        if hidden_evidence(layout, [node]):
            return False
        if mixed or any(n.card() for n in node.lineage()):
            return _owned_link(layout, node, doc, expected, at)
        for n in layout.elements:
            if n.tag == "a":
                link = link_key(n)
                if (link and link[1] and link != expected) or (
                    inside(node, n) and link != expected
                ):
                    return False
        return True
    except (KeyError, IndexError, ValueError, TypeError, OverflowError, RecursionError):
        return False
