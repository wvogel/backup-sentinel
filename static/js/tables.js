// ── Table interaction ────────────────────────────────────────────────────────

// ── Sortierbare Tabellen ─────────────────────────────────────────────────────
for (const table of document.querySelectorAll(".js-sortable-table")) {
  const tbody = table.tBodies[0];
  if (!tbody) {
    continue;
  }

  const headers = Array.from(table.tHead?.rows[0]?.cells || []);
  for (const [index, header] of headers.entries()) {
    if (!header.classList.contains("sortable")) {
      continue;
    }

    const sortRows = () => {
      const currentDirection = header.dataset.direction === "asc" ? "asc" : (header.dataset.direction === "desc" ? "desc" : "none");
      const nextDirection = currentDirection === "asc" ? "desc" : "asc";
      // Open detail rows (VM history) would be sorted as rows of their own.
      for (const detail of tbody.querySelectorAll(".vm-detail-row")) {
        detail.previousElementSibling?.classList.remove("is-expanded");
        detail.previousElementSibling?.setAttribute("aria-expanded", "false");
        detail.remove();
      }
      const rows = Array.from(tbody.rows);
      const sortType = header.dataset.sortType || "text";

      for (const otherHeader of headers) {
        otherHeader.setAttribute("aria-sort", "none");
        if (otherHeader !== header) {
          otherHeader.dataset.direction = "none";
        }
      }

      rows.sort((leftRow, rightRow) => {
        const leftCell = leftRow.cells[index];
        const rightCell = rightRow.cells[index];
        const leftValue = (leftCell?.dataset.sortValue || leftCell?.textContent || "").trim();
        const rightValue = (rightCell?.dataset.sortValue || rightCell?.textContent || "").trim();

        if (sortType === "number") {
          return Number(leftValue) - Number(rightValue);
        }

        return leftValue.localeCompare(rightValue, undefined, {
          numeric: true,
          sensitivity: "base",
        });
      });

      if (nextDirection === "desc") {
        rows.reverse();
      }

      tbody.append(...rows);
      header.dataset.direction = nextDirection;
      header.setAttribute("aria-sort", nextDirection === "asc" ? "ascending" : "descending");
    };

    header.addEventListener("click", sortRows);
    header.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        sortRows();
      }
    });
  }
}

function applyRowVisibility(row) {
  const byNode = row.dataset.hiddenByNode === "true";
  const byStats = row.dataset.hiddenByStats === "true";
  const byProblems = row.dataset.hiddenByProblems === "true";
  row.classList.toggle("hidden", byNode || byStats || byProblems);
}

// "Only problems": server-side flag (data-tags "problem") or a running backup
// flagged as slow by the live status (data-running-warning).
function rowHasProblem(row) {
  return (row.dataset.tags || "").split(" ").includes("problem") || Boolean(row.dataset.runningWarning);
}

for (const button of document.querySelectorAll(".js-problem-filter")) {
  const table = button.closest(".table-card")?.querySelector("table");
  const rows = Array.from(table?.tBodies?.[0]?.rows || []);
  const count = button.querySelector(".js-problem-count");
  let active = false;

  const apply = () => {
    if (count) count.textContent = rows.filter(rowHasProblem).length;
    for (const row of rows) {
      row.dataset.hiddenByProblems = active && !rowHasProblem(row) ? "true" : "false";
      applyRowVisibility(row);
    }
    button.classList.toggle("is-active", active);
    button.setAttribute("aria-pressed", String(active));
    scheduleAutosize();
  };

  button.addEventListener("click", () => {
    active = !active;
    apply();
  });
  // Live status may flag/unflag slow backups.
  document.addEventListener("backup-progress-updated", apply);
}

