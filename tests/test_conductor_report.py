"""Conductor activity for the reports (stage 5, pure): counts per datastore and kind, superseded attempts,
held moments, events without detail. Neutral names only."""

import unittest
from datetime import UTC, date, datetime, timedelta

from app.services import conductor_report as cr

T0 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
HOST = "pbs-a.example.com"
CTX = {
    "names": {HOST: "pbs-a"},
    "slugs_by_store": {(HOST, "store-a"): ["pve-berlin"], (HOST, "store-b"): ["pve-hamburg"]},
    "cluster_slugs": {"Berlin": "pve-berlin"},
    "tz": "Europe/Berlin",
}


def t(kind, *, ok=True, at=0, store="store-a", grp="vm/100", detail="", ended=True, snap=None):
    start = T0 + timedelta(hours=at)
    return {
        "pbs_host": HOST,
        "store": store,
        "ns": "",
        "grp": grp,
        "kind": kind,
        "started_at": start,
        "ended_at": start + timedelta(minutes=5) if ended else None,
        "ok": ok,
        "detail": detail,
        "snapshot_time": snap,
    }


def day(kind, reason, n=1, store="store-a"):
    return {"day": date(2026, 11, 10), "pbs_host": HOST, "store": store, "kind": kind, "reason": reason, "n": n}


def audit(key, target, details, at=0):
    return {"key": key, "target": target, "details": details, "created_at": T0 + timedelta(hours=at)}


def summarize(tasks=(), days=(), events=()):
    return cr.summarize(list(tasks), list(days), list(events), **CTX)


def rows_of(result, i=0):
    return result["datastores"][i]["rows"]


