"""Tests for bwayrush, Broadway Direct, Lucky Seat parsers and window synthesis."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from curtaincall.db import Database
from curtaincall.models import ET, ChannelType, Platform, Show
from curtaincall.parsers.base import parse_price_range
from curtaincall.parsers.broadway_direct import (
    enrich_broadway_direct_show,
    parse_broadway_direct_index,
    parse_broadway_direct_show,
)
from curtaincall.parsers.bwayrush import (
    RawDiscountOffer,
    parse_bwayrush_payload,
)
from curtaincall.parsers.catalog_merger import refresh_catalog, synthesize_window
from curtaincall.parsers.lucky_seat import enrich_lucky_seat_show, parse_lucky_seat_show

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_price_range_variants() -> None:
    assert parse_price_range("$55/65") == (55.0, 65.0)
    assert parse_price_range("$49") == (49.0, 49.0)
    assert parse_price_range("$20.64") == (20.64, 20.64)
    assert parse_price_range("$35 +fee") == (35.0, 35.0)
    assert parse_price_range("$0") == (0.0, 0.0)
    assert parse_price_range("50% off") == (None, None)
    assert parse_price_range("?") == (None, None)
    assert parse_price_range(None) == (None, None)


def test_bwayrush_real_fixture_parsing() -> None:
    payload = json.loads((FIXTURES / "bwayrush_data.json").read_text())
    now_et = datetime(2026, 12, 14, 9, 0, tzinfo=ET)
    catalog = parse_bwayrush_payload(payload, now_et=now_et)

    assert len(catalog.shows) >= 50
    lotto_shows = [r for r in catalog.shows if r.show.has_lottery]
    rush_shows = [r for r in catalog.shows if r.show.has_digital_rush]
    assert len(lotto_shows) >= 30
    assert len(rush_shows) >= 10
    assert len(catalog.announcements) >= 1

    by_slug = {r.show.slug: r for r in catalog.shows}

    # Wicked $55/65 range
    wicked = by_slug["wicked"]
    assert wicked.show.theater == "Gershwin Theatre"
    assert wicked.offers[0].platform == Platform.broadway_direct
    assert wicked.offers[0].price_min == 55.0
    assert wicked.offers[0].price_max == 65.0

    # & Juliet closing date
    juliet = by_slug["and-juliet"]
    assert juliet.show.closing_date is not None
    assert juliet.show.closing_date.isoformat() == "2027-01-03"

    # Expired flash promos are automatically skipped
    warriors = by_slug["warriors"]
    assert not any(o.special_name == "SELECT79" for o in warriors.offers)

    oh_mary = by_slug["oh-mary"]
    assert all(o.price_min != 5.0 for o in oh_mary.offers)
    assert any(o.platform == Platform.telecharge and o.price_min == 47.0 for o in oh_mary.offers)

    # All 5 platforms represented across catalog
    platforms = {o.platform for r in catalog.shows for o in r.offers}
    assert {
        Platform.broadway_direct,
        Platform.telecharge,
        Platform.lucky_seat,
        Platform.todaytix,
        Platform.hamilton,
    }.issubset(platforms)


def test_broadway_direct_and_lucky_seat_html_fixtures() -> None:
    idx_html = (FIXTURES / "broadway_direct_index.html").read_text()
    idx = parse_broadway_direct_index(idx_html)
    assert len(idx) == 4
    assert any("wicked" in s.show_url for s in idx)

    now_et = datetime(2026, 12, 14, 10, 0, tzinfo=ET)
    wicked_html = (FIXTURES / "broadway_direct_wicked.html").read_text()
    rows = parse_broadway_direct_show(
        wicked_html,
        show_url="https://lottery.broadwaydirect.com/show/wicked/",
        now_et=now_et,
    )
    assert len(rows) == 3
    assert rows[0].is_active is True
    assert rows[0].price_min == 55.0
    assert rows[0].window_close_at == datetime(2026, 12, 14, 15, 0, tzinfo=ET)
    assert rows[1].is_active is False
    assert rows[1].window_open_at == datetime(2026, 12, 15, 9, 0, tzinfo=ET)

    ls_html = (FIXTURES / "lucky_seat_hadestown.html").read_text()
    ls = parse_lucky_seat_show(ls_html)
    assert ls.title == "Hadestown"
    assert ls.price_min == 49.0
    assert ls.ticket_limit == 2
    assert ls.entries_close_at == datetime(2026, 12, 15, 9, 30, tzinfo=ET)


@pytest.mark.asyncio
async def test_enrichers_graceful_403_fallback() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(403, text="Blocked"))
    async with httpx.AsyncClient(transport=transport) as client:
        bd_res = await enrich_broadway_direct_show(
            "https://lottery.broadwaydirect.com/show/wicked/", client=client
        )
        ls_res = await enrich_lucky_seat_show(
            "https://www.luckyseat.com/shows/hadestown-newyork", client=client
        )
    assert bd_res.ok is False
    assert bd_res.reason == "http_403_skipped"
    assert ls_res.ok is False
    assert ls_res.reason == "http_403_skipped"


def test_platform_window_synthesis_rules() -> None:
    now_et = datetime(2026, 12, 14, 10, 0, tzinfo=ET)

    # Lucky Seat Saturday night closes Friday 9:30 AM ET
    ls_show = Show(slug="hadestown", title="Hadestown")
    ls_offer = RawDiscountOffer(
        kind="lotto",
        channel=ChannelType.digital_lottery,
        platform=Platform.lucky_seat,
        price_display="$49",
        price_min=49.0,
        price_max=49.0,
        entry_url="https://www.luckyseat.com/shows/hadestown-newyork",
    )
    sat_curtain = datetime(2026, 12, 19, 19, 30, tzinfo=ET)
    _, close_ls, _, claim_ls, _ = synthesize_window(ls_show, sat_curtain, ls_offer, now_et)
    assert close_ls == datetime(2026, 12, 18, 9, 30, tzinfo=ET)
    assert claim_ls == 60

    # Hamilton performance during week of Dec 14-20 closed prior Thursday Dec 10 at 12:00 ET
    ham_show = Show(slug="hamilton", title="Hamilton")
    ham_offer = RawDiscountOffer(
        kind="lotto",
        channel=ChannelType.mobile_lottery,
        platform=Platform.hamilton,
        price_display="$10",
        price_min=10.0,
        price_max=10.0,
        entry_url="https://hamiltonmusical.com/new-york/tickets/#lottery",
    )
    next_week_curtain = datetime(2026, 12, 23, 19, 0, tzinfo=ET)  # Wed Dec 23 (Mon=Dec 21)
    open_h, close_h, _, claim_h, _ = synthesize_window(
        ham_show, next_week_curtain, ham_offer, now_et
    )
    assert open_h == datetime(2026, 12, 11, 10, 0, tzinfo=ET)
    assert close_h == datetime(2026, 12, 17, 12, 0, tzinfo=ET)
    assert claim_h == 120

    # Stranger Things BD early 7am-2pm window
    st_show = Show(slug="stranger-things-the-first-shadow", title="Stranger Things")
    bd_offer = RawDiscountOffer(
        kind="lotto",
        channel=ChannelType.digital_lottery,
        platform=Platform.broadway_direct,
        price_display="$40",
        price_min=40.0,
        price_max=40.0,
        entry_url="https://lottery.broadwaydirect.com/show/st-nyc/",
    )
    open_st, close_st, _, _, _ = synthesize_window(
        st_show, datetime(2026, 12, 15, 19, 0, tzinfo=ET), bd_offer, now_et
    )
    assert open_st == datetime(2026, 12, 14, 7, 0, tzinfo=ET)
    assert close_st == datetime(2026, 12, 14, 14, 0, tzinfo=ET)


@pytest.mark.asyncio
async def test_refresh_catalog_discovery_diff_idempotent(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    payload = json.loads((FIXTURES / "bwayrush_data.json").read_text())
    now_et = datetime(2026, 12, 14, 9, 0, tzinfo=ET)
    cat = parse_bwayrush_payload(payload, now_et=now_et)

    diff1 = await refresh_catalog(db, catalog=cat, now_et=now_et)
    assert diff1.total_shows >= 50
    assert diff1.total_opportunities > 100
    assert len(diff1.new_shows) >= 30
    assert len(diff1.new_closing_soon) >= 1

    # Second run with identical catalog yields 0 new_shows / 0 new_announcements
    diff2 = await refresh_catalog(db, catalog=cat, now_et=now_et)
    assert diff2.new_shows == []
    assert diff2.new_announcements == []
