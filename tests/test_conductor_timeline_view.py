"""The dry-run box of the Run tab: the view model behind the chart and the table
(pure: `timeline_view.build` from `timeline()`-shaped data), and the texts."""

import ast
import json
import unittest
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import ClassVar
from zoneinfo import ZoneInfo

from app.i18n import set_language
from app.services.conductor import timeline_view as tv

ROOT = Path(__file__).resolve().parents[1]
BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 11, 28, 18, 0, tzinfo=UTC)  # 19:00 in Berlin
SINCE, UNTIL = NOW - tv.BACK, NOW + tv.AHEAD
HOST = "pbs-a.example.de"
LANES = [
    {"id": "node:pve1", "kind": "node", "label": "pve1"},
    {"id": "node:pve2", "kind": "node", "label": "pve2"},
    {"id": f"ds:{HOST}/store-a", "kind": "datastore", "label": f"{HOST}/store-a", "host": HOST, "store": "store-a"},
]
DS = f"ds:{HOST}/store-a"
NAMES = {HOST: "pbs-main"}


def decision(i: int, kind: str, start: datetime, end: datetime, **kw) -> dict:
    return {
        "id": i,
        "kind": kind,
        "group": "vm/100",
        "guest": "vm100",
        "start": start,
        "end": end,
        "reason": "due_daily",
        "aborted": False,
        "abort_reason": "",
        "decided_at": start,
        "aborted_at": None,
        "host": HOST,
        "store": "store-a",
        "ns": "",
        "node": "pve1",
        "src_host": "",
        "src_store": "",
        "lanes": [DS],
    } | kw


def bars_of(decisions: list[dict]) -> list[dict]:
    out = []
    for d in decisions:
        for lane in d["lanes"]:
            out.append(
                {k: d[k] for k in ("id", "kind", "group", "guest", "start", "end", "reason", "aborted", "abort_reason")}
                | {"lane": lane}
            )
    return out


def data(real=(), decisions=(), now=NOW, lanes=LANES) -> dict:
    return {
        "now": now,
        "since": now - tv.BACK,
        "until": now + tv.AHEAD,
        "lanes": list(lanes),
        "real": list(real),
        "virtual": bars_of(decisions),
        "decisions": list(decisions),
    }


def real(kind: str, start: datetime, end, lane: str = DS, ok=True, group="vm/100", guest="vm100") -> dict:
    return {"lane": lane, "kind": kind, "group": group, "guest": guest, "start": start, "end": end, "ok": ok}


def info(**kw) -> tv.Info:
    return tv.Info(**({"cluster_id": 1, "cluster_mode": "dry_run"} | kw))


def build(d: dict, **kw) -> dict:
    return tv.build(d, info(**kw), NAMES, BERLIN)


def row_bars(view: dict, lane: str, virtual: bool) -> list[dict]:
    lane_view = next(lane_ for lane_ in view["lanes"] if lane_["id"] == lane)
    return next(r for r in lane_view["rows"] if r["virtual"] is virtual)["bars"]


