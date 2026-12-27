"""Evidence shared by the recent worker's discovery and detail readers only."""

from __future__ import annotations

from .model import integer
from .parse import dict_or

COUNTS = {
    "views": ("public_view_count", "view_count"),
    "likes": ("like_count",),
    "replies": ("direct_reply_count",),
    "reposts": ("repost_count",),
    "quotes": ("quote_count",),
}
COUNT_KEYS = frozenset(name for names in COUNTS.values() for name in names)


def sponsored(post):
    return any(
        obj.get(key)
        for obj in (post, dict_or(post.get("text_post_app_info")))
        for key in ("is_ad", "is_sponsored", "is_promoted")
    )


def readings(posts):
    """Collapse repeated public records without accepting a disputed field.

    Missing/null observations supply no evidence. A malformed non-null value
    disputes its field even if another copy has a plausible number or zero.
    The second return value prevents falling back to a label after a dispute.
    """
    fields = {}
    for post in posts:
        for obj in (post, dict_or(post.get("text_post_app_info"))):
            for name, aliases in COUNTS.items():
                for key in aliases:
                    value = obj.get(key)
                    if value is not None:
                        fields.setdefault(name, set()).add(integer(value))
    agreed = {
        k: next(iter(values))
        for k, values in fields.items()
        if len(values) == 1 and None not in values
    }
    return agreed, "views" in fields and "views" not in agreed
