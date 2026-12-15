"""Deterministic natural-language & rule-based Broadway schedule compiler."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Literal

from curtaincall.models import (
    ET,
    ChannelType,
    DateRange,
    DaySlotRule,
    SchedulePolicy,
)

DAY_ALIASES: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "mondays": 0,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "tuesdays": 1,
    "wed": 2,
    "weds": 2,
    "wednesday": 2,
    "wednesdays": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "thursdays": 3,
    "fri": 4,
    "friday": 4,
    "fridays": 4,
    "sat": 5,
    "saturday": 5,
    "saturdays": 5,
    "sun": 6,
    "sunday": 6,
    "sundays": 6,
}

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}


def _split_clauses(text: str) -> list[str]:
    """Split input on commas/semicolons and clause-level 'and' without breaking 'Tue and Thu'."""
    raw_parts = [p.strip() for p in re.split(r"[,;\n]+", text) if p.strip()]
    clauses: list[str] = []
    clause_boundary_words = re.compile(
        r"\b(matinee|matinees|evening|evenings|night|nights|skip|blackout|exclude|no|"
        r"max|under|up to|ticket|tickets|tix|solo|include|rush|lotter|flash|special|closing)\b",
        re.IGNORECASE,
    )
    for part in raw_parts:
        subparts = re.split(r"\s+\band\b\s+", part, flags=re.IGNORECASE)
        if len(subparts) == 1:
            clauses.append(part)
            continue
        buf = subparts[0]
        for nxt in subparts[1:]:
            if clause_boundary_words.search(buf) and (
                clause_boundary_words.search(nxt) or _extract_days_from_clause(nxt)
            ):
                clauses.append(buf.strip())
                buf = nxt
            else:
                buf = f"{buf} and {nxt}"
        if buf.strip():
            clauses.append(buf.strip())
    return clauses


def _expand_day_range(start_idx: int, end_idx: int) -> list[int]:
    if start_idx <= end_idx:
        return list(range(start_idx, end_idx + 1))
    days = []
    idx = start_idx
    while True:
        days.append(idx)
        if idx == end_idx:
            break
        idx = (idx + 1) % 7
    return days


def _extract_days_from_clause(clause: str) -> list[int]:
    low = clause.lower()
    days: list[int] = []

    if re.search(r"\b(weekdays?)\b", low):
        days.extend([0, 1, 2, 3, 4])
    if re.search(r"\b(weekends?)\b", low):
        days.extend([5, 6])
    if re.search(r"\b(any day|every day|everyday|daily|all days)\b", low):
        days.extend([0, 1, 2, 3, 4, 5, 6])

    day_pattern = "|".join(sorted(DAY_ALIASES.keys(), key=len, reverse=True))
    # Day ranges like Tue-Thu, Tue through Thu, Sat/Sun
    range_re = re.compile(
        rf"\b({day_pattern})\b\s*(?:-|–|—|\bto\b|\bthrough\b|\bthru\b)\s*\b({day_pattern})\b",
        re.IGNORECASE,
    )
    consumed_spans: list[tuple[int, int]] = []
    for m in range_re.finditer(low):
        d1 = DAY_ALIASES[m.group(1).lower()]
        d2 = DAY_ALIASES[m.group(2).lower()]
        days.extend(_expand_day_range(d1, d2))
        consumed_spans.append(m.span())

    single_re = re.compile(rf"\b({day_pattern})\b", re.IGNORECASE)
    for m in single_re.finditer(low):
        if any(s <= m.start() and m.end() <= e for s, e in consumed_spans):
            continue
        days.append(DAY_ALIASES[m.group(1).lower()])

    # Deduplicate preserving order
    return list(dict.fromkeys(days))


def _parse_time_str(hour_s: str, min_s: str | None, ampm_s: str | None) -> str:
    h = int(hour_s)
    m = int(min_s) if min_s else 0
    if ampm_s:
        ap = ampm_s.lower()
        if ap == "pm" and h != 12:
            h += 12
        elif ap == "am" and h == 12:
            h = 0
    elif h < 11:
        # Theatre shorthand: "after 7" means 19:00
        h += 12
    return f"{h:02d}:{m:02d}"


def _extract_time_bounds(clause: str) -> tuple[str | None, str | None]:
    earliest: str | None = None
    latest: str | None = None

    m_after = re.search(
        r"(?:after|>=|from|starting)\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
        clause,
        re.IGNORECASE,
    ) or re.search(
        r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(?:or later|\+)",
        clause,
        re.IGNORECASE,
    )
    if m_after:
        earliest = _parse_time_str(m_after.group(1), m_after.group(2), m_after.group(3))

    m_before = re.search(
        r"(?:before|<=|until|by|earlier than)\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
        clause,
        re.IGNORECASE,
    )
    if m_before:
        latest = _parse_time_str(m_before.group(1), m_before.group(2), m_before.group(3))

    return (earliest, latest)


def _resolve_month_day(month: int, day: int, ref_date: date) -> date:
    candidate = date(ref_date.year, month, day)
    if candidate < ref_date - timedelta(days=60):
        candidate = date(ref_date.year + 1, month, day)
    return candidate


def _extract_date_ranges(clause: str, ref_date: date) -> list[DateRange]:
    ranges: list[DateRange] = []
    month_pat = "|".join(sorted(MONTH_MAP.keys(), key=len, reverse=True))

    # 1. ISO range: 2026-12-24 to 2026-12-26
    for m in re.finditer(
        r"(\d{4}-\d{2}-\d{2})\s*(?:-|–|\bto\b|\bthru\b|\bthrough\b)\s*(\d{4}-\d{2}-\d{2})",
        clause,
        re.IGNORECASE,
    ):
        d1 = date.fromisoformat(m.group(1))
        d2 = date.fromisoformat(m.group(2))
        if d2 < d1:
            d1, d2 = d2, d1
        ranges.append(DateRange(start=d1, end=d2))
    if ranges:
        return ranges

    # 2. Month Day - [Month] Day (e.g. Dec 24-26 or Dec 30 - Jan 2)
    m_named = re.search(
        rf"\b({month_pat})\.?\s+(\d{{1,2}})(?:,\s*(\d{{4}}))?\s*(?:-|–|\bto\b|\bthru\b|\bthrough\b)\s*(?:({month_pat})\.?\s+)?(\d{{1,2}})(?:,\s*(\d{{4}}))?",
        clause,
        re.IGNORECASE,
    )
    if m_named:
        m1 = MONTH_MAP[m_named.group(1).lower()]
        d1_num = int(m_named.group(2))
        y1 = int(m_named.group(3)) if m_named.group(3) else None
        m2 = MONTH_MAP[m_named.group(4).lower()] if m_named.group(4) else m1
        d2_num = int(m_named.group(5))
        y2 = int(m_named.group(6)) if m_named.group(6) else None
        start_d = date(y1, m1, d1_num) if y1 else _resolve_month_day(m1, d1_num, ref_date)
        end_d = date(y2, m2, d2_num) if y2 else _resolve_month_day(m2, d2_num, start_d)
        if end_d < start_d:
            end_d = date(start_d.year + 1, m2, d2_num)
        ranges.append(DateRange(start=start_d, end=end_d))
        return ranges

    # 3. Numeric M/D[-M/D] (e.g. 12/24-12/26 or 12/31)
    m_slash_range = re.search(
        r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\s*(?:-|–|\bto\b)\s*(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b",
        clause,
        re.IGNORECASE,
    )
    if m_slash_range:
        m1, d1_num = int(m_slash_range.group(1)), int(m_slash_range.group(2))
        m2, d2_num = int(m_slash_range.group(4)), int(m_slash_range.group(5))
        start_d = _resolve_month_day(m1, d1_num, ref_date)
        end_d = _resolve_month_day(m2, d2_num, start_d)
        if end_d < start_d:
            end_d = date(start_d.year + 1, m2, d2_num)
        ranges.append(DateRange(start=start_d, end=end_d))
        return ranges

    # 4. Single named or slash date or ISO date
    for m in re.finditer(r"\b(\d{4}-\d{2}-\d{2})\b", clause):
        d = date.fromisoformat(m.group(1))
        ranges.append(DateRange(start=d, end=d))
    if ranges:
        return ranges

    for m in re.finditer(rf"\b({month_pat})\.?\s+(\d{{1,2}})(?:,\s*(\d{{4}}))?\b", clause, re.IGNORECASE):
        m_num = MONTH_MAP[m.group(1).lower()]
        d_num = int(m.group(2))
        d = date(int(m.group(3)), m_num, d_num) if m.group(3) else _resolve_month_day(m_num, d_num, ref_date)
        ranges.append(DateRange(start=d, end=d))
    if ranges:
        return ranges

    for m in re.finditer(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", clause):
        d = _resolve_month_day(int(m.group(1)), int(m.group(2)), ref_date)
        ranges.append(DateRange(start=d, end=d))

    return ranges


def parse_schedule_text(
    text: str,
    *,
    reference_date: date | None = None,
) -> tuple[SchedulePolicy, list[str], list[str]]:
    """Compile natural-language schedule preferences into a deterministic SchedulePolicy."""
    ref_date = reference_date or datetime.now(ET).date()
    clauses = _split_clauses(text)
    warnings: list[str] = []

    day_slot_rules: list[DaySlotRule] = []
    excluded_days: list[int] = []
    blackout_dates: list[DateRange] = []
    default_tickets = 2
    max_price_usd = 65.0
    channels: list[ChannelType] = [
        ChannelType.digital_lottery,
        ChannelType.mobile_lottery,
        ChannelType.digital_rush,
        ChannelType.mobile_rush,
        ChannelType.special_draw,
    ]
    closing_soon_days = 30
    bd_strategy: Literal["strict_top_tier", "enter_all_warn"] = "strict_top_tier"
    include_unrated = False
    global_no_matinees = False
    global_no_evenings = False

    for clause in clauses:
        low = clause.lower().strip()
        if not low:
            continue

        # Ticket count
        if re.search(r"\b(1\s*(?:ticket|tix)|solo|just me|for one|single ticket)\b", low):
            default_tickets = 1
            continue
        m_tix = re.search(r"\b(\d)\s*(?:tickets?|tix)\b|\bfor\s+two\b|\bpair\b", low)
        if m_tix:
            if m_tix.group(1):
                val = int(m_tix.group(1))
                default_tickets = max(1, min(4, val))
            else:
                default_tickets = 2
            continue

        # Price cap
        m_price = re.search(
            r"(?:max(?:imum)?|under|below|up to|<=|budget)\s*\$?\s*(\d+(?:\.\d{1,2})?)",
            low,
        ) or re.search(r"\$\s*(\d+(?:\.\d{1,2})?)\s*(?:max|or less|cap)", low)
        if m_price:
            max_price_usd = float(m_price.group(1))
            continue

        # Channel toggles
        if re.search(r"\b(lotteries?\s+only|no\s+(?:digital\s+)?rush|skip\s+rush)\b", low):
            channels = [
                c
                for c in channels
                if c not in (ChannelType.digital_rush, ChannelType.mobile_rush)
            ]
            continue
        if re.search(r"\b(no\s+(?:flash|special)|skip\s+(?:flash|special))\b", low):
            channels = [c for c in channels if c != ChannelType.special_draw]
            continue
        if re.search(r"\b(?:include|with|enable)\s+(?:digital\s+|mobile\s+)?rush\b", low):
            for c in (ChannelType.digital_rush, ChannelType.mobile_rush):
                if c not in channels:
                    channels.append(c)
            continue
        if re.search(r"\b(?:include|with|enable)\s+(?:flash|special)\b", low):
            if ChannelType.special_draw not in channels:
                channels.append(ChannelType.special_draw)
            continue

        # Closing soon / unrated / BD cap strategy
        m_close = re.search(r"closing\s+(?:within|in)\s+(\d+)\s+days?", low)
        if m_close:
            closing_soon_days = max(1, min(180, int(m_close.group(1))))
            continue
        if re.search(r"\b(include unrated|all broadway shows)\b", low):
            include_unrated = True
            continue
        if re.search(r"\b(enter all broadway direct|ignore bd cap)\b", low):
            bd_strategy = "enter_all_warn"
            continue

        # Blackout dates (skip/blackout/away/busy/travel/not + date)
        if re.search(r"\b(skip|blackout|off|away|travel|busy|not|except)\b", low):
            found_ranges = _extract_date_ranges(clause, ref_date)
            if found_ranges:
                blackout_dates.extend(found_ranges)
                continue

        # Day or slot exclusions (no Mondays, except Friday, no matinees)
        if re.match(r"^(?:no|not|except|exclude|skip)\b", low):
            neg_days = _extract_days_from_clause(clause)
            has_mat = bool(re.search(r"\bmatinees?\b", low))
            has_eve = bool(re.search(r"\b(evenings?|nights?)\b", low))
            if neg_days and not has_mat and not has_eve:
                for d in neg_days:
                    if d not in excluded_days:
                        excluded_days.append(d)
                continue
            if has_mat and not neg_days:
                global_no_matinees = True
                continue
            if has_eve and not neg_days:
                global_no_evenings = True
                continue

        # Positive day/slot/time rule
        clause_days = _extract_days_from_clause(clause)
        has_mat = bool(re.search(r"\bmatinees?\b", low))
        has_eve = bool(re.search(r"\b(evenings?|nights?)\b", low))
        earliest, latest = _extract_time_bounds(clause)

        slots: list[Literal["matinee", "evening"]] = []
        if has_mat:
            slots.append("matinee")
        if has_eve:
            slots.append("evening")
        if not slots:
            if earliest and int(earliest.split(":")[0]) >= 17:
                slots = ["evening"]
            elif latest and int(latest.split(":")[0]) < 17:
                slots = ["matinee"]
            else:
                slots = ["matinee", "evening"]

        if clause_days or has_mat or has_eve or earliest or latest:
            day_slot_rules.append(
                DaySlotRule(
                    days=clause_days if clause_days else [0, 1, 2, 3, 4, 5, 6],
                    slots=slots,
                    earliest_time=earliest,
                    latest_time=latest,
                )
            )
            continue

        # Fallback: standalone date range without explicit keyword -> treat as warning unless recognized
        warnings.append(f"Ignored unrecognized clause: '{clause}'")

    if not day_slot_rules:
        default_slots: list[Literal["matinee", "evening"]] = ["matinee", "evening"]
        if global_no_matinees:
            default_slots = ["evening"]
        elif global_no_evenings:
            default_slots = ["matinee"]
        day_slot_rules = [DaySlotRule(days=[0, 1, 2, 3, 4, 5, 6], slots=default_slots)]
    elif global_no_matinees or global_no_evenings:
        for rule in day_slot_rules:
            if global_no_matinees and "matinee" in rule.slots:
                rule.slots = [s for s in rule.slots if s != "matinee"]
            if global_no_evenings and "evening" in rule.slots:
                rule.slots = [s for s in rule.slots if s != "evening"]

    policy = SchedulePolicy(
        raw_text=text.strip() or "any day, 2 tickets, max $65",
        day_slot_rules=day_slot_rules,
        excluded_days=excluded_days,
        blackout_dates=blackout_dates,
        default_tickets=default_tickets,
        max_price_usd=max_price_usd,
        channels=channels,
        closing_soon_days=closing_soon_days,
        bd_slot_cap_strategy=bd_strategy,
        include_unrated=include_unrated,
    )

    pills = summarize_policy(policy)
    return (policy, pills, warnings)


def summarize_policy(policy: SchedulePolicy) -> list[str]:
    """Generate human-readable summary pills for a compiled SchedulePolicy."""
    pills: list[str] = []
    for rule in policy.day_slot_rules:
        if sorted(rule.days) == [0, 1, 2, 3, 4, 5, 6]:
            day_str = "Every day"
        elif sorted(rule.days) == [0, 1, 2, 3, 4]:
            day_str = "Weekdays"
        elif sorted(rule.days) == [5, 6]:
            day_str = "Weekends"
        else:
            day_str = "/".join(DAY_NAMES[d] for d in rule.days)
        slot_str = " & ".join(rule.slots)
        time_bits = []
        if rule.earliest_time:
            time_bits.append(f"from {rule.earliest_time} ET")
        if rule.latest_time:
            time_bits.append(f"by {rule.latest_time} ET")
        extra = f" ({', '.join(time_bits)})" if time_bits else ""
        pills.append(f"{day_str}: {slot_str}{extra}")

    if policy.excluded_days:
        pills.append("No " + "/".join(DAY_NAMES[d] for d in policy.excluded_days))
    for br in policy.blackout_dates:
        if br.start == br.end:
            pills.append(f"Skip {br.start.isoformat()}")
        else:
            pills.append(f"Skip {br.start.isoformat()} → {br.end.isoformat()}")
    pills.append(f"{policy.default_tickets} ticket{'s' if policy.default_tickets > 1 else ''}")
    pills.append(f"Max ${policy.max_price_usd:.0f}")
    rush_on = (
        ChannelType.digital_rush in policy.channels
        or ChannelType.mobile_rush in policy.channels
    )
    pills.append("Lotteries + Digital Rush" if rush_on else "Lotteries only")
    return pills
