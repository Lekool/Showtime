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

## Development & Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -v
```
