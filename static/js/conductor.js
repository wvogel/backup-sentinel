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
    const rows = guestForm.querySelectorAll(".conductor-keep");
    fillKeepRow(rows[0], kinds[kind] || {});
    // The offsite copy: by the chosen route (or the cluster's default one) and the target storage. Without a
    // copy the row is hidden and its fields are not sent (the guest's own offsite retention goes with it).
    const box = guestForm.querySelector(".js-keep-offsite");
    if (!box) return;
    const choice = guestForm.elements.offsite.value;
    const route = choice === "default" ? guestForm.dataset.defaultRoute : choice.startsWith("route:") ? choice.slice(6) : "";
    const none = !route || target === "none";
    box.hidden = none;
    for (const input of box.querySelectorAll("input")) input.disabled = none;
    const byStorage = JSON.parse(guestForm.dataset.retentionOffsite || "{}")[route] || {};
    fillKeepRow(rows[1], byStorage[storage] || {});
  }

  // One retention row of a guest's form: the grey values (none while one field is filled: a guest's own
  // retention replaces the default whole), their source as the tooltip, and the lock of a namespace set to
  // "do not prune" (read-only, still sent, with the note below the row).
  function fillKeepRow(row, shown) {
    if (!row) return;
    const keep = shown.keep || {};
    const locked = !!shown.no_prune;
    row.classList.toggle("is-locked", locked);
    const note = row.parentElement.querySelector(":scope > .js-keep-noprune");
    if (note) note.hidden = !locked;
    const inputs = [...row.querySelectorAll("input")];
    const own = inputs.some((input) => input.value !== "");
    for (const input of inputs) {
      input.placeholder = own ? "" : (keep[input.dataset.key] ?? "");
      input.title = input.placeholder ? shown.source || "" : ""; // the source belongs to the grey value
      input.readOnly = locked;
      if (locked) input.setAttribute("aria-disabled", "true");
      else input.removeAttribute("aria-disabled");
    }
  }

  // The same in a namespace's or PBS's grid: the row's greys go while one of its fields is filled
  // and come back when all are empty again.
  function refreshGridRow(input) {
    const grid = input.closest(".conductor-keepgrid");
    if (!grid) return;
    const prefix = input.name.slice(0, input.name.lastIndexOf(".") + 1);
    const row = [...grid.querySelectorAll("input[type=number]")].filter((el) => el.name.startsWith(prefix));
    const own = row.some((el) => el.value !== "");
    for (const el of row) {
      if (own && el.placeholder) {
        el.dataset.grey = el.placeholder;
        el.dataset.greyTitle = el.title;
        el.placeholder = el.title = "";
      } else if (!own && el.dataset.grey) {
        el.placeholder = el.dataset.grey;
        el.title = el.dataset.greyTitle || "";
      }
    }
  }
  document.addEventListener("input", (event) => {
    const el = event.target;
    if (!el.matches || !el.matches("input[type=number]")) return;
    if (el.closest(".conductor-keep") && el.form?.classList.contains("js-guest-form")) refreshPlaceholders(el.form);
    else refreshGridRow(el);
  });

  // Fleecing storages are offered per node: what all the selected guests' nodes can use.
  const fixedFleecing = ["", "default", "off"];
  let allFleecing = null;
  function setFleecing(nodes) {
    const select = field("fleecing");
    // [id, text]: the text may name the pool behind the id ("local-lvm | pve/data")
    allFleecing ??= [...select.options].filter((o) => !fixedFleecing.includes(o.value)).map((o) => [o.value, o.text]);
    for (const option of [...select.options]) if (!fixedFleecing.includes(option.value)) option.remove();
    let names = allFleecing;
    for (const node of nodes) {
      const usable = data.fleecing_by_node[node] || [];
      names = names.filter(([name]) => usable.includes(name));
    }
    for (const [name, text] of names) select.append(new Option(text, name));
  }

  function openBulk(section) {
    form.reset();
    for (const box of form.querySelectorAll(".js-hourly")) box.hidden = true;
    updateBar();
    setFleecing(selected().map((box) => (data.guests[box.value] || {}).node));
    field("fleecing").value = "";
    showSection(section);
    dialog.showModal();
  }

  // stage 3 (D1/D2): the fields of the hourly cadence show while "hourly" is chosen.
  document.addEventListener("change", (event) => {
    const el = event.target;
    if (!el.matches('select[name="cadence"]')) return;
    const box = el.form?.querySelector(".js-hourly");
    if (box) box.hidden = el.value !== "hourly";
  });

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

