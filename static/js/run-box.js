// ── Dry-run box of the cluster page's Run tab ────────────────────────────────
// The page carries only a placeholder. The box is fetched from
// `data-run-fragment` when the tab is first visible (also on a direct load with
// #run), then again at most once a minute while the tab and window stay visible
// — never while hidden, never while the pointer or focus is in the box (a
// tooltip would vanish under it). Read-only: a GET of the same markup.
//
// The chart is ONE tab stop (roving tabindex): Tab enters on the last focused
// (else the first) bar, Left/Right move along the row, Up/Down to the nearest
// bar of the next/previous row, Home/End to the ends of the row, Tab leaves.
// A bar carries its text once, as data-tooltip; its accessible name is derived
// from it here.
(function () {
  const host = document.querySelector("[data-run-fragment]");
  if (!host) return;
  const panel = host.closest('[role="tabpanel"]');
  const EVERY_MS = 60000;
  let last = 0; // when a request was last started, whatever came of it
  let loaded = false;
  let busy = false;

  const placeholder = () => host.querySelector(".rt-loading");
  const visible = () => !document.hidden && (!panel || !panel.hidden);
  const idle = () => !host.matches(":hover") && !host.contains(document.activeElement);

  // — keyboard: one tab stop for the chart —
  const xOf = (bar) => parseFloat(bar.getAttribute("x") || bar.getAttribute("x1")) || 0;
  function rows() {
    return [...host.querySelectorAll(".rt-lane svg.rt-svg")]
      .map((svg) => [...svg.querySelectorAll(".rt-bar")].sort((a, b) => xOf(a) - xOf(b)))
      .filter((bars) => bars.length);
  }
  function stop(bar) {
    host.querySelectorAll(".rt-lane .rt-bar").forEach((b) => (b.tabIndex = b === bar ? 0 : -1));
  }
  function decorate() {
    host.querySelectorAll(".rt-lane .rt-bar").forEach((bar) => {
      bar.setAttribute("role", "img");
      bar.setAttribute("aria-label", (bar.dataset.tooltip || "").replace(/\n/g, " · "));
    });
    const all = rows();
    stop(all.length ? all[0][0] : null);
  }
  function move(bar, key) {
    const all = rows();
    const r = all.findIndex((bars) => bars.includes(bar));
    if (r < 0) return null;
    const bars = all[r];
    const i = bars.indexOf(bar);
    if (key === "ArrowLeft") return bars[Math.max(0, i - 1)];
    if (key === "ArrowRight") return bars[Math.min(bars.length - 1, i + 1)];
    if (key === "Home") return bars[0];
    if (key === "End") return bars[bars.length - 1];
    const next = all[r + (key === "ArrowDown" ? 1 : -1)];
    if (!next) return bar;
    return next.reduce((best, b) => (Math.abs(xOf(b) - xOf(bar)) < Math.abs(xOf(best) - xOf(bar)) ? b : best));
  }
  host.addEventListener("keydown", (event) => {
    const bar = event.target.closest && event.target.closest(".rt-lane .rt-bar");
    if (!bar || event.altKey || event.ctrlKey || event.metaKey) return;
    if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
    const to = move(bar, event.key);
    if (to) {
      event.preventDefault();
      stop(to);
      to.focus();
    }
  });
  host.addEventListener("focusin", (event) => {
    const bar = event.target.closest && event.target.closest(".rt-lane .rt-bar");
    if (bar) stop(bar);
  });

  // The pause dialog: the number field for a custom duration shows only for "custom".
  host.addEventListener("change", (event) => {
    const select = event.target.closest && event.target.closest(".js-sw-minutes");
    if (!select) return;
    const dialog = select.closest("dialog");
    dialog.classList.toggle("sw-custom-on", select.value === "custom");
    const custom = dialog.querySelector('[name="minutes_custom"]');
    custom.required = select.value === "custom";
    if (custom.required) custom.focus();
  });

  // A failed first load says so (the text comes with the placeholder); a failed
  // refresh keeps the old content. The next round tries again.
  function failed() {
    const note = placeholder();
    if (!loaded && note && note.dataset.failed) note.textContent = note.dataset.failed;
  }

  // — loading —
  async function refresh() {
    if (busy || !visible()) return;
    if (loaded && (!idle() || Date.now() - last < EVERY_MS)) return;
    if (!loaded && Date.now() - last < EVERY_MS) return; // a failed first try waits a minute
    busy = true;
    last = Date.now(); // also when it fails: no retry storm
    try {
      const response = await fetch(host.dataset.runFragment, { cache: "no-store", credentials: "same-origin" });
      if (response.status === 204) {
        host.replaceChildren(); // nothing is in dry run any more: no placeholder, no box
        loaded = true;
      } else if (response.ok) {
        const scroller = host.querySelector(".rt-scroll");
        const left = scroller ? scroller.scrollLeft : 0;
        host.innerHTML = await response.text();
        const again = host.querySelector(".rt-scroll");
        if (again) again.scrollLeft = left;
        decorate();
        loaded = true;
      } else {
        failed(); // any other answer
      }
    } catch (_e) {
      failed(); // offline or restarting
    } finally {
      busy = false;
    }
  }

  refresh();
  setInterval(refresh, 10000);
  document.addEventListener("visibilitychange", refresh);
  window.addEventListener("resize", refresh); // tabs.js sends one after switching tabs
  window.addEventListener("hashchange", refresh);
})();
