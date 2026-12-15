"""Event-driven, zero-nag APScheduler background worker (America/New_York)."""

from __future__ import annotations

from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from curtaincall.config import Settings
from curtaincall.db import ClaimedTicketConflictProvider, Database
from curtaincall.models import (
    ET,
    ChannelType,
    EntryStatus,
    Opportunity,
    Platform,
    ensure_utc,
)
from curtaincall.notifications.dispatcher import NotificationDispatcher
from curtaincall.optimizer.engine import build_daily_slate
from curtaincall.parsers.catalog_merger import refresh_catalog
from curtaincall.watchdog.imap_watcher import poll_imap_once


async def run_catalog_refresh_and_notify(
    db: Database,
    dispatcher: NotificationDispatcher,
    settings: Settings,
    *,
    now_et: datetime | None = None,
) -> None:
    """Refresh Broadway catalog and fire a single notification only for real changes."""
    ref_now = (now_et or datetime.now(ET)).astimezone(ET)
    diff = await refresh_catalog(
        db,
        enable_live_enrichers=settings.enable_live_enrichers,
        now_et=ref_now,
    )
    if diff.new_shows or diff.new_closing_soon or diff.new_announcements:
        sent = await dispatcher.dispatch_discovery_digest(
            diff, date_key=ref_now.date().isoformat()
        )
        if sent:
            for s in diff.new_shows:
                db.mark_show_notified(s.slug, mark_new=True)
            for s in diff.new_closing_soon:
                if s.closing_date:
                    db.mark_show_notified(s.slug, closing_date=s.closing_date)


async def run_batched_morning_action(
    db: Database,
    dispatcher: NotificationDispatcher,
    *,
    now_et: datetime | None = None,
    lucky_seat_early_pass: bool = False,
) -> bool:
    """Send at most one batched notification only when un-entered matched shows are open."""
    ref_now = (now_et or datetime.now(ET)).astimezone(ET)
    date_str = ref_now.date().isoformat()

    slate = build_daily_slate(
        now=ref_now,
        opportunities=db.list_opportunities(active_after=ref_now),
        policy=db.get_policy(),
        show_prefs=db.list_show_preferences(),
        entries=db.list_entries(),
        active_alerts=db.list_active_alerts(now=ref_now),
        conflict_provider=ClaimedTicketConflictProvider(db),
    )

    open_items = slate.open_now
    if not open_items:
        return False

    if lucky_seat_early_pass:
        # 09:05 ET pass: only wake user early if an un-entered Lucky Seat window closes at 09:30 today
        has_urgent_ls = any(
            it.opportunity.platform == Platform.lucky_seat
            and it.opportunity.window_close_at.astimezone(ET).date() == ref_now.date()
            for it in open_items
        )
        if not has_urgent_ls:
            return False
        sent = await dispatcher.dispatch_batched_slate(
            open_items,
            batch_key=f"batch:{date_str}:0905",
        )
        if sent:
            for it in open_items:
                db.log_notification(
                    f"batch_item:{date_str}:{it.opportunity.id}",
                    "batched_item",
                    it.opportunity.show_title,
                )
        return sent

    # 10:00 ET main pass: filter out items already included in a 09:05 alert today
    unpinged = [
        it
        for it in open_items
        if not db.was_notified(f"batch_item:{date_str}:{it.opportunity.id}")
    ]
    if not unpinged:
        return False

    sent = await dispatcher.dispatch_batched_slate(
        unpinged,
        batch_key=f"batch:{date_str}:1000",
    )
    if sent:
        for it in unpinged:
            db.log_notification(
                f"batch_item:{date_str}:{it.opportunity.id}",
                "batched_item",
                it.opportunity.show_title,
            )
    return sent


async def run_rush_heads_up(
    db: Database,
    dispatcher: NotificationDispatcher,
    *,
    target_platform: Platform,
    now_et: datetime | None = None,
) -> bool:
    """Ping 5m before TodayTix 9 AM or Telecharge 11 AM Digital Rush only if matched today."""
    ref_now = (now_et or datetime.now(ET)).astimezone(ET)
    slate = build_daily_slate(
        now=ref_now,
        opportunities=db.list_opportunities(active_after=ref_now),
        policy=db.get_policy(),
        show_prefs=db.list_show_preferences(),
        entries=db.list_entries(),
        active_alerts=db.list_active_alerts(now=ref_now),
        conflict_provider=ClaimedTicketConflictProvider(db),
    )
    matching = [
        it
        for it in slate.rush_today
        if it.opportunity.platform == target_platform
        and it.opportunity.channel in (ChannelType.digital_rush, ChannelType.mobile_rush)
    ]
    if not matching:
        return False

    label = "TodayTix" if target_platform == Platform.todaytix else "Telecharge"
    drop_label = "9:00 AM ET" if target_platform == Platform.todaytix else "11:00 AM ET"
    return await dispatcher.dispatch_rush_heads_up(
        matching,
        platform_label=label,
        drop_time_label=drop_label,
        date_key=ref_now.date().isoformat(),
    )


