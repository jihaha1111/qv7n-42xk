"""In-memory compatibility fixtures. No database or HTTP writes."""

from __future__ import annotations

import csv
from io import StringIO

from .model import integer, iso, url

COLUMNS = "url role target_view_field match_id lookup_id threads_post_key export_key view_lookup_status http_status error fetch_warning_count redirect_observed view_counts_value resolved_at".split()


def csv_result(user, rows, key):
    out = StringIO()
    w = csv.DictWriter(out, fieldnames=COLUMNS)
    w.writeheader()
    for r in rows:
        code = r["code"]
        if r["user"] != user or r["url"] != url(user, code):
            raise ValueError("wrong row")
        ok = r["status"] == "ok" and integer(r.get("views")) is not None
        w.writerow(
            dict(
                url=r["url"],
                role="body",
                target_view_field="body_view_count",
                match_id=code,
                lookup_id=code + ":body",
                threads_post_key=user + "/" + code,
                export_key=key,
                view_lookup_status="resolved" if ok else "missing",
                http_status="200" if ok else "",
                error="" if ok else "missing",
                fetch_warning_count=0,
                redirect_observed="false",
                view_counts_value=r["views"] if ok else "",
                resolved_at=iso(r["measured"]) if ok else "",
            )
        )
    return out.getvalue()


def sample_batches(profile, metrics, ts):
    user = profile["user"]
    header = {
        k: profile[k]
        for k in ("user", "followers", "approx", "name", "bio", "link")
        if k in profile
    }
    out = [dict(step="profile", user=user, profile=dict(header, seen=int(ts * 1000)))]
    posts = {}
    for p in profile["posts"]:
        if p["kind"] != "original" or p["user"] != user:
            continue
        row = {
            k: p[k]
            for k in ("user", "code", "text", "at", "likes", "quotes", "replies", "reposts")
            if k in p
        }
        if p.get("attachments", 0) > 0:
            row["attachmentCount"] = min(20, p["attachments"])
        if not row.get("text") and not any(
            k in row for k in ("attachmentCount", "likes", "quotes", "replies", "reposts")
        ):
            continue
        posts[p["code"]] = dict(row, source="extension", seen=int(ts * 1000))
    views = {}
    for r in metrics:
        if (
            r["status"] != "ok"
            or r.get("user") != user
            or r["code"] not in posts
            or integer(r.get("views")) is None
        ):
            continue
        views[r["code"]] = dict(
            user=user,
            code=r["code"],
            source="views",
            seen=int(r["measured"] * 1000),
            views=r["views"],
            approx={"views": bool(r.get("approx"))},
        )
    for step, batch in [("extension", posts), ("views", views)]:
        rows = list(batch.values())
        for i in range(0, len(rows), 350):
            out.append(dict(step=step, user=user, rows=rows[i : i + 350]))
    return out
