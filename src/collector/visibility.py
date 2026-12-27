"""Local vetoes for explicit hiding rules on the evidence and its ancestors.

This is not a renderer. A selector can be ruled out if a required positive
condition is absent. Unknown syntax on a potential match keeps the veto.
"""

import re

from .detail_header import CSS_HIDE

PART = re.compile(
    r"""(?P<gap>\s+|>)|(?P<tag>\*|[\w-]+)|\.(?P<cls>[\w-]+)|\#(?P<key>[\w-]+)"""
    r"""|\[\s*(?P<attr>[\w-]+)\s*(?:=\s*(?P<value>"[^"]*"|'[^']*'|[\w-]+)\s*)?\]"""
)


def _matches(part, node):
    a = node.attrs
    if name := part["tag"]:
        return name == "*" or node.tag == name.lower()
    if name := part["cls"]:
        return name in (a.get("class") or "").split()
    if name := part["key"]:
        return name == a.get("id")
    name = part["attr"].lower()
    if name not in a:
        return False
    value = part["value"]
    return value is None or (a[name] or "").casefold() == value.strip("\"'").casefold()


def _possible(selector, lineage):
    # Treat ancestor and child combinators conservatively. A sibling need
    # not be part of the lineage, so only test what follows that combinator.
    if "\\" in selector or not selector:
        return True
    selector = re.split(r"[+~](?![=])", selector)[-1].strip()
    remaining = lineage
    pos = 0
    while pos < len(selector):
        part = PART.match(selector, pos)
        if not part:
            return True
        pos = part.end()
        if part["gap"]:
            remaining = lineage
        elif part["tag"] != "*":
            remaining = [n for n in remaining if _matches(part, n)]
            if not remaining:
                return False
    return True


def hidden_evidence(layout, elements):
    lineage = {p for n in set(elements) for p in n.lineage() if p.tag != "document"}
    for raw in layout.styles:
        style = re.sub(r"/\*.*?\*/", "", raw, flags=re.S)
        for rule in style.split("}"):
            selectors, _, declarations = rule.rpartition("{")
            if CSS_HIDE.search(declarations):
                selectors = selectors.rsplit("{", 1)[-1]
                if any(_possible(selector.strip(), lineage) for selector in selectors.split(",")):
                    return True
    return False
