// ── Tabs (settings page, cluster page) ───────────────────────────────────────
// Markup: a `.settings-tabs[role=tablist]` bar of `[role=tab][data-tab][aria-controls]`
// buttons and one `[role=tabpanel]` per tab. The active tab is the URL hash
// (#cluster, #run, …). A hash that names an element inside a panel opens that
// panel, so existing links and the redirects after saving keep working. Without
// JS all panels stay visible. A bar with `data-scroll-target` scrolls to such an
// element; otherwise the tab bar stays in view.
//
// `showTab(key)` opens a tab from other scripts; after a switch the window gets
// a `resize` event, so layouts measured while the panel was hidden redo
// themselves (tables, diagram).
(function () {
  const bars = [...document.querySelectorAll('.settings-tabs[role="tablist"]')];
  if (!bars.length) return;

  function setup(bar) {
    const tabs = [...bar.querySelectorAll('[role="tab"]')];
    const panels = tabs.map((tab) => document.getElementById(tab.getAttribute("aria-controls")));
    const scrollToTarget = bar.hasAttribute("data-scroll-target");

    function activate(key, { focus = false } = {}) {
      let changed = false;
      tabs.forEach((tab, i) => {
        const on = tab.dataset.tab === key;
        if (on && panels[i].hidden) changed = true;
        tab.classList.toggle("is-active", on);
        tab.setAttribute("aria-selected", on ? "true" : "false");
        tab.tabIndex = on ? 0 : -1;
        panels[i].hidden = !on;
        if (on && focus) tab.focus();
      });
      if (changed) window.dispatchEvent(new Event("resize"));
    }

    // The tab a hash points at: the tab itself or the one holding the element.
    function fromHash() {
      let id = "";
      try {
        id = location.hash.length > 1 ? decodeURIComponent(location.hash.slice(1)) : "";
      } catch (_e) {
        // a malformed % in the hash: open the default tab
      }
      const own = tabs.find((tab) => tab.dataset.tab === id);
      const target = !own && id && document.getElementById(id);
      const panel = target && target.closest('[role="tabpanel"]');
      const holder = panel && tabs.find((tab) => tab.getAttribute("aria-controls") === panel.id);
      activate((own || holder || tabs[0]).dataset.tab);
      // A link to a row with a folded form (a maintenance window's edit form): open it.
      const fold = target && target.querySelector("details[data-open-on-target]");
      if (fold) fold.open = true;
      if (target && holder && scrollToTarget) target.scrollIntoView({ block: "center" });
    }

    bar.addEventListener("click", (event) => {
      const tab = event.target.closest('[role="tab"]');
      if (!tab) return;
      activate(tab.dataset.tab);
      history.replaceState(null, "", "#" + tab.dataset.tab);
    });
    // Arrow keys move between tabs (WAI-ARIA tabs pattern).
    bar.addEventListener("keydown", (event) => {
      const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
      if (!step) return;
      const current = tabs.findIndex((t) => t.classList.contains("is-active"));
      const next = tabs[(current + step + tabs.length) % tabs.length];
      activate(next.dataset.tab, { focus: true });
      history.replaceState(null, "", "#" + next.dataset.tab);
      event.preventDefault();
    });
    window.addEventListener("hashchange", fromHash);
    fromHash();
    // The browser scrolls to the hash's element once the page has loaded; the
    // tab bar belongs in view instead.
    if (location.hash && !scrollToTarget) {
      window.scrollTo(0, 0);
      window.addEventListener("load", () => requestAnimationFrame(() => window.scrollTo(0, 0)), { once: true });
    }
    bar.showTab = (key) => {
      activate(key);
      history.replaceState(null, "", "#" + key);
    };
  }

  bars.forEach(setup);
  window.showTab = (key) => {
    for (const bar of bars) if (bar.querySelector('[data-tab="' + key + '"]')) bar.showTab(key);
  };
})();
