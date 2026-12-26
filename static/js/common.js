// ── Shared utilities ──────────────────────────────────────────────────────────

// ── A page never runs old scripts against a new server ───────────────────────
// Scripts and styles are linked with the build's version, so a page that is loaded gets the current ones.
// A page left open across a deploy keeps the old ones, while its polls are answered by the new build. Every
// answer names the build (X-Assets-Version); when it is not the one this page was made by, the page loads
// anew: at once, or as soon as nobody is typing and no dialog is open. Once per build, so it cannot loop.
(function () {
  const mine = document.documentElement.dataset.assets;
  if (!mine || !window.fetch) return;
  let wanted = "";
  function busy() {
    const el = document.activeElement;
    const typing = el && (el.tagName === "TEXTAREA" || el.tagName === "SELECT" || el.isContentEditable ||
      (el.tagName === "INPUT" && !["checkbox", "radio", "button", "submit"].includes(el.type)));
    return typing || !!document.querySelector("dialog[open]");
  }
  function renew() {
    if (!wanted) return;
    if (busy()) { setTimeout(renew, 2000); return; }
    try {
      if (sessionStorage.getItem("bs.renewed") === wanted) return;
      sessionStorage.setItem("bs.renewed", wanted);
    } catch (e) { /* no storage: reload once per page life (wanted is cleared below) */ }
    wanted = "";
    location.reload();
  }
  const plain = window.fetch.bind(window);
  window.fetch = async function (...args) {
    const res = await plain(...args);
    try {
      const theirs = res.headers.get("X-Assets-Version");
      if (theirs && theirs !== mine && !wanted && new URL(res.url, location.href).origin === location.origin) {
        wanted = theirs;
        setTimeout(renew, 0);
      }
    } catch (e) { /* an opaque or odd answer says nothing about the build */ }
    return res;
  };
})();

// ── Values from the data as styles ───────────────────────────────────────────
// The Content-Security-Policy forbids style attributes, so the server writes a
// bar's width or a ring's percentage as data-css-* and this sets it — on load
// and for everything inserted later (fragments, rebuilt rows).
const DATA_CSS = {
  cssWidth: (el, v) => { el.style.width = v + "%"; },
  cssP: (el, v) => el.style.setProperty("--p", v),
  cssPct: (el, v) => el.style.setProperty("--pct", v),
  cssFill: (el, v) => el.style.setProperty("--fill", v + "%"),
  cssFlex: (el, v) => { el.style.flex = v; },
  // Progress of a verify / garbage collection around a datastore's ring.
  cssVerify: (el, v) => el.style.setProperty("--pv", v),
  cssGc: (el, v) => el.style.setProperty("--pg", v),
};
const DATA_CSS_SELECTOR = 
  "[data-css-width],[data-css-p],[data-css-pct],[data-css-fill],[data-css-flex],[data-css-verify],[data-css-gc]";
function applyDataCss(root) {
  const els = [...root.querySelectorAll(DATA_CSS_SELECTOR)];
  if (root.matches && root.matches(DATA_CSS_SELECTOR)) els.push(root);
  for (const el of els) {
    for (const [key, set] of Object.entries(DATA_CSS)) {
      const value = el.dataset[key];
      if (value !== undefined && /^[0-9.]+$/.test(value)) set(el, value);
    }
  }
}
applyDataCss(document);

// Run `fn` now, or as soon as someone looks at the page again: a tab in the
// background asks the server (and through it PVE and PBS) nothing.
function whenVisible(fn) {
  if (!document.hidden) {
    fn();
    return;
  }
  document.addEventListener("visibilitychange", function wake() {
    if (document.hidden) return;
    document.removeEventListener("visibilitychange", wake);
    fn();
  });
}
window.whenVisible = whenVisible;
new MutationObserver((mutations) => {
  for (const mutation of mutations) {
    for (const node of mutation.addedNodes) {
      if (node.nodeType === 1) applyDataCss(node);
    }
  }
}).observe(document.documentElement, { childList: true, subtree: true });

// ── Small behaviours that used to be inline handlers ─────────────────────────
// A filter that applies as soon as it is chosen.
document.addEventListener("change", (event) => {
  const el = event.target;
  if (!el.form || !el.classList) return;
  if (el.classList.contains("js-autosubmit")) el.form.submit();
});
// Confirm dialogs: data-open-dialog="<id>" opens, data-close-dialog closes.
document.addEventListener("click", (event) => {
  const opener = event.target.closest("[data-open-dialog]");
  if (opener) {
    const dialog = document.getElementById(opener.dataset.openDialog);
    if (dialog) dialog.showModal();
    return;
  }
  const closer = event.target.closest("[data-close-dialog]");
  if (closer) closer.closest("dialog").close();
});
// Notifications: a click on a row shows its details.
document.querySelectorAll(".notification-row").forEach((row) => {
  row.addEventListener("click", () => {
    const detail = document.querySelector(
      '.notification-detail-row[data-detail-for="' + row.dataset.notificationId + '"]',
    );
    if (!detail) return;
    detail.classList.toggle("hidden");
    row.classList.toggle("notification-row-expanded");
  });
});
// Dashboard: one tile width for every row (restore box and clusters), the widest tile's.
(function () {
  if (!document.querySelector(".js-equal-stats")) return;
  const root = document.documentElement;
  function equalize() {
    root.style.removeProperty("--stat-w");
    let w = 0;
    document.querySelectorAll(".cluster-row-stats > *").forEach((el) => {
      w = Math.max(w, el.getBoundingClientRect().width);
    });
    if (w) root.style.setProperty("--stat-w", Math.ceil(w) + "px");
  }
  equalize();
  if (document.fonts) document.fonts.ready.then(equalize);
  window.addEventListener("resize", equalize);
})();

