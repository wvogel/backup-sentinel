// ── Conductor settings on the cluster page ───────────────────────────────────
// Guest selection and the bar above the table, the dialog that edits one guest
// (a click on its plan cell) or the selected guests, and the repeatable transfer
// windows of a route.
(function () {
  const bar = document.querySelector(".js-conductor-bar");
  const dialog = document.getElementById("conductor-bulk");
  const form = dialog && dialog.querySelector("form");
  const dataBlock = document.getElementById("conductor-data");
  const data = dataBlock
    ? JSON.parse(dataBlock.textContent)
    : { guests: {}, retention: {}, default_storage: null, fleecing_by_node: {} };
  const rows = () => [...document.querySelectorAll(".js-conductor-row")];
  const selected = () => rows().filter((box) => box.checked);
  const single = () => dialog && dialog.dataset.mode === "single";

  function hiddenIds(values) {
    return values.map((value) => {
      const input = document.createElement("input");
      input.type = "hidden";
      input.name = "vm_ids";
      input.value = value;
      return input;
    });
  }

  function updateBar() {
    if (!bar) return;
    const chosen = selected();
    bar.classList.toggle("hidden", chosen.length === 0);
    const label = bar.querySelector(".js-conductor-selected");
    label.textContent = (chosen.length === 1 ? label.dataset.one : label.dataset.other).replace("{count}", chosen.length);
    const all = document.querySelector(".js-conductor-all");
    if (all) {
      const shown = rows().filter((box) => box.closest("tr").offsetParent !== null);
      all.checked = shown.length > 0 && shown.every((box) => box.checked);
    }
    // The ids the form posts (the dialog of one guest brings its own).
    const ids = dialog && dialog.querySelector(".js-conductor-ids");
    if (ids && !single()) {
      ids.replaceChildren(...hiddenIds(chosen.map((box) => box.value)));
      const count = dialog.querySelector(".js-conductor-count");
      if (count) count.textContent = "(" + chosen.length + ")";
    }
  }

  // Only the fields of the shown sections are active (disabled ones are not
  // posted): one section for several guests, all of them for one guest.
  function showSection(name) {
    if (!dialog) return;
    for (const section of dialog.querySelectorAll("[data-section]")) {
      const on = name === "all" || section.dataset.section === name;
      section.classList.toggle("hidden", !on);
      for (const field of section.querySelectorAll("input, select")) field.disabled = !on;
    }
  }

  // Not form.elements[name]: the bar's "No backup" button belongs to the form, too, and is called "target".
  const field = (name) => dialog.querySelector('[name="' + name + '"]');

  // A value the choices no longer offer stays selectable, marked.
  function choose(select, value, name) {
    if (![...select.options].some((option) => option.value === value)) {
      const option = document.createElement("option");
      option.value = value;
      option.dataset.stale = "1";
      option.textContent = T("conductor.gone").replace("{name}", name);
      select.append(option);
    }
    select.value = value;
  }

  // What an empty retention field means for the guest, in grey: the namespace's
  // retention (or the default) for the chosen target and cadence.
  function refreshPlaceholders() {
    if (!dialog) return;
    const target = field("target").value;
    const storage = target.startsWith("storage:") ? target.slice(8) : target === "default" ? data.default_storage : null;
    const kinds = data.retention[storage] || data.retention[""] || {};
    const shown = single() ? kinds[field("cadence").value] || {} : {};
    for (const input of dialog.querySelectorAll(".conductor-keep input")) input.placeholder = shown[input.name] ?? "";
  }

  // Fleecing storages are offered per node: what the guest's node can use (several
  // guests: what all their nodes can use). "default" names what it means for the guest.
  const fixedFleecing = ["", "default", "off"];
  let allFleecing = null;
  function setFleecing(nodes, defaultName) {
    const select = field("fleecing");
    allFleecing ??= [...select.options].filter((o) => !fixedFleecing.includes(o.value)).map((o) => o.value);
    for (const option of [...select.options]) if (!fixedFleecing.includes(option.value)) option.remove();
    let names = allFleecing;
    for (const node of nodes) {
      const usable = data.fleecing_by_node[node] || [];
      names = names.filter((name) => usable.includes(name));
    }
    for (const name of names) select.append(new Option(name, name));
    const standard = select.querySelector('option[value="default"]');
    standard.dataset.base ??= standard.textContent;
    standard.textContent =
      defaultName === null
        ? standard.dataset.base
        : T("conductor.default_is").replace("{name}", defaultName || T("conductor.fleecing_off"));
  }

  function resetDialog(mode) {
    form.reset();
    for (const option of dialog.querySelectorAll("option[data-stale]")) option.remove();
    dialog.dataset.mode = mode;
    setFleecing([], null);
    // "unchanged" is a choice for several guests only.
    const unchanged = field("fleecing").querySelector('option[value=""]');
    unchanged.hidden = unchanged.disabled = mode === "single";
    refreshPlaceholders();
  }

  function openBulk(section) {
    resetDialog("bulk");
    dialog.querySelector(".js-conductor-title").textContent = form.dataset.bulkTitle;
    updateBar();
    setFleecing(selected().map((box) => (data.guests[box.value] || {}).node), null);
    field("fleecing").value = "";
    showSection(section);
    dialog.showModal();
  }

  function openGuest(vmId) {
    const guest = data.guests[vmId];
    if (!guest || !dialog) return;
    resetDialog("single");
    dialog.querySelector(".js-conductor-title").textContent = guest.name + " (" + guest.vmid + ")";
    dialog.querySelector(".js-conductor-count").textContent = "";
    dialog.querySelector(".js-conductor-ids").replaceChildren(...hiddenIds([vmId]));
    showSection("all");
    choose(field("target"), guest.target, guest.target.split(":")[1] || guest.target);
    choose(field("offsite"), guest.offsite, guest.offsite.split(":")[1] || guest.offsite);
    field("cadence").value = guest.cadence;
    setFleecing([guest.node], guest.fleecing_default);
    choose(field("fleecing"), guest.fleecing, guest.fleecing);
    // One guest: its retention is always sent (empty fields = no override of its own).
    field("retention_change").checked = true;
    for (const input of dialog.querySelectorAll(".conductor-keep input")) input.value = guest.keep[input.name] ?? "";
    refreshPlaceholders();
    dialog.showModal();
  }

  document.addEventListener("change", (event) => {
    const el = event.target;
    if (el.classList.contains("js-conductor-row")) updateBar();
    else if (el.classList.contains("js-conductor-all")) {
      for (const box of rows()) {
        if (box.closest("tr").offsetParent !== null) box.checked = el.checked;
      }
      updateBar();
    } else if (dialog && dialog.contains(el) && el.matches("select")) refreshPlaceholders();
  });

  // The plan cell holds a real <button>: Enter and Space click it.
  document.addEventListener("click", (event) => {
    const target = event.target;
    const cell = target.closest("[data-conductor-edit]");
    if (cell) {
      openGuest(cell.dataset.conductorEdit);
      return;
    }
    const opener = target.closest("[data-conductor-section]");
    if (opener && dialog) {
      openBulk(opener.dataset.conductorSection);
      return;
    }
    if (target.closest("button[form='conductor-bulk-form']")) {
      showSection(null); // "No backup" posts nothing but its own value
      return;
    }
    if (target.closest(".js-conductor-clear")) {
      for (const box of rows()) box.checked = false;
      updateBar();
      return;
    }
    const decide = target.closest("[data-conductor-decide]");
    if (decide) {
      event.preventDefault();
      window.showTab?.("overview");
      const row = document.getElementById("vm-row-" + decide.dataset.conductorDecide);
      if (row) {
        row.scrollIntoView({ block: "center" });
        openGuest(row.dataset.vmId);
      }
      return;
    }
    const add = target.closest(".js-conductor-add-window");
    if (add) {
      const template = add.parentElement.querySelector(".js-conductor-window-template");
      add.before(template.content.cloneNode(true));
      return;
    }
    const remove = target.closest(".js-conductor-remove-window");
    if (remove) remove.closest(".conductor-window").remove();
  });

  if (dialog) {
    dialog.addEventListener("close", () => {
      resetDialog("bulk");
      showSection(null);
      updateBar();
    });
    resetDialog("bulk");
    showSection(null);
  }
  // The select-all box sits in a sortable header: neither its click nor its
  // keys (space) may sort the table.
  const all = document.querySelector(".js-conductor-all");
  if (all) {
    for (const type of ["click", "keydown"]) all.addEventListener(type, (event) => event.stopPropagation());
  }
  updateBar();
})();
