"""Shared HTTP helpers, price parsing, platform detection, and ET date utilities."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

import httpx

from curtaincall.models import ET, Platform

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; CurtainCall/0.1; +https://github.com/local/curtaincall)"
)


@dataclass
class FetchResult:
    ok: bool
    status_code: int
    text: str = ""
    reason: str = ""


async def polite_get(
    url: str,
    *,
    timeout: float = 15.0,
    client: httpx.AsyncClient | None = None,
) -> FetchResult:
    """Perform a single polite GET without retrying WAF blocks (403/429)."""
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    }
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
    try:
        resp = await client.get(url, headers=headers)
        if resp.status_code in (403, 429):
            return FetchResult(
                ok=False,
                status_code=resp.status_code,
                reason=f"http_{resp.status_code}_skipped",
            )
        if resp.status_code >= 400:
            return FetchResult(
                ok=False,
                status_code=resp.status_code,
                reason=f"http_{resp.status_code}",
            )
        return FetchResult(ok=True, status_code=resp.status_code, text=resp.text)
    except httpx.HTTPError as exc:
        return FetchResult(ok=False, status_code=0, reason=f"network_error:{type(exc).__name__}")
    finally:
        if owns_client:
            await client.aclose()


def parse_price_range(raw: str | None) -> tuple[float | None, float | None]:
    """Parse strings like '$55/65', '$49', '$20.64', '$35 +fee', '$49.00 ($40 + $6 fee)'."""
    if not raw:
        return (None, None)
    text = re.sub(r"\([^)]*\)", "", raw).strip()
    if "%" in text or text == "?" or "$" not in text:
        return (None, None)
    vals: list[float] = []
    for a, b in re.findall(
        r"\$\s*(\d+(?:\.\d{1,2})?)(?:\s*/\s*\$?\s*(\d+(?:\.\d{1,2})?))?",
        text,
    ):
        vals.append(float(a))
        if b:
            vals.append(float(b))
    if not vals:
        return (None, None)
    return (min(vals), max(vals))


def detect_platform(url: str | None, show_title: str = "") -> Platform:
    """Infer official lottery/rush platform from entry URL or show title."""
    u = (url or "").lower()
    t = show_title.lower()
    if "broadwaydirect.com" in u:
        return Platform.broadway_direct
    if "luckyseat.com" in u:
        return Platform.lucky_seat
    if "telecharge.com" in u or "socialtoaster.com" in u:
        return Platform.telecharge
    if "todaytix.com" in u:
        return Platform.todaytix
    if "hamiltonmusical.com" in u or (not u and "hamilton" in t):
        return Platform.hamilton
    if "hamilton" in t and "broadwaydirect" not in u:
        return Platform.hamilton
    return Platform.other


def parse_expire_dt(raw: str | None) -> datetime | None:
    """Parse bwayrush 'expire' values like '2026-12-10 10:00' or '2026-12-09' in ET."""
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=ET)
        except ValueError:
            continue
    try:
        d = date.fromisoformat(s[:10])
        return datetime.combine(d, time(23, 59), tzinfo=ET)
    except ValueError:
        return None


def parse_json_safe(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        return payload
    raise ValueError("Expected JSON object payload")
