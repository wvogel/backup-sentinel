"""Backups on request in the executor: the start (the request read again, the night window skipped for `now`),
what the request becomes when its backup ends, expiry, and the protect / unprotect / comment of its snapshot.
Against the fake PVE, the fake PBS and the database (gated: TRUNCATEs tables)."""

import os
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import test_conductor_backup_exec as pve_case
import test_conductor_executor as pbs_case

from app import db
from app.services.conductor import backup_exec, backup_request
from app.services.conductor.model import Action, RequestProtection, Snap
from app.services.conductor.observer import Observation

NOW = pve_case.NOW  # 21:00 local: inside the night window
NOON = datetime(2026, 11, 30, 12, 0, tzinfo=ZoneInfo("Europe/Berlin")).astimezone(UTC)
DAY = timedelta(days=1)
ARCHIVE = "INFO: creating Proxmox Backup Server archive 'vm/100/2026-11-30T11:00:07Z'"
SNAP = datetime(2026, 11, 30, 11, 0, 7, tzinfo=UTC)


def setUpModule() -> None:
    db.init_db()


def truncate_requests() -> None:
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("TRUNCATE conductor_backup_requests RESTART IDENTITY")
        conn.commit()


class Start(pve_case.ExecCase):
    def setUp(self) -> None:
        super().setUp()
        truncate_requests()
        self.sent: list[tuple[str, str]] = []
        self.mp.setattr(backup_exec.notifications, "notify_conductor",
                        lambda k, s, d="", **p: self.sent.append((k, d)) if "request" in k else None)  # fmt: skip

    def request(self, vmid: int = 100, *, at: datetime = NOON, run: str = "now", days: int = 7, **kw) -> int:
        fields = {"cluster_id": self.cid, "vmid": vmid, "run": run, "comment": "", "protect_days": days,
                  "requested_by": "admin", "requested_at": at, "not_before": at, "expires_at": at + DAY, **kw}  # fmt: skip
        return db.create_backup_request(**fields)

    def requested(self, vmid: int = 100, node: str = "pve-node-1") -> Action:
        return replace(self.action(vmid, node), reason="requested")

    def obs_at(self, now: datetime) -> Observation:
        state = self.obs().state
        night_end = NOON - timedelta(hours=5) if now >= NOON else None  # at noon the night window is over
        clusters = tuple(replace(c, night_end=night_end) for c in state.clusters)
        return Observation(replace(state, now=now, clusters=clusters))

    def run_at(self, now: datetime, *actions: Action) -> None:
        self.fake.now = now
        backup_exec.act(list(actions), self.obs_at(now), now)

    def test_a_request_now_starts_outside_the_night_and_carries_its_request(self) -> None:
        rid = self.request()
        self.run_at(NOON, self.requested(), self.action(101, "pve-node-2"))  # merely due: waits for the night
        assert [p[2]["vmid"] for p in self.posts()] == ["100"]
        row = self.own()
        assert (row["request_id"], row["request_due"]) == (rid, False)
        assert db.get_backup_request(rid)["task_id"] == row["id"]
        assert ("vm/101", "outside_night", "") in self.decisions_at(NOON)

    def test_a_request_of_run_night_is_held_by_the_window(self) -> None:
        self.request(run="night")
        self.run_at(NOON, self.requested())
        assert self.posts() == [] and self.decisions_at(NOON)[-1][1] == "outside_night"

    def test_a_request_gone_since_the_plan_starts_nothing(self) -> None:
        rid = self.request()
        db.end_backup_request(rid, outcome="withdrawn", at=NOON)
        self.run_at(NOON, self.requested())
        assert self.posts() == [] and self.decisions_at(NOON)[-1][1] == "request_gone"

    def test_every_other_check_still_holds_a_request(self) -> None:
        self.request()
        db.set_switch("cluster", str(self.cid), "stop", None, "admin@example.com")
        self.run_at(NOON, self.requested())
        assert self.posts() == [] and self.decisions_at(NOON)[-1][1] == "held_by_switch"

    def test_inside_the_night_a_due_guest_s_request_counts_as_its_attempt(self) -> None:
        rid = self.request(at=NOW)
        self.run_at(NOW, self.requested())
        assert self.own()["request_due"] is True
        self.fake.finish(self.own()["upid"], "job errors", log=["ERROR: Backup of VM 100 failed - boom"])
        self.run_at(NOW + timedelta(minutes=1))
        request = db.get_backup_request(rid)
        assert request["outcome"] == "failed" and "job errors" in request["detail"]
        assert [k for k, _d in self.sent] == ["backup_request_failed"]  # its own report, not "backup failed" too

    def test_done_the_snapshot_is_read_from_the_log_and_protected_for_its_days(self) -> None:
        rid = self.request()
        self.run_at(NOON, self.requested())
        self.fake.finish(self.own()["upid"], log=[ARCHIVE])
        self.run_at(NOON + timedelta(minutes=5))
        request = db.get_backup_request(rid)
        ended = self.own()["ended_at"]
        assert (request["outcome"], request["snapshot_time"], request["grp"]) == ("ok", SNAP, "vm/100")
        assert request["protect_until"] == ended + 7 * DAY
        assert self.sent == []

    def test_no_protection_asked_none_planned(self) -> None:
        rid = self.request(days=0)
        self.run_at(NOON, self.requested())
        self.fake.finish(self.own()["upid"], log=[ARCHIVE])
        self.run_at(NOON + timedelta(minutes=5))
        request = db.get_backup_request(rid)
        assert (request["outcome"], request["snapshot_time"], request["protect_until"]) == ("ok", SNAP, None)
        assert db.request_protections() == []

    def test_a_log_without_the_archive_line_is_asked_again(self) -> None:
        rid = self.request()
        self.run_at(NOON, self.requested())
        upid = self.own()["upid"]
        self.fake.finish(upid)
        self.run_at(NOON + timedelta(minutes=5))
        assert (db.get_backup_request(rid)["outcome"], db.get_backup_request(rid)["snapshot_time"]) == ("ok", None)
        assert [r["id"] for r in db.request_snapshots_pending(NOON)] == [rid]
        self.fake.tasks[upid]["_log"] = [ARCHIVE]  # readable now
        self.run_at(NOON + timedelta(minutes=6))
        assert db.get_backup_request(rid)["snapshot_time"] == SNAP

    def test_a_failure_in_the_day_ends_the_request_and_is_no_attempt_of_the_night(self) -> None:
        from app.services.conductor import observer

        rid = self.request()
        self.run_at(NOON, self.requested())
        self.fake.finish(self.own()["upid"], "job errors", log=["ERROR: Backup of VM 100 failed - boom"])
        self.run_at(NOON + timedelta(minutes=1))
        assert db.get_backup_request(rid)["outcome"] == "failed"
        assert observer.failed_attempt(self.own()) is False
        self.run_at(NOON + timedelta(minutes=2), self.requested())  # planned once more before the next state
        assert len(self.posts()) == 1 and self.decisions_at(NOON)[-1][1] == "request_gone"

    def test_a_request_withdrawn_while_the_start_is_checked_sends_nothing(self) -> None:
        rid = self.request()
        real = db.set_backup_request_task

        def withdrawn_meanwhile(request_id, task_id, **kw):
            db.end_backup_request(rid, outcome="withdrawn", at=NOON)
            return real(request_id, task_id, **kw)

        with mock.patch.object(db, "set_backup_request_task", withdrawn_meanwhile):
            self.run_at(NOON, self.requested())
        assert self.posts() == [] and self.decisions_at(NOON)[-1][1] == "request_gone"
        own = self.own()
        assert own["ended_at"] is not None and own["detail"].startswith("not_started")
        assert db.get_backup_request(rid)["task_id"] is None

    def test_a_guest_gone_from_pve_withdraws_its_request_without_a_message(self) -> None:
        rid = self.request()
        state = self.obs_at(NOON).state
        state = replace(state, guests=tuple(replace(g, gone=g.vmid == 100) for g in state.guests))
        backup_exec.act([], Observation(state), NOON)
        request = db.get_backup_request(rid)
        assert (request["outcome"], request["detail"]) == ("withdrawn", "guest_gone") and self.sent == []

    def test_a_start_pve_refused_ends_the_request(self) -> None:
        assert backup_request._stays_open("not_started: unknown") and backup_request._stays_open("node_busy: lock")
        assert not backup_request._stays_open("not_started: refused by PVE, 400 bad parameter")

    def test_a_busy_node_leaves_the_request_open(self) -> None:
        rid = self.request()
        self.run_at(NOON, self.requested())
        self.fake.finish(self.own()["upid"], "can't acquire lock '/var/run/vzdump.lock' - got timeout")
        self.run_at(NOON + timedelta(minutes=1))
        assert db.get_backup_request(rid)["outcome"] is None and self.sent == []

    def test_a_request_that_never_started_expires_with_its_reason(self) -> None:
        rid = self.request()
        db.set_switch("cluster", str(self.cid), "stop", None, "admin@example.com")
        late = NOON + DAY + timedelta(minutes=1)
        state = replace(self.obs_at(late).state, clusters=tuple(replace(c, stopped=True) for c in self.obs().state.clusters),
                        backup_requests=(backup_request_model(rid, self.cid, NOON),))  # fmt: skip
        self.fake.now = late
        backup_exec.act([], Observation(state), late)
        request = db.get_backup_request(rid)
        assert (request["outcome"], request["detail"]) == ("expired", "cluster_stopped")
        assert [k for k, _d in self.sent] == ["backup_request_expired"]

    def decisions_at(self, now: datetime) -> list[tuple[str, str, str]]:
        return [(r["grp"], r["reason"], r["upid"][:5]) for r in db.list_conductor_decisions(now - DAY, "active")]


