"""Constrained utility optimizer & Broadway platform-rule engine."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta

from curtaincall.db import ConflictProvider
from curtaincall.models import (
    ET,
    TIER_WEIGHTS,
    ChannelType,
    DailySlate,
    EntryRecord,
    EntryStatus,
    Opportunity,
    Platform,
    SchedulePolicy,
    ShowPreference,
    ShowTier,
    SlateItem,
    WinAlert,
    ensure_utc,
)


def _parse_hhmm(raw: str | None) -> time | None:
    if not raw:
        return None
    parts = raw.split(":")
    return time(int(parts[0]), int(parts[1]))


def matches_schedule(
    opp: Opportunity,
    policy: SchedulePolicy,
    pref: ShowPreference | None,
) -> tuple[bool, list[str]]:
    """Check whether an opportunity satisfies schedule, budget, channel, and preference filters."""
    tier = pref.tier if pref else ShowTier.unrated
    if tier == ShowTier.exclude:
        return (False, ["Excluded show"])
    if tier == ShowTier.unrated and not policy.include_unrated:
        return (False, ["Unrated show"])

    allowed_channels = (
        pref.channels_override
        if pref and pref.channels_override is not None
        else policy.channels
    )
    if opp.channel not in allowed_channels:
        return (False, ["Channel disabled"])

    max_price = (
        pref.max_price_usd
        if pref and pref.max_price_usd is not None
        else policy.max_price_usd
    )
    if opp.price_min_usd is not None and opp.price_min_usd > max_price:
        return (False, [f"Price ${opp.price_min_usd:.0f} exceeds max ${max_price:.0f}"])

    curtain_et = opp.curtain_at.astimezone(ET)
    perf_date = curtain_et.date()
    perf_time = curtain_et.time()
    weekday = perf_date.weekday()

    if weekday in policy.excluded_days:
        return (False, ["Excluded weekday"])

    for br in policy.blackout_dates:
        if br.start <= perf_date <= br.end:
            return (False, [f"Blackout date {perf_date.isoformat()}"])

    if policy.include_dates:
        if not any(inc.start <= perf_date <= inc.end for inc in policy.include_dates):
            return (False, ["Outside include_dates"])

    matched_rule = False
    for rule in policy.day_slot_rules:
        if weekday not in rule.days:
            continue
        if opp.slot_type not in rule.slots:
            continue
        earliest = _parse_hhmm(rule.earliest_time)
        latest = _parse_hhmm(rule.latest_time)
        if earliest and perf_time < earliest:
            continue
        if latest and perf_time > latest:
            continue
        matched_rule = True
        break

    if not matched_rule:
        return (False, ["Does not match day/slot rules"])

    return (True, [])


def score_opportunity(
    opp: Opportunity,
    policy: SchedulePolicy,
    pref: ShowPreference | None,
    now_et: datetime,
) -> tuple[float, list[str]]:
    """Compute utility score and human-readable ranking reasons."""
    tier = pref.tier if pref else ShowTier.unrated
    score = float(TIER_WEIGHTS[tier])
    reasons: list[str] = [f"Tier: {tier.value.replace('_', ' ')}"]

    if opp.closing_date is not None:
        days_left = (opp.closing_date - now_et.date()).days
        if 0 <= days_left <= 14:
            score += 40.0
            reasons.append(f"Closing in {days_left}d (+40)")
        elif 14 < days_left <= policy.closing_soon_days:
            score += 20.0
            reasons.append(f"Closing within {days_left}d (+20)")

    max_price = (
        pref.max_price_usd
        if pref and pref.max_price_usd is not None
        else policy.max_price_usd
    )
    if opp.price_min_usd is not None and opp.price_min_usd <= max_price:
        value_bonus = min(15.0, max(0.0, (max_price - opp.price_min_usd) * 0.4))
        if value_bonus >= 1.0:
            score += value_bonus
            reasons.append(f"Great price ${opp.price_min_usd:.0f}")

    if opp.channel == ChannelType.special_draw:
        score += 15.0
        reasons.append(f"Special draw: {opp.special_name or 'flash'}")

    return (round(score, 2), reasons)


def build_daily_slate(
    *,
    now: datetime,
    opportunities: list[Opportunity],
    policy: SchedulePolicy,
    show_prefs: dict[str, ShowPreference],
    entries: dict[str, EntryRecord],
    active_alerts: list[WinAlert] | None = None,
    conflict_provider: ConflictProvider | None = None,
) -> DailySlate:
    """Build ranked, conflict-free, platform-rule-compliant daily action slate."""
    now_et = now.astimezone(ET)
    now_utc = ensure_utc(now_et)

    busy_intervals: list[tuple[datetime, datetime]] = []
    if conflict_provider is not None and opportunities:
        min_c = min(ensure_utc(o.curtain_at) for o in opportunities)
        max_c = max(ensure_utc(o.curtain_at) for o in opportunities)
        busy_intervals = conflict_provider.get_busy_intervals(min_c, max_c)

    candidates: list[SlateItem] = []
    entered_today: list[SlateItem] = []

    for opp in opportunities:
        close_et = opp.window_close_at.astimezone(ET)
        open_et = opp.window_open_at.astimezone(ET)
        if close_et <= now_et:
            continue

        pref = show_prefs.get(opp.show_slug)
        ok, _ = matches_schedule(opp, policy, pref)
        if not ok:
            continue

        curtain_utc = ensure_utc(opp.curtain_at)
        if any(b_start <= curtain_utc <= b_end for b_start, b_end in busy_intervals):
            continue

        entry = entries.get(opp.id)
        entry_status = entry.status if entry else EntryStatus.pending
        tickets_req = min(
            opp.ticket_limit,
            pref.ticket_count if pref and pref.ticket_count else policy.default_tickets,
        )
        tier = pref.tier if pref else ShowTier.unrated
        utility, reasons = score_opportunity(opp, policy, pref, now_et)

        warnings: list[str] = []
        if opp.platform == Platform.lucky_seat and tickets_req == 2:
            warnings.append(
                "Lucky Seat all-or-nothing: winning 2 tickets requires purchasing both or neither."
            )
        curtain_et = opp.curtain_at.astimezone(ET)
        if (
            opp.platform == Platform.lucky_seat
            and opp.channel == ChannelType.digital_lottery
            and curtain_et.weekday() in (5, 6, 0)
        ):
            reasons.append("Weekend batch closes Friday 9:30 AM ET")

        closes_within_60m = (close_et - now_et) <= timedelta(minutes=60) and open_et <= now_et

        if entry_status in (
            EntryStatus.entered,
            EntryStatus.won,
            EntryStatus.claimed,
            EntryStatus.lost,
        ):
            if curtain_et.date() >= now_et.date():
                entered_today.append(
                    SlateItem(
                        opportunity=opp,
                        tier=tier,
                        utility_score=utility,
                        recommendation="entered_today",
                        reasons=reasons,
                        warnings=warnings,
                        entry_status=entry_status,
                        tickets_requested=tickets_req,
                        closes_within_60m=closes_within_60m,
                    )
                )
            continue

        if entry_status == EntryStatus.skipped:
            continue

        is_rush = opp.channel in (ChannelType.digital_rush, ChannelType.mobile_rush)
        if is_rush:
            if curtain_et.date() == now_et.date():
                candidates.append(
                    SlateItem(
                        opportunity=opp,
                        tier=tier,
                        utility_score=utility,
                        recommendation="rush_reminder",
                        reasons=reasons,
                        warnings=warnings,
                        entry_status=entry_status,
                        tickets_requested=tickets_req,
                        closes_within_60m=closes_within_60m,
                    )
                )
            continue

        if open_et <= now_et < close_et:
            rec = "enter_now"
        elif open_et <= now_et + timedelta(hours=24):
            rec = "upcoming_today"
        else:
            continue

        candidates.append(
            SlateItem(
                opportunity=opp,
                tier=tier,
                utility_score=utility,
                recommendation=rec,
                reasons=reasons,
                warnings=warnings,
                entry_status=entry_status,
                tickets_requested=tickets_req,
                closes_within_60m=closes_within_60m,
            )
        )

    # Enforce Broadway Direct 1-matinee / 1-evening cross-show win cap
    held_back_bd_cap: list[SlateItem] = []
    if policy.bd_slot_cap_strategy == "strict_top_tier":
        bd_groups: dict[tuple[date, str], list[SlateItem]] = defaultdict(list)
        for item in candidates + [
            it
            for it in entered_today
            if it.entry_status in (EntryStatus.entered, EntryStatus.won, EntryStatus.claimed)
        ]:
            if (
                item.opportunity.platform == Platform.broadway_direct
                and item.opportunity.channel == ChannelType.digital_lottery
            ):
                key = (item.opportunity.curtain_at.astimezone(ET).date(), item.opportunity.slot_type)
                bd_groups[key].append(item)

        demoted_ids: set[str] = set()
        for (_perf_date, slot_type), group in bd_groups.items():
            if len(group) <= 1:
                continue
            # If any BD show in this slot is already won/claimed, hold back all un-entered candidates
            won_in_slot = [
                it for it in group if it.entry_status in (EntryStatus.won, EntryStatus.claimed)
            ]
            if won_in_slot:
                winner_names = ", ".join(it.opportunity.show_title for it in won_in_slot)
                for it in group:
                    if it.entry_status == EntryStatus.pending:
                        demoted_ids.add(it.opportunity.id)
                        it.recommendation = "held_back_bd_cap"
                        it.warnings.append(
                            f"Held back: Broadway Direct allows at most 1 {slot_type} win/day "
                            f"(already won/claimed {winner_names})."
                        )
                        held_back_bd_cap.append(it)
                continue

            top_weight = max(TIER_WEIGHTS[it.tier] for it in group)
            top_shows = [
                it.opportunity.show_title
                for it in group
                if TIER_WEIGHTS[it.tier] == top_weight
            ]
            for it in group:
                if it.entry_status == EntryStatus.pending and TIER_WEIGHTS[it.tier] < top_weight:
                    demoted_ids.add(it.opportunity.id)
                    it.recommendation = "held_back_bd_cap"
                    it.warnings.append(
                        f"Held back: Broadway Direct allows at most 1 {slot_type} win/day; "
                        f"entering could block higher-priority {', '.join(top_shows)}."
                    )
                    held_back_bd_cap.append(it)
        candidates = [it for it in candidates if it.opportunity.id not in demoted_ids]

    open_now = [it for it in candidates if it.recommendation == "enter_now"]
    rush_today = [it for it in candidates if it.recommendation == "rush_reminder"]
    upcoming_next_24h = [it for it in candidates if it.recommendation == "upcoming_today"]

    open_now.sort(
        key=lambda it: (
            not it.closes_within_60m,
            -it.utility_score,
            it.opportunity.window_close_at,
        )
    )
    held_back_bd_cap.sort(key=lambda it: (-it.utility_score, it.opportunity.curtain_at))
    rush_today.sort(key=lambda it: (it.opportunity.window_open_at, -it.utility_score))
    upcoming_next_24h.sort(key=lambda it: (it.opportunity.window_open_at, -it.utility_score))

    return DailySlate(
        generated_at=now_utc,
        open_now=open_now,
        held_back_bd_cap=held_back_bd_cap,
        rush_today=rush_today,
        upcoming_next_24h=upcoming_next_24h,
        entered_today=entered_today,
        active_alerts=active_alerts or [],
    )
