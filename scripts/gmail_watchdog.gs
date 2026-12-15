/**
 * CurtainCall 60-Minute Claim-Cliff Gmail Watchdog (Google Apps Script)
 *
 * Setup (takes ~2 minutes):
 * 1. Go to https://script.google.com -> New Project -> paste this file.
 * 2. Update the CONFIG block below with your CurtainCall URL, WEBHOOK_SECRET,
 *    and optional NTFY fallback topic.
 * 3. Run `installTrigger()` once and authorize Gmail read-only + external fetch access.
 */

const CONFIG = {
  // Primary: forward matched lottery emails to your CurtainCall Docker webhook
  CURTAINCALL_WEBHOOK_URL: "https://your-curtaincall-host.example.com/api/v1/webhooks/email",
  WEBHOOK_SECRET: "replace-with-your-WEBHOOK_SECRET",

  // Built-in Zero-VPS resilience: if webhook is blank OR unreachable, push directly to ntfy
  DIRECT_NTFY_FALLBACK: true,
  NTFY_URL: "https://ntfy.sh",
  NTFY_TOPIC: "replace-with-your-private-ntfy-topic",
};

const LOTTERY_QUERY =
  "is:unread newer_than:1d from:(broadwaydirect.com OR luckyseat.com OR telecharge.com OR socialtoaster.com OR todaytix.com OR hamiltonmusical.com)";

const SEEN_PROP_KEY = "CC_SEEN_MESSAGE_IDS";
const MAX_SEEN_IDS = 200;

function installTrigger() {
  ScriptApp.getProjectTriggers().forEach((t) => {
    if (t.getHandlerFunction() === "pollLotteryEmails") {
      ScriptApp.deleteTrigger(t);
    }
  });
  ScriptApp.newTrigger("pollLotteryEmails").timeBased().everyMinutes(1).create();
}

function pollLotteryEmails() {
  const props = PropertiesService.getScriptProperties();
  let seen = [];
  try {
    seen = JSON.parse(props.getProperty(SEEN_PROP_KEY) || "[]");
  } catch (e) {
    seen = [];
  }
  const seenSet = new Set(seen);

  const threads = GmailApp.search(LOTTERY_QUERY, 0, 20);
  let updated = false;

  threads.forEach((thread) => {
    thread.getMessages().forEach((msg) => {
      const msgId = msg.getId();
      if (seenSet.has(msgId)) return;

      const payload = {
        sender: msg.getFrom(),
        subject: msg.getSubject(),
        body_text: msg.getPlainBody() || "",
        body_html: msg.getBody() || "",
        message_id: msg.getHeader("Message-ID") || msgId,
        received_at: msg.getDate().toISOString(),
      };

      let webhookOk = false;
      if (CONFIG.CURTAINCALL_WEBHOOK_URL && !CONFIG.CURTAINCALL_WEBHOOK_URL.includes("your-curtaincall-host")) {
        try {
          const resp = UrlFetchApp.fetch(CONFIG.CURTAINCALL_WEBHOOK_URL, {
            method: "post",
            contentType: "application/json",
            headers: { "X-Webhook-Secret": CONFIG.WEBHOOK_SECRET },
            payload: JSON.stringify(payload),
            muteHttpExceptions: true,
          });
          webhookOk = resp.getResponseCode() >= 200 && resp.getResponseCode() < 300;
        } catch (err) {
          webhookOk = false;
        }
      }

      if (!webhookOk && CONFIG.DIRECT_NTFY_FALLBACK && CONFIG.NTFY_TOPIC && !CONFIG.NTFY_TOPIC.includes("replace-with")) {
        sendFallbackNtfyIfUrgent(payload);
      }

      seen.push(msgId);
      seenSet.add(msgId);
      updated = true;
    });
  });

  if (updated) {
    if (seen.length > MAX_SEEN_IDS) {
      seen = seen.slice(seen.length - MAX_SEEN_IDS);
    }
    props.setProperty(SEEN_PROP_KEY, JSON.stringify(seen));
  }
}

function sendFallbackNtfyIfUrgent(payload) {
  const text = `${payload.subject}\n${payload.body_text}`.toLowerCase();
  const isVerify = text.includes("verify your email") || text.includes("confirm your entry");
  const isWin =
    text.includes("congratulations") ||
    text.includes("you've won") ||
    text.includes("selected as a winner") ||
    text.includes("claim your tickets");

  if (!isVerify && !isWin) return;

  const url = `${CONFIG.NTFY_URL.replace(/\/$/, "")}/${CONFIG.NTFY_TOPIC}`;
  UrlFetchApp.fetch(url, {
    method: "post",
    payload: `From: ${payload.sender}\n${payload.subject}\n\nOpen Gmail immediately to claim or verify!`,
    headers: {
      Title: isVerify ? `VERIFY EMAIL: ${payload.subject}` : `LOTTERY WIN: ${payload.subject}`,
      Priority: "urgent",
      Tags: isVerify ? "warning,envelope" : "rotating_light,ticket",
    },
    muteHttpExceptions: true,
  });
}
