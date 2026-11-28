// ── Readiness checklist of the cluster page's Run tab ────────────────────────
// The page carries only a placeholder. The checklist is fetched from
// `data-readiness-fragment` when the tab is first visible (also on a direct
// load with #run). It is NOT refreshed by itself: opening the tab again asks
// the servers again only through the button "Check again" (`?fresh=1`); the
// server reuses a result for a minute anyway. Read-only: GET requests.
(function () {
  const host = document.querySelector("[data-readiness-fragment]");
  if (!host) return;
  const panel = host.closest('[role="tabpanel"]');
  let loaded = false;
  let busy = false;
  let failedAt = 0;

  const visible = () => !document.hidden && (!panel || !panel.hidden);

  function failed() {
    const note = host.querySelector(".rd-loading");
    if (note && note.dataset.failed) note.textContent = note.dataset.failed;
    else if (loaded) host.querySelector("[data-readiness-refresh]")?.removeAttribute("disabled");
  }

  async function load(fresh) {
    if (busy) return;
    busy = true;
    const button = host.querySelector("[data-readiness-refresh]");
    if (button) button.disabled = true;
    try {
      const url = host.dataset.readinessFragment + (fresh ? "?fresh=1" : "");
      const response = await fetch(url, { cache: "no-store", credentials: "same-origin" });
      if (response.ok) {
        host.innerHTML = await response.text();
        loaded = true;
      } else {
        failedAt = Date.now();
        failed();
      }
    } catch (_e) {
      failedAt = Date.now();
      failed();
    } finally {
      busy = false;
      host.querySelector("[data-readiness-refresh]")?.removeAttribute("disabled");
    }
  }

  function first() {
    // A failed first try waits a minute (no retry storm); the button asks again.
    if (loaded || busy || !visible() || Date.now() - failedAt < 60000) return;
    load(false);
  }

  host.addEventListener("click", (event) => {
    if (event.target.closest("[data-readiness-refresh]")) load(true);
  });

  first();
  setInterval(first, 5000);
  document.addEventListener("visibilitychange", first);
  window.addEventListener("resize", first); // tabs.js sends one after switching tabs
  window.addEventListener("hashchange", first);
})();