// ── Animations follow the clock ───────────────────────────────────────────────
// Every endless animation stands where the wall clock says (time since the
// epoch modulo its period), not where its element happened to be created:
// a redraw, a rebuilt tile or a reload continues it instead of restarting it.
function syncAnimations() {
  if (!document.getAnimations) return;
  const now = Date.now();
  for (const anim of document.getAnimations()) {
    if (anim.playState !== "running" || !anim.effect) continue;
    const timing = anim.effect.getComputedTiming();
    if (timing.iterations !== Infinity || !(timing.duration > 0)) continue;
    const period = timing.duration * (String(timing.direction).startsWith("alternate") ? 2 : 1);
    anim.currentTime = (now % period) + timing.delay;
  }
}
document.addEventListener("DOMContentLoaded", syncAnimations);
// Anything started elsewhere (a class switched on later) falls in step too.
document.addEventListener("animationstart", syncAnimations);

// ── Status messages ─────────────────────────────────────────────────────────
// A result is said by a small card in the lower right corner (a toast): a green ✓ when ok, a red ✗
// otherwise. It covers nothing and locks nothing; a thin line runs out while it stays. With durationMs 0,
// and whenever something failed, it stays until closed (its ×, Escape): a result that needs reading.
// A message outlives the reload that often follows it: it is kept for its remaining time and shown again
// on the next page.
const TOAST_KEY = "bsentinel-toast";
function toastPart(cls, text) {
  const node = document.createElement("div");
  node.className = cls;
  if (text) node.textContent = text;
  return node;
}
function toastHost() {
  let host = document.getElementById("toasts");
  if (!host) {
    host = document.createElement("div");
    host.id = "toasts";
    host.className = "toasts";
    host.setAttribute("aria-live", "polite");
    document.body.appendChild(host);
  }
  return host;
}
function hideStatusLightbox(toast) {
  const list = toast ? [toast] : Array.from(document.querySelectorAll("#toasts .toast"));
  for (const item of list) {
    clearTimeout(item._hideTimer);
    item.classList.add("is-leaving");
    setTimeout(() => item.remove(), 220);
  }
  try { sessionStorage.removeItem(TOAST_KEY); } catch { /* private mode */ }
}
function showStatusLightbox(ok, title, msg, durationMs = 2600, carried = false) {
  const sticky = !ok || !(durationMs > 0);
  const toast = toastPart("toast" + (ok ? "" : " is-bad") + (sticky ? " is-sticky" : ""));
  toast.setAttribute("role", ok ? "status" : "alert");
  const icon = toastPart("toast-icon", ok ? "✓" : "✗");
  icon.setAttribute("aria-hidden", "true");
  const text = toastPart("toast-text");
  text.append(toastPart("toast-title", title));
  if (msg) text.append(toastPart("toast-msg", msg));
  toast.append(icon, text);
  if (sticky) {
    const close = document.createElement("button");
    close.type = "button";
    close.className = "toast-close";
    close.textContent = "×";
    close.setAttribute("aria-label", T("common.close"));
    close.addEventListener("click", () => hideStatusLightbox(toast));
    toast.append(close);
  } else {
    const run = toastPart("toast-run");
    run.style.setProperty("--toast-time", durationMs + "ms");
    toast.append(run);
    toast._hideTimer = setTimeout(() => hideStatusLightbox(toast), durationMs);
  }
  toastHost().append(toast);
  if (!carried) {
    try {
      sessionStorage.setItem(TOAST_KEY, JSON.stringify({ ok, title, msg, sticky, until: Date.now() + (sticky ? 60000 : durationMs) }));
    } catch { /* private mode */ }
  }
}
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && document.querySelector("#toasts .toast.is-sticky")) hideStatusLightbox();
});
document.addEventListener("DOMContentLoaded", () => {
  let kept = null;
  try { kept = JSON.parse(sessionStorage.getItem(TOAST_KEY) || "null"); } catch { /* private mode */ }
  if (!kept) return;
  const left = kept.until - Date.now();
  if (left > 400) showStatusLightbox(kept.ok, kept.title, kept.msg, kept.sticky ? 0 : left, true);
  else { try { sessionStorage.removeItem(TOAST_KEY); } catch { /* private mode */ } }
});

function showSuccessLightbox(title, msg, durationMs = 3200) {
  showStatusLightbox(true, title, msg, durationMs);
}

async function copyText(targetId, button) {
  const target = document.getElementById(targetId);
  if (!target) return;

  const text = target.textContent || "";
  try {
    await navigator.clipboard.writeText(text);
    const label = button.querySelector("span:last-child");
    if (!label) return;
    const previous = label.textContent;
    label.textContent = T('js.copied');
    window.setTimeout(() => { label.textContent = previous; }, 1500);
  } catch {
    window.alert(T('js.copy_failed'));
  }
}

// ── Topbar height → --topbar-h (sticky elements sit right below it) ─────────
(function () {
  const topbar = document.querySelector(".topbar");
  if (!topbar) return;
  const update = () =>
    document.documentElement.style.setProperty("--topbar-h", topbar.getBoundingClientRect().height + "px");
  update();
  window.addEventListener("resize", update);
})();

// ── Drag-to-reorder table rows (tbody[data-reorder]) ──────────────────────────
// Rows carry hidden inputs; the form submits them in DOM order, so reordering
// the rows reorders the saved sequence. No library — plain HTML5 drag events.
(function () {
  function initReorder(tbody) {
    let dragged = null;
    tbody.addEventListener("dragstart", (e) => {
      const row = e.target.closest("tr[draggable='true']");
      if (!row) return;
      dragged = row;
      row.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
    });
    tbody.addEventListener("dragend", () => {
      if (dragged) dragged.classList.remove("dragging");
      dragged = null;
      if (tbody.hasAttribute("data-autosave") && typeof saveTargetStorages === "function") saveTargetStorages(tbody);
      if (tbody.hasAttribute("data-reorder-url")) saveQueueOrder(tbody);
    });
    tbody.addEventListener("dragover", (e) => {
      if (!dragged) return;
      const row = e.target.closest("tr[draggable='true']");
      e.preventDefault();
      if (!row || row === dragged) return;
      const rect = row.getBoundingClientRect();
      const after = e.clientY - rect.top > rect.height / 2;
      tbody.insertBefore(dragged, after ? row.nextSibling : row);
    });
  }
  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("tbody[data-reorder]").forEach(initReorder);
  });
})();

