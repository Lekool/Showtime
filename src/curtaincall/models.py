"""Domain and API Pydantic v2 models for CurtainCall."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, date, datetime
from enum import Enum
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

ET = ZoneInfo("America/New_York")


def ensure_utc(dt: datetime) -> datetime:
    """Return a timezone-aware datetime normalized to UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ET).astimezone(UTC)
    return dt.astimezone(UTC)


def to_et(dt: datetime) -> datetime:
    """Return a timezone-aware datetime normalized to America/New_York."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ET)
    return dt.astimezone(ET)


def slugify_title(title: str) -> str:
    """Normalize a show title into a stable URL-safe canonical slug."""
    cleaned = title.lower()
    cleaned = re.sub(r"\(ny[c]?\)", "", cleaned)
    cleaned = cleaned.replace("™", "").replace("®", "").replace("&", " and ")
    cleaned = re.sub(r"[^a-z0-9]+", "-", cleaned)
    return cleaned.strip("-")


class Platform(str, Enum):
    broadway_direct = "broadway_direct"
    telecharge = "telecharge"
    lucky_seat = "lucky_seat"
    todaytix = "todaytix"
    hamilton = "hamilton"
    other = "other"


class ChannelType(str, Enum):
    digital_lottery = "digital_lottery"
    mobile_lottery = "mobile_lottery"
    digital_rush = "digital_rush"
    mobile_rush = "mobile_rush"
    special_draw = "special_draw"


class ShowTier(str, Enum):
    must_see = "must_see"
    high = "high"
    nice_to_have = "nice_to_have"
    exclude = "exclude"
    unrated = "unrated"


TIER_WEIGHTS: dict[ShowTier, int] = {
    ShowTier.must_see: 100,
    ShowTier.high: 60,
    ShowTier.nice_to_have: 25,
    ShowTier.unrated: 10,
    ShowTier.exclude: 0,
}


class EntryStatus(str, Enum):
    pending = "pending"
    entered = "entered"
    skipped = "skipped"
    won = "won"
    lost = "lost"
    claimed = "claimed"
    expired = "expired"


class AlertEventType(str, Enum):
    win = "WIN"
    verify_email = "VERIFY_EMAIL"
    waitlist = "WAITLIST"
    loss = "LOSS"
    ignore = "IGNORE"


class AlertStatus(str, Enum):
    active = "active"
    claimed = "claimed"
    passed = "passed"
    expired = "expired"


class Show(BaseModel):
    slug: str
    external_id: int | None = None
    title: str
    theater: str = ""
    official_url: str | None = None
    start_date: date | None = None
    opening_date: date | None = None
    closing_date: date | None = None
    retail_estimate_usd: float = 165.0
    first_seen_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    notified_new: bool = False
    notified_closing_date: str | None = None
    has_lottery: bool = False
    has_digital_rush: bool = False
    has_special: bool = False


class AnnouncementItem(BaseModel):
    id: str
    title: str
    text: str
    last_updated: str


class Opportunity(BaseModel):
    id: str
    show_slug: str
    show_title: str
    theater: str = ""
    closing_date: date | None = None
    platform: Platform
    channel: ChannelType
    curtain_at: datetime
    slot_type: Literal["matinee", "evening"]
    window_open_at: datetime
    window_close_at: datetime
    draw_times_et: list[str] = Field(default_factory=list)
    claim_window_minutes: int = 60
    price_min_usd: float | None = None
    price_max_usd: float | None = None
    price_display: str = ""
    ticket_limit: int = 2
    entry_url: str
    check_status_url: str | None = None
    special_name: str | None = None
    note: str | None = None

    @classmethod
    def make_id(
        cls,
        show_slug: str,
        platform: Platform,
        channel: ChannelType,
        curtain_at: datetime,
    ) -> str:
        curtain_utc = ensure_utc(curtain_at).isoformat()
        raw = f"{show_slug}|{platform.value}|{channel.value}|{curtain_utc}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class DaySlotRule(BaseModel):
    days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4, 5, 6])
    slots: list[Literal["matinee", "evening"]] = Field(default_factory=lambda: ["matinee", "evening"])
    earliest_time: str | None = None
    latest_time: str | None = None


class DateRange(BaseModel):
    start: date
    end: date


class SchedulePolicy(BaseModel):
    raw_text: str = "any day, 2 tickets, max $65"
    day_slot_rules: list[DaySlotRule] = Field(default_factory=lambda: [DaySlotRule()])
    excluded_days: list[int] = Field(default_factory=list)
    blackout_dates: list[DateRange] = Field(default_factory=list)
    include_dates: list[DateRange] | None = None
    default_tickets: int = Field(default=2, ge=1, le=4)
    max_price_usd: float = Field(default=65.0, ge=0.0)
    channels: list[ChannelType] = Field(
        default_factory=lambda: [
            ChannelType.digital_lottery,
            ChannelType.mobile_lottery,
            ChannelType.digital_rush,
            ChannelType.mobile_rush,
            ChannelType.special_draw,
        ]
    )
    closing_soon_days: int = Field(default=30, ge=1, le=180)
    bd_slot_cap_strategy: Literal["strict_top_tier", "enter_all_warn"] = "strict_top_tier"
    include_unrated: bool = False


class ShowPreference(BaseModel):
    show_slug: str
    tier: ShowTier = ShowTier.unrated
    ticket_count: int | None = Field(default=None, ge=1, le=4)
    max_price_usd: float | None = Field(default=None, ge=0.0)
    channels_override: list[ChannelType] | None = None
    notes: str | None = None


class EntrantProfile(BaseModel):
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    zip_code: str = ""
    birth_date: str = ""
    country: str = "US"
    default_tickets: int = Field(default=2, ge=1, le=4)


class EntryRecord(BaseModel):
    opportunity_id: str
    show_slug: str
    platform: Platform
    curtain_at: datetime
    status: EntryStatus = EntryStatus.pending
    tickets_requested: int = 2
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    check_status_nudged: bool = False


class WinAlert(BaseModel):
    id: str
    message_id: str
    platform: Platform
    event_type: AlertEventType
    show_title: str = ""
    show_slug: str = ""
    curtain_at: datetime | None = None
    received_at: datetime
    expires_at: datetime | None = None
    claim_url: str | None = None
    subject: str = ""
    status: AlertStatus = AlertStatus.active
    acked_at: datetime | None = None
    claim_latency_seconds: int | None = None
    price_usd: float | None = None


class SlateItem(BaseModel):
    opportunity: Opportunity
    tier: ShowTier
    utility_score: float
    recommendation: Literal[
        "enter_now",
        "upcoming_today",
        "held_back_bd_cap",
        "rush_reminder",
        "entered_today",
    ]
    reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    entry_status: EntryStatus = EntryStatus.pending
    tickets_requested: int = 2
    closes_within_60m: bool = False


class DailySlate(BaseModel):
    generated_at: datetime
    open_now: list[SlateItem] = Field(default_factory=list)
    held_back_bd_cap: list[SlateItem] = Field(default_factory=list)
    rush_today: list[SlateItem] = Field(default_factory=list)
    upcoming_next_24h: list[SlateItem] = Field(default_factory=list)
    entered_today: list[SlateItem] = Field(default_factory=list)
    active_alerts: list[WinAlert] = Field(default_factory=list)


class CatalogDiff(BaseModel):
    total_shows: int = 0
    total_opportunities: int = 0
    new_shows: list[Show] = Field(default_factory=list)
    new_closing_soon: list[Show] = Field(default_factory=list)
    new_announcements: list[AnnouncementItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class LedgerShowSummary(BaseModel):
    show_slug: str
    show_title: str
    entries: int = 0
    wins: int = 0
    claimed: int = 0
    forfeits: int = 0
    estimated_savings_usd: float = 0.0


class LedgerStats(BaseModel):
    total_entries: int = 0
    entered_count: int = 0
    skipped_count: int = 0
    won_count: int = 0
    claimed_count: int = 0
    forfeits_count: int = 0
    lost_count: int = 0
    win_rate_pct: float = 0.0
    median_claim_latency_seconds: float | None = None
    estimated_savings_usd: float = 0.0
    per_show: list[LedgerShowSummary] = Field(default_factory=list)