class ViewTestCase(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")
        self.addCleanup(set_language, "de")


class PositionTests(ViewTestCase):
    def test_a_bar_sits_at_its_share_of_the_window(self) -> None:
        start = NOW - timedelta(hours=12)  # the window is 36 h: 12 h in
        view = build(data(real=[real("backup", start, start + timedelta(hours=3), "node:pve1")]))
        (bar,) = row_bars(view, "node:pve1", False)
        self.assertEqual(float(bar["x"]), 33.333)
        self.assertEqual(float(bar["w"]), 8.333)
        self.assertEqual(view["now"]["x"], "66.667")

    def test_start_and_end_are_clamped_to_the_window(self) -> None:
        view = build(
            data(
                real=[
                    real("backup", SINCE - timedelta(hours=5), SINCE + timedelta(hours=1), "node:pve1"),
                    real("backup", UNTIL - timedelta(hours=1), None, "node:pve2"),
                ],
                decisions=[decision(1, "backup", UNTIL - timedelta(hours=1), UNTIL + timedelta(hours=4))],
            )
        )
        (early,) = row_bars(view, "node:pve1", False)
        self.assertEqual((float(early["x"]), float(early["w"])), (0.0, 2.778))
        (running,) = row_bars(view, "node:pve2", False)  # no end: it runs until now
        self.assertLess(float(running["x"]) + float(running["w"]), 100.0)
        (late,) = row_bars(view, DS, True)  # starts inside, ends beyond the window
        self.assertAlmostEqual(float(late["x"]) + float(late["w"]), 100.0, places=2)

    def test_a_task_across_midnight_is_one_bar(self) -> None:
        start = datetime(2026, 11, 27, 22, 30, tzinfo=BERLIN).astimezone(UTC)
        view = build(data(real=[real("backup", start, start + timedelta(hours=4), "node:pve1")]))
        (bar,) = row_bars(view, "node:pve1", False)
        self.assertAlmostEqual(float(bar["w"]), 4 / 36 * 100, places=2)
        self.assertIn("27.11. 22:30 – 28.11. 02:30", bar["tip"])

    def test_a_running_task_ends_at_now_and_says_so(self) -> None:
        start = NOW - timedelta(hours=2)
        view = build(data(real=[real("backup", start, None, "node:pve1", ok=None)]))
        (bar,) = row_bars(view, "node:pve1", False)
        self.assertAlmostEqual(float(bar["x"]) + float(bar["w"]), float(view["now"]["x"]), places=2)
        self.assertIn("is-running", bar["cls"])
        self.assertIn("28.11. 17:00 – running", bar["tip"])

    def test_a_running_task_with_an_estimate_draws_the_rest_dotted_into_the_future(self) -> None:
        start = NOW - timedelta(hours=2)
        run = real("verify", start, None, ok=None) | {"expected_end": start + timedelta(hours=5)}
        view = build(data(real=[run]))
        (bar,) = row_bars(view, DS, False)
        self.assertAlmostEqual(float(bar["guess_x"]), float(view["now"]["x"]), places=2)  # from now ...
        self.assertAlmostEqual(float(bar["guess_w"]), 3 / 36 * 100, places=2)  # ... three more hours
        self.assertIn("≈ until 28.11. 22:00", bar["tip"])
        self.assertTrue(view["legend_guess"])

    def test_a_running_pull_draws_its_rest_only_while_its_window_is_open(self) -> None:
        # Seen live 2026-12-07: a pull to end the next evening was drawn straight on to the right edge, across the
        # day - but it stops when the window closes (07:00) and goes on in the next one.
        start = NOW - timedelta(hours=2)
        spans = ((NOW, NOW + timedelta(hours=3)), (NOW + timedelta(hours=8), NOW + timedelta(hours=11)))
        run = real("sync", start, None, ok=None) | {"expected_end": NOW + timedelta(hours=9), "open_spans": spans}
        view = build(data(real=[run]))
        (bar,) = row_bars(view, DS, False)
        now_x = float(view["now"]["x"])
        first, second = bar["guess_parts"]
        self.assertAlmostEqual(float(first["x"]), now_x, places=2)
        self.assertAlmostEqual(float(first["w"]), 3 / 36 * 100, places=2)  # until the window closes
        self.assertAlmostEqual(float(second["x"]), now_x + 8 / 36 * 100, places=2)  # the next window
        self.assertAlmostEqual(float(second["w"]), 1 / 36 * 100, places=2)  # ... up to the expected end
        from app.web.common import templates

        html = templates.get_template("_conductor_run.html").render(run=view)
        self.assertEqual(html.count('class="rt-guess is-sync"'), 2)
        # an end beyond the timeline: the open stretches inside it, nothing in the closed hours
        far = run | {"expected_end": NOW + timedelta(days=3)}
        (bar,) = row_bars(build(data(real=[far])), DS, False)
        self.assertEqual(len(bar["guess_parts"]), 2)
        self.assertAlmostEqual(float(bar["guess_parts"][1]["w"]), 3 / 36 * 100, places=2)
        # a window that opens only after the timeline's end: no rest drawn at all
        later = run | {"open_spans": ((NOW + timedelta(hours=20), NOW + timedelta(hours=30)),)}
        (bar,) = row_bars(build(data(real=[later])), DS, False)
        self.assertEqual(bar["guess_parts"], [])

    def test_no_guess_without_an_estimate_for_a_finished_task_or_one_past_its_estimate(self) -> None:
        start = NOW - timedelta(hours=2)
        late = real("verify", start, None, ok=None) | {"expected_end": NOW - timedelta(minutes=30)}
        over = real("gc", start, NOW - timedelta(hours=1)) | {"expected_end": NOW + timedelta(hours=1)}
        view = build(data(real=[late, over, real("backup", start, None, "node:pve1", ok=None)]))
        bars = row_bars(view, DS, False) + row_bars(view, "node:pve1", False)
        self.assertEqual([b["guess_w"] for b in bars], [None, None, None])
        self.assertFalse(view["legend_guess"])
        self.assertIn("takes longer than estimated (≈ 28.11. 18:30)", bars[0]["tip"] + bars[1]["tip"])

    def test_another_clusters_guest_is_named_with_its_cluster(self) -> None:
        run = real("verify", NOW - timedelta(hours=3), NOW - timedelta(hours=2)) | {
            "guest": "db-two", "guest_cluster": "pve-two"}  # fmt: skip
        (bar,) = row_bars(build(data(real=[run])), DS, False)
        self.assertIn("Verify · db-two vm/100 · pve-two ‖", bar["tip"])

    def test_another_clusters_task_is_drawn_as_an_outline(self) -> None:
        mine = real("verify", NOW - timedelta(hours=5), NOW - timedelta(hours=4))
        theirs = real("verify", NOW - timedelta(hours=3), NOW - timedelta(hours=2)) | {
            "guest": "db-two", "guest_cluster": "pve-two"}  # fmt: skip
        pulled = real("sync", NOW - timedelta(hours=1), None) | {
            "ours": True, "src_host": "pbs-other", "src_store": "store-z"}  # fmt: skip
        view = build(data(real=[mine, theirs, pulled]))
        first, second, third = row_bars(view, DS, False)
        self.assertNotIn("is-elsewhere", first["cls"])
        self.assertIn("is-elsewhere", second["cls"])
        self.assertIn("is-elsewhere", third["cls"])  # a pull from a datastore outside this diagram
        self.assertIn("is-running", third["cls"])
        self.assertTrue(view["legend_elsewhere"])
        self.assertTrue(view["legend_running"])

    def test_the_legend_is_silent_without_running_or_other_clusters_tasks(self) -> None:
        view = build(data(real=[real("verify", NOW - timedelta(hours=5), NOW - timedelta(hours=4))]))
        self.assertFalse(view["legend_elsewhere"])
        self.assertFalse(view["legend_running"])

    def test_short_backups_one_after_the_other_stay_on_one_level(self) -> None:
        # A minute each, back to back: until v4.20.8 the minimum width (6.5 minutes) made them overlap, they
        # were stacked and looked as if they had run side by side.
        start = NOW - timedelta(hours=3)
        runs = [
            real(
                "backup", start + timedelta(minutes=i), start + timedelta(minutes=i, seconds=55), group=f"vm/{100 + i}"
            )
            for i in range(6)
        ]
        bars = row_bars(build(data(real=runs)), DS, False)
        self.assertEqual({bar["y"] for bar in bars}, {tv.PAD})
        self.assertLess(max(float(bar["w"]) for bar in bars), 0.05)

    def test_a_datastore_shows_the_backups_of_each_node_on_a_line_of_their_own(self) -> None:
        # Seen live 2026-12-07: three nodes backing up at once were stacked wherever there was room, six levels
        # deep - nobody could read which ran beside which.
        start = NOW - timedelta(hours=3)
        runs = []
        for n, node in enumerate(("pve3", "pve1", "pve2")):
            for i in range(4):  # one after the other on each node, the nodes side by side
                at = start + timedelta(minutes=20 * i + n)
                runs.append(
                    real("backup", at, at + timedelta(minutes=19), group=f"vm/{100 + 10 * n + i}") | {"node": node}
                )
        verify = real("verify", start, start + timedelta(hours=2))
        bars = row_bars(build(data(real=[*runs, verify])), DS, False)
        line = {node: {b["y"] for b in bars if b["node"] == node} for node in ("pve1", "pve2", "pve3")}
        self.assertEqual(
            line, {"pve1": {tv.PAD + tv.PITCH}, "pve2": {tv.PAD + 2 * tv.PITCH}, "pve3": {tv.PAD + 3 * tv.PITCH}}
        )
        self.assertEqual([b["y"] for b in bars if b["kind"] == "verify"], [tv.PAD])  # everything else on top
        self.assertIn("Node: pve1", next(b["tip"] for b in bars if b["node"] == "pve1"))
        # a node's lane (dry run) keeps its plain stacking, and a backup without a known node stays with the rest
        plain = row_bars(build(data(real=[real("backup", start, start + timedelta(hours=1))])), DS, False)
        self.assertEqual([b["y"] for b in plain], [tv.PAD])

    def test_a_backup_that_is_over_without_a_known_end_is_not_drawn_running(self) -> None:
        over = real("backup", NOW - timedelta(hours=2), NOW - timedelta(hours=2)) | {"end_unknown": True}
        (bar,) = row_bars(build(data(real=[over])), DS, False)
        self.assertNotIn("is-running", bar["cls"])
        self.assertEqual(float(bar["w"]), tv.MIN_PCT)
        self.assertIn("over (its duration follows", bar["tip"])

    def test_a_task_of_a_few_minutes_keeps_a_minimum_width(self) -> None:
        view = build(
            data(real=[real("gc", NOW - timedelta(hours=3), NOW - timedelta(hours=3) + timedelta(seconds=40))])
        )
        (bar,) = row_bars(view, DS, False)
        self.assertGreaterEqual(float(bar["w"]), tv.MIN_PCT)

    def test_a_prune_is_a_tick(self) -> None:
        view = build(data(real=[real("prune", NOW - timedelta(hours=3), NOW - timedelta(hours=3, minutes=-1))]))
        (bar,) = row_bars(view, DS, False)
        self.assertEqual(bar["w"], "0")
        self.assertIn("is-tick", bar["cls"])

    def test_an_aborted_virtual_task_ends_with_a_cut(self) -> None:
        stopped = NOW - timedelta(hours=1)
        view = build(
            data(
                decisions=[
                    decision(
                        1,
                        "verify",
                        NOW - timedelta(hours=3),
                        NOW + timedelta(hours=2),  # the estimate; the abort ended it
                        aborted=True,
                        aborted_at=stopped,
                        abort_reason="backup_due",
                        reason="",
                    )
                ]
            )
        )
        (bar,) = row_bars(view, DS, True)
        self.assertIn("is-aborted", bar["cls"])
        self.assertIn("28.11. 16:00 – 18:00 (aborted)", bar["tip"])  # it ends where it was aborted
        self.assertAlmostEqual(float(bar["cut"]), float(bar["x"]) + float(bar["w"]), places=2)
        self.assertIn("Aborted at 18:00: A backup takes precedence on a slow datastore.", bar["tip"])
        self.assertEqual(
            view["decisions"][0]["note"], "Aborted at 18:00: A backup takes precedence on a slow datastore."
        )

    def test_overlapping_bars_of_a_row_are_stacked_not_drawn_over_each_other(self) -> None:
        a, b, c = (NOW - timedelta(hours=h) for h in (5, 4, 1))
        view = build(
            data(
                real=[
                    real("backup", a, a + timedelta(hours=2), group="vm/1", guest="one"),
                    real("backup", b, b + timedelta(hours=2), group="vm/2", guest="two"),
                    real("backup", c, c + timedelta(minutes=30), group="vm/3", guest="three"),
                ]
            )
        )
        ys = [bar["y"] for bar in row_bars(view, DS, False)]
        self.assertEqual(ys, [tv.PAD, tv.PAD + tv.PITCH, tv.PAD])
        row = next(r for r in view["lanes"][-1]["rows"] if not r["virtual"])
        self.assertEqual(row["height"], tv.PAD * 2 + tv.PITCH + tv.BAR_H)


class TickTests(ViewTestCase):
    def labels(self, since: datetime) -> list[tuple[str, str]]:
        return [(t["label"], t["date"]) for t in tv.ticks(since, since + tv.BACK + tv.AHEAD, BERLIN)]

    def test_every_third_hour_with_the_date_at_midnight(self) -> None:
        got = self.labels(SINCE)  # 28.11. 18:00 UTC - 24 h = 27.11. 19:00 Berlin
        self.assertEqual([label for label, _ in got][:3], ["21:00", "00:00", "03:00"])
        self.assertEqual([d for _, d in got if d], ["28.11.", "29.11."])
        self.assertEqual(len(got), 12)

    def test_positions_are_linear_in_real_time_across_the_end_of_summer_time(self) -> None:
        since = datetime(2026, 10, 24, 12, 0, tzinfo=UTC)  # clocks go back on 25.10. 03:00 -> 02:00
        until = since + timedelta(hours=36)
        found = tv.ticks(since, until, BERLIN)
        moments = [since + timedelta(hours=36 * float(t["x"]) / 100) for t in found]
        for tick, moment in zip(found, moments, strict=True):
            self.assertEqual((moment + timedelta(seconds=30)).astimezone(BERLIN).strftime("%H:%M"), tick["label"])
        gaps = {round((b - a).total_seconds() / 3600) for a, b in pairwise(moments)}
        self.assertEqual(gaps, {3, 4})  # 00:00 -> 03:00 CEST/CET is 4 real hours
        self.assertEqual([t["date"] for t in found if t["midnight"]], ["25.10.", "26.10."])

    def test_positions_are_linear_in_real_time_across_the_start_of_summer_time(self) -> None:
        since = datetime(2026, 3, 28, 12, 0, tzinfo=UTC)  # clocks go forward on 29.03. 02:00 -> 03:00
        found = tv.ticks(since, since + timedelta(hours=36), BERLIN)
        moments = [since + timedelta(hours=36 * float(t["x"]) / 100) for t in found]
        for tick, moment in zip(found, moments, strict=True):
            self.assertEqual((moment + timedelta(seconds=30)).astimezone(BERLIN).strftime("%H:%M"), tick["label"])
        gaps = {round((b - a).total_seconds() / 3600) for a, b in pairwise(moments)}
        self.assertEqual(gaps, {2, 3})


class WordsTests(ViewTestCase):
    def test_tooltips_of_every_kind(self) -> None:
        start = NOW - timedelta(hours=4)
        end = start + timedelta(minutes=75)
        decisions = [
            decision(1, "backup", start, end),
            decision(
                2,
                "sync",
                start,
                end,
                group="vm/100",
                reason="",
                src_host=HOST,
                src_store="store-b",
                host=HOST,
                store="store-a",
                ns="berlin",
            ),
            decision(3, "verify", start, end, reason=""),
            decision(4, "gc", start, end, reason="", group="", guest=None),
            decision(5, "prune", start, start, reason="", ns="berlin"),
        ]
        view = build(data(decisions=decisions))
        tips = {r["id"]: r["tip"] for r in view["decisions"]}
        self.assertEqual(
            tips[1].split("\n"),
            [
                # the headline in parts: what and whom, from where to where, the estimated duration
                "Backup · vm100 vm/100 ‖  ‖ ≈ 1 h 15 min",
                "Time: 28.11. 15:00 – 16:15 (estimated)",
                "Place: pve1 → pbs-main | store-a",
                "Dry run, nothing is started: The daily backup is due.",
            ],
        )
        self.assertIn("pbs-main | store-b → pbs-main | store-a | berlin", tips[2])
        self.assertIn("The sync is due in this cycle.", tips[2])
        self.assertIn("Verify · vm100 vm/100 ‖", tips[3])
        self.assertTrue(tips[4].startswith("GC ‖"))
        self.assertIn("The garbage collection is due.", tips[4])
        self.assertIn("Prune after a new snapshot.", tips[5])
        self.assertNotIn("(estimated)", tips[5])

    def test_a_guest_of_no_known_name_shows_its_group(self) -> None:
        view = build(data(decisions=[decision(1, "verify", NOW, NOW + timedelta(hours=1), guest=None, reason="")]))
        self.assertTrue(view["decisions"][0]["tip"].startswith("Verify · vm/100 ‖"))
        self.assertEqual((view["decisions"][0]["guest"], view["decisions"][0]["group"]), ("vm/100", ""))

    def test_real_tooltips_say_when_a_task_failed(self) -> None:
        start = NOW - timedelta(hours=2)
        view = build(data(real=[real("verify", start, start + timedelta(minutes=10), ok=False)]))
        (bar,) = row_bars(view, DS, False)
        self.assertEqual(
            bar["tip"].split("\n"), ["Verify · vm100 vm/100 ‖  ‖ 10 min", "Time: 28.11. 17:00 – 17:10", "failed"]
        )
        self.assertIn("is-failed", bar["cls"])

    def test_the_headline_counts_what_would_run_now(self) -> None:
        run = (NOW - timedelta(minutes=5), NOW + timedelta(hours=1))
        view = build(
            data(
                decisions=[
                    decision(1, "backup", *run),
                    decision(2, "backup", *run, group="vm/101"),
                    decision(3, "sync", *run),
                    decision(4, "gc", NOW - timedelta(hours=3), NOW - timedelta(hours=2)),  # over
                    decision(5, "prune", NOW, NOW),  # a tick runs for no time
                ]
            )
        )
        self.assertEqual(view["headline"], "Backup Sentinel would now be running 2 backups and 1 sync.")
        self.assertEqual(
            tv.headline({"backup": 1, "sync": 1, "verify": 1}),
            "Backup Sentinel would now be running 1 backup, 1 sync and 1 verify.",
        )
        self.assertEqual(build(data())["headline"], "At the moment Backup Sentinel would not start anything.")
        self.assertEqual(tv.dashboard_line({"backup": 3}), "Dry run: Backup Sentinel would now be running 3 backups.")
        self.assertEqual(tv.dashboard_line({}), "Dry run: at the moment Backup Sentinel would not start anything.")

    def test_since_is_told_in_local_time(self) -> None:
        view = build(data(), since=datetime(2026, 11, 28, 17, 30, tzinfo=UTC))
        self.assertEqual(view["since"], "Recording since 28.11. 18:30.")
        self.assertEqual(build(data())["since"], "")

    def test_german(self) -> None:
        set_language("de")
        run = (NOW - timedelta(minutes=5), NOW + timedelta(hours=1))
        view = build(data(decisions=[decision(1, "backup", *run)]))
        self.assertEqual(view["headline"], "Backup Sentinel würde jetzt 1 Backup laufen lassen.")
        self.assertEqual(view["decisions"][0]["reason"], "")  # "it is due" is the norm: no words for it
        self.assertIn("Das tägliche Backup ist fällig.", view["decisions"][0]["tip"])


class LaneTests(ViewTestCase):
    def test_nodes_first_then_datastores_named_like_the_diagram(self) -> None:
        view = build(data(), ds_modes={(HOST, "store-a"): "dry_run"})
        self.assertEqual([lane["label"] for lane in view["lanes"]], ["pve1", "pve2", "pbs-main | store-a"])
        self.assertEqual(view["lanes"][2]["parts"], ["pbs-main", "store-a"])
        for lane in view["lanes"]:
            self.assertEqual([r["caption"] for r in lane["rows"]], ["Jobs today", "Backup Sentinel"])

    def test_a_slow_datastore_is_marked(self) -> None:
        view = build(data(), slow={(HOST, "store-a")})
        self.assertEqual([lane["slow"] for lane in view["lanes"]], [False, False, True])

    def test_a_datastore_that_is_not_in_dry_run_says_so(self) -> None:
        view = build(data(), ds_modes={(HOST, "store-a"): "off"})
        self.assertTrue(view["lanes"][2]["ds_off"])
        view = build(data(), ds_modes={(HOST, "store-a"): "dry_run"})
        self.assertFalse(view["lanes"][2]["ds_off"])

    def test_the_table_and_the_bars_share_their_rows(self) -> None:
        d = decision(1, "backup", NOW - timedelta(hours=2), NOW - timedelta(hours=1), lanes=["node:pve1", DS])
        view = build(data(decisions=[d]))
        (table_row,) = view["decisions"]
        for lane in ("node:pve1", DS):
            (bar,) = row_bars(view, lane, True)
            self.assertIs(bar["row"], table_row)
        self.assertEqual(table_row["where"], ["pve1", "pbs-main | store-a"])

    def test_the_table_lists_the_latest_30_newest_first(self) -> None:
        decisions = [
            decision(i, "backup", NOW - timedelta(hours=20) + timedelta(minutes=10 * i), NOW + timedelta(hours=1))
            for i in range(1, 41)
        ]
        view = build(data(decisions=decisions))
        self.assertEqual([r["id"] for r in view["decisions"]], list(range(40, 10, -1)))

    def test_every_decision_has_a_bar_even_beyond_the_table(self) -> None:
        decisions = [
            decision(i, "backup", NOW - timedelta(hours=20) + timedelta(minutes=10 * i), NOW + timedelta(hours=1))
            for i in range(1, 41)
        ]
        view = build(data(decisions=decisions))
        self.assertEqual(len(row_bars(view, DS, True)), 40)


class LargeClusterTests(ViewTestCase):
    """A synthetic cluster of 300 guests: the box stays bounded."""

    GUESTS = 300
    # The rendered fragment of this fixture, measured, with room for small markup changes.
    # measured: about 650 kB - the table lists every row of the window (300 of them here), so its filter
    # covers them all
    MAX_FRAGMENT_BYTES = 720_000

    def fixture(self) -> dict:
        nodes = [{"id": f"node:pve{i}", "kind": "node", "label": f"pve{i}"} for i in range(10)]
        lanes = [*nodes, LANES[2]]
        decisions, real_tasks = [], []
        for g in range(self.GUESTS):
            start = NOW - timedelta(hours=20) + timedelta(minutes=3 * g)
            group = f"vm/{100 + g}"
            decisions.append(
                decision(
                    g + 1, "backup", start, start + timedelta(minutes=40), group=group, guest=f"guest-{g:03d}-long-name",
                    node=f"pve{g % 10}", lanes=[DS, f"node:pve{g % 10}"],
                )
            )  # fmt: skip
            real_tasks.append(
                real("backup", start, start + timedelta(minutes=30), DS, group=group, guest=f"guest-{g:03d}-long-name")
            )
            real_tasks.append(
                real(
                    "backup",
                    start,
                    start + timedelta(minutes=30),
                    f"node:pve{g % 10}",
                    group=group,
                    guest=f"guest-{g:03d}-long-name",
                )
            )
        return data(real=real_tasks, decisions=decisions, lanes=lanes)

    def nearest_150_limit(self, virtual: bool) -> float:
        """The distance of the 150th nearest bar to now, computed from the unfiltered fixture."""
        data_ = self.fixture()
        view = build(data_)
        centre = float(view["now"]["x"])
        since, until = data_["since"], data_["until"]
        source = data_["virtual"] if virtual else data_["real"]
        distances = []
        for src in source:
            if src["lane"] != DS:
                continue
            x = tv._pct(src["start"], since, until)
            w = max(tv.MIN_PCT, tv._pct(src["end"], since, until) - x)
            distances.append(abs(float(tv._num(min(x, 100 - w))) + float(tv._num(w)) / 2 - centre))
        return sorted(distances)[tv.MAX_BARS - 1] + 1e-6

    def test_a_row_holds_at_most_150_bars_the_nearest_to_now_and_says_how_many_more(self) -> None:
        view = build(self.fixture())
        ds = next(lane for lane in view["lanes"] if lane["kind"] == "datastore")
        for row in ds["rows"]:
            self.assertEqual(len(row["bars"]), tv.MAX_BARS)
            self.assertEqual(row["more"], f"+{self.GUESTS - tv.MAX_BARS} more")
            # exactly the 150 bars nearest to now are kept
            centre = float(view["now"]["x"])
            kept = sorted(abs(float(b["x"]) + float(b["w"]) / 2 - centre) for b in row["bars"])
            self.assertLessEqual(kept[-1], self.nearest_150_limit(row["virtual"]))
        for lane in view["lanes"]:
            if lane["kind"] == "node":  # 30 per node: nothing is cut
                self.assertTrue(all(row["more"] == "" for row in lane["rows"]))
        self.assertEqual(len(view["decisions"]), tv.LATEST_DECISIONS)  # the tables keep their own caps
        self.assertRegex(view["decisions_more"], r"^Older entries not shown \(\d+ more\)\.$")  # said under it

    def test_the_real_jobs_of_the_window_are_all_listed_once(self) -> None:
        view = build(self.fixture())
        self.assertEqual(len(view["jobs"]), self.GUESTS)  # node duplicates folded; nothing cut: the filter sees all
        self.assertEqual(view["jobs_more"], "")
        self.assertEqual(view["rows_more"], "")

    def test_a_task_in_another_clusters_namespace_is_not_a_row_of_this_clusters_table(self) -> None:
        mine = real("prune", NOW - timedelta(hours=2), NOW - timedelta(hours=1), group="vm/100")
        theirs = real("prune", NOW - timedelta(hours=2), NOW - timedelta(hours=1), group="vm/200") | {"anothers": True}
        view = build(data(real=[mine, theirs]))
        self.assertEqual([j["group"] for j in view["jobs"]], ["vm/100"])

    def test_no_cut_line_when_everything_is_shown(self) -> None:
        view = build(data(decisions=[decision(1, "gc", NOW - timedelta(hours=1), NOW + timedelta(hours=1))]))
        self.assertEqual((view["decisions_more"], view["jobs_more"]), ("", ""))

    def test_the_rendered_fragment_stays_under_its_size_bound(self) -> None:
        import time

        from app.web.common import templates

        started = time.perf_counter()
        view = build(self.fixture())
        built = time.perf_counter() - started
        html = templates.get_template("_conductor_run.html").render(run=view)
        print(f"\nsynthetic {self.GUESTS} guests: {len(html.encode())} bytes, build {built * 1000:.0f} ms")
        self.assertLess(len(html.encode()), self.MAX_FRAGMENT_BYTES)


class KindTests(ViewTestCase):
    def test_an_unknown_task_kind_is_drawn_as_other_with_a_word(self) -> None:
        start = NOW - timedelta(hours=2)
        view = build(data(real=[real("reader-xyz", start, start + timedelta(minutes=10))]))
        (bar,) = row_bars(view, DS, False)
        self.assertIn("is-other", bar["cls"])
        self.assertTrue(bar["tip"].startswith("Other · "))
        self.assertNotIn("conductor.", bar["tip"])
        self.assertIn("other", [item["kind"] for item in view["legend"]])
        self.assertEqual(view["jobs"][0]["what"], "Other")

    def test_a_known_kind_is_untouched(self) -> None:
        self.assertEqual(tv._kind("restore"), "restore")
        self.assertEqual(tv._kind("gc"), "gc")


class RunningCountTests(ViewTestCase):
    def test_counted_like_the_headline(self) -> None:
        rows = [
            {"kind": "backup", "start": NOW - timedelta(minutes=1), "end": NOW + timedelta(hours=1), "aborted": False},
            {"kind": "verify", "start": NOW - timedelta(minutes=1), "end": NOW + timedelta(hours=1), "aborted": True},
            {"kind": "prune", "start": NOW, "end": NOW, "aborted": False},
            {"kind": "gc", "start": NOW - timedelta(hours=3), "end": NOW - timedelta(hours=2), "aborted": False},
        ]
        self.assertEqual(tv.running_counts(rows, NOW), {"backup": 1, "sync": 0, "verify": 0, "gc": 0})


class EmptyStateTests(ViewTestCase):
    def test_no_box_without_a_dry_run(self) -> None:
        self.assertIsNone(build(data(), cluster_mode="off"))
        self.assertIsNone(build(data(), cluster_mode="off", ds_modes={(HOST, "store-a"): "off"}))

    def test_just_switched_on(self) -> None:
        view = build(data())
        self.assertEqual(
            view["notes"][0], {"cls": "info", "text": "No decisions yet – the first round runs within a minute."}
        )
        self.assertFalse(view["has_bars"])
        self.assertEqual(len(view["lanes"]), 3)

    def test_cluster_off_but_a_datastore_in_dry_run_shows_only_datastore_lanes(self) -> None:
        view = build(data(), cluster_mode="off", ds_modes={(HOST, "store-a"): "dry_run"})
        self.assertEqual([lane["kind"] for lane in view["lanes"]], ["datastore"])
        self.assertIn(
            "The cluster is off; only the datastores in dry run are planned.", [n["text"] for n in view["notes"]]
        )

    def test_the_note_of_an_active_cluster_names_only_what_is_not_conducted(self) -> None:
        # Seen live (v3.43.8): an active cluster's box said "The cluster is off; ...". Since v4 Backup Sentinel conducting
        # is the norm: no note says so, only what is not conducted.
        dry = "Prune, GC and verify on the datastores in dry run are only planned."
        expected = {("active",): None, ("dry_run",): dry, ("active", "dry_run"): dry}
        lane_b = {"id": f"ds:{HOST}/store-b", "kind": "datastore", "label": f"{HOST}/store-b", "host": HOST,
                  "store": "store-b"}  # fmt: skip
        for modes, text in expected.items():
            ds_modes = dict(zip([(HOST, "store-a"), (HOST, "store-b")], modes, strict=False))
            view = build(data(lanes=[*LANES, lane_b]), cluster_mode="active", ds_modes=ds_modes)
            notes = [n["text"] for n in view["notes"]]
            if text:
                self.assertIn(text, notes, modes)
            self.assertFalse(any("off" in n or "Backup Sentinel runs" in n for n in notes), (modes, notes))
            self.assertEqual(len(notes), 1 + bool(text), notes)  # besides "no decisions yet"
        notes = [n["text"] for n in build(data(), cluster_mode="off", ds_modes={(HOST, "store-a"): "active"})["notes"]]
        self.assertIn("The cluster is off: its backups run through PVE's backup jobs.", notes)

    def test_an_unreadable_pbs_is_named_with_its_reason(self) -> None:
        for why, text in (
            ("pbs-main: no Sys.Audit on /system/tasks", "no right to list its tasks: Sys.Audit is missing"),
            ("pbs-main: connection refused", "not reachable"),
            ("no registration", "no token registered"),
        ):
            view = build(data(), unreadable={("pbs", HOST): why})
            self.assertIn(
                {
                    "cls": "warn",
                    "text": f"PBS pbs-main cannot be read ({text}): nothing is planned for its datastores.",
                },
                view["notes"],
            )

    def test_an_unreadable_pbs_that_the_diagram_does_not_show_is_left_out(self) -> None:
        view = build(data(), unreadable={("pbs", "other.example.de"): "x", ("node", 2, "pve1"): "x"})
        self.assertEqual([n["cls"] for n in view["notes"]], ["info"])  # only "no decisions yet"

    def test_an_unreadable_node_and_cluster(self) -> None:
        view = build(data(), unreadable={("node", 1, "pve2"): "x", ("pve", 1): "not registered"})
        texts = [n["text"] for n in view["notes"]]
        self.assertIn("Node pve2: its running backups cannot be read; nothing is planned there for now.", texts)
        self.assertIn("The cluster has no API token: no backups are planned.", texts)

    def test_verify_state_not_read_yet(self) -> None:
        view = build(data(), not_ready={(HOST, "store-a"), ("other.example.de", "x")})
        self.assertIn(
            {"cls": "info", "text": "pbs-main | store-a: verify state not read yet – after the next sync."},
            view["notes"],
        )
        self.assertEqual(len([n for n in view["notes"] if "verify state" in n["text"]]), 1)

    def test_a_real_task_names_its_namespace_in_the_tip_and_the_jobs_table(self) -> None:
        start = NOW - timedelta(hours=3)
        at_ns = real("verify", start, start + timedelta(hours=1)) | {"host": HOST, "store": "store-a", "ns": "b"}
        at_root = real("gc", start, start + timedelta(hours=1), group="") | {"host": HOST, "store": "store-a", "ns": ""}
        view = build(data(real=[at_ns, at_root]))
        tips = [bar["tip"] for bar in row_bars(view, DS, False)]
        # the place stands in the headline, beside what and whom
        self.assertIn(
            "Place: pbs-main | store-a | b", next(tip for tip in tips if tip.startswith("Verify")).split("\n")
        )
        self.assertFalse(any("pbs-main/store-a" in tip for tip in tips if tip.startswith("GC")), tips)
        where = {job["what"]: job["where"] for job in view["jobs"]}
        self.assertEqual(where, {"Verify": ["pbs-main", "store-a", "b"], "GC": ["pbs-main", "store-a"]})

    def test_a_route_with_missing_offsite_copies_says_how_many_and_why(self) -> None:
        pulls = [
            {"src": (HOST, "store-a", ""), "dst": ("off.example.de", "store-c", "site"),
             "counts": {"next": 1, "busy": 3}},
            {"src": ("other.example.de", "x", ""), "dst": ("off.example.de", "y", ""), "counts": {"next": 2}},
        ]  # fmt: skip
        notes = [n for n in build(data(), pulls=pulls)["notes"] if " pulls " in n["text"]]
        self.assertEqual(len(notes), 1, notes)  # the route of a datastore the diagram does not show: no note
        # short, both ends whole (with their PBS); the reasons in words in the hover
        self.assertFalse(notes[0]["elsewhere"])
        self.assertEqual(
            notes[0]["text"], "4 pulls pbs-main | store-a → off.example.de | store-c | site: 3 wait, 1 next"
        )
        self.assertEqual(notes[0]["tip"], "3 wait, datastore busy\n1 start next")
        one = [{**pulls[0], "counts": {"line": 2, "busy": 3}}]
        (note,) = [n for n in build(data(), pulls=one)["notes"] if " pulls " in n["text"]]
        self.assertEqual(note["text"], "5 pulls pbs-main | store-a → off.example.de | store-c | site: wait")

    def test_another_clusters_pulls_into_a_shared_datastore_come_last_and_marked(self) -> None:
        pulls = [
            {"src": ("other.example.de", "x", ""), "dst": (HOST, "store-a", "theirs"), "counts": {"running": 2}},
            {"src": (HOST, "store-a", ""), "dst": ("off.example.de", "store-c", "site"), "counts": {"next": 1}},
        ]
        notes = [n for n in build(data(), pulls=pulls)["notes"] if " pull" in n["text"]]
        self.assertEqual([n["elsewhere"] for n in notes], [False, True])  # this cluster's first
        self.assertEqual(notes[1]["text"], "2 pulls other.example.de | x → pbs-main | store-a | theirs: running")
        page = (ROOT / "templates" / "_conductor_run.html").read_text()
        self.assertIn("{% if note.elsewhere %} is-elsewhere{% endif %}", page)
        self.assertIn(".rt-notes .is-elsewhere { color: var(--muted); }", (ROOT / "static" / "style.css").read_text())

    def test_a_note_names_the_guest_of_its_group(self) -> None:
        waits = {(HOST, "store-a", "", "vm/100"): "backup", (HOST, "store-a", "", "vm/7"): "backup"}
        bar = real("backup", NOW - timedelta(hours=3), NOW - timedelta(hours=2))  # vm/100 is "vm100" there
        (note,) = [n for n in build(data(real=[{**bar, "ns": ""}]), waits=waits)["notes"] if "tip" in n]
        self.assertEqual(note["tip"], "pbs-main | store-a: vm100 vm/100, vm/7")  # no name known: the group alone
        # a bar of the same group in ANOTHER namespace is another cluster's guest: no name rather than a wrong one
        (note,) = [n for n in build(data(real=[{**bar, "ns": "other"}]), waits=waits)["notes"] if "tip" in n]
        self.assertEqual(note["tip"], "pbs-main | store-a: vm/100, vm/7")
        by_place = {**data(), "guest_name": lambda place, group: "seven" if (place[2], group) == ("", "vm/7") else None}
        (note,) = [n for n in build(by_place, waits=waits)["notes"] if "tip" in n]
        self.assertEqual(note["tip"], "pbs-main | store-a: vm/100, seven vm/7")  # named by its place

    def test_a_verify_that_waits_for_a_write_of_its_group(self) -> None:
        waits = {
            (HOST, "store-a", "", "vm/100"): "backup",
            (HOST, "store-a", "offsite", "vm/200"): "pull",
            (HOST, "store-a", "offsite", "vm/201"): "pull",
            ("other.example.de", "x", "", "vm/300"): "backup",  # a datastore the diagram does not show
        }
        notes = [n for n in build(data(), waits=waits)["notes"] if "for" in n["text"] and "verif" in n["text"]]
        # one line per reason with the count; the groups in the tooltip
        self.assertEqual(
            [(n["text"], n["tip"]) for n in notes],
            [
                ("1 verify waits for tonight's backup.", "pbs-main | store-a: vm/100"),
                ("2 verifies wait for the offsite pull.", "pbs-main | store-a | offsite: vm/200, vm/201"),
            ],
        )
        self.assertFalse(any("help" in n for n in notes))  # why they wait needs no explanation


# --- the reasons ---


def planner_reasons() -> set[str]:
    """Every reason the planner can give: string literals passed as `reason=`,
    assigned to a variable `reason`, the third argument of `_abort(...)`, and
    what `_sync_reason` returns."""
    tree = ast.parse((ROOT / "app/services/conductor/planner.py").read_text())

    def literals(node: ast.AST) -> set[str]:
        """The strings a value can be: a literal, or either branch of `a if cond else b`."""
        if isinstance(node, ast.Constant):
            return {node.value} if isinstance(node.value, str) else set()
        if isinstance(node, ast.IfExp):
            return literals(node.body) | literals(node.orelse)
        return set()

    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "reason":
            found |= literals(node.value)
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "reason" for t in node.targets):
            found |= literals(node.value)
        elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_abort" and len(node.args) >= 3:
            found |= literals(node.args[2])
        elif isinstance(node, ast.FunctionDef) and node.name == "_sync_reason":
            for ret in ast.walk(node):
                if isinstance(ret, ast.Return) and ret.value is not None:
                    found |= literals(ret.value)
    return {reason for reason in found if reason}


