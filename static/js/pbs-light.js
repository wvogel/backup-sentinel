// ── Maintenance lights of the cluster diagram, kept current ──────────────────
// The lights (the dot with its word at a PBS box) and their dialogs are part of
// the page; what they say comes from the conductor's last tick. While the page
// stays open this asks for the lights again every few seconds
// (`data-lights-fragment`, read-only) and puts the new state in place: the
// badge, and in the dialog what runs and what is due - open or not. The
// dialog's forms are not touched. Without a recent tick the badges are hidden:
// an old state is not shown as the current one. A page loaded before the first
// tick (right after a restart) has no lights yet: they are put in once the
// fragment names them - the badge into its box (`data-light-slot`), the dialog
// asked for once (`?dialogs=1`).
(function () {
  const root = document.querySelector("[data-lights-fragment]");
  if (!root) return;
  const EVERY_MS = 10000;
  let busy = false;
  let added = false;

  const badges = (id) => document.querySelectorAll(`.topo-light[data-open-dialog="pbs-light-${id}"]`);

  // true when the page has no dialog for this light yet
  function put(section) {
    const id = section.dataset.light;
    const badge = section.querySelector(".topo-light");
    const own = section.querySelector("dialog");
    if (own && !document.getElementById(own.id)) root.after(document.importNode(own, true));
    if (badge && document.getElementById("pbs-light-" + id)) {
      // always the last element of the header
      document.querySelectorAll(`[data-light-slot="${id}"]`).forEach((slot) => {
        if (slot.querySelector(".topo-light")) return;
        slot.append(badge.cloneNode(true));
        added = true;
      });
    }
    badges(id).forEach((old) => {
      old.hidden = false;
      if (badge && old.outerHTML !== badge.outerHTML) old.replaceWith(badge.cloneNode(true));
    });
    const dialog = document.getElementById("pbs-light-" + id);
    if (!dialog) return true;
    const part = (name) => section.querySelector(`[data-part="${name}"]`);
    const live = dialog.querySelector("[data-light-live]");
    // not while the pointer or the keyboard is on a row: its tooltip would lose its element
    if (live && part("status") && live.innerHTML !== part("status").innerHTML && !live.querySelector(":hover, :focus")) {
      live.innerHTML = part("status").innerHTML;
    }
    const asof = dialog.querySelector("[data-light-asof]");
    if (asof && part("asof")) asof.textContent = part("asof").textContent;
    const free = dialog.querySelector("[data-light-free]");
    if (free && part("free")) free.textContent = part("free").textContent;
    return false;
  }

  async function sections(query) {
    const response = await fetch(root.dataset.lightsFragment + query, { cache: "no-store", credentials: "same-origin" });
    if (response.status === 204) return [];
    if (!response.ok) return null;
    const doc = new DOMParser().parseFromString(await response.text(), "text/html");
    return [...doc.querySelectorAll("section[data-light]")];
  }

  async function refresh() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      let found = await sections("");
      if (!found) return;
      let missing = false;
      found.forEach((section) => { missing = put(section) || missing; });
      if (missing) {
        found = (await sections("?dialogs=1")) || found;
        found.forEach(put);
      }
      // a new badge can change a box's height: the diagram draws its lines again
      if (added) window.dispatchEvent(new Event("resize"));
      added = false;
      const seen = new Set(found.map((section) => "pbs-light-" + section.dataset.light));
      document.querySelectorAll(".topo-light[data-open-dialog^='pbs-light-']").forEach((b) => {
        if (!seen.has(b.dataset.openDialog)) b.hidden = true;
      });
    } catch (_e) {
      // offline or restarting: the next round asks again
    } finally {
      busy = false;
    }
  }

  setInterval(refresh, EVERY_MS);
  if (!document.querySelector(".topo-light[data-open-dialog^='pbs-light-']")) refresh();
  document.addEventListener("visibilitychange", refresh);
})();
