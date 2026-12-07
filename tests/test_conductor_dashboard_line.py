"""The dry run's line on the start page (gated: database tests truncate tables)."""

import os
import re
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_page_fixture import ClusterPageCase
from test_conductor_run_box import decision

from app import db
from app.services.conductor import timeline_view


def setUpModule() -> None:
    db.init_db()


class DashboardLineTest(ClusterPageCase):
    """One muted line per cluster in dry run on the start page, linked to its Run tab."""

    def setUp(self) -> None:
        super().setUp()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_decisions RESTART IDENTITY")
            conn.commit()
        self.now = datetime.now(UTC)
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import routes_dashboard

        app = FastAPI()
        app.include_router(routes_dashboard.router)
        self.dashboard = TestClient(app)

    def start_page(self) -> str:
        with mock.patch("app.web.routes_dashboard.cached_running_backups", return_value={}):
            response = self.dashboard.get("/")
        self.assertEqual(response.status_code, 200)
        return response.text

    def line(self, html: str) -> str | None:
        found = re.search(r'<p class="cluster-dryrun">([^<]*)</p>', html)
        return None if found is None else found.group(1)

    def test_the_line_says_what_would_run(self) -> None:
        self.assertEqual(
            self.line(self.start_page()), "Dry run: at the moment Backup Sentinel would not start anything."
        )
        running = (self.now - timedelta(minutes=5), self.now + timedelta(hours=1))
        db.insert_conductor_decisions(
            [
                decision(self.cid, "start_backup", *running),
                decision(self.cid, "start_backup", *running, grp="vm/101"),
                decision(self.cid, "start_sync", *running),
                decision(
                    self.cid, "start_backup", self.now - timedelta(hours=3), self.now - timedelta(hours=2)
                ),  # over
            ]
        )
        self.assertEqual(
            self.line(self.start_page()),
            "Dry run: Backup Sentinel would now be running 2 backups and 1 sync.",
        )

    def test_no_line_without_a_dry_run(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        self.assertIsNone(self.line(self.start_page()))
        self.assertNotIn("cluster-dryrun", self.start_page())

    def test_the_line_is_plain_text_inside_the_card_under_the_name(self) -> None:
        html = self.start_page()
        card = re.search(r'<a class="hero-card cluster-row".*?</a>', html, re.S).group(0)
        self.assertEqual(card.count("<a "), 1)  # the card is the one link; nothing nested
        self.assertLess(card.index("cluster-row-title"), card.index("cluster-dryrun"))
        self.assertLess(card.index("cluster-dryrun"), card.index("cluster-row-stats"))

    def test_datastore_duties_count_like_in_the_box(self) -> None:
        """A running verify has no cluster id; it still belongs to every cluster whose diagram shows its datastore."""
        run = (self.now - timedelta(minutes=5), self.now + timedelta(hours=1))
        db.insert_conductor_decisions([decision(None, "start_verify", *run, node="")])
        line = self.line(self.start_page())
        self.assertEqual(line, "Dry run: Backup Sentinel would now be running 1 verify.")
        from app.services.conductor import timeline_view

        box = timeline_view.load(db.get_cluster_by_slug("a"), self.now)
        self.assertEqual(box["headline"], "Backup Sentinel would now be running 1 verify.")  # the same sentence

    def test_a_cluster_with_only_a_datastore_in_dry_run_has_a_line(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        self.assertIsNone(self.line(self.start_page()))
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="dry_run")
        run = (self.now - timedelta(minutes=5), self.now + timedelta(hours=1))
        db.insert_conductor_decisions([decision(None, "start_gc", *run, node="", grp="")])
        self.assertEqual(self.line(self.start_page()), "Dry run: Backup Sentinel would now be running 1 GC.")

    def test_a_constant_number_of_queries_however_many_clusters(self) -> None:
        import sys

        def queries() -> int:
            count = 0
            real = db.connect

            def counting(*args, **kwargs):
                nonlocal count
                count += 1
                return real(*args, **kwargs)

            patches = [
                mock.patch.object(module, "connect", counting)
                for name, module in list(sys.modules.items())
                if name.startswith("app.") and getattr(module, "connect", None) is real
            ]
            for patch in patches:
                patch.start()
            try:
                timeline_view.counts_by_cluster(self.now)
            finally:
                for patch in patches:
                    patch.stop()
            return count

        before = queries()
        for slug in ("b", "c", "d"):
            db.create_cluster(slug.upper(), slug, f"https://pve-{slug}.example.de:8006", "secret")
            db.set_conductor_cluster(db.get_cluster_by_slug(slug)["id"], mode="dry_run")
        self.assertEqual(queries(), before)
        self.assertGreater(before, 0)
        self.assertEqual(len(timeline_view.counts_by_cluster(self.now)), 4)


if __name__ == "__main__":
    unittest.main()
