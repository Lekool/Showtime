"""Tests for constrained utility optimizer, BD slot cap, conflicts, and Lucky Seat rules."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from curtaincall.db import ClaimedTicketConflictProvider, Database
from curtaincall.models import (
    ET,
    ChannelType,
    EntryRecord,
    EntryStatus,
    Opportunity,
    Platform,
    SchedulePolicy,
    Show,
    ShowPreference,
    ShowTier,
    ensure_utc,
)
from curtaincall.optimizer.engine import build_daily_slate


def _opp(
    slug: str,
    title: str,
    platform: Platform,
    curtain_et: datetime,
    *,
    open_et: datetime | None = None,
    close_et: datetime | None = None,
    price: float = 45.0,
    closing_date=None,
    channel: ChannelType = ChannelType.digital_lottery,
) -> Opportunity:
    day_prior = curtain_et.date() - timedelta(days=1)
    op = open_et or datetime.combine(day_prior, datetime.min.time().replace(hour=9), tzinfo=ET)
    cl = close_et or datetime.combine(day_prior, datetime.min.time().replace(hour=15), tzinfo=ET)
    return Opportunity(
        id=Opportunity.make_id(slug, platform, channel, curtain_et),
        show_slug=slug,
        show_title=title,
        closing_date=closing_date,
        platform=platform,
        channel=channel,
        curtain_at=ensure_utc(curtain_et),
        slot_type="matinee" if curtain_et.hour < 17 else "evening",
        window_open_at=ensure_utc(op),
        window_close_at=ensure_utc(cl),
        price_min_usd=price,
        price_max_usd=price,
        price_display=f"${price:.0f}",
        entry_url=f"https://example.com/{slug}",
    )


def test_bd_slot_cap_and_matinee_vs_evening() -> None:
    now_et = datetime(2026, 12, 14, 10, 0, tzinfo=ET)
    tue_eve = datetime(2026, 12, 15, 19, 0, tzinfo=ET)
    tue_mat = datetime(2026, 12, 15, 14, 0, tzinfo=ET)

    wicked_eve = _opp("wicked", "Wicked", Platform.broadway_direct, tue_eve, price=55.0)
    aladdin_eve = _opp("aladdin", "Aladdin", Platform.broadway_direct, tue_eve, price=35.0)
    aladdin_mat = _opp("aladdin", "Aladdin", Platform.broadway_direct, tue_mat, price=35.0)

    prefs = {
        "wicked": ShowPreference(show_slug="wicked", tier=ShowTier.must_see),
        "aladdin": ShowPreference(show_slug="aladdin", tier=ShowTier.nice_to_have),
    }
    policy = SchedulePolicy(max_price_usd=60.0)

    # 1. Before entering: Wicked evening active, Aladdin evening held back, Aladdin matinee active!
    slate1 = build_daily_slate(
        now=now_et,
        opportunities=[wicked_eve, aladdin_eve, aladdin_mat],
        policy=policy,
        show_prefs=prefs,
        entries={},
    )
    open_ids_1 = {it.opportunity.id for it in slate1.open_now}
    held_ids_1 = {it.opportunity.id for it in slate1.held_back_bd_cap}
    assert wicked_eve.id in open_ids_1
    assert aladdin_mat.id in open_ids_1
    assert aladdin_eve.id in held_ids_1
    assert "1 evening win/day" in slate1.held_back_bd_cap[0].warnings[0]

    # 2. After marking Wicked evening as entered: Aladdin evening MUST stay held back!
    entries = {
        wicked_eve.id: EntryRecord(
            opportunity_id=wicked_eve.id,
            show_slug="wicked",
            platform=Platform.broadway_direct,
            curtain_at=wicked_eve.curtain_at,
            status=EntryStatus.entered,
        )
    }
    slate2 = build_daily_slate(
        now=now_et,
        opportunities=[wicked_eve, aladdin_eve, aladdin_mat],
        policy=policy,
        show_prefs=prefs,
        entries=entries,
    )
    assert wicked_eve.id not in {it.opportunity.id for it in slate2.open_now}
    assert aladdin_eve.id in {it.opportunity.id for it in slate2.held_back_bd_cap}
    assert aladdin_mat.id in {it.opportunity.id for it in slate2.open_now}


def test_lucky_seat_warnings_closing_boost_and_claimed_conflict(tmp_path: Path) -> None:
    db = Database(tmp_path / "opt.db")
    now_pst = datetime(2026, 12, 14, 7, 0, tzinfo=ZoneInfo("America/Los_Angeles"))  # 10:00 ET
    sat_eve = datetime(2026, 12, 19, 19, 30, tzinfo=ET)
    tue_eve = datetime(2026, 12, 15, 19, 0, tzinfo=ET)

    hadestown_sat = _opp(
        "hadestown",
        "Hadestown",
        Platform.lucky_seat,
        sat_eve,
        open_et=datetime(2026, 12, 12, 10, 0, tzinfo=ET),
        close_et=datetime(2026, 12, 18, 9, 30, tzinfo=ET),
        price=49.0,
    )
    closing_show = _opp(
        "and-juliet",
        "& Juliet",
        Platform.telecharge,
        sat_eve,
        open_et=datetime(2026, 12, 14, 0, 1, tzinfo=ET),
        close_et=datetime(2026, 12, 18, 15, 0, tzinfo=ET),
        price=49.0,
        closing_date=datetime(2026, 12, 24, tzinfo=ET).date(),
    )
    tue_show = _opp(
        "outsiders",
        "The Outsiders",
        Platform.telecharge,
        tue_eve,
        open_et=datetime(2026, 12, 14, 0, 1, tzinfo=ET),
        close_et=datetime(2026, 12, 14, 15, 0, tzinfo=ET),
        price=49.0,
    )

    for s in ("hadestown", "and-juliet", "outsiders", "wicked"):
        db.upsert_show(Show(slug=s, title=s))

    # Claimed ticket on Tue 7:30 PM blocks tue_show (Tue 7:00 PM)
    db.record_entry(
        EntryRecord(
            opportunity_id="claimed-tue",
            show_slug="wicked",
            platform=Platform.broadway_direct,
            curtain_at=ensure_utc(datetime(2026, 12, 15, 19, 30, tzinfo=ET)),
            status=EntryStatus.claimed,
        )
    )

    prefs = {
        "hadestown": ShowPreference(show_slug="hadestown", tier=ShowTier.high),
        "and-juliet": ShowPreference(show_slug="and-juliet", tier=ShowTier.high),
        "outsiders": ShowPreference(show_slug="outsiders", tier=ShowTier.must_see),
    }
    slate = build_daily_slate(
        now=now_pst,
        opportunities=[hadestown_sat, closing_show, tue_show],
        policy=SchedulePolicy(default_tickets=2),
        show_prefs=prefs,
        entries={},
        conflict_provider=ClaimedTicketConflictProvider(db),
    )

    slugs = [it.opportunity.show_slug for it in slate.open_now]
    # Tue show blocked by claimed conflict
    assert "outsiders" not in slugs
    # Closing-soon show ranks above equal-tier open-run show
    assert slugs == ["and-juliet", "hadestown"]
    # Lucky Seat 2-ticket warning present
    hs_item = slate.open_now[1]
    assert any("both or neither" in w for w in hs_item.warnings)
    assert any("Friday 9:30 AM ET" in r for r in hs_item.reasons)


def test_zero_nag_empty_slate_when_unrated_or_entered() -> None:
    now_et = datetime(2026, 12, 14, 10, 0, tzinfo=ET)
    tue_eve = datetime(2026, 12, 15, 19, 0, tzinfo=ET)
    opp = _opp("wicked", "Wicked", Platform.broadway_direct, tue_eve)
    slate = build_daily_slate(
        now=now_et,
        opportunities=[opp],
        policy=SchedulePolicy(include_unrated=False),
        show_prefs={},
        entries={},
    )
    assert slate.open_now == []
