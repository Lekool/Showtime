"""End-to-end tests for FastAPI /go action sheet, REST API, and FastMCP Gemini tools."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from curtaincall.config import Settings
from curtaincall.db import Database
from curtaincall.mcp_server import create_mcp_server
from curtaincall.models import (
    ET,
    ChannelType,
    Opportunity,
    Platform,
    Show,
    ensure_utc,
)
from curtaincall.notifications.dispatcher import NotificationDispatcher
from curtaincall.parsers.bwayrush import parse_bwayrush_payload
from curtaincall.parsers.catalog_merger import refresh_catalog
from curtaincall.web.app import create_app

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.asyncio
async def test_mcp_tools_full_conversational_workflow(tmp_path: Path) -> None:
    settings = Settings(db_path=tmp_path / "mcp.db", enable_scheduler=False)
    db = Database(settings.db_path)

    # Seed from captured real bwayrush fixture
    payload = json.loads((FIXTURES / "bwayrush_data.json").read_text())
    now_et = datetime(2026, 12, 14, 10, 0, tzinfo=ET)
    await refresh_catalog(db, catalog=parse_bwayrush_payload(payload, now_et=now_et), now_et=now_et)

    mcp = create_mcp_server(settings=settings, db=db)
    tools = await mcp.list_tools()
    tool_names = {t.name for t in tools}
    assert {
        "set_schedule_preferences",
        "add_blackout_dates",
        "set_show_tier",
        "list_shows",
        "get_todays_action_slate",
        "set_entrant_profile",
        "mark_entry_status",
        "refresh_broadway_catalog",
        "get_ticket_ledger",
    }.issubset(tool_names)

    # 1. Rate Wicked & Hadestown
    r_w = await mcp.call_tool("set_show_tier", {"show_query": "Wicked", "tier": "must_see"})
    assert '"ok": true' in r_w.content[0].text.lower()
    r_h = await mcp.call_tool("set_show_tier", {"show_query": "Hadestown", "tier": "high"})
    assert '"ok": true' in r_h.content[0].text.lower()

    # 2. Set schedule via NL
    r_sched = await mcp.call_tool(
        "set_schedule_preferences",
        {"preference_text": "Tue-Thu evenings, Sat matinees, 2 tickets, max $60"},
    )
    sched_json = json.loads(r_sched.content[0].text)
    assert sched_json["ok"] is True
    assert sched_json["matching_shows_count"] >= 1

    # 3. Add blackout dates
    r_blk = await mcp.call_tool(
        "add_blackout_dates",
        {"start_date": "2026-12-24", "end_date": "2026-12-26", "reason": "Holiday trip"},
    )
    assert len(json.loads(r_blk.content[0].text)["blackout_dates"]) == 1

    # 4. Set entrant profile
    r_prof = await mcp.call_tool(
        "set_entrant_profile",
        {
            "first_name": "Alex",
            "last_name": "Mercer",
            "email": "alex@example.com",
            "zip_code": "10036",
            "birth_date": "1994-05-10",
        },
    )
    assert json.loads(r_prof.content[0].text)["ok"] is True

    # 5. List wishlist shows & get ledger
    r_list = await mcp.call_tool("list_shows", {"filter_mode": "wishlist"})
    assert json.loads(r_list.content[0].text)["count"] == 2

    r_slate = await mcp.call_tool("get_todays_action_slate", {})
    assert "go_url" in json.loads(r_slate.content[0].text)

    r_led = await mcp.call_tool("get_ticket_ledger", {})
    assert json.loads(r_led.content[0].text)["forfeits_count"] == 0


def test_fastapi_auth_go_sheet_and_full_win_lifecycle(tmp_path: Path) -> None:
    settings = Settings(
        db_path=tmp_path / "api.db",
        app_secret_token="top-secret-token",
        webhook_secret="hook-secret-token",
        ntfy_topic="cc-api-test",
        enable_scheduler=False,
    )
    db = Database(settings.db_path)
    dispatcher = NotificationDispatcher(
        settings,
        db,
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
    )

    now_utc = datetime.now(ET)
    db.upsert_show(Show(slug="wicked", title="Wicked", theater="Gershwin Theatre"))
    opp = Opportunity(
        id=Opportunity.make_id(
            "wicked",
            Platform.broadway_direct,
            ChannelType.digital_lottery,
            now_utc + timedelta(days=1),
        ),
        show_slug="wicked",
        show_title="Wicked",
        theater="Gershwin Theatre",
        platform=Platform.broadway_direct,
        channel=ChannelType.digital_lottery,
        curtain_at=ensure_utc(now_utc + timedelta(days=1)),
        slot_type="evening",
        window_open_at=ensure_utc(now_utc - timedelta(hours=1)),
        window_close_at=ensure_utc(now_utc + timedelta(hours=2)),
        price_min_usd=55.0,
        price_max_usd=55.0,
        price_display="$55",
        entry_url="https://lottery.broadwaydirect.com/show/wicked/",
    )
    db.upsert_opportunities([opp])

    app = create_app(settings=settings, db=db, dispatcher=dispatcher)
    client = TestClient(app)

    # Health unauthenticated
    assert client.get("/api/v1/health").status_code == 200

    # Protected API rejects unauthenticated
    assert client.get("/api/v1/slate/today").status_code == 401

    auth = {"Authorization": "Bearer top-secret-token"}

    # Rate Wicked & set schedule covering every day
    assert client.put(
        "/api/v1/preferences/shows/wicked",
        headers=auth,
        json={"tier": "must_see"},
    ).status_code == 200
    assert client.put(
        "/api/v1/preferences/schedule",
        headers=auth,
        json={"preference_text": "every day, 2 tickets, max $60"},
    ).status_code == 200

    # Slate shows Wicked open now
    slate_resp = client.get("/api/v1/slate/today", headers=auth)
    assert slate_resp.status_code == 200
    assert len(slate_resp.json()["open_now"]) == 1

    # /go?token=... sets HttpOnly cookie and strips token via redirect
    go_auth = client.get("/go?token=top-secret-token", follow_redirects=False)
    assert go_auth.status_code == 303
    assert "cc_session" in go_auth.cookies
    go_page = client.get("/go")
    assert go_page.status_code == 200
    assert "Wicked" in go_page.text

    # Mark entry
    ent_resp = client.post(
        "/api/v1/entries",
        headers=auth,
        json={"opportunity_id": opp.id, "status": "entered"},
    )
    assert ent_resp.status_code == 200

    # Win webhook arrives
    win_resp = client.post(
        "/api/v1/webhooks/email",
        headers={"X-Webhook-Secret": "hook-secret-token"},
        json={
            "sender": "lottery@broadwaydirect.com",
            "subject": "Congratulations! You've won Wicked tickets",
            "body_text": "Claim at https://lottery.broadwaydirect.com/claim/w1 within 60 minutes.",
            "message_id": "<api-win-1>",
        },
    )
    assert win_resp.status_code == 200
    alert_id = win_resp.json()["alert_id"]

    # /go now displays urgent win banner
    go_win = client.get("/go")
    assert "YOU WON" in go_win.text
    assert "Claim Tickets Now" in go_win.text

    # Ack as claimed
    ack_resp = client.post(
        f"/api/v1/alerts/{alert_id}/ack",
        headers=auth,
        json={"status": "claimed"},
    )
    assert ack_resp.status_code == 200
    assert ack_resp.json()["alert"]["status"] == "claimed"

    # Ledger reflects 1 win, 1 claimed, 0 forfeits, positive retail savings
    ledger = client.get("/api/v1/ledger", headers=auth).json()
    assert ledger["claimed_count"] == 1
    assert ledger["forfeits_count"] == 0
    assert ledger["estimated_savings_usd"] > 0
    assert ledger["median_claim_latency_seconds"] is not None