class ReasonTests(unittest.TestCase):
    def test_the_parser_finds_the_known_reasons(self) -> None:
        self.assertTrue(
            {
                "due_daily",
                "due_weekly",
                "retry",
                "window_end",
                "unknown_estimate",
                "too_long_for_any_window",
            }
            <= planner_reasons()
        )

    def test_every_planner_reason_has_a_sentence_in_both_languages(self) -> None:
        for lang in ("de", "en"):
            strings = json.loads((ROOT / f"app/i18n/{lang}.json").read_text(encoding="utf-8"))
            for reason in sorted(planner_reasons()):
                sentence = strings.get(f"conductor.reason.{reason}")
                self.assertTrue(sentence, f"{lang}: conductor.reason.{reason} is missing")
                self.assertTrue(sentence.endswith("."), f"{lang}: {reason} is not a sentence")
            for kind in ("backup", "sync", "verify", "gc", "prune"):
                self.assertTrue(strings.get(f"conductor.reason_kind.{kind}"), f"{lang}: default for {kind}")

    def test_a_start_without_a_reason_gets_the_sentence_of_its_kind(self) -> None:
        set_language("en")
        self.addCleanup(set_language, "de")
        self.assertEqual(tv.reason_text("gc", ""), "The garbage collection is due.")
        self.assertEqual(tv.reason_text("backup", "retry"), "Second attempt after a failed backup.")

    def test_all_new_keys_exist_in_both_languages_with_the_same_placeholders(self) -> None:
        de = json.loads((ROOT / "app/i18n/de.json").read_text(encoding="utf-8"))
        en = json.loads((ROOT / "app/i18n/en.json").read_text(encoding="utf-8"))
        keys = {k for k in de if k.startswith(("conductor.rt_", "conductor.reason"))}
        self.assertEqual(keys, {k for k in en if k.startswith(("conductor.rt_", "conductor.reason"))})
        import re

        for key in keys:
            self.assertEqual(sorted(re.findall(r"{(\w+)}", de[key])), sorted(re.findall(r"{(\w+)}", en[key])), key)


