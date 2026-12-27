"""Independent diagnostic categories for an already verified, unresolved label."""

from datetime import datetime

from .detail_header import body_nodes, clean, harmless, header, inside, link_key, unsafe
from .parse import dict_or, objects


def metadata(doc):
    count = sum(bool(doc.meta.get(k)) for k in ("canonical", "og:url"))
    if count == len(doc.locations):
        if count == 2:
            return "meta_both"
        if count == 1:
            return "meta_single"
    return "meta_other"


def boundaries(layout, expected, start, end):
    earlier = set()
    later = []
    empty = card = False
    for n in layout.elements:
        prior = n.start < start or n.end <= start
        if prior and n.card():
            if not harmless(n):
                card = True
            elif n.empty_shell:
                empty = True
        if n.tag != "a":
            continue
        key = link_key(n)
        if key and key[1]:
            if prior:
                earlier.add(key)
            elif n.start >= end:
                later.append(key)
    if earlier - {expected}:
        prior = "prior_other"
    elif earlier:
        prior = "prior_same"
    elif card:
        prior = "prior_card"
    elif empty:
        prior = "prior_empty"
    else:
        prior = "prior_none"
    first = "first_none" if not later else "first_same" if later[0] == expected else "first_other"
    return prior, first


def date_status(layout, expected, at):
    stamps = [n for n in layout.elements if n.tag == "time"]
    if not stamps:
        return "date_none"
    matching = []
    for n in stamps:
        try:
            when = datetime.fromisoformat(n.attrs.get("datetime") or "")
            if when.tzinfo is not None and when.timestamp() * 1000 == at:
                matching.append(n)
        except (ValueError, OverflowError, OSError):
            continue
    if len(matching) != 1:
        return "date_other"
    anchor = next((n for n in matching[0].lineage() if n.tag == "a"), None)
    if anchor is not None and link_key(anchor) == expected:
        return "date_link"
    return "date_same"


def author_status(layout, owner, end):
    # Inspect the profile area before the first following post permalink.
    names = []
    for n in layout.elements:
        if n.start < end or n.tag != "a":
            continue
        key = link_key(n)
        if not key:
            continue
        if key[1]:
            break
        name = "".join(layout.words[n.start : n.end]).strip().lower().removeprefix("@")
        if name:
            names.append((key[0], name))
    if not names:
        return "author_none"
    return "author_ok" if names == [(owner, owner)] else "author_other"


def body_status(layout, scripts, code):
    mine, others = set(), set()
    for p in objects(scripts):
        value = dict_or(p.get("caption")).get("text")
        if isinstance(value, str) and (text := clean(value)):
            (mine if p.get("code") == code else others).add(text)
    if not mine:
        return "body_none"
    if len(mine) != 1:
        return "body_other"
    text = mine.pop()
    matches = {(n.start, n.end) for n in body_nodes(layout, text)}
    if text in others or len(matches) > 1:
        return "body_shared"
    return "body_ok" if matches else "body_other"


def root_status(scripts, code, position):
    matches = [p for p in objects(scripts) if p.get("code") == code]
    if not matches or position == "nested":
        return "root_other"
    if all(
        p.get("is_reply") is False or dict_or(p.get("text_post_app_info")).get("is_reply") is False
        for p in matches
    ):
        return "root_explicit"
    return "root_verified"


def checks(layout, doc, expected, at, start, end, area, form, position):
    # A missing dimension must never shift subsequent fields or affect the verdict.
    try:
        bad = layout.ambiguous or doc.bad_links or doc.active_link is not None
        main = [n for n in layout.elements if n.tag == "main" or n.attrs.get("role") == "main"]
        title = header(layout, start, end) if area == "heading" and form == "single" else None
        if title is None:
            title_kind = "title_other"
        elif (
            len(main) == 1
            and inside(title, main[0])
            and title.start == main[0].start
            and not unsafe(main[0])
        ):
            title_kind = "title_clean"
        else:
            title_kind = "title_outside"
        return [
            "layout_bad" if bad else "layout_ok",
            metadata(doc),
            "main_none" if not main else "main_ok" if len(main) == 1 else "main_many",
            title_kind,
            *boundaries(layout, expected, start, end),
            date_status(layout, expected, at),
            author_status(layout, expected[0], end),
            body_status(layout, doc.scripts, expected[1]),
            root_status(doc.scripts, expected[1], position),
        ]
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OverflowError,
        RecursionError,
        AttributeError,
    ):
        return None
