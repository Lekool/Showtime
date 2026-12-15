"""Multi-provider notification dispatcher with deduplication (ntfy primary)."""

from __future__ import annotations

from datetime import datetime

import httpx

from curtaincall.config import Settings
from curtaincall.db import Database
from curtaincall.models import (
    ET,
    AlertEventType,
    CatalogDiff,
    Opportunity,
    SlateItem,
    WinAlert,
)


class NotificationDispatcher:
    """Sends deduplicated urgent/actionable notifications via ntfy and optional secondary channels."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.transport = transport

    def _go_url(self) -> str:
        base = self.settings.public_base_url.rstrip("/")
        return f"{base}/go?token={self.settings.app_secret_token}"

    async def _post_ntfy(
        self,
        *,
        title: str,
        body: str,
        priority: str,
        tags: str,
        click_url: str,
        actions: list[str] | None = None,
    ) -> bool:
        if not self.settings.ntfy_topic:
            return False
        url = f"{self.settings.ntfy_url.rstrip('/')}/{self.settings.ntfy_topic.lstrip('/')}"
        headers: dict[str, str] = {
            "Title": title,
            "Priority": priority,
            "Tags": tags,
            "Click": click_url,
        }
        if actions:
            headers["Actions"] = "; ".join(actions[:3])
        if self.settings.ntfy_token:
            headers["Authorization"] = f"Bearer {self.settings.ntfy_token}"

        async with httpx.AsyncClient(timeout=10.0, transport=self.transport) as client:
            resp = await client.post(url, content=body.encode("utf-8"), headers=headers)
            return resp.status_code < 400

    async def _post_secondary_channels(
        self,
        *,
        title: str,
        body: str,
        urgent: bool,
        url: str,
    ) -> bool:
        sent_any = False
        async with httpx.AsyncClient(timeout=10.0, transport=self.transport) as client:
            if self.settings.pushover_user_key and self.settings.pushover_app_token:
                data = {
                    "token": self.settings.pushover_app_token,
                    "user": self.settings.pushover_user_key,
                    "title": title,
                    "message": body,
                    "url": url,
                    "priority": "2" if urgent else "0",
                }
                if urgent:
                    data["retry"] = "60"
                    data["expire"] = "3600"
                resp = await client.post("https://api.pushover.net/1/messages.json", data=data)
                sent_any = sent_any or (resp.status_code < 400)

            if self.settings.telegram_bot_token and self.settings.telegram_chat_id:
                tg_url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendMessage"
                payload = {
                    "chat_id": self.settings.telegram_chat_id,
                    "text": f"{title}\n\n{body}\n{url}",
                }
                resp = await client.post(tg_url, json=payload)
                sent_any = sent_any or (resp.status_code < 400)

            if (
                self.settings.twilio_account_sid
                and self.settings.twilio_auth_token
                and self.settings.twilio_from_number
                and self.settings.twilio_to_number
            ):
                tw_url = (
                    f"https://api.twilio.com/2010-04-01/Accounts/"
                    f"{self.settings.twilio_account_sid}/Messages.json"
                )
                resp = await client.post(
                    tw_url,
                    auth=(self.settings.twilio_account_sid, self.settings.twilio_auth_token),
                    data={
                        "From": self.settings.twilio_from_number,
                        "To": self.settings.twilio_to_number,
                        "Body": f"{title}: {body} {url}",
                    },
                )
                sent_any = sent_any or (resp.status_code < 400)

            if self.settings.generic_webhook_url:
                resp = await client.post(
                    self.settings.generic_webhook_url,
                    json={"title": title, "body": body, "url": url, "urgent": urgent},
                )
                sent_any = sent_any or (resp.status_code < 400)

        return sent_any

    async def send(
        self,
        *,
        dedupe_key: str,
        category: str,
        title: str,
        body: str,
        priority: str = "default",
        tags: str = "performing_arts",
        click_url: str | None = None,
        actions: list[str] | None = None,
        urgent: bool = False,
    ) -> bool:
        """Send a deduplicated notification across configured providers."""
        if self.db.was_notified(dedupe_key):
            return False

        target_url = click_url or self._go_url()
        ntfy_ok = await self._post_ntfy(
            title=title,
            body=body,
            priority=priority,
            tags=tags,
            click_url=target_url,
            actions=actions,
        )
        sec_ok = await self._post_secondary_channels(
            title=title,
            body=body,
            urgent=urgent,
            url=target_url,
        )
        dispatched = ntfy_ok or sec_ok
        if dispatched:
            self.db.log_notification(dedupe_key, category, title)
        return dispatched

    async def dispatch_win_alert(self, alert: WinAlert) -> bool:
        """Send immediate urgent push notification for WIN, VERIFY_EMAIL, or WAITLIST."""
        if alert.event_type not in (
            AlertEventType.win,
            AlertEventType.verify_email,
            AlertEventType.waitlist,
        ):
            return False

        go_url = self._go_url()
        claim_url = alert.claim_url or go_url
        show_label = alert.show_title or alert.platform.value.replace("_", " ").title()

        deadline_str = ""
        if alert.expires_at is not None:
            exp_et = alert.expires_at.astimezone(ET)
            mins_left = max(0, int((alert.expires_at - alert.received_at).total_seconds() // 60))
            deadline_str = f"Claim by {exp_et.strftime('%I:%M %p ET')} ({mins_left}m window)"

        if alert.event_type == AlertEventType.verify_email:
            title = f"VERIFY EMAIL: {show_label}"
            body = f"Click to verify your {alert.platform.value} entry email.\n{deadline_str}".strip()
            priority = "urgent"
            tags = "warning,envelope"
            actions = [f"view, Verify Email, {claim_url}", f"view, Open /go, {go_url}"]
            urgent = True
        elif alert.event_type == AlertEventType.win:
            title = f"YOU WON: {show_label}!"
            body = f"{deadline_str}\nSubject: {alert.subject}".strip()
            priority = "urgent"
            tags = "rotating_light,ticket"
            actions = [f"view, Claim Tickets, {claim_url}", f"view, Open /go, {go_url}"]
            urgent = True
        else:
            title = f"Waitlist Update: {show_label}"
            body = f"Check waitlist / standby status.\n{alert.subject}".strip()
            priority = "high"
            tags = "hourglass,ticket"
            actions = [f"view, Check Status, {claim_url}", f"view, Open /go, {go_url}"]
            urgent = False

        return await self.send(
            dedupe_key=f"alert:{alert.id}",
            category=f"alert_{alert.event_type.value.lower()}",
            title=title,
            body=body,
            priority=priority,
            tags=tags,
            click_url=claim_url,
            actions=actions,
            urgent=urgent,
        )

    async def dispatch_batched_slate(
        self,
        items: list[SlateItem],
        *,
        batch_key: str,
    ) -> bool:
        """Send one batched action ping only when un-entered matched shows are open."""
        if not items:
            return False
        go_url = self._go_url()
        lines = []
        for it in items[:6]:
            o = it.opportunity
            curt_et = o.curtain_at.astimezone(ET)
            close_et = o.window_close_at.astimezone(ET)
            lines.append(
                f"• {o.show_title} ({curt_et.strftime('%a %I:%M%p')}) — "
                f"{o.price_display or 'Lotto'}, closes {close_et.strftime('%I:%M%p ET')}"
            )
        if len(items) > 6:
            lines.append(f"+ {len(items) - 6} more on /go")

        actions = [f"view, Open /go ({len(items)}), {go_url}"]
        for it in items[:2]:
            actions.append(f"view, Enter {it.opportunity.show_title[:18]}, {it.opportunity.entry_url}")

        return await self.send(
            dedupe_key=batch_key,
            category="batched_slate",
            title=f"{len(items)} Broadway lotter{'y' if len(items) == 1 else 'ies'} match today",
            body="\n".join(lines),
            priority="default",
            tags="performing_arts,ticket",
            click_url=go_url,
            actions=actions,
            urgent=False,
        )

    async def dispatch_discovery_digest(self, diff: CatalogDiff, *, date_key: str) -> bool:
        """Send single zero-nag notification when new shows or closing dates appear."""
        if not (diff.new_shows or diff.new_closing_soon or diff.new_announcements):
            return False
        lines: list[str] = []
        if diff.new_shows:
            titles = ", ".join(s.title for s in diff.new_shows[:6])
            lines.append(f"New lottery/rush shows: {titles}")
        if diff.new_closing_soon:
            closing_bits = ", ".join(
                f"{s.title} (closes {s.closing_date.isoformat()})"
                for s in diff.new_closing_soon[:5]
                if s.closing_date
            )
            lines.append(f"Closing soon: {closing_bits}")
        if diff.new_announcements:
            ann_bits = "; ".join(
                f"{a.title}: {a.text}" for a in diff.new_announcements[:4]
            )
            lines.append(f"Updates: {ann_bits}")
        lines.append("Open Gemini to rate or pass on these shows so you aren't nagged again.")

        slugs_sig = ",".join(
            sorted(
                [s.slug for s in diff.new_shows]
                + [s.slug for s in diff.new_closing_soon]
                + [a.id for a in diff.new_announcements]
            )
        )
        return await self.send(
            dedupe_key=f"discovery:{date_key}:{hash(slugs_sig)}",
            category="new_discovery",
            title="New Broadway show / closing alert",
            body="\n".join(lines),
            priority="low",
            tags="sparkles,performing_arts",
            click_url=self._go_url(),
            actions=[f"view, Open /go, {self._go_url()}"],
            urgent=False,
        )

    async def dispatch_rush_heads_up(
        self,
        items: list[SlateItem],
        *,
        platform_label: str,
        drop_time_label: str,
        date_key: str,
    ) -> bool:
        """Send 5-minute heads-up before TodayTix 9 AM or Telecharge 11 AM Digital Rush."""
        if not items:
            return False
        go_url = self._go_url()
        names = ", ".join(
            f"{it.opportunity.show_title} ({it.opportunity.price_display})"
            for it in items[:4]
        )
        return await self.send(
            dedupe_key=f"rush:{date_key}:{platform_label.lower()}",
            category="rush_heads_up",
            title=f"{platform_label} Digital Rush opens in 5m ({drop_time_label})",
            body=f"Matched wishlist shows: {names}",
            priority="high",
            tags="alarm_clock,ticket",
            click_url=items[0].opportunity.entry_url if len(items) == 1 else go_url,
            actions=[
                f"view, Open /go, {go_url}",
                f"view, {items[0].opportunity.show_title[:20]}, {items[0].opportunity.entry_url}",
            ],
            urgent=False,
        )

    async def dispatch_bd_check_status_nudge(
        self,
        pending_opps: list[Opportunity],
        *,
        now_et: datetime,
    ) -> bool:
        """Quiet fallback nudge if BD entered draws closed and no WIN/LOSS email arrived yet."""
        if not pending_opps:
            return False
        names = ", ".join(o.show_title for o in pending_opps[:4])
        check_url = (
            pending_opps[0].check_status_url
            or "https://lottery.broadwaydirect.com/check-status/"
        )
        return await self.send(
            dedupe_key=f"bd_status:{now_et.date().isoformat()}:{now_et.hour}",
            category="bd_check_status",
            title="Check Broadway Direct lottery results",
            body=f"Draw closed for {names} and no result email was detected yet.",
            priority="default",
            tags="mag,ticket",
            click_url=check_url,
            actions=[f"view, Check BD Status, {check_url}", f"view, Open /go, {self._go_url()}"],
            urgent=False,
        )
