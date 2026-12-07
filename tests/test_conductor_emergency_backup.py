"""Backup Sentinel's emergency backup jobs on PVE (stage 3): which jobs, when they would fire, the schedule text, and the
push against the fake PVE (gated part: TRUNCATEs tables)."""

import os
import unittest
from datetime import UTC, datetime, time, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from app.services.conductor import emergency_backup as eb
from app.services.conductor.emergency_backup import EmGuest

BERLIN = ZoneInfo("Europe/Berlin")
START, NIGHT_END, FRIDAY = time(18, 30), time(7, 0), 4


def local(y, mo, d, h, mi) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=BERLIN)


def fire(now: datetime, cadence: str = "daily") -> datetime:
    return eb.fire_time(cadence, now.astimezone(UTC), BERLIN, START, NIGHT_END, FRIDAY).astimezone(BERLIN)


GUESTS = [
    EmGuest(100, "pbs-a", True, False, "daily"),
    EmGuest(101, "pbs-a", True, False, "weekly"),
    EmGuest(102, "pbs-a", True, True, "daily"),  # a template
    EmGuest(103, None, False, False, "daily"),  # no backup
    EmGuest(104, "pbs-b", True, False, "daily"),  # another target
    EmGuest(105, "pbs-a", True, False, "hourly"),
    EmGuest(106, "pbs-remote", True, False, "weekly"),  # another site's PBS, weekly
]


class WantedJobs(unittest.TestCase):
    def jobs(self, guests=GUESTS, default="pbs-a"):
        return {(w.storage, w.cadence): w for w in eb.wanted_jobs(guests, default, "local-lvm")}

    def test_default_target_daily_job_is_all_except(self) -> None:
        w = self.jobs()[("pbs-a", "daily")]
        self.assertEqual((w.all, w.vmids, w.exclude), (True, (), (101, 102, 103, 104, 106)))
        self.assertEqual(w.job_id, eb.job_id("pbs-a", "daily"))
        self.assertRegex(w.job_id, r"^bs-emg-d-[0-9a-f]{10}$")
        spec = eb.job_spec(w, "2026-12-07..31 20:30")
        self.assertEqual(spec, {"storage": "pbs-a", "schedule": "2026-12-07..31 20:30", "mode": "snapshot",
                                "remove": "0", "repeat-missed": "0", "notification-mode": "notification-system",
                                "comment": eb.COMMENT, "enabled": "1", "fleecing": "1,storage=local-lvm", "all": "1",
                                "exclude": "101,102,103,104,106", "notes-template": "{{guestname}}"})  # fmt: skip

    def test_other_targets_list_their_guests_and_an_empty_list_makes_no_job(self) -> None:
        jobs = self.jobs()
        self.assertEqual(jobs[("pbs-b", "daily")].vmids, (104,))
        self.assertFalse(jobs[("pbs-b", "daily")].all)
        self.assertEqual(eb.job_spec(jobs[("pbs-b", "daily")], "x")["vmid"], "104")
        self.assertNotIn(("pbs-b", "weekly"), jobs)
        self.assertEqual(eb.wanted_jobs([EmGuest(1, "pbs-b", False, False, "daily")], "pbs-a", ""), [])

    def test_hourly_guests_are_in_the_daily_job(self) -> None:
        self.assertNotIn(105, self.jobs()[("pbs-a", "daily")].exclude)
        self.assertEqual(self.jobs(default="pbs-x")[("pbs-a", "daily")].vmids, (100, 105))

    def test_weekly_guests_only_in_the_weekly_job(self) -> None:
        jobs = self.jobs()
        self.assertEqual(jobs[("pbs-a", "weekly")].vmids, (101,))
        self.assertEqual(jobs[("pbs-remote", "weekly")].vmids, (106,))
        self.assertIn(101, jobs[("pbs-a", "daily")].exclude)
        self.assertRegex(jobs[("pbs-a", "weekly")].job_id, r"^bs-emg-w-")

    def test_the_jobs_carry_notes_and_performance_of_the_job_they_stand_in_for(self) -> None:
        w = self.jobs()[("pbs-b", "daily")]
        carried = {"notes-template": "{{guestname}}", "performance": {"max-workers": "4"}, "mailto": "x@example.com"}
        spec = eb.job_spec(w, "x", carried)
        self.assertEqual((spec["notes-template"], spec["performance"]), ("{{guestname}}", "max-workers=4"))
        self.assertNotIn("mailto", spec)