def own(kind: str, start: datetime, end, ok=True, detail="", group="", guest=None, lane: str = DS) -> dict:
    """An own task of Backup Sentinel as `timeline()` hands it over (in `real`, `ours`)."""
    return real(kind, start, end, lane, ok, group, guest) | {"ours": True, "detail": detail, "task_id": 1}


def active_row(i: int, kind: str, reason: str, at: datetime, task=None, **kw) -> dict:
    return (
        decision(i, kind, at, at, reason=reason, group="", guest=None, node="") | {"mode": "active", "task": task} | kw
    )


class ActiveLaneTests(ViewTestCase):
    MODES: ClassVar[dict] = {(HOST, "store-a"): "active"}

    def view(self, real_=(), decisions=(), active=(), **kw) -> dict:
        d = data(real=real_, decisions=decisions) | {"active_decisions": list(active)}
        return build(d, ds_modes=self.MODES, cluster_mode="off", **kw)

    def test_an_own_finished_gc_is_one_solid_bar_without_a_mark(self) -> None:
        start = NOW - timedelta(hours=3)
        view = self.view([own("gc", start, start + timedelta(hours=1))])
        bars = row_bars(view, DS, False)
        self.assertEqual(len(bars), 1)
        (bar,) = bars
        self.assertTrue(bar["own"])
        self.assertEqual(bar["mark"], "")  # Backup Sentinel is the norm: no S
        self.assertEqual(bar["pad"], 0)
        self.assertIn("is-real", bar["cls"])
        self.assertIn("is-gc", bar["cls"])
        self.assertNotIn("is-virtual", bar["cls"])
        self.assertNotIn("is-foreign", bar["cls"])
        self.assertNotIn("Started by Backup Sentinel", bar["tip"])
        self.assertNotIn("Not started by Backup Sentinel", bar["tip"])

    def test_an_own_running_verify_is_open_ended(self) -> None:
        start = NOW - timedelta(hours=2)
        view = self.view([own("verify", start, None, ok=None)])
        (bar,) = row_bars(view, DS, False)
        self.assertIn("is-running", bar["cls"])
        self.assertAlmostEqual(float(bar["x"]) + float(bar["w"]), float(view["now"]["x"]), places=2)
        self.assertIn("running", bar["tip"])
        self.assertEqual(view["own_counts"]["verify"], 1)

    def test_a_failed_own_verify_is_red(self) -> None:
        start = NOW - timedelta(hours=2)
        view = self.view([own("verify", start, start + timedelta(minutes=30), ok=False, detail="refused: x")])
        (bar,) = row_bars(view, DS, False)
        self.assertIn("is-failed", bar["cls"])
        self.assertNotIn("is-muted", bar["cls"])
        self.assertIn("failed – refused: x", bar["tip"])

    def test_an_aborted_or_unknown_own_task_is_muted_without_a_mark(self) -> None:
        start = NOW - timedelta(hours=5)
        view = self.view(
            [
                own("verify", start, start + timedelta(hours=1), ok=None, detail="aborted on stop"),
                own("gc", start + timedelta(hours=2), start + timedelta(hours=2), ok=None, detail="outcome unknown"),
            ]
        )
        aborted, unknown = row_bars(view, DS, False)
        for bar in (aborted, unknown):
            self.assertIn("is-muted", bar["cls"])
            self.assertEqual(bar["mark"], "")
        self.assertIsNotNone(aborted["cut"])  # the cut mark of an abort
        self.assertIn("aborted: Stopped by the operator", aborted["tip"])
        self.assertNotIn("aborted on stop", aborted["tip"])  # the sentence, not the raw text under it
        self.assertIn("outcome unknown", unknown["tip"])
        self.assertTrue(view["legend_muted"])

    def test_an_abort_that_was_not_backup_sentinels_is_red(self) -> None:
        """PBS shut down under a running verify: its work is lost and nobody here decided that. It is shown as
        what went wrong - not pale in the verify's colour like one of Backup Sentinel's own orderly aborts."""
        start = NOW - timedelta(hours=2)
        shutdown = "Server shutdown requested - aborting task"
        view = self.view(
            [own("verify", start, start + timedelta(minutes=22), ok=None, detail=shutdown, group="vm/100")]
        )
        (bar,) = row_bars(view, DS, False)
        self.assertIn("is-failed", bar["cls"])
        self.assertNotIn("is-muted", bar["cls"])
        self.assertIsNotNone(bar["cut"])
        self.assertIn(shutdown, bar["tip"])

    def test_the_latest_unwell_verify_of_a_group_says_when_the_next_try_comes(self) -> None:
        from unittest import mock

        from app.services.conductor import timeline_view

        start = NOW - timedelta(hours=5)
        shutdown = "Server shutdown requested - aborting task"
        rows = [
            own("verify", start, start + timedelta(minutes=10), ok=False, detail="x", group="vm/100"),
            own(
                "verify",
                start + timedelta(hours=2),
                start + timedelta(hours=3),
                ok=None,
                detail=shutdown,
                group="vm/100",
            ),
        ]
        key = timeline_view._verify_key(rows[0])
        with mock.patch.object(timeline_view, "_verify_holds", return_value={key: ("busy", None, 0)}):
            view = self.view(rows)
        older, latest = sorted(row_bars(view, DS, False), key=lambda b: float(b["x"]))
        self.assertIn("Next try: as soon as the datastore is free", latest["tip"])
        self.assertNotIn("Next try", older["tip"])  # tried again since
        with mock.patch.object(timeline_view, "_verify_holds", return_value={}):  # nothing open any more
            view = self.view(rows)
        self.assertFalse(any("Next try" in b["tip"] for b in row_bars(view, DS, False)))

    def test_the_next_try_names_its_moment_where_it_has_one(self) -> None:
        from app.services.conductor import timeline_view

        tz = NOW.tzinfo
        self.assertIn("Next try: not before", timeline_view.retry_text(("backoff", NOW, 0), tz))
        self.assertEqual(timeline_view.retry_text(("queue", None, 3), tz), "Next try: after 3 other verifies")
        self.assertEqual(timeline_view.retry_text(("running", None, 0), tz), "")
        self.assertEqual(timeline_view.retry_text(None, tz), "")

    def test_an_own_task_sentinel_aborted_is_listed_as_aborted_with_its_reason(self) -> None:
        # Seen live (v3.43.8): an own verify Backup Sentinel aborted for a backup was listed as "outcome unknown".
        start = NOW - timedelta(hours=5)
        view = self.view(
            [
                own("verify", start, start + timedelta(minutes=2), ok=None, group="vm/1",
                    detail="aborted: backup_due: abort requested - aborting task"),
                own("verify", start + timedelta(hours=1), start + timedelta(hours=2), ok=None, group="vm/2",
                    detail="aborted on stop"),
                own("verify", start + timedelta(hours=3), start + timedelta(hours=3, minutes=5), ok=None,
                    group="vm/3", detail="abort requested - aborting task"),
                own("gc", start + timedelta(hours=4), start + timedelta(hours=4), ok=None, detail="outcome unknown"),
            ]
        )  # fmt: skip
        results = {j["group"] or j["guest"]: j["result"] for j in view["jobs"]}
        self.assertEqual(results["vm/1"], "aborted: A backup takes precedence on a slow datastore.")
        self.assertEqual(results["vm/2"], "aborted: Stopped by the operator: an own run was aborted.")
        self.assertEqual(results["vm/3"], "aborted")
        self.assertEqual(results[""], "outcome unknown")
        bars = {b["tip"].splitlines()[0]: b for b in row_bars(view, DS, False)}
        tip = next(b["tip"] for k, b in bars.items() if "vm/1" in k)
        self.assertIn("aborted: A backup takes precedence on a slow datastore.", tip)

    def test_prune_and_protect_are_ticks(self) -> None:
        at = NOW - timedelta(hours=3)
        view = self.view([own("prune", at, at), own("protect", at, at), own("unprotect", at, at)])
        bars = row_bars(view, DS, False)
        self.assertEqual(len(bars), 3)
        self.assertTrue(all(b["tick"] and b["own"] and float(b["w"]) == 0 for b in bars))

    def test_a_task_of_somebody_else_stays_a_plain_filled_bar(self) -> None:
        start = NOW - timedelta(hours=3)
        view = self.view([real("backup", start, start + timedelta(hours=1)), real("verify", start, None, ok=None)])
        bars = row_bars(view, DS, False)
        self.assertEqual(len(bars), 2)
        self.assertFalse(any(b["own"] or b["mark"] for b in bars))

    def test_no_hatched_bars_on_an_active_lane_even_with_dry_run_rows_from_before(self) -> None:
        before = decision(1, "gc", NOW - timedelta(hours=8), NOW - timedelta(hours=7), group="", guest=None)
        view = self.view(decisions=[before])
        lane = next(lane_ for lane_ in view["lanes"] if lane_["id"] == DS)
        self.assertEqual([r["virtual"] for r in lane["rows"]], [False])  # one row: what really ran
        self.assertEqual(lane["mode"], "active")
        self.assertNotIn("ds_active", lane)  # no chip "active": the norm
        self.assertFalse(lane["ds_dry"])
        self.assertFalse(lane["ds_off"])
        self.assertEqual(view["counts"]["gc"], 0)  # nor does it count as "would run now"

    def test_a_dry_run_lane_is_unchanged_next_to_an_active_one(self) -> None:
        two = [*LANES, {"id": "ds:h2/s2", "kind": "datastore", "label": "h2/s2", "host": "h2", "store": "s2"}]
        dec = decision(1, "verify", NOW - timedelta(hours=1), NOW + timedelta(hours=1), lanes=["ds:h2/s2"])
        dec |= {"host": "h2", "store": "s2"}
        view = tv.build(
            data(decisions=[dec], lanes=two) | {"active_decisions": []},
            info(ds_modes={(HOST, "store-a"): "active", ("h2", "s2"): "dry_run"}, cluster_mode="off"),
            NAMES,
            BERLIN,
        )
        (bar,) = row_bars(view, "ds:h2/s2", True)
        self.assertIn("is-virtual", bar["cls"])
        self.assertEqual(view["counts"]["verify"], 1)
        self.assertEqual(
            [r["virtual"] for r in next(lane_ for lane_ in view["lanes"] if lane_["id"] == "ds:h2/s2")["rows"]],
            [False, True],
        )

    def test_title_and_headline_have_two_parts(self) -> None:
        start = NOW - timedelta(hours=1)
        two = [*LANES, {"id": "ds:h2/s2", "kind": "datastore", "label": "h2/s2", "host": "h2", "store": "s2"}]
        dec = decision(1, "gc", start, NOW + timedelta(hours=1), group="", guest=None, lanes=["ds:h2/s2"])
        dec |= {"host": "h2", "store": "s2"}
        view = tv.build(
            data(
                real=[own("verify", start, None, ok=None), own("gc", start, None, ok=None)], decisions=[dec], lanes=two
            )
            | {"active_decisions": []},
            info(ds_modes={(HOST, "store-a"): "active", ("h2", "s2"): "dry_run"}, cluster_mode="off"),
            NAMES,
            BERLIN,
        )
        self.assertEqual(view["title"], "Activity")
        self.assertEqual(
            [p["text"] for p in view["headline_parts"]],
            [
                "1 verify and 1 GC are running right now.",
                "In dry run Backup Sentinel would now be running 1 GC.",
            ],
        )

    def test_only_active_says_what_it_runs_and_nothing_about_dry_run(self) -> None:
        view = self.view()
        self.assertEqual(
            [p["text"] for p in view["headline_parts"]], ["Backup Sentinel is not running anything at the moment."]
        )
        self.assertFalse(view["legend_virtual"])
        self.assertNotIn("legend_own", view)
        self.assertFalse(view["legend_real"])  # every lane is conducted: no "filled: scheduled jobs"

    def test_dry_run_alone_keeps_its_title_and_headline(self) -> None:
        view = build(data(decisions=[decision(1, "gc", NOW - timedelta(hours=1), NOW + timedelta(hours=1))]))
        self.assertEqual(view["title"], "Dry run")
        self.assertEqual(view["headline"], "Backup Sentinel would now be running 1 GC.")
        self.assertEqual(len(view["headline_parts"]), 1)
        self.assertTrue(view["legend_real"])  # lanes in dry run: the scheduled jobs are filled
        self.assertFalse(view["legend_foreign"])

    def test_the_box_is_served_for_own_tasks_after_the_switch_back(self) -> None:
        view = tv.build(
            data() | {"own_recent": True}, info(ds_modes={(HOST, "store-a"): "off"}, cluster_mode="off"), NAMES
        )
        self.assertIsNotNone(view)
        self.assertIsNone(tv.build(data() | {"own_recent": False}, info(cluster_mode="off"), NAMES))

    def test_decisions_show_the_result_or_the_reason_it_was_not_started(self) -> None:
        at = NOW - timedelta(hours=1)
        end = at + timedelta(minutes=20)
        view = self.view(
            decisions=[decision(1, "gc", at - timedelta(hours=9), at - timedelta(hours=8), group="", guest=None)],
            active=[
                active_row(10, "verify", "due_daily", at, {"end": None, "ok": None, "detail": ""}),
                active_row(11, "gc", "due_daily", at + timedelta(minutes=1), {"end": end, "ok": True, "detail": ""}),
                active_row(
                    12,
                    "verify",
                    "due_daily",
                    at + timedelta(minutes=2),
                    {"end": end, "ok": False, "detail": "refused: x"},
                ),
                active_row(
                    13,
                    "verify",
                    "due_daily",
                    at + timedelta(minutes=3),
                    {"end": end, "ok": None, "detail": "aborted on stop"},
                ),
                active_row(14, "verify", "already_running", at + timedelta(minutes=4), None),
                active_row(15, "prune", "gc_running", at + timedelta(minutes=5), None),
            ],
        )
        rows = {r["id"]: r for r in view["decisions"]}
        self.assertEqual(rows[10]["state"], "carried out: running")
        self.assertEqual(rows[11]["state"], "carried out: done")
        self.assertEqual(rows[12]["state"], "failed – refused: x")
        self.assertEqual(rows[13]["state"], "carried out: aborted")
        self.assertEqual(rows[14]["state"], "not started")
        self.assertIn("Already running", rows[14]["reason"])
        self.assertEqual(rows[15]["state"], "not carried out")
        self.assertIn("garbage collection", rows[15]["reason"])  # the reason text of executor.GC_RUNNING
        self.assertEqual(rows[1]["state"], "would start")  # a dry-run row stays a "would"
        self.assertEqual({r["mode"] for r in rows.values()}, {"active", "virtual"})
        self.assertTrue(view["show_state"])

    def test_every_executor_reason_has_a_sentence_in_both_languages(self) -> None:
        from app.services.conductor import executor

        for lang in ("de", "en"):
            strings = json.loads((ROOT / f"app/i18n/{lang}.json").read_text(encoding="utf-8"))
            for reason in executor.REASONS:
                self.assertTrue(strings.get(f"conductor.reason.{reason}"), f"{lang}: {reason}")

    def test_the_dashboard_line_gains_the_real_part(self) -> None:
        self.assertEqual(
            tv.dashboard_line({"gc": 1}, {"verify": 1}),
            "1 verify is running right now. Dry run: Backup Sentinel would now be running 1 GC.",
        )
        self.assertEqual(tv.dashboard_line(None, {"gc": 1}), "1 GC is running right now.")
        self.assertEqual(tv.dashboard_line({}, {}), "Dry run: at the moment Backup Sentinel would not start anything.")


