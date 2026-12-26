// ── Maintenance lights of the cluster diagram, kept current ──────────────────
// The lights (the dot with its word at a PBS box) and their dialogs are part of
// the page; what they say comes from the conductor's last tick. While the page
// stays open this asks for the lights again every few seconds
// (`data-lights-fragment`, read-only) and puts the new state in place: the
// badge, and in the dialog what runs and what is due - open or not. The
// dialog's forms are not touched. Without a recent tick the badges are hidden:
// an old state is not shown as the current one.
(function () {
  const root = document.querySelector("[data-lights-fragment]");
  if (!root) return;
  const EVERY_MS = 10000;
  let busy = false;

  const badges = (id) => document.querySelectorAll(`.topo-light[data-open-dialog="pbs-light-${id}"]`);

  function put(section) {
    const id = section.dataset.light;
    const badge = section.querySelector(".topo-light");
    badges(id).forEach((old) => {
      old.hidden = false;
      if (badge && old.outerHTML !== badge.outerHTML) old.replaceWith(badge.cloneNode(true));
    });
    const dialog = document.getElementById("pbs-light-" + id);
    if (!dialog) return;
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
  }

  async function refresh() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      const response = await fetch(root.dataset.lightsFragment, { cache: "no-store", credentials: "same-origin" });
      if (response.status === 204) {
        document.querySelectorAll(".topo-light[data-open-dialog^='pbs-light-']").forEach((b) => { b.hidden = true; });
      } else if (response.ok) {
        const doc = new DOMParser().parseFromString(await response.text(), "text/html");
        const seen = new Set();
        doc.querySelectorAll("section[data-light]").forEach((section) => {
          seen.add("pbs-light-" + section.dataset.light);
          put(section);
        });
        document.querySelectorAll(".topo-light[data-open-dialog^='pbs-light-']").forEach((b) => {
          if (!seen.has(b.dataset.openDialog)) b.hidden = true;
        });
      }
    } catch (_e) {
      // offline or restarting: the next round asks again
    } finally {
      busy = false;
    }
  }

  setInterval(refresh, EVERY_MS);
  document.addEventListener("visibilitychange", refresh);
})();