class FireTime(unittest.TestCase):
    def test_fire_time_two_hours_after_last_life_at_night(self) -> None:
        self.assertEqual(fire(local(2026, 12, 7, 1, 10)), local(2026, 12, 7, 4, 0))
        self.assertEqual(fire(local(2026, 12, 7, 6, 30)), local(2026, 12, 7, 20, 30))  # 08:30 is day: tonight
        self.assertEqual(fire(local(2026, 12, 7, 22, 0)), local(2026, 12, 8, 0, 0))

    def test_fire_time_in_the_day_is_the_next_start_plus_two_hours(self) -> None:
        self.assertEqual(fire(local(2026, 12, 7, 12, 0)), local(2026, 12, 7, 20, 30))
        self.assertEqual(fire(local(2026, 12, 7, 18, 0)), local(2026, 12, 7, 20, 30))
        # Deviation (documented): at 19:00 now + 2 h lies in the coming night, so the job fires about 2 h later,
        # not tomorrow 20:30 - a Backup Sentinel dying at 19:00 must not leave that night without backups.
        self.assertEqual(fire(local(2026, 12, 7, 19, 0)), local(2026, 12, 7, 21, 0))

    def test_a_daily_job_whose_guests_are_all_saved_waits_for_the_next_evening(self) -> None:
        def done(now: datetime, cadence: str = "daily") -> datetime:
            utc = now.astimezone(UTC)
            return eb.fire_time(cadence, utc, BERLIN, START, NIGHT_END, FRIDAY, done=True).astimezone(BERLIN)

        self.assertEqual(done(local(2026, 12, 7, 19, 55)), local(2026, 12, 8, 20, 30))  # the run just ended
        self.assertEqual(done(local(2026, 12, 7, 23, 0)), local(2026, 12, 8, 20, 30))
        self.assertEqual(done(local(2026, 12, 8, 3, 0)), local(2026, 12, 8, 20, 30))  # still that backup day
        self.assertEqual(done(local(2026, 12, 31, 21, 0)), local(2027, 1, 1, 20, 30))  # across the month's end
        # a weekly job is never "done": it follows its weekly day as before
        self.assertEqual(done(local(2026, 12, 1, 12, 0), "weekly"), fire(local(2026, 12, 1, 12, 0), "weekly"))

    def test_weekly_fire_time_is_the_next_weekly_day(self) -> None:
        self.assertEqual(fire(local(2026, 12, 1, 12, 0), "weekly"), local(2026, 12, 4, 20, 30))  # Tue -> Fri
        self.assertEqual(fire(local(2026, 12, 4, 19, 0), "weekly"), local(2026, 12, 11, 20, 30))  # too late today
        self.assertEqual(fire(local(2026, 12, 4, 12, 0), "weekly"), local(2026, 12, 4, 20, 30))

    def test_fire_time_across_a_dst_change_stays_on_the_wall_clock(self) -> None:
        self.assertEqual(fire(local(2026, 3, 28, 23, 30)), local(2026, 3, 29, 3, 0))  # the clocks jump at 02:00
        self.assertEqual(fire(local(2026, 3, 29, 12, 0)).time(), time(20, 30))

    def test_on_a_months_last_day_the_range_is_that_day_and_the_night_moves_into_the_next_month(self) -> None:
        cases = {
            local(2026, 11, 30, 4, 20): "2026-11-30..30 20:30",  # the range shrinks to the one day left
            local(2026, 11, 30, 19, 30): "2026-11-30..30 22:00",
            local(2026, 11, 30, 21, 59): "2026-12-01..31 00:00",  # the fire time lies in the next month
            local(2026, 11, 30, 23, 59): "2026-12-01..31 02:00",
            local(2026, 12, 1, 0, 1): "2026-12-01..31 03:00",
            local(2026, 12, 31, 23, 30): "2027-01-01..31 02:00",  # and the next year
        }
        for now, text in cases.items():
            at = fire(now)
            self.assertEqual(eb.schedule_text("daily", at, BERLIN), text, now)
            self.assertEqual(eb.occurrences(text, BERLIN)[0], at.astimezone(UTC), now)  # its first event
            self.assertGreaterEqual(at, now + eb.OFFSET, now)
        self.assertEqual(len(eb.occurrences("2026-11-30..30 20:30", BERLIN)), 1)
        self.assertEqual(eb.schedule_text("weekly", fire(local(2026, 11, 30, 4, 20), "weekly"), BERLIN),
                         "fri 2026-12-04..31 20:30")  # fmt: skip
        self.assertEqual(eb.schedule_text("weekly", fire(local(2026, 12, 25, 12, 0), "weekly"), BERLIN),
                         "fri 2026-12-25..31 20:30")  # fmt: skip

    def test_schedule_text_is_a_day_range_to_month_end(self) -> None:
        self.assertEqual(eb.schedule_text("daily", local(2026, 12, 7, 20, 30), BERLIN), "2026-12-07..31 20:30")
        self.assertEqual(eb.schedule_text("weekly", local(2026, 12, 4, 20, 30), BERLIN), "fri 2026-12-04..31 20:30")
        self.assertEqual(eb.schedule_text("daily", local(2027, 2, 3, 4, 0), BERLIN), "2027-02-03..28 04:00")
        fires = eb.occurrences("fri 2026-12-04..31 20:30", BERLIN)
        self.assertEqual([f.astimezone(BERLIN).day for f in fires], [4, 11, 18, 25])
        self.assertEqual(eb.occurrences("21:00", BERLIN), [])

    def test_selection_changes(self) -> None:
        have = {"fleecing": "0", "all": "1", "exclude": "101"}
        self.assertEqual(eb.selection_changes(have, {"fleecing": "0", "all": "1", "exclude": "101,102"}),
                         ({"exclude": "101,102"}, []))  # fmt: skip
        self.assertEqual(eb.selection_changes(have, {"fleecing": "0", "all": "1", "exclude": ""}), ({}, ["exclude"]))
        self.assertEqual(eb.selection_changes(have, {"fleecing": "0", "vmid": "104"}),
                         ({"vmid": "104", "all": "0"}, ["exclude"]))  # fmt: skip