class Counting(unittest.TestCase):
    def test_counts_per_datastore_and_kind_in_kind_order(self):
        result = summarize(
            [t("gc"), t("prune", grp="vm/1"), t("prune", grp="vm/2"), t("prune", grp="vm/3"), t("verify", ok=False)]
        )
        self.assertEqual([r["kind"] for r in rows_of(result)], ["verify", "gc", "prune"])
        prune = rows_of(result)[2]
        self.assertEqual((prune["ok"], prune["failed"], prune["pct"]), (3, 0, 100))
        verify = rows_of(result)[0]
        self.assertEqual((verify["ok"], verify["failed"], verify["pct"]), (0, 1, 0))
        self.assertEqual(result["datastores"][0]["label"], "pbs-a · store-a")
        self.assertEqual(result["datastores"][0]["slugs"], ["pve-berlin"])

    def test_a_failure_followed_by_success_is_not_counted(self):
        rows = summarize([t("verify", ok=False, at=1), t("verify", ok=True, at=2)])["datastores"][0]["rows"]
        self.assertEqual(
            rows, [{"kind": "verify", "ok": 1, "failed": 0, "aborted": 0, "unknown": 0, "held": 0, "pct": 100}]
        )

    def test_a_success_before_a_failure_does_not_hide_it(self):
        rows = rows_of(summarize([t("verify", ok=True, at=1), t("verify", ok=False, at=2)]))
        self.assertEqual((rows[0]["ok"], rows[0]["failed"]), (1, 1))

    def test_another_snapshot_is_not_a_retry(self):
        snaps = (T0 - timedelta(days=1), T0 - timedelta(days=2))
        rows = rows_of(
            summarize([t("protect", ok=False, at=1, snap=snaps[0]), t("protect", ok=True, at=2, snap=snaps[1])])
        )
        self.assertEqual((rows[0]["ok"], rows[0]["failed"]), (1, 1))

    def test_a_failed_gc_is_superseded_only_by_a_success_within_a_day(self):
        late = rows_of(summarize([t("gc", ok=False, at=0), t("gc", ok=True, at=30)]))[0]
        self.assertEqual((late["ok"], late["failed"]), (1, 1))
        soon = rows_of(summarize([t("gc", ok=False, at=0), t("gc", ok=True, at=5)]))[0]
        self.assertEqual((soon["ok"], soon["failed"]), (1, 0))
        backup = rows_of(summarize([t("backup", ok=False, at=0), t("backup", ok=True, at=25)]))[0]
        self.assertEqual((backup["ok"], backup["failed"]), (1, 1))

    def test_a_snapshot_kind_is_superseded_by_a_later_success_of_the_same_snapshot_only(self):
        snap = T0 - timedelta(days=1)
        rows = rows_of(summarize([t("protect", ok=False, at=0, snap=snap), t("protect", ok=True, at=40, snap=snap)]))
        self.assertEqual((rows[0]["ok"], rows[0]["failed"]), (1, 0))

    def test_failures_to_start_are_failures_not_holds(self):
        days = [day("start_gc", "recheck_failed"), day("start_verify", "no_connection"), day("prune", "permission_hold"),
                day("start_gc", "gc_running", 2), day("restore_test", "restore_wait_gate_error"),
                day("restore_test", "restore_wait_gc")]  # fmt: skip
        rows = {r["kind"]: r for r in rows_of(summarize([], days))}
        self.assertEqual((rows["gc"]["failed"], rows["gc"]["held"]), (1, 2))
        self.assertEqual((rows["verify"]["failed"], rows["verify"]["held"]), (1, 0))
        self.assertEqual((rows["prune"]["failed"], rows["prune"]["held"]), (1, 0))
        self.assertEqual((rows["restore_test"]["failed"], rows["restore_test"]["held"]), (1, 1))
        for reason in ("recheck_failed", "no_connection", "permission_hold", "restore_wait_gate_error"):
            self.assertNotIn(reason, cr.held_reasons())

    def test_rollup_and_section_use_the_same_time_zone(self):
        from unittest import mock

        from app import db_conductor_report

        now = T0 + timedelta(days=3)
        with (
            mock.patch.object(db_conductor_report, "rollup_decision_days") as rollup,
            mock.patch.object(db_conductor_report, "own_tasks_between", return_value=[]),
            mock.patch.object(db_conductor_report, "decision_days_between", return_value=[]),
            mock.patch.object(db_conductor_report, "conductor_audit_between", return_value=[]),
        ):
            cr.section(T0, now, now=now, tz="America/New_York")
        self.assertEqual(rollup.call_args.args[1], "America/New_York")

    def test_aborted_and_unknown_are_told_apart(self):
        rows = rows_of(
            summarize([t("verify", ok=None, detail="aborted on stop"), t("gc", ok=None, detail="outcome unknown")])
        )
        verify, gc = rows
        self.assertEqual((verify["aborted"], verify["unknown"]), (1, 0))
        self.assertEqual((gc["aborted"], gc["unknown"]), (0, 1))

    def test_a_running_task_is_not_counted(self):
        self.assertIsNone(summarize([t("gc", ok=None, ended=False)]))

    def test_percent_is_whole_and_truncated(self):
        rows = rows_of(summarize([t("prune", grp="vm/1"), t("prune", grp="vm/2"), t("prune", grp="vm/3", ok=False)]))
        self.assertEqual(rows[0]["pct"], 66)

    def test_held_counts_come_from_the_day_rollup(self):
        rows = rows_of(summarize([], [day("start_gc", "gc_running"), day("start_gc", ""), day("abort", "abort_sent")]))
        self.assertEqual(
            rows, [{"kind": "gc", "ok": 0, "failed": 0, "aborted": 0, "unknown": 0, "held": 1, "pct": None}]
        )

    def test_restore_test_row_counts_releases_and_holds(self):
        days = [
            day("restore_test", "restore_start", 2),
            day("restore_test", "restore_wait_gc", 1),
            day("restore_test_manual", "restore_wait_gc", 5),
        ]
        (row,) = rows_of(summarize([], days))
        self.assertEqual(
            row,
            {"kind": "restore_test", "ok": 2, "failed": 0, "aborted": None, "unknown": None, "held": 1, "pct": None},
        )

    def test_unknown_kinds_appear_after_the_known_ones(self):
        rows = rows_of(summarize([t("zz_new"), t("gc"), t("backup")]))
        self.assertEqual([r["kind"] for r in rows], ["backup", "gc", "zz_new"])

    def test_datastores_sorted_by_label(self):
        result = summarize([t("gc", store="store-b"), t("gc", store="store-a")])
        self.assertEqual([d["store"] for d in result["datastores"]], ["store-a", "store-b"])

    def test_nothing_at_all_is_none(self):
        self.assertIsNone(summarize())
        self.assertIsNone(summarize([], [day("start_gc", "")]))  # an ordinary start is no hold