def backup_request_model(rid: int, cid: int, at: datetime):
    from app.services.conductor.model import BackupRequest

    return BackupRequest(rid, cid, 100, "now", at, at, at + DAY)


GROUP = (*pbs_case.DS, "", "vm/100")
T0 = pbs_case.NOW - timedelta(hours=3)


class Protection(pbs_case.ExecutorTestCase):
    def setUp(self) -> None:
        super().setUp()
        truncate_requests()
        self.fake.add_snapshot(pbs_case.STORE, "vm", "100", T0)

    def done_request(self, *, days: int = 7, comment: str = "") -> int:
        rid = db.create_backup_request(cluster_id=self.cid, vmid=100, run="now", comment=comment, protect_days=days,
                                       requested_by="admin", requested_at=T0, not_before=T0,
                                       expires_at=T0 + DAY)  # fmt: skip
        db.end_backup_request(rid, outcome="ok", at=T0 + timedelta(minutes=10))
        db.set_backup_request_snapshot(rid, pbs_host=GROUP[0], store=GROUP[1], ns="", grp="vm/100", snapshot_time=T0,
                                       protect_until=T0 + days * DAY if days else None)  # fmt: skip
        return rid

    def observed(self, *, protected: bool | None = False, own: bool = False, release_now: bool = False,
                 until: datetime | None = None, rid: int = 1, **kw):  # fmt: skip
        obs = self.obs()
        snap = Snap(T0, T0 + timedelta(minutes=10), None, True, protected=protected)
        protect = {(GROUP, T0): RequestProtection(rid, until or T0 + 7 * DAY, own, release_now)}
        return Observation(replace(obs.state, snaps={GROUP: (snap,)}, request_protect=protect, **kw))

    def action(self, kind: str) -> Action:
        reason = "requested" if kind == "protect" else "request_over"
        return Action(kind=kind, ds=pbs_case.DS, ns="", group="vm/100", snapshots=(T0,), reason=reason)

    def snap(self) -> dict:
        return next(s for s in self.fake.datastores[pbs_case.STORE]["snapshots"] if s["backup-id"] == "100")

    def flag(self) -> bool:
        return bool(self.snap()["protected"])

    def test_protect_then_unprotect(self) -> None:
        rid = self.done_request()
        self.act([self.action("protect")], self.observed())
        assert self.flag() is True and db.get_backup_request(rid)["protected_at"] is not None
        self.act([self.action("unprotect")], self.observed(protected=True, own=True))
        request = db.get_backup_request(rid)
        assert self.flag() is False and (request["release"], request["released_at"]) == ("expired", pbs_case.NOW)

    def test_an_early_release_is_recorded_as_manual(self) -> None:
        rid = self.done_request()
        self.act([self.action("protect")], self.observed())
        assert db.ask_request_release(rid, pbs_case.NOW)
        self.act([self.action("unprotect")], self.observed(protected=True, own=True, release_now=True))
        assert self.flag() is False and db.get_backup_request(rid)["release"] == "manual"

    def test_a_flag_a_human_set_is_never_taken_over(self) -> None:
        rid = self.done_request()
        self.snap()["protected"] = True
        self.act([self.action("protect")], self.observed())
        request = db.get_backup_request(rid)
        assert (request["protected_at"], request["release"]) == (None, "foreign") and self.flag() is True
        assert db.request_protections() == []  # nothing left that could ever be unprotected

    def test_no_write_on_a_datastore_handed_back_since_the_plan(self) -> None:
        self.done_request()
        db.set_conductor_datastore(*pbs_case.DS, mode="off")
        self.act([self.action("protect")], self.observed())
        assert self.flag() is False

    def test_the_comment_becomes_a_line_of_its_own_under_the_name(self) -> None:
        rid = self.done_request(days=0, comment="before the update")
        self.snap()["_notes"] = "web-01"
        self.act([], self.observed())
        assert self.snap()["_notes"] == "web-01\nbefore the update"
        assert db.get_backup_request(rid)["notes_at"] is not None
        self.act([], self.observed())  # once
        assert self.snap()["_notes"] == "web-01\nbefore the update"

    def test_a_comment_of_full_length_fits_under_a_long_name_and_existing_notes_are_never_cut(self) -> None:
        long = "c" * backup_request.COMMENT_MAX
        rid = self.done_request(days=0, comment=long)
        self.snap()["_notes"] = "n" * 200
        self.act([], self.observed())
        assert self.snap()["_notes"] == "n" * 200 + "\n" + long
        assert db.get_backup_request(rid)["notes_at"] is not None

    def test_notes_with_no_room_are_left_and_the_comment_is_given_up(self) -> None:
        rid = self.done_request(days=0, comment="before the update")
        self.snap()["_notes"] = "x" * 395
        self.act([], self.observed())
        assert self.snap()["_notes"] == "x" * 395
        assert db.get_backup_request(rid)["notes_at"] is not None  # not asked again every minute

    def test_protections_that_end_without_a_write(self) -> None:
        since = {1: T0}
        ends = backup_request.protection_ends
        never = self.observed(until=pbs_case.NOW - timedelta(minutes=1)).state
        assert ends(never, since) == [(1, "never")]
        asked = self.observed(release_now=True).state
        assert ends(asked, since) == [(1, "manual")]
        assert ends(self.observed(protected=True).state, since) == [(1, "foreign")]
        unknown = self.observed(protected=True, own_unknown=frozenset({(GROUP, T0)})).state
        assert ends(unknown, since) == [(1, "adopt")]
        assert ends(self.observed(protected=False, own=True).state, since) == [(1, "foreign")]  # removed 3 h ago
        assert ends(self.observed(protected=False, own=True).state, {1: pbs_case.NOW}) == []  # the listing lags
        assert ends(self.observed(protected=None, own=True).state, since) == []
        assert ends(self.observed(protected=True, own=True).state, since) == []
        other = Snap(T0 + DAY, T0 + DAY + timedelta(minutes=10), None, True, protected=False)
        gone = replace(self.observed(own=True).state, snaps={GROUP: (other,)})
        assert ends(gone, {1: pbs_case.NOW - timedelta(hours=7)}) == [(1, "gone")]
        assert ends(gone, since) == []
        # the whole group missing from the listing may be a partial read: gone only once the time is over
        unlisted = replace(gone, snaps={})
        assert ends(unlisted, {1: pbs_case.NOW - timedelta(hours=7)}) == []
        late = replace(self.observed(own=True, until=pbs_case.NOW - timedelta(minutes=1)).state, snaps={})
        assert ends(late, {1: pbs_case.NOW - timedelta(hours=7)}) == [(1, "gone")]
        # a protect that succeeded but could not be marked is ours, not a human's
        marked = self.observed(protected=True, own_protected={(GROUP, T0): ("", "", "")}).state
        assert ends(marked, since) == [(1, "adopt")]
        dry = replace(never, datastores=tuple(replace(d, mode="dry_run") for d in never.datastores))
        assert ends(dry, since) == [(1, "never")] and ends(replace(dry, now=T0), since) == []


def test_a_stored_failure_of_a_request_that_was_not_due_is_no_attempt() -> None:
    from app.services.conductor import observer

    def own(upid: str, *, request_id, due: bool) -> dict:
        return {"cluster_id": 1, "vmid": 100, "upid": upid, "started_at": NOON, "ended_at": NOON + timedelta(minutes=5),
                "ok": False, "detail": "job errors", "request_id": request_id, "request_due": due}  # fmt: skip

    def counts(row: dict) -> dict:
        stored = [{"cluster_id": 1, "vmid": 100, "upid": row["upid"], "started_at": NOON}]
        return observer._failure_counts(stored, [row], {1: NOON - DAY}, {1: None}, NOON + timedelta(hours=1))

    assert counts(own("UPID:a", request_id=7, due=False)) == {}
    assert counts(own("UPID:b", request_id=7, due=True)) == {(1, 100): 1}
    assert counts(own("UPID:c", request_id=None, due=False)) == {(1, 100): 1}
