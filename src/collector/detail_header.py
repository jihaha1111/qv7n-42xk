"""Conservative second pass for one verified but unbound detail-page label."""

from __future__ import annotations

import re
from datetime import datetime

from .model import ORIGIN, target
from .parse import PATTERNS, dict_or, display_values, objects

UNSAFE = re.compile(
    r"(?:^|[\s_-])(?:ad|ads|advertisement|promoted|sponsored|suggested|recommendations?|"
    r"hidden|sr-only|invisible|offscreen|광고|추천)(?:$|[\s_-])",
    re.I,
)
CONTAINERS = {"div", "span", "bdi", "section", "header"}
TITLES = {"thread", "스레드"}
CSS_HIDE = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|opacity\s*:\s*0(?:\.0+)?\s*(?:!important)?\s*(?:;|$)|content-visibility\s*:\s*hidden)",
    re.I,
)


def clean(text):
    return " ".join(text.split())


def standalone(text, candidate=None):
    """Allow the Korean count suffix only at the end of a complete view label."""
    text = clean(text)
    if text.startswith("조회"):
        text = text.removesuffix("회").strip()
    return any(p.fullmatch(text) for p in PATTERNS) and (
        candidate is None or display_values(text) == {candidate}
    )


def unsafe(node, *, title_control=False):
    a = node.attrs
    return (
        node.excluded()
        or CSS_HIDE.search(a.get("style") or "")
        or (not title_control and (node.tag == "button" or a.get("role") == "button"))
        or node.tag in {"details", "summary", "iframe", "object", "del"}
        or a.get("role") in {"dialog", "tooltip", "alert", "tab", "menuitem"}
        or (a.get("role") == "link" and node.tag != "a")
        or any(k in a for k in ("data-ad", "data-sponsored", "data-ad-id", "popover"))
        or any(UNSAFE.search(a.get(k) or "") for k in ("class", "id", "aria-label", "data-testid"))
    )


def inside(node, ancestor):
    return ancestor in node.lineage()


def common(left, right):
    lineage = set(left.lineage())
    return next(n for n in right.lineage() if n in lineage)


def hidden_rule(layout, elements):
    # Veto explicit hiding rules touching the evidence. Do not fetch stylesheets.
    names = set()
    for item in set(elements):
        for n in item.lineage():
            names.add(n.tag)
            if n.attrs.get("id"):
                names.add("#" + n.attrs["id"])
            names.update("." + c for c in (n.attrs.get("class") or "").split())
    for style in layout.styles:
        for rule in style.split("}"):
            selector, _, declarations = rule.rpartition("{")
            if not CSS_HIDE.search(declarations):
                continue
            if not selector or "*" in selector or "[" in selector:
                return True
            if names.intersection(re.findall(r"[.#]?[\w-]+", selector)):
                return True
    return False


def caption(doc, code):
    bodies = set()
    others = set()
    for post in objects(doc.scripts):
        text = dict_or(post.get("caption")).get("text")
        text = clean(text) if isinstance(text, str) else ""
        if post.get("code") != code:
            if text:
                others.add(text)
            continue
        info = dict_or(post.get("text_post_app_info"))
        if (
            info.get("is_reply") is not False
            or post.get("is_ad")
            or post.get("is_sponsored")
            or info.get("is_sponsored")
            or not text
            or display_values(text)
        ):
            return None
        bodies.add(text)
    if len(bodies) != 1:
        return None
    text = bodies.pop()
    if text in others or text.casefold() in TITLES:
        return None
    return text


def header(layout, start, end):
    # Require one independent title and a sibling metric. Non-text controls
    # cannot own the metric or supply any of the corroborating evidence.
    word, count = layout.parents[start - 1], layout.parents[start]
    group = common(word, count)
    if (
        group.tag not in CONTAINERS
        or group.start != start - 1
        or group.end != end
        or group is word
        or group is count
        or group.heading()
    ):
        return None
    titles = [
        n
        for n in layout.elements
        if n.heading() and n.end == n.start + 1 and layout.words[n.start].casefold() in TITLES
    ]
    if len(titles) != 1 or not inside(word, titles[0]) or inside(count, titles[0]):
        return None
    if titles[0].tag not in {"h1", "h2"} and titles[0].attrs.get("role") != "heading":
        return None
    if titles[0].attrs.get("aria-level") not in (None, "1", "2"):
        return None
    if any(n.heading() and n is not titles[0] and n.start <= group.end for n in layout.elements):
        return None
    if any(n.card() or unsafe(n) or n.tag in {"a", "p", "pre", "code"} for n in group.lineage()):
        return None
    for n in layout.elements:
        if not inside(n, group):
            continue
        if n.start == n.end and n.tag in {"button", "svg", "path", "g", "use", "circle", "br"}:
            if not n.card() and not any(
                k in n.attrs for k in ("href", "data-ad", "data-sponsored")
            ):
                continue
        if (
            unsafe(n)
            or n.card()
            or (n is not titles[0] and n.tag not in CONTAINERS)
            or (n is not group and n.start < start < n.end)
        ):
            return None
    return group


def link_key(node):
    href = node.attrs.get("href") or ""
    try:
        return target(ORIGIN + href if href.startswith("/") else href)
    except ValueError:
        return None


