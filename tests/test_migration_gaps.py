"""The v4.0.0 candidate on a database of v3.44.0 (production): 32, 35 and 36 are recorded, 33 (hourly cadence)
and 38 (stage 5's decision days) are not. The runner keeps a SET of applied versions (`schema_migrations`), not a
counter, so a lower unapplied number still applies after higher ones (DB-gated: it drops and re-adds the
objects of 33 and 38)."""

import os
import unittest

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db, db_migrations


def setUpModule() -> None:
    db.init_db()


def _columns(table: str) -> set[str]:
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = %s", (table,))
        return {r["column_name"] for r in cur.fetchall()}


def _versions() -> set[int]:
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT version FROM schema_migrations")
        return {r["version"] for r in cur.fetchall()}


class MigrationGapTest(unittest.TestCase):
    def test_a_v3_44_0_database_gets_33_and_38_after_35_and_36(self) -> None:
        from app import db_core

        def fresh_pool() -> None:  # re-added columns sit at the end: the pooled connections' cached plans are stale
            if db_core._pool is not None:
                db_core._pool.close()
            db_core._pool = None

        self.addCleanup(fresh_pool)
        self.addCleanup(db.init_db)  # whatever happens: the schema is complete again for the other tests
        with db.connect() as conn, conn.cursor() as cur:  # the database as v3.44.0 left it
            cur.execute("DELETE FROM schema_migrations WHERE version IN (33, 38)")
            cur.execute("ALTER TABLE vms DROP COLUMN IF EXISTS missing_unconfirmed")
            for column in ("c_hourly_every", "c_hourly_nightly"):
                cur.execute(f"ALTER TABLE vm_policies DROP COLUMN IF EXISTS {column}")
            for column in ("hourly_start", "hourly_end"):
                cur.execute(f"ALTER TABLE conductor_cluster DROP COLUMN IF EXISTS {column}")
            cur.execute("DROP TABLE IF EXISTS conductor_decision_days")
            conn.commit()
        self.assertTrue({32, 35, 36} <= _versions())
        self.assertFalse({33, 38} & _versions())

        self.assertEqual(db_migrations.run_migrations(), [33, 38])  # numeric order, after 35/36 were recorded

        self.assertTrue({32, 33, 35, 36, 38} <= _versions())
        self.assertIn("missing_unconfirmed", _columns("vms"))
        self.assertTrue({"c_hourly_every", "c_hourly_nightly"} <= _columns("vm_policies"))
        self.assertTrue({"hourly_start", "hourly_end"} <= _columns("conductor_cluster"))
        self.assertIn("n", _columns("conductor_decision_days"))
        self.assertEqual(db_migrations.run_migrations(), [])  # and nothing twice

    def test_every_migration_number_is_unique(self) -> None:
        numbers = [v for v, _d, _s in db_migrations.MIGRATIONS]
        self.assertEqual(len(numbers), len(set(numbers)))
        self.assertEqual(numbers, sorted(numbers))
