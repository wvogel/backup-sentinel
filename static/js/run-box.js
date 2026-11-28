// ── Dry-run box of the cluster page's Run tab ────────────────────────────────
// The box is rendered with the page; while its tab is open (and the window
// visible) it is fetched again from `data-run-fragment` — at most once a minute,
// never while hidden, never while the pointer or the focus is in the chart (a
// tooltip would vanish under it). Read-only: a GET of the same markup.
(function () {
  const host = document.querySelector("[data-run-fragment]");
  if (!host) return;
  const panel = host.closest('[role="tabpanel"]');
  const EVERY_MS = 60000;
  let last = Date.now();
  let busy = false;

  function visible() {
    return !document.hidden && (!panel || !panel.hidden);
  }

  function idle() {
    return !host.matches(":hover") && !host.contains(document.activeElement);
  }

  async function refresh() {
    if (busy || !visible() || !idle() || Date.now() - last < EVERY_MS) return;
    busy = true;
    try {
      const response = await fetch(host.dataset.runFragment, { cache: "no-store", credentials: "same-origin" });
      if (!response.ok) return;
      const scroller = host.querySelector(".rt-scroll");
      const left = scroller ? scroller.scrollLeft : 0;
      host.innerHTML = await response.text();
      const again = host.querySelector(".rt-scroll");
      if (again) again.scrollLeft = left;
      last = Date.now();
    } catch (_e) {
      // offline or restarting: the next round tries again
    } finally {
      busy = false;
    }
  }

  setInterval(refresh, 10000);
  // Coming back to the tab or the window after a while: bring it up to date at once.
  document.addEventListener("visibilitychange", refresh);
  window.addEventListener("resize", refresh); // tabs.js sends one after switching tabs
  window.addEventListener("hashchange", refresh);
})();