if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import pytest
from fake_pve import FakePve

from app import db
from app.services.api_client import APIError

HOST = "pve-berlin.example.com"
NIGHT = local(2026, 12, 7, 1, 10).astimezone(UTC)
DAY = local(2026, 12, 7, 10, 0).astimezone(UTC)


def setUpModule() -> None:
    db.init_db()


class PushCase(unittest.TestCase):
    def setUp(self) -> None:
        eb.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_tasks, conductor_switches, conductor_takeover, conductor_cluster"
                        " RESTART IDENTITY CASCADE")  # fmt: skip
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", f"https://{HOST}:8006", "secret")
        db.finalize_cluster_registration({"cluster_slug": "pve-berlin", "api_user": "backup-sentinel@pve",
                                          "token_id": "sentinel", "token_secret": "s", "fingerprint": ""})  # fmt: skip
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.sync_cluster_inventory(
            self.cid,
            [{"name": "pve-node-1", "status": "online"}],
            [{"node_name": "pve-node-1", "vmid": v, "name": f"g{v}", "backup_kind": "daily", "last_backup_at": None}
             for v in (100, 101, 102)],
        )  # fmt: skip
        db.replace_pve_pbs_targets(self.cid, [{"storage_id": s, "server": "pbs-frankfurt.example.com",
                                               "fingerprint": "", "datastore": d, "namespace": "", "pbs_id": None}
                                              for s, d in (("pbs-a", "nas-x1-volume1"), ("pbs-b", "nas-x1-volume2"))])  # fmt: skip
        vm_ids = {r["vmid"]: r["id"] for r in db.list_cluster_guests(self.cid)}
        db.upsert_guest_conductor(vm_ids[101], c_cadence="weekly")
        db.upsert_guest_conductor(vm_ids[102], c_backup="storage", c_storage="pbs-b")
        db.set_conductor_cluster(self.cid, mode="active", default_storage="pbs-a")
        self.mp = pytest.MonkeyPatch()
        self.addCleanup(self.mp.undo)
        self.fake = FakePve(HOST)
        self.fake.add_node("pve-node-1", version="9.2.18")
        self.fake.patch(self.mp)

    def own_jobs(self) -> dict:
        return {k: v for k, v in self.fake.jobs.items() if k.startswith("bs-emg-")}

    def rows(self) -> list[str]:
        return sorted(r["job_id"] for r in db.list_cluster_takeover(self.cid, kind="emergency_backup"))


