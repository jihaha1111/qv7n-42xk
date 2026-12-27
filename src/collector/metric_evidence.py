"""Cross-check visible metrics before admitting a public detail observation."""

from __future__ import annotations

import re
from datetime import datetime

from .detail_header import TITLES, caption, clean, inside, link_key, standalone, unsafe
from .item_evidence import exact_page
from .model import MULT, ORIGIN, target
from .parse import PATTERNS, dict_or, display_values, objects
from .post_fields import sponsored
from .view_structure import Layout, classify, script_position
from .visibility import hidden_evidence

DESCRIPTIONS = ("description", "og:description", "twitter:description", "og:title")


def primary_record(doc, code, matches):
    return not any(sponsored(p) for p in matches) and script_position(doc.scripts, code) != "nested"


def _compatible_label(value, count):
    """Check a known exact count against a display. Never infer an exact value."""
    for other, approx in display_values(value):
        if other == count:
            continue
        if not approx or not count or not other:
            return False
        token = next((m.group(1) for p in PATTERNS if (m := p.search(value))), "")
        if not token or not (scale := MULT.get(token[-1].lower())):
            return False
        decimals = len(token[:-1].strip().partition(".")[2])
        diff = (count - other) * 10**decimals
        # Reject when neither rounding to nearest nor truncating to the
        # displayed place can account for the discrepancy.
        if 2 * diff < -scale or diff >= scale:
            return False
    return True


def linked_dispute(doc, expected, count):
    """A separate standalone metric inside the same permalink can refute a count."""
    for href, start, end, first, last in doc.links:
        if not href:
            continue
        try:
            key = target(ORIGIN + href if href.startswith("/") and not doc.has_base else href)
        except ValueError:
            continue
        if key != expected:
            continue
        for value in (" ".join(doc.text[start:end]), *doc.labels[first:last]):
            if standalone(value) and not _compatible_label(value, count):
                return True
    return False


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


def verified_header(source, doc, expected, at, candidate, *, combined_link=False):
    if not source or at is None or not any(t.casefold() in TITLES for t in doc.text):
        return False
    if not exact_page(doc, expected):
        return False
    if combined_link:
        # This exception is only for a single self link with exactly two
        # text nodes. It must not override other negative visibility checks.
        found = 0
        for href, start, end, _, _ in doc.links:
            if not href or end - start != 2 or doc.text[start].casefold() not in TITLES:
                continue
            try:
                key = target(ORIGIN + href if href.startswith("/") else href)
            except ValueError:
                continue
            if key == expected and standalone(doc.text[start + 1], candidate):
                found += 1
        if found != 1:
            return False
    _, verified, _ = classify(source, doc, expected, at, candidate)
    return verified == candidate


def header_dispute(source, doc, expected, at, count):
    """A separately proven page heading can refute a stale structured count."""
    if not any(t.casefold() in TITLES for t in doc.text):
        return False
    text = " ".join(doc.text)
    observed = display_values(text)
    if len(observed) != 1 or _compatible_label(text, count):
        return False
    candidate = observed.pop()
    # Apply the same independent header, author, date and permalink checks
    # used for a display-only value. No arbitrary text can supply a count.
    return consistent(doc, candidate) and verified_header(source, doc, expected, at, candidate)


def _source(layout, basis, candidate):
    if basis == "accessibility":
        nodes = [n for n in layout.elements if display_values(n.attrs.get("aria-label") or "")]
        if len(nodes) != 1 or not standalone(nodes[0].attrs["aria-label"], candidate):
            return None
        return nodes[0]
    # A sentence containing a matching substring is not a standalone metric.
    nodes = [(i, word) for i, word in enumerate(layout.words) if display_values(word)]
    if not nodes:
        # A split label requires a closed, dedicated metric link. Its card
        # still has to pass the same independent proof as an unsplit label.
        links = [
            n
            for n in layout.elements
            if n.tag == "a"
            and 2 <= n.end - n.start <= 4
            and standalone(" ".join(layout.words[n.start : n.end]), candidate)
        ]
        if len(links) != 1:
            return None
        link = links[0]
        pieces = [n for n in layout.elements if n is not link and inside(n, link)]
        if any(
            n.tag not in {"span", "bdi", "strong", "b"}
            or unsafe(n)
            or n.card()
            or n.heading()
            or "aria-label" in n.attrs
            or "role" in n.attrs
            for n in pieces
        ) or hidden_evidence(layout, pieces):
            return None
        return link
    if len(nodes) != 1 or not standalone(nodes[0][1], candidate):
        return None
    pos = nodes[0][0]
    node = layout.parents[pos]
    if node.start != pos or node.end != pos + 1:
        return None
    return node


