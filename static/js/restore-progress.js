// Live-refresh the running-restore card on /restore. Polls unconditionally
// while on the page — so a restore that starts *after* the page loaded (the
// queue wasn't active yet) still shows up without a manual reload — and updates
// progress in place once its card is present. The dashboard shows the same
// card for the one running restore and polls only while it is there.
(function () {
  const onDashboard = location.pathname === "/";
  if (location.pathname !== "/restore" && !(onDashboard && document.querySelector(".running-card"))) return;
  const url = "/restore/progress.json";

  // ── Live 5-minute graphs in the restore-host row ──────────────────────────
  // Each .rhost-graph box keeps a rolling per-series buffer and is redrawn as a
  // tone-in-tone line+area (line = the box border tone, fill = the panel tone)
  // from the raw numbers the poll carries; no SSH per poll (cached snapshot).
  // RAM/volumes plot the fill level over time, Disk/Network the throughput.
  const VW = 100, VH = 40, MAXN = 100; // ~5 min at the 3 s poll cadence
  const graphBoxes = [...document.querySelectorAll("[data-rhost] .rhost-graph")];

  // Persist each graph's rolling buffer + last render to localStorage, so a reload
  // or a page change doesn't drop the accumulated ~5-minute curve to empty: on load
  // we restore the last snapshot (if still within the graph's own window) and keep
  // appending. Per-viewer convenience only; every access is guarded.
  const STALE_MS = MAXN * 3000; // the graph's own window — older snapshots are dropped
  const snapKey = (box) =>
    "bs.rhost." + (box.dataset.metric || "") + (box.dataset.name ? "." + box.dataset.name : "");
  function ovEl(box) { return (box.parentElement || box).querySelector(".rhost-ov"); }
  function pctEl(box) { return box.querySelector("legend .rhost-pct"); }
  function saveSnap(box) {
    try {
      const svg = box.querySelector(".rhost-surf");
      localStorage.setItem(snapKey(box), JSON.stringify({
        t: Date.now(),
        buf: box._buf || [[], []],
        ts: box._ts || [],
        svg: svg ? svg.innerHTML : "",
        ov: ovEl(box) ? ovEl(box).innerHTML : "",
        pct: pctEl(box) ? pctEl(box).textContent : "",
      }));
    } catch (e) { /* storage blocked/full — the graph just rebuilds live */ }
  }
  function restoreSnaps() {
    for (const box of graphBoxes) {
      try {
        const raw = localStorage.getItem(snapKey(box));
        if (!raw) continue;
        const s = JSON.parse(raw);
        if (!s || !s.t || Date.now() - s.t > STALE_MS) continue;
        // A curve without the time of each sample (saved before v4.68.0) cannot say when: start anew.
        if (!Array.isArray(s.buf) || !Array.isArray(s.ts) || s.ts.length !== (s.buf[0] || []).length) continue;
        box._buf = s.buf;
        box._ts = s.ts;
        const svg = box.querySelector(".rhost-surf");
        if (svg && s.svg) svg.innerHTML = s.svg;
        if (ovEl(box) && s.ov != null) ovEl(box).innerHTML = s.ov;
        if (pctEl(box) && s.pct != null) pctEl(box).textContent = s.pct;
      } catch (e) { /* ignore a corrupt/legacy entry */ }
    }
  }
  const de = (s) => s.replace(".", ",");
  function fsize(b) {
    if (b == null) return "–";
    const u = ["B", "KB", "MB", "GB", "TB", "PB"];
    let i = 0;
    b = +b;
    while (i < u.length - 1 && b >= 1000) { b /= 1024; i++; }
    return de(b >= 100 || b === Math.round(b) ? String(Math.round(b)) : b.toFixed(1)) + " " + u[i];
  }
  function fbit(b) {
    if (b == null) return "–";
    const x = b * 8;
    if (x >= 1e9) { const g = x / 1e9; return de(g === Math.round(g) ? String(g) : g.toFixed(1)) + " Gb/s"; }
    return Math.round(x / 1e6) + " Mb/s";
  }
  const pct = (v, max) => (max > 0 ? Math.round((v / max) * 100) : 0);
  const peak = (a, b, floor) => Math.max(floor, ...a, ...(b || [floor]));
  function push(buf, v) { buf.push(Math.max(0, +v || 0)); if (buf.length > MAXN) buf.shift(); }
  function areaPath(s, max) {
    let d = `M 0 ${VH}`;
    s.forEach((v, i) => { d += ` L ${((VW * i) / Math.max(1, s.length - 1)).toFixed(2)} ${(VH * (1 - Math.min(v, max) / max)).toFixed(2)}`; });
    return d + ` L ${VW} ${VH} Z`;
  }
  function linePath(s, max) {
    let d = "";
    s.forEach((v, i) => { d += (i ? " L" : "M") + ` ${((VW * i) / Math.max(1, s.length - 1)).toFixed(2)} ${(VH * (1 - Math.min(v, max) / max)).toFixed(2)}`; });
    return d;
  }
  function draw(box, series, max, ovHTML, pctData) {
    const svg = box.querySelector(".rhost-surf");
    if (!svg || !(max > 0)) return;
    let h = "";
    series.forEach((data, i) => {
      if (!data.length) return;
      // Visible tone (accent) with a soft fill — the old --line/--panel pair was
      // nearly invisible. First series solid, further ones (read) lighter+dashed.
      if (i === 0) h += `<path d="${areaPath(data, max)}" fill="var(--accent)" fill-opacity="0.14"/>`;
      h += `<path d="${linePath(data, max)}" fill="none" stroke="var(--accent)" stroke-opacity="${i === 0 ? 0.9 : 0.5}" stroke-width="${i === 0 ? 1.8 : 1.3}"${i === 0 ? "" : ' stroke-dasharray="3 2"'} stroke-linejoin="round" vector-effect="non-scaling-stroke"/>`;
    });
    if (pctData && pctData.length) {
      // Utilization % as its own line on a fixed 0–100 scale, distinct blue.
      h += `<path d="${linePath(pctData, 100)}" fill="none" stroke="var(--running)" stroke-width="1.4" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>`;
    }
    svg.innerHTML = h;
    // The caption now lives in the cell, next to the box (sibling), not inside it.
    const el = (box.parentElement || box).querySelector(".rhost-ov");
    box._liveOv = ovHTML;
    if (el) el.innerHTML = ovHTML;
  }
  // The utilization % lives in the box headline (legend) for the rate graphs.
  function setHeadlinePct(box, text) {
    const el = box.querySelector("legend .rhost-pct");
    box._livePct = text ? `· ${text}` : "";
    if (el) el.textContent = box._livePct;
  }

  // ── The value under the pointer ───────────────────────────────────────────
  // A vertical line at the sample under the pointer, the time of that sample in the
  // graph, and in every tile the caption and the headline show what was measured
  // then instead of now: the tiles are read together, so the line stands in all of
  // them at the same moment.
  const SAMPLE_MS = 3000;
  let hover = null; // {t, box}: the moment pointed at, and the tile the pointer is in
  const two = (n) => String(n).padStart(2, "0");
  function timeOfDay(ms) {
    const d = new Date(ms);
    return `${two(d.getHours())}:${two(d.getMinutes())}:${two(d.getSeconds())}`;
  }
  function captionAt(box, i) {
    const b = box._buf, m = box.dataset.metric;
    if (m === "ram" || m === "store") {
      const used = b[0][i], total = box._total;
      if (m === "ram") return { ov: `<b>${fsize(used)}</b> <span class="mut">/ ${fsize(total)}</span>`, pct: total ? `· ${pct(used, total)} %` : "" };
      return { ov: `<b>${fsize(used)}</b> <span class="mut">/ ${fsize(total)} · ${pct(used, total)} %</span>`, pct: null };
    }
    if (m === "disk") {
      return { ov: `<span class="mut">↓</span> <b>${fsize(b[0][i])}/s</b> <span class="mut">· ↑ ${fsize(b[1][i])}/s</span>`, pct: `· ${(b[2] || [])[i] ?? 0} %` };
    }
    const busier = Math.max(b[0][i], b[1][i] || 0);
    return {
      ov: `<span class="mut">↓</span> <b>${fbit(b[0][i])}</b> <span class="mut">· ↑ ${fbit(b[1][i])}</span>`,
      pct: box._link > 0 ? `· ${Math.floor((busier / box._link) * 100)} %` : "",
    };
  }
  function marks(box) {
    if (!box._line) {
      box._line = document.createElement("span");
      box._line.className = "rhost-line";
      box._time = document.createElement("span");
      box._time.className = "rhost-time";
      box._line.hidden = box._time.hidden = true;
      box.append(box._line, box._time);
    }
    return box;
  }
  function showLive(box) {
    if (box._line) box._line.hidden = box._time.hidden = true;
    const ov = ovEl(box), p = pctEl(box);
    if (ov && box._liveOv != null) ov.innerHTML = box._liveOv;
    if (p && box._livePct != null) p.textContent = box._livePct;
  }
  function applyHover() {
    for (const box of graphBoxes) {
      const ts = box._ts || [], n = ts.length;
      if (!hover || n < 2) { showLive(box); continue; }
      let j = 0;
      for (let k = 1; k < n; k++) if (Math.abs(ts[k] - hover.t) < Math.abs(ts[j] - hover.t)) j = k;
      // This tile has no sample of that moment (its curve is younger, or has a gap there).
      if (Math.abs(ts[j] - hover.t) > SAMPLE_MS * 1.5) { showLive(box); continue; }
      marks(box);
      const x = (j / (n - 1)) * 100;
      box._line.style.left = x + "%";
      box._line.hidden = false;
      const c = captionAt(box, j), ov = ovEl(box), p = pctEl(box);
      if (ov) ov.innerHTML = c.ov;
      if (p && c.pct != null) p.textContent = c.pct;
      // The time stands once, in the tile pointed at, on the side of the line that has room.
      box._time.hidden = box !== hover.box;
      if (box === hover.box) {
        box._time.textContent = timeOfDay(ts[j]);
        box._time.style.left = x < 50 ? `calc(${x}% + 4px)` : "";
        box._time.style.right = x < 50 ? "" : `calc(${100 - x}% + 4px)`;
      }
    }
  }
  for (const box of graphBoxes) {
    box.addEventListener("mousemove", (e) => {
      const ts = box._ts || [], n = ts.length, surf = box.querySelector(".rhost-surf");
      if (n < 2 || !surf) return;
      const r = surf.getBoundingClientRect();
      const i = Math.max(0, Math.min(n - 1, Math.round(((e.clientX - r.left) / r.width) * (n - 1))));
      hover = { t: ts[i], box };
      applyHover();
    });
    box.addEventListener("mouseleave", () => { hover = null; applyHover(); });
  }
  // One poll's raw host numbers → append to each box's buffer(s) and redraw.
  function updateGraphs(res) {
    if (!res) return;
    for (const box of graphBoxes) {
      box._buf = box._buf || [[], []];
      box._ts = box._ts || [];
      const m = box.dataset.metric;
      const stamp = () => { box._ts.push(Date.now()); if (box._ts.length > MAXN) box._ts.shift(); };
      if (m === "ram" && res.ram) {
        const { used, total } = res.ram;
        box._total = total;
        stamp();
        push(box._buf[0], used);
        // % goes in the headline; overlay is just "used / total".
        draw(box, [box._buf[0]], total, `<b>${fsize(used)}</b> <span class="mut">/ ${fsize(total)}</span>`);
        setHeadlinePct(box, total ? `${pct(used, total)} %` : "");
      } else if (m === "store") {
        const s = (res.stores || []).find((x) => x.name === box.dataset.name);
        if (!s) continue;
        box._total = s.total;
        stamp();
        push(box._buf[0], s.used);
        draw(box, [box._buf[0]], s.total, `<b>${fsize(s.used)}</b> <span class="mut">/ ${fsize(s.total)} · ${pct(s.used, s.total)} %</span>`);
      } else if (m === "disk" && res.io) {
        stamp();
        push(box._buf[0], res.io.disk_write);
        push(box._buf[1], res.io.disk_read);
        box._buf[2] = box._buf[2] || [];
        push(box._buf[2], res.io.disk_util ?? 0);
        const max = res.io.disk_max || peak(box._buf[0], box._buf[1], 1);
        // ↓ = write (schreiben), ↑ = read (lesen); the headline % is the real disk
        // utilization (busy time) — also drawn as its own 0–100% line in the graph.
        draw(box, [box._buf[0], box._buf[1]], max, `<span class="mut">↓</span> <b>${fsize(res.io.disk_write)}/s</b> <span class="mut">· ↑ ${fsize(res.io.disk_read)}/s</span>`, box._buf[2]);
        setHeadlinePct(box, `${res.io.disk_util ?? 0} %`);
      } else if (m === "net" && res.io) {
        box._link = res.io.net_link || 0;
        stamp();
        push(box._buf[0], res.io.net_in);
        push(box._buf[1], res.io.net_out);
        const max = res.io.net_link || peak(box._buf[0], box._buf[1], 1);
        // ↓ = in, ↑ = out; link utilization (busier direction) in the headline.
        draw(box, [box._buf[0], box._buf[1]], max, `<span class="mut">↓</span> <b>${fbit(res.io.net_in)}</b> <span class="mut">· ↑ ${fbit(res.io.net_out)}</span>`);
        setHeadlinePct(box, `${Math.max(res.io.net_in_pct || 0, res.io.net_out_pct || 0)} %`);
      }
      saveSnap(box); // remember this box so a reload/navigation keeps the curve
    }
    // The curves moved on by a sample: the line stays at the moment pointed at.
    if (hover) applyHover();
  }

  async function tick() {
    let data;
    try {
      const res = await fetch(url, { headers: { Accept: "application/json" } });
      if (!res.ok) return;
      data = await res.json();
    } catch {
      return; // transient; try again next tick
    }
    // Rendered before the first host fetch finished: reload once it has an answer.
    if (data.host && data.host !== "loading" && document.querySelector("[data-host-loading]")) {
      location.reload();
      return;
    }
    // Rendered while the host gave no answer, and it has one now: reload for the graphs (at most once a minute).
    if (data.host === "ready" && !onDashboard && !document.querySelector("[data-rhost]")) {
      const last = Number(sessionStorage.getItem("bs.rhost.reload") || 0);
      if (Date.now() - last > 60000) {
        sessionStorage.setItem("bs.rhost.reload", String(Date.now()));
        location.reload();
        return;
      }
    }
    updateGraphs(data.res);
    // The dashboard card shows only the first running restore.
    const running = onDashboard ? (data.running || []).slice(0, 1) : data.running || [];
    const runningIds = running
      .map((r) => String(r.id))
      .sort()
      .join(",");
    const cards = [...document.querySelectorAll(".running-card")];
    const cardIds = cards
      .map((c) => c.dataset.runId)
      .sort()
      .join(",");
    // The set of running restores changed (one started or finished): reload so
    // the card list and the runs table reflect it, then update in place after.
    if (runningIds !== cardIds) {
      location.reload();
      return;
    }
    for (const r of running) {
      const card = document.querySelector(`.running-card[data-run-id="${r.id}"]`);
      if (card) {
        const ring = card.querySelector(".running-ring");
        if (ring) ring.style.setProperty("--pct", r.percent);
        const pct = card.querySelector(".js-run-pct");
        if (pct) pct.textContent = r.percent + "%";
        const phase = card.querySelector(".js-run-phase");
        if (phase) phase.textContent = r.phase;
        const prog = card.querySelector(".js-run-progress");
        if (prog) prog.textContent = r.progress;
        // What the guest is doing right now (working or quiet, load, agent, checks): rendered by the
        // server, swapped in whole; the clocks tick locally until the next poll.
        const live = document.querySelector(`.js-probe-live[data-run-id="${r.id}"]`);
        if (live) {
          live.hidden = !r.probe_html;
          live.classList.toggle("is-busy", !!r.probe_busy);
          // The VM's screen sits in the block and outlives the swap: a new address with every new picture,
          // and the old picture stays until the new one has loaded.
          const shot = live.querySelector(".js-probe-screen");
          live.innerHTML = r.probe_html || "";
          if (shot) {
            // its black place stands from the start: nothing moves when the first picture arrives
            live.appendChild(shot);
            const img = shot.querySelector("img");
            if (r.screen && img && img.getAttribute("src") !== r.screen) img.src = r.screen;
          }
          // /restore keeps the clocks at the card's right, by the cancel button: their width changes
          // every second and would push the block's lines around.
          const side = card.querySelector(".js-run-clocks");
          if (side) {
            const clocks = live.querySelector(".pl-clocks");
            side.replaceChildren(...(clocks ? clocks.childNodes : []));
            if (clocks) clocks.remove();
            side.dataset.at = Date.now();
          }
          stampLive(live);
        }
        // Live ETA (only while restoring; "" otherwise → hide). Shown permanently
        // by the ring while present.
        const eta = card.querySelector(".js-run-eta");
        if (eta) {
          if (r.eta) {
            eta.textContent = r.eta;
            eta.hidden = false;
          } else {
            eta.textContent = "";
            eta.hidden = true;
          }
        }
        // Disk bar: fill each disk up to its copied share; the one in progress pulses.
        for (const [dev, fill] of Object.entries(r.disks || {})) {
          const seg = card.querySelector(`.vol-seg[data-dev="${CSS.escape(dev)}"]`);
          if (!seg) continue;
          seg.classList.add("vol-seg-fill");
          seg.classList.toggle("is-active", fill > 0 && fill < 100);
          seg.style.setProperty("--fill", fill + "%");
        }
      }
      // The runs table lists the same run: update its status cell too, so the
      // row isn't stuck at its page-load percent while the ring climbs. The live
      // percent shows next to the running glyph; phase + progress go on the hover.
      const row = document.querySelector(`tr[data-run-id="${r.id}"]`);
      if (row) {
        const rpct = row.querySelector(".js-row-pct");
        if (rpct) rpct.textContent = r.percent + "%";
        const rstatus = row.querySelector(".js-row-status");
        if (rstatus) {
          let tip = r.phase;
          if (r.progress) tip += " · " + r.progress;
          if (r.eta) tip += " · " + r.eta; // on hover, during restoring
          rstatus.dataset.tooltip = tip;
        }
      }
    }
  }

  // The live block's clocks: data-tick="up|down" with data-secs as of the poll (data-at); widths come as
  // data-css-width (no inline styles in the markup).
  function stampLive(live) {
    live.dataset.at = Date.now();
    for (const el of live.querySelectorAll("[data-css-width]")) el.style.width = el.dataset.cssWidth + "%";
    for (const el of live.querySelectorAll("[data-css-pct]")) el.style.setProperty("--pct", el.dataset.cssPct);
  }
  function clock(secs) {
    const v = Math.max(0, Math.round(secs));
    const h = Math.floor(v / 3600);
    const m = Math.floor((v % 3600) / 60);
    const s = String(v % 60).padStart(2, "0");
    return h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
  }
  function tickLive(live) {
    const since = (Date.now() - Number(live.dataset.at || Date.now())) / 1000;
    for (const el of live.querySelectorAll("[data-tick]")) {
      const base = Number(el.dataset.secs);
      el.textContent = clock(el.dataset.tick === "up" ? base + since : base - since);
    }
  }
  const LIVE = ".js-probe-live, .js-run-clocks";
  for (const live of document.querySelectorAll(LIVE)) live.dataset.at = Date.now();
  // The VM's screen opens in a tab of its own; on the overview the click must not follow the box's link.
  const openShot = (ev) => {
    const shot = ev.target.closest && ev.target.closest(".js-probe-screen");
    if (!shot || (ev.type === "keydown" && ev.key !== "Enter")) return;
    const img = shot.querySelector("img");
    ev.preventDefault();
    ev.stopPropagation();
    if (img && img.getAttribute("src")) window.open(img.getAttribute("src"), "_blank", "noopener");
  };
  document.addEventListener("click", openShot, true);
  document.addEventListener("keydown", openShot, true);
  setInterval(() => document.querySelectorAll(LIVE).forEach(tickLive), 1000);

  // Show the last-known curves immediately, before the first poll lands, so a
  // reload or page change doesn't flash empty graphs.
  restoreSnaps();
  setInterval(tick, 3000);
  // Waiting for the host: ask sooner than the regular cadence.
  if (document.querySelector("[data-host-loading]")) setTimeout(tick, 1000);
})();
