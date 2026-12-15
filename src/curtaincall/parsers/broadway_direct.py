"""Optional read-only parser for lottery.broadwaydirect.com pages (graceful 403 fallback)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

import httpx
from bs4 import BeautifulSoup

from curtaincall.models import ET, slugify_title
from curtaincall.parsers.base import parse_price_range, polite_get

BD_INDEX_URL = "https://lottery.broadwaydirect.com/"
BD_CHECK_STATUS_URL = "https://lottery.broadwaydirect.com/check-status/"


@dataclass
class BDShowSummary:
    title: str
    slug: str
    show_url: str
    price_min: float | None = None
    price_max: float | None = None


@dataclass
class BDWindowRow:
    curtain_at: datetime
    status_text: str
    is_active: bool
    window_open_at: datetime | None
    window_close_at: datetime | None
    ticket_limit: int
    price_min: float | None
    price_max: float | None
    price_display: str
    entry_url: str


@dataclass
class BDEnrichResult:
    ok: bool
    reason: str = ""
    rows: list[BDWindowRow] = field(default_factory=list)


def parse_broadway_direct_index(html: str) -> list[BDShowSummary]:
    """Extract Broadway Direct NY shows and lottery detail URLs from index HTML."""
    soup = BeautifulSoup(html, "html.parser")
    results: list[BDShowSummary] = []
    seen_urls: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if "/show/" not in href:
            continue
        if href in seen_urls:
            continue
        seen_urls.add(href)
        card = a.parent
        block_text = card.get_text(" ", strip=True) if card else ""
        title_el = card.find(["h2", "h3", "h4"]) if card else None
        title = title_el.get_text(" ", strip=True) if title_el else ""
        if not title:
            slug_part = href.rstrip("/").split("/")[-1]
            title = slug_part.replace("-", " ").title()
        pmin, pmax = parse_price_range(block_text)
        results.append(
            BDShowSummary(
                title=title,
                slug=slugify_title(title),
                show_url=href,
                price_min=pmin,
                price_max=pmax,
            )
        )
    return results


def _parse_bd_curtain(raw: str) -> datetime | None:
    cleaned = re.sub(r"\s+", " ", raw.strip())
    for fmt in ("%m/%d/%y, %I:%M %p", "%m/%d/%Y, %I:%M %p", "%m/%d/%y %I:%M %p"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=ET)
        except ValueError:
            continue
    return None


def _parse_time_ampm(raw: str) -> time | None:
    m = re.search(r"(\d{1,2}):(\d{2})\s*(am|pm)", raw, re.IGNORECASE)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2))
    ampm = m.group(3).lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    return time(hour, minute)


def parse_broadway_direct_show(
    html: str,
    *,
    show_url: str,
    now_et: datetime | None = None,
) -> list[BDWindowRow]:
    """Parse Current Lotteries HTML table from a Broadway Direct show page."""
    ref_now = (now_et or datetime.now(ET)).astimezone(ET)
    soup = BeautifulSoup(html, "html.parser")
    rows_out: list[BDWindowRow] = []

    for tr in soup.select("table tbody tr"):
        tds = tr.find_all("td")
        if len(tds) < 4:
            continue
        curtain_dt = _parse_bd_curtain(tds[0].get_text(" ", strip=True))
        if curtain_dt is None:
            continue
        status_text = re.sub(r"\s+", " ", tds[1].get_text(" ", strip=True))
        limit_match = re.search(r"\d+", tds[2].get_text(" ", strip=True))
        ticket_limit = int(limit_match.group(0)) if limit_match else 2
        price_display = tds[3].get_text(" ", strip=True)
        pmin, pmax = parse_price_range(price_display)

        entry_url = show_url
        if len(tds) >= 5:
            link = tds[4].find("a", href=True)
            if link:
                entry_url = link["href"].strip()

        is_active = "active" in status_text.lower()
        open_at: datetime | None = None
        close_at: datetime | None = None

        if is_active:
            close_t = _parse_time_ampm(status_text) or time(15, 0)
            close_date = ref_now.date() if "today" in status_text.lower() else (curtain_dt.date() - timedelta(days=1))
            close_at = datetime.combine(close_date, close_t, tzinfo=ET)
            open_at = datetime.combine(close_date, time(9, 0), tzinfo=ET)
        else:
            m_open = re.search(
                r"Opens\s+(\d{1,2}/\d{1,2}/\d{2,4})\s+at\s+(\d{1,2}:\d{2}\s*(?:am|pm))",
                status_text,
                re.IGNORECASE,
            )
            if m_open:
                d_str, t_str = m_open.group(1), m_open.group(2)
                for dfmt in ("%m/%d/%y", "%m/%d/%Y"):
                    try:
                        d_val = datetime.strptime(d_str, dfmt).date()
                        t_val = _parse_time_ampm(t_str) or time(9, 0)
                        open_at = datetime.combine(d_val, t_val, tzinfo=ET)
                        close_at = datetime.combine(d_val, time(15, 0), tzinfo=ET)
                        break
                    except ValueError:
                        continue

        rows_out.append(
            BDWindowRow(
                curtain_at=curtain_dt,
                status_text=status_text,
                is_active=is_active,
                window_open_at=open_at,
                window_close_at=close_at,
                ticket_limit=ticket_limit,
                price_min=pmin,
                price_max=pmax,
                price_display=price_display,
                entry_url=entry_url,
            )
        )
    return rows_out


async def enrich_broadway_direct_show(
    show_url: str,
    *,
    now_et: datetime | None = None,
    client: httpx.AsyncClient | None = None,
) -> BDEnrichResult:
    """Optionally enrich a BD show page; cleanly handles HTTP 403/429 without evasion."""
    res = await polite_get(show_url, client=client)
    if not res.ok:
        return BDEnrichResult(ok=False, reason=res.reason)
    rows = parse_broadway_direct_show(res.text, show_url=show_url, now_et=now_et)
    return BDEnrichResult(ok=True, rows=rows)