def many(kind: str, n: int, start: datetime, step=timedelta(seconds=30), **kw) -> list[dict]:
    return [
        own(kind, start + i * step, start + i * step, group=f"vm/{100 + i}", guest=f"vm{100 + i}", **kw)
        for i in range(n)
    ]


class FixRoundTests(ViewTestCase):
    MODES: ClassVar[dict] = {(HOST, "store-a"): "active"}

    def view(self, real_=(), active=(), decisions=(), **kw) -> dict:
        d = data(real=real_, decisions=decisions) | {"active_decisions": list(active)}
        return build(d, ds_modes=self.MODES, cluster_mode="off", **kw)

    def test_ticks_of_one_hour_become_one_tick_with_a_count_failed_ones_stay_single(self) -> None:
        night = NOW - timedelta(hours=8)
        failed = own(
            "verify", night + timedelta(minutes=5), night + timedelta(minutes=9), ok=False, detail="boom", group="vm/1"
        )
        view = self.view([*many("prune", 23, night), failed])
        bars = row_bars(view, DS, False)
        ticks = [b for b in bars if b["tick"]]
        self.assertEqual(len(ticks), 1)
        self.assertEqual(ticks[0]["count"], 23)
        self.assertEqual(ticks[0]["mark"], "×23")  # a count, no S on an aggregate
        self.assertIn("23 prunes", ticks[0]["tip"])
        self.assertEqual(ticks[0]["tip"].count("vm/"), 10)  # at most 10 groups, then an ellipsis
        self.assertIn("…", ticks[0]["tip"])
        self.assertEqual(len([b for b in bars if "is-failed" in b["cls"]]), 1)

    def test_a_failed_tick_stays_single_inside_an_hour_of_ticks(self) -> None:
        night = NOW - timedelta(hours=8)
        bad = own(
            "prune", night + timedelta(minutes=1), night + timedelta(minutes=1), ok=False, detail="x", group="vm/1"
        )
        bars = row_bars(self.view([*many("prune", 5, night), bad]), DS, False)
        self.assertEqual(sum(1 for b in bars if "is-failed" in b["cls"]), 1)
        self.assertEqual(sorted(b.get("count", 1) for b in bars), [1, 5])

    def test_the_cap_keeps_failed_and_running_before_anything_else(self) -> None:
        base = NOW - timedelta(hours=23)  # far from now
        oks = [
            real("backup", base + i * timedelta(minutes=3), base + i * timedelta(minutes=3, seconds=50), ok=True)
            for i in range(30)
        ]
        near = [
            real("gc", NOW - timedelta(minutes=i * 2 + 1), NOW - timedelta(minutes=i * 2), ok=True) for i in range(160)
        ]
        failed = own("verify", base, base + timedelta(minutes=1), ok=False, detail="boom")
        running = own("verify", base + timedelta(minutes=2), None, ok=None)
        muted = own(
            "verify", base + timedelta(minutes=4), base + timedelta(minutes=5), ok=None, detail="aborted on stop"
        )
        bars = row_bars(self.view([*oks, *near, failed, running, muted]), DS, False)
        self.assertEqual(len(bars), tv.MAX_BARS)
        classes = " ".join(b["cls"] for b in bars)
        self.assertIn("is-failed", classes)
        self.assertIn("is-running", classes)
        self.assertIn("is-muted", classes)

    def test_the_jobs_list_keeps_a_failed_job_beyond_its_cap(self) -> None:
        old = NOW - timedelta(hours=20)
        jobs = [
            real("backup", NOW - timedelta(minutes=i + 1), NOW - timedelta(minutes=i), ok=True)
            for i in range(tv.MAX_JOBS + 20)
        ]
        view = self.view([*jobs, real("sync", old, old + timedelta(minutes=5), ok=False)])
        self.assertTrue(any(j["failed"] for j in view["jobs"]))
        self.assertEqual(len(view["jobs"]), tv.MAX_JOBS)

    def test_instant_rows_stay_single_and_important_rows_survive(self) -> None:
        night = NOW - timedelta(hours=8)
        folded = [active_row(100 + i, "prune", "", night + timedelta(minutes=i), {"end": night, "ok": True, "detail": ""},
                             group=f"vm/{i}", guest=None, decided_at=night + timedelta(minutes=i)) for i in range(23)]  # fmt: skip
        failed = active_row(
            300, "verify", "due_daily", night, {"end": night, "ok": False, "detail": "boom"}, decided_at=night
        )
        held = active_row(
            301, "verify", "already_running", night - timedelta(hours=4), None, decided_at=night - timedelta(hours=4)
        )
        filler = [active_row(400 + i, "gc", "due_daily", night - timedelta(hours=2, minutes=i), {"end": NOW, "ok": True, "detail": ""},
                             decided_at=night - timedelta(hours=2, minutes=i)) for i in range(tv.LATEST_DECISIONS + 5)]  # fmt: skip
        view = self.view(active=[*folded, failed, held, *filler])
        rows = view["decisions"]
        self.assertFalse([r for r in rows if r.get("folded")])  # every prune is its own row (2026-12-04)
        ids = {r["id"] for r in rows}
        self.assertIn(300, ids)
        self.assertIn(301, ids)
        self.assertLessEqual(len(rows), tv.LATEST_DECISIONS)

    def test_held_failed_and_aborted_rows_are_never_cut_at_the_cap(self) -> None:
        night = NOW - timedelta(hours=8)
        many = tv.LATEST_DECISIONS + 7
        held = [active_row(500 + i, "verify", "already_running", night - timedelta(minutes=i), None, group=f"vm/{i}",
                           decided_at=night - timedelta(minutes=i)) for i in range(many - 2)]  # fmt: skip
        failed = active_row(700, "verify", "due_daily", night, {"end": night, "ok": False, "detail": "boom"},
                            decided_at=night)  # fmt: skip
        aborted = active_row(701, "verify", "due_daily", night, {"end": night, "ok": None, "detail": "aborted"},
                             decided_at=night + timedelta(minutes=1))  # fmt: skip
        ordinary = [active_row(800 + i, "gc", "due_daily", NOW - timedelta(minutes=i), {"end": NOW, "ok": True,
                               "detail": ""}, decided_at=NOW - timedelta(minutes=i)) for i in range(5)]  # fmt: skip
        rows = self.view(active=[*held, failed, aborted, *ordinary])["decisions"]
        ids = {r["id"] for r in rows}
        self.assertTrue({r["id"] for r in held} <= ids)
        self.assertIn(700, ids)
        self.assertIn(701, ids)
        self.assertEqual(len(rows), many)  # the ordinary rows give way; the important ones all stay
        order = [(r["decided_at"], r["id"]) for r in rows]
        self.assertEqual(order, sorted(order, reverse=True))  # newest first

    def test_reason_texts_fit_the_kind(self) -> None:
        pairs = {
            "no_connection": ("gc", "verify", "prune", "protect", "unprotect"),
            "recheck_failed": ("gc", "verify", "prune", "protect", "unprotect"),
            "permission_hold": ("gc", "verify", "prune", "protect", "unprotect"),
            "outcome_unknown": ("gc", "verify", "prune", "protect", "unprotect"),
            "unsupported_kind": ("backup", "sync", "protect", "unprotect"),
            "already_running": ("gc", "verify"),
            "guard_one_start": ("gc", "verify"),
            "gc_running": ("prune", "verify"),
            "verify_running": ("gc",),
            "prune_running": ("gc",),
            "switched_off": ("gc", "verify", "prune", "protect", "unprotect"),
            "held_by_switch": ("gc", "verify", "prune", "protect", "unprotect"),
            "guard_prune_limit": ("prune",),
            "guard_protect_limit": ("protect", "unprotect"),
            "already_protected": ("protect",),
            "source_still_protected": ("unprotect",),
            "request_gone": ("protect", "unprotect"),
            "global_stop": ("abort",),
            "not_abortable": ("abort",),
            "abort_failed": ("abort",),
            "abort_sent": ("abort",),
        }
        from app.services.conductor import executor

        self.assertEqual(set(pairs), set(executor.REASONS))
        words = {
            "de": {
                "gc": ("Garbage", "GC"),
                "verify": ("Verify",),
                "prune": ("Prune",),
                "backup": ("Backup",),
                "sync": ("Sync",),
            },
            "en": {
                "gc": ("garbage", "GC"),
                "verify": ("verif",),
                "prune": ("prune",),
                "backup": ("backup",),
                "sync": ("sync",),
            },
        }
        for lang in ("de", "en"):
            set_language(lang)
            for reason, kinds in pairs.items():
                for kind in kinds:
                    text = tv.reason_text(kind, reason, active=True)
                    self.assertTrue(text and text != f"conductor.reason.{reason}", (lang, kind, reason))
                    for other, needles in words[lang].items():
                        # a reason that names the other task that blocks it
                        blocker = {"gc_running": "gc", "verify_running": "verify", "prune_running": "prune"}
                        if other == kind or blocker.get(reason) == other:
                            continue
                        plain = text.lower().replace("backup sentinel", "")  # the product's name is no task kind
                        self.assertFalse(any(n.lower() in plain for n in needles), (lang, kind, reason, text))

    def test_an_empty_reason_of_an_active_row_is_empty_text(self) -> None:
        row = active_row(1, "prune", "", NOW - timedelta(hours=1), {"end": NOW, "ok": True, "detail": ""})
        self.assertEqual(self.view(active=[row])["decisions"][0]["reason"], "")
        self.assertEqual(tv.reason_text("", "", active=True), "")

    def test_state_texts(self) -> None:
        at = NOW - timedelta(hours=1)
        rows = {r["id"]: r for r in self.view(active=[
            active_row(1, "verify", "due_daily", at, None),
            active_row(2, "abort", "global_stop", at, None),
            active_row(3, "verify", "unsupported_kind", at, None),
            active_row(4, "abort", "abort_sent", at, None),
        ])["decisions"]}  # fmt: skip
        self.assertEqual(rows[1]["state"], "carried out – result not recorded")
        self.assertEqual(rows[2]["state"], "Abort sent")
        self.assertEqual(rows[3]["state"], "not started")
        self.assertEqual(rows[4]["state"], "not carried out")

    def test_a_held_backup_row_is_not_started_with_its_reason(self) -> None:
        # Seen live (v3.43.8): "Backup vm/100 | carried out – result not recorded | conductor.reason.own_open".
        at = NOW - timedelta(hours=1)
        rows = {r["id"]: r for r in self.view(active=[
            active_row(1, "backup", "own_open", at, None, group="vm/100"),
            active_row(2, "backup", "guest_refused", at, None, group="vm/101"),
            active_row(3, "backup", "due_daily", at, {"end": at, "ok": True, "detail": ""}, group="vm/102"),
            active_row(4, "backup", "outcome_unknown", at, {"end": None, "ok": None, "detail": "outcome unknown"},
                       group="vm/103"),
        ])["decisions"]}  # fmt: skip
        self.assertEqual(rows[1]["state"], "not started")
        self.assertEqual(rows[1]["reason"], "A backup of this guest by Backup Sentinel is still open.")
        self.assertIn("not started: A backup of this guest by Backup Sentinel is still open.", rows[1]["tip"])
        self.assertEqual(rows[2]["state"], "not started")
        self.assertIn("PVE refused this guest's start", rows[2]["reason"])
        self.assertEqual(rows[3]["state"], "carried out: done")
        self.assertEqual(rows[4]["state"], "carried out: running")

    def test_a_backup_held_after_a_pve_refusal_names_pve_and_its_refusal(self) -> None:
        at = NOW - timedelta(minutes=30)
        refused = {"end": at, "ok": False, "detail": "not_started: refused by PVE, HTTP 400: parameter verification"
                   " failed.; notification-mode: value 'none' does not have a value in the enumeration"}  # fmt: skip
        rows = {r["id"]: r for r in self.view(active=[
            active_row(1, "backup", "permission_hold", at, refused, group="vm/100"),
            active_row(2, "backup", "permission_hold", at, None, group="vm/101"),
            active_row(3, "backup", "start_refused", at, refused, group="vm/102"),
        ])["decisions"]}  # fmt: skip
        for i in (1, 2, 3):
            self.assertEqual(rows[i]["state"], "not started")
            self.assertIn("PVE", rows[i]["reason"])
            self.assertNotIn("PBS", rows[i]["reason"])
            self.assertNotIn("rights", rows[i]["reason"])
        self.assertIn("HTTP 400: parameter verification failed.", rows[1]["reason"])
        self.assertIn("within the last hour", rows[2]["reason"])
        self.assertIn("HTTP 400: parameter verification failed.", rows[3]["reason"])

    def test_every_reason_the_executors_can_write_has_a_text_in_both_languages(self) -> None:
        from app.i18n import t as tr
        from app.services.conductor import backup_exec, executor

        kinds = ("backup", "sync", "verify", "gc", "prune", "protect", "unprotect", "abort")
        for lang in ("de", "en"):
            set_language(lang)
            for reason in backup_exec.REASONS:
                key = f"conductor_backup.reason.{reason}"
                self.assertNotEqual(tr(key), key, (lang, reason))
                text = tv.reason_text("backup", reason, active=True)
                self.assertFalse(text.startswith("conductor"), (lang, reason, text))
            for reason in executor.REASONS:
                for kind in kinds:
                    text = tv.reason_text(kind, reason, active=True)
                    self.assertFalse(text.startswith("conductor"), (lang, kind, reason, text))
        set_language("en")
        executed = {backup_exec.OUTCOME_UNKNOWN, backup_exec.GLOBAL_STOP, backup_exec.CLUSTER_STOP}
        self.assertEqual(set(backup_exec.REASONS) - tv.HELD_REASONS, executed)

    def test_titles(self) -> None:
        dry = build(data(decisions=[decision(1, "gc", NOW - timedelta(hours=1), NOW + timedelta(hours=1))]))
        self.assertEqual(dry["title"], "Dry run")
        self.assertEqual(self.view()["title"], "Activity")

    def test_the_switched_back_state(self) -> None:
        view = tv.build(data(real=[own("gc", NOW - timedelta(hours=3), NOW - timedelta(hours=2))]) | {"own_recent": True},
                        info(ds_modes={(HOST, "store-a"): "off"}, cluster_mode="off"), NAMES, BERLIN)  # fmt: skip
        self.assertEqual(view["headline"], "Backup Sentinel no longer conducts here – activity of the last 14 days")
        self.assertEqual(view["title"], "Activity")
        self.assertFalse(any("No decisions yet" in n["text"] for n in view["notes"]))
        self.assertNotIn("atched", view["intro"])