class Events(unittest.TestCase):
    def test_every_event_is_listed_with_its_date_only(self):
        rows = [
            audit("conductor.switch", "global", "running -> pause until 2026-11-10T12:00+00:00", at=i)
            for i in range(25)
        ]
        result = summarize(events=rows)
        self.assertEqual(len(result["events"]), 25)
        first = result["events"][0]
        self.assertIsInstance(first["date"], date)
        self.assertNotIsInstance(first["date"], datetime)
        self.assertEqual(
            (first["event"], first["target"], first["change"], first["slugs"]),
            ("switch", "global", "running → pause", None),
        )

    def test_events_of_each_key(self):
        rows = [
            audit("conductor.activate", f"{HOST}/store-a", "mode dry_run -> active; disabled: gc schedule"),
            audit("conductor.hand_back", f"{HOST}/store-a", "mode active -> dry_run; restored: x", at=1),
            audit("conductor.datastore", f"{HOST}/store-b", "mode=active, slow=False, namespaces=2", at=2),
            audit("conductor.datastore", f"{HOST}/store-b", "slow=True, namespaces=2", at=3),  # no mode: no event
            audit("conductor.cluster", "pve-berlin", "mode=dry_run, start_time=18:30", at=4),
            audit(
                "conductor.pve_retention_off", "Berlin · storage pbs-a", "prune-backups keep-last=3 -> keep-all=1", at=5
            ),
            audit(
                "conductor.pve_retention_off", "Berlin · storage pbs-a", "prune-backups NOT changed: PVE refused", at=6
            ),
            audit(
                "conductor.pve_retention_restore",
                "Berlin · storage pbs-a",
                "prune-backups keep-all=1 -> keep-last=3",
                at=7,
            ),
            audit("conductor.cluster_takeover", "pve-berlin", "whatever", at=8),
            audit("conductor.retention", "pve-berlin", "namespaces=1", at=9),  # not reported
            audit("conductor.switch", HOST, "running -> maintenance", at=10),
        ]
        events = summarize(events=rows)["events"]
        self.assertEqual(
            [(e["event"], e["target"], e["change"], e["slugs"]) for e in events],
            [
                ("activate", "pbs-a/store-a", "dry_run → active", ["pve-berlin"]),
                ("hand_back", "pbs-a/store-a", "active → dry_run", ["pve-berlin"]),
                ("datastore_mode", "pbs-a/store-b", "active", ["pve-hamburg"]),
                ("cluster_mode", "pve-berlin", "dry_run", ["pve-berlin"]),
                ("pve_off", "Berlin · storage pbs-a", "", ["pve-berlin"]),
                ("pve_restore", "Berlin · storage pbs-a", "", ["pve-berlin"]),
                ("other_takeover", "pve-berlin", "", None),
                ("switch", "pbs-a", "running → maintenance", None),
            ],
        )

    def test_no_failure_detail_reaches_the_report(self):
        rows = [
            audit(
                "conductor.pve_retention_off",
                "Berlin · storage pbs-a",
                "prune-backups NOT changed: PVE refused (HTTP 500 boom)",
            ),
            audit("conductor.activate", f"{HOST}/store-a", "mode dry_run -> active; NOT restored: refused (HTTP 500)"),
        ]
        result = summarize([t("verify", ok=False, detail="verify failed: chunk refused")], events=rows)
        text = repr(result)
        for word in ("refused", "HTTP", "boom", "chunk"):
            self.assertNotIn(word, text)

    def test_for_cluster_keeps_its_datastores_and_global_events(self):
        rows = [
            audit("conductor.switch", "global", "running -> stop"),
            audit("conductor.activate", f"{HOST}/store-b", "mode dry_run -> active", at=1),
        ]
        result = summarize([t("gc", store="store-a"), t("gc", store="store-b")], events=rows)
        berlin = cr.for_cluster(result, "pve-berlin")
        self.assertEqual([d["store"] for d in berlin["datastores"]], ["store-a"])
        self.assertEqual([e["event"] for e in berlin["events"]], ["switch"])
        hamburg = cr.for_cluster(result, "pve-hamburg")
        self.assertEqual([e["event"] for e in hamburg["events"]], ["switch", "activate"])
        self.assertIsNone(cr.for_cluster(summarize([t("gc", store="store-b")]), "pve-berlin"))
        self.assertIsNone(cr.for_cluster(None, "pve-berlin"))


