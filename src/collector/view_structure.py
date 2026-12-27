"""Bounded structure checks for an already verified detail response."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser

from .access_evidence import SECONDARY_FIELDS
from .detail_header import harmless, resolve, standalone, unsafe
from .model import ORIGIN, target
from .parse import PATTERNS, dict_or, display_values
from .repeated_target import corroborated
from .view_checks import checks

VOID = set("area base br col embed hr img input link meta param source track wbr".split())
TITLES = {"thread", "스레드"}
IGNORE = {"script", "style", "noscript"}
EXCLUDE = {"head", "title", "nav", "footer", "form", "aside", "dialog", "template", "select"}
HIDDEN = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0\s*(?:;|$))", re.I
)


@dataclass(slots=True, eq=False)
class Element:
    tag: str
    attrs: dict
    parent: Element | None
    start: int
    end: int
    empty_shell: bool = False

    def lineage(self):
        node = self
        while node:
            yield node
            node = node.parent

    def excluded(self):
        a = self.attrs
        return (
            self.tag in EXCLUDE
            or a.get("role") in {"navigation", "dialog", "complementary", "menu"}
            or any(k in a for k in ("hidden", "inert", "contenteditable"))
            or (a.get("aria-hidden") or "").lower() == "true"
            or HIDDEN.search(a.get("style") or "")
        )

    def card(self):
        return self.tag in {"article", "li", "blockquote"} or self.attrs.get("role") in {
            "feed",
            "article",
            "listitem",
        }

    def heading(self):
        return (
            self.tag in {"h1", "h2", "h3", "h4", "h5", "h6"} or self.attrs.get("role") == "heading"
        )


class Layout(HTMLParser):
    """Index text positions only; tolerate unrelated unclosed wrappers for diagnostics."""

    def __init__(self, source, words):
        super().__init__()
        self.words = words
        self.elements = []
        self.parents = []
        self.stack = [Element("document", {}, None, 0, len(words))]
        self.ids = {}
        self.styles = []
        self.ambiguous = False
        self.feed(source)
        self.close()
        if len(self.parents) != len(words):
            raise ValueError
        if len(self.stack) != 1:
            self.ambiguous = True

    def handle_starttag(self, tag, attrs):
        if len(self.elements) >= 60000 or len(self.stack) > 128:
            raise ValueError
        a = dict(attrs)
        if len(a) != len(attrs) or tag == "base":
            self.ambiguous = True
        index = len(self.parents)
        node = Element(tag, a, self.stack[-1], index, index)
        # Bottom-up proof of a blank wrapper. Links, media, event handlers,
        # accessibility text and all unrecognised descendants break the proof.
        node.empty_shell = (
            tag in {"li", "div", "span"}
            and a.keys() <= {"class", "role"}
            and ("role" not in a or a["role"] == "listitem")
            and not unsafe(node)
        )
        if not node.empty_shell:
            self.stack[-1].empty_shell = False
        self.elements.append(node)
        if key := a.get("id"):
            if key in self.ids:
                self.ambiguous = True
                self.ids[key] = None
            else:
                self.ids[key] = node
        if tag not in VOID:
            self.stack.append(node)

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                if i != len(self.stack) - 1:
                    self.ambiguous = True
                while len(self.stack) > i:
                    closed = self.stack.pop()
                    closed.end = len(self.parents)
                    if closed.start != closed.end:
                        closed.empty_shell = False
                    if not closed.empty_shell:
                        self.stack[-1].empty_shell = False
                return
        self.ambiguous = True

    def handle_data(self, data):
        if self.stack[-1].tag == "style":
            self.styles.append(data)
        text = data.strip()
        if not text or any(n.tag in IGNORE for n in self.stack):
            return
        if text != self.words[len(self.parents)]:
            raise ValueError
        self.parents.append(self.stack[-1])

    def title(self, node):
        return (
            node is not None
            and node.end - node.start == 1
            and self.words[node.start].casefold() in TITLES
            and not any(n.excluded() or n.card() for n in node.lineage())
        )


def script_position(scripts, code):
    # An explicit primary container is stronger than the first generic group.
    primary = set()
    heads = []
    nested = False
    stack = [(scripts, False)]
    while stack:
        item, embedded = stack.pop()
        if isinstance(item, list):
            stack.extend(
                (child, embedded) for child in reversed(item) if isinstance(child, (list, dict))
            )
            continue
        if not isinstance(item, dict):
            continue
        if embedded and item.get("code") == code:
            return "nested"
        enclosing = embedded or (item.get("code") not in (None, code) and "user" in item)
        for name, value in reversed(item.items()):
            if name not in SECONDARY_FIELDS and isinstance(value, (list, dict)):
                stack.append(
                    (value, enclosing or name in ("quoted_post", "reposted_post", "reply_to_post"))
                )
        if enclosing:
            continue
        for key in ("focal_post", "main_post", "target_post"):
            if isinstance(v := dict_or(item.get(key)).get("code"), str):
                primary.add(v)
        group = item.get("thread_items")
        if isinstance(group, list) and group:
            codes = [dict_or(dict_or(x).get("post")).get("code") for x in group]
            heads.append(codes[0])
            nested |= code in codes[1:]
        group = dict_or(item.get("containing_thread")).get("thread_items")
        if isinstance(group, list) and group:
            v = dict_or(dict_or(group[0]).get("post")).get("code")
            if isinstance(v, str):
                primary.add(v)
    if nested or primary - {code}:
        return "nested"
    if primary == {code}:
        return "root"
    if heads and heads[0] == code:
        return "start"
    return "nested" if code in heads else "unknown"


def location(layout, expected, start):
    posts = []
    before = False
    for node in layout.elements:
        if node.card() and (node.start < start or node.end <= start) and not harmless(node):
            before = True
        href = node.attrs.get("href")
        if node.tag != "a" or not href:
            continue
        try:
            key = target(ORIGIN + href if href.startswith("/") else href)
        except ValueError:
            continue
        if key[1]:
            posts.append((node, key))
            before |= node.start < start or node.end <= start
    if before:
        return "before"
    if not posts:
        return "none"
    if posts[0][1] == expected:
        return "first"
    return "later" if any(key == expected for _, key in posts) else "other"


def region(layout, start, form):
    ancestry = list(layout.parents[start].lineage())
    if any(n.card() for n in ancestry):
        return "card"
    if form == "inline" or any(n.tag in {"p", "pre", "code"} for n in ancestry):
        return "prose"
    adjacent = start and layout.words[start - 1].casefold() in TITLES
    if adjacent:
        for title in layout.parents[start - 1].lineage():
            if title.heading() and layout.title(title):
                return "heading"
    for node in ancestry:
        if (node.attrs.get("aria-label") or "").strip().casefold() in TITLES:
            return "named"
        if layout.title(layout.ids.get(node.attrs.get("aria-labelledby"))):
            return "named"
    if adjacent:
        return "near"
    if any(n.tag == "header" or n.heading() or n.attrs.get("role") == "banner" for n in ancestry):
        return "header"
    return "plain"


def bound(layout, expected, at, start, end):
    # Shadow signal only. Require explicit, unique references from the dated
    # primary article to BOTH the page heading and the standalone metric.
    if layout.ambiguous or any(n.tag == "style" for n in layout.elements):
        return False
    mains = [n for n in layout.elements if n.tag == "main" or n.attrs.get("role") == "main"]
    if len(mains) != 1 or any(n.card() or n.excluded() for n in mains[0].lineage()):
        return False
    main = mains[0]
    children = [n for n in layout.elements if n.parent is main]
    if len(children) < 2:
        return False
    header, article = children[:2]
    if header.tag != "header" or article.tag != "article" or article.excluded() or header.card():
        return False
    title = layout.ids.get(article.attrs.get("aria-labelledby"))
    value = layout.ids.get(article.attrs.get("aria-describedby"))
    if not layout.title(title) or not title.heading() or value is None:
        return False
    if title.tag != "h1" and title.attrs.get("aria-level") != "1":
        return False
    if sum(n.heading() for n in layout.elements) != 1:
        return False
    if [n for n in layout.elements if n.parent is header] != [title, value]:
        return False
    if not (
        header.start == main.start == title.start == start - 1
        and value.start == start
        and header.end == value.end == end
    ):
        return False
    if value.tag not in {"span", "div"} or value.excluded() or "role" in value.attrs:
        return False
    links = []
    times = []
    for n in layout.elements:
        if n is not article and any(
            value.attrs["id"] in (n.attrs.get(k) or "").split()
            for k in ("aria-describedby", "aria-labelledby")
        ):
            return False
        if n is not header and header in n.lineage():
            if n not in (title, value) and (n.tag not in {"span", "bdi"} or n.excluded()):
                return False
        if n is not article and article in n.lineage():
            if n.card() or n.excluded():
                return False
            if n.tag == "a":
                links.append(n)
            if n.tag == "time":
                times.append(n)
    if len(links) != 1 or len(times) != 1 or times[0].parent is not links[0]:
        return False
    link = links[0]
    if (
        link.parent is not article
        or link.start != article.start
        or link.start != end
        or link.start != times[0].start
        or link.end != times[0].end
    ):
        return False
    href = link.attrs.get("href") or ""
    stamp = datetime.fromisoformat(times[0].attrs.get("datetime") or "")
    return (
        target(ORIGIN + href if href.startswith("/") else href) == expected
        and stamp.tzinfo is not None
        and stamp.timestamp() * 1000 == at
    )


def classify(source, doc, expected, at, candidate):
    """Return a diagnostic or a separately corroborated detail header value."""
    try:
        text = " ".join(doc.text)
        found = None
        for pattern in PATTERNS:
            for match in pattern.finditer(text):
                if not display_values(match.group()):
                    continue
                if found is not None:
                    return "duplicate", None, None
                found = match
        if found is None:
            return "invalid", None, None
        stop = found.start() + len(found.group().rstrip())
        layout = Layout(source, doc.text)
        offset = 0
        start = end = None
        for i, word in enumerate(doc.text):
            if offset <= found.start() < offset + len(word):
                start = i
                first = offset
            if offset < stop <= offset + len(word):
                end = i + 1
                break
            offset += len(word) + 1
        if start is None or end is None:
            return "invalid", None, None
        position = script_position(doc.scripts, expected[1])
        if any(n.excluded() for p in layout.parents[start:end] for n in p.lineage()):
            return (
                "excluded",
                None,
                checks(layout, doc, expected, at, start, end, "excluded", "excluded", position),
            )
        form = "single" if end == start + 1 else "split"
        if (found.start() != first or stop != offset + len(doc.text[end - 1])) and not (
            form == "single" and standalone(doc.text[start], candidate)
        ):
            form = "inline"
        area = region(layout, start, form)
        order = location(layout, expected, start)
        if area == "heading" and form == "single" and position != "nested":
            value = resolve(layout, doc, expected, at, start, end)
            if value is not None and value == candidate:
                return None, value, None
        shape = f"{area}_{order}_{position}_{form}"
        if area == "heading" and order == "first" and position == "root" and not doc.bad_links:
            if bound(layout, expected, at, start, end):
                shape = "bound"
        signals = checks(layout, doc, expected, at, start, end, area, form, position)
        if area == "heading" and order == "before" and form == "single":
            if corroborated(layout, doc, expected, at, start, end, candidate, signals):
                return None, candidate, None
        return shape, None, signals
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError):
        return "invalid", None, None
