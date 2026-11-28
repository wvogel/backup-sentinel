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
        found = re.search(r'<a class="cluster-dryrun" href="([^"]*)">([^<]*)</a>', html)
        return None if found is None else f"{found.group(1)}|{found.group(2)}"

    def test_the_line_says_what_would_run_and_links_to_the_run_tab(self) -> None:
        self.assertEqual(self.line(self.start_page()), "/clusters/a#run|Dry run: would not start anything right now")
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
            "/clusters/a#run|Dry run: would now be running 2 backups and 1 sync",
        )

    def test_no_line_without_a_dry_run(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        self.assertIsNone(self.line(self.start_page()))
        self.assertNotIn("cluster-dryrun", self.start_page())

    def test_the_line_is_not_inside_the_row_link(self) -> None:
        html = self.start_page()
        row = re.search(r'<a class="hero-card cluster-row".*?</a>', html, re.S).group(0)
        self.assertNotIn("cluster-dryrun", row)  # a link inside a link is not HTML
        self.assertIn('class="cluster-item"', html)

    def test_one_grouped_query_for_all_clusters(self) -> None:
        db.create_cluster("B", "b", "https://pve-b.example.de:8006", "secret")
        db.set_conductor_cluster(db.get_cluster_by_slug("b")["id"], mode="dry_run")
        with mock.patch("app.db_conductor.connect", wraps=db.connect) as connect:
            counts = db.dry_run_running_counts(self.now)
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(len(counts), 2)


if __name__ == "__main__":
    unittest.main()
