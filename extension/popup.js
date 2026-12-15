const serverInput = document.getElementById("server-url");
const tokenInput = document.getElementById("api-token");
const statusEl = document.getElementById("status");
const saveBtn = document.getElementById("save-btn");
const stageBtn = document.getElementById("stage-btn");

async function loadConfig() {
  const cfg = await chrome.storage.local.get(["serverUrl", "apiToken"]);
  serverInput.value = cfg.serverUrl || "http://localhost:8000";
  tokenInput.value = cfg.apiToken || "";
  if (cfg.serverUrl && cfg.apiToken) {
    refreshPreview(cfg.serverUrl, cfg.apiToken);
  }
}

async function refreshPreview(serverUrl, apiToken) {
  try {
    const res = await fetch(`${serverUrl.replace(/\/$/, "")}/api/v1/slate/today?status_filter=open`, {
      headers: { Authorization: `Bearer ${apiToken}` },
    });
    if (!res.ok) {
      statusEl.textContent = `Auth/server error (${res.status})`;
      return;
    }
    const data = await res.json();
    const count = (data.open_now || []).length;
    stageBtn.textContent = `Stage Open Slate (${count})`;
    statusEl.textContent = count > 0
      ? `${count} matched open lotter${count === 1 ? "y" : "ies"} ready.`
      : "No open matched shows need entry right now.";
  } catch (err) {
    statusEl.textContent = "Server unreachable.";
  }
}

saveBtn.addEventListener("click", async () => {
  const serverUrl = serverInput.value.trim().replace(/\/$/, "");
  const apiToken = tokenInput.value.trim();
  await chrome.storage.local.set({ serverUrl, apiToken });
  statusEl.textContent = "Saved.";
  if (serverUrl && apiToken) {
    refreshPreview(serverUrl, apiToken);
  }
});

stageBtn.addEventListener("click", async () => {
  const serverUrl = serverInput.value.trim().replace(/\/$/, "");
  const apiToken = tokenInput.value.trim();
  await chrome.storage.local.set({ serverUrl, apiToken });
  statusEl.textContent = "Staging tabs…";
  const resp = await chrome.runtime.sendMessage({ type: "STAGE_SLATE" });
  statusEl.textContent = resp?.message || "Done.";
});

loadConfig();
