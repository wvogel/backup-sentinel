"""One diagram line per route (v4.0.0 candidate): Backup Sentinel's own pull slot and emergency sync jobs never get
lines of their own; the line of a route Backup Sentinel pulls shows its own pulls. Pure, then one page render
(DB-gated). Neutral names only."""

import os
import re
import unittest
from datetime import UTC, datetime, timedelta

from app.services.conductor import offsite_ids, route_lines
from app.services.pbs_topology import build_topology

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
SRC, OFF = "pbs-a.example.de", "pbs-c.example.de"
ROUTE = {"id": 1, "src_host": SRC, "src_store": "store-a", "src_ns": "", "dst_host": OFF, "dst_store": "store-c",
         "dst_ns": "", "remote_name": "r", "mode": "active"}  # fmt: skip
HOSTS = {1: SRC, 2: OFF}
PULL = offsite_ids.pull_job_id(ROUTE, 0)
ESYNC = offsite_ids.emergency_sync_job_id(ROUTE)


def job(job_id, *, own=False, last=NOW - timedelta(hours=30), state="OK", schedule=""):
    return {"pbs_id": 2, "job_id": job_id, "direction": "pull", "store": "store-c", "ns": "", "remote_name": "r",
            "remote_host": SRC, "remote_fingerprint": "", "remote_store": "store-a", "remote_ns": "",
            "schedule": schedule, "last_run_state": state if last else "", "last_run_at": last, "next_run_at": None,
            "remote_pbs_id": 1, "running_since": None, "running_upid": None, "own": own}  # fmt: skip


def three():
    return [job("s-1", schedule=""), job(PULL, own=True, last=None), job(ESYNC, own=True, last=None, schedule="mon")]


def lines(jobs=None, *, pulls=None, recorded=frozenset(), routes=(ROUTE,)):
    return route_lines.one_line_per_route(three() if jobs is None else jobs, HOSTS, set(recorded), routes,
                                          pulls or {})  # fmt: skip


class RouteLines(unittest.TestCase):
    def test_a_taken_over_job_a_slot_job_and_the_emergency_job_are_one_line(self):
        (line,) = lines()
        self.assertEqual((line["job_id"], line["sentinel"]), ("s-1", True))
        self.assertNotIn("not_sentinel", line)

    def test_a_route_sentinel_knows_but_does_not_pull_is_the_exception(self):
        for mode in ("dry_run", "off"):
            (line,) = lines([job("s-1")], routes=({**ROUTE, "mode": mode},))
            self.assertEqual(line.get("not_sentinel"), mode)
            self.assertNotIn("sentinel", line)
        (plain,) = lines([job("s-1")], routes=())  # no route row: nothing to say
        self.assertNotIn("not_sentinel", plain)

    def test_an_idle_slot_job_without_namespaces_is_folded_into_its_routes_line(self):
        # seen live (v4.0.0): the taken-over job copies into a namespace, the idle slot job carries none yet
        taken = {**job("s-1"), "ns": "site-a"}
        slot = job(PULL, own=True, last=None)  # ns "" until Backup Sentinel prepares a pull
        route = {**ROUTE, "dst_ns": "site-a"}
        (line,) = lines([taken, slot], routes=(route,))
        self.assertEqual(line["job_id"], "s-1")

    def test_the_latest_of_the_jobs_last_run_and_sentinels_own_success_is_shown(self):
        ok = NOW - timedelta(hours=2)
        (line,) = lines(pulls={1: {"last_ok": ok}})
        self.assertEqual((line["last_run_at"], line["last_run_state"]), (ok, "OK"))
        (older,) = lines(pulls={1: {"last_ok": NOW - timedelta(days=5)}})
        self.assertEqual(older["last_run_at"], NOW - timedelta(hours=30))  # the job's run is the newer one

    def test_an_own_pull_failed_after_the_last_success_is_failed_with_its_time(self):
        failed = NOW - timedelta(hours=1)
        (line,) = lines(pulls={1: {"last_ok": NOW - timedelta(hours=3), "last_failed": failed}})
        self.assertEqual((line["last_run_at"], line["last_run_state"]), (failed, "error"))
        (still_ok,) = lines(pulls={1: {"last_ok": NOW - timedelta(hours=1), "last_failed": NOW - timedelta(hours=3)}})
        self.assertEqual(still_ok["last_run_state"], "OK")

    def test_an_open_own_pull_shows_the_line_running(self):
        since = NOW - timedelta(minutes=4)
        (line,) = lines(pulls={1: {"open_since": since, "open_upid": "UPID:pbs-c:sync"}})
        self.assertEqual((line["running_since"], line["running_upid"]), (since, "UPID:pbs-c:sync"))

    def test_a_route_with_only_own_jobs_keeps_one_line_the_slot_job(self):
        (line,) = lines([job(PULL, own=True, last=None), job(ESYNC, own=True, last=None)],
                        pulls={1: {"last_ok": NOW}})  # fmt: skip
        self.assertEqual((line["job_id"], line["last_run_state"]), (PULL, "OK"))

    def test_a_route_whose_other_jobs_were_deleted_keeps_its_line_through_the_emergency_job(self):
        # v4.25.0: the taken-over job is deleted, the slot job goes while idle - the emergency job is all that is left.
        (line,) = lines([job(ESYNC, own=True, last=None, schedule="mon")], pulls={1: {"last_ok": NOW}})
        self.assertEqual((line["job_id"], line["last_run_state"], line.get("sentinel")), (ESYNC, "OK", True))

    def test_an_id_alone_never_makes_a_job_sentinels(self):
        foreign = job(PULL, own=False)  # bs-pull-… without the mark and without Backup Sentinel's record of it
        self.assertEqual([j["job_id"] for j in lines([job("s-1"), foreign])], [PULL, "s-1"])
        # a row stored before the flag existed: its id AND Backup Sentinel's own record of exactly that job
        self.assertEqual([j["job_id"] for j in lines([job("s-1"), foreign], recorded={(OFF, PULL)})], ["s-1"])

    def test_a_route_not_active_keeps_its_jobs_last_run_and_no_sentinel_mark(self):
        (line,) = lines(routes=({**ROUTE, "mode": "dry_run"},), pulls={1: {"last_ok": NOW}})
        self.assertEqual((line["last_run_at"], line.get("sentinel")), (NOW - timedelta(hours=30), None))

    def test_the_diagram_draws_one_sync_edge(self):
        conns = [
            {"id": 1, "cluster_id": 10, "name": "pbs-a", "api_url": f"https://{SRC}:8007", "fingerprint": "AA",
             "namespace": ""},
            {"id": 2, "cluster_id": 10, "name": "pbs-c", "api_url": f"https://{OFF}:8007", "fingerprint": "CC",
             "namespace": ""},
        ]  # fmt: skip
        targets = [{"storage_id": "st-a", "server": SRC, "fingerprint": "AA", "datastore": "store-a", "namespace": ""}]
        for jobs, count in ((three(), 3), (lines(), 1)):
            topo = build_topology(10, targets, conns, jobs, [], now=NOW)
            self.assertEqual(len([e for e in topo["edges"] if e["kind"] == "sync"]), count)


