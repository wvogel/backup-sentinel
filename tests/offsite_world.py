"""A shared test world for stage 4 (DB-gated tests only): a source PBS and an offsite PBS (fakes), both
registered, one route `nas-a` → `nas-off` (remote `berlin`), two guests with pullable snapshots, and the
real engine tick with the real planner and executor.

The observation is built from the fakes and the database the way the observer builds it for pulls
(running tasks with their job ids, own tasks marked `ours`, snapshots, the switches, the route's stored mode)
and then goes through the observer's own stage-4 hook (`offsite_observe.apply`), so a run of a slot job that
was never recorded is mapped exactly as in production. Names are invented."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

import pytest
from fake_pbs import FakePbs

from app import db
from app.services import notifications
from app.services.conductor import engine, executor, observer, offsite_observe
from app.services.conductor.model import Cluster, Datastore, Guest, Route, Snap, State, Task
from app.services.conductor.settings import GuestPlan
from app.services.pbs import fetch_running_tasks

SRC = "pbs-berlin.example.com"
DST = "pbs-frankfurt.example.com"
TOKEN = "backup-sentinel@pbs!main-collector"
NOW = datetime(2026, 12, 4, 20, 0, tzinfo=UTC)  # a Friday evening, inside the route's window
CYCLE_START = datetime(2026, 12, 4, 17, 0, tzinfo=UTC)
OLD_JOB = "s-1234abcd-0001"


class OffsiteWorld:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        pulls: int = 1,
        link: int | None = None,
        vmids: tuple[int, ...] = (100, 101),
    ):
        observer.reset()
        engine.reset()
        executor.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, conductor_route, conductor_route_jobs, conductor_pull_slots, conductor_datastore,"
                " conductor_namespace, conductor_pbs, conductor_decisions, conductor_tasks, conductor_switches,"
                " notification_dedup RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        self.src_conn = self._register("pbs-berlin", SRC)
        self.dst_conn = self._register("pbs-frankfurt", DST)
        self.src = FakePbs(SRC, authid=TOKEN)
        self.dst = FakePbs(DST, authid=TOKEN)
        for fake in (self.src, self.dst):
            fake.now = NOW
            fake.patch(monkeypatch)
        self.src.add_datastore("nas-a")
        self.dst.add_datastore("nas-off")
        self.dst.add_remote("berlin", self.src, host="pbs-berlin")
        self.route_id = db.upsert_conductor_route(
            src_host=SRC,
            src_store="nas-a",
            src_ns="",
            dst_host=DST,
            dst_store="nas-off",
            dst_ns="",
            remote_name="berlin",
        )
        db.set_route_mode(self.route_id, "active")
        self.pulls = pulls
        self.link = link
        self.window_open = True
        self.vmids = vmids
        for vmid in vmids:
            self.src.add_snapshot("nas-a", "vm", str(vmid), NOW - timedelta(days=1), verified="ok", encrypted=True)
        self.notified: list[tuple[str, str, str]] = []
        patch = mock.patch.object(notifications, "notify_conductor", side_effect=self._notify)
        patch.start()
        monkeypatch.setattr(self, "_patch", patch, raising=False)
        self._record_failures = 0
        self._real_record = db.record_own_task
        monkeypatch.setattr(db, "record_own_task", self._record)

    def close(self) -> None:
        self._patch.stop()
        # The stage-4 tables are keyed by route id only: leave nothing for a later test's route 1.
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_route_jobs, conductor_pull_slots RESTART IDENTITY")
            conn.commit()

    def _notify(self, kind: str, subject: str, detail: str = "", **_kw: Any) -> None:
        self.notified.append((kind, subject, detail))

    def _register(self, name: str, host: str) -> dict[str, Any]:
        db.upsert_pbs_connection(
            self.cid if hasattr(self, "cid") else None,
            {"name": name, "api_url": f"https://{host}:8007", "api_token_id": TOKEN, "api_token_secret": "s"},
        )
        return next(c for c in db.list_pbs_connections(self.cid) if c["name"] == name)

    def _record(self, **kw: Any) -> int:
        if self._record_failures:
            self._record_failures -= 1
            raise RuntimeError("database gone for a moment")
        return self._real_record(**kw)

    def fail_next_record(self) -> None:
        self._record_failures = 1

    # --- the observation ---

    def _snaps(self, fake: FakePbs, host: str, store: str) -> dict[tuple, tuple[Snap, ...]]:
        out: dict[tuple, list[Snap]] = {}
        for s in fake.datastores[store]["snapshots"]:
            when = datetime.fromtimestamp(s["backup-time"], UTC)
            verified = when if (s.get("verification") or {}).get("state") == "ok" and host == SRC else None
            encrypted = any(f.get("crypt-mode") == "encrypt" for f in s["files"])
            key = (host, store, s["ns"], f"{s['backup-type']}/{s['backup-id']}")
            out.setdefault(key, []).append(Snap(when, when, verified, encrypted, protected=s["protected"]))
        return {k: tuple(sorted(v, key=lambda x: x.time)) for k, v in out.items()}

    def state(self, now: datetime) -> State:
        own = db.list_own_tasks(now - timedelta(days=35))
        mine = {t["upid"] for t in own if t["upid"] and not observer.lost_task(t)}
        tasks = []
        for host, conn in ((SRC, self.src_conn), (DST, self.dst_conn)):
            for t in fetch_running_tasks(dict(conn)):
                src = (SRC, "nas-a") if t["kind"] == "sync" else None
                tasks.append(
                    Task(
                        t["kind"],
                        (host, t["store"]),
                        t["ns"],
                        t["group"],
                        "",
                        src,
                        t["started"],
                        t["upid"] in mine,
                        upid=t["upid"],
                        job_id=t.get("job_id") or "",
                    )
                )
        # as the observer: an own task that ended but is not settled yet occupies its slot (v3.43.7/9, stage 4)
        unsettled, _groups = observer._unsettled_own(own, tasks, {SRC, DST}, set(), now)
        tasks += unsettled
        plan = GuestPlan(True, "pbs-berlin", "daily", self.route_id, "", None, None)
        guests = tuple(
            Guest(
                self.cid,
                vmid,
                f"vm/{vmid}",
                "pve1",
                plan,
                (SRC, "nas-a", "", f"vm/{vmid}"),
                (DST, "nas-off", "", f"vm/{vmid}"),
                self.route_id,
                600,
                3600,
                True,
                0,
                False,
            )
            for vmid in self.vmids
        )
        route = db.get_conductor_route(self.route_id)
        pause, stopped, maintenance = observer._switches(now)
        cluster_pause, cluster_stop = observer.cluster_switches(now)[0].get(self.cid, (None, False))  # stage 3
        stored = {(d["pbs_host"], d["store"]): d for d in db.list_conductor_datastores()}
        datastores = tuple(
            Datastore(
                key,
                (stored.get(key) or {}).get("mode", "off"),
                bool((stored.get(key) or {}).get("slow")),
                7,
                30,
                now - timedelta(days=1),
                True,
            )
            for key in ((SRC, "nas-a"), (DST, "nas-off"))
        )
        state = State(
            now=now,
            clusters=(
                Cluster(
                    self.cid,
                    "dry_run",
                    now - timedelta(hours=3),
                    now - timedelta(days=1),
                    cluster_pause,
                    self.cluster_stopped or cluster_stop,
                ),
            ),
            guests=guests,
            datastores=datastores,
            snaps={**self._snaps(self.src, SRC, "nas-a"), **self._snaps(self.dst, DST, "nas-off")},
            routes=(
                Route(
                    self.route_id,
                    (SRC, "nas-a", ""),
                    (DST, "nas-off", ""),
                    self.window_open,
                    now + timedelta(hours=8) if self.window_open else None,
                    CYCLE_START,
                    None,
                    mode=route["mode"],
                ),
            ),
            tasks=tuple(tasks),
            pbs_maintenance=maintenance,
            pulls_per_direction={SRC: self.pulls, DST: self.pulls},
            pulls_per_link={} if self.link is None else {DST: self.link},
            global_pause_until=pause,
            global_stopped=stopped,
        )
        return offsite_observe.apply(state, own, db.list_pull_slots(), frozenset({TOKEN}), now)

    cluster_stopped = False

    def tick(self, now: datetime = NOW) -> None:
        obs = observer.Observation(self.state(now))
        with mock.patch.object(engine.observer, "observe_full", return_value=obs):
            engine.tick(now, act=executor.act)

    # --- what happened ---

    def own(self) -> list[dict[str, Any]]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM conductor_tasks ORDER BY id")
            return [dict(r) for r in cur.fetchall()]

    def decisions(self) -> list[dict[str, Any]]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM conductor_decisions ORDER BY id")
            return [dict(r) for r in cur.fetchall()]

    def writes(self, fake: FakePbs | None = None) -> list[tuple[str, str, dict]]:
        return [c for c in (fake or self.dst).calls if c[0] != "GET"]

    def runs(self) -> list[tuple[str, str, dict]]:
        return [c for c in self.writes() if c[1].endswith("/run")]

    def running_pulls(self) -> list[dict[str, Any]]:
        return [t for t in self.dst.tasks if t["worker_type"] == "syncjob" and "endtime" not in t]

    def db_route(self) -> dict[str, Any]:
        return db.get_conductor_route(self.route_id)
