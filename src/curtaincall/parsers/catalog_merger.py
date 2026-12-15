"""Merge bwayrush catalog with platform window synthesis and optional live enrichers."""

from __future__ import annotations

from datetime import datetime, time, timedelta

import httpx

from curtaincall.db import Database
from curtaincall.models import (
    ET,
    CatalogDiff,
    ChannelType,
    Opportunity,
    Platform,
    Show,
    ensure_utc,
)
from curtaincall.parsers.broadway_direct import (
    BD_CHECK_STATUS_URL,
    enrich_broadway_direct_show,
)
from curtaincall.parsers.bwayrush import (
    BwayRushCatalog,
    RawDiscountOffer,
    fetch_bwayrush_catalog,
)
from curtaincall.parsers.lucky_seat import (
    LUCKY_SEAT_RESULTS_URL,
    enrich_lucky_seat_show,
)

# Broadway Direct shows with non-default open/close schedules (ET, day prior)
BD_CUSTOM_WINDOWS: dict[str, tuple[time, time]] = {
    "stranger-things-the-first-shadow": (time(7, 0), time(14, 0)),
    "the-lost-boys": (time(7, 0), time(14, 0)),
    "death-becomes-her": (time(7, 0), time(14, 0)),
    "six": (time(9, 0), time(18, 0)),
}


def synthesize_window(
    show: Show,
    curtain_et: datetime,
    offer: RawDiscountOffer,
    now_et: datetime,
) -> tuple[datetime, datetime, list[str], int, str | None]:
    """Compute (window_open_at, window_close_at, draw_times_et, claim_window_minutes, check_status_url)."""
    perf_date = curtain_et.date()
    day_prior = perf_date - timedelta(days=1)

    if offer.channel == ChannelType.digital_rush or offer.channel == ChannelType.mobile_rush:
        open_hour = 9 if offer.platform == Platform.todaytix else 11
        open_at = datetime.combine(perf_date, time(open_hour, 0), tzinfo=ET)
        return (open_at, curtain_et, [], 15, None)

    if offer.channel == ChannelType.special_draw:
        open_at = now_et - timedelta(hours=1)
        close_at = offer.expire_at or (now_et + timedelta(days=7))
        return (open_at, close_at, [], 60, None)

    if offer.platform == Platform.broadway_direct:
        open_t, close_t = BD_CUSTOM_WINDOWS.get(show.slug, (time(9, 0), time(15, 0)))
        open_at = datetime.combine(day_prior, open_t, tzinfo=ET)
        close_at = datetime.combine(day_prior, close_t, tzinfo=ET)
        draw_str = close_t.strftime("%H:%M")
        return (open_at, close_at, [draw_str], 60, BD_CHECK_STATUS_URL)

    if offer.platform == Platform.telecharge:
        open_at = datetime.combine(day_prior, time(0, 1), tzinfo=ET)
        close_at = datetime.combine(day_prior, time(15, 0), tzinfo=ET)
        return (open_at, close_at, ["10:00", "15:00"], 300, "https://rush.telecharge.com/")

    if offer.platform == Platform.lucky_seat:
        # Weekday (Tue-Fri): closes 09:30 ET day prior.
        # Weekend batch (Sat, Sun, Mon): closes preceding Friday at 09:30 ET.
        wd = perf_date.weekday()
        if wd == 5:  # Saturday -> Friday -1d
            close_date = perf_date - timedelta(days=1)
        elif wd == 6:  # Sunday -> Friday -2d
            close_date = perf_date - timedelta(days=2)
        elif wd == 0:  # Monday -> Friday -3d
            close_date = perf_date - timedelta(days=3)
        else:  # Tue/Wed/Thu/Fri -> day prior
            close_date = day_prior
        open_at = datetime.combine(perf_date - timedelta(days=7), time(10, 0), tzinfo=ET)
        close_at = datetime.combine(close_date, time(9, 30), tzinfo=ET)
        return (open_at, close_at, ["10:00"], 60, LUCKY_SEAT_RESULTS_URL)

    if offer.platform == Platform.hamilton:
        # Weekly batch for the following Mon-Sun week:
        # Opens 2 Fridays before perf_mon (10:00 ET), closes Thursday before perf_mon (12:00 ET).
        perf_mon = perf_date - timedelta(days=perf_date.weekday())
        close_thu = perf_mon - timedelta(days=4)
        open_fri = close_thu - timedelta(days=6)
        open_at = datetime.combine(open_fri, time(10, 0), tzinfo=ET)
        close_at = datetime.combine(close_thu, time(12, 0), tzinfo=ET)
        return (open_at, close_at, ["13:00"], 120, None)

    if offer.platform == Platform.todaytix:
        if "harry-potter" in show.slug:
            # Friday Forty: Mon 00:01 ET -> Fri 13:00 ET for the following Mon-Sun week
            perf_mon = perf_date - timedelta(days=perf_date.weekday())
            close_fri = perf_mon - timedelta(days=3)
            open_mon = close_fri - timedelta(days=4)
            open_at = datetime.combine(open_mon, time(0, 1), tzinfo=ET)
            close_at = datetime.combine(close_fri, time(13, 0), tzinfo=ET)
            return (open_at, close_at, ["13:00"], 60, None)
        # Daily TodayTix mobile lotteries typically stay open until morning of show
        open_at = datetime.combine(day_prior, time(0, 1), tzinfo=ET)
        close_at = datetime.combine(perf_date, time(11, 0), tzinfo=ET)
        return (open_at, close_at, ["11:00"], 60, None)

    # Generic fallback: day-prior 09:00-15:00 ET
    open_at = datetime.combine(day_prior, time(9, 0), tzinfo=ET)
    close_at = datetime.combine(day_prior, time(15, 0), tzinfo=ET)
    return (open_at, close_at, ["15:00"], 60, None)


