"""FastMCP server exposing CurtainCall/Showtime as a conversational Gemini & Antigravity frontend."""

from __future__ import annotations

import difflib
from datetime import UTC, date, datetime
from typing import Any

import click
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from curtaincall.config import Settings
from curtaincall.db import ClaimedTicketConflictProvider, Database
from curtaincall.models import (
    ET,
    DateRange,
    EntrantProfile,
    EntryRecord,
    EntryStatus,
    Show,
    ShowPreference,
    ShowTier,
    slugify_title,
)
from curtaincall.optimizer.engine import build_daily_slate, matches_schedule
from curtaincall.parsers.catalog_merger import refresh_catalog
from curtaincall.preferences.nl_parser import parse_schedule_text, summarize_policy


class _RemoteBridge:
    """Forwards MCP tool actions to a deployed CurtainCall Docker container over HTTPS."""

    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}

    async def request(
        self, method: str, path: str, json_body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.request(
                method,
                f"{self.base_url}{path}",
                headers=self.headers,
                json=json_body,
            )
            resp.raise_for_status()
            return resp.json()


def _resolve_show_slug(
    query: str, shows: list[Show]
) -> tuple[str | None, list[str]]:
    q_slug = slugify_title(query)
    if not shows:
        return (q_slug, [])
    for s in shows:
        if s.slug == q_slug or s.title.lower() == query.strip().lower():
            return (s.slug, [s.title])
    substr = [s for s in shows if query.strip().lower() in s.title.lower() or q_slug in s.slug]
    if len(substr) == 1:
        return (substr[0].slug, [substr[0].title])
    if len(substr) > 1:
        prefix = [s for s in substr if s.title.lower().startswith(query.strip().lower())]
        if len(prefix) == 1:
            return (prefix[0].slug, [prefix[0].title])
        return (None, [s.title for s in substr[:5]])

    titles = [s.title for s in shows]
    close = difflib.get_close_matches(query, titles, n=4, cutoff=0.55)
    if len(close) == 1:
        for s in shows:
            if s.title == close[0]:
                return (s.slug, [s.title])
    return (None, close)


def create_mcp_server(
    *,
    settings: Settings | None = None,
    db: Database | None = None,
) -> MCPServer:
    """Create MCPServer configured for local SQLite or remote CurtainCall server."""
    cfg = settings or Settings()
    remote = (
        _RemoteBridge(cfg.curtaincall_server_url, cfg.curtaincall_api_token)
        if cfg.curtaincall_server_url
        else None
    )
    database = None if remote else (db or Database(cfg.db_path))

    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
    state_update = ToolAnnotations(readOnlyHint=False, destructiveHint=False)

    mcp = MCPServer(
        "showtime",
        title="Showtime Broadway Concierge",
        instructions=(
            "You are the user's compliant Broadway Lottery & Rush concierge. "
            "Use these tools to manage show ratings, natural-language schedules, "
            "blackout dates, today's matched action slate, and ticket ledger stats. "
            "Entries are always submitted personally by the user via /go or the Chrome companion."
        ),
    )

    @mcp.tool(annotations=state_update)
    async def set_schedule_preferences(preference_text: str) -> dict[str, Any]:
        """Compile natural-language schedule rules (days, matinee/evening, price cap, tickets, blackouts) and save them."""
        if remote:
            return await remote.request(
                "PUT",
                "/api/v1/preferences/schedule",
                {"preference_text": preference_text},
            )
        assert database is not None
        policy, pills, warnings = parse_schedule_text(preference_text)
        database.save_policy(policy)
        prefs = database.list_show_preferences()
        opps = database.list_opportunities(active_after=datetime.now(ET))
        matched = sorted(
            {o.show_title for o in opps if matches_schedule(o, policy, prefs.get(o.show_slug))[0]}
        )
        return {
            "ok": True,
            "summary_pills": pills,
            "warnings": warnings,
            "matching_shows_count": len(matched),
            "matching_shows": matched,
            "policy": policy.model_dump(mode="json"),
        }

    @mcp.tool(annotations=state_update)
    async def add_blackout_dates(
        start_date: str, end_date: str, reason: str = ""
    ) -> dict[str, Any]:
        """Append a blackout date range (YYYY-MM-DD) without replacing existing schedule rules."""
        if remote:
            return await remote.request(
                "POST",
                "/api/v1/preferences/blackouts",
                {"start_date": start_date, "end_date": end_date, "reason": reason},
            )
        assert database is not None
        d1 = date.fromisoformat(start_date)
        d2 = date.fromisoformat(end_date)
        if d2 < d1:
            d1, d2 = d2, d1
        policy = database.get_policy()
        policy.blackout_dates.append(DateRange(start=d1, end=d2))
        database.save_policy(policy)
        return {
            "ok": True,
            "reason": reason,
            "blackout_dates": [b.model_dump(mode="json") for b in policy.blackout_dates],
            "summary_pills": summarize_policy(policy),
        }

    @mcp.tool(annotations=state_update)
    async def set_show_tier(
        show_query: str,
        tier: str,
        ticket_count: int | None = None,
        max_price_usd: float | None = None,
    ) -> dict[str, Any]:
        """Rate a Broadway show ('must_see', 'high', 'nice_to_have', 'exclude') with optional ticket/price override."""
        try:
            tier_enum = ShowTier(tier.strip().lower())
        except ValueError:
            return {
                "ok": False,
                "error": f"Invalid tier '{tier}'. Choose: must_see, high, nice_to_have, exclude.",
            }

        if remote:
            shows_resp = await remote.request("GET", "/api/v1/shows?filter_mode=all")
            shows = [
                Show(
                    slug=s["slug"],
                    title=s["title"],
                    theater=s.get("theater", ""),
                )
                for s in shows_resp.get("shows", [])
            ]
            slug, matches = _resolve_show_slug(show_query, shows)
            if not slug:
                return {"ok": False, "error": "Show not uniquely matched", "suggestions": matches}
            return await remote.request(
                "PUT",
                f"/api/v1/preferences/shows/{slug}",
                {
                    "tier": tier_enum.value,
                    "ticket_count": ticket_count,
                    "max_price_usd": max_price_usd,
                },
            )

        assert database is not None
        shows = database.list_shows()
        slug, matches = _resolve_show_slug(show_query, shows)
        if not slug:
            return {"ok": False, "error": "Show not uniquely matched", "suggestions": matches}

        pref = ShowPreference(
            show_slug=slug,
            tier=tier_enum,
            ticket_count=ticket_count,
            max_price_usd=max_price_usd,
        )
        database.upsert_show_preference(pref)
        database.mark_show_notified(slug, mark_new=True)
        show_obj = database.get_show(slug)
        return {
            "ok": True,
            "show": show_obj.model_dump(mode="json") if show_obj else {"slug": slug},
            "preference": pref.model_dump(mode="json"),
        }

    @mcp.tool(annotations=read_only)
    async def list_shows(filter_mode: str = "all") -> dict[str, Any]:
        """List Broadway shows. filter_mode: 'all', 'unrated', 'wishlist', 'closing_soon', or 'new_discoveries'."""
        if remote:
            return await remote.request("GET", f"/api/v1/shows?filter_mode={filter_mode}")
        assert database is not None
        now_et = datetime.now(ET)
        shows = database.list_shows()
        prefs = database.list_show_preferences()
        policy = database.get_policy()
        rows: list[dict[str, Any]] = []
        for s in shows:
            pref = prefs.get(s.slug)
            tier = pref.tier if pref else ShowTier.unrated
            days_left = (s.closing_date - now_et.date()).days if s.closing_date else None
            if filter_mode == "unrated" and tier != ShowTier.unrated:
                continue
            if filter_mode == "wishlist" and tier not in (
                ShowTier.must_see,
                ShowTier.high,
                ShowTier.nice_to_have,
            ):
                continue
            if filter_mode == "closing_soon" and (
                days_left is None or days_left < 0 or days_left > policy.closing_soon_days
            ):
                continue
            if filter_mode == "new_discoveries" and (
                s.notified_new or not (s.has_lottery or s.has_digital_rush or s.has_special)
            ):
                continue
            rows.append(
                {
                    "slug": s.slug,
                    "title": s.title,
                    "theater": s.theater,
                    "tier": tier.value,
                    "closing_date": s.closing_date.isoformat() if s.closing_date else None,
                    "days_until_close": days_left,
                    "has_lottery": s.has_lottery,
                    "has_digital_rush": s.has_digital_rush,
                    "has_special": s.has_special,
                }
            )
        return {"count": len(rows), "shows": rows}

    @mcp.tool(annotations=read_only)
    async def get_todays_action_slate() -> dict[str, Any]:
        """Return today's matched open lotteries, held-back BD cap items, digital rush drops, active win alerts, and /go link."""
        go_link = f"{cfg.public_base_url.rstrip('/')}/go"
        if remote:
            data = await remote.request("GET", "/api/v1/slate/today")
            data["go_url"] = f"{remote.base_url}/go"
            return data
        assert database is not None
        now_et = datetime.now(ET)
        slate = build_daily_slate(
            now=now_et,
            opportunities=database.list_opportunities(active_after=now_et),
            policy=database.get_policy(),
            show_prefs=database.list_show_preferences(),
            entries=database.list_entries(),
            active_alerts=database.list_active_alerts(now=now_et),
            conflict_provider=ClaimedTicketConflictProvider(database),
        )
        data = slate.model_dump(mode="json")
        data["go_url"] = go_link
        return data

    @mcp.tool(annotations=state_update)
    async def set_entrant_profile(
        first_name: str,
        last_name: str,
        email: str,
        zip_code: str,
        birth_date: str,
        country: str = "US",
    ) -> dict[str, Any]:
        """Save entrant profile fields for /go quick-copy and Chrome companion static autofill."""
        profile = EntrantProfile(
            first_name=first_name,
            last_name=last_name,
            email=email,
            zip_code=zip_code,
            birth_date=birth_date,
            country=country,
        )
        if remote:
            saved = await remote.request("PUT", "/api/v1/profile", profile.model_dump())
            return {"ok": True, "profile": saved}
        assert database is not None
        saved = database.save_profile(profile)
        return {"ok": True, "profile": saved.model_dump(mode="json")}

    @mcp.tool(annotations=state_update)
    async def mark_entry_status(opportunity_id: str, status: str) -> dict[str, Any]:
        """Mark an opportunity as 'entered', 'skipped', or 'claimed'."""
        if status not in ("entered", "skipped", "claimed", "pending"):
            return {"ok": False, "error": "Status must be entered, skipped, claimed, or pending."}
        if remote:
            return await remote.request(
                "POST",
                "/api/v1/entries",
                {"opportunity_id": opportunity_id, "status": status},
            )
        assert database is not None
        opp = database.get_opportunity(opportunity_id)
        if opp is None:
            return {"ok": False, "error": f"Opportunity '{opportunity_id}' not found."}
        policy = database.get_policy()
        rec = EntryRecord(
            opportunity_id=opp.id,
            show_slug=opp.show_slug,
            platform=opp.platform,
            curtain_at=opp.curtain_at,
            status=EntryStatus(status),
            tickets_requested=min(opp.ticket_limit, policy.default_tickets),
            updated_at=datetime.now(UTC),
        )
        database.record_entry(rec)
        return {"ok": True, "entry": rec.model_dump(mode="json")}

    @mcp.tool(annotations=state_update)
    async def refresh_broadway_catalog() -> dict[str, Any]:
        """Fetch latest live Broadway shows, schedules, closing dates, and flash draws."""
        if remote:
            return await remote.request("POST", "/api/v1/catalog/refresh", {})
        assert database is not None
        diff = await refresh_catalog(
            database,
            enable_live_enrichers=cfg.enable_live_enrichers,
        )
        return diff.model_dump(mode="json")

    @mcp.tool(annotations=read_only)
    async def get_ticket_ledger() -> dict[str, Any]:
        """Return entry totals, win rate, claim latency, forfeits count, and estimated savings vs retail."""
        if remote:
            return await remote.request("GET", "/api/v1/ledger")
        assert database is not None
        return database.get_ledger_stats().model_dump(mode="json")

    return mcp


@click.command()
@click.option(
    "--transport",
    type=click.Choice(["stdio", "streamable-http"]),
    default="stdio",
    help="MCP transport mode.",
)
def main(transport: str) -> None:
    """Run the CurtainCall MCP server for Gemini/Antigravity."""
    srv = create_mcp_server()
    srv.run(transport=transport)


if __name__ == "__main__":
    main()
