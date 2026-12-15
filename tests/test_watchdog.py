"""Tests for 60-minute email watchdog, ntfy alert latency, and zero-nag scheduler."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from curtaincall.config import Settings
from curtaincall.db import Database
from curtaincall.models import (
    ET,
    AlertEventType,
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
from curtaincall.notifications.dispatcher import NotificationDispatcher
from curtaincall.watchdog.classifier import classify_email
from curtaincall.web.app import create_app
from curtaincall.worker.scheduler import (
    run_batched_morning_action,
    run_bd_check_status_nudge,
)


def test_classifier_all_five_platforms_and_links() -> None:
    rec = datetime(2026, 12, 14, 15, 2, tzinfo=ET)
    shows = [
        Show(slug="wicked", title="Wicked"),
        Show(slug="hadestown", title="Hadestown"),
        Show(slug="the-outsiders", title="The Outsiders"),
        Show(slug="harry-potter-and-the-cursed-child", title="Harry Potter and the Cursed Child"),
        Show(slug="hamilton", title="Hamilton"),
    ]

    # 1. Broadway Direct VERIFY_EMAIL
    a_verify = classify_email(
        sender="lottery@broadwaydirect.com",
        subject="Verify your email for WICKED (NY)",
        body_text="Please click to verify your email and confirm your entry: https://lottery.broadwaydirect.com/verify/abc123",
        received_at=rec,
        message_id="<bd-v1>",
        known_shows=shows,
    )
    assert a_verify.event_type == AlertEventType.verify_email
    assert a_verify.show_slug == "wicked"
    assert a_verify.claim_url == "https://lottery.broadwaydirect.com/verify/abc123"
    assert a_verify.expires_at == ensure_utc(rec + timedelta(minutes=60))

    # 2. Broadway Direct WIN (ignores unsubscribe link, picks purchase link)
    a_bd_win = classify_email(
        sender="lottery@broadwaydirect.com",
        subject="Congratulations! Broadway Direct Lottery - WICKED (NY)",
        body_html=(
            '<a href="https://lottery.broadwaydirect.com/unsubscribe/xyz">Unsubscribe</a>'
            '<a href="https://lottery.broadwaydirect.com/purchase/win999">Claim Your Tickets</a>'
        ),
        body_text="Congratulations! You have won lottery tickets for Wicked. You have within 60 minutes to purchase.",
        received_at=rec,
        message_id="<bd-win1>",
        known_shows=shows,
    )
    assert a_bd_win.event_type == AlertEventType.win
    assert a_bd_win.claim_url == "https://lottery.broadwaydirect.com/purchase/win999"
    assert a_bd_win.expires_at == ensure_utc(rec + timedelta(minutes=60))

    # 3. Lucky Seat WAITLIST & WIN
    a_ls_wait = classify_email(
        sender="help@luckyseat.com",
        subject="Hadestown Lottery Standby Update",
        body_text="You are on the waitlist for Hadestown. Check https://www.luckyseat.com/dash/results",
        received_at=rec,
        message_id="<ls-w1>",
        known_shows=shows,
    )
    assert a_ls_wait.event_type == AlertEventType.waitlist
    assert a_ls_wait.show_slug == "hadestown"

    # 4. Telecharge WIN (5-hour default window)
    a_tc_win = classify_email(
        sender="noreply@socialtoaster.com",
        subject="You've Won Telecharge Lottery Tickets to The Outsiders!",
        body_text="Claim your seats at https://my.socialtoaster.com/st/claim/outsiders123",
        received_at=rec,
        message_id="<tc-win1>",
        known_shows=shows,
    )
    assert a_tc_win.event_type == AlertEventType.win
    assert a_tc_win.platform == Platform.telecharge
    assert a_tc_win.expires_at == ensure_utc(rec + timedelta(minutes=300))

    # 5. Hamilton WIN (120-min window) & TodayTix WIN
    a_ham_win = classify_email(
        sender="lottery@hamiltonmusical.com",
        subject="Congratulations! Hamilton Lottery Winner",
        body_text="Purchase your lottery tickets at https://hamiltonmusical.com/claim/ham1",
        received_at=rec,
        message_id="<ham-win1>",
        known_shows=shows,
    )
    assert a_ham_win.event_type == AlertEventType.win
    assert a_ham_win.expires_at == ensure_utc(rec + timedelta(minutes=120))

    a_tt_win = classify_email(
        sender="no-reply@todaytix.com",
        subject="Congratulations! You won Harry Potter and the Cursed Child",
        body_text="Claim your tickets by 4:30 PM ET at https://www.todaytix.com/claim/hp1",
        received_at=rec,
        message_id="<tt-win1>",
        known_shows=shows,
    )
    assert a_tt_win.event_type == AlertEventType.win
    assert a_tt_win.expires_at == ensure_utc(datetime(2026, 12, 14, 16, 30, tzinfo=ET))

    # 6. Loss & promo spam
    a_loss = classify_email(
        sender="lottery@broadwaydirect.com",
        subject="Broadway Direct Lottery Results",
        body_text="Unfortunately, you were not selected as a winner for Wicked today.",
        received_at=rec,
        message_id="<bd-loss1>",
        known_shows=shows,
    )
    assert a_loss.event_type == AlertEventType.loss

    a_spam = classify_email(
        sender="deals@randomtravel.com",
        subject="Congratulations! You won a cruise",
        body_text="Click here",
        received_at=rec,
        message_id="<spam1>",
        known_shows=shows,
    )
    assert a_spam.event_type == AlertEventType.ignore


def test_webhook_to_ntfy_urgent_dispatch_and_idempotency(tmp_path: Path) -> None:
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, json={"id": "ntfy-1"})

    settings = Settings(
        db_path=tmp_path / "wd.db",
        app_secret_token="app-secret",
        webhook_secret="hook-secret",
        ntfy_topic="cc-test-topic",
        enable_scheduler=False,
    )
    db = Database(settings.db_path)
    db.upsert_show(Show(slug="wicked", title="Wicked"))
    dispatcher = NotificationDispatcher(
        settings, db, transport=httpx.MockTransport(handler)
    )
    app = create_app(settings=settings, db=db, dispatcher=dispatcher)
    client = TestClient(app)

    payload = {
        "sender": "lottery@broadwaydirect.com",
        "subject": "Congratulations! You've won Wicked tickets",
        "body_text": "Claim at https://lottery.broadwaydirect.com/claim/abc within 60 minutes.",
        "message_id": "<unique-win-msg-1>",
    }

    # Unauthorized secret rejected
    r_bad = client.post(
        "/api/v1/webhooks/email",
        headers={"X-Webhook-Secret": "wrong"},
        json=payload,
    )
    assert r_bad.status_code == 401

    # Valid webhook dispatches urgent ntfy push in <1s
    r1 = client.post(
        "/api/v1/webhooks/email",
        headers={"X-Webhook-Secret": "hook-secret"},
        json=payload,
    )
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["event_type"] == "WIN"
    assert body1["inserted"] is True
    assert body1["dispatched"] is True
    assert body1["latency_ms"] < 1000.0
    assert len(captured_requests) == 1
    assert captured_requests[0].headers["Priority"] == "urgent"
    assert "Claim Tickets" in captured_requests[0].headers["Actions"]

    # Duplicate Message-ID is idempotent (no duplicate push)
    r2 = client.post(
        "/api/v1/webhooks/email",
        headers={"X-Webhook-Secret": "hook-secret"},
        json=payload,
    )
    assert r2.status_code == 200
    assert r2.json()["inserted"] is False
    assert r2.json()["dispatched"] is False
    assert len(captured_requests) == 1


@pytest.mark.asyncio
async def test_zero_nag_scheduler_morning_batch_and_bd_nudge(tmp_path: Path) -> None:
    sent_titles: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_titles.append(request.headers.get("Title", ""))
        return httpx.Response(200, json={"id": "ok"})

    settings = Settings(
        db_path=tmp_path / "sched.db",
        ntfy_topic="cc-sched-topic",
        enable_scheduler=False,
    )
    db = Database(settings.db_path)
    dispatcher = NotificationDispatcher(
        settings, db, transport=httpx.MockTransport(handler)
    )

    now_0905 = datetime(2026, 12, 14, 9, 5, tzinfo=ET)
    now_1000 = datetime(2026, 12, 14, 10, 0, tzinfo=ET)
    tue_eve = datetime(2026, 12, 15, 19, 0, tzinfo=ET)

    # 1. Empty wishlist -> silent
    assert await run_batched_morning_action(db, dispatcher, now_et=now_0905, lucky_seat_early_pass=True) is False
    assert await run_batched_morning_action(db, dispatcher, now_et=now_1000, lucky_seat_early_pass=False) is False
    assert sent_titles == []

    # 2. Add Lucky Seat show closing today at 09:30 + BD show open 09:00-15:00
    db.upsert_show(Show(slug="hadestown", title="Hadestown"))
    db.upsert_show(Show(slug="wicked", title="Wicked"))
    db.upsert_show_preference(ShowPreference(show_slug="hadestown", tier=ShowTier.must_see))
    db.upsert_show_preference(ShowPreference(show_slug="wicked", tier=ShowTier.high))
    db.save_policy(SchedulePolicy())

    ls_opp = Opportunity(
        id=Opportunity.make_id("hadestown", Platform.lucky_seat, ChannelType.digital_lottery, tue_eve),
        show_slug="hadestown",
        show_title="Hadestown",
        platform=Platform.lucky_seat,
        channel=ChannelType.digital_lottery,
        curtain_at=ensure_utc(tue_eve),
        slot_type="evening",
        window_open_at=ensure_utc(datetime(2026, 12, 8, 10, 0, tzinfo=ET)),
        window_close_at=ensure_utc(datetime(2026, 12, 14, 9, 30, tzinfo=ET)),
        price_min_usd=49.0,
        price_max_usd=49.0,
        price_display="$49",
        entry_url="https://www.luckyseat.com/shows/hadestown-newyork",
    )
    bd_opp = Opportunity(
        id=Opportunity.make_id("wicked", Platform.broadway_direct, ChannelType.digital_lottery, tue_eve),
        show_slug="wicked",
        show_title="Wicked",
        platform=Platform.broadway_direct,
        channel=ChannelType.digital_lottery,
        curtain_at=ensure_utc(tue_eve),
        slot_type="evening",
        window_open_at=ensure_utc(datetime(2026, 12, 14, 9, 0, tzinfo=ET)),
        window_close_at=ensure_utc(datetime(2026, 12, 14, 15, 0, tzinfo=ET)),
        price_min_usd=55.0,
        price_max_usd=55.0,
        price_display="$55",
        entry_url="https://lottery.broadwaydirect.com/show/wicked/",
    )
    db.upsert_opportunities([ls_opp, bd_opp])

    # 09:05 fires because Lucky Seat closes at 09:30; 10:00 does NOT double-ping!
    assert await run_batched_morning_action(db, dispatcher, now_et=now_0905, lucky_seat_early_pass=True) is True
    assert await run_batched_morning_action(db, dispatcher, now_et=now_1000, lucky_seat_early_pass=False) is False
    assert len(sent_titles) == 1

    # 3. BD check-status nudge at 15:05: silent if user didn't mark entered; fires once if entered
    now_1505 = datetime(2026, 12, 14, 15, 5, tzinfo=ET)
    assert await run_bd_check_status_nudge(db, dispatcher, now_et=now_1505) is False

    db.record_entry(
        EntryRecord(
            opportunity_id=bd_opp.id,
            show_slug="wicked",
            platform=Platform.broadway_direct,
            curtain_at=bd_opp.curtain_at,
            status=EntryStatus.entered,
        )
    )
    assert await run_bd_check_status_nudge(db, dispatcher, now_et=now_1505) is True
    # Does not repeat on second run
    assert await run_bd_check_status_nudge(db, dispatcher, now_et=now_1505) is False
    assert "Check Broadway Direct lottery results" in sent_titles[-1]
