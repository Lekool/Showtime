---
name: showtime
description: Manage your RackNerd Showtime Broadway lottery & rush concierge directly from Antigravity Remote Agents (iOS/Web) using SHOWTIME_URL and SHOWTIME_API_TOKEN.
---

# Showtime Mobile Concierge Skill (Antigravity Remote Agents)

Use this skill when the user wants to rate Broadway shows, update their schedule or travel blackouts, check today's open lottery/rush slate, or review lottery stats from Antigravity on iOS or the web.

## Environment Setup
This skill reads:
- `SHOWTIME_URL`: Your Showtime server base URL (e.g. `https://your-vps.tailnet.ts.net`), set as a Project Environment Variable or Network Secret.
- `SHOWTIME_API_TOKEN`: Your `APP_SECRET_TOKEN`, stored as a **Network Secret** (scoped to your `*.ts.net` host with header `Authorization: Bearer <token>`), or `SHOWTIME_API_TOKEN` env var.

If using a Network Secret that injects `Authorization: Bearer` automatically for `SHOWTIME_URL`, call `$SHOWTIME_URL/api/v1/...` directly; otherwise pass `-H "Authorization: Bearer $SHOWTIME_API_TOKEN"`.

## Common REST Endpoints (Read & Manage)

- **List shows** (`all`, `unrated`, `wishlist`, `closing_soon`, `new_discoveries`):
  `curl -sf "$SHOWTIME_URL/api/v1/shows?filter_mode=wishlist"`
- **Rate a show** (`must_see`, `high`, `nice_to_have`, `exclude`):
  `curl -sf -X PUT "$SHOWTIME_URL/api/v1/preferences/shows/<slug>" -H "Content-Type: application/json" -d '{"tier":"must_see"}'`
- **Set natural-language schedule**:
  `curl -sf -X PUT "$SHOWTIME_URL/api/v1/preferences/schedule" -H "Content-Type: application/json" -d '{"preference_text":"Tue-Thu evenings after 7pm, Sat matinees, 2 tickets, max $55"}'`
- **Add blackout dates**:
  `curl -sf -X POST "$SHOWTIME_URL/api/v1/preferences/blackouts" -H "Content-Type: application/json" -d '{"start_date":"2026-12-24","end_date":"2026-12-28","reason":"Travel"}'`
- **Today's matched open slate & alerts**:
  `curl -sf "$SHOWTIME_URL/api/v1/slate/today"`
- **Refresh live Broadway catalog**:
  `curl -sf -X POST "$SHOWTIME_URL/api/v1/catalog/refresh"`
- **Ticket ledger & savings**:
  `curl -sf "$SHOWTIME_URL/api/v1/ledger"`

## Hard Compliance Guardrail
Never automate lottery form submission or verification checks on Broadway ticketing sites; present matched entry links or direct the user to `$SHOWTIME_URL/go` so they submit manually.
