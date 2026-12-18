"""FastAPI server exposing the ultra-minimal /go action sheet and REST API."""

from __future__ import annotations

import hashlib
import hmac
import time as pytime
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Form, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

from curtaincall.config import Settings
from curtaincall.db import ClaimedTicketConflictProvider, Database
from curtaincall.mcp_server import create_mcp_server
from curtaincall.models import (
    ET,
    AlertEventType,
    AlertStatus,
    DateRange,
    EntrantProfile,
    EntryRecord,
    EntryStatus,
    SchedulePolicy,
    ShowPreference,
    ShowTier,
    ensure_utc,
)
from curtaincall.notifications.dispatcher import NotificationDispatcher
from curtaincall.optimizer.engine import build_daily_slate, matches_schedule
from curtaincall.parsers.catalog_merger import refresh_catalog
from curtaincall.preferences.nl_parser import parse_schedule_text, summarize_policy
from curtaincall.watchdog.classifier import classify_email, sync_alert_to_entries
from curtaincall.web.oauth import register_oauth_routes
from curtaincall.worker.scheduler import build_scheduler

WEB_DIR = Path(__file__).parent
TEMPLATES = Jinja2Templates(directory=str(WEB_DIR / "templates"))
SESSION_COOKIE_NAME = "cc_session"


class EntryActionRequest(BaseModel):
    opportunity_id: str
    status: Literal["entered", "skipped", "claimed", "pending"]
    tickets_requested: int | None = Field(default=None, ge=1, le=4)


class ScheduleParseRequest(BaseModel):
    preference_text: str


class ScheduleSaveRequest(BaseModel):
    preference_text: str | None = None
    policy: SchedulePolicy | None = None


class BlackoutRequest(BaseModel):
    start_date: date
    end_date: date
    reason: str = ""


class ShowPreferenceUpdateRequest(BaseModel):
    tier: ShowTier
    ticket_count: int | None = Field(default=None, ge=1, le=4)
    max_price_usd: float | None = Field(default=None, ge=0.0)
    notes: str | None = None


class AlertAckRequest(BaseModel):
    status: Literal["claimed", "passed"]


class EmailWebhookPayload(BaseModel):
    sender: str
    subject: str = ""
    body_text: str = ""
    body_html: str | None = None
    message_id: str | None = None
    received_at: datetime | None = None


def _session_signature(secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        b"curtaincall-session-v1",
        hashlib.sha256,
    ).hexdigest()


def _is_valid_token(candidate: str | None, secret: str) -> bool:
    if not candidate or not secret:
        return False
    return hmac.compare_digest(candidate, secret)


def _is_authenticated(
    request: Request, settings: Settings, db: Database | None = None
) -> bool:
    auth_hdr = request.headers.get("Authorization", "")
    if auth_hdr.lower().startswith("bearer "):
        token = auth_hdr[7:].strip()
        if _is_valid_token(token, settings.app_secret_token):
            return True
        if db is not None and db.verify_oauth_access_token(token):
            return True
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_val and hmac.compare_digest(cookie_val, _session_signature(settings.app_secret_token)):
        return True
    return False


class _MCPEndpointMiddleware:
    """ASGI middleware securing /mcp and /mcp/ without trailing-slash redirects."""

    def __init__(self, app, *, settings: Settings, db: Database, mcp_http_app) -> None:
        self.app = app
        self.settings = settings
        self.db = db
        self.mcp_http_app = mcp_http_app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or scope.get("path") not in ("/mcp", "/mcp/"):
            await self.app(scope, receive, send)
            return

        if scope.get("method") == "OPTIONS":
            resp = Response(status_code=204)
            await resp(scope, receive, send)
            return

        request = Request(scope)
        if not _is_authenticated(request, self.settings, self.db):
            from curtaincall.web.oauth import compute_public_base_url

            base = compute_public_base_url(request, self.settings)
            resp = JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={
                    "error": "unauthorized",
                    "error_description": "Bearer token required to access Showtime MCP.",
                },
                headers={
                    "WWW-Authenticate": (
                        f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource", '
                        'scope="showtime"'
                    ),
                    "Cache-Control": "no-store",
                },
            )
            await resp(scope, receive, send)
            return

        normalized_scope = dict(scope)
        normalized_scope["path"] = "/mcp"
        normalized_scope["raw_path"] = b"/mcp"
        await self.mcp_http_app(normalized_scope, receive, send)


