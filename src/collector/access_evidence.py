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
