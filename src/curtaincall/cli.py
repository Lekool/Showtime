"""Click CLI for local administration, catalog refresh, slate preview, and testing."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

import click
import uvicorn

from curtaincall.config import Settings
from curtaincall.db import ClaimedTicketConflictProvider, Database
from curtaincall.models import ET, ShowPreference, ShowTier, slugify_title
from curtaincall.notifications.dispatcher import NotificationDispatcher
from curtaincall.optimizer.engine import build_daily_slate
from curtaincall.parsers.catalog_merger import refresh_catalog
from curtaincall.preferences.nl_parser import parse_schedule_text


def _get_db(db_path: str | None) -> tuple[Settings, Database]:
    settings = Settings()
    if db_path:
        settings.db_path = Path(db_path)
    return settings, Database(settings.db_path)


@click.group()
@click.option("--db", "db_path", default=None, help="Override SQLite DB path.")
@click.pass_context
def main(ctx: click.Context, db_path: str | None) -> None:
    """CurtainCall Broadway lottery & discount ticket concierge CLI."""
    ctx.ensure_object(dict)
    ctx.obj["db_path"] = db_path


@main.command()
@click.option("--host", default=None)
@click.option("--port", default=None, type=int)
@click.pass_context
def serve(ctx: click.Context, host: str | None, port: int | None) -> None:
    """Start the FastAPI /go server and APScheduler background worker."""
    settings, _ = _get_db(ctx.obj.get("db_path"))
    uvicorn.run(
        "curtaincall.web.app:get_default_app",
        factory=True,
        host=host or settings.host,
        port=port or settings.port,
    )


@main.command()
@click.pass_context
def refresh(ctx: click.Context) -> None:
    """Refresh live Broadway catalog from bwayrush.com."""
    settings, db = _get_db(ctx.obj.get("db_path"))
    diff = asyncio.run(
        refresh_catalog(db, enable_live_enrichers=settings.enable_live_enrichers)
    )
    click.echo(json.dumps(diff.model_dump(mode="json"), indent=2))


@main.command()
@click.argument("preference_text")
@click.pass_context
def schedule(ctx: click.Context, preference_text: str) -> None:
    """Parse and save natural-language schedule preferences."""
    _, db = _get_db(ctx.obj.get("db_path"))
    policy, pills, warnings = parse_schedule_text(preference_text)
    db.save_policy(policy)
    click.echo("Saved rules: " + " | ".join(pills))
    if warnings:
        click.echo("Warnings: " + "; ".join(warnings))


@main.command()
@click.argument("show_name")
@click.argument(
    "tier",
    type=click.Choice(["must_see", "high", "nice_to_have", "exclude", "unrated"]),
)
@click.pass_context
def rate(ctx: click.Context, show_name: str, tier: str) -> None:
    """Set tier for a show (by title or slug)."""
    _, db = _get_db(ctx.obj.get("db_path"))
    shows = db.list_shows()
    q = show_name.strip().lower()
    slug = slugify_title(show_name)
    for s in shows:
        if s.slug == slug or q in s.title.lower():
            slug = s.slug
            break
    pref = ShowPreference(show_slug=slug, tier=ShowTier(tier))
    db.upsert_show_preference(pref)
    db.mark_show_notified(slug, mark_new=True)
    click.echo(f"Rated '{slug}' as {tier}")


@main.command()
@click.pass_context
def slate(ctx: click.Context) -> None:
    """Display today's matched action slate."""
    _, db = _get_db(ctx.obj.get("db_path"))
    now_et = datetime.now(ET)
    s = build_daily_slate(
        now=now_et,
        opportunities=db.list_opportunities(active_after=now_et),
        policy=db.get_policy(),
        show_prefs=db.list_show_preferences(),
        entries=db.list_entries(),
        active_alerts=db.list_active_alerts(now=now_et),
        conflict_provider=ClaimedTicketConflictProvider(db),
    )
    click.echo(
        f"Open now: {len(s.open_now)} | Held BD cap: {len(s.held_back_bd_cap)} | "
        f"Rush today: {len(s.rush_today)} | Active alerts: {len(s.active_alerts)}"
    )
    for item in s.open_now:
        o = item.opportunity
        click.echo(
            f"  [{o.platform.value}] {o.show_title} — "
            f"{o.curtain_at.astimezone(ET).strftime('%a %b %d %I:%M%p')} — "
            f"{o.price_display} — {o.entry_url}"
        )


@main.command()
@click.pass_context
def ledger(ctx: click.Context) -> None:
    """Show lottery entries, win rate, forfeits, and retail savings."""
    _, db = _get_db(ctx.obj.get("db_path"))
    click.echo(json.dumps(db.get_ledger_stats().model_dump(mode="json"), indent=2))


@main.command("test-alert")
@click.pass_context
def test_alert(ctx: click.Context) -> None:
    """Send a test ntfy push notification using current .env settings."""
    settings, db = _get_db(ctx.obj.get("db_path"))
    disp = NotificationDispatcher(settings, db)
    ok = asyncio.run(
        disp.send(
            dedupe_key=f"test:{datetime.now(ET).isoformat()}",
            category="test",
            title="CurtainCall Test Alert",
            body="Your push alerts and /go link are wired cleanly.",
            priority="default",
            tags="performing_arts,white_check_mark",
        )
    )
    click.echo("Test notification sent!" if ok else "No notification provider configured or send failed.")
