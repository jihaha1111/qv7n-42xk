"""Bounded breadth-first exploration with evidence, attributable deltas and deduplication."""

from __future__ import annotations

import hashlib
import hmac
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from .model import handle, target


def token(salt, name):
    # A fresh per-study key keeps the comparison list unlinkable across runs.
    return hmac.new(bytes.fromhex(salt), handle(name).encode(), hashlib.sha256).hexdigest()[:24]


def terms(name):
    return set(re.findall("[a-z]{3,}", handle(name)))


def ranked_terms(rows, positive, minimum=3):
    """Score independent words and 3-12 letter fragments by smoothed log odds."""
    counts = [Counter(), Counter()]
    totals = [0, 0]
    seen = set()
    for name, category in rows:
        u = handle(name)
        if u in seen:
            continue
        seen.add(u)
        i = int(category != positive)
        totals[i] += 1
        chunks = terms(u)
        counts[i].update(
            chunks
            | {
                w[start : start + n]
                for w in chunks
                for n in range(3, min(len(w), 12) + 1)
                for start in range(len(w) - n + 1)
            }
        )
    matches = []
    for word, a in counts[0].items():
        if a < minimum:
            continue
        b = counts[1][word]
        score = math.log((a + 0.5) / (totals[0] - a + 0.5)) - math.log(
            (b + 0.5) / (totals[1] - b + 0.5)
        )
        if score > 0:
            matches.append((word, a, b, round(score, 5)))
    # Prefer full words over shorter fragments with identical support.
    by_counts = {}
    ranked = []
    for w, a, b, score in sorted(matches, key=lambda x: (-x[3], -x[1], -len(x[0]), x[0])):
        words = by_counts.setdefault((a, b), [])
        if any(w in prev for prev in words):
            continue
        words.append(w)
        ranked.append({"word": w, "positive": a, "other": b, "score": score})
    return ranked


def destination(link):
    try:
        u = urlsplit(link)
        if (
            u.netloc in ("www.google.com", "google.com")
            and u.scheme == "https"
            and u.path == "/url"
        ):
            params = parse_qs(u.query)
            link = (params.get("url") or params.get("q") or [""])[0]
        return target(link)[0]
    except (ValueError, IndexError):
        return None


def evidence(profile, rules):
    """Keep only categories/counts of matching signals. Never export the source."""
    if profile.get("status") not in ("ok", None):
        return "review", [], []
    fields = {k: str(profile.get(k) or "").casefold() for k in ("name", "bio", "user")}
    posts = [
        str(row.get("text") or "").casefold()
        for row in profile.get("posts", [])
        if row.get("kind") == "original"
    ]

    def hits(s, group):
        return {i for i, w in enumerate(rules.get(group, [])) if w.casefold() in s}

    tags = []
    for k in ("name", "bio"):
        if hits(fields[k], "strong"):
            tags.append(k)
    main = fields["name"] + " " + fields["bio"]
    if hits(fields["user"], "aliases"):
        tags.append("id")
    if hits(main, "related"):
        tags.append("related")
    matched = [t for t in posts if hits(t, "strong") or len(hits(t, "technical")) >= 2]
    if matched:
        tags.append("post")
    if len(matched) > 1:
        tags.append("repeat")
    if hits(main, "negative"):
        tags.append("other")
    topics = hits(" ".join([main, *posts]), "expand")
    if (
        "name" in tags
        or "bio" in tags
        or "repeat" in tags
        or ("post" in tags and ("related" in tags or "id" in tags))
    ):
        return "confirmed", tags, sorted(topics)
    if "other" in tags and len(tags) == 1:
        return "unrelated", tags, []
    return "review", tags, []


@dataclass
class Page:
    owners: list[str] = field(default_factory=list)
    more: bool = False
    state: str = "ok"
    unresolved: int = 0


GATES = {"blocked", "challenge", "consent", "login", "rate_limited"}


def explore(config, search, load, save=lambda _r: None):
    """Search and load are injected functions. Budgets apply globally, including expansions."""
    salt = config["salt"]
    existing = set(config["existing"])
    seeds = list(dict.fromkeys(config["queries"]))
    rules = config["rules"]
    extra = rules.get("expand", [])
    max_pages = config["pages"]
    max_new = config["profiles"]
    if not 1 <= max_pages <= 100 or not 1 <= max_new <= 400 or not 1 <= len(seeds) <= max_pages:
        raise ValueError("budget")
    queue = [(q, 1) for q in seeds]
    seen_queries = set(seeds)
    seen = set()
    found = {}
    outcomes = []
    result = {"pages": outcomes, "candidates": found, "existing": 0, "stop": None}

    def snapshot():
        result["counts"] = dict(Counter(r["label"] for r in found.values()))
        result["unique"] = len(seen)
        result["pending_queries"] = len(queue)
        save(result)

    def stop(reason):
        result["stop"] = reason
        snapshot()
        return result

    while queue and len(outcomes) < max_pages:
        q, page = queue.pop(0)
        data = search(q, page)
        stats = {
            "query": q,
            "page": page,
            "state": data.state,
            "links": len(data.owners),
            "unresolved": data.unresolved,
            "known": 0,
            "duplicates": 0,
            "added": 0,
            "confirmed": 0,
        }
        outcomes.append(stats)
        if data.state in GATES:
            return stop(data.state)
        if data.state not in ("ok", "empty"):
            snapshot()
            if len(outcomes) >= 2 and all(x["state"] not in ("ok", "empty") for x in outcomes[-2:]):
                return stop("unreadable")
            continue
        suggestions = Counter()
        for owner in data.owners:
            try:
                name = handle(owner)
            except ValueError:
                stats["unresolved"] += 1
                continue
            if name in seen:
                stats["duplicates"] += 1
                continue
            if token(salt, name) in existing:
                seen.add(name)
                result["existing"] += 1
                stats["known"] += 1
                continue
            if len(found) >= max_new:
                return stop("profile_budget")
            seen.add(name)
            row = load(name)
            state = row.get("status", "ok")
            if row.get("user") != name:
                state = "mismatch"
                row = {"status": state}
            label, tags, topics = evidence(row, rules)
            found[name] = {
                "label": label,
                "basis": tags,
                "status": state,
                "first": len(outcomes) - 1,
            }
            stats["added"] += 1
            if label == "confirmed":
                stats["confirmed"] += 1
                suggestions.update(topics)
            if state in GATES:
                return stop(state)
            snapshot()
        if data.more and page < config.get("depth", 3) and (stats["added"] or stats["known"]):
            queue.append((q, page + 1))
        # Expand only approved vocabulary observed in matching profiles.
        for i, n in suggestions.most_common():
            term = extra[i]
            if n and term not in seen_queries:
                seen_queries.add(term)
                queue.append((term, 1))
        # Complete initial coverage first. Order further work by newly confirmed owners.
        scores = Counter()
        for item in outcomes:
            scores[item["query"]] += item["confirmed"]
        queue.sort(key=lambda pair: (not (pair[0] in seeds and pair[1] == 1), -scores[pair[0]]))
        snapshot()
    return stop("page_budget" if queue else "finished")
