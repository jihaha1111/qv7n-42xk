"""Fixed access categories for the existing anonymous response only."""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from .browser import status_of
from .model import ORIGIN, target

BLOCK = re.compile(
    r"(?P<page_auth>captcha|본인\s*확인|(?:추가\s*)?인증이\s*필요|보안\s*확인이\s*필요|"
    r"(?:authentication|verification|security check) (?:is )?required|"
    r"verify (?:your identity|(?:that )?you(?: are|['’]re) (?:a )?human)|"
    r"confirm it(?: is|['’]s) you)|"
    r"(?P<page_limit>access denied|too many (?:requests|attempts)|"
    r"(?:rate|request)[ -]limit (?:exceeded|reached)|rate[ -]limited|"
    r"temporarily blocked|try again later|요청\s*(?:한도|횟수)(?:가|를)?\s*초과|"
    r"나중에 다시 시도|잠시 후 다시 시도|너무 자주)|"
    r"(?P<page_login>로그인해야|로그인이\s*필요|로그인\s*필수|로그인한 사용자만|"
    r"(?:보려면|보시려면|확인하려면|계속하려면|접근하려면|열람하려면)\s*로그인|"
    r"로그인\s*(?:후|하면|하고|해서|하여|하시면|한 뒤)"
    # Keep this look-ahead before optional whitespace. Otherwise backtracking
    # can turn an invitation to see more content into a mandatory-login match.
    r"(?!\s*더\s*많은\s*(?:내용|게시물|콘텐츠|스레드|글)(?:을|를)?\s*"
    r"(?:볼\s*수|확인할\s*수|둘러볼\s*수))"
    r"\s*(?:계속|.{0,35}?(?:조회|열람|접근|확인|볼 수|이용))|"
    r"(?:sign|log)\s*in(?: or sign up)? (?:to (?:continue|unlock|check|show|reveal|"
    r"(?:see|view|access)\b(?! more\b(?! (?:metrics?|views?|insights?|statistics)\b)))|"
    r"(?:is )?required)|(?:must|need to) (?:log|sign) in|"
    r"(?:views?|metrics?)\s+requires?\s+(?:a\s+)?login)",
    re.I,
)
PRIVATE = re.compile(
    r"this (?:account|profile) is private|(?:이\s*)?(?:계정|프로필)은\s*비공개", re.I
)
LOGIN_TITLES = {"login", "log in", "sign in", "로그인", "로그인하세요", "log in or sign up"}
GATE_PATH = re.compile(
    r"(?P<redirect_login>log[-_]?in|sign[-_]?in|accounts)|"
    r"(?P<redirect_auth>challenge|checkpoint|consent|captcha|verify|two[-_]factor|authwall)|"
    r"(?P<redirect_limit>blocked|suspended|rate[-_]limit|too_many_requests|access_denied)",
    re.I,
)


def gate_route(value):
    """Never follow a location. Exclude a proven profile path from text matching."""
    candidate = value
    try:
        # A valid profile or post name can itself contain 'login' or 'verify'.
        target(ORIGIN + value if value.startswith("/") else value)
    except ValueError:
        pass
    else:
        parsed = urlsplit(value)
        candidate = parsed.query + "#" + parsed.fragment
    gates = {m.lastgroup for m in GATE_PATH.finditer(unquote(candidate))}
    return next(
        (k for k in ("redirect_limit", "redirect_auth", "redirect_login") if k in gates), None
    )


def page_signal(link, text):
    status = status_of(link, 200, text, False)
    if match := BLOCK.search(text):
        return match.lastgroup
    if status == "challenge" and "일시적으로 차단" in text:
        return "page_limit"
    if status in ("challenge", "consent"):
        return "page_auth"
    if status == "login":
        return "page_login"
    if status == "private" or PRIVATE.search(text):
        return "page_private"
    return None if status == "ok" else "page_limit"