class Outcome(unittest.TestCase):
    def test_outcome(self):
        self.assertEqual(cr.outcome(t("gc")), "ok")
        self.assertEqual(cr.outcome(t("gc", ok=False)), "failed")
        self.assertEqual(cr.outcome(t("gc", ok=None, detail="aborted: window_end")), "aborted")
        self.assertEqual(cr.outcome(t("gc", ok=None)), "unknown")
        self.assertEqual(cr.outcome(t("gc", ended=False, ok=None)), "running")


class StageThree(unittest.TestCase):
    """Backup Sentinel's own backups (stage 3) and the cluster's takeover events."""

    def backup(self, **kw):
        return t("backup", **kw)

    def events(self, *rows):
        return summarize(events=list(rows))["events"]

    def test_own_backups_are_counted_and_a_failure_is_superseded_only_within_24h(self):
        result = summarize([self.backup(ok=False, at=0), self.backup(at=2)])
        self.assertEqual(rows_of(result)[0], {"kind": "backup", "ok": 1, "failed": 0, "aborted": 0, "unknown": 0,
                                              "held": 0, "pct": 100})  # fmt: skip
        result = summarize([self.backup(ok=False, at=0), self.backup(at=30)])
        self.assertEqual(
            (rows_of(result)[0]["ok"], rows_of(result)[0]["failed"], rows_of(result)[0]["pct"]), (1, 1, 50)
        )
        result = summarize([self.backup(ok=False, at=0), self.backup(at=2, grp="vm/101")])
        self.assertEqual(rows_of(result)[0]["failed"], 1)  # another guest's success does not cancel it

    def test_backups_come_first_in_the_kind_order(self):
        result = summarize([t("gc"), self.backup(), t("verify")])
        self.assertEqual([r["kind"] for r in rows_of(result)], ["backup", "verify", "gc"])

    def test_backup_waits_count_as_held_and_starts_that_cannot_happen_do_not(self):
        days = [
            day("start_backup", "node_busy"),
            day("start_backup", "slot_full", n=2),
            day("start_backup", "own_open"),
            day("start_backup", "outside_night"),
            day("start_backup", "guest_locked"),
            day("start_backup", "guest_gone", n=5),
            day("start_backup", "due_daily", n=9),
        ]
        row = rows_of(summarize(days=days))[0]
        self.assertEqual((row["kind"], row["held"], row["ok"], row["failed"]), ("backup", 6, 0, 0))

    def test_cluster_activation_lists_the_switch_the_pve_jobs_off_and_the_emergency_jobs(self):
        events = self.events(
            audit(
                "conductor.cluster_activate",
                "pve-berlin",
                "mode dry_run -> active; disabled: backup-aa, backup-bb; emergency created: sentinel-em-1;"
                " confirmed dropped pairs: -",
            )
        )
        self.assertEqual(
            [(e["event"], e["target"], e["change"], e["slugs"]) for e in events],
            [
                ("cluster_activate", "pve-berlin", "dry_run → active", ["pve-berlin"]),
                ("pve_jobs_off", "pve-berlin", "backup-aa, backup-bb", ["pve-berlin"]),
                ("emergency_backup_created", "pve-berlin", "sentinel-em-1", ["pve-berlin"]),
            ],
        )

    def test_a_refused_activation_is_no_event_and_its_text_never_reaches_the_report(self):
        result = summarize(
            events=[
                audit("conductor.cluster_activate", "pve-berlin", "refused at backup-aa: HTTP 500 boom; undone: []"),
                audit("conductor.cluster_activate_refused", "pve-berlin", "readiness: rights missing"),
            ]
        )
        self.assertIsNone(result)

    def test_hand_back_lists_the_switch_the_jobs_on_again_and_the_emergency_jobs_removed(self):
        events = self.events(
            audit(
                "conductor.cluster_hand_back",
                "pve-berlin",
                "mode active -> dry_run; restored: backup-aa, backup-bb (already on); skipped: backup-cc: changed"
                " (schedule); emergency removed: sentinel-em-1",
            )
        )
        self.assertEqual(
            [(e["event"], e["change"]) for e in events],
            [
                ("cluster_hand_back", "active → dry_run"),
                ("pve_jobs_on", "backup-aa, backup-bb"),
                ("emergency_backup_removed", "sentinel-em-1"),
            ],
        )
        self.assertNotIn("schedule", repr(events))
        self.assertNotIn("backup-cc", repr(events))
        # nothing restored or removed: only the switch
        events = self.events(audit("conductor.cluster_hand_back", "pve-berlin", "mode active -> dry_run; jobs"
                                   " unreadable: HTTP 500"))  # fmt: skip
        self.assertEqual([(e["event"], e["change"]) for e in events], [("cluster_hand_back", "active → dry_run")])
        self.assertNotIn("HTTP", repr(events))

    def test_a_job_left_alone_and_switched_on_later_is_an_event_a_dismissal_is_not(self):
        events = self.events(
            audit("conductor.cluster_hand_back_item", "pve-berlin", "backup-cc: enable"),
            audit("conductor.cluster_hand_back_item", "pve-berlin", "backup-dd: dismiss", at=1),
        )
        self.assertEqual([(e["event"], e["change"]) for e in events], [("pve_jobs_on", "backup-cc")])

    def test_pause_and_stop_per_cluster_are_events_of_that_cluster(self):
        result = summarize(
            events=[
                audit("conductor.cluster_switch", "pve-berlin", "running -> pause until 2026-11-10T12:00:00+00:00"),
                audit("conductor.cluster_switch", "pve-berlin", "pause -> stop", at=1),
                audit("conductor.cluster_switch", "pve-berlin", "stop -> running", at=2),
            ]
        )
        self.assertEqual(
            [(e["event"], e["change"], e["slugs"]) for e in result["events"]],
            [
                ("cluster_switch", "running → pause", ["pve-berlin"]),
                ("cluster_switch", "pause → stop", ["pve-berlin"]),
                ("cluster_switch", "stop → running", ["pve-berlin"]),
            ],
        )
        self.assertNotIn("2026-11-10T12", repr(result))
        self.assertIsNone(cr.for_cluster(result, "pve-hamburg"))
        self.assertEqual(len(cr.for_cluster(result, "pve-berlin")["events"]), 3)

    def test_every_event_has_a_label_in_both_languages(self):
        import json
        from pathlib import Path

        root = Path(__file__).resolve().parents[1] / "app" / "i18n"
        for lang in ("de", "en"):
            words = json.loads((root / f"{lang}.json").read_text(encoding="utf-8"))
            for event in cr.EVENTS:
                self.assertIn(f"nis2.conductor_event_{event}", words, (lang, event))


