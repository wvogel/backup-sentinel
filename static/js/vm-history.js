// ── Click a VM row → 30-day history charts (size, duration, throughput, reuse), one bar per day ─
(function () {
  const table = document.getElementById("vm-table");
  if (!table) return;
  const slug = decodeURIComponent(location.pathname.split("/")[2] || "");
  // The plan cell is a button too: it opens the settings (below) instead of toggling the row.
  const INTERACTIVE = "a, button, select, input, textarea, label, form";

  // Same rules as app/services/human_format.py: one decimal below 10, whole
  // numbers above, unit scaled below 1000, decimal comma in German.
  const UNITS = ["B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"];
  const LOCALE = typeof BSENTINEL_LANG !== "undefined" && BSENTINEL_LANG === "en" ? "en-US" : "de-DE";
  const fmtBytes = (v) => {
    let unit = 0;
    while (unit < UNITS.length - 1 && v >= 999.5) { v /= 1024; unit++; }
    const digits = unit > 0 && v < 9.95 ? 1 : 0;
    const n = digits ? Math.round(v * 10) / 10 : Math.round(v);
    return n.toLocaleString(LOCALE, { maximumFractionDigits: digits }) + " " + UNITS[unit];
  };
  const fmtDuration = (s) =>
    s < 3600 ? Math.max(1, Math.round(s / 60)) + " min"
    : s >= 10 * 3600 - 30 ? Math.round(s / 3600) + " h"
    : Math.floor(Math.round(s / 60) / 60) + " h " + String(Math.round(s / 60) % 60).padStart(2, "0") + " min";
  const fmtRate = (v) => fmtBytes(v) + "/s";
  const fmtPct = (v) => v + " %";

  const CHARTS = [
    { key: "size_bytes", title: "cluster.history_size", fmt: fmtBytes },
    { key: "duration_seconds", title: "cluster.history_duration", fmt: fmtDuration },
    { key: "throughput_bps", title: "cluster.history_throughput", fmt: fmtRate },
    { key: "reused_pct", title: "cluster.history_reused", fmt: fmtPct, max: 100 },
  ];

  function chart(events, spec) {
    const values = events.map((e) => e[spec.key]).filter((v) => v !== null && v !== undefined);
    const box = document.createElement("div");
    box.className = "vm-history-chart";
    const head = document.createElement("div");
    head.className = "vm-history-head";
    const title = document.createElement("span");
    title.textContent = T(spec.title);
    const last = document.createElement("strong");
    last.textContent = values.length ? spec.fmt(values[values.length - 1]) : "–";
    head.append(title, last);
    const bars = document.createElement("div");
    bars.className = "vm-history-bars";
    const max = spec.max || Math.max(1, ...values);
    for (const e of events) {
      const v = e[spec.key];
      const bar = document.createElement("span");
      bar.className = "vm-history-bar is-" + (e.status === "ok" ? (e.full_backup ? "full" : "ok") : e.status);
      // A bar is a day: a day without a backup keeps its place, empty.
      bar.style.height = e.status === "none" ? "100%" : v ? Math.max(4, Math.round((v / max) * 100)) + "%" : "4%";
      bar.dataset.tooltip = e.label + ": " + (e.status === "none" ? T("spark.none") : v !== null && v !== undefined ? spec.fmt(v) : "–")
        + (e.backups > 1 ? " · " + T("cluster.history_runs").replace("{n}", e.backups) : "")
        + (e.full_backup ? " · " + T("spark.full") : "") + (e.status !== "ok" && e.status !== "none" ? " · " + T("spark." + e.status) : "");
      bars.append(bar);
    }
    box.append(head, bars);
    return box;
  }

  // Only the kinds of bars that actually appear.
  function legend(events) {
    const kinds = new Set(events.map((e) => (e.status === "ok" ? (e.full_backup ? "full" : "ok") : e.status)));
    const box = document.createElement("div");
    box.className = "vm-history-legend";
    for (const kind of ["ok", "full", "deleted", "failed"]) {
      if (!kinds.has(kind)) continue;
      const item = document.createElement("span");
      const swatch = document.createElement("span");
      swatch.className = "vm-history-bar is-" + kind;
      item.append(swatch, T("cluster.history_legend_" + kind));
      box.append(item);
    }
    return box;
  }

  function sectionBox(text) {
    const fs = document.createElement("fieldset");
    fs.className = "vm-section";
    const lg = document.createElement("legend");
    lg.textContent = text;
    fs.append(lg);
    return fs;
  }

  async function open(row) {
    const detail = document.createElement("tr");
    detail.className = "vm-detail-row";
    const cell = document.createElement("td");
    cell.colSpan = row.cells.length;
    const collapse = document.createElement("button");
    collapse.type = "button";
    collapse.className = "button-secondary vm-detail-close";
    collapse.title = T("cluster.collapse");
    // Arrow-only (the ▲ is a CSS ::before); the label shows on hover, so the
    // button is a small top-right gutter and the boxes stay wide and equal.
    const clabel = document.createElement("span");
    clabel.className = "vm-detail-close-label";
    clabel.textContent = T("cluster.collapse");
    collapse.append(clabel);
    collapse.addEventListener("click", () => close(row));
    cell.append(collapse);

    const settings = row.querySelector("template.vm-settings-template");
    const frag = settings ? settings.content.cloneNode(true) : null;

    // The guest's backup settings come first: loaded by the server as a fragment (the form for
    // admins, a summary for the other roles; nothing, and the box goes, when it has nothing to show).
    row._settingsReady = Promise.resolve();
    if (row.querySelector(".conductor-cell")) {
      const sb = document.createElement("div");
      sb.className = "vm-settings-box muted";
      sb.textContent = T("cluster.history_loading");
      const ss = sectionBox(T("conductor.guest_box"));
      ss.classList.add("vm-section-settings");
      ss.append(sb);
      cell.append(ss);
      row._settingsReady = fetch(`/clusters/${encodeURIComponent(slug)}/vms/${row.dataset.vmId}/backup-settings`)
        .then((resp) => {
          if (!resp.ok) throw new Error(resp.status);
          return resp.text();
        })
        .then((html) => {
          if (!html.trim()) {
            ss.remove();
            return;
          }
          sb.classList.remove("muted");
          sb.innerHTML = html; // our own server-rendered (escaped) fragment
        })
        .catch(() => {
          sb.textContent = T("conductor.guest_box_error");
        });
    }

    // A backup on request ("Jetzt sichern") and what became of the guest's requests: a fragment as
    // well; its button moves into the box's heading (onto the border, at the right).
    if (row.querySelector(".conductor-cell")) {
      const rb = document.createElement("div");
      rb.className = "vm-backup-request-box";
      const sr = sectionBox(T("backup_request.title"));
      sr.classList.add("vm-section-request");
      sr.hidden = true;
      sr.append(rb);
      cell.append(sr);
      const refused = new URLSearchParams(location.search).get("backup_refused");
      const query = refused ? `?refused=${encodeURIComponent(refused)}` : "";
      fetch(`/clusters/${encodeURIComponent(slug)}/vms/${row.dataset.vmId}/backup-request${query}`)
        .then((resp) => (resp.ok ? resp.text() : ""))
        .then((html) => {
          if (!html.trim()) {
            sr.remove();
            return;
          }
          rb.innerHTML = html; // our own server-rendered (escaped) fragment
          const actions = rb.querySelector(".vm-section-actions");
          if (actions) sr.querySelector("legend").append(actions);
          sr.hidden = false;
        })
        .catch(() => sr.remove());
    }

    // Each area in its own bordered box whose heading breaks the border line
    // (fieldset + legend, like the cards elsewhere).
    const box = document.createElement("div");
    box.className = "vm-history muted";
    box.textContent = T("cluster.history_loading");

    const s1 = sectionBox(T("cluster.backup_history"));
    s1.append(box);
    cell.append(s1);

    if (frag) {
      const vd = frag.querySelector(".vm-disks");
      if (vd || row.dataset.offsite) {
        const sv = sectionBox(T("cluster.volumes_title"));
        sv.classList.add("vm-section-volumes");
        if (vd) sv.append(vd);
        cell.append(sv);
      }
    }

    // The VM's restore tests (runs of every outcome + manual ones), rendered by
    // the server as a fragment so it matches the tables elsewhere.
    const rt = document.createElement("div");
    rt.className = "vm-restore-tests-box muted";
    rt.textContent = T("cluster.history_loading");
    const st = sectionBox(T("restore.runs_title"));
    st.append(rt);
    cell.append(st);
    fetch(`/clusters/${encodeURIComponent(slug)}/vms/${row.dataset.vmId}/restore-tests`)
      .then((resp) => {
        if (!resp.ok) throw new Error(resp.status);
        return resp.text();
      })
      .then((html) => {
        rt.classList.remove("muted");
        rt.innerHTML = html; // our own server-rendered (escaped) fragment
      })
      .catch(() => {
        rt.textContent = T("cluster.vm_restore_tests_error");
      });

    if (frag) {
      const rs = frag.querySelector(".vm-restore-settings");
      if (rs) {
        const s2 = sectionBox(T("restore.settings_title"));
        s2.append(rs);
        cell.append(s2);
      }
    }
    detail.append(cell);
    row.after(detail);
    if (window.BSOffsite) window.BSOffsite.renderVolumes(row);
    row.classList.add("is-expanded");
    row.setAttribute("aria-expanded", "true");
    try {
      const resp = await fetch(`/api/clusters/${encodeURIComponent(slug)}/vms/${row.dataset.vmId}/history`);
      if (!resp.ok) throw new Error(resp.status);
      const data = await resp.json();
      box.replaceChildren();
      box.classList.remove("muted");
      if (!data.events || !data.events.length) {
        box.textContent = T("cluster.history_empty");
        return;
      }
      for (const spec of CHARTS) box.append(chart(data.events, spec));
      box.append(legend(data.events));
    } catch {
      box.textContent = T("cluster.history_error");
    }
  }

  function close(row) {
    const next = row.nextElementSibling;
    if (next && next.classList.contains("vm-detail-row")) next.remove();
    row.classList.remove("is-expanded");
    row.setAttribute("aria-expanded", "false");
  }

  // The guest's settings: expand its row (when closed), bring the box into view, first field focused.
  async function showSettings(row) {
    if (!row.classList.contains("is-expanded")) open(row);
    await row._settingsReady;
    const box = row.nextElementSibling?.querySelector(".vm-section-settings");
    if (!box) return;
    box.scrollIntoView({ block: "center", behavior: "smooth" });
    box.querySelector("select, input:not([type=hidden])")?.focus({ preventScroll: true });
  }
  window.showGuestSettings = showSettings;

  table.tBodies[0].addEventListener("click", (event) => {
    const opener = event.target.closest(".js-open-settings");
    if (opener) {
      showSettings(opener.closest("tr[data-vm-id]"));
      return;
    }
    if (event.target.closest(INTERACTIVE)) return;
    // A click on free space of the opened details closes them again (bars keep their tooltips,
    // the settings box is for working in).
    const detail = event.target.closest(".vm-detail-row");
    if (detail) {
      if (!event.target.closest(".vm-history-bars, .vm-section-settings")) close(detail.previousElementSibling);
      return;
    }
    const row = event.target.closest("tr[data-vm-id]");
    if (!row) return;
    if (row.classList.contains("is-expanded")) close(row);
    else open(row);
  });

  // Deep link from the restore log and back from saving a guest's settings (?vm=<id>): expand
  // that VM for its settings and scroll it into view. Drop the params so a reload doesn't
  // re-trigger it (or show the saved notice again).
  const wanted = new URLSearchParams(location.search).get("vm");
  if (wanted) {
    const row = table.querySelector(`tr[data-vm-id="${CSS.escape(wanted)}"]`);
    if (row && !row.classList.contains("is-expanded")) {
      open(row);
      row.scrollIntoView({ behavior: "smooth", block: "center" });
    }
    const url = new URL(location.href);
    url.searchParams.delete("vm");
    url.searchParams.delete("saved");
    url.searchParams.delete("backup_refused");
    history.replaceState(null, "", url);
  }

  // A detail row follows its VM row when filters hide or show it.
  new MutationObserver(() => {
    for (const detail of table.querySelectorAll(".vm-detail-row")) {
      const row = detail.previousElementSibling;
      detail.classList.toggle("hidden", !row || row.classList.contains("hidden"));
    }
  }).observe(table.tBodies[0], { attributes: true, attributeFilter: ["class"], subtree: true });
})();