def build_opportunities_from_catalog(
    catalog: BwayRushCatalog,
    *,
    now_et: datetime | None = None,
) -> list[Opportunity]:
    """Convert parsed BwayRush catalog records into canonical Opportunity objects."""
    ref_now = (now_et or datetime.now(ET)).astimezone(ET)
    opportunities: list[Opportunity] = []
    seen_ids: set[str] = set()

    for rec in catalog.shows:
        show = rec.show
        for offer in rec.offers:
            if offer.channel == ChannelType.special_draw and offer.special_name:
                # Special draws are show-level opportunities (not multiplied across every curtain)
                anchor_curtain = (
                    rec.curtains_et[0]
                    if rec.curtains_et
                    else datetime.combine(ref_now.date() + timedelta(days=1), time(19, 0), tzinfo=ET)
                )
                open_at, close_at, draws, claim_min, check_url = synthesize_window(
                    show, anchor_curtain, offer, ref_now
                )
                opp_id = Opportunity.make_id(
                    show.slug, offer.platform, offer.channel, anchor_curtain
                )
                if opp_id in seen_ids:
                    continue
                seen_ids.add(opp_id)
                opportunities.append(
                    Opportunity(
                        id=opp_id,
                        show_slug=show.slug,
                        show_title=show.title,
                        theater=show.theater,
                        closing_date=show.closing_date,
                        platform=offer.platform,
                        channel=offer.channel,
                        curtain_at=ensure_utc(anchor_curtain),
                        slot_type="matinee" if anchor_curtain.hour < 17 else "evening",
                        window_open_at=ensure_utc(open_at),
                        window_close_at=ensure_utc(close_at),
                        draw_times_et=draws,
                        claim_window_minutes=claim_min,
                        price_min_usd=offer.price_min,
                        price_max_usd=offer.price_max,
                        price_display=offer.price_display,
                        ticket_limit=2,
                        entry_url=offer.entry_url,
                        check_status_url=check_url,
                        special_name=offer.special_name,
                        note=offer.note,
                    )
                )
                continue

            for curtain_et in rec.curtains_et:
                open_at, close_at, draws, claim_min, check_url = synthesize_window(
                    show, curtain_et, offer, ref_now
                )
                if close_at <= ref_now - timedelta(hours=1):
                    continue
                opp_id = Opportunity.make_id(
                    show.slug, offer.platform, offer.channel, curtain_et
                )
                if opp_id in seen_ids:
                    continue
                seen_ids.add(opp_id)
                opportunities.append(
                    Opportunity(
                        id=opp_id,
                        show_slug=show.slug,
                        show_title=show.title,
                        theater=show.theater,
                        closing_date=show.closing_date,
                        platform=offer.platform,
                        channel=offer.channel,
                        curtain_at=ensure_utc(curtain_et),
                        slot_type="matinee" if curtain_et.hour < 17 else "evening",
                        window_open_at=ensure_utc(open_at),
                        window_close_at=ensure_utc(close_at),
                        draw_times_et=draws,
                        claim_window_minutes=claim_min,
                        price_min_usd=offer.price_min,
                        price_max_usd=offer.price_max,
                        price_display=offer.price_display,
                        ticket_limit=2,
                        entry_url=offer.entry_url,
                        check_status_url=check_url,
                        special_name=offer.special_name,
                        note=offer.note,
                    )
                )

    return opportunities