for (const list of document.querySelectorAll(".js-node-filter-list")) {
  const container = list.closest(".table-card");
  const table = container?.querySelector(".js-node-filter-table");
  const tbody = table?.tBodies?.[0];
  const emptyState = container?.querySelector(".vm-filter-empty");
  if (!table || !tbody) {
    continue;
  }

  const rows = Array.from(tbody.rows);
  let activeNode = "";

  const applyNodeFilter = () => {
    for (const row of rows) {
      const passes = !activeNode || row.dataset.nodeName === activeNode;
      row.dataset.hiddenByNode = passes ? "false" : "true";
      applyRowVisibility(row);
    }

    for (const button of list.querySelectorAll(".node-filter-button[data-node-filter]")) {
      const buttonNode = button.dataset.nodeFilter || "";
      button.classList.toggle("is-active", buttonNode === activeNode || (!activeNode && buttonNode === ""));
    }

    if (emptyState) {
      const visibleRows = rows.filter((r) => !r.classList.contains("hidden")).length;
      emptyState.classList.toggle("hidden", visibleRows !== 0);
    }

    scheduleAutosize();
  };

  for (const button of list.querySelectorAll(".node-filter-button[data-node-filter]")) {
    button.addEventListener("click", () => {
      const nextNode = button.dataset.nodeFilter || "";
      activeNode = activeNode === nextNode ? "" : nextNode;
      applyNodeFilter();
    });
  }

  // A node in the diagram's cluster box picks the same filter and brings the table into view.
  for (const pick of document.querySelectorAll("[data-node-pick]")) {
    pick.addEventListener("click", () => {
      activeNode = pick.dataset.nodePick || "";
      applyNodeFilter();
      list.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }
}

for (const tileGroup of document.querySelectorAll(".js-stat-filter-tiles")) {
  const targetId = tileGroup.dataset.filterTarget;
  const table = targetId ? document.querySelector(targetId) : null;
  const tbody = table?.tBodies?.[0];
  if (!tbody) {
    continue;
  }

  const rows = Array.from(tbody.rows);
  const activeTags = new Set();

  const applyStatFilter = () => {
    for (const row of rows) {
      const tags = new Set((row.dataset.tags || "").split(" ").filter(Boolean));
      const passes = activeTags.size === 0 || [...activeTags].some((tag) => tags.has(tag));
      row.dataset.hiddenByStats = passes ? "false" : "true";
      applyRowVisibility(row);
    }

    for (const tile of tileGroup.querySelectorAll("[data-tile-filter]")) {
      tile.classList.toggle("is-filter-active", activeTags.has(tile.dataset.tileFilter));
    }

    scheduleAutosize();
  };

  for (const tile of tileGroup.querySelectorAll("[data-tile-filter]")) {
    tile.style.cursor = "pointer";
    tile.addEventListener("click", () => {
      window.showTab?.("overview"); // the table is there
      const tag = tile.dataset.tileFilter;
      if (activeTags.has(tag)) {
        activeTags.delete(tag);
      } else {
        activeTags.add(tag);
      }
      applyStatFilter();
    });
  }
}

// ── Auto-fit column widths (minimize wrapping) ───────────────────────────────
// Sizes every column to its natural single-line width. Only when the table is
// wider than its container something gives way: first the optional column goes
// compact (an icon), then designated columns wrap — the ones with the lowest
// `data-wrappable` priority first — so rows stay one line as long as possible.
function setColumnWrap(table, shouldWrap) {
  for (const row of table.rows) {
    // An expanded row is one cell over all columns, not a column: its content (forms, hints) always
    // wraps. "nowrap" there would make a long hint as wide as its text and the table with it.
    if (row.classList.contains("vm-detail-row")) {
      for (const cell of row.cells) cell.style.whiteSpace = "";
      continue;
    }
    const cells = row.cells;
    for (let i = 0; i < cells.length; i++) {
      cells[i].style.whiteSpace = shouldWrap(i) ? "" : "nowrap";
    }
  }
}

const SPARK_STEP = 6; // 4 px bar + 2 px gap per day (matches style.css); 4 when dense (3 px + 1 px)
const SPARK_MIN_DAYS = 8;

// Show only the most recent `days` bars (null = all). Narrow screens get fewer
// days instead of thinner bars; the column header says how many.
function setSparkDays(table, days) {
  for (const spark of table.querySelectorAll(".sparkline")) {
    const bars = spark.children;
    const hide = days === null ? 0 : bars.length - days;
    for (let i = 0; i < bars.length; i++) {
      bars[i].hidden = i < hide;
    }
  }
  const head = table.querySelector(".js-spark-head");
  if (head) {
    head.dataset.label ??= head.textContent;
    head.textContent = days === null ? head.dataset.label : T("cluster.th_days").replace("{days}", days - 1);
  }
}

// Set on a table whose optional columns (th/td.col-optional) give way to make
// room: first they shrink to an icon (COMPACT: CSS swaps their content) before
// anything wraps; only when wrapping does not help either they are hidden.
const OPTIONAL_COMPACT = "optional-compact";
const OPTIONAL_HIDDEN = "optional-hidden";
// The two steps between "compact" and "hide": thinner bars, smaller cell
// padding and a narrower plan column (DENSE); date and time of the last backup
// on two lines, which also lets the other units wrap at their boundaries (STACKED).
const DENSE = "is-dense";
const STACKED = "date-stacked";

function autosizeTable(table) {
  const wrapper = table.closest(".table-scroll") || table.parentElement;
  const head = table.tHead?.rows?.[0];
  if (!wrapper || !head || !table.tBodies[0]) {
    return;
  }

  // On phones the table is restyled into stacked cards (see CSS); column sizing
  // is meaningless there, so clear any inline wrapping styles and bail.
  if (window.matchMedia && window.matchMedia("(max-width: 640px)").matches) {
    table.classList.remove(OPTIONAL_COMPACT, OPTIONAL_HIDDEN, DENSE, STACKED);
    setColumnWrap(table, () => true);
    setSparkDays(table, null);
    return;
  }

  // Columns allowed to wrap, ordered so the lowest priority gives way first.
  const wrapOrder = Array.from(head.cells)
    .map((header, index) => ({ index, priority: Number(header.dataset.wrappable) }))
    .filter((entry) => Number.isFinite(entry.priority) && entry.priority > 0)
    .sort((a, b) => a.priority - b.priority)
    .map((entry) => entry.index);

  const fits = () => table.scrollWidth <= wrapper.clientWidth + 1;
  // Let columns wrap, one at a time, lowest priority first; true once it fits.
  const wrapUntilFits = () => {
    const wrapped = new Set();
    for (const index of wrapOrder) {
      wrapped.add(index);
      setColumnWrap(table, (i) => wrapped.has(i));
      if (fits()) {
        return true;
      }
    }
    return false;
  };

  // Start with everything on a single line so the browser sizes each column to
  // its natural width (the optional column in its full form).
  table.classList.remove(OPTIONAL_COMPACT, OPTIONAL_HIDDEN, DENSE, STACKED);
  setColumnWrap(table, () => false);
  setSparkDays(table, null);
  if (fits()) {
    return; // step 0: nothing wrapped, the optional column in full
  }

  // Too wide. What gives way, in this order, each step only if the one before
  // does not fit: 1 the optional column shrinks to an icon; 2 dense (thinner
  // bars, less padding); 3 date and time on two lines, and only then may units
  // wrap at their boundaries (name | markers); 4 the optional column is hidden;
  // 5 fewer days of the trend, the very last: it is the picture of the month.
  const optional = table.querySelector(".col-optional");
  if (optional) {
    table.classList.add(OPTIONAL_COMPACT);
    if (fits()) {
      return;
    }
  }
  table.classList.add(DENSE);
  if (fits()) {
    return;
  }
  table.classList.add(STACKED);
  if (fits() || wrapUntilFits()) {
    return;
  }
  if (optional) {
    table.classList.add(OPTIONAL_HIDDEN);
    setColumnWrap(table, () => false);
    if (fits() || wrapUntilFits()) {
      return;
    }
  }

  // Still too wide with every wrappable column wrapped: only now show fewer
  // days in the bar chart (bars keep their width).
  const spark = table.querySelector(".sparkline");
  if (spark) {
    const excess = table.scrollWidth - wrapper.clientWidth;
    const total = spark.children.length;
    const step = table.classList.contains(DENSE) ? SPARK_STEP - 2 : SPARK_STEP;
    setSparkDays(table, Math.max(SPARK_MIN_DAYS, total - Math.ceil(excess / step)));
    if (table.scrollWidth <= wrapper.clientWidth + 1) {
      return;
    }
  }

  // Even that isn't enough (e.g. narrow phone): a clean single-line layout with
  // horizontal scroll beats cells that break character-by-character, so revert
  // to no wrapping and let the container scroll.
  setColumnWrap(table, () => false);
}

let autosizeFrame = 0;
function scheduleAutosize() {
  if (autosizeFrame) {
    cancelAnimationFrame(autosizeFrame);
  }
  autosizeFrame = requestAnimationFrame(() => {
    autosizeFrame = 0;
    for (const table of document.querySelectorAll(".js-autosize-table")) {
      autosizeTable(table);
    }
  });
}

scheduleAutosize();
window.addEventListener("resize", scheduleAutosize);
// Also re-fit when a table's container changes width without a window resize
// (late layout, scrollbar appearing, zoom).
if (window.ResizeObserver) {
  // Width only: autosizing itself changes row heights, which must not re-trigger it.
  const widths = new WeakMap();
  const observer = new ResizeObserver((entries) => {
    let changed = false;
    for (const entry of entries) {
      const width = Math.round(entry.contentRect.width);
      if (widths.get(entry.target) !== width) {
        widths.set(entry.target, width);
        changed = true;
      }
    }
    if (changed) {
      scheduleAutosize();
    }
  });
  for (const table of document.querySelectorAll(".js-autosize-table")) {
    observer.observe(table.closest(".table-scroll") || table.parentElement);
  }
}
if (document.fonts && document.fonts.ready) {
  document.fonts.ready.then(scheduleAutosize);
}
