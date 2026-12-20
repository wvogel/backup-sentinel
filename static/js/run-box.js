// ── Dry-run box of the cluster page's tab "Ablauf" (Run) ─────────────────────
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
// from it here. A focused bar is scrolled into the visible part of the track.
//
// Zoom and pan: the toolbar of the fragment picks the visible span (6 h, 24 h,
// 36 h = the whole usual window, 7 d = the week, which is fetched with
// ?span=week and stays the fetched window until another span is picked) or
// zooms in and out; Ctrl/⌘ + wheel (and a
// trackpad's pinch, which the browser sends as one) zooms around the pointer,
// a plain wheel scrolls the page as before. Dragging with the mouse pans; touch
// scrolls natively (no pinch zoom of its own). Zooming widens the track column
// (--rt-track on the host, which the refresh does not replace), so the bars'
// percent positions keep working. The zoom and the time in the middle of the
// visible part are kept in this script across the refresh and tab switches; the
// zoom level also in localStorage (when it can be used).
//
// Folded rows, a failed task's log excerpt and the older jobs are <details>
// (data-keep-open): an opened one stays open across the refresh, and a whole
// log read with "Ganzes Log" (GET, admins) is put back into it. The log is the
// task's own text: it goes in with textContent only, never as markup.
(function () {
  const host = document.querySelector("[data-run-fragment]");
  if (!host) return;
  const panel = host.closest('[role="tabpanel"]');
  const EVERY_MS = 60000;
  // The hours the fetched chart covers (data-hours: 36, or 180 in the week view) and the deepest zoom (2 h; 6 h
  // of a week, so the track stays a width a browser draws).
  const windowH = () => parseFloat((chart() || {}).dataset?.hours) || 36;
  const minSpanH = () => (windowH() > 48 ? 6 : 2);
  const STEP = 1.5; // one click of + / −
  const PAD = 22; // the track's padding on each side (style.css .rt-track)
  const STORE_KEY = "bsentinel.rt-zoom";
  const WEEK_KEY = "bsentinel.rt-week";
  let last = 0; // when a request was last started, whatever came of it
  let loaded = false;
  let busy = false;

  const placeholder = () => host.querySelector(".rt-loading");
  const visible = () => !document.hidden && (!panel || !panel.hidden);
  const idle = () => !host.matches(":hover") && !host.contains(document.activeElement);

  // — zoom state: kept here, the markup is replaced by every refresh —
  const view = { zoom: 1, span: "all", centre: null, centred: false, week: false, pending: false };
  try {
    view.week = localStorage.getItem(WEEK_KEY) === "1";
    if (view.week) view.span = "week";
    const stored = parseFloat(localStorage.getItem(STORE_KEY));
    if (stored > 1) {
      view.zoom = stored;
      view.span = "";
    }
  } catch (_e) {
    /* no storage: zoom 1 */
  }
  function remember() {
    try {
      localStorage.setItem(STORE_KEY, String(view.zoom));
      localStorage.setItem(WEEK_KEY, view.week ? "1" : "");
    } catch (_e) {
      /* no storage: kept for this page only */
    }
  }

  const scroller = () => host.querySelector(".rt-scroll");
  const chart = () => host.querySelector(".rt-chart");

  // The measures of the chart in px: sticky columns, the visible track, the track at zoom 1.
  function measures() {
    const sc = scroller();
    const ch = chart();
    if (!sc || !ch || !sc.clientWidth) return null;
    const name = ch.querySelector(".rt-name");
    const caption = ch.querySelector(".rt-caption");
    const track = ch.querySelector(".rt-track") || ch.querySelector(".rt-axis");
    const nameW = name ? name.getBoundingClientRect().width : 0;
    const captionW = caption ? caption.getBoundingClientRect().width : 0;
    const rem = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
    const fixed = nameW + captionW;
    const box = ch.getBoundingClientRect();
    const tr = track ? track.getBoundingClientRect() : box;
    return {
      sc,
      ch,
      fixed,
      nameW,
      visibleW: Math.max(1, sc.clientWidth - fixed), // what the sticky columns leave of the track
      baseW: Math.max(sc.clientWidth, 44 * rem) - fixed, // the track at zoom 1 (.rt-chart min-width: 44rem)
      trackX: tr.left - box.left, // the track column's left edge in the chart
      trackW: tr.width,
    };
  }
  function maxZoom(m) {
    return Math.max(1, ((m.visibleW * windowH()) / minSpanH() + 2 * PAD) / m.baseW);
  }
  function zoomForSpan(m, hours) {
    return Math.max(1, ((m.visibleW * windowH()) / hours + 2 * PAD) / m.baseW);
  }
  // Percent of the window <-> px in the chart.
  const xOfPct = (m, pct) => m.trackX + PAD + (pct / 100) * (m.trackW - 2 * PAD);
  const pctOfX = (m, x) => ((x - m.trackX - PAD) / Math.max(1, m.trackW - 2 * PAD)) * 100;

  function centrePct(m) {
    return pctOfX(m, m.sc.scrollLeft + m.fixed + m.visibleW / 2);
  }
  function scrollToPct(m, pct, at) {
    // `at`: where in the scroller (px from its left edge) the time should sit; default the middle of the track.
    const where = at === undefined ? m.fixed + m.visibleW / 2 : at;
    m.sc.scrollLeft = Math.max(0, xOfPct(m, pct) - where);
  }

  // Applies view.zoom to the markup in place (after a refresh, a resize or a tab switch).
  function layout() {
    let m = measures();
    if (!m) return null;
    host.style.setProperty("--rt-name-w", m.nameW + "px");
    view.zoom = Math.min(Math.max(1, view.zoom), maxZoom(m));
    const zoomed = view.zoom > 1.001;
    if (zoomed) host.style.setProperty("--rt-track", Math.round(m.baseW * view.zoom) + "px");
    m.ch.classList.toggle("is-zoomed", zoomed);
    m.sc.classList.toggle("is-pannable", m.sc.scrollWidth > m.sc.clientWidth + 1);
    host.querySelectorAll("[data-rt-span]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.rtSpan === view.span)));
    const out = host.querySelector('[data-rt-zoom="out"]');
    const into = host.querySelector('[data-rt-zoom="in"]');
    if (out) out.disabled = !zoomed;
    if (into) into.disabled = view.zoom >= maxZoom(m) - 0.001;
    return measures();
  }
  function nowPct() {
    const ch = chart();
    return ch ? parseFloat(ch.dataset.now) || 0 : 0;
  }
  // Re-applies the zoom and puts the remembered time back in the middle (or "now", the first time).
  function restore() {
    const m = layout();
    if (!m) return;
    if (view.centre === null) {
      if (view.zoom > 1.001) {
        scrollToPct(m, nowPct());
        view.centred = true;
      }
    } else {
      scrollToPct(m, view.centre);
    }
    view.centre = view.zoom > 1.001 || m.sc.scrollLeft > 0 ? centrePct(m) : view.centre;
  }
  // Zooms to `zoom`, keeping the time under `at` (px from the scroller's left edge) where it is; without `at`
  // the middle stays, or "now" is centred (`toNow`).
  function zoomTo(zoom, at, toNow) {
    const before = measures();
    if (!before) return;
    const anchor = at === undefined ? before.fixed + before.visibleW / 2 : at;
    const pct = toNow ? nowPct() : pctOfX(before, before.sc.scrollLeft + anchor);
    view.zoom = zoom;
    const m = layout();
    if (!m) return;
    if (toNow) scrollToPct(m, pct);
    else scrollToPct(m, pct, anchor);
    view.centre = centrePct(m);
    remember();
  }

  // Shows the span of the pressed button: the whole fetched window, or so many hours around "now".
  function applySpan(m) {
    if (view.span === "all" || view.span === "week") zoomTo(1, undefined, false);
    else if (view.span) zoomTo(zoomForSpan(m, parseFloat(view.span)), undefined, true);
  }

  // — details kept open, whole logs kept read (by the block's key) —
  const fullLogs = new Map(); // key -> {text, note}
  function openKeys() {
    return [...host.querySelectorAll("details[data-keep-open][open]")].map((d) => d.dataset.keepOpen);
  }
  function showLog(details, entry) {
    const pre = details.querySelector(".rt-log-full");
    const msg = details.querySelector(".rt-log-msg");
    if (pre) {
      pre.textContent = entry.text;
      pre.hidden = !entry.text;
    }
    if (msg) msg.textContent = entry.note;
  }
  // — the table's pages: turned here, the page kept across the refresh —
  // The filter narrows the rows from the column heads (actions and places, several each); the pages are
  // counted over what is left. Kept in localStorage per cluster, so it survives the refresh and a reload.
  // A choice the table does not offer right now is not applied, but stays chosen until the user changes it.
  let page = 1;
  const FILTER_KEY = "bsentinel.rt-filter:" + (host.dataset.runFragment || "");
  const filter = { kinds: new Set(), places: new Set() };
  try {
    const stored = JSON.parse(localStorage.getItem(FILTER_KEY) || "{}");
    (stored.kinds || []).forEach((k) => filter.kinds.add(String(k)));
    (stored.places || []).forEach((p) => filter.places.add(String(p)));
  } catch (_e) {
    /* no storage or not ours: no filter */
  }
  function rememberFilter() {
    try {
      localStorage.setItem(FILTER_KEY, JSON.stringify({ kinds: [...filter.kinds], places: [...filter.places] }));
    } catch (_e) {
      /* no storage: kept in this page only */
    }
  }
  // A row's places are its "Ort" cell: the ends of a sync stand there joined by an arrow.
  function placesOf(row) {
    const cell = row.querySelector(".rt-where");
    return cell ? cell.textContent.split(" → ").map((p) => p.trim()) : [];
  }
  function showPage() {
    const table = host.querySelector(".rt-rows");
    if (!table) return;
    const buttons = [...host.querySelectorAll("[data-rt-kind]")];
    const boxes = [...host.querySelectorAll("[data-rt-place]")];
    const kinds = new Set(buttons.map((b) => b.dataset.rtKind).filter((k) => filter.kinds.has(k)));
    const places = new Set(boxes.map((b) => b.value).filter((p) => filter.places.has(p)));
    buttons.forEach((b) => {
      b.checked = kinds.has(b.dataset.rtKind);
    });
    boxes.forEach((b) => {
      b.checked = places.has(b.value);
    });
    host.querySelectorAll("[data-rt-cf]").forEach((head) => {
      head.classList.toggle("active", (head.dataset.rtCf === "kinds" ? kinds : places).size > 0);
    });

    const per = Number((table.closest("[data-rt-per]") || table).dataset.rtPer) || 20;
    const rows = [...table.querySelectorAll("tr[data-page]")];
    const shown = rows.filter(
      (row) =>
        (!kinds.size || kinds.has(row.dataset.kind)) && (!places.size || placesOf(row).some((p) => places.has(p)))
    );
    const pages = Math.max(1, Math.ceil(shown.length / per));
    page = Math.min(Math.max(1, page), pages);
    rows.forEach((row) => {
      row.hidden = true;
    });
    shown.slice((page - 1) * per, page * per).forEach((row) => {
      row.hidden = false;
    });
    const none = host.querySelector(".rt-filter-none");
    if (none) none.hidden = shown.length > 0;
    const pager = host.querySelector("[data-rt-pages]");
    if (!pager) return;
    pager.hidden = pages <= 1;
    pager.querySelector("[data-rt-page-now]").textContent = String(page);
    const total = pager.querySelector("[data-rt-page-total]");
    if (total) total.textContent = String(pages);
    pager.querySelector('[data-rt-page="prev"]').disabled = page <= 1;
    pager.querySelector('[data-rt-page="next"]').disabled = page >= pages;
  }
  // A head's list is a popover (top layer; a click outside and Escape close it): placed under its head
  // when it opens and kept there while the page moves (a choice shortens the table, which scrolls the
  // page); closed once its head has left the window.
  function openMenus() {
    return [...host.querySelectorAll(".rt-cf-menu")].filter((m) => m.matches(":popover-open"));
  }
  function placeMenu(menu) {
    const head = host.querySelector(`[popovertarget="${menu.id}"]`);
    const at = head && head.getBoundingClientRect();
    if (!at || at.bottom < 0 || at.top > window.innerHeight) {
      if (menu.matches(":popover-open")) menu.hidePopover();
      return;
    }
    menu.style.left = Math.max(4, Math.min(at.left, window.innerWidth - menu.offsetWidth - 4)) + "px";
    menu.style.top = at.bottom + 4 + "px";
    menu.style.maxHeight = Math.max(120, window.innerHeight - at.bottom - 12) + "px"; // long lists scroll
  }
  host.addEventListener(
    "toggle",
    (event) => {
      const menu = event.target;
      if (menu.matches && menu.matches(".rt-cf-menu") && event.newState === "open") placeMenu(menu);
    },
    true
  );
  window.addEventListener(
    "scroll",
    (event) => {
      const t = event.target;
      if (t && t.closest && t.closest(".rt-cf-menu")) return; // the list's own scrolling
      openMenus().forEach(placeMenu);
    },
    { passive: true, capture: true }
  );
  window.addEventListener("resize", () => openMenus().forEach(placeMenu));
  function reopen(keys) {
    host.querySelectorAll("details[data-keep-open]").forEach((d) => {
      if (keys.includes(d.dataset.keepOpen)) d.open = true;
      const entry = fullLogs.get(d.dataset.keepOpen);
      if (entry) showLog(d, entry);
    });
  }
  async function loadLog(button) {
    const details = button.closest("details[data-keep-open]");
    if (!details || button.disabled) return;
    const key = details.dataset.keepOpen;
    button.disabled = true;
    showLog(details, { text: "", note: button.dataset.loading || "" });
    let entry;
    try {
      const response = await fetch(button.dataset.rtLog, { cache: "no-store", credentials: "same-origin" });
      if (response.ok) {
        const text = await response.text();
        entry = { text, note: response.headers.get("X-Log-Truncated") ? button.dataset.truncated || "" : "" };
      } else {
        entry = { text: "", note: button.dataset.gone || "" };
      }
    } catch (_e) {
      entry = { text: "", note: button.dataset.gone || "" };
    }
    fullLogs.set(key, entry);
    // the refresh may have replaced the block meanwhile: write into the one shown now
    const now = [...host.querySelectorAll("details[data-keep-open]")].find((d) => d.dataset.keepOpen === key);
    if (now) showLog(now, entry);
    const again = now && now.querySelector("[data-rt-log]");
    if (again) again.disabled = false;
  }

  host.addEventListener("click", (event) => {
    const logButton = event.target.closest && event.target.closest("[data-rt-log]");
    if (logButton && host.contains(logButton)) {
      loadLog(logButton);
      return;
    }
    const turn = event.target.closest && event.target.closest("[data-rt-page]");
    if (turn && host.contains(turn)) {
      page += turn.dataset.rtPage === "next" ? 1 : -1;
      showPage();
      return;
    }
    const button = event.target.closest && event.target.closest("[data-rt-span], [data-rt-zoom]");
    if (!button || !host.contains(button)) return;
    const m = measures();
    if (!m) return;
    if (button.dataset.rtSpan) {
      view.span = button.dataset.rtSpan;
      const week = view.span === "week";
      if (week !== view.week) {
        // another window: fetch it, then show the span (a percent of the old window says nothing in the new one)
        view.week = week;
        view.zoom = 1;
        view.centre = null;
        view.centred = false;
        view.pending = true;
        remember();
        layout();
        refresh(true);
        return;
      }
      applySpan(m);
      return;
    }
    const first = view.zoom <= 1.001; // the first zoom-in centres on "now"
    view.span = "";
    const zoom = button.dataset.rtZoom === "in" ? view.zoom * STEP : view.zoom / STEP;
    if (zoom <= 1.001) view.span = view.week ? "week" : "all";
    zoomTo(zoom <= 1.001 ? 1 : zoom, undefined, first && zoom > 1.001 && !view.centred);
    if (first) view.centred = true;
  });

  host.addEventListener("change", (event) => {
    const box = event.target.closest && event.target.closest("[data-rt-place], [data-rt-kind]");
    if (!box || !host.contains(box)) return;
    const chosen = box.dataset.rtKind ? filter.kinds : filter.places;
    const value = box.dataset.rtKind || box.value;
    if (box.checked) chosen.add(value);
    else chosen.delete(value);
    page = 1;
    rememberFilter();
    showPage();
    openMenus().forEach(placeMenu);
  });

  // Ctrl/⌘ + wheel zooms around the pointer; a plain wheel is left to the page.
  host.addEventListener(
    "wheel",
    (event) => {
      if (!(event.ctrlKey || event.metaKey)) return;
      const sc = event.target.closest && event.target.closest(".rt-scroll");
      if (!sc || !host.contains(sc)) return;
      event.preventDefault();
      const delta = event.deltaMode === 1 ? event.deltaY * 16 : event.deltaY;
      const zoom = view.zoom * Math.exp(-delta * 0.002);
      view.span = zoom <= 1.001 ? "all" : "";
      zoomTo(zoom <= 1.001 ? 1 : zoom, event.clientX - sc.getBoundingClientRect().left, false);
    },
    { passive: false }
  );

  // Dragging with the mouse pans (touch and pen scroll natively).
  let drag = null;
  host.addEventListener("pointerdown", (event) => {
    if (event.pointerType !== "mouse" || event.button !== 0) return;
    const sc = event.target.closest && event.target.closest(".rt-scroll");
    if (!sc || !host.contains(sc) || sc.scrollWidth <= sc.clientWidth + 1) return;
    drag = { sc, x: event.clientX, left: sc.scrollLeft, moved: false, id: event.pointerId };
  });
  host.addEventListener("pointermove", (event) => {
    if (!drag || event.pointerId !== drag.id) return;
    const dx = event.clientX - drag.x;
    if (!drag.moved && Math.abs(dx) < 4) return;
    if (!drag.moved) {
      drag.moved = true;
      drag.sc.classList.add("is-dragging");
      try {
        drag.sc.setPointerCapture(drag.id);
      } catch (_e) {
        /* the pointer is gone */
      }
    }
    drag.sc.scrollLeft = drag.left - dx;
  });
  function endDrag(event) {
    if (!drag || (event && event.pointerId !== drag.id)) return;
    if (drag.moved) {
      drag.sc.classList.remove("is-dragging");
      // the click that ends a drag selects nothing
      const swallow = (e) => {
        e.stopPropagation();
        e.preventDefault();
      };
      window.addEventListener("click", swallow, { capture: true, once: true });
      setTimeout(() => window.removeEventListener("click", swallow, { capture: true }), 0);
    }
    drag = null;
  }
  host.addEventListener("pointerup", endDrag);
  host.addEventListener("pointercancel", endDrag);

  // The time in the middle is remembered as the user scrolls (not while hidden: the scroller measures 0 then).
  host.addEventListener(
    "scroll",
    (event) => {
      if (!event.target.classList || !event.target.classList.contains("rt-scroll") || !visible()) return;
      const m = measures();
      if (m) view.centre = centrePct(m);
    },
    { capture: true, passive: true }
  );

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
  // A focused bar is brought into the part of the track the sticky columns leave visible.
  function reveal(bar) {
    const m = measures();
    if (!m) return;
    const sc = m.sc.getBoundingClientRect();
    const r = bar.getBoundingClientRect();
    const left = sc.left + m.fixed + 8;
    const right = sc.right - 8;
    if (r.left < left) m.sc.scrollLeft -= left - r.left;
    else if (r.right > right) m.sc.scrollLeft += Math.min(r.right - right, r.left - left);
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
      to.focus({ preventScroll: true });
      reveal(to);
    }
  });
  host.addEventListener("focusin", (event) => {
    const bar = event.target.closest && event.target.closest(".rt-lane .rt-bar");
    if (bar) {
      stop(bar);
      reveal(bar);
    }
  });

  // A failed first load says so (the text comes with the placeholder); a failed
  // refresh keeps the old content. The next round tries again.
  function failed() {
    const note = placeholder();
    if (!loaded && note && note.dataset.failed) note.textContent = note.dataset.failed;
  }

  // — loading —
  // `force`: a span button asked for another window - now, whatever the pointer is on.
  async function refresh(force) {
    if (busy || !visible()) return;
    if (force !== true && loaded && (!idle() || Date.now() - last < EVERY_MS)) return;
    if (force !== true && !loaded && Date.now() - last < EVERY_MS) return; // a failed first try waits a minute
    busy = true;
    last = Date.now(); // also when it fails: no retry storm
    try {
      const url = host.dataset.runFragment + (view.week ? "?span=week" : "");
      const response = await fetch(url, { cache: "no-store", credentials: "same-origin" });
      if (response.status === 204) {
        host.replaceChildren(); // nothing is in dry run any more: no placeholder, no box
        loaded = true;
      } else if (response.ok) {
        const m = measures();
        if (m && visible() && !view.pending) view.centre = centrePct(m); // the time in the middle, not the scroll offset
        const keys = openKeys();
        host.innerHTML = await response.text();
        reopen(keys);
        showPage();
        decorate();
        restore();
        if (view.pending) {
          view.pending = false;
          const fresh = measures();
          if (fresh) applySpan(fresh);
        }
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

  // A resize (also the one tabs.js sends after switching tabs) re-measures and keeps the time in the middle.
  function resized() {
    if (loaded && visible()) restore();
    refresh();
  }

  refresh();
  setInterval(refresh, 10000);
  document.addEventListener("visibilitychange", refresh);
  window.addEventListener("resize", resized);
  window.addEventListener("hashchange", resized);
})();