async def refresh_catalog(
    db: Database,
    *,
    catalog: BwayRushCatalog | None = None,
    enable_live_enrichers: bool = False,
    now_et: datetime | None = None,
    client: httpx.AsyncClient | None = None,
) -> CatalogDiff:
    """Refresh catalog into SQLite and compute zero-nag discovery diffs."""
    ref_now = (now_et or datetime.now(ET)).astimezone(ET)
    policy = db.get_policy()
    warnings: list[str] = []

    if catalog is None:
        try:
            catalog = await fetch_bwayrush_catalog(now_et=ref_now, client=client)
            db.log_parser_run("bwayrush", True, len(catalog.shows), "ok")
        except Exception as exc:
            db.log_parser_run("bwayrush", False, 0, str(exc))
            return CatalogDiff(
                total_shows=len(db.list_shows()),
                total_opportunities=len(db.list_opportunities(active_after=ref_now)),
                warnings=[f"Catalog refresh failed (kept last-known-good state): {exc}"],
            )
    else:
        db.log_parser_run("bwayrush_fixture", True, len(catalog.shows), "ok")

    new_shows: list[Show] = []
    new_closing_soon: list[Show] = []

    for rec in catalog.shows:
        is_new_actionable, has_new_closing = db.upsert_show(rec.show)
        if is_new_actionable:
            new_shows.append(rec.show)
        if has_new_closing and rec.show.closing_date is not None:
            days_left = (rec.show.closing_date - ref_now.date()).days
            if 0 <= days_left <= policy.closing_soon_days:
                new_closing_soon.append(rec.show)

    opportunities = build_opportunities_from_catalog(catalog, now_et=ref_now)

    # Optional direct enrichment for BD/Lucky Seat when explicitly enabled on residential IPs
    if enable_live_enrichers:
        bd_urls = {
            o.entry_url
            for o in opportunities
            if o.platform == Platform.broadway_direct and "/show/" in o.entry_url
        }
        for url in sorted(bd_urls):
            res = await enrich_broadway_direct_show(url, now_et=ref_now, client=client)
            if not res.ok:
                warnings.append(f"BD enricher skipped {url}: {res.reason}")
                continue
            by_curtain = {ensure_utc(r.curtain_at): r for r in res.rows}
            for opp in opportunities:
                if opp.entry_url == url and ensure_utc(opp.curtain_at) in by_curtain:
                    row = by_curtain[ensure_utc(opp.curtain_at)]
                    if row.window_open_at:
                        opp.window_open_at = ensure_utc(row.window_open_at)
                    if row.window_close_at:
                        opp.window_close_at = ensure_utc(row.window_close_at)
                    opp.ticket_limit = row.ticket_limit
                    opp.entry_url = row.entry_url

        ls_urls = {
            o.entry_url
            for o in opportunities
            if o.platform == Platform.lucky_seat and "/shows/" in o.entry_url
        }
        for url in sorted(ls_urls):
            res = await enrich_lucky_seat_show(url, client=client)
            if not res.ok:
                warnings.append(f"Lucky Seat enricher skipped {url}: {res.reason}")
                continue
            if res.details:
                for opp in opportunities:
                    if opp.entry_url == url:
                        opp.ticket_limit = res.details.ticket_limit
                        if res.details.price_min is not None:
                            opp.price_min_usd = res.details.price_min
                            opp.price_max_usd = res.details.price_max

    db.upsert_opportunities(opportunities)
    new_announcements = db.record_unseen_announcements(catalog.announcements)

    return CatalogDiff(
        total_shows=len(catalog.shows),
        total_opportunities=len(opportunities),
        new_shows=new_shows,
        new_closing_soon=new_closing_soon,
        new_announcements=new_announcements,
        warnings=warnings,
    )
