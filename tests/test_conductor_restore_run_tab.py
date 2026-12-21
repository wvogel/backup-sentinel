"""The restore lane on the Run tab (stage 5 in the v3.43.11 order): the lane and its decision rows sit in the
timeline box ("Ablauf"/timeline, id `dryrun`), and the boxes keep their order (gated: database tests truncate).
Neutral names only."""

import os
import unittest
from datetime import UTC, datetime, timedelta

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_page_fixture import ADMIN, ClusterPageCase
from test_cluster_tabs import panel

from app import db, db_restore
from app.services.conductor import observer, restore_gate

HOST = "pbs-a.example.de"


def setUpModule() -> None:
    db.init_db()


class RestoreLaneRunTabTest(ClusterPageCase):
    def setUp(self) -> None:
        super().setUp()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_decisions, conductor_tasks, restore_runs RESTART IDENTITY CASCADE")
            conn.commit()
        observer.reset()
        restore_gate.reset()
        self.now = datetime.now(UTC)

    def held(self) -> int:
        run_id = db_restore.create_run(self.ids[100], trigger="scheduled")
        at = self.now - timedelta(hours=1)
        db.insert_conductor_decisions(
            [
                {
                    "decided_at": at, "cluster_id": self.cid, "pbs_host": HOST, "store": "store-a", "ns": "",
                    "grp": "vm/100", "node": "", "kind": restore_gate.KIND, "reason": "restore_wait_gc",
                    "virtual_start": at, "virtual_end": at, "mode": "active", "upid": f"restore-run:{run_id}",
                    "route_id": None, "aborted_at": None, "ended": True, "src_host": "", "src_store": "",
                }
            ]
        )  # fmt: skip
        return run_id

    def test_the_restore_lane_and_its_rows_sit_in_the_timeline_box_in_the_new_order(self) -> None:
        db.set_conductor_cluster(self.cid, mode="active")
        db.set_conductor_datastore(HOST, "store-a", mode="active")
        self.held()
        run = panel(self.page(ADMIN), "run")
        order = ['class="sw-row', 'id="dryrun"']  # settings and operation (readiness, jobs) have tabs of their own
        positions = [run.index(marker) for marker in order]
        self.assertEqual(positions, sorted(positions))
        # the timeline box is a placeholder in the page, filled in place by the run fragment
        self.assertIn('data-run-fragment="/clusters/a/conductor/run-fragment"', run)
        response = self.client.get("/clusters/a/conductor/run-fragment", headers=ADMIN)
        self.assertEqual(response.status_code, 200)
        box = response.text
        self.assertTrue(box.lstrip().startswith('<fieldset class="dash-section rt-box" id="dryrun">'), box[:200])
        self.assertNotIn('data-lane="restore"', box)  # a held test is not drawn: only what ran has a lane
        self.assertIn("Restore test waits", box)  # its decision row in the same box
        self.assertIn("Held", box)


if __name__ == "__main__":
    unittest.main()
