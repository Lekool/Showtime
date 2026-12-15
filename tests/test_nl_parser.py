"""Tests for deterministic natural-language schedule preference compiler."""

from __future__ import annotations

from datetime import date, datetime

from curtaincall.models import (
    ET,
    ChannelType,
    Opportunity,
    Platform,
    ShowPreference,
    ShowTier,
)
from curtaincall.optimizer.engine import matches_schedule
from curtaincall.preferences.nl_parser import parse_schedule_text


def _make_opp(
    curtain_et: datetime,
    *,
    price: float = 49.0,
    channel: ChannelType = ChannelType.digital_lottery,
) -> Opportunity:
    slot = "matinee" if curtain_et.hour < 17 else "evening"
    return Opportunity(
        id=f"id-{curtain_et.isoformat()}-{channel.value}",
        show_slug="wicked",
        show_title="Wicked",
        platform=Platform.broadway_direct,
        channel=channel,
        curtain_at=curtain_et,
        slot_type=slot,
        window_open_at=curtain_et.replace(hour=9),
        window_close_at=curtain_et.replace(hour=15),
        price_min_usd=price,
        price_max_usd=price,
        price_display=f"${price:.0f}",
        entry_url="https://lottery.broadwaydirect.com/show/wicked/",
    )


def test_compound_schedule_with_blackouts_budget_and_channels() -> None:
    ref = date(2026, 12, 14)
    pref = ShowPreference(show_slug="wicked", tier=ShowTier.must_see)
    policy, pills, warnings = parse_schedule_text(
        "Tue-Thu evenings after 7pm, Sat matinees, 2 tickets, max $55, skip Dec 24-26, no Mondays, include digital rush",
        reference_date=ref,
    )
    assert warnings == []
    assert policy.default_tickets == 2
    assert policy.max_price_usd == 55.0
    assert 0 in policy.excluded_days
    assert ChannelType.digital_rush in policy.channels
    assert len(policy.blackout_dates) == 1
    assert policy.blackout_dates[0].start == date(2026, 12, 24)
    assert policy.blackout_dates[0].end == date(2026, 12, 26)
    assert len(pills) >= 4

    # Tue 7:00 PM matches
    assert matches_schedule(_make_opp(datetime(2026, 12, 15, 19, 0, tzinfo=ET)), policy, pref)[0] is True
    # Tue 6:30 PM rejected (before 7pm)
    assert matches_schedule(_make_opp(datetime(2026, 12, 15, 18, 30, tzinfo=ET)), policy, pref)[0] is False
    # Tue 2:00 PM matinee rejected (only Sat matinees allowed)
    assert matches_schedule(_make_opp(datetime(2026, 12, 15, 14, 0, tzinfo=ET)), policy, pref)[0] is False
    # Sat 2:00 PM matinee matches
    assert matches_schedule(_make_opp(datetime(2026, 12, 19, 14, 0, tzinfo=ET)), policy, pref)[0] is True
    # Sat 8:00 PM evening rejected
    assert matches_schedule(_make_opp(datetime(2026, 12, 19, 20, 0, tzinfo=ET)), policy, pref)[0] is False
    # Thu Dec 24 7:00 PM rejected (blackout)
    assert matches_schedule(_make_opp(datetime(2026, 12, 24, 19, 0, tzinfo=ET)), policy, pref)[0] is False
    # Price $60 rejected (max $55)
    assert matches_schedule(_make_opp(datetime(2026, 12, 15, 19, 0, tzinfo=ET), price=60.0), policy, pref)[0] is False


def test_year_rollover_and_various_phrases() -> None:
    ref = date(2026, 12, 14)

    p1, _, _ = parse_schedule_text("weekdays, solo, under $50, skip Jan 2-4", reference_date=ref)
    assert p1.default_tickets == 1
    assert p1.max_price_usd == 50.0
    assert p1.blackout_dates[0].start == date(2027, 1, 2)
    assert p1.blackout_dates[0].end == date(2027, 1, 4)
    assert p1.day_slot_rules[0].days == [0, 1, 2, 3, 4]

    p2, _, _ = parse_schedule_text("Dec 30 - Jan 2 skip", reference_date=ref)
    assert p2.blackout_dates[0].start == date(2026, 12, 30)
    assert p2.blackout_dates[0].end == date(2027, 1, 2)

    p3, _, _ = parse_schedule_text("weekends, lotteries only, 1 tix", reference_date=ref)
    assert p3.default_tickets == 1
    assert ChannelType.digital_rush not in p3.channels
    assert ChannelType.mobile_rush not in p3.channels
    assert p3.day_slot_rules[0].days == [5, 6]

    p4, _, _ = parse_schedule_text("Tue and Thu evenings, no matinees, for two, up to $45", reference_date=ref)
    assert p4.default_tickets == 2
    assert p4.max_price_usd == 45.0
    assert p4.day_slot_rules[0].days == [1, 3]
    assert p4.day_slot_rules[0].slots == ["evening"]

    p5, _, _ = parse_schedule_text("every day, closing within 45 days, enter all broadway direct, include unrated", reference_date=ref)
    assert p5.closing_soon_days == 45
    assert p5.bd_slot_cap_strategy == "enter_all_warn"
    assert p5.include_unrated is True
    assert p5.day_slot_rules[0].days == [0, 1, 2, 3, 4, 5, 6]

    p6, _, _ = parse_schedule_text("matinees only, skip 12/31", reference_date=ref)
    assert p6.day_slot_rules[0].slots == ["matinee"]
    assert p6.blackout_dates[0].start == date(2026, 12, 31)
