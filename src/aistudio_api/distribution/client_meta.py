"""Client observations shared by the claim portal and HTTP / WebSocket API."""

from __future__ import annotations

import re
from typing import NamedTuple

from starlette.requests import HTTPConnection

from .store import normalize_client_ip


class ClientMetadata(NamedTuple):
    ip: str
    country: str
    user_agent: str


def extract_client_metadata(conn: HTTPConnection) -> ClientMetadata:
    host = str(conn.client.host).strip().lower() if conn.client else ""
    ip = host
    country = ""
    if host in ("127.0.0.1", "::1", "localhost", "testclient"):
        ip = next(
            (
                value
                for header in ("cf-connecting-ip", "x-real-ip", "x-forwarded-for")
                for value in conn.headers.get(header, "").split(",")
                if value.strip()
            ),
            host,
        )
        code = conn.headers.get("cf-ipcountry", "").strip()
        if re.fullmatch("[a-zA-Z]{2,8}", code) and code.upper() != "XX":
            country = code.upper()
    ua = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", conn.headers.get("user-agent", ""))
    return ClientMetadata(normalize_client_ip(ip), country, ua.strip()[:256])


def summarize_user_agent(ua: str) -> str:
    """Best-effort label for the admin panel. Never used for matching players."""
    text = ua.lower()
    for pattern, name in (
        (r"\bsillytavern\b", "SillyTavern"),
        (r"\brisu(?:ai)?\b", "Risu"),
        (r"\bpython-httpx\b", "python-httpx"),
        (r"\bcurl\b", "curl"),
        (r"\bnode\b", "node"),
    ):
        if re.search(pattern, text):
            return name

    system = ""
    if "iphone" in text or "ipad" in text:
        system = "iPad" if "ipad" in text else "iPhone"
        if version := re.search(r"\bos (\d+(?:[._]\d+)?)", text):
            system += f" (iOS {version[1].replace('_', '.')})"
    elif "android" in text:
        system = "Android"
    elif "macintosh" in text or "mac os x" in text:
        system = "macOS"
    elif "windows" in text:
        system = "Windows"
    elif "linux" in text:
        system = "Linux"

    for pattern, browser in (
        (r"\bedg(?:e|a|ios)?/", "Edge"),
        (r"\b(?:firefox|fxios)/", "Firefox"),
        (r"\b(?:chrome|crios|chromium)/", "Chrome"),
        (r"\bsafari/", "Safari"),
    ):
        if re.search(pattern, text):
            return f"{system} · {browser}" if system else browser
    return system or ua.strip().split("/", 1)[0][:32]
