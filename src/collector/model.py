from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import unquote, urlsplit

ORIGIN = "https://www.threads.com"
HOSTS = {"threads.net", "www.threads.net", "threads.com", "www.threads.com"}
ID = re.compile(r"[a-z0-9_](?:[a-z0-9_.]{0,28}[a-z0-9_])?", re.ASCII)
CODE = re.compile(r"[A-Za-z0-9_-]{3,64}", re.ASCII)
LIMIT = 999_999_999_999_999


def handle(value):
    if not isinstance(value, str):
        raise ValueError("bad handle")
    name = value.strip().lower().removeprefix("@")
    if not ID.fullmatch(name) or ".." in name:
        raise ValueError("bad handle")
    return name


def target(raw):
    """Return owner and optional code. Never follow arbitrary input URLs."""
    if not isinstance(raw, str) or len(raw) > 4096 or any(ch.isspace() for ch in raw):
        raise ValueError("bad link")
    u = urlsplit(raw)
    if u.scheme != "https" or u.netloc.lower() not in HOSTS or "\\" in raw:
        raise ValueError("unexpected origin")
    parts = u.path.removeprefix("/").removesuffix("/").split("/")
    if not parts[0].startswith(("@", "%40")):
        raise ValueError("missing owner")
    name = handle(unquote(parts[0]))
    if len(parts) == 1:
        return name, None
    if len(parts) == 3 and parts[1] == "post" and CODE.fullmatch(parts[2]):
        return name, parts[2]
    raise ValueError("bad path")


def url(owner, code=None):
    path = ORIGIN + "/@" + handle(owner)
    if code is None:
        return path
    if not CODE.fullmatch(code):
        raise ValueError("bad code")
    return path + "/post/" + code


def iso(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def integer(n):
    if isinstance(n, str) and n.isascii() and n.isdecimal() and len(n) <= 15:
        n = int(n)
    return n if type(n) is int and 0 <= n <= LIMIT else None


NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*[KkMmBb천만억]?"
MULT = {"": 1, "k": 1000, "m": 1000000, "b": 1000000000, "천": 1000, "만": 10000, "억": 100000000}


def parse_number(text):
    text = text.strip()
    if not re.fullmatch(NUMBER, text, re.ASCII) or len(text) > 30:
        return None
    unit = text[-1].lower() if text[-1].lower() in MULT else ""
    body = text[:-1] if unit else text
    if "." in body and not unit:
        return None
    try:
        value = Decimal(body.replace(",", "").strip()) * MULT[unit]
    except InvalidOperation:
        return None
    if value != int(value) or integer(int(value)) is None:
        return None
    return int(value), bool(unit)
