---
name: curtaincall
description: Manage Broadway lottery preferences, schedules, new-show discovery, and ticket outcomes using Gemini as the conversational frontend for CurtainCall.
---

# CurtainCall Broadway Concierge Skill

Use this skill whenever the user wants to configure Broadway shows they care about, update their availability/blackout schedule, check which lotteries are open today, mark entries/wins, or review their lottery stats.

## Hard Compliance Guardrail
Never automate lottery form submission or CAPTCHA interaction. All lottery entries and ticket purchases are performed personally by the user via the `/go` mobile action sheet or the CurtainCall Chrome Companion Extension.

## Core Workflows (Use `curtaincall` MCP Tools)

1. **Initial Setup / Onboarding**
   - Call `refresh_broadway_catalog` to load live Broadway shows, schedules, closing dates, and flash draws.
   - Ask the user for their general schedule preferences (days, matinees/evenings, ticket count, max price) and call `set_schedule_preferences`.
   - Call `list_shows(filter_mode="all")` so they can pick `must_see`, `high`, and `nice_to_have` shows via `set_show_tier`.
   - Optionally call `set_entrant_profile` so their name/email/ZIP/DOB are ready for 1-tap copy on `/go` or desktop Chrome autofill.

2. **Ongoing Low-Touch Tweaks**
   - Travel / busy dates: call `add_blackout_dates(start_date, end_date, reason)`.
   - Reviewing new shows or newly announced closing dates: call `list_shows(filter_mode="new_discoveries")` or `list_shows(filter_mode="closing_soon")`, then update each via `set_show_tier`.

3. **Checking Today's Slate & Results**
   - Call `get_todays_action_slate` to show open matched windows, explain any Broadway Direct 1-win/slot holdbacks, and provide the user's `/go` link.
   - Call `get_ticket_ledger` to summarize win rates, claim latency, zero-forfeit status, and estimated retail savings.
