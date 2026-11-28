// ── Conductor settings on the cluster page ───────────────────────────────────
// Guest selection and the bar above the table, the dialog that edits the
// selected guests, and the repeatable transfer windows of a route.
(function () {
  const bar = document.querySelector(".js-conductor-bar");
  const dialog = document.getElementById("conductor-bulk");
  const rows = () => [...document.querySelectorAll(".js-conductor-row")];
  const selected = () => rows().filter((box) => box.checked);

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
      ids.replaceChildren(
        ...chosen.map((box) => {
          const input = document.createElement("input");
          input.type = "hidden";
          input.name = "vm_ids";
          input.value = box.value;
          return input;
        }),
      );
      const count = dialog.querySelector(".js-conductor-count");
      if (count) count.textContent = "(" + chosen.length + ")";
    }
  }

  // Only the fields of one section are active (disabled ones are not posted).
  function showSection(name) {
    if (!dialog) return;
    for (const section of dialog.querySelectorAll("[data-section]")) {
      const on = section.dataset.section === name;
      section.classList.toggle("hidden", !on);
      for (const field of section.querySelectorAll("input, select")) field.disabled = !on;
    }
    toggleDependent();
  }

  // The storage / route pickers only matter for "own target" / "route".
  function toggleDependent() {
    if (!dialog) return;
    for (const [trigger, wanted, dependent] of [
      [".js-conductor-backup", "storage", ".js-conductor-storage"],
      [".js-conductor-offsite", "route", ".js-conductor-route"],
    ]) {
      const select = dialog.querySelector(trigger);
      const box = dialog.querySelector(dependent);
      const on = !select.disabled && select.value === wanted;
      box.classList.toggle("hidden", !on);
      box.querySelector("select").disabled = !on;
    }
  }

  document.addEventListener("change", (event) => {
    const el = event.target;
    if (el.classList.contains("js-conductor-row")) updateBar();
    else if (el.classList.contains("js-conductor-all")) {
      for (const box of rows()) {
        if (box.closest("tr").offsetParent !== null) box.checked = el.checked;
      }
      updateBar();
    } else if (dialog && dialog.contains(el) && el.matches("select")) toggleDependent();
  });

  document.addEventListener("click", (event) => {
    const target = event.target;
    const opener = target.closest("[data-conductor-section]");
    if (opener && dialog) {
      showSection(opener.dataset.conductorSection);
      dialog.showModal();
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
      const box = document.querySelector('.js-conductor-row[data-vmid="' + decide.dataset.conductorDecide + '"]');
      if (box) {
        box.checked = true;
        updateBar();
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

  if (dialog) dialog.addEventListener("close", () => showSection(null));
  // The select-all box sits in a sortable header: neither its click nor its
  // keys (space) may sort the table.
  const all = document.querySelector(".js-conductor-all");
  if (all) {
    for (const type of ["click", "keydown"]) all.addEventListener(type, (event) => event.stopPropagation());
  }
  updateBar();
})();
