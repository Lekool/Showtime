# CurtainCall — Compliant Broadway Lottery & Discount Ticket Agent

CurtainCall tracks live Broadway digital lotteries, same-day Digital Rush drops, and flash draws—optimizing your daily entries around your real schedule and platform rules while **never** automating CAPTCHAs or ToS-prohibited submissions.

- **Conversational Frontend:** Manage show ratings, natural-language schedules, blackouts, and ticket stats directly in **Gemini / Antigravity** via the included MCP server (`curtaincall-mcp`) and [`SKILL.md`](SKILL.md).
- **Zero-Nag Event-Driven Alerts:** Get pushed via **`ntfy`** only when (a) a brand-new show/flash draw/closing date appears, (b) un-entered shows match your schedule today, or (c) you receive a **60-minute winner or email-verification email**.
- **Single-Card `/go` Sheet:** Mobile-first action sheet with live `MM:SS` win countdowns, 1-tap claim/entry links, and quick profile copy.
- **Optional Chrome Companion (`extension/`):** Opens today's matched open slate in a Chrome Tab Group and prefills static profile fields on Broadway Direct forms; you solve verification and click Submit.

---

## 5-Minute Deployment (Docker Compose)

1. **Create `.env`:**
   ```bash
   cp .env.example .env
   # Generate random secrets:
   python3 -c "import secrets; print('APP_SECRET_TOKEN=' + secrets.token_urlsafe(24)); print('WEBHOOK_SECRET=' + secrets.token_urlsafe(24))"
   ```
   Set `NTFY_TOPIC` (e.g., `curtaincall-your-random-suffix`) and subscribe to that topic in the free **ntfy** iOS/Android app. Set `PUBLIC_BASE_URL` to your VPS/Fly.io/Tailscale URL.

2. **Start the container:**
   ```bash
   docker compose up -d --build
   ```
   Verify health:
   ```bash
   curl http://localhost:8000/api/v1/health
   ```

3. **Connect the 60-Minute Win Watchdog (`scripts/gmail_watchdog.gs`):**
   - Open [script.google.com](https://script.google.com), paste [`scripts/gmail_watchdog.gs`](scripts/gmail_watchdog.gs), fill in `CURTAINCALL_WEBHOOK_URL`, `WEBHOOK_SECRET`, and `NTFY_TOPIC` (for automatic direct fallback if your server is ever offline), then run `installTrigger()`.
   - *Alternative:* Set `IMAP_HOST`, `IMAP_USERNAME`, and an App Password in `.env`.

4. **Connect Gemini / Antigravity as Frontend (`curtaincall-mcp`):**
   Add to your MCP config (either pointing directly at local SQLite or over HTTPS to your VPS container):
   ```json
   {
     "mcpServers": {
       "curtaincall": {
         "command": "/path/to/curtaincall/.venv/bin/curtaincall-mcp",
         "env": {
           "CURTAINCALL_SERVER_URL": "https://your-curtaincall-host.example.com",
           "CURTAINCALL_API_TOKEN": "your-APP_SECRET_TOKEN"
         }
       }
     }
   }
   ```

5. **Optional Desktop Chrome Companion:**
   - Open `chrome://extensions`, enable **Developer mode**, click **Load unpacked**, and select `curtaincall/extension/`.
   - Enter your `Server URL` and `APP_SECRET_TOKEN` in the popup, then click **Stage Open Slate**.

---

## Deploy on Ubuntu VPS + Tailscale Funnel (RackNerd)

Ideal when sharing a VPS with existing projects: Showtime installs cleanly in `/opt/showtime`, binds strictly to `127.0.0.1:8000`, persists SQLite in a named Docker volume (`curtaincall_data`), and exposes HTTPS automatically at `https://<machine>.<tailnet>.ts.net` via Tailscale Funnel (zero open public ports).

**One-time Tailscale prerequisite:** In the [Tailscale DNS settings](https://login.tailscale.com/admin/dns), ensure **MagicDNS** and **HTTPS Certificates** are enabled.

Run on your Ubuntu 24.04 VPS:

```bash
curl -fsSL https://raw.githubusercontent.com/Lekool/Showtime/main/scripts/deploy_racknerd_tailscale.sh | bash
```

**Update later:**

```bash
cd /opt/showtime && git pull --ff-only && docker compose up -d --build
```

**Back up SQLite database:**

```bash
docker run --rm -v showtime_curtaincall_data:/data -v "$PWD":/backup alpine cp /data/curtaincall.db /backup/curtaincall-backup.db
```

---

## Connect from Gemini (Web & iOS App)

Showtime exposes a hosted Streamable HTTP MCP server at `https://<your-vps>.<tailnet>.ts.net/mcp` with full OAuth 2.1 + PKCE (`S256`) and Dynamic Client Registration (RFC 7591):

1. Open [gemini.google.com](https://gemini.google.com) on desktop or mobile web (requires US, 18+, personal Google account with Keep Activity enabled).
2. Go to **Settings → Connected Apps → Custom apps → Add a custom app**.
3. Enter your Tailscale Funnel MCP URL: `https://<your-vps>.<tailnet>.ts.net/mcp`.
4. Approve the OAuth consent page using your `APP_SECRET_TOKEN` (from `/opt/showtime/.env` on your VPS).
5. Use `@Showtime` directly in the **Gemini iOS app** (or web) to check your daily slate, update schedule preferences/blackout dates, adjust show tiers, or check your ticket ledger.

---

## Connect from Antigravity (iOS App & Web)

This repository includes [`.agents/skills/showtime/SKILL.md`](.agents/skills/showtime/SKILL.md) so Antigravity Remote Agents can query and update your Showtime server directly from **antigravity.google.com** or the **iOS Antigravity app**:

1. Open your project settings in Antigravity (**Project Settings → Environment**).
2. Add two secrets/variables:
   - `SHOWTIME_URL`: `https://<your-vps>.<tailnet>.ts.net`
   - `SHOWTIME_API_TOKEN`: your `APP_SECRET_TOKEN`
3. Start a prompt in the iOS Antigravity app referencing the Showtime repo and ask it to update preferences or check today's slate.

---

## Development & Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -v
```