def _filter_shows(
    db: Database,
    filter_mode: str = "all",
    now_et: datetime | None = None,
) -> list[dict[str, Any]]:
    ref_now = (now_et or datetime.now(ET)).astimezone(ET)
    shows = db.list_shows()
    prefs = db.list_show_preferences()
    policy = db.get_policy()
    out: list[dict[str, Any]] = []

    for s in shows:
        pref = prefs.get(s.slug)
        tier = pref.tier if pref else ShowTier.unrated
        days_until_close = (s.closing_date - ref_now.date()).days if s.closing_date else None

        if filter_mode == "unrated" and tier != ShowTier.unrated:
            continue
        if filter_mode == "wishlist" and tier not in (
            ShowTier.must_see,
            ShowTier.high,
            ShowTier.nice_to_have,
        ):
            continue
        if filter_mode == "closing_soon" and (
            days_until_close is None or days_until_close < 0 or days_until_close > policy.closing_soon_days
        ):
            continue
        if filter_mode == "new_discoveries" and (
            s.notified_new or not (s.has_lottery or s.has_digital_rush or s.has_special)
        ):
            continue

        out.append(
            {
                "slug": s.slug,
                "title": s.title,
                "theater": s.theater,
                "closing_date": s.closing_date.isoformat() if s.closing_date else None,
                "days_until_close": days_until_close,
                "tier": tier.value,
                "has_lottery": s.has_lottery,
                "has_digital_rush": s.has_digital_rush,
                "has_special": s.has_special,
                "official_url": s.official_url,
            }
        )
    return out


