(() => {
  // Strictly compliant helper: static entrant text prefill + floating checklist bar.
  // Never interacts with verification widgets or triggers form submission.

  function setFieldValue(el, value) {
    if (!el || value === undefined || value === null || value === "") return;
    if (el.value && el.value.trim() !== "") return;
    el.value = String(value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function prefillStaticProfile(profile, ticketsRequested) {
    if (!profile) return;
    const host = window.location.hostname.toLowerCase();
    if (!host.includes("broadwaydirect.com")) return;

    const fieldMatchers = [
      { keys: ["first", "fname"], val: profile.first_name },
      { keys: ["last", "lname"], val: profile.last_name },
      { keys: ["email"], val: profile.email },
      { keys: ["zip", "postal"], val: profile.zip_code },
      { keys: ["birth", "dob"], val: profile.birth_date },
      { keys: ["country"], val: profile.country || "US" },
      { keys: ["qty", "ticket", "quantity"], val: ticketsRequested || profile.default_tickets },
    ];

    const inputs = document.querySelectorAll("input, select");
    inputs.forEach((el) => {
      const hint = `${el.name || ""} ${el.id || ""} ${el.placeholder || ""} ${el.getAttribute("aria-label") || ""}`.toLowerCase();
      if (!hint.trim()) return;
      for (const m of fieldMatchers) {
        if (m.keys.some((k) => hint.includes(k))) {
          setFieldValue(el, m.val);
          break;
        }
      }
    });
  }

  function renderAssistantBar(item) {
    if (document.getElementById("curtaincall-assist-host")) return;
    const host = document.createElement("div");
    host.id = "curtaincall-assist-host";
    host.style.position = "fixed";
    host.style.right = "16px";
    host.style.bottom = "16px";
    host.style.zIndex = "2147483647";

    const shadow = host.attachShadow({ mode: "open" });
    const opp = item.opportunity;
    shadow.innerHTML = `
      <style>
        .bar {
          font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
          background: #12151e;
          color: #f3f4f8;
          border: 1.5px solid #f5c451;
          border-radius: 12px;
          padding: 12px 14px;
          width: 300px;
          box-shadow: 0 12px 32px rgba(0,0,0,0.45);
        }
        .title { font-weight: 700; font-size: 13px; color: #f5c451; margin-bottom: 4px; }
        .sub { font-size: 11px; color: #cbd5e1; margin-bottom: 10px; line-height: 1.35; }
        .actions { display: flex; gap: 8px; }
        button {
          flex: 1;
          padding: 7px 10px;
          border-radius: 8px;
          border: 0;
          font-weight: 700;
          font-size: 12px;
          cursor: pointer;
        }
        .ok { background: #22c55e; color: #052e16; }
        .skip { background: #262d40; color: #cbd5e1; }
      </style>
      <div class="bar">
        <div class="title">${opp.show_title} (${item.tickets_requested} tix)</div>
        <div class="sub">Complete verification &amp; press Submit yourself, then click below:</div>
        <div class="actions">
          <button class="ok" id="cc-btn-entered" type="button">Mark Entered &amp; Next</button>
          <button class="skip" id="cc-btn-skip" type="button">Skip</button>
        </div>
      </div>
    `;
    document.body.appendChild(host);

    shadow.getElementById("cc-btn-entered").addEventListener("click", () => {
      chrome.runtime.sendMessage(
        { type: "MARK_ENTRY_AND_NEXT", opportunityId: opp.id, status: "entered" },
        () => host.remove()
      );
    });
    shadow.getElementById("cc-btn-skip").addEventListener("click", () => {
      chrome.runtime.sendMessage(
        { type: "MARK_ENTRY_AND_NEXT", opportunityId: opp.id, status: "skipped" },
        () => host.remove()
      );
    });
  }

  chrome.runtime.sendMessage({ type: "GET_TAB_CONTEXT" }, (resp) => {
    if (!resp || !resp.item) return;
    prefillStaticProfile(resp.profile, resp.item.tickets_requested);
    renderAssistantBar(resp.item);
  });
})();