# Only explicit response envelopes are machine errors. Never search the raw
# serialized page, display strings, translations or arbitrary nested messages.
ERROR_SIGNALS = {
    "login_required": "page_login",
    "login_needed": "page_login",
    "authentication_required": "page_auth",
    "challenge_required": "page_auth",
    "checkpoint_required": "page_auth",
    "verification_required": "page_auth",
    "two_factor_required": "page_auth",
    "captcha_required": "page_auth",
    "rate_limit_exceeded": "page_limit",
    "rate_limited": "page_limit",
    "too_many_requests": "page_limit",
}
FAILURE_FIELDS = ("message", "error_type", "error_code", "error")
REDIRECT_FIELDS = ("redirect", "redirect_url")
CONTENT_FIELDS = frozenset({"caption", "text", "body", "biography", "description"})
SECONDARY_FIELDS = CONTENT_FIELDS | {
    "suggestions",
    "suggested_users",
    "recommended_posts",
    "related_posts",
    "recommendations",
}
EMBEDDED_FIELDS = SECONDARY_FIELDS | {"quoted_post", "reply_to_post", "reposted_post"}
RESOURCE_FLAGS = ("is_private", "text_post_app_is_private", "is_deleted", "is_unavailable")


def failed(status):
    return isinstance(status, str) and status.strip().lower() in ("error", "fail", "failed")


def _failure_codes(obj):
    if not isinstance(obj, dict):
        return set()
    return {
        code
        for key in FAILURE_FIELDS
        if isinstance(name := obj.get(key), str)
        and (code := ERROR_SIGNALS.get(name.strip().lower()))
    }


def error_signal(scripts):
    """Only classify exact codes in a failed root or one of its direct responses."""
    signals = set()
    for script in scripts:
        for item in script if isinstance(script, list) else (script,):
            if not isinstance(item, dict):
                continue
            failure = failed(item.get("status"))
            errors = item.get("errors")
            grouped = (
                errors is not None
                and errors != []
                and (failure or "data" in item or item.keys() <= {"errors", "extensions", "status"})
            )
            if failure or grouped:
                # A numeric field in the page is not a transport status. Only
                # fixed machine codes from the response itself classify a gate.
                found = _failure_codes(item) | _failure_codes(item.get("error"))
                if grouped:
                    if not isinstance(errors, list) or ("status" in item and not failure):
                        found.add("access_ambiguous")
                    else:
                        for error in errors:
                            found.update(_failure_codes(error) or {"access_ambiguous"})
                signals.update(found or {"access_ambiguous"})
            elif item.keys() <= {"status", *REDIRECT_FIELDS} and any(
                isinstance(item.get(k), str) and gate_route(item[k]) for k in REDIRECT_FIELDS
            ):
                # A URL field is not a witnessed redirect. Do not follow it.
                signals.add("access_ambiguous")
    if len(signals) > 1:
        return "access_ambiguous"
    return next(iter(signals), None)


def evidence_objects(scripts, *, omit=CONTENT_FIELDS):
    """Do not treat user-authored content as a second identity record."""
    stack = [scripts]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
            continue
        if not isinstance(item, dict):
            continue
        stack.extend(v for k, v in item.items() if k not in omit and isinstance(v, (dict, list)))
        yield item


def numeric_reference(value):
    if type(value) not in (int, str):
        return None
    text = str(value)
    if 1 <= len(text) <= 32 and text.isascii() and text.isdecimal():
        return text.lstrip("0") or None
    return None


def resource_signal(scripts, owner, codes):
    """An extra record can refute access but cannot establish an item hold."""
    ambiguous = False
    conflict = None
    references = {}
    for item in evidence_objects(scripts):
        account = item.get("username")
        same_account = (
            isinstance(account, str) and account.strip().lower().removeprefix("@") == owner
        )
        key = item.get("code")
        same_post = isinstance(key, str) and key in codes
        if not (same_account or same_post):
            continue
        # Compare only the same numeric field at the same level in this
        # response. Do not persist identifiers or join different namespaces.
        if same_account != same_post and (ref := numeric_reference(item.get("pk"))):
            group = ("author", owner) if same_account else ("post", key)
            if references.setdefault(group, ref) != ref:
                conflict = "author_mismatch" if same_account else "conflicting_data"
        evidence = [item]
        if same_post and isinstance(item.get("text_post_app_info"), dict):
            evidence.append(item["text_post_app_info"])
        for record in evidence:
            for flag in RESOURCE_FLAGS:
                value = record.get(flag)
                if value is None or value is False:
                    continue
                if value is True and flag in ("is_private", "text_post_app_is_private"):
                    return "private_flag"
                ambiguous = True
    return "access_ambiguous" if ambiguous else conflict
