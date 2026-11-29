// ── Offsite sync: which guest is being copied offsite right now ─────────────
// The server (templates/cluster.html on load, /api/clusters/<slug>/sync-status on each poll of
// backup-progress.js) says per guest: a marker text, a tooltip and the state of each volume.
// This script only shows it: the marker in the guest list (plan column, compact form, or next to
// the name when there is no plan column) and the volume states in the expanded row. Read-only.
(function () {
  const table = document.getElementById("vm-table");
  if (!table) return;

  function parse(json) {
    try {
      return json ? JSON.parse(json) : null;
    } catch (_e) {
      return null;
    }
  }

  function setLabel(el, info) {
    el.hidden = !info;
    if (info) {
      el.setAttribute("role", "img");
      el.setAttribute("aria-label", info.tip);
      el.dataset.tooltip = info.tip;
    } else {
      el.removeAttribute("role");
      el.removeAttribute("aria-label");
      delete el.dataset.tooltip;
    }
  }

  // The compact form (an icon) and the edit button keep their own text; the sync is added to it.
  function setCompact(tr, info) {
    const mini = tr.querySelector(".conductor-mini");
    if (mini) {
      mini.dataset.baseTip ??= mini.dataset.tooltip || ""; // the template sets it (the plan without the sync)
      mini.classList.toggle("is-offsite-sync", !!info);
      mini.dataset.tooltip = info ? mini.dataset.baseTip + "\n" + info.tip : mini.dataset.baseTip;
      if (info) {
        mini.setAttribute("role", "img");
        mini.setAttribute("aria-label", mini.dataset.baseTip.replace(/\n/g, ". ") + ". " + info.tip);
      } else {
        mini.removeAttribute("role");
        mini.removeAttribute("aria-label");
      }
    }
    const edit = tr.querySelector(".conductor-edit");
    if (edit) {
      edit.dataset.baseLabel ??= edit.getAttribute("aria-label") || "";
      edit.setAttribute("aria-label", info ? edit.dataset.baseLabel + ". " + info.tip : edit.dataset.baseLabel);
    }
  }

  // Fixed markup of our own (no data in it): the chasing arrows of a running volume.
  const RUNNING_ICON =
    '<svg class="offsite-state-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path class="offsite-flow" d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path class="offsite-flow" d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/></svg>';

  function volumeItem(vol) {
    const li = document.createElement("li");
    li.className = "offsite-vol" + (vol.extra ? " is-extra" : "");
    const name = document.createElement("span");
    name.className = "offsite-vol-name";
    name.textContent = vol.key;
    const state = document.createElement("span");
    state.className = "offsite-state is-" + vol.state;
    if (vol.state === "running") state.insertAdjacentHTML("beforeend", RUNNING_ICON);
    state.append(document.createTextNode(vol.text));
    if (vol.tip) state.dataset.tooltip = vol.tip;
    li.append(name, state);
    return li;
  }

  // The state of each volume under the "Volumes" heading of an expanded row.
  function renderVolumes(tr) {
    const detail = tr.nextElementSibling;
    if (!detail || !detail.classList.contains("vm-detail-row")) return;
    let section = detail.querySelector(".vm-section-volumes");
    let box = section && section.querySelector(".offsite-vols");
    const info = parse(tr.dataset.offsite);
    if (!info) {
      if (box) box.remove();
      return;
    }
    if (!section) {
      // The row was opened before the sync started (or the guest lists no disks): the section is made now.
      section = document.createElement("fieldset");
      section.className = "vm-section vm-section-volumes";
      const legend = document.createElement("legend");
      legend.textContent = T("cluster.volumes_title");
      section.append(legend);
      const anchor = detail.querySelector(".vm-restore-tests-box");
      const host = anchor && anchor.closest(".vm-section");
      if (host) host.before(section);
      else detail.firstElementChild.append(section);
    }
    if (!box) {
      box = document.createElement("div");
      box.className = "offsite-vols";
      section.append(box);
    }
    const since = document.createElement("p");
    since.className = "muted offsite-vols-since";
    since.textContent = info.since;
    const parts = [since];
    if (info.note) {
      const note = document.createElement("p");
      note.className = "muted offsite-vols-note";
      note.textContent = info.note;
      parts.push(note);
    }
    const list = document.createElement("ul");
    list.className = "offsite-vol-list";
    for (const vol of info.volumes || []) list.append(volumeItem(vol));
    if (list.children.length) parts.push(list);
    box.replaceChildren(...parts);
  }

  function setRow(tr, info) {
    tr.classList.toggle("is-offsite-sync", !!info);
    if (info) tr.dataset.offsite = JSON.stringify(info);
    else delete tr.dataset.offsite;
    for (const el of tr.querySelectorAll(".offsite-sync-line, .offsite-sync-tag")) setLabel(el, info);
    const tagText = tr.querySelector(".offsite-sync-tag-text");
    if (tagText && info) tagText.textContent = info.tag;
    setCompact(tr, info);
    renderVolumes(tr);
  }

  const MAX_AGE_MS = 150000; // the server's rule: a state not renewed for this long is no state
  let lastApply = Date.now();

  // The poll brought no offsite data: keep what is shown, until it is too old.
  function expire() {
    if (Date.now() - lastApply > MAX_AGE_MS) apply({});
  }

  // `map`: vmid -> info of the guests being synced; every other row is not.
  function apply(map) {
    lastApply = Date.now();
    for (const tr of table.querySelectorAll("tbody tr[data-vmid]")) {
      const info = map[tr.dataset.vmid] || null;
      const had = tr.classList.contains("is-offsite-sync");
      if (info || had) setRow(tr, info);
    }
  }

  window.BSOffsite = { apply, expire, renderVolumes };
})();
