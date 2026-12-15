"""Optional read-only parser for luckyseat.com show pages (graceful 403 fallback)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

import httpx
from bs4 import BeautifulSoup

from curtaincall.models import ET
from curtaincall.parsers.base import parse_price_range, polite_get

LUCKY_SEAT_RESULTS_URL = "https://www.luckyseat.com/dash/results"


@dataclass
class LuckySeatShowDetails:
    title: str
    next_drawing_text: str = ""
    entries_close_at: datetime | None = None
    price_min: float | None = None
    price_max: float | None = None
    price_display: str = ""
    ticket_limit: int = 2


@dataclass
class LuckySeatEnrichResult:
    ok: bool
    reason: str = ""
    details: LuckySeatShowDetails | None = None


def _parse_lucky_seat_dt(raw: str) -> datetime | None:
    cleaned = re.sub(r"\s+", " ", raw.strip())
    # Remove trailing EST/EDT before parsing with ET ZoneInfo
    cleaned_no_tz = re.sub(r"\s+(EST|EDT|ET)$", "", cleaned, flags=re.IGNORECASE).strip()
    for fmt in (
        "%A, %B %d, %Y %I:%M %p",
        "%B %d, %Y %I:%M %p",
        "%A, %B %d, %Y",
    ):
        try:
            return datetime.strptime(cleaned_no_tz, fmt).replace(tzinfo=ET)
        except ValueError:
            continue
    return None


def parse_lucky_seat_show(html: str) -> LuckySeatShowDetails:
    """Parse Lucky Seat show page metadata (price, ticket limit, entries close)."""
    soup = BeautifulSoup(html, "html.parser")
    h1 = soup.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else ""
    text = soup.get_text("\n", strip=True)

    # Extract label/value blocks if structured, else fallback to line scan
    fields: dict[str, str] = {}
    for row in soup.select(".info-row"):
        lbl = row.select_one(".label")
        val = row.select_one(".value")
        if lbl and val:
            fields[lbl.get_text(" ", strip=True).lower()] = val.get_text(" ", strip=True)

    if not fields:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for i, line in enumerate(lines[:-1]):
            low = line.lower()
            if low in ("next drawing", "ticket price", "ticket limit", "entries close", "drawing time"):
                fields[low] = lines[i + 1]

    price_display = fields.get("ticket price", "")
    pmin, pmax = parse_price_range(price_display)
    limit_raw = fields.get("ticket limit", "2")
    m_lim = re.search(r"\d+", limit_raw)
    ticket_limit = int(m_lim.group(0)) if m_lim else 2
    close_at = _parse_lucky_seat_dt(fields.get("entries close", ""))

    return LuckySeatShowDetails(
        title=title,
        next_drawing_text=fields.get("next drawing", ""),
        entries_close_at=close_at,
        price_min=pmin,
        price_max=pmax,
        price_display=price_display,
        ticket_limit=ticket_limit,
    )


async def enrich_lucky_seat_show(
    show_url: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> LuckySeatEnrichResult:
    """Optionally enrich a Lucky Seat show page; cleanly handles HTTP 403/429."""
    res = await polite_get(show_url, client=client)
    if not res.ok:
        return LuckySeatEnrichResult(ok=False, reason=res.reason)
    details = parse_lucky_seat_show(res.text)
    return LuckySeatEnrichResult(ok=True, details=details)