def create_app(
    *,
    settings: Settings | None = None,
    db: Database | None = None,
    dispatcher: NotificationDispatcher | None = None,
) -> FastAPI:
    """Create configured FastAPI application."""
    cfg = settings or Settings()
    database = db or Database(cfg.db_path)
    notif = dispatcher or NotificationDispatcher(cfg, database)
    mcp_server = create_mcp_server(settings=cfg, db=database)
    mcp_http_app = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        sched = None
        if cfg.enable_scheduler:
            sched = build_scheduler(cfg, database, notif)
            sched.start()
        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            if sched is not None:
                sched.shutdown(wait=False)

    app = FastAPI(title="CurtainCall", version="0.1.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.db = database
    app.state.dispatcher = notif
    app.state.mcp_server = mcp_server

    app.add_middleware(
        _MCPEndpointMiddleware,
        settings=cfg,
        db=database,
        mcp_http_app=mcp_http_app,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-Webhook-Secret",
            "Accept",
            "Mcp-Session-Id",
            "MCP-Protocol-Version",
            "Last-Event-ID",
        ],
        expose_headers=["Mcp-Session-Id"],
    )
    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")
    register_oauth_routes(app, cfg, database)

    def require_auth(request: Request) -> None:
        if not _is_authenticated(request, cfg, database):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing authentication token",
            )

    def _current_slate(now_et: datetime | None = None):
        ref_now = (now_et or datetime.now(ET)).astimezone(ET)
        return build_daily_slate(
            now=ref_now,
            opportunities=database.list_opportunities(active_after=ref_now),
            policy=database.get_policy(),
            show_prefs=database.list_show_preferences(),
            entries=database.list_entries(),
            active_alerts=database.list_active_alerts(now=ref_now),
            conflict_provider=ClaimedTicketConflictProvider(database),
        )

    @app.get("/api/v1/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "shows_count": len(database.list_shows()),
            "active_alerts": len(database.list_active_alerts()),
        }

    @app.get("/", include_in_schema=False)
    def root_redirect() -> RedirectResponse:
        return RedirectResponse(url="/go", status_code=302)

    @app.get("/go", response_class=HTMLResponse)
    def go_sheet(request: Request, token: str | None = None) -> Response:
        if token is not None:
            if _is_valid_token(token, cfg.app_secret_token):
                resp = RedirectResponse(url="/go", status_code=303)
                resp.set_cookie(
                    key=SESSION_COOKIE_NAME,
                    value=_session_signature(cfg.app_secret_token),
                    httponly=True,
                    samesite="lax",
                    max_age=60 * 60 * 24 * 30,
                )
                return resp
            return TEMPLATES.TemplateResponse(
                request,
                "go.html",
                {"authenticated": False, "login_error": "Invalid token."},
                status_code=401,
            )

        if not _is_authenticated(request, cfg):
            return TEMPLATES.TemplateResponse(
                request,
                "go.html",
                {"authenticated": False, "login_error": None},
            )

        now_et = datetime.now(ET)
        slate = _current_slate(now_et)
        policy = database.get_policy()
        profile = database.get_profile()
        return TEMPLATES.TemplateResponse(
            request,
            "go.html",
            {
                "authenticated": True,
                "slate": slate,
                "policy_pills": summarize_policy(policy),
                "profile": profile,
                "now_et": now_et,
            },
        )

    @app.post("/go/login", response_class=HTMLResponse)
    def go_login(request: Request, token: str = Form(...)) -> Response:
        if not _is_valid_token(token.strip(), cfg.app_secret_token):
            return TEMPLATES.TemplateResponse(
                request,
                "go.html",
                {"authenticated": False, "login_error": "Invalid token."},
                status_code=401,
            )
        resp = RedirectResponse(url="/go", status_code=303)
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=_session_signature(cfg.app_secret_token),
            httponly=True,
            samesite="lax",
            max_age=60 * 60 * 24 * 30,
        )
        return resp

    @app.get("/api/v1/slate/today", dependencies=[Depends(require_auth)])
    def api_slate_today(status_filter: str | None = None) -> dict[str, Any]:
        slate = _current_slate()
        data = slate.model_dump(mode="json")
        if status_filter == "open":
            return {
                "generated_at": data["generated_at"],
                "open_now": data["open_now"],
                "active_alerts": data["active_alerts"],
            }
        return data

    @app.get("/api/v1/shows", dependencies=[Depends(require_auth)])
    def api_list_shows(filter_mode: str = "all") -> dict[str, Any]:
        return {"shows": _filter_shows(database, filter_mode=filter_mode)}

    @app.get("/api/v1/profile", dependencies=[Depends(require_auth)])
    def api_get_profile() -> EntrantProfile:
        return database.get_profile()

    @app.put("/api/v1/profile", dependencies=[Depends(require_auth)])
    def api_put_profile(profile: EntrantProfile) -> EntrantProfile:
        return database.save_profile(profile)

    @app.post("/api/v1/entries", dependencies=[Depends(require_auth)])
    def api_record_entry(payload: EntryActionRequest) -> dict[str, Any]:
        opp = database.get_opportunity(payload.opportunity_id)
        if opp is None:
            raise HTTPException(status_code=404, detail="Opportunity not found")
        policy = database.get_policy()
        pref = database.list_show_preferences().get(opp.show_slug)
        tix = payload.tickets_requested or (
            pref.ticket_count if pref and pref.ticket_count else policy.default_tickets
        )
        tix = min(opp.ticket_limit, tix)
        rec = EntryRecord(
            opportunity_id=opp.id,
            show_slug=opp.show_slug,
            platform=opp.platform,
            curtain_at=opp.curtain_at,
            status=EntryStatus(payload.status),
            tickets_requested=tix,
            updated_at=datetime.now(UTC),
        )
        database.record_entry(rec)
        return {"ok": True, "entry": rec.model_dump(mode="json")}

    @app.post("/api/v1/preferences/parse", dependencies=[Depends(require_auth)])
    def api_parse_preferences(payload: ScheduleParseRequest) -> dict[str, Any]:
        policy, pills, warnings = parse_schedule_text(payload.preference_text)
        prefs = database.list_show_preferences()
        opps = database.list_opportunities(active_after=datetime.now(ET))
        matched_shows = {
            o.show_slug for o in opps if matches_schedule(o, policy, prefs.get(o.show_slug))[0]
        }
        return {
            "policy": policy.model_dump(mode="json"),
            "summary_pills": pills,
            "warnings": warnings,
            "matching_shows_count": len(matched_shows),
        }

    @app.put("/api/v1/preferences/schedule", dependencies=[Depends(require_auth)])
    def api_save_schedule(payload: ScheduleSaveRequest) -> dict[str, Any]:
        if payload.preference_text is not None:
            policy, pills, warnings = parse_schedule_text(payload.preference_text)
        elif payload.policy is not None:
            policy = payload.policy
            pills = summarize_policy(policy)
            warnings = []
        else:
            raise HTTPException(status_code=400, detail="Provide preference_text or policy")
        database.save_policy(policy)
        prefs = database.list_show_preferences()
        opps = database.list_opportunities(active_after=datetime.now(ET))
        matched_shows = {
            o.show_slug for o in opps if matches_schedule(o, policy, prefs.get(o.show_slug))[0]
        }
        return {
            "ok": True,
            "policy": policy.model_dump(mode="json"),
            "summary_pills": pills,
            "warnings": warnings,
            "matching_shows_count": len(matched_shows),
        }

    @app.post("/api/v1/preferences/blackouts", dependencies=[Depends(require_auth)])
    def api_add_blackout(payload: BlackoutRequest) -> dict[str, Any]:
        start_d, end_d = payload.start_date, payload.end_date
        if end_d < start_d:
            start_d, end_d = end_d, start_d
        policy = database.get_policy()
        policy.blackout_dates.append(DateRange(start=start_d, end=end_d))
        database.save_policy(policy)
        return {
            "ok": True,
            "blackout_dates": [b.model_dump(mode="json") for b in policy.blackout_dates],
            "summary_pills": summarize_policy(policy),
        }

    @app.put("/api/v1/preferences/shows/{slug}", dependencies=[Depends(require_auth)])
    def api_update_show_pref(
        slug: str, payload: ShowPreferenceUpdateRequest
    ) -> dict[str, Any]:
        pref = ShowPreference(
            show_slug=slug,
            tier=payload.tier,
            ticket_count=payload.ticket_count,
            max_price_usd=payload.max_price_usd,
            notes=payload.notes,
        )
        database.upsert_show_preference(pref)
        database.mark_show_notified(slug, mark_new=True)
        return {"ok": True, "preference": pref.model_dump(mode="json")}

    @app.post("/api/v1/alerts/{alert_id}/ack", dependencies=[Depends(require_auth)])
    def api_ack_alert(alert_id: str, payload: AlertAckRequest) -> dict[str, Any]:
        updated = database.ack_win_alert(alert_id, AlertStatus(payload.status))
        if updated is None:
            raise HTTPException(status_code=404, detail="Alert not found")
        return {"ok": True, "alert": updated.model_dump(mode="json")}

    @app.post("/api/v1/webhooks/email")
    async def api_email_webhook(
        request: Request, payload: EmailWebhookPayload
    ) -> dict[str, Any]:
        secret_hdr = request.headers.get("X-Webhook-Secret", "")
        if not hmac.compare_digest(secret_hdr, cfg.webhook_secret):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook secret",
            )
        t0 = pytime.perf_counter()
        alert = classify_email(
            sender=payload.sender,
            subject=payload.subject,
            body_text=payload.body_text,
            body_html=payload.body_html,
            received_at=payload.received_at,
            message_id=payload.message_id,
            known_shows=database.list_shows(),
        )
        inserted = False
        dispatched = False
        if alert.event_type != AlertEventType.ignore:
            inserted = database.insert_win_alert_if_new(alert)
            if inserted:
                sync_alert_to_entries(database, alert)
                if alert.event_type in (
                    AlertEventType.win,
                    AlertEventType.verify_email,
                    AlertEventType.waitlist,
                ):
                    dispatched = await notif.dispatch_win_alert(alert)
        latency_ms = round((pytime.perf_counter() - t0) * 1000.0, 2)
        return {
            "event_type": alert.event_type.value,
            "alert_id": alert.id,
            "inserted": inserted,
            "dispatched": dispatched,
            "latency_ms": latency_ms,
        }

    @app.post("/api/v1/catalog/refresh", dependencies=[Depends(require_auth)])
    async def api_refresh_catalog() -> dict[str, Any]:
        diff = await refresh_catalog(
            database,
            enable_live_enrichers=cfg.enable_live_enrichers,
        )
        return diff.model_dump(mode="json")

    @app.get("/api/v1/ledger", dependencies=[Depends(require_auth)])
    def api_ledger() -> dict[str, Any]:
        return database.get_ledger_stats().model_dump(mode="json")

    return app


def get_default_app() -> FastAPI:
    return create_app()

