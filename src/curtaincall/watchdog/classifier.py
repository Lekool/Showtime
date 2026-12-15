"""Multi-platform lottery email classifier and deadline/claim-URL extractor."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, time, timedelta

from bs4 import BeautifulSoup

from curtaincall.db import Database
from curtaincall.models import (
    ET,
    AlertEventType,
    AlertStatus,
    EntryStatus,
    Platform,
    Show,
    WinAlert,
    ensure_utc,
    slugify_title,
)

PLATFORM_CLAIM_DEFAULTS_MIN: dict[Platform, int] = {
    Platform.broadway_direct: 60,
    Platform.lucky_seat: 60,
    Platform.todaytix: 60,
    Platform.hamilton: 120,
    Platform.telecharge: 300,
    Platform.other: 60,
}

EXCLUDED_URL_SUBSTRINGS = (
    "unsubscribe",
    "privacy",
    "terms",
    "optout",
    "opt-out",
    "preferences",
    "facebook.com",
    "instagram.com",
    "twitter.com",
    "x.com/",
    "linkedin.com",
    "youtube.com",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    "mailto:",
)

PRIORITY_URL_KEYWORDS = (
    "verify",
    "validate",
    "confirm",
    "purchase",
    "claim",
    "checkout",
    "winner",
    "pay",
    "results",
    "dash",
    "status",
    "lottery",
    "rush",
)


def detect_email_platform(sender: str, subject: str = "", body: str = "") -> Platform | None:
    """Identify lottery platform from email sender/content. Returns None if unrecognized."""
    s = sender.lower()
    combined = f"{s} {subject.lower()}"
    if "broadwaydirect.com" in s or "broadway direct" in combined:
        return Platform.broadway_direct
    if "luckyseat.com" in s or "lucky seat" in combined:
        return Platform.lucky_seat
    if "telecharge.com" in s or "socialtoaster.com" in s or "telecharge" in combined:
        return Platform.telecharge
    if "todaytix.com" in s or "todaytix" in combined:
        return Platform.todaytix
    if "hamiltonmusical.com" in s or "hamilton lottery" in combined or "hamilton app" in combined:
        return Platform.hamilton
    return None


def _extract_action_url(body_text: str, body_html: str | None) -> str | None:
    candidates: list[str] = []
    if body_html:
        soup = BeautifulSoup(body_html, "html.parser")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href.startswith(("http://", "https://")):
                candidates.append(href)
    for m in re.finditer(r"https?://[^\s<>\"')\]]+", body_text):
        candidates.append(m.group(0).rstrip(".,;"))

    filtered: list[str] = []
    seen: set[str] = set()
    for url in candidates:
        low = url.lower()
        if any(bad in low for bad in EXCLUDED_URL_SUBSTRINGS):
            continue
        if url not in seen:
            seen.add(url)
            filtered.append(url)

    if not filtered:
        return None

    def _score(url: str) -> tuple[int, int]:
        low = url.lower()
        kw_hits = sum(1 for kw in PRIORITY_URL_KEYWORDS if kw in low)
        return (-kw_hits, len(url))

    filtered.sort(key=_score)
    return filtered[0]


def _extract_show_title(
    subject: str,
    body_text: str,
    known_shows: list[Show] | None = None,
) -> tuple[str, str]:
    haystack = f"{subject}\n{body_text}".lower()
    if known_shows:
        # Longest title match first so e.g. 'The Lion King' beats shorter partials
        for show in sorted(known_shows, key=lambda s: len(s.title), reverse=True):
            if show.title.lower() in haystack:
                return (show.title, show.slug)

    # Heuristic patterns for standalone classification
    patterns = [
        r"(?:winner|won|verify.*entry|lottery)\s+(?:for|to)\s+([A-Z0-9][A-Za-z0-9&'!: \-]{2,50})",
        r"(?:Broadway Direct|Lucky Seat|Telecharge|TodayTix)\s*(?:Lottery)?\s*[-–:]\s*([A-Z0-9][A-Za-z0-9&'!: \-]{2,50})",
        r"tickets?\s+(?:to|for)\s+([A-Z0-9][A-Za-z0-9&'!: \-]{2,50})",
    ]
    for pat in patterns:
        m = re.search(pat, f"{subject}\n{body_text}")
        if m:
            raw_title = re.sub(r"\s+(on|at|for|lottery|tickets?)\b.*$", "", m.group(1), flags=re.I)
            raw_title = raw_title.strip(" -–:.,!")
            if len(raw_title) >= 2:
                return (raw_title, slugify_title(raw_title))

    return ("", "")


def _extract_deadline(
    body_text: str,
    received_et: datetime,
    platform: Platform,
) -> datetime:
    # 1. Explicit "within X hours / minutes"
    m_mins = re.search(r"within\s+(\d+)\s+minutes?", body_text, re.IGNORECASE)
    if m_mins:
        return ensure_utc(received_et + timedelta(minutes=int(m_mins.group(1))))
    m_hrs = re.search(r"within\s+(\d+)\s+hours?", body_text, re.IGNORECASE)
    if m_hrs:
        return ensure_utc(received_et + timedelta(hours=int(m_hrs.group(1))))
    if re.search(r"within\s+(?:one|1)\s+hour", body_text, re.IGNORECASE):
        return ensure_utc(received_et + timedelta(hours=1))

    # 2. Explicit clock deadline like "by 4:00 PM ET" or "before 8:00 pm"
    m_clock = re.search(
        r"(?:by|before|until|deadline[:\s]+)\s*(\d{1,2}):(\d{2})\s*(am|pm)\s*(?:ET|EST|EDT)?",
        body_text,
        re.IGNORECASE,
    )
    if m_clock:
        h = int(m_clock.group(1))
        mins = int(m_clock.group(2))
        ap = m_clock.group(3).lower()
        if ap == "pm" and h != 12:
            h += 12
        elif ap == "am" and h == 12:
            h = 0
        cand = datetime.combine(received_et.date(), time(h, mins), tzinfo=ET)
        if cand <= received_et:
            cand += timedelta(days=1)
        return ensure_utc(cand)

    default_mins = PLATFORM_CLAIM_DEFAULTS_MIN.get(platform, 60)
    return ensure_utc(received_et + timedelta(minutes=default_mins))


def classify_email(
    *,
    sender: str,
    subject: str,
    body_text: str,
    body_html: str | None = None,
    received_at: datetime | None = None,
    message_id: str | None = None,
    known_shows: list[Show] | None = None,
) -> WinAlert:
    """Classify a raw email message into WIN, VERIFY_EMAIL, WAITLIST, LOSS, or IGNORE."""
    rec_utc = ensure_utc(received_at or datetime.now(ET))
    rec_et = rec_utc.astimezone(ET)
    msg_id = (
        message_id.strip()
        if message_id
        else hashlib.sha256(f"{sender}|{subject}|{rec_utc.isoformat()}".encode()).hexdigest()[:24]
    )
    alert_id = hashlib.sha256(msg_id.encode("utf-8")).hexdigest()[:16]

    platform = detect_email_platform(sender, subject, body_text)
    if platform is None:
        return WinAlert(
            id=alert_id,
            message_id=msg_id,
            platform=Platform.other,
            event_type=AlertEventType.ignore,
            received_at=rec_utc,
            subject=subject,
            status=AlertStatus.passed,
        )

    combined = f"{subject}\n{body_text}"
    low = combined.lower()
    claim_url = _extract_action_url(body_text, body_html)
    show_title, show_slug = _extract_show_title(subject, body_text, known_shows=known_shows)

    # 1. Verification email (e.g. Broadway Direct per-entry email validation)
    verify_patterns = (
        "verify your email",
        "validate your email",
        "confirm your entry",
        "verify your entry",
        "complete your entry",
        "click the link below to verify",
    )
    if any(p in low for p in verify_patterns):
        return WinAlert(
            id=alert_id,
            message_id=msg_id,
            platform=platform,
            event_type=AlertEventType.verify_email,
            show_title=show_title,
            show_slug=show_slug,
            received_at=rec_utc,
            expires_at=ensure_utc(rec_et + timedelta(minutes=60)),
            claim_url=claim_url,
            subject=subject,
            status=AlertStatus.active,
        )

    # 2. Loss check BEFORE weak win words when clearly a rejection
    loss_patterns = (
        "not selected",
        "were not chosen",
        "not a winner",
        "didn't win",
        "did not win",
        "unable to fulfill",
        "better luck next time",
        "unfortunately, you",
    )
    win_patterns = (
        "congratulations",
        "you've won",
        "you have won",
        "you won",
        "selected as a winner",
        "claim your tickets",
        "claim your seats",
        "purchase your lottery tickets",
        "winning entry",
    )
    waitlist_patterns = (
        "waitlist",
        "wait-list",
        "standby",
        "on the alternate list",
    )

    if any(p in low for p in loss_patterns) and not any(
        w in low for w in ("congratulations", "you've won", "you have won")
    ):
        return WinAlert(
            id=alert_id,
            message_id=msg_id,
            platform=platform,
            event_type=AlertEventType.loss,
            show_title=show_title,
            show_slug=show_slug,
            received_at=rec_utc,
            claim_url=claim_url,
            subject=subject,
            status=AlertStatus.passed,
        )

    if any(p in low for p in win_patterns):
        expires_at = _extract_deadline(body_text, rec_et, platform)
        return WinAlert(
            id=alert_id,
            message_id=msg_id,
            platform=platform,
            event_type=AlertEventType.win,
            show_title=show_title,
            show_slug=show_slug,
            received_at=rec_utc,
            expires_at=expires_at,
            claim_url=claim_url,
            subject=subject,
            status=AlertStatus.active,
        )

    if any(p in low for p in waitlist_patterns):
        return WinAlert(
            id=alert_id,
            message_id=msg_id,
            platform=platform,
            event_type=AlertEventType.waitlist,
            show_title=show_title,
            show_slug=show_slug,
            received_at=rec_utc,
            expires_at=ensure_utc(rec_et + timedelta(minutes=180)),
            claim_url=claim_url,
            subject=subject,
            status=AlertStatus.active,
        )

    return WinAlert(
        id=alert_id,
        message_id=msg_id,
        platform=platform,
        event_type=AlertEventType.ignore,
        show_title=show_title,
        show_slug=show_slug,
        received_at=rec_utc,
        claim_url=claim_url,
        subject=subject,
        status=AlertStatus.passed,
    )


def sync_alert_to_entries(db: Database, alert: WinAlert) -> None:
    """Update corresponding entered entry row when a WIN or LOSS alert arrives."""
    if not alert.show_slug:
        return
    if alert.event_type not in (AlertEventType.win, AlertEventType.loss):
        return
    new_status = EntryStatus.won if alert.event_type == AlertEventType.win else EntryStatus.lost
    entries = db.list_entries()
    candidates = [
        e
        for e in entries.values()
        if e.show_slug == alert.show_slug and e.status == EntryStatus.entered
    ]
    if not candidates:
        return
    # Update most recent matching entered row
    target = sorted(candidates, key=lambda e: e.updated_at, reverse=True)[0]
    target.status = new_status
    target.updated_at = ensure_utc(alert.received_at)
    db.record_entry(target)