class StageFour(unittest.TestCase):
    """Backup Sentinel's own pulls (stage 4) and the route's takeover events."""

    ROUTE = f"{HOST}/store-a -> {HOST}/store-b/offsite"

    def events(self, *rows):
        result = summarize(events=list(rows))
        return result["events"] if result else []

    def test_own_pulls_are_counted_and_a_failure_is_superseded_only_within_24h(self):
        rows = rows_of(summarize([t("sync", ok=False, at=0, store="store-b"), t("sync", at=1, store="store-b")]))
        self.assertEqual((rows[0]["kind"], rows[0]["ok"], rows[0]["failed"], rows[0]["pct"]), ("sync", 1, 0, 100))
        rows = rows_of(summarize([t("sync", ok=False, at=0, store="store-b"), t("sync", at=30, store="store-b")]))
        self.assertEqual((rows[0]["ok"], rows[0]["failed"]), (1, 1))

    def test_pull_waits_count_as_held_failures_as_failed_and_pulled_this_cycle_not_at_all(self):
        days = [
            day("start_sync", "offsite_no_free_slot", store="store-b"),
            day("start_sync", "offsite_end_busy", n=2, store="store-b"),
            day("start_sync", "offsite_namespace_pull_running", store="store-b"),
            day("start_sync", "offsite_route_not_active", store="store-b"),
            day("start_sync", "offsite_backed_off", store="store-b"),
            day("start_sync", "offsite_cluster_stop", store="store-b"),
            day("start_sync", "offsite_owner_unreadable", store="store-b"),
            day("start_sync", "offsite_slot_scheduled", store="store-b"),
            day("start_sync", "offsite_pulled_this_cycle", n=9, store="store-b"),
        ]
        row = rows_of(summarize(days=days))[0]
        self.assertEqual((row["kind"], row["held"], row["failed"], row["ok"]), ("sync", 7, 2, 0))

    def test_route_takeover_lists_the_switch_the_sync_jobs_and_the_emergency_job(self):
        events = self.events(
            audit("conductor.route_activate", self.ROUTE, "mode dry_run -> active; disabled: s-1, s-2")
        )
        self.assertEqual(
            [(e["event"], e["target"], e["change"]) for e in events],
            [
                ("route_activate", "pbs-a/store-a → pbs-a/store-b/offsite", "dry_run → active"),
                ("emergency_sync_created", "pbs-a/store-a → pbs-a/store-b/offsite", ""),
                ("sync_jobs_off", "pbs-a/store-a → pbs-a/store-b/offsite", "s-1, s-2"),
            ],
        )
        self.assertEqual(events[0]["slugs"], ["pve-berlin", "pve-hamburg"])  # both ends' clusters
        pending = self.events(audit("conductor.route_activate", self.ROUTE, "mode dry_run -> active; disabled: -;"
                                    " emergency sync job left to the next push"))  # fmt: skip
        self.assertEqual([e["event"] for e in pending], ["route_activate"])

    def test_a_takeover_stopped_half_way_is_no_takeover_but_its_changed_jobs_are_listed(self):
        events = self.events(
            audit(
                "conductor.route_activate",
                self.ROUTE,
                "mode dry_run -> dry_run (stopped: HTTP 403 boom); disabled: s-1",
            )
        )
        self.assertEqual([(e["event"], e["change"]) for e in events], [("sync_jobs_off", "s-1")])
        self.assertNotIn("boom", repr(events))
        self.assertNotIn("403", repr(events))

    def test_route_hand_back_lists_the_switch_the_jobs_and_the_emergency_job_removed(self):
        events = self.events(
            audit(
                "conductor.route_hand_back",
                self.ROUTE,
                "mode active -> dry_run; restored: s-1, s-2; left as they are: s-3; not done: s-4: HTTP 500",
            )
        )
        self.assertEqual(
            [(e["event"], e["change"]) for e in events],
            [("route_hand_back", "active → dry_run"), ("sync_jobs_on", "s-1, s-2"), ("emergency_sync_removed", "")],
        )
        self.assertNotIn("HTTP", repr(events))
        kept = self.events(audit("conductor.route_hand_back", self.ROUTE, "mode active -> dry_run; restored: -; left"
                                 " as they are: -; emergency sync job kept"))  # fmt: skip
        self.assertEqual([e["event"] for e in kept], ["route_hand_back"])

    def test_route_mode_is_an_event_of_every_cluster(self):
        (event,) = self.events(audit("conductor.route_mode", "route 3", "off -> dry_run"))
        self.assertEqual((event["event"], event["target"], event["change"], event["slugs"]),
                         ("route_mode", "route 3", "off → dry_run", None))  # fmt: skip
        self.assertEqual(self.events(audit("conductor.route", "3", "windows=2, cycle_start=inherit, rate_in=")), [])