if __name__ == "__main__":
    unittest.main()


def own_backup_row(i: int, vmid: int, started: datetime, ended=None, ok=None, detail="") -> dict:
    return {"id": i, "vmid": vmid, "started_at": started, "ended_at": ended, "ok": ok, "detail": detail}


class NormTests(ViewTestCase):
    """Since v4 Backup Sentinel conducts: its own bars carry no mark, only what is NOT Backup Sentinel's where Backup Sentinel conducts
    that kind is marked (horizontal lines, "Not started by Backup Sentinel", "foreign" in the jobs list)."""

    B = f"ds:{HOST}/store-b"
    TWO: ClassVar[list] = [
        *LANES,
        {"id": f"ds:{HOST}/store-b", "kind": "datastore", "label": f"{HOST}/store-b", "host": HOST, "store": "store-b"},
    ]

    def view(self, real_=(), **kw) -> dict:
        kw = {"cluster_mode": "off", "ds_modes": {(HOST, "store-a"): "active"}} | kw
        return build(data(real=real_, lanes=self.TWO) | {"active_decisions": []}, **kw)

    def test_a_task_not_sentinels_on_an_active_datastore_is_the_dashed_exception(self) -> None:
        start = NOW - timedelta(hours=3)
        view = self.view([real("verify", start, start + timedelta(hours=1)), own("gc", start, start)])
        verify, gc = sorted(row_bars(view, DS, False), key=lambda b: b["kind"], reverse=True)
        self.assertIn("is-foreign", verify["cls"])
        self.assertTrue(verify["foreign"])
        # what and whom stay the headline; "foreign" stands beside it, the sentence below
        self.assertIn("Not started by Backup Sentinel", verify["tip"].split("\n"), verify["tip"])
        self.assertIn("\nNot started by Backup Sentinel", verify["tip"])
        self.assertNotIn("is-foreign", gc["cls"])
        self.assertNotIn("Backup Sentinel", gc["tip"])
        self.assertTrue(view["legend_foreign"])
        jobs = {j["what"]: j for j in view["jobs"]}
        self.assertTrue(jobs["Verify"]["foreign"])
        self.assertFalse(jobs["GC"]["foreign"])

    def test_the_same_task_on_a_datastore_in_dry_run_or_off_stays_filled(self) -> None:
        start = NOW - timedelta(hours=3)
        for mode in ("dry_run", "off"):
            view = self.view(
                [real("verify", start, start + timedelta(hours=1), lane=self.B)],
                ds_modes={(HOST, "store-a"): "active", (HOST, "store-b"): mode},
            )
            (bar,) = row_bars(view, self.B, False)
            self.assertNotIn("is-foreign", bar["cls"], mode)
            self.assertNotIn("Backup Sentinel", bar["tip"], mode)
            self.assertFalse(view["legend_foreign"], mode)
            self.assertTrue(view["legend_real"], mode)  # a lane that is not conducted: "filled: scheduled jobs"
            self.assertFalse(view["jobs"][0]["foreign"], mode)

    def test_no_foreign_legend_without_a_foreign_bar_and_no_filled_legend_when_everything_is_conducted(self) -> None:
        start = NOW - timedelta(hours=3)
        view = self.view([own("verify", start, start + timedelta(hours=1))], ds_modes={(HOST, "store-a"): "active",
                         (HOST, "store-b"): "active"})  # fmt: skip
        self.assertFalse(view["legend_foreign"])
        self.assertFalse(view["legend_real"])

    def test_a_backup_is_foreign_only_on_an_active_cluster_and_for_its_own_guests(self) -> None:
        start = NOW - timedelta(hours=3)
        mine = real("backup", start, start + timedelta(minutes=20)) | {"cluster_guest": True}
        other = real("backup", start, start + timedelta(minutes=20), group="vm/900", guest=None)
        view = self.view([mine, other], cluster_mode="active")
        bars = {b["foreign"]: b for b in row_bars(view, DS, False)}
        self.assertEqual(sorted(bars), [False, True])
        self.assertIn("Not started by Backup Sentinel", bars[True]["tip"])
        self.assertTrue(view["legend_real"])  # the other cluster's backup stays filled
        off = self.view([mine], cluster_mode="off")
        self.assertFalse(any(b["foreign"] for b in row_bars(off, DS, False)))  # PVE's jobs run the backups

    def test_a_sync_is_foreign_only_into_a_datastore_whose_routes_are_all_active(self) -> None:
        start = NOW - timedelta(hours=3)
        sync = real("sync", start, start + timedelta(minutes=20), group="", guest=None)
        (bar,) = row_bars(self.view([sync], sync_active={(HOST, "store-a")}), DS, False)
        self.assertIn("is-foreign", bar["cls"])
        (bar,) = row_bars(self.view([sync]), DS, False)
        self.assertNotIn("is-foreign", bar["cls"])

    def test_a_failed_foreign_task_is_red_and_dashed(self) -> None:
        start = NOW - timedelta(hours=3)
        (bar,) = row_bars(self.view([real("gc", start, start + timedelta(hours=1), ok=False)]), DS, False)
        self.assertIn("is-failed", bar["cls"])
        self.assertIn("is-foreign", bar["cls"])
        self.assertIn("failed", bar["tip"])

    def test_aggregated_foreign_prunes_keep_the_count_and_the_exception(self) -> None:
        night = NOW - timedelta(hours=8)
        prunes = [real("prune", night + timedelta(seconds=i * 30), night + timedelta(seconds=i * 30),
                       group=f"vm/{100 + i}", guest=None) for i in range(5)]  # fmt: skip
        (tick,) = row_bars(self.view(prunes), DS, False)
        self.assertEqual(tick["mark"], "×5")
        self.assertIn("is-foreign", tick["cls"])
        self.assertTrue(tick["tip"].startswith("Not started by Backup Sentinel\n5 prunes"), tick["tip"])
        self.assertTrue(self.view(prunes)["legend_agg"])

    def test_an_own_task_on_a_lane_sentinel_no_longer_conducts_says_whose_it_is(self) -> None:
        start = NOW - timedelta(hours=3)
        view = tv.build(
            data(real=[own("verify", start, start + timedelta(hours=1))]) | {"own_recent": True},
            info(ds_modes={(HOST, "store-a"): "off"}, cluster_mode="off"),
            NAMES,
            BERLIN,
        )
        (bar,) = row_bars(view, DS, False)
        self.assertIn(
            "Started by Backup Sentinel", bar["tip"]
        )  # the exception there: Backup Sentinel's own after a switch back
        self.assertNotIn("is-foreign", bar["cls"])

    def test_the_muted_legend_follows_a_muted_bar(self) -> None:
        start = NOW - timedelta(hours=3)
        muted = own("verify", start, start + timedelta(hours=1), ok=None, detail="aborted on stop")
        self.assertTrue(self.view([muted])["legend_muted"])
        self.assertFalse(self.view([own("verify", start, start + timedelta(hours=1))])["legend_muted"])

    def test_the_chip_dry_run_marks_the_exception_only(self) -> None:
        mixed = self.view(ds_modes={(HOST, "store-a"): "active", (HOST, "store-b"): "dry_run"})
        chips = {lane["id"]: lane["ds_dry"] for lane in mixed["lanes"]}
        self.assertEqual(chips, {DS: False, self.B: True})
        # a box that is all dry run says so in its title; no lane repeats it
        dry = build(data(lanes=self.TWO), ds_modes={(HOST, "store-a"): "dry_run", (HOST, "store-b"): "dry_run"})
        self.assertFalse(any(lane["ds_dry"] for lane in dry["lanes"]))

    def test_the_texts_of_the_norm(self) -> None:
        set_language("de")
        de = json.loads((ROOT / "app/i18n/de.json").read_text())
        self.assertEqual(de["conductor.rt_legend_agg"], "×n: n gleiche Läufe innerhalb einer Stunde")
        self.assertEqual(de["conductor.rt_legend_muted"], "blass: abgebrochen oder Ausgang unbekannt")
        self.assertEqual(de["conductor.rt_legend_foreign"], "schraffiert: nicht von Backup Sentinel gestartet")
        self.assertEqual(de["conductor.rt_foreign_tip"], "Nicht von Backup Sentinel gestartet")
        for key in ("conductor.rt_legend_own", "conductor.rt_ds_active", "conductor.rt_note_cluster_active_ds_active"):
            self.assertNotIn(key, de)
        self.assertNotIn("Trockenlauf", json.dumps(de, ensure_ascii=False))


class NightSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")
        self.addCleanup(set_language, "de")  # (the default: other modules' tests expect it)

    def test_the_nights_counts_per_guest(self) -> None:
        at = NOW - timedelta(hours=2)
        rows = [
            own_backup_row(1, 100, at, at + timedelta(minutes=5), True),
            own_backup_row(2, 101, at, at + timedelta(minutes=5), False, "job errors"),
            own_backup_row(3, 101, at + timedelta(hours=1), at + timedelta(hours=1, minutes=3), True),  # retry OK
            own_backup_row(4, 102, at, at + timedelta(minutes=5), False, "job errors"),
            own_backup_row(5, 103, at, None),
            own_backup_row(6, 104, at, at + timedelta(minutes=1), False, "node_busy: can't acquire lock"),
            own_backup_row(7, 109, at, at + timedelta(minutes=5), True),  # not counted as due: due all the same
        ]
        counts = tv.night_counts([100, 101, 102, 103, 104, 105], rows)
        self.assertEqual(counts, {"due": 7, "done": 3, "running": 1, "open": 2, "failed": 1})
        self.assertEqual(tv.night_text(counts), "Night: 3 of 7 due guests backed up, 1 running, 2 open, 1 failed.")
        set_language("de")
        self.assertEqual(tv.night_text(counts), "Nacht: 3 von 7 fälligen Gästen gesichert, 1 läuft, 2 offen,"
                         " 1 fehlgeschlagen.")  # fmt: skip

    def test_an_ended_verify_keeps_its_volumes_in_the_tooltip(self) -> None:
        start = NOW - timedelta(hours=3)
        result = {
            "snapshot_time": int((NOW - timedelta(days=1)).timestamp()),
            "sizes": {"drive-scsi0.img.fidx": 4 * 1024**3},
            "volumes": [{"name": "drive-scsi0.img.fidx", "bytes": 2 * 1024**3, "read_bytes": 1024**3,
                         "seconds": 100.0, "rate": 20.48 * 1024**2, "read_rate": 10.24 * 1024**2, "errors": 0}],
        }  # fmt: skip
        ended = real("verify", start, start + timedelta(hours=1)) | {"verify_result": result}
        running = real("verify", start, None) | {"verify_result": result}
        plain = real("verify", start, start + timedelta(hours=1))
        tips = [bar["tip"] for bar in row_bars(build(data(real=[ended, running, plain])), DS, False)]
        self.assertIn("scsi0: ⟦100 ok⟧ 4 GiB · 2 GiB · 2 min · 20 MiB/s", tips[0].splitlines())
        self.assertIn("Errors: none", tips[0])
        self.assertNotIn("scsi0", tips[1])  # a running one says what its log says now
        self.assertNotIn("scsi0", tips[2])  # nothing kept: nothing claimed

    def test_the_night_line_says_when_and_names_no_state_without_a_guest(self) -> None:
        set_language("de")
        tz = ZoneInfo("Europe/Berlin")
        start = datetime(2026, 12, 22, 17, 30, tzinfo=UTC)  # 18:30 local
        last = datetime(2026, 12, 22, 18, 51, tzinfo=UTC)
        night_end = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)
        rows = [
            own_backup_row(1, 100, start, last, True),
            own_backup_row(2, 101, start, start + timedelta(minutes=9), True),
        ]
        done = {"due": 24, "done": 24, "running": 0, "open": 0, "failed": 0}
        span = tv.night_span(start, night_end, done, rows, last + timedelta(hours=7))
        self.assertEqual(span, (start, last))  # all backed up: until the last backup ended, at any later hour
        self.assertEqual(
            tv.night_text(done, span, tz), "Nacht 22.12. 18:30 – 19:51: 24 von 24 fälligen Gästen gesichert."
        )
        going = {"due": 24, "done": 20, "running": 2, "open": 2, "failed": 0}
        span = tv.night_span(start, night_end, going, rows, last)
        self.assertEqual(
            tv.night_text(going, span, tz),
            "Nacht seit 22.12. 18:30: 20 von 24 fälligen Gästen gesichert, 2 laufen, 2 offen.",
        )
        left = {"due": 24, "done": 22, "running": 0, "open": 2, "failed": 0}  # the night is over, two never ran
        span = tv.night_span(start, night_end, left, rows, night_end + timedelta(hours=1))
        self.assertEqual(
            tv.night_text(left, span, tz),
            "Nacht 22.12. 18:30 – 23.12. 07:00: 22 von 24 fälligen Gästen gesichert, 2 offen.",
        )

    def test_the_summary_line_is_shown_for_an_active_cluster_only(self) -> None:
        night = {"due": 2, "done": 1, "running": 1, "open": 0, "failed": 0}
        active = build(data(), cluster_mode="active", ds_modes={(HOST, "store-a"): "active"}, night=night)
        self.assertEqual(active["night"], "Night: 1 of 2 due guests backed up, 1 running.")
        dry = build(data(), cluster_mode="dry_run", night=night)
        self.assertEqual(dry["night"], "")