class PushTests(PushCase):
    def test_push_creates_the_wanted_jobs(self) -> None:
        self.fake.now = NIGHT
        eb.push(NIGHT)
        jobs = self.own_jobs()
        daily, weekly, other = eb.job_id("pbs-a", "daily"), eb.job_id("pbs-a", "weekly"), eb.job_id("pbs-b", "daily")
        self.assertEqual(sorted(jobs), sorted([daily, weekly, other]))
        self.assertEqual((jobs[daily]["all"], jobs[daily]["exclude"], jobs[daily]["schedule"]),
                         ("1", "101,102", "2026-12-07..31 04:00"))  # fmt: skip
        self.assertEqual(jobs[weekly]["schedule"], "fri 2026-12-11..31 20:30")
        self.assertEqual(jobs[other]["vmid"], "102")
        self.assertEqual(self.rows(), sorted(jobs))

    def _saved(self, vmid: int, at: datetime, ok: bool = True) -> None:
        db.record_own_backup(cluster_id=self.cid, node="pve-node-1", vmid=vmid, pbs_host="pbs-frankfurt.example.com",
                             store="nas-x1-volume1", ns="", grp=f"vm/{vmid}", upid=f"UPID:{vmid}:{at:%d%H%M}", started_at=at,
                             ended_at=at + timedelta(minutes=5), ok=ok)  # fmt: skip

    def test_a_job_whose_guests_are_all_saved_this_evening_moves_to_the_next_evening(self) -> None:
        """Through the stored own backups (2026-12-07: the jobs fired at 20:30 and saved every guest a second
        time, two hours after the guests' own backups)."""
        evening = local(2026, 12, 7, 20, 0).astimezone(UTC)
        self.fake.now = evening
        eb.push(evening)
        daily, other = eb.job_id("pbs-a", "daily"), eb.job_id("pbs-b", "daily")
        self.assertEqual(self.own_jobs()[daily]["schedule"], "2026-12-07..31 22:00")  # nobody saved yet
        self._saved(100, local(2026, 12, 7, 18, 31).astimezone(UTC))  # pbs-a's only daily guest: done
        self._saved(102, local(2026, 12, 7, 18, 40).astimezone(UTC), ok=False)  # pbs-b's guest failed
        self._saved(102, local(2026, 12, 6, 18, 40).astimezone(UTC))  # yesterday's does not count
        later = evening + timedelta(hours=1, minutes=5)
        self.fake.now = later
        eb.push(later)
        jobs = self.own_jobs()
        self.assertEqual(jobs[daily]["schedule"], "2026-12-08..31 20:30")
        self.assertEqual(jobs[other]["schedule"], "2026-12-08..31 00:00")  # still about two hours ahead
        # the next evening the day is new: nothing is saved yet, the job is two hours ahead again
        nxt = local(2026, 12, 8, 19, 40).astimezone(UTC)
        self.fake.now = nxt
        eb.push(nxt)
        self.assertEqual(self.own_jobs()[daily]["schedule"], "2026-12-08..31 22:00")

    def test_a_schedule_that_cannot_be_moved_is_told_at_once_with_jobs_reason_and_fire_time(self) -> None:
        sent = []
        self.mp.setattr("app.services.notifications.notify_conductor",
                        lambda k, s, d="", **p: sent.append((k, s, d, p)))  # fmt: skip
        self.fake.now = DAY
        eb.push(DAY)  # the jobs exist: the daily ones fire tonight 20:30
        real = eb.pve_write.update_own_backup_job

        def refuse(row, jid, changes, **kw):
            if "schedule" in changes:
                raise eb.APIError("PVE HTTP 400: Parameter verification failed.")
            return real(row, jid, changes, **kw)

        self.mp.setattr(eb.pve_write, "update_own_backup_job", refuse)
        at = local(2026, 12, 7, 19, 31).astimezone(UTC)  # less than an hour ahead: the push has to move them
        self.fake.now = at
        eb.push(at)
        self.assertEqual(len(sent), 1)
        kind, subject, detail, params = sent[0]
        self.assertEqual((kind, subject, detail), ("emergency_backup_not_moved", "pve-berlin", "2026-12-07 20:30 !"))
        self.assertEqual(params["jobs"], ", ".join(sorted([eb.job_id("pbs-a", "daily"), eb.job_id("pbs-b", "daily")])))
        self.assertEqual(params["when"], "2026-12-07 20:30")
        self.assertIn("HTTP 400", params["why"])

    def test_after_a_restart_the_first_push_moves_a_schedule_that_is_about_to_fire(self) -> None:
        """A deployment in the minute a push was due: nothing is remembered after the start, the first tick
        reads the job and moves it."""
        self.fake.now = DAY
        eb.push(DAY)
        daily = eb.job_id("pbs-a", "daily")
        self.assertEqual(self.own_jobs()[daily]["schedule"], "2026-12-07..31 20:30")
        eb.reset()  # the restart
        at = local(2026, 12, 7, 20, 29).astimezone(UTC)  # one minute before it fires
        self.fake.now = at
        eb.push(at)
        self.assertEqual(self.own_jobs()[daily]["schedule"], "2026-12-07..31 23:00")

    def test_across_a_month_end_no_job_is_ever_left_to_fire_while_sentinel_is_alive(self) -> None:
        start = local(2026, 11, 30, 4, 20).astimezone(UTC)
        daily = eb.job_id("pbs-a", "daily")
        texts = []
        for minutes in range(0, 23 * 60, 10):  # 30 Nov 04:20 .. 1 Dec 03:10, a tick every 10 minutes
            now = start + timedelta(minutes=minutes)
            for jid, job in self.own_jobs().items():  # before the push: nothing fired since the last tick
                self.assertGreater(eb.occurrences(job["schedule"], BERLIN)[0], now, (now, jid, job["schedule"]))
            self.fake.now = now
            eb.push(now)
            jobs = self.own_jobs()
            self.assertEqual(len(jobs), 3, now)
            for jid, job in jobs.items():  # after it: the first event at least an hour ahead
                first = eb.occurrences(job["schedule"], BERLIN)[0]
                self.assertGreaterEqual(first - now, timedelta(hours=1), (now, jid, job["schedule"]))
            if not texts or texts[-1] != jobs[daily]["schedule"]:
                texts.append(jobs[daily]["schedule"])
        self.assertEqual(eb.unconfirmed(self.cid), {})
        # in the day the one-day range of 30 Nov; from 19:30 pushed ahead by the hour, into December at 21:xx
        self.assertEqual(texts, ["2026-11-30..30 20:30", "2026-11-30..30 22:00", "2026-11-30..30 23:00"]
                         + [f"2026-12-01..31 0{h}:00" for h in range(6)])  # fmt: skip

    def test_create_is_remembered_before_the_write(self) -> None:
        seen = []
        self.fake.before.append(lambda m, p, params: seen.append(self.rows()) if m == "POST" else None)
        eb.push(DAY)
        self.assertEqual(len(seen), 3)
        self.assertIn(seen[0][0], [w for w in seen[-1]])
        self.assertTrue(all(params["id"] in rows for (m, _p, params), rows in
                            zip([c for c in self.fake.calls if c[0] == "POST"], seen, strict=True)))  # fmt: skip

    def test_push_verifies_the_text_with_schedule_analyze_before_writing(self) -> None:
        refused = APIError("PVE API returned HTTP 400: schedule: value does not match the regex pattern")
        refused.status = 400
        with mock.patch.object(eb.pve_tasks, "schedule_events", side_effect=refused):
            with self.assertLogs(eb.logger, "WARNING"):
                eb.push(DAY)
        self.assertEqual(self.fake.writes(), [])
        self.assertEqual(set(eb.unconfirmed(self.cid)), {eb.job_id("pbs-a", "daily"), eb.job_id("pbs-a", "weekly"),
                                                          eb.job_id("pbs-b", "daily")})  # fmt: skip
        wrong = [DAY + timedelta(days=3)]
        with mock.patch.object(eb.pve_tasks, "schedule_events", return_value=wrong):
            eb.push(DAY + timedelta(minutes=1))
        self.assertEqual(self.fake.writes(), [])  # a first event that is not the fire time: nothing written
        eb.push(DAY + timedelta(minutes=2))
        self.assertEqual(len(self.own_jobs()), 3)
        self.assertEqual(eb.unconfirmed(self.cid), {})

    def test_push_writes_at_most_once_an_hour_at_night_and_once_a_day_otherwise(self) -> None:
        daily = eb.job_id("pbs-a", "daily")

        def schedule_writes():
            return [c for c in self.fake.writes() if c[0] == "PUT" and c[1].endswith(daily) and "schedule" in c[2]]

        eb.push(NIGHT)  # created at 04:00
        for minutes in range(1, 60, 10):  # within the hour: nothing more (the fire time moves, the limit holds)
            eb.push(NIGHT + timedelta(minutes=minutes))
        self.assertEqual(schedule_writes(), [])
        eb.push(NIGHT + timedelta(minutes=61))  # 02:11: an hour later -> 05:00
        self.assertEqual([c[2]["schedule"] for c in schedule_writes()], ["2026-12-07..31 05:00"])
        eb.push(DAY)  # 10:00: day -> tonight 20:30
        self.assertEqual(schedule_writes()[-1][2]["schedule"], "2026-12-07..31 20:30")
        for hours in (1, 4, 8):
            eb.push(DAY + timedelta(hours=hours))  # until 18:00 the same fire time: nothing written
        self.assertEqual(len(schedule_writes()), 2)
        eb.push(DAY + timedelta(hours=8, minutes=45))  # 18:45: the fire time 20:30 is < 1 h ahead... not yet
        eb.push(DAY + timedelta(hours=9, minutes=40))  # 19:40: 20:30 is less than an hour ahead: pushed away
        self.assertEqual(schedule_writes()[-1][2]["schedule"], "2026-12-07..31 22:00")
        self.assertFalse(any(c[0] == "PUT" and "schedule" not in c[2] for c in self.fake.writes()))

    def test_stop_skips_the_push_and_pause_does_not(self) -> None:
        db.set_switch("cluster", str(self.cid), "stop", None, "alice@example.com")
        eb.push(DAY)
        self.assertEqual(self.fake.writes(), [])
        db.set_switch("cluster", str(self.cid), "pause", DAY + timedelta(hours=2), "alice@example.com")
        eb.push(DAY)
        self.assertEqual(len(self.own_jobs()), 3)
        db.set_switch("global", "", "stop", None, "alice@example.com")
        self.fake.calls.clear()
        eb.push(DAY + timedelta(days=2))
        self.assertEqual(self.fake.writes(), [])

    def test_guests_changed_are_updated_and_a_job_no_longer_wanted_is_deleted(self) -> None:
        eb.push(DAY)
        vm_ids = {r["vmid"]: r["id"] for r in db.list_cluster_guests(self.cid)}
        db.upsert_guest_conductor(vm_ids[102], c_backup="default")  # back to the default target
        eb.push(DAY + timedelta(minutes=1))
        daily, other = eb.job_id("pbs-a", "daily"), eb.job_id("pbs-b", "daily")
        self.assertNotIn(other, self.fake.jobs)
        self.assertEqual(self.fake.jobs[daily]["exclude"], "101")
        self.assertEqual(self.rows(), sorted([daily, eb.job_id("pbs-a", "weekly")]))

    def test_remove_deletes_only_own_jobs(self) -> None:
        self.fake.add_job("backup-1", storage="pbs-a", schedule="21:00", all="1", comment="nightly")
        eb.push(DAY)
        created = self.rows()
        db.set_conductor_cluster(self.cid, mode="dry_run")
        result = eb.remove(self.cid)
        self.assertEqual(sorted(result.removed), created)
        self.assertEqual(sorted(self.fake.jobs), ["backup-1"])
        self.assertEqual(self.rows(), [])
        self.assertEqual(result.failed, [])

    def test_a_cluster_no_longer_active_has_its_jobs_removed_by_the_push(self) -> None:
        eb.push(DAY)
        db.set_conductor_cluster(self.cid, mode="dry_run")
        eb.push(DAY + timedelta(minutes=1))
        self.assertEqual(self.own_jobs(), {})
        self.assertEqual(self.rows(), [])

    def test_a_foreign_job_with_the_prefix_but_no_mark_is_never_touched(self) -> None:
        daily = eb.job_id("pbs-a", "daily")
        self.fake.add_job(daily, storage="pbs-a", schedule="21:00", all="1", comment="a human's job")
        eb.push(DAY)
        self.assertEqual(self.fake.jobs[daily]["schedule"], "21:00")
        self.assertFalse(any(c[1].endswith(daily) and c[0] != "GET" for c in self.fake.calls))
        eb.remove(self.cid)
        self.assertIn(daily, self.fake.jobs)

    def test_is_emergency_run_and_fired_runs(self) -> None:
        eb.push(NIGHT)  # fires 04:00 local = 03:00 UTC
        at = local(2026, 12, 7, 4, 0).astimezone(UTC)
        self.assertTrue(eb.is_emergency_run(self.cid, at + timedelta(minutes=3)))
        self.assertFalse(eb.is_emergency_run(self.cid, at + timedelta(minutes=20)))
        self.assertFalse(eb.is_emergency_run(self.cid, at - timedelta(minutes=1)))
        eb.push(NIGHT + timedelta(hours=2))  # overwritten: the old text is still remembered
        self.assertTrue(eb.is_emergency_run(self.cid, at + timedelta(minutes=3)))
        self.fake.now = at + timedelta(minutes=1)
        upid = self.fake.start_foreign_vzdump("pve-node-1", None)
        self.fake.now = at + timedelta(minutes=30)
        self.fake.finish(upid)
        (run,) = eb.fired_runs(self.cid, at - timedelta(hours=1))
        self.assertEqual((run["node"], run["upid"]), ("pve-node-1", upid))

    def test_stale(self) -> None:
        eb.push(DAY)
        self.assertEqual(eb.stale(self.cid, DAY + timedelta(days=1)), [])
        self.assertEqual(len(eb.stale(self.cid, DAY + timedelta(days=3))), 3)

    def test_ensure_reports_what_it_could_not_create(self) -> None:
        self.fake.permissions["/"] = {"Sys.Audit": 1}  # no Sys.Modify: PVE refuses the create
        result = eb.ensure(self.cid, DAY)
        self.assertEqual(result.created, [])
        self.assertEqual(len(result.failed), 3)
        del self.fake.permissions["/"]
        self.fake.permissions["/"] = {"Sys.Modify": 1}
        result = eb.ensure(self.cid, DAY)
        self.assertEqual((len(result.created), result.failed), (3, []))

    def test_a_hand_back_that_left_a_job_off_lets_the_uncovered_emergency_jobs_fire(self) -> None:
        sent = []
        self.mp.setattr("app.services.notifications.notify_conductor", lambda k, s, d="", **p: sent.append(k))
        eb.push(NIGHT)
        db.remember_cluster_takeover(self.cid, "pve_backup_job", "backup-1", {"enabled": 1}, DAY)  # left off
        db.set_conductor_cluster(self.cid, mode="dry_run")
        # pbs-b's guest (102) is covered by an enabled PVE job again; pbs-a's guests are not
        self.fake.add_job("backup-2", storage="pbs-b", schedule="21:00", vmid="102")
        before = {j: dict(v) for j, v in self.own_jobs().items()}
        eb.push(NIGHT + timedelta(hours=2))
        after = self.own_jobs()
        self.assertEqual(len(after), 3)  # nothing removed, nothing created
        self.assertEqual(
            after[eb.job_id("pbs-a", "daily")]["schedule"], before[eb.job_id("pbs-a", "daily")]["schedule"]
        )
        self.assertNotEqual(
            after[eb.job_id("pbs-b", "daily")]["schedule"], before[eb.job_id("pbs-b", "daily")]["schedule"]
        )
        self.assertEqual(sent, ["emergency_backup_firing"])
