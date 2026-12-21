// Draws the arrows of the cluster topology (templates/_topology.html): PVE → datastore and replication,
// one arrow per pair of boxes. An arrow is an outline, as thick as its line is fast (three steps), with
// the bandwidth standing in its upper line and the guests it carries below. Neighbours are joined
// straight across; arrows skipping a column (or going back, mutual backup) take a lane above or below
// all boxes. Steps per draw: fit the layout, measure, bundle edges per box pair, choose lanes, route,
// render. Only data moving right now is animated.
(function () {
  "use strict";
  var SVG_NS = "http://www.w3.org/2000/svg";
  var GAP = 18; // half the column gap
  var RADIUS = 8;

  var LANE_GAP = 20; // between a lane's arrow and the boxes: room for its guest count

  function unit(a, b) {
    var dx = b[0] - a[0], dy = b[1] - a[1], len = Math.hypot(dx, dy) || 1;
    return [dx / len, dy / len];
  }

  // Polyline with rounded corners; `radii`: one per inner point (default RADIUS).
  function rounded(points, radii) {
    var d = "M" + points[0][0] + "," + points[0][1];
    for (var i = 1; i < points.length - 1; i++) {
      var p = points[i - 1], c = points[i], n = points[i + 1];
      var want = radii ? radii[i] : RADIUS;
      var r = Math.min(want, Math.hypot(c[0] - p[0], c[1] - p[1]) / 2, Math.hypot(n[0] - c[0], n[1] - c[1]) / 2);
      var a = [c[0] - Math.sign(c[0] - p[0]) * r, c[1] - Math.sign(c[1] - p[1]) * r];
      var b = [c[0] + Math.sign(n[0] - c[0]) * r, c[1] + Math.sign(n[1] - c[1]) * r];
      d += " L" + a[0] + "," + a[1] + " Q" + c[0] + "," + c[1] + " " + b[0] + "," + b[1];
    }
    var last = points[points.length - 1];
    return d + " L" + last[0] + "," + last[1];
  }

  // One side of an arrow's body: the centre line (axis-parallel segments) moved by `h` to its right-hand
  // side (negative: left), with the corner radii that keep both sides parallel round a bend.
  function side(points, h, bend) {
    var moved = [], radii = [];
    points.forEach(function (c, i) {
      var d1 = i > 0 ? unit(points[i - 1], c) : null;
      var d2 = i < points.length - 1 ? unit(c, points[i + 1]) : null;
      var n1 = d1 && [-d1[1], d1[0]], n2 = d2 && [-d2[1], d2[0]];
      if (!n1 || !n2 || (d1[0] === d2[0] && d1[1] === d2[1])) {
        var n = n1 || n2;
        moved.push([c[0] + n[0] * h, c[1] + n[1] * h]);
        radii.push(0);
        return;
      }
      moved.push([c[0] + (n1[0] + n2[0]) * h, c[1] + (n1[1] + n2[1]) * h]);
      var inner = (d1[0] * d2[1] - d1[1] * d2[0]) * h > 0;
      radii.push(Math.max(2, bend + (inner ? -1 : 1) * Math.abs(h)));
    });
    return { points: moved, radii: radii };
  }

  // Every box as tall as the tallest one: a calm grid without stretching
  // single boxes to the height of a column holding several.
  function equalizeHeights(root, stacked) {
    var boxes = root.querySelectorAll(".topo-server, .topo-cluster");
    var tallest = 0;
    boxes.forEach(function (el) { el.style.minHeight = ""; });
    if (stacked) return;
    boxes.forEach(function (el) { tallest = Math.max(tallest, el.offsetHeight); });
    boxes.forEach(function (el) { el.style.minHeight = tallest + "px"; });
  }

  var calm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // An arrow is as thick as its line is fast: three steps, so the diagram stays calm.
  function widthOf(edge) {
    if (!edge.mbit) return 18;
    return edge.mbit >= 10000 ? 26 : edge.mbit >= 1000 ? 18 : 12;
  }

  // The head opens at 45 degrees: as long as it is wide beyond the centre line.
  function headHalf(width) {
    return width / 2 + Math.max(7, width * 0.36);
  }
  function headLength(width) {
    return headHalf(width);
  }

  // The outline of an arrow, body and head in one closed shape: along the centre line `points` (ending
  // where the head begins) and on to the tip.
  function outline(points, tip, dir, width) {
    var h = width / 2, bend = Math.max(RADIUS, h + 4);
    var right = side(points, h, bend), left = side(points, -h, bend);
    var end = points[points.length - 1], n = [-dir[1], dir[0]], big = headHalf(width);
    var back = rounded(left.points.slice().reverse(), left.radii.slice().reverse()).replace(/^M/, "L");
    return rounded(right.points, right.radii) +
      " L" + (end[0] + n[0] * big) + "," + (end[1] + n[1] * big) +
      " L" + tip[0] + "," + tip[1] +
      " L" + (end[0] - n[0] * big) + "," + (end[1] - n[1] * big) + " " + back + " Z";
  }

  function node(name, cls, parent) {
    var el = document.createElementNS(SVG_NS, name);
    if (cls) el.setAttribute("class", cls);
    if (parent) parent.appendChild(el);
    return el;
  }

  // The longest level stretch of an arrow: where its bandwidth and guest count stand.
  function levelStretch(points) {
    var best = null;
    for (var i = 1; i < points.length; i++) {
      var a = points[i - 1], b = points[i];
      if (a[1] !== b[1]) continue;
      var len = Math.abs(b[0] - a[0]);
      if (!best || len > best.len) best = { x: (a[0] + b[0]) / 2, y: a[1], len: len };
    }
    return best;
  }

  var maskCount = 0;

  // The bandwidth stands in the arrow's upper line and breaks it, like a box's heading its border; the
  // guests it carries stand below. Both only where the stretch is long enough to hold them.
  function label(svg, group, shape, r, g) {
    var at = levelStretch(r.points);
    if (!at) return;
    if (g.rate) {
      var text = node("text", "topo-rate", group);
      text.textContent = g.rate;
      text.setAttribute("x", at.x);
      text.setAttribute("y", at.y - r.width / 2);
      var wide = text.getComputedTextLength() + 10;
      if (wide > at.len - 8) {
        // Too short an arrow to hold it: above the arrow instead, if the gap between the boxes has the room.
        if (r.points.length === 2 && r.dir[0] === 1 && wide - 10 <= at.len + headLength(r.width)) {
          text.setAttribute("x", at.x + headLength(r.width) / 2);
          text.setAttribute("y", at.y - headHalf(r.width) - 8);
        } else {
          text.remove();
        }
      } else {
        var id = "topo-gap-" + ++maskCount;
        var mask = node("mask", "", svg);
        mask.setAttribute("id", id);
        mask.setAttribute("maskUnits", "userSpaceOnUse");
        var all = node("rect", "", mask), gap = node("rect", "", mask);
        [["x", -10000], ["y", -10000], ["width", 20000], ["height", 20000], ["fill", "#fff"]].forEach(function (kv) { all.setAttribute(kv[0], kv[1]); });
        [["x", at.x - wide / 2], ["y", at.y - r.width / 2 - 8], ["width", wide], ["height", 16], ["fill", "#000"]].forEach(function (kv) { gap.setAttribute(kv[0], kv[1]); });
        shape.setAttribute("mask", "url(#" + id + ")");
      }
    }
    if (g.vms) {
      var sub = node("text", "topo-vms", group);
      sub.textContent = T(g.vms === 1 ? "topology.vms_one" : "topology.vms_other").replace("{count}", g.vms);
      sub.setAttribute("x", at.x);
      sub.setAttribute("y", at.y + r.width / 2 + 13);
      if (sub.getComputedTextLength() > at.len - 4) sub.remove();
    }
  }

  // PVE storages running backups write to: the guests' recent backup
  // storages, for the rows the progress poll marks as running.
  function activeStorages(root) {
    var result = new Set();
    var data = root.querySelector(".topology-vm-storages");
    if (!data) return result;
    var byVmid = JSON.parse(data.textContent || "{}");
    document.querySelectorAll("#vm-table tbody tr.is-running[data-vmid]").forEach(function (tr) {
      (byVmid[tr.dataset.vmid] || []).forEach(function (s) { result.add(s); });
    });
    return result;
  }

  // Many columns: narrow the gaps step by step until the diagram fits.
  function fitGaps(root, stacked) {
    root.style.columnGap = "";
    if (stacked) return;
    // The arrows give room first: while they do, no box shrinks (and wraps its names); only when the
    // arrows are as short as their labels allow do the boxes give way.
    root.classList.add("is-fitting");
    var gap = parseFloat(getComputedStyle(root).columnGap) || 0;
    while (root.scrollWidth > root.clientWidth + 1 && gap > 64) {
      gap -= 8;
      root.style.columnGap = gap + "px";
    }
    root.classList.remove("is-fitting");
  }

  // Box geometry relative to the SVG overlay.
  function measure(root) {
    var outer = root.getBoundingClientRect();
    var ox = outer.left + root.clientLeft - root.scrollLeft;
    var oy = outer.top + root.clientTop;
    function rect(el) {
      var r = el.getBoundingClientRect();
      return { left: r.left - ox, right: r.right - ox, top: r.top - oy, bottom: r.bottom - oy };
    }
    var cols = Array.prototype.map.call(root.querySelectorAll(".topology-col"), function (col) {
      var boxes = Array.prototype.map.call(col.querySelectorAll(".topo-server, .topo-cluster"), rect);
      return {
        el: col,
        left: Math.min.apply(null, boxes.map(function (b) { return b.left; })),
        right: Math.max.apply(null, boxes.map(function (b) { return b.right; })),
        middle: (Math.min.apply(null, boxes.map(function (b) { return b.top; })) +
          Math.max.apply(null, boxes.map(function (b) { return b.bottom; }))) / 2,
      };
    });
    var boxEls = Array.prototype.slice.call(root.querySelectorAll(".topo-server, .topo-cluster"));
    var boxes = boxEls.map(rect);
    return {
      cols: cols,
      boxEls: boxEls,
      boxes: boxes,
      top: Math.min.apply(null, boxes.map(function (b) { return b.top; })),
      bottom: Math.max.apply(null, boxes.map(function (b) { return b.bottom; })),
      // Middle of the gap after / before a column.
      gapAfter: function (i) {
        return i + 1 < cols.length ? (cols[i].right + cols[i + 1].left) / 2 : cols[i].right + GAP;
      },
      gapBefore: function (i) {
        return i > 0 ? (cols[i - 1].right + cols[i].left) / 2 : cols[i].left - GAP;
      },
      anchor: function (id) {
        var el = root.querySelector('[data-node="' + id + '"]');
        if (!el) return null;
        var boxEl = el.closest(".topo-server") || el;
        var b = rect(boxEl);
        var col = el.closest(".topology-col");
        b.box = boxEl;
        b.cx = (b.left + b.right) / 2;
        b.cy = (b.top + b.bottom) / 2;
        b.col = cols.findIndex(function (c) { return c.el === col; });
        return b;
      },
    };
  }

  // One connection per pair of boxes, however many datastores and jobs lie
  // between them; it takes the most telling state of its edges.
  var RANK = { running: 4, failed: 3, warning: 2, ok: 1, never: 0 };
  function bundle(edges, geo, active) {
    var groups = [], byKey = {};
    edges.forEach(function (edge) {
      var a = geo.anchor(edge.from), b = geo.anchor(edge.to);
      if (!a || !b) return;
      var isActive = edge.state === "running" || (edge.kind === "primary" && active.has(edge.storage_id));
      var key = [geo.boxEls.indexOf(a.box), geo.boxEls.indexOf(b.box), edge.kind, edge.back].join("|");
      var g = byKey[key];
      if (!g) {
        g = byKey[key] = { a: a, b: b, kind: edge.kind, back: edge.back, span: edge.span, state: edge.state, active: false,
          mbit: edge.mbit, rate: edge.rate, vms: 0 };
        groups.push(g);
      }
      // Several datastores between two boxes share one arrow: its slowest line, all their guests.
      if (edge.mbit && edge.mbit < g.mbit) { g.mbit = edge.mbit; g.rate = edge.rate; }
      g.vms += edge.vms || 0;
      if ((RANK[edge.state] || 0) > (RANK[g.state] || 0)) g.state = edge.state;
      g.active = g.active || isActive;
      g.span = Math.max(g.span, edge.span);
    });
    return groups;
  }

  // Lines skipping a column run above the boxes, or below them when their
  // target is a lower box of its column (then they cross nothing on the way
  // up). Decided by the boxes alone, so reserving lane space cannot flip it.
  function chooseLanes(groups, geo, stacked) {
    groups.forEach(function (g) {
      g.lane = !stacked && (g.back || g.span > 1);
      g.low = g.back || (g.span > 1 && g.b.cy > geo.cols[g.b.col].middle + 2);
    });
  }

  // Room above / below the boxes for the arrows that run round them: each lane as high as its arrow, its
  // bandwidth above and its guest count below. True if that changed.
  function reserveLanes(root, groups) {
    var room = { top: 0, bottom: 0 };
    groups.forEach(function (g) {
      if (g.lane) room[g.low ? "bottom" : "top"] += headHalf(widthOf(g)) * 2 + LANE_GAP;
    });
    var top = room.top ? Math.round(room.top + 6) + "px" : "", bottom = room.bottom ? Math.round(room.bottom + 6) + "px" : "";
    var said = top + "|" + bottom, changed = (root.dataset.lanes || "|") !== said;
    root.dataset.lanes = said;
    root.style.paddingTop = top;
    root.style.paddingBottom = bottom;
    return changed;
  }

  // Centre line of one connection in axis-parallel stretches, ending where its arrowhead begins.
  function route(g, geo, stacked, lanes) {
    var a = g.a, b = g.b, width = widthOf(g);
    var tip = headLength(width);
    if (stacked) {
      var direct = !g.back && b.top > a.bottom && !geo.boxes.some(function (box) {
        return box.top > a.bottom + 1 && box.bottom < b.top - 1; // a box in between
      });
      if (direct) {
        var x = Math.max(a.left, b.left) + Math.min(a.right - a.left, b.right - b.left) / 2;
        return { points: [[x, a.bottom], [x, b.top - tip]], end: [x, b.top], dir: [0, 1], width: width };
      }
      var lx = 4 + width / 2 + (width + 4) * lanes.side++;
      return {
        points: [[a.left, a.cy], [lx, a.cy], [lx, b.cy], [b.left - tip, b.cy]],
        end: [b.left, b.cy], dir: [1, 0], width: width,
      };
    }
    if (g.lane) {
      // Into the gap after the source column, along a lane outside all boxes, down the gap before the
      // target; leaving and entering clear of the arrow between neighbours.
      var step = headHalf(width) * 2 + LANE_GAP;
      var lane = g.low ? geo.bottom + LANE_GAP + headHalf(width) + lanes.bottom : geo.top - LANE_GAP - headHalf(width) - lanes.top;
      lanes[g.low ? "bottom" : "top"] += step;
      var xa = geo.gapAfter(a.col), xb = geo.gapBefore(b.col);
      var clear = headHalf(26) + headHalf(width) + 6, sign = g.low ? 1 : -1;
      // Never past the box it leaves or enters, however low that box is.
      var ya = a.cy + sign * Math.min(clear, (a.bottom - a.top) / 2 - width / 2 - 10);
      var yb = b.cy + sign * Math.min(clear, (b.bottom - b.top) / 2 - headHalf(width) - 2);
      return {
        points: [[a.right, ya], [xa, ya], [xa, lane], [xb, lane], [xb, yb], [b.left - tip, yb]],
        end: [b.left, yb], dir: [1, 0], width: width,
      };
    }
    // Straight across through the height both boxes share.
    var top = Math.max(a.top, b.top), bottom = Math.min(a.bottom, b.bottom);
    if (bottom - top >= headHalf(width) * 2) {
      var y = (top + bottom) / 2;
      return { points: [[a.right, y], [b.left - tip, y]], end: [b.left, y], dir: [1, 0], width: width };
    }
    var mx = (a.right + b.left) / 2;
    return {
      points: [[a.right, a.cy], [mx, a.cy], [mx, b.cy], [b.left - tip, b.cy]],
      end: [b.left, b.cy], dir: [1, 0], width: width,
    };
  }

  // One group per connection (outline, light points, labels), so colour and dimming apply to it as a
  // whole. Only data moving right now is animated: points of light run along the arrow.
  function render(svg, g, r, geo) {
    var cls = "topo-edge topo-line-" + g.kind + " topo-state-" + g.state + (g.lane ? " topo-lane" : "") +
      (g.active ? " topo-active" : "");
    var group = node("g", cls, svg);
    group.dataset.boxes = geo.boxEls.indexOf(g.a.box) + " " + geo.boxEls.indexOf(g.b.box);
    var shape = node("path", "topo-arrow", group);
    shape.setAttribute("d", outline(r.points, r.end, r.dir, r.width));
    if (g.active) {
      var flow = node("path", "topo-flow", group);
      flow.setAttribute("d", rounded(r.points.concat([[r.end[0] - r.dir[0] * 6, r.end[1] - r.dir[1] * 6]]),
        r.points.map(function () { return Math.max(RADIUS, r.width / 2 + 4); }).concat([0])));
      flow.setAttribute("stroke-width", Math.max(3, r.width * 0.22));
    }
    label(svg, group, shape, r, g);
  }

  // A box under the pointer lights the arrows that start or end at it.
  function lightEdges(root, geo) {
    geo.boxEls.forEach(function (box, index) {
      if (box.dataset.topoLit) return;
      box.dataset.topoLit = "1";
      function set(on) {
        root.querySelectorAll(".topo-edge").forEach(function (edge) {
          edge.classList.toggle("is-lit", on && (edge.dataset.boxes || "").split(" ").indexOf(String(index)) !== -1);
        });
      }
      box.addEventListener("mouseenter", function () { set(true); });
      box.addEventListener("mouseleave", function () { set(false); });
    });
  }

  function draw(root) {
    var svg = root.querySelector(".topology-lines");
    var data = root.querySelector(".topology-edges");
    if (!svg || !data) return;
    var edges = JSON.parse(data.textContent || "[]");
    var stacked = getComputedStyle(root).flexDirection === "column";
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    fitGaps(root, stacked);
    equalizeHeights(root, stacked);
    var active = activeStorages(root);
    var geo = measure(root);
    var groups = bundle(edges, geo, active);
    chooseLanes(groups, geo, stacked);
    if (reserveLanes(root, groups)) {
      // Lane room moved the boxes: measure once more (lane choice is stable).
      geo = measure(root);
      groups = bundle(edges, geo, active);
      chooseLanes(groups, geo, stacked);
    }
    var lanes = { top: 0, bottom: 0, side: 0 };
    groups.forEach(function (g) { render(svg, g, route(g, geo, stacked, lanes), geo); });
    lightEdges(root, geo);
    if (window.syncAnimations) syncAnimations(); // a redraw runs on, not from zero
  }

  function drawAll() {
    document.querySelectorAll("[data-topology]").forEach(draw);
  }

  // Live progress of running replication syncs, every 30 s; the server also
  // notices replications that started or ended since the last sync.
  function pollSyncProgress(root) {
    var slug = decodeURIComponent(location.pathname.split("/")[2] || "");
    fetch("/api/clusters/" + encodeURIComponent(slug) + "/sync-progress")
      .then(function (resp) { return resp.ok ? resp.json() : {}; })
      .then(function (progress) {
        if (progress._changed) {
          location.reload(); // the diagram changed: draw it anew
          return;
        }
        var finishedAny = false;
        root.querySelectorAll("[data-sync-key]").forEach(function (el) {
          var info = progress[el.dataset.syncKey];
          if (!info) return;
          var ring = root.querySelector('[data-sync-ring="' + el.dataset.syncKey + '"]');
          if (info.finished) {
            el.classList.remove("topo-state-running");
            el.classList.add("topo-state-ok");
            el.removeAttribute("data-sync-key");
            var when = el.querySelector(".topo-sync-when");
            if (when) when.textContent = T("topology.just_finished");
            var icon = el.querySelector(".topo-sync-icon");
            if (icon) icon.textContent = "✓";
            if (ring) ring.remove();
            finishedAny = true;
          } else if (ring && info.percent !== null) {
            ring.classList.remove("is-indeterminate");
            ring.style.setProperty("--p", info.percent);
            ring.querySelector(".running-ring-label").textContent = Math.round(info.percent) + "%";
          }
        });
        if (finishedAny) {
          // The line stops glowing; the full result arrives with the next sync.
          var data = root.querySelector(".topology-edges");
          var finishedKeys = Object.keys(progress).filter(function (k) { return progress[k].finished; });
          var edges = JSON.parse(data.textContent || "[]");
          edges.forEach(function (edge) {
            if (edge.state === "running" && finishedKeys.indexOf(edge.sync_key) !== -1) edge.state = "ok";
          });
          data.textContent = JSON.stringify(edges);
          draw(root);
        }
      })
      .catch(function () { /* keep the last state */ })
      .then(function () { setTimeout(function () { whenVisible(function () { pollSyncProgress(root); }); }, 30000); });
  }

  document.addEventListener("backup-progress-updated", drawAll);
  document.addEventListener("DOMContentLoaded", function () {
    drawAll();
    document.querySelectorAll("[data-topology]").forEach(function (root) {
      // Without a live value yet (ring turning, no number): ask right away.
      var pending = root.querySelector("[data-sync-ring].is-indeterminate");
      setTimeout(function () { whenVisible(function () { pollSyncProgress(root); }); }, pending ? 100 : 2000);
    });
    if (window.ResizeObserver) {
      document.querySelectorAll("[data-topology]").forEach(function (root) {
        // Boxes take their content's width and spare room goes to the arrows,
        // so a box can move while the diagram keeps its size: watch the
        // columns too, redraw once per frame.
        var pending = false;
        var observer = new ResizeObserver(function () {
          if (pending) return;
          pending = true;
          requestAnimationFrame(function () { pending = false; draw(root); });
        });
        observer.observe(root);
        root.querySelectorAll(".topology-col").forEach(function (col) { observer.observe(col); });
      });
    } else {
      window.addEventListener("resize", drawAll);
    }
  });
})();