def _article_evidence(layout, card, doc, expected):
    """Identify the article independently of the number and timestamp it displays."""
    if card.tag != "article" and card.attrs.get("role") != "article":
        return None
    body = caption(doc, expected[1])
    if not body:
        return None
    indices = [i for i, w in enumerate(layout.words) if clean(w) == body]
    if len(indices) != 1 or not card.start <= indices[0] < card.end:
        return None
    body_node = layout.parents[indices[0]]
    author, times = [], []
    for n in layout.elements:
        if n is card:
            continue
        if n.card() and (inside(n, card) or n.start < card.start):
            return None
        if n.tag == "a" and n.start < card.start:
            link = link_key(n)
            if link and link[1] and link != expected:
                return None
        if not inside(n, card):
            continue
        if n.tag == "time":
            times.append(n)
        if n.tag == "a":
            link = link_key(n)
            if link == (expected[0], None):
                author.append(n)
            elif link != expected:
                return None
    if len(times) != 1 or len(author) != 1:
        return None
    stamp = times[0]
    date_link = next((n for n in stamp.lineage() if n.tag == "a"), None)
    if not date_link or link_key(date_link) != expected:
        return None
    if not (author[0].end <= date_link.start <= date_link.end <= indices[0]):
        return None
    return stamp, date_link, author[0], body_node, indices[0]


def _owned_link(layout, node, doc, expected, at):
    """A permalink alone can be a recommendation. Require the target article too."""
    if not exact_page(doc, expected) or not at:
        return False
    parent_link = next((n for n in node.lineage() if n.tag == "a"), None)
    cards = [n for n in node.lineage() if n.card()]
    if not parent_link or link_key(parent_link) != expected or len(cards) != 1:
        return False
    article = _article_evidence(layout, cards[0], doc, expected)
    if not article:
        return False
    stamp, date_link, author, body_node, index = article
    if (
        date_link is parent_link
        or index >= parent_link.start
        or inside(body_node, parent_link)
        or inside(node, body_node)
    ):
        return False
    when = datetime.fromisoformat(stamp.attrs.get("datetime") or "")
    if not when.tzinfo or when.timestamp() * 1000 != at:
        return False
    proof = [body_node, node, stamp, author]
    return not any(unsafe(n) for part in proof for n in part.lineage()) and not hidden_evidence(
        layout, proof
    )


ABSOLUTE_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ](?:[0-9]{2}:){2}[0-9]{2}"
    r"(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:?[0-5][0-9])"
)
EDITED = re.compile(r"edited|updated|modified|수정|편집", re.I)


def _different_second(value, at):
    if not value or not ABSOLUTE_TIME.fullmatch(value):
        return False
    try:
        dt = datetime.fromisoformat(value)
        # Machine publication times identify a whole second. Fractions
        # within that second are not evidence of two different publications.
        return int(dt.replace(microsecond=0).timestamp()) != at // 1000
    except (ValueError, OverflowError, OSError):
        return False


