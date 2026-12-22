"""Bounded breadth-first exploration with evidence, attributable deltas and deduplication."""

from __future__ import annotations

import hashlib
import hmac
import math
import re
import time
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

    def normalize(value):
        text = str(value or "").casefold()
        for term in rules.get("ignore", []):
            text = text.replace(term.casefold(), " ")
        return text

    fields = {k: normalize(profile.get(k)) for k in ("name", "bio", "user")}
    posts = [
        normalize(row.get("text"))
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
    if hits(main, "ambiguous"):
        return "review", tags + ["ambiguous"], []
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
    hints: dict = field(default_factory=dict, repr=False)
    end: str = ""


def listing_signals(hints, name, rules):
    if not hints:
        return []
    results = []
    for hint in hints:
        if hint.get("user") != name:
            return []
        label, tags, _ = evidence(hint, rules)
        if "ambiguous" in tags or "other" in tags:
            return []
        # Do not combine weak evidence across different cards.
        if label == "confirmed" and (
            ("name" in tags and ("bio" in tags or "id" in tags)) or ("bio" in tags and "id" in tags)
        ):
            results.append(tags)
    return max(results, key=len, default=[])


GATES = {"reader_error", "time_budget", "blocked", "challenge", "consent", "login", "rate_limited"}


def explore(config, search, load, save=lambda _r: None):
    """Search and load are injected functions. Budgets apply globally, including expansions."""
    salt = config["salt"]
    existing = set(config["existing"])
    seeds = list(dict.fromkeys(config["queries"]))
    rules = config["rules"]
    extra = rules.get("expand", [])
    max_pages = config["pages"]
    max_new = config["profiles"]
    listings = config.get("listings_only", False)
    first = config.get("visible_cards", False)
    if type(first) is not bool or type(listings) is not bool:
        raise ValueError("invalid scope")
    if not 1 <= max_pages <= 100 or not 1 <= max_new <= 400 or not 1 <= len(seeds) <= max_pages:
        raise ValueError("budget")
    provided = config.get("provided")
    depth = config.get("depth", 3)
    if provided is not None and (
        set(provided) != set(seeds) or sum(map(len, provided.values())) > 400
    ):
        raise ValueError("invalid supplied results")
    if not 1 <= depth <= 10:
        raise ValueError("depth")
    queue = [(q, 1) for q in seeds]
    topic_counts = Counter()
    waiting = []
    limited = []
    seen_queries = set(seeds)
    seen = set(config.get("processed", []))
    previous = len(seen)
    prior = set(seen)
    encountered = set()
    found = {}
    outcomes = []
    result = {"pages": outcomes, "candidates": found, "existing": 0, "stop": None}

    def snapshot():
        result["counts"] = dict(Counter(r["label"] for r in found.values()))
        result["unique"] = len(seen) - previous
        result["prior_matches"] = len(encountered)
        result["waiting"] = list(waiting)
        result["remaining"] = list(queue)
        result["limited"] = list(limited)
        result["source"] = "provided" if provided is not None else "search"
        readable = sum(p["state"] in ("ok", "empty") for p in outcomes)
        result["readable"] = readable
        result["coverage"] = (
            "unmeasured"
            if not readable
            else "partial"
            if waiting
            or queue
            or limited
            or readable < len(outcomes)
            or result["stop"] not in (None, "finished")
            or any(p["invalid"] or p["unresolved"] for p in outcomes)
            or any(r["status"] != "ok" for r in found.values())
            else "observed"
        )
        result["pending_queries"] = len(queue)
        save(result)

    def stop(reason):
        result["stop"] = reason
        snapshot()
        return result

    while queue and len(outcomes) < max_pages:
        q, page = queue.pop(0)
        data = Page(owners=provided[q]) if provided is not None else search(q, page)
        stats = {
            "query": q,
            "page": page,
            "state": data.state,
            "links": len(data.owners),
            "more": data.more,
            "invalid": 0,
            "unresolved": data.unresolved,
            "known": 0,
            "duplicates": 0,
            "prior_matches": 0,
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
        for owner in data.owners:
            try:
                name = handle(owner)
            except ValueError:
                stats["invalid"] += 1
                continue
            digest = token(salt, name)
            if digest in seen:
                if digest in prior and digest not in encountered:
                    stats["prior_matches"] += 1
                    encountered.add(digest)
                stats["duplicates"] += 1
                continue
            seen.add(digest)
            if digest in existing:
                result["existing"] += 1
                stats["known"] += 1
                continue
            waiting.append(name)
        if data.more and page >= depth:
            limited.append((q, page))
        elif data.more and (page == 1 or waiting or stats["known"]):
            queue.append((q, page + 1))
        elif data.more:
            limited.append((q, page))
        snapshot()
        while waiting:
            if len(found) >= max_new:
                return stop("profile_budget")
            name = waiting[0]
            signals = listing_signals(data.hints.get(name), name, rules) if first else []
            if signals:
                row = {"user": name, "status": "listing"}
            else:
                row = {"user": name, "status": "unverified"} if listings else load(name)
            state = row.get("status", "ok")
            if row.get("user") != name:
                state = "mismatch"
                row = {"status": state}
            label, tags, topics = evidence(row, rules)
            if signals:
                label, tags, topics = "confirmed", signals, []
            found[name] = {
                "label": label,
                "basis": tags,
                "status": state,
                "first": len(outcomes) - 1,
                "checked_at": row.get("checked_at"),
                "originals": sum(p.get("kind") == "original" for p in row.get("posts", [])),
            }
            if row.get("surface") in (
                "invitation",
                "visible",
                "dialog",
                "not_visible",
                "restricted",
                "unknown",
            ):
                found[name]["surface"] = row["surface"]
            waiting.pop(0)
            stats["added"] += 1
            if label == "confirmed":
                stats["confirmed"] += 1
                topic_counts.update(topics)
            if state in GATES:
                return stop(state)
            snapshot()
        # Expand a predefined term only with independent supporting profiles.
        for i, n in topic_counts.most_common():
            term = extra[i]
            if (
                provided is None
                and config.get("expand", True)
                and n >= config.get("min_support", 2)
                and term not in seen_queries
            ):
                seen_queries.add(term)
                queue.append((term, 1))
        # Complete initial coverage first. Order further work by newly confirmed owners.
        scores = Counter()
        for item in outcomes:
            scores[item["query"]] += item["confirmed"]
        queue.sort(key=lambda pair: (not (pair[0] in seeds and pair[1] == 1), -scores[pair[0]]))
        snapshot()
    return stop("page_budget" if queue else "finished")


def walk(config, search, save, *, clock=time.monotonic):
    """One listing stream. Only per-run pseudonyms leave the reader, inside the sealed result."""
    if (
        config.get("listings_only") is not True
        or config.get("provided") is not None
        or config.get("expand") is not False
        or len(config["queries"]) != 1
        or not config["queries"][0].strip()
    ):
        raise ValueError("invalid stream scope")
    salt = config["salt"]
    if len(bytes.fromhex(salt)) != 32:
        raise ValueError("invalid input")
    capture = config.get("capture_page")
    if capture is not None and (type(capture) is not int or capture < 1):
        raise ValueError("invalid capture page")
    limit = clock() + 24 * 60
    rows = []
    result = {"pages": rows, "stop": "in_progress"}
    while clock() < limit:
        number = len(rows) + 1
        page = search(config["queries"][0], number)
        if page.state == "time_budget":
            break
        entry = {"page": number, "state": page.state}
        rows.append(entry)
        if page.state not in ("ok", "empty"):
            result["stop"] = page.state
            return result
        entry.update(
            owners=[token(salt, n) for n in page.owners],
            unresolved=page.unresolved,
            more=page.more,
        )
        if not page.more:
            result["stop"] = page.end or ("empty" if page.state == "empty" else "no_next")
            return result
        if number == capture:
            result["stop"] = "capture_limit"
            return result
        save(result)
    result["stop"] = "time_budget"
    return result