// ── A namespace's "do not prune" box and the takeover of a datastore ─────────
// "Do not prune" disables (and greys) the keep fields of its grid: disabled fields post nothing, so the
// stored values stay. The confirm box of "Aktiv schalten …" is loaded when it opens (a fresh checklist from
// the PBS); its button is enabled only when nothing blocks and every stricter retention is confirmed (the
// server checks the same).
(function () {
  function noPruneGrid(box) {
    const label = box.closest("label");
    let next = label && label.nextElementSibling;
    while (next && !next.classList.contains("conductor-keepgrid")) next = next.nextElementSibling;
    return next;
  }
  function applyNoPrune(box) {
    const grid = noPruneGrid(box);
    if (!grid) return;
    grid.classList.toggle("is-no-prune", box.checked);
    for (const input of grid.querySelectorAll("input")) input.disabled = box.checked;
  }
  function updateTakeSubmit(form) {
    const submit = form && form.querySelector(".js-takeover-submit");
    if (!submit) return;
    const confirms = [...form.querySelectorAll(".js-takeover-confirm")];
    submit.disabled = submit.dataset.blocked === "1" || !confirms.every((box) => box.checked);
    // "Confirm every stricter retention first" goes once they are (the "blocked" text stays).
    const why = form.querySelector(".js-takeover-confirm-why");
    if (why) why.hidden = confirms.every((box) => box.checked);
  }
  async function openTakeover(button) {
    const dialog = document.getElementById(button.dataset.takeoverOpen);
    if (!dialog) return;
    const body = dialog.querySelector(".js-takeover-body");
    if (dialog.open) return;
    // The loading text is kept once per dialog; each open gets a number, and an answer is shown only while
    // the dialog is still open from that same open (closed meanwhile, or opened again: dropped).
    if (dialog._loading === undefined) dialog._loading = body.innerHTML;
    const opened = (dialog._opened || 0) + 1;
    dialog._opened = opened;
    const current = () => dialog.open && dialog._opened === opened;
    dialog.addEventListener("close", () => { body.innerHTML = dialog._loading; }, { once: true });
    body.innerHTML = dialog._loading;
    dialog.showModal();
    try {
      const response = await fetch(button.dataset.takeoverUrl, { credentials: "same-origin" });
      if (!response.ok) throw new Error(String(response.status));
      const html = await response.text();
      if (!current()) return;
      body.innerHTML = html;
      updateTakeSubmit(body.querySelector(".js-takeover-form"));
    } catch (error) {
      if (!current()) return;
      body.replaceChildren(dialog.querySelector(".js-takeover-failed").content.cloneNode(true));
    }
  }
  document.addEventListener("click", (event) => {
    const opener = event.target.closest("[data-takeover-open]");
    if (opener) {
      event.preventDefault();
      openTakeover(opener);
    }
  });
  // stage 3 (D1/D2): the fields of the hourly cadence show while "hourly" is chosen.
  document.addEventListener("change", (event) => {
    const el = event.target;
    if (!el.matches('select[name="cadence"]')) return;
    const box = el.form?.querySelector(".js-hourly");
    if (box) box.hidden = el.value !== "hourly";
  });

  document.addEventListener("change", (event) => {
    const el = event.target;
    if (el.classList.contains("js-conductor-no-prune")) applyNoPrune(el);
    else if (el.classList.contains("js-takeover-confirm")) updateTakeSubmit(el.form);
  });
})();

// ── stage 3: "alle bestätigen" in the confirm box of a cluster's takeover ─────
// Ticks every dropped pair; the change event of the last one lets the takeover wiring above enable the button.
(function () {
  document.addEventListener("change", (event) => {
    const all = event.target;
    if (!all.classList || !all.classList.contains("js-cluster-confirm-all") || !all.form) return;
    const boxes = [...all.form.querySelectorAll(".js-takeover-confirm")];
    for (const box of boxes) box.checked = all.checked;
    if (boxes.length) boxes[boxes.length - 1].dispatchEvent(new Event("change", { bubbles: true }));
  });
})();
