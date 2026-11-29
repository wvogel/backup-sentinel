"""Stage 4 end to end: the real conductor tick (emergency prune push, emergency sync push, observer, planner,
dry run, executor with its offsite part) where every switch - the route's own one included - is in dry run.
Nothing but reads may reach PVE or either PBS (gated: TRUNCATEs tables)."""

import os
import unittest

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import test_conductor_dry_run_e2e as base

from app import db
from app.services.conductor import emergency_sync


class OffsiteDryRunWritesNothing(base.DryRunWritesNothing):
    def setUp(self) -> None:
        super().setUp()
        emergency_sync.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_route_jobs, conductor_pull_slots RESTART IDENTITY")
            conn.commit()
        (route,) = db.list_conductor_routes()
        db.set_route_mode(route["id"], "dry_run")
        # the route's old sync job: a takeover would switch it off; a dry run never touches it
        self.off.add_job("sync", "s-1234abcd-0001", store=base.OFF_STORE, remote="frankfurt", schedule="sat 18:15",
                         **{"remote-store": "nas-a", "owner": "root@pam"})  # fmt: skip

    def test_a_dry_run_route_sends_nothing_either(self) -> None:
        for minute in range(3):
            self.tick(base.NOW.replace(minute=minute))
        for name, fake in (("pve", self.pve), ("source PBS", self.src), ("offsite PBS", self.off)):
            self.assertEqual([c for c in fake.calls if c[0] != "GET"], [], name)
        self.assertEqual(db.list_pull_slots(), [])
        self.assertEqual(db.list_route_jobs(), [])
        self.assertEqual(self.off.jobs["sync"]["s-1234abcd-0001"]["schedule"], "sat 18:15")
