"""SQLite WAL repository and conflict providers for CurtainCall."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Iterator, Protocol

from curtaincall.models import (
    AlertEventType,
    AlertStatus,
    AnnouncementItem,
    ChannelType,
    DailySlate,
    DateRange,
    EntrantProfile,
    EntryRecord,
    EntryStatus,
    LedgerShowSummary,
    LedgerStats,
    Opportunity,
    Platform,
    SchedulePolicy,
    Show,
    ShowPreference,
    ShowTier,
    WinAlert,
    ensure_utc,
)


class ConflictProvider(Protocol):
    """Interface for calendar / claimed-ticket busy intervals."""

    def get_busy_intervals(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        ...


class ClaimedTicketConflictProvider:
    """Blocks curtain intervals already covered by claimed wins or claimed entries."""

    def __init__(self, db: Database, buffer_hours: float = 3.5) -> None:
        self.db = db
        self.buffer = timedelta(hours=buffer_hours)

    def get_busy_intervals(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        intervals: list[tuple[datetime, datetime]] = []
        for dt in self.db.list_claimed_curtains():
            if start - self.buffer <= dt <= end + self.buffer:
                intervals.append((dt - self.buffer, dt + self.buffer))
        return intervals


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shows (
    slug TEXT PRIMARY KEY,
    external_id INTEGER,
    title TEXT NOT NULL,
    theater TEXT NOT NULL DEFAULT '',
    official_url TEXT,
    start_date TEXT,
    opening_date TEXT,
    closing_date TEXT,
    retail_estimate_usd REAL NOT NULL DEFAULT 165.0,
    first_seen_at TEXT NOT NULL,
    notified_new INTEGER NOT NULL DEFAULT 0,
    notified_closing_date TEXT,
    has_lottery INTEGER NOT NULL DEFAULT 0,
    has_digital_rush INTEGER NOT NULL DEFAULT 0,
    has_special INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS opportunities (
    id TEXT PRIMARY KEY,
    show_slug TEXT NOT NULL REFERENCES shows(slug) ON DELETE CASCADE,
    show_title TEXT NOT NULL,
    theater TEXT NOT NULL DEFAULT '',
    closing_date TEXT,
    platform TEXT NOT NULL,
    channel TEXT NOT NULL,
    curtain_at TEXT NOT NULL,
    slot_type TEXT NOT NULL,
    window_open_at TEXT NOT NULL,
    window_close_at TEXT NOT NULL,
    draw_times_et TEXT NOT NULL DEFAULT '[]',
    claim_window_minutes INTEGER NOT NULL DEFAULT 60,
    price_min_usd REAL,
    price_max_usd REAL,
    price_display TEXT NOT NULL DEFAULT '',
    ticket_limit INTEGER NOT NULL DEFAULT 2,
    entry_url TEXT NOT NULL,
    check_status_url TEXT,
    special_name TEXT,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_opportunities_window
    ON opportunities (window_open_at, window_close_at);

CREATE TABLE IF NOT EXISTS announcements_seen (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    last_updated TEXT NOT NULL,
    seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schedule_policy (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    policy_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS show_preferences (
    show_slug TEXT PRIMARY KEY,
    tier TEXT NOT NULL DEFAULT 'unrated',
    ticket_count INTEGER,
    max_price_usd REAL,
    channels_override TEXT,
    notes TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entrant_profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    profile_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entries (
    opportunity_id TEXT PRIMARY KEY,
    show_slug TEXT NOT NULL,
    platform TEXT NOT NULL,
    curtain_at TEXT NOT NULL,
    status TEXT NOT NULL,
    tickets_requested INTEGER NOT NULL DEFAULT 2,
    updated_at TEXT NOT NULL,
    check_status_nudged INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS win_alerts (
    id TEXT PRIMARY KEY,
    message_id TEXT UNIQUE NOT NULL,
    platform TEXT NOT NULL,
    event_type TEXT NOT NULL,
    show_title TEXT NOT NULL DEFAULT '',
    show_slug TEXT NOT NULL DEFAULT '',
    curtain_at TEXT,
    received_at TEXT NOT NULL,
    expires_at TEXT,
    claim_url TEXT,
    subject TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    acked_at TEXT,
    claim_latency_seconds INTEGER,
    price_usd REAL
);

CREATE TABLE IF NOT EXISTS notification_log (
    dedupe_key TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS parser_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    ran_at TEXT NOT NULL,
    ok INTEGER NOT NULL,
    items_count INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    client_secret_hash TEXT,
    client_name TEXT NOT NULL,
    redirect_uris TEXT NOT NULL,
    token_endpoint_auth_method TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    code_challenge_method TEXT NOT NULL,
    scope TEXT NOT NULL,
    resource TEXT,
    expires_at TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    access_token_hash TEXT UNIQUE NOT NULL,
    refresh_token_hash TEXT UNIQUE NOT NULL,
    scope TEXT NOT NULL,
    access_expires_at TEXT NOT NULL,
    refresh_expires_at TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""


def _parse_dt(val: str | None) -> datetime | None:
    if not val:
        return None
    dt = datetime.fromisoformat(val)
    return ensure_utc(dt)


def _parse_date(val: str | None) -> date | None:
    if not val:
        return None
    return date.fromisoformat(val)


class Database:
    """Thread-safe SQLite WAL repository."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            row = conn.execute("SELECT 1 FROM schema_migrations WHERE version = 1").fetchone()
            if not row:
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (1, ?)",
                    (datetime.now(UTC).isoformat(),),
                )

    # --- Shows & Opportunities ---

    def upsert_show(self, show: Show) -> tuple[bool, bool]:
        """Insert or update a show.

        Returns (is_new_actionable, has_new_closing_date).
        """
        actionable = show.has_lottery or show.has_digital_rush or show.has_special
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM shows WHERE slug = ?", (show.slug,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO shows (
                        slug, external_id, title, theater, official_url,
                        start_date, opening_date, closing_date, retail_estimate_usd,
                        first_seen_at, notified_new, notified_closing_date,
                        has_lottery, has_digital_rush, has_special
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        show.slug,
                        show.external_id,
                        show.title,
                        show.theater,
                        show.official_url,
                        show.start_date.isoformat() if show.start_date else None,
                        show.opening_date.isoformat() if show.opening_date else None,
                        show.closing_date.isoformat() if show.closing_date else None,
                        show.retail_estimate_usd,
                        ensure_utc(show.first_seen_at).isoformat(),
                        1 if show.notified_new else 0,
                        show.notified_closing_date,
                        1 if show.has_lottery else 0,
                        1 if show.has_digital_rush else 0,
                        1 if show.has_special else 0,
                    ),
                )
                return (actionable, show.closing_date is not None)

            was_actionable = bool(
                existing["has_lottery"] or existing["has_digital_rush"] or existing["has_special"]
            )
            newly_actionable = actionable and not existing["notified_new"] and not was_actionable
            closing_str = show.closing_date.isoformat() if show.closing_date else None
            new_closing = bool(
                closing_str
                and closing_str != existing["notified_closing_date"]
                and closing_str != existing["closing_date"]
            )
            conn.execute(
                """
                UPDATE shows SET
                    external_id = COALESCE(?, external_id),
                    title = ?,
                    theater = CASE WHEN ? != '' THEN ? ELSE theater END,
                    official_url = COALESCE(?, official_url),
                    start_date = COALESCE(?, start_date),
                    opening_date = COALESCE(?, opening_date),
                    closing_date = ?,
                    has_lottery = ?,
                    has_digital_rush = ?,
                    has_special = ?
                WHERE slug = ?
                """,
                (
                    show.external_id,
                    show.title,
                    show.theater,
                    show.theater,
                    show.official_url,
                    show.start_date.isoformat() if show.start_date else None,
                    show.opening_date.isoformat() if show.opening_date else None,
                    closing_str,
                    1 if show.has_lottery else 0,
                    1 if show.has_digital_rush else 0,
                    1 if show.has_special else 0,
                    show.slug,
                ),
            )
            return (newly_actionable, new_closing)

    def mark_show_notified(
        self,
        slug: str,
        *,
        mark_new: bool = False,
        closing_date: date | None = None,
    ) -> None:
        with self.connect() as conn:
            if mark_new:
                conn.execute("UPDATE shows SET notified_new = 1 WHERE slug = ?", (slug,))
            if closing_date is not None:
                conn.execute(
                    "UPDATE shows SET notified_closing_date = ? WHERE slug = ?",
                    (closing_date.isoformat(), slug),
                )

    def list_shows(self) -> list[Show]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM shows ORDER BY title COLLATE NOCASE ASC").fetchall()
        return [
            Show(
                slug=r["slug"],
                external_id=r["external_id"],
                title=r["title"],
                theater=r["theater"],
                official_url=r["official_url"],
                start_date=_parse_date(r["start_date"]),
                opening_date=_parse_date(r["opening_date"]),
                closing_date=_parse_date(r["closing_date"]),
                retail_estimate_usd=r["retail_estimate_usd"],
                first_seen_at=_parse_dt(r["first_seen_at"]) or datetime.now(UTC),
                notified_new=bool(r["notified_new"]),
                notified_closing_date=r["notified_closing_date"],
                has_lottery=bool(r["has_lottery"]),
                has_digital_rush=bool(r["has_digital_rush"]),
                has_special=bool(r["has_special"]),
            )
            for r in rows
        ]

    def get_show(self, slug: str) -> Show | None:
        for s in self.list_shows():
            if s.slug == slug:
                return s
        return None

    def upsert_opportunities(self, opps: list[Opportunity]) -> None:
        with self.connect() as conn:
            for opp in opps:
                conn.execute(
                    """
                    INSERT INTO opportunities (
                        id, show_slug, show_title, theater, closing_date, platform, channel,
                        curtain_at, slot_type, window_open_at, window_close_at, draw_times_et,
                        claim_window_minutes, price_min_usd, price_max_usd, price_display,
                        ticket_limit, entry_url, check_status_url, special_name, note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        show_title = excluded.show_title,
                        theater = excluded.theater,
                        closing_date = excluded.closing_date,
                        window_open_at = excluded.window_open_at,
                        window_close_at = excluded.window_close_at,
                        draw_times_et = excluded.draw_times_et,
                        claim_window_minutes = excluded.claim_window_minutes,
                        price_min_usd = excluded.price_min_usd,
                        price_max_usd = excluded.price_max_usd,
                        price_display = excluded.price_display,
                        ticket_limit = excluded.ticket_limit,
                        entry_url = excluded.entry_url,
                        check_status_url = excluded.check_status_url,
                        special_name = excluded.special_name,
                        note = excluded.note
                    """,
                    (
                        opp.id,
                        opp.show_slug,
                        opp.show_title,
                        opp.theater,
                        opp.closing_date.isoformat() if opp.closing_date else None,
                        opp.platform.value,
                        opp.channel.value,
                        ensure_utc(opp.curtain_at).isoformat(),
                        opp.slot_type,
                        ensure_utc(opp.window_open_at).isoformat(),
                        ensure_utc(opp.window_close_at).isoformat(),
                        json.dumps(opp.draw_times_et),
                        opp.claim_window_minutes,
                        opp.price_min_usd,
                        opp.price_max_usd,
                        opp.price_display,
                        opp.ticket_limit,
                        opp.entry_url,
                        opp.check_status_url,
                        opp.special_name,
                        opp.note,
                    ),
                )

    def list_opportunities(self, active_after: datetime | None = None) -> list[Opportunity]:
        query = "SELECT * FROM opportunities"
        params: tuple[str, ...] = ()
        if active_after is not None:
            query += " WHERE window_close_at >= ?"
            params = (ensure_utc(active_after).isoformat(),)
        query += " ORDER BY curtain_at ASC"
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [
            Opportunity(
                id=r["id"],
                show_slug=r["show_slug"],
                show_title=r["show_title"],
                theater=r["theater"],
                closing_date=_parse_date(r["closing_date"]),
                platform=Platform(r["platform"]),
                channel=ChannelType(r["channel"]),
                curtain_at=_parse_dt(r["curtain_at"]) or datetime.now(UTC),
                slot_type=r["slot_type"],
                window_open_at=_parse_dt(r["window_open_at"]) or datetime.now(UTC),
                window_close_at=_parse_dt(r["window_close_at"]) or datetime.now(UTC),
                draw_times_et=json.loads(r["draw_times_et"]),
                claim_window_minutes=r["claim_window_minutes"],
                price_min_usd=r["price_min_usd"],
                price_max_usd=r["price_max_usd"],
                price_display=r["price_display"],
                ticket_limit=r["ticket_limit"],
                entry_url=r["entry_url"],
                check_status_url=r["check_status_url"],
                special_name=r["special_name"],
                note=r["note"],
            )
            for r in rows
        ]

    def get_opportunity(self, opportunity_id: str) -> Opportunity | None:
        with self.connect() as conn:
            r = conn.execute(
                "SELECT * FROM opportunities WHERE id = ?", (opportunity_id,)
            ).fetchone()
        if r is None:
            return None
        return Opportunity(
            id=r["id"],
            show_slug=r["show_slug"],
            show_title=r["show_title"],
            theater=r["theater"],
            closing_date=_parse_date(r["closing_date"]),
            platform=Platform(r["platform"]),
            channel=ChannelType(r["channel"]),
            curtain_at=_parse_dt(r["curtain_at"]) or datetime.now(UTC),
            slot_type=r["slot_type"],
            window_open_at=_parse_dt(r["window_open_at"]) or datetime.now(UTC),
            window_close_at=_parse_dt(r["window_close_at"]) or datetime.now(UTC),
            draw_times_et=json.loads(r["draw_times_et"]),
            claim_window_minutes=r["claim_window_minutes"],
            price_min_usd=r["price_min_usd"],
            price_max_usd=r["price_max_usd"],
            price_display=r["price_display"],
            ticket_limit=r["ticket_limit"],
            entry_url=r["entry_url"],
            check_status_url=r["check_status_url"],
            special_name=r["special_name"],
            note=r["note"],
        )

    def record_unseen_announcements(self, items: list[AnnouncementItem]) -> list[AnnouncementItem]:
        unseen: list[AnnouncementItem] = []
        now_iso = datetime.now(UTC).isoformat()
        with self.connect() as conn:
            for item in items:
                row = conn.execute(
                    "SELECT 1 FROM announcements_seen WHERE id = ?", (item.id,)
                ).fetchone()
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO announcements_seen (id, title, text, last_updated, seen_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (item.id, item.title, item.text, item.last_updated, now_iso),
                    )
                    unseen.append(item)
        return unseen

    # --- Preferences & Profile ---

    def get_policy(self) -> SchedulePolicy:
        with self.connect() as conn:
            row = conn.execute("SELECT policy_json FROM schedule_policy WHERE id = 1").fetchone()
        if row is None:
            return SchedulePolicy()
        return SchedulePolicy.model_validate_json(row["policy_json"])

    def save_policy(self, policy: SchedulePolicy) -> SchedulePolicy:
        now_iso = datetime.now(UTC).isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO schedule_policy (id, policy_json, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    policy_json = excluded.policy_json,
                    updated_at = excluded.updated_at
                """,
                (policy.model_dump_json(), now_iso),
            )
        return policy

    def upsert_show_preference(self, pref: ShowPreference) -> ShowPreference:
        now_iso = datetime.now(UTC).isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO show_preferences (
                    show_slug, tier, ticket_count, max_price_usd, channels_override, notes, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(show_slug) DO UPDATE SET
                    tier = excluded.tier,
                    ticket_count = excluded.ticket_count,
                    max_price_usd = excluded.max_price_usd,
                    channels_override = excluded.channels_override,
                    notes = excluded.notes,
                    updated_at = excluded.updated_at
                """,
                (
                    pref.show_slug,
                    pref.tier.value,
                    pref.ticket_count,
                    pref.max_price_usd,
                    json.dumps([c.value for c in pref.channels_override])
                    if pref.channels_override is not None
                    else None,
                    pref.notes,
                    now_iso,
                ),
            )
        return pref

    def list_show_preferences(self) -> dict[str, ShowPreference]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM show_preferences").fetchall()
        result: dict[str, ShowPreference] = {}
        for r in rows:
            channels_raw = json.loads(r["channels_override"]) if r["channels_override"] else None
            result[r["show_slug"]] = ShowPreference(
                show_slug=r["show_slug"],
                tier=ShowTier(r["tier"]),
                ticket_count=r["ticket_count"],
                max_price_usd=r["max_price_usd"],
                channels_override=[ChannelType(c) for c in channels_raw]
                if channels_raw is not None
                else None,
                notes=r["notes"],
            )
        return result

    def get_profile(self) -> EntrantProfile:
        with self.connect() as conn:
            row = conn.execute("SELECT profile_json FROM entrant_profile WHERE id = 1").fetchone()
        if row is None:
            return EntrantProfile()
        return EntrantProfile.model_validate_json(row["profile_json"])

    def save_profile(self, profile: EntrantProfile) -> EntrantProfile:
        now_iso = datetime.now(UTC).isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO entrant_profile (id, profile_json, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    profile_json = excluded.profile_json,
                    updated_at = excluded.updated_at
                """,
                (profile.model_dump_json(), now_iso),
            )
        return profile

    # --- Entries & Win Alerts ---

    def record_entry(self, entry: EntryRecord) -> EntryRecord:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO entries (
                    opportunity_id, show_slug, platform, curtain_at,
                    status, tickets_requested, updated_at, check_status_nudged
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(opportunity_id) DO UPDATE SET
                    status = excluded.status,
                    tickets_requested = excluded.tickets_requested,
                    updated_at = excluded.updated_at
                """,
                (
                    entry.opportunity_id,
                    entry.show_slug,
                    entry.platform.value,
                    ensure_utc(entry.curtain_at).isoformat(),
                    entry.status.value,
                    entry.tickets_requested,
                    ensure_utc(entry.updated_at).isoformat(),
                    1 if entry.check_status_nudged else 0,
                ),
            )
        return entry

    def mark_check_status_nudged(self, opportunity_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE entries SET check_status_nudged = 1 WHERE opportunity_id = ?",
                (opportunity_id,),
            )

    def list_entries(self) -> dict[str, EntryRecord]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM entries ORDER BY updated_at DESC").fetchall()
        return {
            r["opportunity_id"]: EntryRecord(
                opportunity_id=r["opportunity_id"],
                show_slug=r["show_slug"],
                platform=Platform(r["platform"]),
                curtain_at=_parse_dt(r["curtain_at"]) or datetime.now(UTC),
                status=EntryStatus(r["status"]),
                tickets_requested=r["tickets_requested"],
                updated_at=_parse_dt(r["updated_at"]) or datetime.now(UTC),
                check_status_nudged=bool(r["check_status_nudged"]),
            )
            for r in rows
        }

    def insert_win_alert_if_new(self, alert: WinAlert) -> bool:
        """Persist alert idempotently keyed on message_id. Returns True if newly inserted."""
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT 1 FROM win_alerts WHERE message_id = ?", (alert.message_id,)
            ).fetchone()
            if existing is not None:
                return False
            conn.execute(
                """
                INSERT INTO win_alerts (
                    id, message_id, platform, event_type, show_title, show_slug,
                    curtain_at, received_at, expires_at, claim_url, subject,
                    status, acked_at, claim_latency_seconds, price_usd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    alert.id,
                    alert.message_id,
                    alert.platform.value,
                    alert.event_type.value,
                    alert.show_title,
                    alert.show_slug,
                    ensure_utc(alert.curtain_at).isoformat() if alert.curtain_at else None,
                    ensure_utc(alert.received_at).isoformat(),
                    ensure_utc(alert.expires_at).isoformat() if alert.expires_at else None,
                    alert.claim_url,
                    alert.subject,
                    alert.status.value,
                    ensure_utc(alert.acked_at).isoformat() if alert.acked_at else None,
                    alert.claim_latency_seconds,
                    alert.price_usd,
                ),
            )
            return True

    def _row_to_alert(self, r: sqlite3.Row) -> WinAlert:
        return WinAlert(
            id=r["id"],
            message_id=r["message_id"],
            platform=Platform(r["platform"]),
            event_type=AlertEventType(r["event_type"]),
            show_title=r["show_title"],
            show_slug=r["show_slug"],
            curtain_at=_parse_dt(r["curtain_at"]),
            received_at=_parse_dt(r["received_at"]) or datetime.now(UTC),
            expires_at=_parse_dt(r["expires_at"]),
            claim_url=r["claim_url"],
            subject=r["subject"],
            status=AlertStatus(r["status"]),
            acked_at=_parse_dt(r["acked_at"]),
            claim_latency_seconds=r["claim_latency_seconds"],
            price_usd=r["price_usd"],
        )

    def list_active_alerts(self, now: datetime | None = None) -> list[WinAlert]:
        ref = ensure_utc(now or datetime.now(UTC))
        with self.connect() as conn:
            # Mark any active alerts past expiry as expired
            rows = conn.execute(
                "SELECT * FROM win_alerts WHERE status = 'active' ORDER BY received_at DESC"
            ).fetchall()
            active: list[WinAlert] = []
            for r in rows:
                alert = self._row_to_alert(r)
                if (
                    alert.event_type in (AlertEventType.win, AlertEventType.verify_email)
                    and alert.expires_at is not None
                    and alert.expires_at <= ref
                ):
                    conn.execute(
                        "UPDATE win_alerts SET status = 'expired' WHERE id = ?", (alert.id,)
                    )
                    continue
                if alert.event_type in (
                    AlertEventType.win,
                    AlertEventType.verify_email,
                    AlertEventType.waitlist,
                ):
                    active.append(alert)
        return active

    def list_all_alerts(self) -> list[WinAlert]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM win_alerts ORDER BY received_at DESC").fetchall()
        return [self._row_to_alert(r) for r in rows]

    def ack_win_alert(
        self,
        alert_id: str,
        status: AlertStatus,
        acked_at: datetime | None = None,
    ) -> WinAlert | None:
        now = ensure_utc(acked_at or datetime.now(UTC))
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM win_alerts WHERE id = ?", (alert_id,)).fetchone()
            if row is None:
                return None
            received = _parse_dt(row["received_at"]) or now
            latency = max(0, int((now - received).total_seconds()))
            conn.execute(
                """
                UPDATE win_alerts
                SET status = ?, acked_at = ?, claim_latency_seconds = ?
                WHERE id = ?
                """,
                (status.value, now.isoformat(), latency, alert_id),
            )
            # If claimed and tied to a matching entry or curtain, also mark entry claimed
            if status == AlertStatus.claimed and row["show_slug"]:
                if row["curtain_at"]:
                    conn.execute(
                        """
                        UPDATE entries SET status = 'claimed', updated_at = ?
                        WHERE show_slug = ? AND curtain_at = ?
                        """,
                        (now.isoformat(), row["show_slug"], row["curtain_at"]),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE entries SET status = 'claimed', updated_at = ?
                        WHERE opportunity_id = (
                            SELECT opportunity_id FROM entries
                            WHERE show_slug = ? AND status IN ('entered', 'won')
                            ORDER BY updated_at DESC LIMIT 1
                        )
                        """,
                        (now.isoformat(), row["show_slug"]),
                    )
            updated = conn.execute("SELECT * FROM win_alerts WHERE id = ?", (alert_id,)).fetchone()
        return self._row_to_alert(updated) if updated else None

    def list_claimed_curtains(self) -> list[datetime]:
        curtains: list[datetime] = []
        with self.connect() as conn:
            for r in conn.execute(
                "SELECT curtain_at FROM entries WHERE status = 'claimed'"
            ).fetchall():
                dt = _parse_dt(r["curtain_at"])
                if dt:
                    curtains.append(dt)
            for r in conn.execute(
                "SELECT curtain_at FROM win_alerts WHERE status = 'claimed' AND curtain_at IS NOT NULL"
            ).fetchall():
                dt = _parse_dt(r["curtain_at"])
                if dt and dt not in curtains:
                    curtains.append(dt)
        return curtains

    # --- Notification deduplication & Parser health ---

    def was_notified(self, dedupe_key: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM notification_log WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone()
        return row is not None

    def log_notification(self, dedupe_key: str, category: str, detail: str = "") -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO notification_log (dedupe_key, category, sent_at, detail)
                VALUES (?, ?, ?, ?)
                """,
                (dedupe_key, category, datetime.now(UTC).isoformat(), detail),
            )

    def log_parser_run(self, source: str, ok: bool, items_count: int, message: str = "") -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO parser_runs (source, ran_at, ok, items_count, message)
                VALUES (?, ?, ?, ?, ?)
                """,
                (source, datetime.now(UTC).isoformat(), 1 if ok else 0, items_count, message),
            )

    # --- Ledger & KPIs ---

    def get_ledger_stats(self, now: datetime | None = None) -> LedgerStats:
        # Refresh expired status before computing ledger stats
        self.list_active_alerts(now=now)
        shows_by_slug = {s.slug: s for s in self.list_shows()}
        entries = list(self.list_entries().values())
        alerts = self.list_all_alerts()
        policy = self.get_policy()

        entered_count = sum(
            1
            for e in entries
            if e.status
            in (
                EntryStatus.entered,
                EntryStatus.won,
                EntryStatus.lost,
                EntryStatus.claimed,
                EntryStatus.expired,
            )
        )
        skipped_count = sum(1 for e in entries if e.status == EntryStatus.skipped)

        win_alerts = [a for a in alerts if a.event_type == AlertEventType.win]
        loss_alerts = [a for a in alerts if a.event_type == AlertEventType.loss]
        won_count = len(win_alerts)
        claimed_alerts = [a for a in win_alerts if a.status == AlertStatus.claimed]
        forfeit_alerts = [a for a in win_alerts if a.status == AlertStatus.expired]
        claimed_entries = [e for e in entries if e.status == EntryStatus.claimed]

        claimed_count = max(len(claimed_alerts), len(claimed_entries))
        forfeits_count = len(forfeit_alerts) + sum(
            1 for e in entries if e.status == EntryStatus.expired
        )
        lost_count = max(
            len(loss_alerts),
            sum(1 for e in entries if e.status == EntryStatus.lost),
        )

        latencies = [
            a.claim_latency_seconds
            for a in claimed_alerts
            if a.claim_latency_seconds is not None
        ]
        median_latency = float(median(latencies)) if latencies else None

        win_denom = max(entered_count, won_count + lost_count)
        win_rate = round((won_count / win_denom) * 100.0, 1) if win_denom > 0 else 0.0

        # Estimate retail savings across claimed wins
        estimated_savings = 0.0
        per_show_map: dict[str, LedgerShowSummary] = {}

        def _ensure_show(slug: str, title_hint: str = "") -> LedgerShowSummary:
            if slug not in per_show_map:
                show = shows_by_slug.get(slug)
                per_show_map[slug] = LedgerShowSummary(
                    show_slug=slug,
                    show_title=show.title if show else (title_hint or slug),
                )
            return per_show_map[slug]

        for e in entries:
            if not e.show_slug:
                continue
            item = _ensure_show(e.show_slug)
            if e.status != EntryStatus.skipped:
                item.entries += 1
            if e.status == EntryStatus.claimed and not any(
                a.show_slug == e.show_slug and a.status == AlertStatus.claimed
                for a in claimed_alerts
            ):
                item.claimed += 1
                item.wins += 1
                show = shows_by_slug.get(e.show_slug)
                retail = show.retail_estimate_usd if show else 165.0
                saving = max(0.0, (retail - 49.0) * e.tickets_requested)
                item.estimated_savings_usd += saving
                estimated_savings += saving

        for a in win_alerts:
            slug = a.show_slug or a.show_title.lower().replace(" ", "-")
            item = _ensure_show(slug, a.show_title)
            item.wins += 1
            if a.status == AlertStatus.claimed:
                item.claimed += 1
                show = shows_by_slug.get(a.show_slug)
                retail = show.retail_estimate_usd if show else 165.0
                paid = a.price_usd if a.price_usd is not None else 49.0
                saving = max(0.0, (retail - paid) * policy.default_tickets)
                item.estimated_savings_usd += saving
                estimated_savings += saving
            elif a.status == AlertStatus.expired:
                item.forfeits += 1

        return LedgerStats(
            total_entries=len(entries),
            entered_count=entered_count,
            skipped_count=skipped_count,
            won_count=max(won_count, claimed_count),
            claimed_count=claimed_count,
            forfeits_count=forfeits_count,
            lost_count=lost_count,
            win_rate_pct=win_rate,
            median_claim_latency_seconds=median_latency,
            estimated_savings_usd=round(estimated_savings, 2),
            per_show=sorted(
                per_show_map.values(),
                key=lambda x: (-x.claimed, -x.entries, x.show_title),
            ),
        )

    # --- OAuth 2.1 (Gemini Custom Apps / Remote MCP) ---

    @staticmethod
    def _sha256_hex(raw: str) -> str:
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def save_oauth_client(
        self,
        *,
        client_id: str,
        client_secret: str | None,
        client_name: str,
        redirect_uris: list[str],
        token_endpoint_auth_method: str,
    ) -> None:
        now_iso = datetime.now(UTC).isoformat()
        secret_hash = self._sha256_hex(client_secret) if client_secret else None
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO oauth_clients (
                    client_id, client_secret_hash, client_name, redirect_uris,
                    token_endpoint_auth_method, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_id) DO UPDATE SET
                    client_secret_hash = excluded.client_secret_hash,
                    client_name = excluded.client_name,
                    redirect_uris = excluded.redirect_uris,
                    token_endpoint_auth_method = excluded.token_endpoint_auth_method
                """,
                (
                    client_id,
                    secret_hash,
                    client_name,
                    json.dumps(redirect_uris),
                    token_endpoint_auth_method,
                    now_iso,
                ),
            )

    def get_oauth_client(self, client_id: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM oauth_clients WHERE client_id = ?", (client_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "client_id": row["client_id"],
            "client_secret_hash": row["client_secret_hash"],
            "client_name": row["client_name"],
            "redirect_uris": json.loads(row["redirect_uris"]),
            "token_endpoint_auth_method": row["token_endpoint_auth_method"],
        }

    def save_oauth_code(
        self,
        *,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str,
        resource: str | None,
        expires_at: datetime,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO oauth_codes (
                    code_hash, client_id, redirect_uri, code_challenge,
                    code_challenge_method, scope, resource, expires_at, used
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    self._sha256_hex(code),
                    client_id,
                    redirect_uri,
                    code_challenge,
                    code_challenge_method,
                    scope,
                    resource,
                    ensure_utc(expires_at).isoformat(),
                ),
            )

    def consume_oauth_code(self, code: str) -> dict | None:
        code_hash = self._sha256_hex(code)
        now = datetime.now(UTC)
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM oauth_codes WHERE code_hash = ?", (code_hash,)
            ).fetchone()
            if row is None or row["used"]:
                return None
            exp = _parse_dt(row["expires_at"])
            if exp is None or exp <= now:
                return None
            cur = conn.execute(
                "UPDATE oauth_codes SET used = 1 WHERE code_hash = ? AND used = 0",
                (code_hash,),
            )
            if cur.rowcount != 1:
                return None
        return {
            "client_id": row["client_id"],
            "redirect_uri": row["redirect_uri"],
            "code_challenge": row["code_challenge"],
            "code_challenge_method": row["code_challenge_method"],
            "scope": row["scope"],
            "resource": row["resource"],
        }

    def save_oauth_token(
        self,
        *,
        client_id: str,
        access_token: str,
        refresh_token: str,
        scope: str,
        access_expires_at: datetime,
        refresh_expires_at: datetime,
    ) -> None:
        now_iso = datetime.now(UTC).isoformat()
        token_id = hashlib.sha256(f"{client_id}|{access_token}".encode()).hexdigest()[:16]
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO oauth_tokens (
                    token_id, client_id, access_token_hash, refresh_token_hash,
                    scope, access_expires_at, refresh_expires_at, revoked, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    token_id,
                    client_id,
                    self._sha256_hex(access_token),
                    self._sha256_hex(refresh_token),
                    scope,
                    ensure_utc(access_expires_at).isoformat(),
                    ensure_utc(refresh_expires_at).isoformat(),
                    now_iso,
                ),
            )

    def verify_oauth_access_token(self, raw_token: str) -> bool:
        if not raw_token:
            return False
        token_hash = self._sha256_hex(raw_token)
        now = datetime.now(UTC)
        with self.connect() as conn:
            row = conn.execute(
                "SELECT access_expires_at, revoked FROM oauth_tokens WHERE access_token_hash = ?",
                (token_hash,),
            ).fetchone()
        if row is None or row["revoked"]:
            return False
        exp = _parse_dt(row["access_expires_at"])
        return exp is not None and exp > now

    def rotate_access_keep_refresh(
        self,
        *,
        refresh_token: str,
        new_access_token: str,
        new_access_expires_at: datetime,
        new_refresh_expires_at: datetime,
    ) -> str | None:
        """Issue new access token while preserving the same refresh token (persistent linking)."""
        ref_hash = self._sha256_hex(refresh_token)
        now = datetime.now(UTC)
        with self.connect() as conn:
            row = conn.execute(
                "SELECT token_id, scope, refresh_expires_at, revoked FROM oauth_tokens WHERE refresh_token_hash = ?",
                (ref_hash,),
            ).fetchone()
            if row is None or row["revoked"]:
                return None
            ref_exp = _parse_dt(row["refresh_expires_at"])
            if ref_exp is None or ref_exp <= now:
                return None
            conn.execute(
                """
                UPDATE oauth_tokens
                SET access_token_hash = ?, access_expires_at = ?, refresh_expires_at = ?
                WHERE token_id = ?
                """,
                (
                    self._sha256_hex(new_access_token),
                    ensure_utc(new_access_expires_at).isoformat(),
                    ensure_utc(new_refresh_expires_at).isoformat(),
                    row["token_id"],
                ),
            )
        return str(row["scope"])

    def revoke_oauth_token(self, raw_token: str) -> bool:
        if not raw_token:
            return False
        h = self._sha256_hex(raw_token)
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE oauth_tokens SET revoked = 1
                WHERE access_token_hash = ? OR refresh_token_hash = ?
                """,
                (h, h),
            )
        return cur.rowcount > 0