async def run_bd_check_status_nudge(
    db: Database,
    dispatcher: NotificationDispatcher,
    *,
    now_et: datetime | None = None,
) -> bool:
    """Nudge only when user marked a BD show entered today, draw closed, and no result email arrived."""
    ref_now = (now_et or datetime.now(ET)).astimezone(ET)
    ref_utc = ensure_utc(ref_now)
    entries = db.list_entries()
    alerts = db.list_all_alerts()

    resolved_slugs_today = {
        a.show_slug
        for a in alerts
        if a.platform == Platform.broadway_direct
        and a.received_at.astimezone(ET).date() == ref_now.date()
        and a.show_slug
    }

    pending_opps: list[Opportunity] = []
    for entry in entries.values():
        if entry.platform != Platform.broadway_direct:
            continue
        if entry.status != EntryStatus.entered or entry.check_status_nudged:
            continue
        opp = db.get_opportunity(entry.opportunity_id)
        if opp is None:
            continue
        close_et = opp.window_close_at.astimezone(ET)
        # Only nudge if window closed today within the last 3 hours and before now
        if (
            close_et.date() == ref_now.date()
            and close_et <= ref_now
            and (ref_utc - ensure_utc(close_et)) <= timedelta(hours=3)
            and opp.show_slug not in resolved_slugs_today
        ):
            pending_opps.append(opp)

    if not pending_opps:
        return False

    sent = await dispatcher.dispatch_bd_check_status_nudge(pending_opps, now_et=ref_now)
    if sent:
        for opp in pending_opps:
            db.mark_check_status_nudged(opp.id)
    return sent


async def run_imap_poll_and_dispatch(
    settings: Settings,
    db: Database,
    dispatcher: NotificationDispatcher,
) -> int:
    """Poll IMAP if configured and dispatch urgent alerts."""
    alerts = await poll_imap_once(settings, db)
    sent = 0
    for alert in alerts:
        if await dispatcher.dispatch_win_alert(alert):
            sent += 1
    return sent


def build_scheduler(
    settings: Settings,
    db: Database,
    dispatcher: NotificationDispatcher,
) -> AsyncIOScheduler:
    """Configure APScheduler jobs in America/New_York timezone."""
    scheduler = AsyncIOScheduler(timezone=ET)

    scheduler.add_job(
        run_catalog_refresh_and_notify,
        CronTrigger(hour="0,8,12,18", minute=45, timezone=ET),
        args=[db, dispatcher, settings],
        id="catalog_refresh",
        replace_existing=True,
    )
    scheduler.add_job(
        run_rush_heads_up,
        CronTrigger(hour=8, minute=55, timezone=ET),
        args=[db, dispatcher],
        kwargs={"target_platform": Platform.todaytix},
        id="rush_todaytix",
        replace_existing=True,
    )
    scheduler.add_job(
        run_batched_morning_action,
        CronTrigger(hour=9, minute=5, timezone=ET),
        args=[db, dispatcher],
        kwargs={"lucky_seat_early_pass": True},
        id="batched_0905",
        replace_existing=True,
    )
    scheduler.add_job(
        run_batched_morning_action,
        CronTrigger(hour=10, minute=0, timezone=ET),
        args=[db, dispatcher],
        kwargs={"lucky_seat_early_pass": False},
        id="batched_1000",
        replace_existing=True,
    )
    scheduler.add_job(
        run_rush_heads_up,
        CronTrigger(hour=10, minute=55, timezone=ET),
        args=[db, dispatcher],
        kwargs={"target_platform": Platform.telecharge},
        id="rush_telecharge",
        replace_existing=True,
    )
    scheduler.add_job(
        run_bd_check_status_nudge,
        CronTrigger(hour="14,15", minute=5, timezone=ET),
        args=[db, dispatcher],
        id="bd_check_status",
        replace_existing=True,
    )

    if settings.imap_host and settings.imap_username and settings.imap_password:
        scheduler.add_job(
            run_imap_poll_and_dispatch,
            IntervalTrigger(seconds=max(15, settings.imap_poll_seconds)),
            args=[settings, db, dispatcher],
            id="imap_poll",
            replace_existing=True,
        )

    return scheduler
