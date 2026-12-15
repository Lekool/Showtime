"""Parser for https://bwayrush.com/__data.json (SvelteKit devalue catalog)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

import httpx

from curtaincall.models import (
    ET,
    AnnouncementItem,
    ChannelType,
    Platform,
    Show,
    slugify_title,
)
from curtaincall.parsers.base import (
    detect_platform,
    parse_expire_dt,
    parse_price_range,
    polite_get,
)

BWAYRUSH_DATA_URL = "https://bwayrush.com/__data.json"


@dataclass
class RawDiscountOffer:
    kind: str  # "lotto" | "rush" | "special"
    channel: ChannelType
    platform: Platform
    price_display: str
    price_min: float | None
    price_max: float | None
    entry_url: str
    special_name: str | None = None
    note: str | None = None
    expire_at: datetime | None = None


@dataclass
class BwayRushShowRecord:
    show: Show
    curtains_et: list[datetime] = field(default_factory=list)
    offers: list[RawDiscountOffer] = field(default_factory=list)


@dataclass
class BwayRushCatalog:
    current_monday: date
    shows: list[BwayRushShowRecord]
    announcements: list[AnnouncementItem]


def decode_sveltekit_data(arr: list[Any], idx: Any, _depth: int = 0) -> Any:
    """Decode SvelteKit devalue indexed array payload safely."""
    if _depth > 32:
        return None
    if not isinstance(idx, int):
        return idx
    if idx < 0:
        return None
    if idx >= len(arr):
        return None
    val = arr[idx]
    if isinstance(val, list):
        return [decode_sveltekit_data(arr, item, _depth + 1) for item in val]
    if isinstance(val, dict):
        return {k: decode_sveltekit_data(arr, v, _depth + 1) for k, v in val.items()}
    return val


def _as_list(val: Any) -> list[dict[str, Any]]:
    if val is None:
        return []
    if isinstance(val, list):
        return [x for x in val if isinstance(x, dict)]
    if isinstance(val, dict):
        return [val]
    return []


def _parse_hhmm(raw: str | None) -> time | None:
    if not raw:
        return None
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", raw)
    if not m:
        return None
    return time(int(m.group(1)), int(m.group(2)))


def _parse_date_opt(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


def _build_curtains(
    thisweek: list[dict[str, Any]] | None,
    monday: date,
    start_date: date | None,
    end_date: date | None,
    *,
    weeks: int = 2,
) -> list[datetime]:
    """Expand weekly schedule grid for current week + next week (for advance lotteries)."""
    if not thisweek:
        return []
    curtains: list[datetime] = []
    for week_offset in range(weeks):
        base_mon = monday + timedelta(days=7 * week_offset)
        for day_idx, day_obj in enumerate(thisweek[:7]):
            if not isinstance(day_obj, dict):
                continue
            perf_date = base_mon + timedelta(days=day_idx)
            if start_date and perf_date < start_date:
                continue
            if end_date and perf_date > end_date:
                continue
            for key in ("m", "e"):
                t = _parse_hhmm(day_obj.get(key))
                if t is not None:
                    curtains.append(datetime.combine(perf_date, t, tzinfo=ET))
    return sorted(curtains)


def _extract_offers(
    raw_show: dict[str, Any],
    show_title: str,
    now_et: datetime,
) -> list[RawDiscountOffer]:
    offers: list[RawDiscountOffer] = []
    fallback_url = raw_show.get("link") or "https://bwayrush.com/"

    # 1. Lotteries (digital, mobile, or named special lotteries)
    for item in _as_list(raw_show.get("lotto")):
        itype = (item.get("type") or "").strip().lower()
        note = (item.get("note") or "").strip() or None
        if itype == "in-person":
            continue
        expire_at = parse_expire_dt(item.get("expire"))
        if expire_at is not None and expire_at < now_et:
            continue

        entry_url = (item.get("link") or fallback_url).strip()
        platform = detect_platform(entry_url, show_title)
        price_str = (item.get("price") or "").strip()
        pmin, pmax = parse_price_range(price_str)

        if itype in ("", "digital"):
            channel = (
                ChannelType.mobile_lottery
                if platform in (Platform.todaytix, Platform.hamilton)
                else ChannelType.digital_lottery
            )
            special_name = note
        elif itype == "mobile":
            channel = ChannelType.mobile_lottery
            special_name = note
        elif "club" in itype:
            # e.g. Maybe Happy Ending "club 2064" runs daily on Telecharge SocialToaster
            channel = ChannelType.digital_lottery
            special_name = item.get("type")
        else:
            # e.g. SELECT79, 15th anniv.
            channel = ChannelType.special_draw
            special_name = item.get("type") or note

        offers.append(
            RawDiscountOffer(
                kind="lotto",
                channel=channel,
                platform=platform,
                price_display=price_str,
                price_min=pmin,
                price_max=pmax,
                entry_url=entry_url,
                special_name=special_name,
                note=note,
                expire_at=expire_at,
            )
        )

    # 2. Digital / Mobile Rush (explicitly exclude in-person/student rush)
    for item in _as_list(raw_show.get("rush")):
        itype = (item.get("type") or "").strip().lower()
        if itype not in ("digital", "mobile"):
            continue
        expire_at = parse_expire_dt(item.get("expire"))
        if expire_at is not None and expire_at < now_et:
            continue
        entry_url = (item.get("link") or fallback_url).strip()
        platform = detect_platform(entry_url, show_title)
        price_str = (item.get("price") or "").strip()
        pmin, pmax = parse_price_range(price_str)
        channel = (
            ChannelType.mobile_rush
            if itype == "mobile" or platform == Platform.todaytix
            else ChannelType.digital_rush
        )
        offers.append(
            RawDiscountOffer(
                kind="rush",
                channel=channel,
                platform=platform,
                price_display=price_str,
                price_min=pmin,
                price_max=pmax,
                entry_url=entry_url,
                note=(item.get("note") or "").strip() or None,
                expire_at=expire_at,
            )
        )

    # 3. Special flash draws (only if explicitly draw/lottery-oriented and not student/military)
    for item in _as_list(raw_show.get("special")):
        itype = (item.get("type") or "").strip().lower()
        if itype in ("student", "military", "hiptix", "linctix", "30 under 30", "mtc35", "nyc undergrads"):
            continue
        if "lottery" not in itype and "select" not in itype and "draw" not in itype:
            continue
        expire_at = parse_expire_dt(item.get("expire"))
        if expire_at is not None and expire_at < now_et:
            continue
        entry_url = (item.get("link") or fallback_url).strip()
        price_str = (item.get("price") or "").strip()
        pmin, pmax = parse_price_range(price_str)
        offers.append(
            RawDiscountOffer(
                kind="special",
                channel=ChannelType.special_draw,
                platform=detect_platform(entry_url, show_title),
                price_display=price_str,
                price_min=pmin,
                price_max=pmax,
                entry_url=entry_url,
                special_name=item.get("type") or item.get("special_name"),
                note=(item.get("note") or "").strip() or None,
                expire_at=expire_at,
            )
        )

    return offers


def parse_bwayrush_payload(
    payload: dict[str, Any],
    *,
    now_et: datetime | None = None,
) -> BwayRushCatalog:
    """Parse raw JSON object from https://bwayrush.com/__data.json."""
    ref_now = (now_et or datetime.now(ET)).astimezone(ET)
    nodes = payload.get("nodes") or []
    if len(nodes) < 2 or "data" not in nodes[1]:
        raise ValueError("Unexpected bwayrush __data.json structure")
    arr = nodes[1]["data"]
    root = decode_sveltekit_data(arr, 0)
    if not isinstance(root, dict) or "shows" not in root:
        raise ValueError("Decoded bwayrush root missing 'shows'")

    monday_raw = str(root.get("currentMonday") or "")
    if len(monday_raw) == 8 and monday_raw.isdigit():
        current_monday = date(
            int(monday_raw[:4]), int(monday_raw[4:6]), int(monday_raw[6:8])
        )
    else:
        today_d = ref_now.date()
        current_monday = today_d - timedelta(days=today_d.weekday())

    records: list[BwayRushShowRecord] = []
    for raw_show in root.get("shows") or []:
        if not isinstance(raw_show, dict):
            continue
        title = (raw_show.get("title") or "").strip()
        if not title:
            continue
        slug = slugify_title(title)
        start_d = _parse_date_opt(raw_show.get("start"))
        open_d = _parse_date_opt(raw_show.get("open"))
        end_d = _parse_date_opt(raw_show.get("end"))
        offers = _extract_offers(raw_show, title, ref_now)
        curtains = _build_curtains(raw_show.get("thisweek"), current_monday, start_d, end_d)

        show = Show(
            slug=slug,
            external_id=raw_show.get("id"),
            title=title,
            theater=(raw_show.get("theater") or "").strip(),
            official_url=raw_show.get("link"),
            start_date=start_d,
            opening_date=open_d,
            closing_date=end_d,
            has_lottery=any(
                o.channel in (ChannelType.digital_lottery, ChannelType.mobile_lottery)
                for o in offers
            ),
            has_digital_rush=any(
                o.channel in (ChannelType.digital_rush, ChannelType.mobile_rush)
                for o in offers
            ),
            has_special=any(o.channel == ChannelType.special_draw for o in offers),
        )
        records.append(BwayRushShowRecord(show=show, curtains_et=curtains, offers=offers))

    announcements: list[AnnouncementItem] = []
    for ann in root.get("announcements") or []:
        if isinstance(ann, dict) and ann.get("title"):
            announcements.append(
                AnnouncementItem(
                    id=str(ann.get("id") or f"{ann['title']}:{ann.get('lastUpdated', '')}"),
                    title=str(ann["title"]),
                    text=str(ann.get("text") or ""),
                    last_updated=str(ann.get("lastUpdated") or ""),
                )
            )

    return BwayRushCatalog(
        current_monday=current_monday,
        shows=records,
        announcements=announcements,
    )


async def fetch_bwayrush_catalog(
    *,
    now_et: datetime | None = None,
    timeout: float = 15.0,
    client: httpx.AsyncClient | None = None,
) -> BwayRushCatalog:
    """Fetch and parse live https://bwayrush.com/__data.json."""
    res = await polite_get(BWAYRUSH_DATA_URL, timeout=timeout, client=client)
    if not res.ok:
        raise RuntimeError(f"Failed to fetch bwayrush catalog: {res.reason}")
    payload = json.loads(res.text)
    return parse_bwayrush_payload(payload, now_et=now_et)
