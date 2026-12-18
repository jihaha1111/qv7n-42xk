"""Select the exact original and requested slot(s) without alias fallbacks."""

from __future__ import annotations

import hashlib

from .browser import status_of
from .codec import MediaIssue, cdn, require
from .model import handle, target, url
from .parse import Document, dict_or, objects, owner_of


def plan(entries):
    require(isinstance(entries, list) and 0 < len(entries) <= 700)
    seen = set()
    total = 0
    for row in entries:
        require(isinstance(row, list) and len(row) == 4)
        user, code, n, mask = row
        require(handle(user) == user and target(url(user, code)) == (user, code))
        require(type(n) is int and 1 <= n <= 20 and type(mask) is int and 0 <= mask < (1 << n) - 1)
        require(code not in seen)
        seen.add(code)
        total += n - mask.bit_count()
    require(total <= 950)
    return entries


def choose(asset, largest=False):
    if not isinstance(asset, dict):
        return
    moving = (
        asset.get("media_type") == 2
        or bool(asset.get("video_versions"))
        or bool(asset.get("video_duration"))
    )
    options = (
        asset.get("video_versions")
        if moving
        else dict_or(asset.get("image_versions2")).get("candidates")
    )
    if not isinstance(options, list):
        return
    candidates = []
    for r in options:
        if not isinstance(r, dict):
            continue
        try:
            source = r.get("url")
            cdn(source)
            w, h = int(r.get("width") or 0), int(r.get("height") or 0)
            if not (0 <= w <= 18000 and 0 <= h <= 18000):
                continue
        except (ValueError, TypeError, MediaIssue, OverflowError):
            continue
        long = max(w, h)
        limit = 854 if moving else 1280
        rank = (w * h, long) if largest else (long >= limit, -long if long >= limit else long)
        candidates.append((rank, source))
    if candidates:
        return ("video" if moving else "photo", max(candidates)[1])


def select(entry, status, loc, body, largest=False):
    user, code, n, mask = entry
    doc = Document(body)
    state = status_of(loc, status, " ".join(doc.text), False)
    if state != "ok":
        return state, {}
    if status != 200 or loc != url(user, code) or not body:
        return "unverified", {}
    for label in ("canonical", "og:url"):
        link = doc.meta.get(label)
        if link:
            try:
                if target(link) != (user, code):
                    return "mismatch", {}
            except ValueError:
                return "mismatch", {}
    choices = {}
    identities = {}
    seen = False
    for obj in objects(doc.scripts):
        if obj.get("code") != code:
            continue
        who = owner_of(obj.get("user"))
        if who is None:
            continue
        if who != user:
            return "mismatch", {}
        ap = dict_or(obj.get("text_post_app_info"))
        if (
            ap.get("reply_to_post_id")
            or obj.get("reply_to_post_id")
            or ap.get("is_reply")
            or ap.get("reposted_post")
            or obj.get("is_reply")
        ):
            return "relation", {}
        seen = True
        assets = obj.get("carousel_media")
        if not isinstance(assets, list) or not assets:
            if not (obj.get("video_versions") or obj.get("image_versions2")):
                continue
            assets = [obj]
        if len(assets) != n or obj.get("carousel_media_count") not in (n, None, 0):
            return "count_changed", {}
        for pos, asset in enumerate(assets):
            if mask & (1 << pos):
                continue
            option = choose(asset, largest=largest)
            if not option:
                continue
            ident = str(asset.get("pk") or asset.get("id") or "")
            if pos in identities and ident and identities[pos] != ident:
                return "ambiguous", {}
            if ident:
                identities[pos] = ident
            if pos in choices and option[0] != choices[pos][0]:
                return "ambiguous", {}
            choices[pos] = option
    if not choices:
        return ("no_sources" if seen else "unverified"), {}
    result = {}
    for k, (kind, source) in choices.items():
        origin = hashlib.sha256(f"{code}/{k}/{identities.get(k, '')}/{kind}".encode()).hexdigest()
        result[k] = (kind, source, origin)
    return ("ok" if len(choices) == n - mask.bit_count() else "partial"), result