// ── Generic confirm modal ─────────────────────────────────────────────────────
// Returns a Promise<{ok, suppress}>. `suppressLabel`, when given, adds a
// "don't warn again today" checkbox.
function confirmModal(opts) {
  return new Promise((resolve) => {
    const overlay = document.createElement("div");
    overlay.className = "lightbox-overlay confirm-overlay";
    const box = document.createElement("div");
    box.className = "lightbox-box confirm-box";
    const h = document.createElement("h3");
    h.textContent = opts.title || "";
    const p = document.createElement("p");
    p.textContent = opts.body || "";
    box.append(h, p);
    let suppressCb = null;
    if (opts.suppressLabel) {
      const lbl = document.createElement("label");
      lbl.className = "checkbox-label confirm-suppress";
      suppressCb = document.createElement("input");
      suppressCb.type = "checkbox";
      lbl.append(suppressCb, document.createTextNode(" " + opts.suppressLabel));
      box.append(lbl);
    }
    const actions = document.createElement("div");
    actions.className = "lightbox-actions";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.className = "button-secondary";
    cancel.textContent = opts.cancelLabel || "Cancel";
    const ok = document.createElement("button");
    ok.type = "button";
    ok.className = "button-primary";
    ok.textContent = opts.confirmLabel || "OK";
    actions.append(cancel, ok);
    box.append(actions);
    overlay.append(box);
    document.body.append(overlay);
    const done = (result) => {
      overlay.remove();
      resolve(result);
    };
    cancel.addEventListener("click", () => done({ ok: false }));
    ok.addEventListener("click", () => done({ ok: true, suppress: !!(suppressCb && suppressCb.checked) }));
    overlay.addEventListener("click", (ev) => {
      if (ev.target === overlay) done({ ok: false });
    });
  });
}

// ── Two-step confirm on submit buttons (.js-confirm-submit) ────────────────────
// First click arms (shows data-confirm-text); a second click within 4s submits.
document.addEventListener(
  "click",
  (e) => {
    const btn = e.target.closest(".js-confirm-submit");
    if (!btn) return;
    if (btn.dataset.armed === "1") {
      if (btn.classList.contains("js-ajax-submit")) ajaxSubmit(e, btn);
      return; // armed → let the submit through
    }
    e.preventDefault();
    const label = btn.querySelector(".js-confirm-label") || btn;
    if (!btn.dataset.orig) btn.dataset.orig = label.textContent;
    label.textContent = btn.dataset.confirmText || T("js.confirm");
    btn.classList.add("is-armed");
    btn.dataset.armed = "1";
    clearTimeout(btn._armTimer);
    btn._armTimer = setTimeout(() => {
      btn.dataset.armed = "";
      btn.classList.remove("is-armed");
      label.textContent = btn.dataset.orig;
    }, 4000);
  },
  true,
);

// A confirmed .js-ajax-submit button posts its form in the background and shows
// the outcome in the status lightbox — the page (and an open panel) stays put.
const AJAX_ERRORS = {
  not_restorable: "restore.err_not_restorable",
  host: "restore.err_host",
};
function ajaxSubmit(e, btn) {
  e.preventDefault();
  clearTimeout(btn._armTimer);
  btn.dataset.armed = "";
  btn.classList.remove("is-armed");
  const label = btn.querySelector(".js-confirm-label") || btn;
  if (btn.dataset.orig) label.textContent = btn.dataset.orig;
  btn.disabled = true;
  const body = new FormData(btn.form);
  body.set("ajax", "1");
  fetch(btn.formAction, { method: "POST", body })
    .then((r) => r.json())
    .then((res) => {
      if (res.ok) {
        showStatusLightbox(true, T(btn.dataset.successText || "restore.saved"), "", 1600);
        // Show the queued state in the VM list right away (no reload needed).
        const state = btn.dataset.runState && document.getElementById(btn.dataset.runState);
        if (state && !state.classList.contains("run-running")) state.classList.add("run-queued");
      }
      else showStatusLightbox(false, T("restore.err_generic"), T(AJAX_ERRORS[res.error] || ""), 4000);
    })
    .catch(() => showStatusLightbox(false, T("restore.err_generic"), "", 4000))
    .finally(() => {
      btn.disabled = false;
    });
}

// ── Confirm-on-submit forms (.js-confirm-form): a styled lightbox, not alert() ─
// The form carries data-confirm-title / data-confirm-body / data-confirm-ok.
document.addEventListener("submit", (e) => {
  const form = e.target.closest(".js-confirm-form");
  if (!form || form.dataset.confirmed === "1") return;
  e.preventDefault();
  confirmModal({
    title: form.dataset.confirmTitle || "",
    body: form.dataset.confirmBody || T("js.confirm"),
    confirmLabel: form.dataset.confirmOk || T("common.confirm"),
    cancelLabel: T("common.cancel"),
  }).then((res) => {
    if (res.ok) {
      form.dataset.confirmed = "1";
      form.submit();
    }
  });
});

// ── Auto-save forms (.js-autosave-form): every change persists at once ────────
function autoSaveForm(form) {
  if (!form) return;
  fetch(form.getAttribute("action"), { method: "POST", body: new FormData(form) })
    .then((r) => {
      if (r.ok) showStatusLightbox(true, T("restore.saved"), "", 1000);
    })
    .catch(() => {});
}
document.addEventListener("change", (e) => {
  const form = e.target.closest(".js-autosave-form");
  if (!form) return;
  // "keep VM on failure": when switched ON, the confirm handler below saves it
  // after confirmation; any other change (incl. switching it OFF) saves now.
  if (e.target.hasAttribute("data-confirm-hold") && e.target.checked) return;
  autoSaveForm(form);
});