def publication_conflict(source, doc, expected, at):
    """Only a separately attributable publication clock can veto a stored reading."""
    if not source or not any(_different_second(t, at) for t in doc.linked_dates):
        return False
    if not exact_page(doc, expected):
        return False
    layout = Layout(source, doc.text)
    card = next((n for n in layout.elements if n.card()), None)
    if layout.ambiguous or card is None:
        return False
    proof = _article_evidence(layout, card, doc, expected)
    if not proof:
        return False
    stamp, date_link, author, body, _ = proof
    if stamp.start == stamp.end or author.start == author.end:
        return False
    if (
        clean(" ".join(layout.words[author.start : author.end])).casefold().removeprefix("@")
        != expected[0]
    ):
        return False
    if not _different_second(stamp.attrs.get("datetime"), at):
        return False
    for node in (stamp, date_link):
        if (node.attrs.get("itemprop") or "").casefold() not in ("", "datepublished"):
            return False
        if any(
            EDITED.search(node.attrs.get(k) or "")
            for k in ("title", "aria-label", "class", "data-testid")
        ):
            return False
    if EDITED.search(" ".join(layout.words[date_link.start : date_link.end])):
        return False
    evidence = [stamp, author, body, *layout.parents[stamp.start : stamp.end]]
    return not any(unsafe(n) for part in evidence for n in part.lineage()) and not hidden_evidence(
        layout, evidence
    )


def _another_heading(layout, node):
    """A heading or a named section may scope an otherwise standalone label."""
    if any(n.heading() for n in node.lineage()):
        return True
    if node.start and any(
        n.heading() and not layout.title(n) for n in layout.parents[node.start - 1].lineage()
    ):
        return True
    sections = {n for n in node.lineage() if n.tag == "section" or n.attrs.get("role") == "region"}
    for section in sections:
        name = clean(section.attrs.get("aria-label") or "").casefold()
        refs = (section.attrs.get("aria-labelledby") or "").split()
        if (name and name not in TITLES) or any(not layout.title(layout.ids.get(k)) for k in refs):
            return True
    return bool(sections) and any(
        n.heading()
        and n.end <= node.start
        and not layout.title(n)
        and any(parent in sections for parent in n.lineage())
        for n in layout.elements
    )


def _visible(layout, doc, expected, at, candidate, channel, mixed):
    node = _source(layout, channel, candidate)
    if node is None or any(
        unsafe(n) or n.tag in {"pre", "code", "blockquote", "textarea", "q"} for n in node.lineage()
    ):
        return False
    if hidden_evidence(layout, [node]):
        return False
    split = channel == "label" and node.end > node.start + 1
    if channel == "label":
        link = next((n for n in node.lineage() if n.tag == "a"), None)
        if link and not standalone(" ".join(layout.words[link.start : link.end]), candidate):
            return False
    if split or mixed or any(n.card() for n in node.lineage()):
        return _owned_link(layout, node, doc, expected, at)
    if _another_heading(layout, node):
        return False
    return all(
        n.tag != "a" or not inside(node, n) or link_key(n) == expected for n in layout.elements
    )


def supported(source, doc, expected, at, candidate, basis, mixed):
    """Check every displayed channel, including when description wins priority."""
    if not source or doc.bad_links or doc.active_link is not None or doc.has_base:
        return False
    if basis == "description":
        labels = [v for v in doc.descriptions if display_values(v)]
        if not labels or mixed or not all(standalone(v, candidate) for v in labels):
            return False
    try:
        layout = Layout(source, doc.text)
        if layout.ambiguous:
            return False
        if not mixed:
            for n in layout.elements:
                if n.tag == "a" and (link := link_key(n)) and link[1] and link != expected:
                    return False
        channels = []
        if any(display_values(text) for text in doc.labels):
            channels.append("accessibility")
        text = " ".join(doc.text)
        if display_values(text):
            if (
                sum(
                    1
                    for pattern in PATTERNS
                    for m in pattern.finditer(text)
                    if display_values(m.group())
                )
                != 1
            ):
                return False
            channels.append("label")
        if basis != "description" and basis not in channels:
            return False
        return all(_visible(layout, doc, expected, at, candidate, k, mixed) for k in channels)
    except (KeyError, IndexError, ValueError, TypeError, OverflowError, RecursionError):
        return False