@unittest.skipUnless(os.environ.get("BSENTINEL_DB_TESTS") == "1", "database test")
class RouteLinePage(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from app import db

        db.init_db()

    def test_the_cluster_page_shows_one_line_with_sentinels_pull(self) -> None:
        from conductor_page_fixture import ADMIN, ClusterPageCase

        from app import db
        from app.services import topology_store

        case = ClusterPageCase("run")
        case.setUp()
        self.addCleanup(case.doCleanups)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_tasks, conductor_route_jobs, conductor_pull_slots RESTART IDENTITY")
            conn.commit()
        db.upsert_pbs_connection(case.cid, {"name": "pbs-c", "api_url": f"https://{OFF}:8007", "api_token_id": "t",
                                            "api_token_secret": "s"})  # fmt: skip
        off_id = next(c["id"] for c in db.list_pbs_connections(case.cid) if c["name"] == "pbs-c")
        src_id = next(c["id"] for c in db.list_pbs_connections(case.cid) if c["name"] == "pbs-a")
        route = {**ROUTE, "id": case.route}
        pull, esync = offsite_ids.pull_job_id(route, 0), offsite_ids.emergency_sync_job_id(route)
        rows = [job("s-1"), job(pull, own=True, last=None), job(esync, own=True, last=None, schedule="mon")]
        db.replace_pbs_sync_jobs(off_id, [{**r, "remote_pbs_id": src_id} for r in rows])
        db.set_route_mode(case.route, "active")
        ok = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
        task_id = db.record_own_task(pbs_host=OFF, store="store-c", kind="sync", grp="vm/101", started_at=ok
                                     - timedelta(minutes=5), route_id=case.route, job_id=pull)  # fmt: skip
        db.finish_own_task(task_id, ended_at=ok, ok=True)
        topology_store.refresh_all()
        page = case.client.get("/clusters/a", headers=ADMIN).text
        sync_lines = re.findall(r'<div class="topo-sync topo-state-(\w+)"', page)
        self.assertEqual(sync_lines, ["ok"], sync_lines)
        # Backup Sentinel pulling is the norm: the line's tooltip names the route only
        (tip,) = re.findall(r'<div class="topo-sync [^>]*data-tooltip-title="([^"]*)"', page)
        self.assertEqual(tip, "Route ‖ pbs-a | store-a → pbs-c | store-c ‖ ")  # in the headline, not repeated below
        self.assertNotIn("Backup Sentinel", tip)
        self.assertNotIn(pull, page)
        self.assertNotIn(esync, page)