// ── Hold-on-failure: warn (debug only) when enabling, unless suppressed today ──
document.addEventListener("change", async (e) => {
  const cb = e.target;
  if (!(cb instanceof HTMLInputElement) || !cb.hasAttribute("data-confirm-hold") || !cb.checked) return;
  const today = new Date().toISOString().slice(0, 10);
  let suppressed = null;
  try {
    suppressed = localStorage.getItem("holdWarnSuppressed");
  } catch {}
  const proceed = (confirmed) => {
    if (!confirmed) return;
    cb.checked = true;
    autoSaveForm(cb.closest(".js-autosave-form"));
  };
  if (suppressed === today) {
    proceed(true);
    return;
  }
  cb.checked = false; // hold until confirmed
  const res = await confirmModal({
    title: T("restore.hold_confirm_title"),
    body: T("restore.hold_confirm_body"),
    confirmLabel: T("common.confirm"),
    cancelLabel: T("common.cancel"),
    suppressLabel: T("restore.hold_confirm_suppress"),
  });
  if (res.ok && res.suppress) {
    try {
      localStorage.setItem("holdWarnSuppressed", today);
    } catch {}
  }
  proceed(res.ok);
});

// ── Live disk-class icon in the restore storage table ─────────────────────────
// Changing the disk-class dropdown swaps the icon (shape + colour) immediately.
(function () {
  const WRAP = (inner) =>
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' +
    inner +
    "</svg>";
  const SSD = WRAP('<rect x="4" y="6" width="16" height="12" rx="2"/><line x1="8" y1="10" x2="8" y2="14"/><line x1="12" y1="10" x2="12" y2="14"/><line x1="16" y1="10" x2="16" y2="14"/>');
  const HDD = WRAP('<ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v12c0 1.7 3.6 3 8 3s8-1.3 8-3V6"/><path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>');
  const META = {
    "enterprise-ssd": ["disk-green", SSD],
    "standard-ssd": ["disk-blue", SSD],
    "sas-hdd": ["disk-green", HDD],
    "sata-hdd": ["disk-blue", HDD],
  };
  document.addEventListener("change", (e) => {
    const sel = e.target.closest(".js-disk-class");
    if (!sel) return;
    const icon = sel.closest("tr")?.querySelector(".disk-icon");
    const meta = META[sel.value];
    if (!icon || !meta) return;
    icon.className = "disk-icon " + meta[0];
    icon.innerHTML = meta[1];
    icon.setAttribute("data-tooltip", T("restore.class_" + sel.value));
  });
})();

// ── Auto-save the restore target-storage table (tbody[data-autosave]) ─────────
// Toggling a target, changing a disk class, or reordering saves immediately via
// fetch — no page reload, no bottom "Speichern".
function saveTargetStorages(tbody) {
  const url = tbody.getAttribute("data-autosave");
  if (!url) return;
  const fd = new FormData();
  tbody.querySelectorAll("tr").forEach((tr) => {
    const name = tr.querySelector("input[name='ts_name']")?.value;
    if (!name) return;
    fd.append("ts_name", name);
    fd.append("ts_class", tr.querySelector("select[name='ts_class']")?.value || "standard-ssd");
    if (tr.querySelector("input[name='ts_use']")?.checked) fd.append("ts_use", name);
  });
  fetch(url, { method: "POST", body: fd })
    .then((r) => {
      if (r.ok) showStatusLightbox(true, T("restore.saved"), "", 1100);
    })
    .catch(() => {});
}
// A storage the host no longer has: its row goes, and the list is saved without it.
document.addEventListener("click", (e) => {
  const btn = e.target.closest(".js-store-remove");
  const tbody = btn && btn.closest("tbody[data-autosave]");
  if (!tbody) return;
  btn.closest("tr").remove();
  saveTargetStorages(tbody);
});
document.addEventListener("change", (e) => {
  const tbody = e.target.closest("tbody[data-autosave]");
  if (tbody && (e.target.name === "ts_use" || e.target.name === "ts_class")) saveTargetStorages(tbody);
});

// ── Persist the restore queue order after a drag (tbody[data-reorder-url]) ────
// Only the queued rows are draggable; POST their run ids in the new DOM order so
// the reorder applies immediately — no "save".
function saveQueueOrder(tbody) {
  const url = tbody.getAttribute("data-reorder-url");
  if (!url) return;
  const fd = new FormData();
  tbody.querySelectorAll("tr[draggable='true'][data-run-id]").forEach((tr) => {
    fd.append("order", tr.getAttribute("data-run-id"));
  });
  fetch(url, { method: "POST", body: fd }).catch(() => {});
}

// Expose globally for other modules
window.showSuccessLightbox = showSuccessLightbox;
window.showStatusLightbox = showStatusLightbox;
window.confirmModal = confirmModal;
window.copyText = copyText;