class OneTableTests(unittest.TestCase):
    """The one table (operator decision 2026-12-04): decisions and real tasks together, an abort in the hover."""

    def setUp(self) -> None:
        set_language("en")
        self.addCleanup(set_language, "de")

    def row(self, **kw: object) -> dict:
        base = {"id": 1, "kind": "sync", "mode": "active", "outcome": "ok", "decided_at": NOW, "when": "x",
                "what": "Sync", "guest": "g", "group": "vm/1", "where": ["a | b"], "reason": "", "note": "",
                "state": "carried out: done", "log": None, "task_id": 7, "detail": ""}  # fmt: skip
        return {**base, **kw}

    def job(self, **kw: object) -> dict:
        base = {"task_id": 7, "outcome": "ok", "at": NOW, "when": "x", "kind": "sync", "what": "Sync", "guest": "g",
                "group": "vm/1", "where": ["a", "b"], "foreign": False, "result": "ok", "log": None, "detail": ""}  # fmt: skip
        return {**base, **kw}

    def test_the_time_cell_is_from_to(self) -> None:
        tz = ZoneInfo("Europe/Berlin")
        start = datetime(2026, 12, 4, 6, 1, tzinfo=UTC)
        self.assertEqual(tv._span(start, start + timedelta(hours=8, minutes=19), tz), "04.12. 07:01 – 15:20")
        self.assertEqual(tv._span(start, start + timedelta(hours=20), tz), "04.12. 07:01 – 05.12. 03:01")
        self.assertEqual(tv._span(start, None, tz), "04.12. 07:01")  # still running: its start
        self.assertEqual(tv._span(start, start + timedelta(seconds=20), tz), "04.12. 07:01")  # within the minute

    def test_a_task_with_a_decision_stands_once_and_a_done_row_says_nothing(self) -> None:
        rows, more = tv._rows([self.row()], [self.job(), self.job(task_id=None, foreign=True)])
        self.assertEqual([r["mode"] for r in rows], ["active", "real"])
        self.assertEqual((rows[0]["key"], rows[0]["text"], rows[0]["tip"]), ("ok", "", ""))
        self.assertEqual(rows[1]["where"], ["a | b"])
        self.assertEqual(more, 0)

    def test_an_abort_has_no_row_the_aborted_task_says_it_in_its_hover(self) -> None:
        aborted = self.row(outcome="aborted", detail="aborted: window_end: sync aborted")
        rows, _ = tv._rows([aborted, self.row(id=2, kind="abort", task_id=None)], [])
        (row,) = rows
        self.assertEqual((row["kind"], row["key"], row["text"]), ("sync", "aborted", ""))
        self.assertEqual(row["tip"], "Sync · g vm/1 ‖  ‖ \nPlace: a | b\nAbort sent\nEnd of the sync window")
        (manual,) = tv._rows([self.row(outcome="aborted", detail="abort requested - aborting task")], [])[0]
        self.assertEqual(manual["tip"], "Sync · g vm/1 ‖  ‖ \nPlace: a | b\naborted")

    def test_a_held_row_says_why_and_is_never_cut(self) -> None:
        held = self.row(id=0, outcome="held", reason="The window is closed.", state="not started", task_id=None,
                        decided_at=NOW - timedelta(days=1))  # fmt: skip
        many = [self.row(id=i, task_id=None) for i in range(1, tv.MAX_ROWS + 5)]
        rows, more = tv._rows([held, *many], [])
        self.assertEqual(len(rows), tv.MAX_ROWS)
        self.assertEqual(more, 5)
        self.assertEqual(
            (rows[-1]["key"], rows[-1]["text"], rows[-1]["tip"]),
            ("held", "The window is closed.", "Sync · g vm/1 ‖  ‖ \nPlace: a | b\nnot started\nThe window is closed."),
        )


def test_a_bar_without_a_fill_answers_the_pointer_on_its_whole_area() -> None:
    css = (ROOT / "static" / "style.css").read_text()
    assert ".rt-lane .rt-bar,\n.rt-lane .rt-guess { pointer-events: all; }" in css


def test_a_tick_has_a_wider_unseen_line_that_catches_the_pointer() -> None:
    css = (ROOT / "static" / "style.css").read_text()
    assert ".rt-tick-hit { stroke: transparent; stroke-width: 16; pointer-events: stroke; }" in css
    page = (ROOT / "templates" / "_conductor_run.html").read_text()
    hit, bars = page.index('class="rt-tick-hit"'), page.index('<rect class="{{ bar.cls }}"')
    assert hit < bars  # drawn first: a bar beside the tick stays on top
    assert 'class="rt-tick-hit" aria-hidden="true"' in page and 'data-tooltip="{{ bar.tip }}"/>' in page[hit:bars]


def test_the_count_beside_an_aggregate_tick_shows_the_ticks_tooltip() -> None:
    page = (ROOT / "templates" / "_conductor_run.html").read_text()
    mark = page[page.index('<text class="rt-mark"') :].split("</text>")[0]
    assert 'data-tooltip="{{ bar.tip }}"' in mark
    css = (ROOT / "static" / "style.css").read_text()
    rule = css[css.index(".rt-mark {") :].split("}")[0]
    assert "pointer-events: all;" in rule and "pointer-events: none" not in rule