def primary(layout, expected, at, end):
    # Once the response and every matching record have been validated, use
    # dated links as corroboration, not as a page-wide uniqueness requirement.
    stamps = [n for n in layout.elements if n.tag == "time"]
    if not stamps:
        # No rendered timestamp. The request and every structured record
        # still agree on publication time. Require a matching local permalink.
        for node in layout.elements:
            if node.tag == "a" and link_key(node) == expected:
                if (
                    node.start < end
                    or node.end != node.start
                    or any(unsafe(n) for n in node.lineage())
                ):
                    return None
                return node, node
        return None
    stamp = stamps[0]
    if stamp.start < end or any(unsafe(n) for n in stamp.lineage()):
        return None
    try:
        when = datetime.fromisoformat(stamp.attrs.get("datetime") or "")
        if not when.tzinfo or when.timestamp() * 1000 != at:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    link = next((n for n in stamp.lineage() if n.tag == "a"), stamp)
    if link is not stamp and (
        link_key(link) != expected or (link.start, link.end) != (stamp.start, stamp.end)
    ):
        return None
    return link, stamp


def main_of(node):
    return next(
        (n for n in node.lineage() if n.tag == "main" or n.attrs.get("role") == "main"), None
    )


def navigation(node):
    return any(
        n.tag == "nav" or n.attrs.get("role") in {"navigation", "menu", "menubar", "tablist"}
        for n in node.lineage()
    )


def same_page(layout, group, article, expected):
    # A generic shell can have no main, or include an unrelated navigation
    # main. Never combine two separate content regions.
    group_main, post_main = main_of(group), main_of(article)
    if group_main is not post_main:
        # A dedicated page header can sit just outside the content landmark.
        if group_main or post_main is None or post_main.start != group.end:
            return False
        if not any(n.tag == "header" for n in group.lineage()):
            return False
    scope = group_main or common(group, article)
    if any(unsafe(n) or n.card() for n in scope.lineage()):
        return False
    for n in layout.parents[scope.start : group.start]:
        if not navigation(n) and not any(x.tag in {"head", "title"} for x in n.lineage()):
            return False
    for n in layout.elements:
        if n.card() and n is not article and n.end <= article.start and not harmless(n):
            return False
        if n.tag != "a":
            continue
        key = link_key(n)
        if not key or not key[1]:
            continue
        if n.start < group.end or (n.start <= article.start and not inside(n, article)):
            return False
        if key == expected:
            # A second copy of the post in another card is ambiguous.
            if not inside(n, article) or any(unsafe(x) for x in n.lineage()):
                return False
        elif inside(n, article) or n.start < article.end:
            return False
    return True


def body_nodes(layout, text):
    # One complete DOM caption, not a prefix, a substring or a metadata title.
    for n in layout.elements:
        if (
            n.tag in {"span", "div", "p", "bdi"}
            and n.end > n.start
            and n.end - n.start <= len(text)
            and layout.words[n.start].strip()
            and text.startswith(clean(layout.words[n.start]))
            and clean(" ".join(layout.words[n.start : n.end])) == text
        ):
            yield n


def body_verified(layout, expected, identity, group, text):
    link, stamp = identity
    owners = []
    bodies = list(body_nodes(layout, text))
    for n in layout.elements:
        if n.tag == "a" and link_key(n) == (expected[0], None):
            name = "".join(layout.words[n.start : n.end]).strip().lower().removeprefix("@")
            if name == expected[0] and group.end <= n.start and n.end <= link.start:
                owners.append(n)
    if len(owners) != 1 or len({(n.start, n.end) for n in bodies}) != 1:
        return False
    owner, body = owners[0], bodies[-1]
    if clean(" ".join(layout.words[owner.end : link.start])) not in {"", "·", "•"}:
        return False
    if body.start != link.end or any(unsafe(n) or n.tag == "a" for n in body.lineage()):
        return False
    if any(unsafe(n) for n in owner.lineage()):
        return False
    if hidden_rule(
        layout,
        [
            owner,
            body,
            link,
            stamp,
            layout.parents[group.start],
            layout.parents[group.end - 1],
            *layout.parents[body.start : body.end],
        ],
    ):
        return False
    article = next((n for n in link.lineage() if n.card()), None)
    if article is None:
        article = common(common(owner, link), body)
        if article.tag != "div":
            return False
    elif article.tag != "article" and article.attrs.get("role") != "article":
        return False
    if (
        article.start != group.end
        or owner.start != article.start
        or not inside(owner, article)
        or not inside(body, article)
    ):
        return False
    if any(n.card() for n in article.parent.lineage()) or not same_page(
        layout, group, article, expected
    ):
        return False
    for n in layout.elements:
        if not inside(n, article) or n is article:
            continue
        if inside(n, body) and unsafe(n):
            return False
        if n is not link and inside(n, link) and unsafe(n):
            return False
        if n.card() or (n.tag == "time" and n is not stamp):
            return False
        if n.tag == "a" and n is not link:
            key = link_key(n)
            if key and key not in (expected, (expected[0], None)):
                return False
    return True


def harmless(node):
    # Empty navigation slots are not a timeline. A prior post link still
    # vetoes acceptance in same_page(), even without visible text.
    if node.empty_shell and node.start == node.end and not unsafe(node):
        return True
    return (
        (node.tag == "li" or node.attrs.get("role") == "listitem")
        and node.attrs.get("role") not in {"article", "feed"}
        and navigation(node)
    )


def resolve(layout, doc, expected, at, start, end):
    if layout.ambiguous or doc.bad_links or doc.active_link is not None:
        return None
    # All locations, not only the last value retained per metadata key.
    if not doc.locations or any(target(href) != expected for href in doc.locations):
        return None
    group = header(layout, start, end)
    if not group:
        return None
    value = layout.words[start]
    if not standalone(value):
        return None
    counts = display_values(value)
    if len(counts) != 1 or any(display_values(t) for t in doc.labels):
        return None
    text = caption(doc, expected[1])
    identity = primary(layout, expected, at, end)
    if not text or not identity or not body_verified(layout, expected, identity, group, text):
        return None
    return counts.pop()