// ── Instant tooltips for [data-tooltip] (replaces the native title delay) ──
(function () {
  const tip = document.createElement("div");
  tip.className = "tooltip-float";
  tip.hidden = true;
  tip.setAttribute("role", "tooltip");
  let current = null;

  // The text is laid out, not just printed: several lines get a headline (the first line, unless it is itself
  // a "Label: value" pair, a bullet or an address), "Label: value" lines stand as an aligned pair, "• item"
  // lines as a list, an address in monospace, and the last short line of a link's or button's tooltip as the
  // hint what a click does. One line of several " · "-separated pairs is laid out as those pairs.
  // `head`: force the first line as the headline (`data-tooltip-head` on the element or above).
  const PAIR = /^([^:·]{1,32}):\s+(\S.*)$/;
  const BULLET = /^[\s\u2003]*•\s*(.*)$/;
  const ADDRESS = /^https?:\/\/\S+$/;
  const WORDS = [
    ["tip-ok", /(^|[^\p{L}\p{N}])(ok|erfolgreich|successful|passed|bestanden|aktuell|up to date|✓)(?![\p{L}\p{N}])/iu],
    ["tip-bad", /(^|[^\p{L}\p{N}])(fehlgeschlagen|failed|fehler|error|refused|kritisch|critical|✗)(?![\p{L}\p{N}])/iu],
    ["tip-warn", /(^|[^\p{L}\p{N}])(nie|never|überfällig|overdue|veraltet|stale|warnung|warning)(?![\p{L}\p{N}])/iu],
  ];
  const el = (cls, text) => {
    const node = document.createElement("span");
    node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  // A pair has a short label and a value that is no sentence (`limit`: its longest value).
  const pairOf = (line, limit = 90) => {
    const m = !ADDRESS.test(line) && line.match(PAIR);
    return m && m[1].trim().split(/\s+/).length <= 4 && m[2].length <= limit ? m : null;
  };
  // A status word in its colour, the rest as it is.
  function coloured(node, text) {
    const hit = WORDS.map(([cls, re]) => [cls, text.match(re)]).find(([, m]) => m);
    if (!hit) return node.append(text);
    const [cls, m] = hit;
    const at = m.index + m[1].length;
    node.append(text.slice(0, at), el(cls, m[2]), text.slice(at + m[2].length));
  }
  // A value: its " · " parts set apart, a status word in its colour.
  // A value may open with a meter, "⟦42 run⟧": a bar filled to that share, in the colour of its state
  // (ok, run, bad; none = not begun).
  // "⟦68+9 ok⟧": a second share on top of the first, dimmed (what would come on top: a node's guests that do not run).
  const METER = /^⟦(\d{1,3}|\?)(?:\+(\d{1,3}))?(?: (ok|run|bad|warn))?⟧\s*/;
  // A part "⟦dim⟧+12" stands dimmed, like the dimmed share of its meter.
  const DIM = "⟦dim⟧";
  // `cols`: a row of a section - meter and parts each in a column of their own, so the rows line up
  // (a fourth part and what follows share the last column).
  const COLS = 3;
  // "⟦head⟧ Size · Data": what the first columns of the rows below hold, above them and set back.
  const HEAD = "⟦head⟧ ";
  function heads(text) {
    const node = el("tip-v is-cols");
    node.append(el("tip-col is-head"));
    text.split(" · ").forEach((part) => node.append(el("tip-col is-head", part)));
    return node;
  }
  function value(text, cols) {
    const node = el("tip-v");
    const meter = text.match(METER);
    if (meter) {
      const bar = el("tip-meter");
      const fill = document.createElement("i");
      bar.dataset.state = meter[3] || "open";
      // "?": at work, how far is not known - the whole bar moves, dimmed.
      if (meter[1] === "?") bar.classList.add("is-unknown");
      fill.style.width = meter[1] === "?" ? "100%" : Math.min(100, Number(meter[1])) + "%";
      bar.append(fill);
      if (meter[2] && meter[1] !== "?") {
        const more = document.createElement("i");
        more.className = "is-more";
        more.style.width = Math.min(100 - Math.min(100, Number(meter[1])), Number(meter[2])) + "%";
        bar.classList.add("has-more");
        bar.append(more);
      }
      node.classList.add("has-meter");
      node.append(bar);
      text = text.slice(meter[0].length);
    }
    const parts = text.split(" · ");
    if (cols && meter && parts.length > 1) {
      node.classList.add("is-cols");
      const cells = parts.slice(0, COLS).concat(parts.length > COLS ? [parts.slice(COLS).join(" · ")] : []);
      cells.forEach((part, index) => {
        const dim = part.startsWith(DIM);
        const cell = el("tip-col" + (index ? "" : " is-num") + (index === cells.length - 1 ? " is-last" : "") + (dim ? " is-dim" : ""));
        coloured(cell, dim ? part.slice(DIM.length) : part);
        node.append(cell);
      });
      return node;
    }
    parts.forEach((part, index) => {
      if (index) node.append(el("tip-dot", "·"));
      if (!part.startsWith(DIM)) return coloured(node, part);
      const dim = el("tip-dim");
      coloured(dim, part.slice(DIM.length));
      node.append(dim);
    });
    return node;
  }
  // A line may be a small chart of a share over time, "⟦chart|38 TiB|19 TiB|21.11.|today|29.12.|30|8|770,771,,774⟧":
  // the labels of the full and the half height, of the first day, of today and of the day it is full ("" = no
  // forecast drawn), the days the series spans and the days ahead to that day, then the series in permille (empty
  // = no value). The axis starts at 0 and ends at the whole; the forecast runs dotted from the last value to it.
  // Four more parts may follow: the day and the days ahead of a second forecast (drawn dashed, in another
  // colour) and the names the two carry at their ends, "|12.01.|22|PBS|Trend".
  const CHART = /^⟦chart\|([^⟧]*)⟧$/;
  const SVG_NS = "http://www.w3.org/2000/svg";
  function svgPart(name, attrs, text) {
    const node = document.createElementNS(SVG_NS, name);
    Object.entries(attrs).forEach(([key, val]) => node.setAttribute(key, val));
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function chart(spec) {
    const [top, mid, from, today, full, spanText, aheadText, list, full2, ahead2Text, name1, name2, slopeText] = spec.split("|");
    const values = (list || "").split(",").map((v) => (v === "" ? null : Math.min(1, Math.max(0, Number(v) / 1000))));
    const span = Number(spanText) > 0 ? Number(spanText) : 1;
    const ahead1 = full && Number(aheadText) > 0 ? Number(aheadText) : 0;
    const ahead2 = full2 && Number(ahead2Text) > 0 ? Number(ahead2Text) : 0;
    const trend = slopeText !== undefined && slopeText !== "";
    // The chart reaches to the day PBS expects it full: there the own trend says how full it sees it. Without
    // a day of PBS it reaches to the trend's own, else a month on; never further than twice the month shown.
    const ahead = Math.min(ahead1 || ahead2 || (trend ? span : 0), span * 2);
    const W = 344, H = 124, L = 54, R = 8, T = 20, B = 19;
    const x = (day) => L + ((W - L - R) * day) / (span + ahead);
    const y = (share) => T + (H - T - B) * (1 - share);
    const at = (index) => x((span * index) / Math.max(1, values.length - 1));
    const svg = svgPart("svg", { class: "tip-chart-plot", width: W, height: H, viewBox: `0 0 ${W} ${H}`, "aria-hidden": "true" });
    svg.append(
      svgPart("line", { class: "tip-chart-grid", x1: L, x2: W - R, y1: y(0), y2: y(0) }),
      svgPart("line", { class: "tip-chart-grid is-mid", x1: L, x2: W - R, y1: y(0.5), y2: y(0.5) }),
      svgPart("line", { class: "tip-chart-cap", x1: L, x2: W - R, y1: y(1), y2: y(1) }),
      svgPart("text", { class: "tip-chart-ax", x: L - 6, y: y(1) + 3.5, "text-anchor": "end" }, top),
      svgPart("text", { class: "tip-chart-ax", x: L - 6, y: y(0.5) + 3.5, "text-anchor": "end" }, mid),
      svgPart("text", { class: "tip-chart-ax", x: L - 6, y: y(0) + 3.5, "text-anchor": "end" }, "0"),
    );
    // One stretch per run of values: a gap in the series stays a gap.
    let line = "", run = [], last = null, lastShare = 0;
    const close = () => {
      if (run.length > 1) {
        const area = run.map(([px, py], i) => `${i ? "L" : "M"}${px.toFixed(1)} ${py.toFixed(1)}`).join("");
        svg.append(svgPart("path", { class: "tip-chart-area", d: `${area}L${run[run.length - 1][0].toFixed(1)} ${y(0)}L${run[0][0].toFixed(1)} ${y(0)}Z` }));
      }
      run = [];
    };
    values.forEach((share, index) => {
      if (share === null) return close();
      const point = [at(index), y(share)];
      line += `${run.length ? "L" : "M"}${point[0].toFixed(1)} ${point[1].toFixed(1)}`;
      run.push(point);
      last = point;
      lastShare = share;
    });
    close();
    svg.append(svgPart("path", { class: "tip-chart-line", d: line }));
    if (ahead && last) {
      svg.append(svgPart("line", { class: "tip-chart-grid", x1: x(span), x2: x(span), y1: y(1), y2: y(0) }));
      const edge = x(span + ahead);
      const label = (text, px, py, cls) => svgPart("text", { class: "tip-chart-ax tip-chart-name" + cls, x: Math.min(px + 4, W - R), y: py, "text-anchor": "end" }, text);
      const day = (text, px) => svgPart("text", { class: "tip-chart-ax", x: Math.min(px, W - R), y: H - 4, "text-anchor": px > W - R - 22 ? "end" : "middle" }, text);
      let dayAt = null;
      // PBS's forecast: its line to the day it is full, a dot there and the day on the axis; one further off
      // than the chart reaches is cut at the right edge.
      if (ahead1) {
        const reached = ahead1 <= ahead + 0.01;
        const py = reached ? y(1) : y(lastShare + ((1 - lastShare) * ahead) / ahead1);
        svg.append(svgPart("line", { class: "tip-chart-ahead", x1: last[0], y1: last[1], x2: edge, y2: py }));
        if (reached) {
          svg.append(svgPart("circle", { class: "tip-chart-full", cx: edge, cy: py, r: 3.5 }), day(full, edge));
          dayAt = edge;
        }
        if (trend && name1) svg.append(label(name1, edge, py - 8, ""));
      }
      // The own trend: full before the chart ends, it gets its dot and day like PBS's; else it runs to the
      // chart's last day and says there how full it sees the datastore.
      if (trend) {
        const perDay = ahead2 ? (1 - lastShare) / ahead2 : Math.min(0, Number(slopeText) / 1000);
        const full2At = ahead2 && ahead2 <= ahead + 0.01 ? ahead2 : 0;
        const px = full2At ? x(span + full2At) : edge;
        const share = full2At ? 1 : Math.max(0, lastShare + perDay * ahead);
        const py = y(share);
        svg.append(
          svgPart("line", { class: "tip-chart-ahead is-own", x1: last[0], y1: last[1], x2: px, y2: py }),
          svgPart("circle", { class: "tip-chart-full is-own", cx: px, cy: py, r: 3.5 }),
        );
        if (full2At && (dayAt === null || Math.abs(px - dayAt) >= 44)) svg.append(day(full2, px));
        // Whole and cut off, like every percentage; under its dot where PBS's words stand right above.
        const words = full2At ? name2 : `${name2} ${Math.floor(share * 100)} %`;
        const high = ahead1 && py - y(1) < 24 && Math.abs(px - edge) < 60;
        svg.append(label(words, px, high ? py + 14 : py - 8, " is-own"));
      }
    }
    if (last) svg.append(svgPart("circle", { class: "tip-chart-now", cx: last[0], cy: last[1], r: 4 }));
    svg.append(svgPart("text", { class: "tip-chart-ax", x: L, y: H - 4 }, from));
    // Today's label only where it has room beside the full day's.
    const nearest = Math.min(ahead, ahead2 || ahead);
    if (!ahead || nearest / (span + ahead) >= 0.18) {
      svg.append(svgPart("text", { class: "tip-chart-ax", x: x(span), y: H - 4, "text-anchor": ahead ? "middle" : "end" }, today));
    }
    const row = el("tip-line tip-chart");
    row.append(svg);
    return row;
  }
  // The headline an element's surroundings give a tooltip that has none of its own: the column's heading for
  // a table cell, the name of the field, box or section a help mark stands in, else the element's own name.
  const HEAD_MAX = 44;
  const short = (text) => {
    const said = (text || "").replace(/\s+/g, " ").trim();
    return said && said.length <= HEAD_MAX ? said : "";
  };
  // An element's own words, without those of the tooltip marks, buttons and fields inside it.
  function words(node) {
    if (!node) return "";
    const copy = node.cloneNode(true);
    // (a column heading's filter menu is a <details>: its words are not the heading's - "VMFiltern")
    copy.querySelectorAll("[data-tooltip], [title], input, select, textarea, svg, template, details, .muted, .help-dot").forEach((n) => n.remove());
    return short(copy.textContent);
  }
  function around(target, text) {
    const cell = target.closest("td");
    if (cell) {
      const row = cell.parentElement;
      const table = cell.closest("table");
      const heading = table?.querySelector("thead tr")?.children[[...row.children].indexOf(cell)];
      const said = heading && (short(heading.dataset.label) || words(heading));
      if (said) return said;
    }
    const own = short(target.getAttribute("aria-label"));
    if (own && own !== text && !text.startsWith(own)) return own;
    for (const sel of ["label", "th", "legend", "h1, h2, h3, h4", "summary", ".field, .form-row, .setting-row", "fieldset"]) {
      const host = target.closest(sel);
      if (!host) continue;
      if (host === target) {
        // The mark is the label itself (a field's name with its explanation as the tooltip).
        const copy = host.cloneNode(true);
        copy.querySelectorAll("input, select, textarea, svg, template, .help-dot").forEach((n) => n.remove());
        const said = short(copy.textContent);
        if (said) return said;
        continue;
      }
      const named = sel === "fieldset" ? host.querySelector(":scope > legend") : sel.startsWith(".field") ? host.querySelector("label, .label") : host;
      const said = words(named);
      if (said) return said;
    }
    return own && own !== text ? own : "";
  }
  // The headline's mark and colour: said by the element (`data-tooltip-tone`), else by what the text says.
  const TONES = { ok: "✓", warn: "!", bad: "✕", info: "i" };
  // The headline's mark: an outlined circle with the tone's sign, drawn in the tone's colour.
  const SIGNS = {
    ok: "M8.4 12.3l2.4 2.4 4.8-5.2",
    warn: "M12 7.6v5.6M12 16.2v.2",
    bad: "M9 9l6 6M15 9l-6 6",
    info: "M12 11v5.4M12 7.8v.2",
  };
  function sign(tone) {
    const mark = el("tip-icon");
    mark.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="${SIGNS[tone] || SIGNS.info}"/></svg>`;
    return mark;
  }
  function toneOf(target, body) {
    const said = target.dataset.tooltipTone;
    if (said in TONES) return said;
    if (body.querySelector(".tip-bad")) return "bad";
    if (body.querySelector(".tip-warn")) return "warn";
    return body.querySelector(".tip-ok") ? "ok" : "info";
  }

  function render(text, head, target) {
    let lines = text.split("\n");
    if (lines.length === 1) {
      const parts = text.split(" · ");
      if (parts.filter((part) => pairOf(part)).length > 1) lines = parts;
    }
    // The headline, in this order: the one the element names (`data-tooltip-title`); the first line when it
    // is one (short, no pair, no list item, no address); the subject of a first line "subject: value" (a
    // place, a long name), whose value then opens the content; else what stands around the element. A
    // headline is short: a sentence never is one. One short line needs none.
    // A headline in parts, "subject ‖ place ‖ figures" (the title given with the element, or the text's first
    // line): the subject at the left, the place beside it, the figures at the right end. No limit of length.
    const given = target.dataset.tooltipTitle || "";
    let parts = given.includes("‖") ? given.split("‖").map((x) => x.trim()) : null;
    if (!parts && lines[0].includes("‖") && !lines[0].startsWith("§")) {
      parts = lines[0].split("‖").map((x) => x.trim());
      lines = lines.slice(1);
    }
    // (what the headline's figures already say is left out of the text: it may then open with an empty line)
    while (parts && lines.length > 1 && !lines[0].trim()) lines = lines.slice(1);
    let title = parts ? parts[0] : short(given);
    const first = lines[0] || "";
    const subject = !title && lines.length > 1 && !ADDRESS.test(first) && first.match(/^([^:]{3,80}):\s+(\S.*)$/);
    if (parts) lines = [...lines];
    else if (title && short(first) === title) lines = lines.slice(1);
    else if (title) lines = [...lines];
    else if (subject && short(subject[1]) && (subject[1].includes(" | ") || subject[1].length > 24 || /( \| | → )/.test(subject[2]))) {
      title = subject[1];
      lines = [subject[2], ...lines.slice(1)];
    } else if (lines.length > 1 && !first.startsWith("§") && short(first) && (head || (!pairOf(first) && !BULLET.test(first) && !ADDRESS.test(first) && !/[.!?]$/.test(first)))) {
      title = first;
      lines = lines.slice(1);
    } else if (lines.length === 1 && pairOf(first, 400) && (first.length > 56 || pairOf(first, 400)[2].includes(" · "))) {
      // One line "name: a long value" or "day: ok · 4 GiB · 20 min": the name is the headline.
      const pair = pairOf(first, 400);
      title = short(pair[1]);
      lines = title ? [pair[2]] : lines;
    } else if (lines.length > 1 || text.length > 56) {
      title = around(target, text);
    }
    const limit = lines.length === 1 && !title ? 48 : 90;
    const last = lines[lines.length - 1] || "";
    const hinted =
      lines.length > 1 && target.closest("a[href], button") && last.length <= 40 && !pairOf(last) && !BULLET.test(last) && !/[.:!]$/.test(last);
    const body = el("tip-grid");
    let inSection = false;
    lines.slice(0, hinted ? -1 : undefined).forEach((line) => {
      if (line.startsWith("§§ ")) {
        inSection = false;
        // A running task's headline ("§§ Verify … ‖ since 09:39"): the rows below are its details.
        const [name, note] = line.slice(3).split(" ‖ ");
        // A band of its own, as the tooltip's headline is one: what stands under it belongs to this task only.
        const task = el("tip-line tip-head tip-task");
        task.append(sign("info"), el("tip-title tip-task-name", name));
        if (note) task.append(el("tip-meta tip-task-note", note));
        return body.append(task);
      }
      if (line.startsWith("§ ")) {
        // A section inside the content: what the rows below are, and how far ("§ Volumes · 3 of 6").
        const [name, ...rest] = line.slice(2).split(" · ");
        inSection = true;
        const section = el("tip-line tip-section");
        section.append(el("tip-section-name", name));
        if (rest.length) section.append(el("tip-section-note", rest.join(" · ")));
        return body.append(section);
      }
      if (line.startsWith(HEAD)) return body.append(el("tip-k"), heads(line.slice(HEAD.length)));
      const plot = line.match(CHART);
      if (plot) return body.append(chart(plot[1]));
      const item = line.match(BULLET);
      const pair = !item && pairOf(line, limit);
      if (pair) return body.append(el("tip-k", pair[1].trim()), value(pair[2], inSection));
      const row = el(item ? "tip-line tip-item" : ADDRESS.test(line) ? "tip-line tip-url" : "tip-line");
      if (item) row.append(el("tip-mark", "•"), el("", item[1]));
      else if (line.length <= 48 && !ADDRESS.test(line)) coloured(row, line || "\u00a0");
      else row.textContent = line;
      body.append(row);
    });
    tip.replaceChildren();
    const tone = toneOf(target, body);
    tip.dataset.tone = title ? tone : "";
    if (title) {
      const band = el("tip-head");
      band.append(sign(tone), el("tip-title", title));
      if (parts && parts[1]) band.append(el("tip-place", parts[1]));
      if (parts && parts[2]) band.append(el("tip-meta", parts[2]));
      tip.append(band);
    }
    if (body.childNodes.length) tip.append(body);
    // A picture the element names (`data-tooltip-image`, a run's kept screen): shown small below the text, in a
    // place of fixed size, so the tooltip stands right before the picture has loaded.
    if (target.dataset.tooltipImage) {
      const shot = document.createElement("img");
      shot.className = "tip-shot";
      shot.alt = "";
      shot.src = target.dataset.tooltipImage;
      tip.append(shot);
    }
    if (hinted) tip.append(el("tip-hint", last));
    tip.classList.toggle("is-plain", !title && lines.length === 1);
  }

  // A native title is taken over as a tooltip of this kind (no delay, same look); a script that sets the title
  // again later is followed. Not where the title is a form field's validation message.
  function adopt(node) {
    const titled = node.closest?.("[title]");
    if (!titled || titled.matches("[pattern], html, body, iframe, link, style")) return;
    const text = titled.getAttribute("title");
    titled.removeAttribute("title");
    if (text) {
      titled.dataset.tooltip = text;
      titled.dataset.tooltipNative = "1";
      if (!titled.hasAttribute("aria-label") && !titled.textContent.trim()) titled.setAttribute("aria-label", text);
    } else if (titled.dataset.tooltipNative) {
      delete titled.dataset.tooltip;
    }
  }

  function show(el, pointerX) {
    const text = el.dataset.tooltip;
    if (!text) return;
    current = el;
    // A <template class="tip-card"> inside the element is a laid-out card and takes the place of the text.
    const card = el.querySelector(":scope > template.tip-card");
    tip.classList.toggle("is-card", Boolean(card));
    tip.classList.remove("is-plain");
    if (card) tip.replaceChildren(card.content.cloneNode(true));
    else render(text, Boolean(el.closest("[data-tooltip-head]")), el);
    // The headline takes the colour of the bar it describes (a filled SVG shape); else a neutral band.
    const paint = el instanceof SVGElement ? getComputedStyle(el) : null;
    const colour = paint && [paint.fill, paint.stroke].find((c) => /^(rgb|#|color)/.test(c) && !/, 0\)$/.test(c));
    tip.classList.toggle("has-colour", Boolean(colour));
    tip.style.setProperty("--tip-head-bg", colour || "");
    tip.hidden = false;
    // Inside an open modal dialog the tooltip has to live there too: the
    // dialog is in the top layer and covers everything in the body.
    const host = el.closest("dialog") || document.body;
    if (tip.parentNode !== host) host.append(tip);
    const r = el.getBoundingClientRect();
    const w = tip.offsetWidth;
    const h = tip.offsetHeight;
    const gap = 6;
    // Centred on the element; on a wide one (a table row) at the pointer, not far away in its middle.
    const centre = r.width > 360 && pointerX !== undefined ? pointerX : r.left + r.width / 2;
    const left = Math.min(Math.max(8, centre - w / 2), window.innerWidth - w - 8);
    const above = r.top - h - gap;
    tip.style.left = left + "px";
    // Above the element; below it where there is no room above; a tall one that fits neither way stays inside
    // the window (it then covers the element: it takes no pointer).
    const below = Math.max(8, Math.min(r.bottom + gap, window.innerHeight - h - 8));
    tip.style.top = (above >= 8 ? above : below) + "px";
  }

  function hide() {
    current = null;
    tip.hidden = true;
  }

  document.addEventListener("mouseover", (event) => {
    adopt(event.target);
    const el = event.target.closest?.("[data-tooltip]");
    if (el === current) return;
    if (el) show(el, event.clientX);
    else hide();
  });
  document.addEventListener("focusin", (event) => {
    adopt(event.target);
    const el = event.target.closest?.("[data-tooltip]");
    if (el) show(el);
  });
  document.addEventListener("focusout", hide);
  window.addEventListener("scroll", hide, { passive: true, capture: true });
})();

// ── Auto-submit a <select> on change (e.g. the runs "per page" picker) ────────
// Lets a GET form re-navigate without an extra button, CSP-safe (no inline JS).
document.addEventListener("change", (event) => {
  const sel = event.target.closest?.("select[data-autosubmit]");
  if (sel && sel.form) sel.form.submit();
});

// The pause dialog of the operator's switch (Run tab, Settings, start page): the number field for a custom
// duration shows only for "custom".
document.addEventListener("change", (event) => {
  const select = event.target.closest && event.target.closest(".js-sw-minutes");
  if (!select) return;
  const dialog = select.closest("dialog");
  dialog.classList.toggle("sw-custom-on", select.value === "custom");
  const custom = dialog.querySelector('[name="minutes_custom"]');
  custom.required = select.value === "custom";
  if (custom.required) custom.focus();
});

// A link inside a card that is itself a link (the wrench of a maintenance window on a start page card): a
// span with `data-href`; a click or Enter goes there instead of following the card.
function followDataHref(event) {
  const el = event.target.closest && event.target.closest("[data-href]");
  if (!el) return;
  if (event.type === "keydown" && event.key !== "Enter") return;
  event.preventDefault();
  event.stopPropagation();
  window.location.href = el.dataset.href;
}
document.addEventListener("click", followDataHref);
document.addEventListener("keydown", followDataHref);
