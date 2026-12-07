"""An audit entry that cannot be written does not stop the action, but it is not lost silently either."""

import unittest
from unittest import mock

from app.web import routes_clusters


class AuditFailureTests(unittest.TestCase):
    def test_the_action_goes_through_and_the_failure_is_logged(self) -> None:
        cluster = {"id": 1, "slug": "pve-a", "report_since": None}
        with (
            mock.patch.object(routes_clusters.db, "get_cluster_by_slug", return_value=cluster),
            mock.patch.object(routes_clusters.db, "set_cluster_report_since") as stored,
            mock.patch.object(routes_clusters.db, "append_audit_event", side_effect=RuntimeError("database gone")),
            mock.patch.object(routes_clusters.report_archive, "request_archive_rebuild"),
            mock.patch.object(routes_clusters.sync_executor, "submit"),
            mock.patch.object(routes_clusters, "settings_actor", return_value="admin"),
            self.assertLogs(routes_clusters.logger, "WARNING") as logs,
        ):
            response = routes_clusters.update_report_since(mock.Mock(), "pve-a", "2026-10")
        self.assertEqual(response.status_code, 303)
        stored.assert_called_once()
        self.assertIn("An audit entry could not be written", logs.output[0])
        self.assertIn("database gone", logs.output[0])  # with the reason
