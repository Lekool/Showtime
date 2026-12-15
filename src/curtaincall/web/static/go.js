(() => {
  function formatRemaining(ms) {
    if (ms <= 0) return "Expired";
    const totalSec = Math.floor(ms / 1000);
    const hrs = Math.floor(totalSec / 3600);
    const mins = Math.floor((totalSec % 3600) / 60);
    const secs = totalSec % 60;
    if (hrs >= 1) {
      return `Closes in ${hrs}h ${String(mins).padStart(2, "0")}m`;
    }
    return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")} left`;
  }

  function updateTimers() {
    const now = Date.now();
    document.querySelectorAll("[data-expires-at]").forEach((el) => {
      const target = Date.parse(el.getAttribute("data-expires-at"));
      if (!Number.isNaN(target)) {
        el.textContent = formatRemaining(target - now);
      }
    });
  }

  updateTimers();
  setInterval(updateTimers, 1000);

  async function postJson(url, payload) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      throw new Error(`Request failed: ${res.status}`);
    }
    return res.json();
  }

  document.querySelectorAll("[data-entry-id]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const oppId = btn.getAttribute("data-entry-id");
      const status = btn.getAttribute("data-entry-status");
      btn.disabled = true;
      try {
        await postJson("/api/v1/entries", { opportunity_id: oppId, status });
        const card = btn.closest("[data-opp-id]");
        if (card) card.remove();
        if (document.querySelectorAll("#open-cards [data-opp-id]").length === 0) {
          window.location.reload();
        }
      } catch (err) {
        btn.disabled = false;
        alert("Could not save entry status.");
      }
    });
  });

  document.querySelectorAll("[data-ack-id]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const alertId = btn.getAttribute("data-ack-id");
      const status = btn.getAttribute("data-ack-status");
      btn.disabled = true;
      try {
        await postJson(`/api/v1/alerts/${alertId}/ack`, { status });
        const banner = btn.closest("[data-alert-id]");
        if (banner) banner.remove();
      } catch (err) {
        btn.disabled = false;
        alert("Could not update alert.");
      }
    });
  });

  document.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const val = btn.getAttribute("data-copy");
      const orig = btn.textContent;
      try {
        await navigator.clipboard.writeText(val);
        btn.textContent = `✓ ${orig}`;
        setTimeout(() => { btn.textContent = orig; }, 1200);
      } catch {
        prompt("Copy value:", val);
      }
    });
  });

  const refreshBtn = document.getElementById("refresh-btn");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", async () => {
      refreshBtn.disabled = true;
      refreshBtn.textContent = "Refreshing…";
      try {
        await postJson("/api/v1/catalog/refresh", {});
        window.location.reload();
      } catch {
        refreshBtn.disabled = false;
        refreshBtn.textContent = "Refresh Catalog";
      }
    });
  }
})();
