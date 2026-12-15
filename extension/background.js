async function getConfig() {
  const cfg = await chrome.storage.local.get(["serverUrl", "apiToken"]);
  return {
    serverUrl: (cfg.serverUrl || "http://localhost:8000").replace(/\/$/, ""),
    apiToken: cfg.apiToken || "",
  };
}

async function apiFetch(path, options = {}) {
  const { serverUrl, apiToken } = await getConfig();
  if (!apiToken) {
    throw new Error("Missing API token in extension popup");
  }
  const res = await fetch(`${serverUrl}${path}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${apiToken}`,
      ...(options.headers || {}),
    },
  });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status}`);
  }
  return res.json();
}

async function stageSlateTabs() {
  const [slate, profile] = await Promise.all([
    apiFetch("/api/v1/slate/today?status_filter=open"),
    apiFetch("/api/v1/profile"),
  ]);
  const items = slate.open_now || [];
  if (items.length === 0) {
    return { ok: true, count: 0, message: "No open matched shows right now." };
  }

  const tabMap = {};
  const tabIds = [];
  for (let i = 0; i < items.length; i++) {
    const item = items[i];
    const tab = await chrome.tabs.create({
      url: item.opportunity.entry_url,
      active: i === 0,
    });
    tabIds.push(tab.id);
    tabMap[String(tab.id)] = item;
  }

  if (tabIds.length > 0) {
    const groupId = await chrome.tabs.group({ tabIds });
    await chrome.tabGroups.update(groupId, {
      title: "Broadway Slate",
      color: "purple",
    });
  }

  await chrome.storage.session.set({
    stagedTabMap: tabMap,
    stagedTabOrder: tabIds,
    entrantProfile: profile,
  });

  return {
    ok: true,
    count: items.length,
    message: `Staged ${items.length} tab${items.length === 1 ? "" : "s"}. Complete verification & Submit manually.`,
  };
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg?.type === "STAGE_SLATE") {
    stageSlateTabs()
      .then(sendResponse)
      .catch((err) => sendResponse({ ok: false, message: err.message }));
    return true;
  }

  if (msg?.type === "GET_TAB_CONTEXT") {
    const tabId = sender.tab?.id;
    chrome.storage.session.get(["stagedTabMap", "entrantProfile"]).then((data) => {
      const item = tabId ? (data.stagedTabMap || {})[String(tabId)] : null;
      sendResponse({ item: item || null, profile: data.entrantProfile || null });
    });
    return true;
  }

  if (msg?.type === "MARK_ENTRY_AND_NEXT") {
    const tabId = sender.tab?.id;
    (async () => {
      await apiFetch("/api/v1/entries", {
        method: "POST",
        body: JSON.stringify({
          opportunity_id: msg.opportunityId,
          status: msg.status,
        }),
      });
      const data = await chrome.storage.session.get(["stagedTabOrder", "stagedTabMap"]);
      const order = data.stagedTabOrder || [];
      const tabMap = data.stagedTabMap || {};
      if (tabId) {
        delete tabMap[String(tabId)];
        await chrome.storage.session.set({ stagedTabMap: tabMap });
        const idx = order.indexOf(tabId);
        for (let k = idx + 1; k < order.length; k++) {
          const nextId = order[k];
          if (tabMap[String(nextId)]) {
            await chrome.tabs.update(nextId, { active: true });
            break;
          }
        }
      }
      sendResponse({ ok: true });
    })().catch((err) => sendResponse({ ok: false, message: err.message }));
    return true;
  }

  return false;
});
