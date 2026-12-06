// ── Readiness checklist of the cluster page's tab "Bereitschaft" ─────────────
// The page carries only a placeholder. The checklist is fetched from
// `data-readiness-fragment` when the tab is first visible (also on a direct
// load with #run-readiness, #readiness, #pve-prune, #gone-guests). It is NOT
// refreshed by itself: opening the tab again asks the servers again only
// through the button "Check again" (`?fresh=1`); the server reuses a result
// for a minute anyway. Read-only: GET requests.
//
// While the cluster is active the checklist sits in the tab "Betrieb"
// (`data-readiness-eager` = that tab's id): it is then fetched once shortly
// after the page has loaded, tab open or not, and a check that is not met
// puts a "!" on the tab - nobody opens that tab day to day.
//
// Where the checklist stands above the other boxes of its tab: when it arrives, a
// box the hash points at (#pve-prune, #gone-guests) is scrolled back into view
// once, as tabs.js did before the list pushed it down - unless the reader has
// scrolled, clicked or typed in the meantime.
(function () {
  const host = document.querySelector("[data-readiness-fragment]");
  if (!host) return;
  const panel = host.closest('[role="tabpanel"]');
  let loaded = false;
  let busy = false;
  let failedAt = 0;

  const visible = () => !document.hidden && (!panel || !panel.hidden);
  const tab = host.dataset.readinessEager ? document.getElementById(host.dataset.readinessEager) : null;

  // The tab's "!" while a check is not met; a marker the page itself has set (other open points) stays.
  function mark() {
    if (!tab) return;
    const own = tab.querySelector(".tab-marker[data-readiness]");
    const open = !!host.querySelector(".rd-row.is-missing:not(.is-note)"); // a note is no open point
    if (!open) return void own?.remove();
    if (own || tab.querySelector(".tab-marker")) return;
    const marker = document.createElement("span");
    marker.className = "tab-marker tab-marker-pve";
    marker.dataset.readiness = "";
    marker.setAttribute("role", "img");
    marker.setAttribute("aria-label", host.dataset.readinessMarker || "");
    marker.dataset.tooltip = host.dataset.readinessMarker || "";
    marker.textContent = "!";
    tab.appendChild(marker);
  }

  let moved = false;
  for (const kind of ["wheel", "touchmove", "keydown", "mousedown"]) {
    window.addEventListener(kind, () => (moved = true), { once: true, passive: true });
  }

  function keepHashTarget() {
    if (moved) return;
    let id = "";
    try {
      id = location.hash.length > 1 ? decodeURIComponent(location.hash.slice(1)) : "";
    } catch (_e) {
      return;
    }
    const target = id && document.getElementById(id);
    if (target && !host.contains(target) && panel && panel.contains(target)) target.scrollIntoView({ block: "center" });
  }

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
        if (!loaded) keepHashTarget();
        loaded = true;
        mark();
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
  // The background fetch for the tab's marker: once, after the page's own work.
  if (tab) setTimeout(() => !loaded && !busy && !document.hidden && load(false), 1500);
  setInterval(first, 5000);
  document.addEventListener("visibilitychange", first);
  window.addEventListener("resize", first); // tabs.js sends one after switching tabs
  window.addEventListener("hashchange", first);
})();
