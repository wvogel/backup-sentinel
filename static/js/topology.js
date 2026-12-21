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

  // Every box as tall as the tallest one: a calm grid without stretching single boxes to the height of
  // a column holding several. The cluster's box lists its nodes and may be the tallest: it sets the
  // height only where no column holds several boxes, else they would all grow and the columns with them.
  function equalizeHeights(root, stacked) {
    var boxes = Array.prototype.slice.call(root.querySelectorAll(".topo-server, .topo-cluster"));
    boxes.forEach(function (el) { el.style.minHeight = ""; });
    if (stacked) return;
    var several = Array.prototype.some.call(root.querySelectorAll(".topology-col"), function (col) {
      return col.querySelectorAll(".topo-server").length > 1;
    });
    var tallest = 0;
    boxes.forEach(function (el) {
      if (several && el.classList.contains("topo-cluster")) return;
      tallest = Math.max(tallest, el.offsetHeight);
    });
    boxes.forEach(function (el) { el.style.minHeight = tallest + "px"; });
  }

  var calm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // An arrow is as thick as its line is fast: three steps, so the diagram stays calm, and far enough
  // apart that 10 Gb/s beside 600 Mb/s reads at a glance.
  // Where the boxes stand close or are low (`compact`, set per draw), all three are slimmer; an arrow
  // running round the boxes is never thicker than the middle step.
  var compact = false;
  function widthOf(edge) {
    var steps = compact ? [30, 22, 14] : [44, 26, 16];
    var width = !edge.mbit ? steps[1] : edge.mbit >= 10000 ? steps[0] : edge.mbit >= 1000 ? steps[1] : steps[2];
    return edge.lane ? Math.min(width, steps[1]) : width;
  }

  // The head opens at 45 degrees: as long as it is wide beyond the centre line.
  function headHalf(width) {
    return width / 2 + Math.max(7, Math.min(12, width * 0.36));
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

  var paintCount = 0;

  // The bandwidth stands inside the arrow, what flows above it, the guests it carries below it. Each only where the stretch
  // is long enough to hold them.
  function label(group, r, g) {
    var at = levelStretch(r.points);
    if (!at) return;
    // The head belongs to the last stretch: the words sit in the middle of all of it.
    var last = r.points[r.points.length - 1];
    var whole = at.y === last[1] && r.dir[0] === 1 && r.points.length === 2 ? headLength(r.width) * 0.5 : 0;
    if (g.rate) {
      var text = node("text", "topo-rate", group);
      text.textContent = g.rate;
      text.setAttribute("x", at.x + whole / 2);
      text.setAttribute("y", at.y);
      if (text.getComputedTextLength() > at.len + whole - 8) text.remove();
    }
    // What flows here, above the arrow: a PVE backup or a PBS sync (pull or push).
    var kind = node("text", "topo-vms topo-flow", group);
    kind.textContent = T(g.kind === "primary" ? "topology.flow_backup" : g.push ? "topology.flow_push" : "topology.flow_pull");
    kind.setAttribute("x", at.x);
    kind.setAttribute("y", at.y - r.width / 2 - 7);
    if (kind.getComputedTextLength() > at.len - 4) kind.remove();
    if (g.vms) {
      var sub = node("text", "topo-vms", group);
      sub.textContent = T(g.vms === 1 ? "topology.vms_one" : "topology.vms_other").replace("{count}", g.vms);
      sub.setAttribute("x", at.x);
      sub.setAttribute("y", at.y + r.width / 2 + 14);
      if (sub.getComputedTextLength() > at.len - 4) sub.remove();
    }
  }

  // PVE storages running backups write to, each with the guests writing ("NAME vm/102"): the guests'
  // backup storages, for the rows the progress poll marks as running.
  function activeStorages(root) {
    var result = new Map();
    var data = root.querySelector(".topology-vm-storages");
    if (!data) return result;
    var byVmid = JSON.parse(data.textContent || "{}");
    document.querySelectorAll("#vm-table tbody tr.is-running[data-vmid]").forEach(function (tr) {
      var guest = (tr.dataset.vmName ? tr.dataset.vmName + " " : "") + (tr.dataset.guestType === "lxc" ? "ct" : "vm") + "/" + tr.dataset.vmid;
      (byVmid[tr.dataset.vmid] || []).forEach(function (s) {
        if (!result.has(s)) result.set(s, []);
        result.get(s).push(guest);
      });
    });
    return result;
  }

  // The datastore that receives right now says so: its row is tinted from the box's left edge, where
  // the arrow arrives, and names the guest being backed up (several: their number) behind its
  // chips. A datastore a running sync pulls into is tinted too; its sync row already says what runs.
  function markReceivers(root, edges, active) {
    root.querySelectorAll(".topo-store.is-receiving").forEach(function (el) { el.classList.remove("is-receiving", "has-rx"); });
    root.querySelectorAll(".topo-store-rx").forEach(function (el) { el.remove(); });
    var guests = new Map();
    edges.forEach(function (edge) {
      var writing = edge.kind === "primary" && active.get(edge.storage_id);
      if (!writing && edge.state !== "running") return;
      var store = root.querySelector('.topo-store[data-node="' + edge.to + '"]');
      if (!store) return;
      if (!guests.has(store)) guests.set(store, []);
      (writing || []).forEach(function (guest) { if (guests.get(store).indexOf(guest) === -1) guests.get(store).push(guest); });
    });
    guests.forEach(function (list, store) {
      var text = store.querySelector(".topo-store-text");
      store.classList.add("is-receiving");
      if (!list.length || !text) return;
      store.classList.add("has-rx");
      // Behind the chips, in their line (they keep saying how many guests the datastore holds); a
      // datastore without chips gets the line below its name.
      var chips = text.querySelector(".topo-store-chips");
      var line = document.createElement(chips ? "span" : "div");
      line.className = "topo-store-rx";
      line.textContent = list.length === 1 ? list[0] : T("topology.backups_running").replace("{count}", list.length);
      var name = text.querySelector(".topo-store-name");
      if (chips) chips.appendChild(line);
      else text.insertBefore(line, name ? name.nextSibling : null);
    });
  }

  // The tint of a receiving row reaches from the box's left edge to its right one: measured once the
  // row has its words and the boxes their final size.
  function sizeReceivers(root) {
    root.querySelectorAll(".topo-store.is-receiving").forEach(function (store) {
      var box = store.closest(".topo-server");
      if (!box) return;
      var b = box.getBoundingClientRect(), r = store.getBoundingClientRect();
      store.style.setProperty("--rx-left", -(r.left - b.left - 1) + "px");
      store.style.setProperty("--rx-right", -(b.right - r.right - 1) + "px");
    });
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
      rect: rect,
      anchor: function (id) {
        var el = root.querySelector('[data-node="' + id + '"]');
        if (!el) return null;
        var boxEl = el.closest(".topo-server") || el;
        var b = rect(boxEl);
        var col = el.closest(".topology-col");
        b.box = boxEl;
        b.store = el.classList.contains("topo-store") ? el : null;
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
          mbit: edge.mbit, rate: edge.rate, vms: 0, rx: [], push: true };
        groups.push(g);
      }
      // Several datastores between two boxes share one arrow: its slowest line, all their guests.
      if (edge.mbit && edge.mbit < g.mbit) { g.mbit = edge.mbit; g.rate = edge.rate; }
      g.vms += edge.vms || 0;
      g.push = g.push && edge.push === true; // "push" only where every sync of the arrow pushes
      if ((RANK[edge.state] || 0) > (RANK[g.state] || 0)) g.state = edge.state;
      g.active = g.active || isActive;
      // The datastores of the target box that receive right now: one alone is what the arrow aims at.
      if (isActive && b.store && g.rx.indexOf(b.store) === -1) g.rx.push(b.store);
      g.span = Math.max(g.span, edge.span);
    });
    return groups;
  }

  // A line skipping a column runs round the boxes on a lane of its own. It leaves its box downward, runs
  // below all boxes and comes up into its target (`g.way` "under"): the main arrows between neighbours stay
  // among themselves, and the eye meets them first. Where a box stands below the source or the target in its
  // column, the same above ("over"); where boxes stand both ways, out and in through the gaps between the
  // columns ("side": below when the target is a lower box of its column, so it crosses nothing on the way
  // up). A line running back always goes by the side. Decided by the boxes alone, so reserving lane space
  // cannot flip it.
  function chooseLanes(groups, geo, stacked) {
    // A box of the same column on that side of `box` (sign 1: below, -1: above).
    function blocked(box, sign) {
      return geo.boxes.some(function (other) {
        var beside = other.left < box.right - 1 && other.right > box.left + 1;
        return beside && (sign > 0 ? other.top >= box.bottom - 1 : other.bottom <= box.top + 1);
      });
    }
    groups.forEach(function (g) {
      g.lane = !stacked && (g.back || g.span > 1);
      g.way = "side";
      if (g.lane && !g.back) {
        if (!blocked(g.a, 1) && !blocked(g.b, 1)) g.way = "under";
        else if (!blocked(g.a, -1) && !blocked(g.b, -1)) g.way = "over";
      }
      g.low = g.way === "under" || (g.way === "side" && (g.back || (g.span > 1 && g.b.cy > geo.cols[g.b.col].middle + 2)));
    });
  }

  // Room above / below the boxes for the arrows that run round them: each lane as high as its arrow, its
  // bandwidth above and its guest count below. True if that changed.
  function reserveLanes(root, groups) {
    var room = { top: 0, bottom: 0 };
    groups.forEach(function (g) {
      if (!g.lane) return;
      // The words on the lane's outer side (guests below a low lane, what flows above a high one) reach
      // further out than a thin arrow's head: they get their room too, or the card's edge cuts them.
      var w = widthOf(g), words = Math.max(0, w / 2 + 20 - headHalf(w));
      room[g.low ? "bottom" : "top"] += headHalf(w) * 2 + LANE_GAP + words;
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
      if (g.way !== "side") {
        // Straight out of the source's lower (upper) edge and straight into the target's: two bends. It
        // arrives under the usage ring, beside the lines that say where the datastore syncs from. Several
        // such lines at one box stand side by side.
        var nth = lanes.through++, shift = nth * (headHalf(width) * 2 + 6), down = g.low ? 1 : -1;
        var ring = b.store && b.store.querySelector(".topo-ring");
        var rr = ring ? geo.rect(ring) : null;
        var reach = headHalf(width) + 4;
        var sx = Math.max(a.left + reach, Math.min(a.right - reach, a.cx - shift));
        var tx = Math.max(b.left + reach, Math.min(b.right - reach, (rr ? (rr.left + rr.right) / 2 : b.cx) + shift));
        var from = g.low ? a.bottom : a.top, to = g.low ? b.bottom : b.top;
        return {
          points: [[sx, from], [sx, lane], [tx, lane], [tx, to + down * tip]],
          end: [tx, to], dir: [0, -down], width: width,
        };
      }
      var xa = geo.gapAfter(a.col), xb = geo.gapBefore(b.col);
      var clear = headHalf(compact ? 30 : 44) + headHalf(width) + 6, sign = g.low ? 1 : -1;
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
      if (g.rx.length === 1) {
        // One datastore receives: the arrow slides to its row, as far as both boxes reach.
        var row = geo.rect(g.rx[0]), reach = headHalf(width) + 2;
        y = Math.max(top + reach, Math.min(bottom - reach, (row.top + row.bottom) / 2));
      }
      return { points: [[a.right, y], [b.left - tip, y]], end: [b.left, y], dir: [1, 0], width: width };
    }
    var mx = (a.right + b.left) / 2;
    return {
      points: [[a.right, a.cy], [mx, a.cy], [mx, b.cy], [b.left - tip, b.cy]],
      end: [b.left, b.cy], dir: [1, 0], width: width,
    };
  }

  // One group per connection (its area, the light passing through it, its words), so colour applies to
  // it as a whole. The area grows denser toward the head, which says the direction without any line.
  // Only while data moves, a soft light passes along the arrow, inside its shape.
  function render(svg, g, r, geo) {
    var cls = "topo-edge topo-line-" + g.kind + " topo-state-" + g.state + (g.lane ? " topo-lane" : "") +
      (g.active ? " topo-active" : "");
    var group = node("g", cls, svg);
    group.dataset.boxes = geo.boxEls.indexOf(g.a.box) + " " + geo.boxEls.indexOf(g.b.box);
    var id = "topo-paint-" + ++paintCount;
    var d = outline(r.points, r.end, r.dir, r.width);
    var start = r.points[0];
    var fall = node("linearGradient", "", group);
    fall.setAttribute("id", id);
    fall.setAttribute("gradientUnits", "userSpaceOnUse");
    [["x1", start[0]], ["y1", start[1]], ["x2", r.end[0]], ["y2", r.end[1]]].forEach(function (kv) { fall.setAttribute(kv[0], kv[1]); });
    [["0", "topo-fall-from"], ["1", "topo-fall-to"]].forEach(function (stop) {
      node("stop", stop[1], fall).setAttribute("offset", stop[0]);
    });
    var shape = node("path", "topo-arrow", group);
    shape.setAttribute("d", d);
    shape.setAttribute("fill", "url(#" + id + ")");
    if (g.active && !calm) {
      var clip = node("clipPath", "", group);
      clip.setAttribute("id", id + "-clip");
      node("path", "", clip).setAttribute("d", d);
      var lit = node("g", "", group);
      lit.setAttribute("clip-path", "url(#" + id + "-clip)");
      var glow = node("path", "topo-glow", lit);
      glow.setAttribute("d", rounded(r.points.concat([r.end]), r.points.map(function () { return Math.max(RADIUS, r.width / 2 + 4); }).concat([0])));
      glow.setAttribute("stroke-width", headHalf(r.width) * 2);
      var length = glow.getTotalLength(), streak = Math.max(60, length * 0.45);
      glow.setAttribute("stroke-dasharray", streak + " " + (length + streak));
      glow.style.setProperty("--glow-from", streak + "px");
      glow.style.setProperty("--glow-to", -(length + streak) + "px");
      glow.style.setProperty("--glow-time", Math.max(2.2, (length + streak) / 90).toFixed(2) + "s");
    }
    label(group, r, g);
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
    var active = activeStorages(root);
    markReceivers(root, edges, active);
    fitGaps(root, stacked);
    equalizeHeights(root, stacked);
    sizeReceivers(root);
    var geo = measure(root);
    var gap = parseFloat(getComputedStyle(root).columnGap) || 0;
    var lowest = Math.min.apply(null, geo.boxes.map(function (box) { return box.bottom - box.top; }));
    compact = stacked || gap < 100 || lowest < 150;
    var groups = bundle(edges, geo, active);
    chooseLanes(groups, geo, stacked);
    if (reserveLanes(root, groups)) {
      // Lane room moved the boxes: measure once more (lane choice is stable).
      geo = measure(root);
      groups = bundle(edges, geo, active);
      chooseLanes(groups, geo, stacked);
    }
    var lanes = { top: 0, bottom: 0, side: 0, through: 0 };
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
