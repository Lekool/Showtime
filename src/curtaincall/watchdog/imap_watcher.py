"""Optional TLS IMAP inbox watcher strictly scoped to lottery sender domains."""

from __future__ import annotations

import asyncio
import email
import imaplib
from datetime import datetime, timedelta
from email.header import decode_header
from email.message import Message
from email.utils import parsedate_to_datetime

from curtaincall.config import Settings
from curtaincall.db import Database
from curtaincall.models import ET, AlertEventType, WinAlert
from curtaincall.watchdog.classifier import classify_email, sync_alert_to_entries

LOTTERY_SENDER_DOMAINS = (
    "broadwaydirect.com",
    "luckyseat.com",
    "telecharge.com",
    "socialtoaster.com",
    "todaytix.com",
    "hamiltonmusical.com",
)


def _decode_mime_header(raw: str | None) -> str:
    if not raw:
        return ""
    parts = []
    for chunk, charset in decode_header(raw):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts)


def _extract_bodies(msg: Message) -> tuple[str, str | None]:
    text_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                text_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(decoded)
            else:
                text_parts.append(decoded)
    return ("\n".join(text_parts), "\n".join(html_parts) if html_parts else None)


def _fetch_recent_lottery_emails_sync(settings: Settings) -> list[dict]:
    if not settings.imap_host or not settings.imap_username or not settings.imap_password:
        return []
    since_str = (datetime.now(ET) - timedelta(days=1)).strftime("%d-%b-%Y")
    results: list[dict] = []

    with imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port) as client:
        client.login(settings.imap_username, settings.imap_password)
        client.select(settings.imap_folder, readonly=True)

        msg_ids: set[bytes] = set()
        for domain in LOTTERY_SENDER_DOMAINS:
            status, data = client.search(None, f'(SINCE "{since_str}" FROM "{domain}")')
            if status == "OK" and data and data[0]:
                msg_ids.update(data[0].split())

        for uid in sorted(msg_ids):
            status, msg_data = client.fetch(uid, "(RFC822)")
            if status != "OK" or not msg_data:
                continue
            raw_bytes = msg_data[0][1] if isinstance(msg_data[0], tuple) else None
            if not raw_bytes:
                continue
            msg = email.message_from_bytes(raw_bytes)
            sender = _decode_mime_header(msg.get("From"))
            subject = _decode_mime_header(msg.get("Subject"))
            message_id = _decode_mime_header(msg.get("Message-ID"))
            date_hdr = msg.get("Date")
            received_at = datetime.now(ET)
            if date_hdr:
                try:
                    received_at = parsedate_to_datetime(date_hdr)
                except Exception:
                    pass
            body_text, body_html = _extract_bodies(msg)
            results.append(
                {
                    "sender": sender,
                    "subject": subject,
                    "body_text": body_text,
                    "body_html": body_html,
                    "message_id": message_id or None,
                    "received_at": received_at,
                }
            )
    return results


async def poll_imap_once(settings: Settings, db: Database) -> list[WinAlert]:
    """Fetch recent lottery emails over TLS IMAP and persist new alerts."""
    raw_messages = await asyncio.to_thread(_fetch_recent_lottery_emails_sync, settings)
    known_shows = db.list_shows()
    new_actionable: list[WinAlert] = []
    for item in raw_messages:
        alert = classify_email(
            sender=item["sender"],
            subject=item["subject"],
            body_text=item["body_text"],
            body_html=item["body_html"],
            received_at=item["received_at"],
            message_id=item["message_id"],
            known_shows=known_shows,
        )
        if alert.event_type == AlertEventType.ignore:
            continue
        inserted = db.insert_win_alert_if_new(alert)
        if inserted:
            sync_alert_to_entries(db, alert)
            if alert.event_type in (
                AlertEventType.win,
                AlertEventType.verify_email,
                AlertEventType.waitlist,
            ):
                new_actionable.append(alert)
    return new_actionable
