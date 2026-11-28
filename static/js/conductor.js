// ── Conductor settings on the cluster page ───────────────────────────────────
// Guest selection and the bar above the table, the dialog that edits the selected
// guests, the grey retention placeholders of a guest's form (the form itself sits in
// its expanded row: vm-history.js loads it) and the repeatable transfer windows of a route.
(function () {
  const bar = document.querySelector(".js-conductor-bar");
  const dialog = document.getElementById("conductor-bulk");
  const form = dialog && dialog.querySelector("form");
  const dataBlock = document.getElementById("conductor-data");
  const data = dataBlock ? JSON.parse(dataBlock.textContent) : { guests: {}, fleecing_by_node: {} };
  const rows = () => [...document.querySelectorAll(".js-conductor-row")];
  const selected = () => rows().filter((box) => box.checked);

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
    // The ids the form posts.
    const ids = dialog && dialog.querySelector(".js-conductor-ids");
    if (ids) {
      ids.replaceChildren(...hiddenIds(chosen.map((box) => box.value)));
      const count = dialog.querySelector(".js-conductor-count");
      if (count) count.textContent = "(" + chosen.length + ")";
    }
  }

  // Only the fields of the shown section are active (disabled ones are not posted).
  function showSection(name) {
    if (!dialog) return;
    for (const section of dialog.querySelectorAll("[data-section]")) {
      const on = section.dataset.section === name;
      section.classList.toggle("hidden", !on);
      for (const field of section.querySelectorAll("input, select")) field.disabled = !on;
    }
  }

  // Not form.elements[name]: the bar's "No backup" button belongs to the form, too, and is called "target".
  const field = (name) => dialog.querySelector('[name="' + name + '"]');

  // What an empty retention field of a guest's form means, in grey: the retention that applies for the
  // chosen target and cadence (namespace, PBS, app default or built-in; the form carries the numbers and,
  // as the tooltip, where they come from).
  function refreshPlaceholders(guestForm) {
    if (!guestForm) return;
    const retention = JSON.parse(guestForm.dataset.retention || "{}");
    const target = guestForm.elements.target.value;
    const storage = target.startsWith("storage:") ? target.slice(8) : target === "default" ? guestForm.dataset.defaultStorage : null;
    const kinds = retention[storage] || retention[""] || {};
    const cadence = guestForm.elements.cadence;
    const kind = cadence.value === "inferred" ? cadence.selectedOptions[0].dataset.kind : cadence.value;
    const shown = kinds[kind] || {};
    const keep = shown.keep || {};
    for (const input of guestForm.querySelectorAll(".conductor-keep input")) {
      input.placeholder = keep[input.name] ?? "";
      input.title = input.placeholder ? shown.source || "" : ""; // the source belongs to the grey value
    }
  }

  // Fleecing storages are offered per node: what all the selected guests' nodes can use.
  const fixedFleecing = ["", "default", "off"];
  let allFleecing = null;
  function setFleecing(nodes) {
    const select = field("fleecing");
    allFleecing ??= [...select.options].filter((o) => !fixedFleecing.includes(o.value)).map((o) => o.value);
    for (const option of [...select.options]) if (!fixedFleecing.includes(option.value)) option.remove();
    let names = allFleecing;
    for (const node of nodes) {
      const usable = data.fleecing_by_node[node] || [];
      names = names.filter((name) => usable.includes(name));
    }
    for (const name of names) select.append(new Option(name, name));
  }

  function openBulk(section) {
    form.reset();
    updateBar();
    setFleecing(selected().map((box) => (data.guests[box.value] || {}).node));
    field("fleecing").value = "";
    showSection(section);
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
    } else if (el.matches("select") && el.form?.classList.contains("js-guest-form")) refreshPlaceholders(el.form);
  });

  document.addEventListener("click", (event) => {
    const target = event.target;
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
      if (row) window.showGuestSettings?.(row);
      return;
    }
    const add = target.closest(".js-conductor-add-window");
    if (add) {
      const template = add.parentElement.querySelector(".js-conductor-window-template");
      add.before(template.content.cloneNode(true));
      uncheckInherit(add.closest("[data-conductor-windows]"));
      return;
    }
    const remove = target.closest(".js-conductor-remove-window");
    if (remove) {
      const block = remove.closest("[data-conductor-windows]");
      remove.closest(".conductor-window").remove();
      uncheckInherit(block);
    }
  });

  // Editing a route's windows means they are its own: "inherit" is switched off.
  function uncheckInherit(block) {
    const box = block && block.querySelector(".js-conductor-inherit-windows");
    if (box) box.checked = false;
  }
  document.addEventListener("input", (event) => {
    const block = event.target.closest("[data-conductor-windows]");
    if (block && !event.target.classList.contains("js-conductor-inherit-windows")) uncheckInherit(block);
  });

  if (dialog) {
    dialog.addEventListener("close", () => {
      form.reset();
      showSection(null);
      updateBar();
    });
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
