import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from app.web import sync

CONN = {"id": 7, "name": "pbs-a"}


class RecordJobConfigsTests(unittest.TestCase):
    def _run(self, failed_kinds, last=None, unfinished=None):
        log: list[str] = []

        def fetch(conn, failed):
            failed.update(failed_kinds)
            return [{"kind": "verify", "job_id": "v1"}]

        with (
            mock.patch.object(sync, "fetch_pbs_job_configs", side_effect=fetch),
            mock.patch.object(sync, "fetch_pbs_task_history", return_value=[]) as history,
            mock.patch.object(sync, "db") as db,
        ):
            db.last_pbs_task_start.return_value = last
            db.oldest_unfinished_pbs_task_start.return_value = unfinished
            sync.record_job_configs(CONN, log)
        return db, history, log

    def test_failed_kinds_keep_their_rows(self) -> None:
        db, _history, log = self._run({"prune": "HTTP 403"})
        db.replace_scheduled_jobs.assert_called_once()
        self.assertEqual(db.replace_scheduled_jobs.call_args.kwargs["kinds"], {"verify", "sync", "gc"})
        self.assertEqual(len(log), 1)
        self.assertIn("prune", log[0])

    def test_since_is_eight_days_without_history(self) -> None:
        _db, history, _log = self._run({})
        since = history.call_args.args[1]
        self.assertAlmostEqual((datetime.now(UTC) - since).total_seconds(), 8 * 86400, delta=60)

    def test_since_follows_last_start_but_not_beyond_eight_days(self) -> None:
        now = datetime.now(UTC)
        _db, history, _ = self._run({}, last=now - timedelta(hours=2))
        self.assertAlmostEqual((now - history.call_args.args[1]).total_seconds(), 26 * 3600, delta=60)
        _db, history, _ = self._run({}, last=now - timedelta(days=30))
        self.assertAlmostEqual((now - history.call_args.args[1]).total_seconds(), 8 * 86400, delta=60)

    def test_since_reaches_back_to_an_unfinished_task(self) -> None:
        old = datetime.now(UTC) - timedelta(days=20)
        db, history, _ = self._run({}, last=datetime.now(UTC), unfinished=old)
        self.assertEqual(history.call_args.args[1], old)
        self.assertEqual(db.oldest_unfinished_pbs_task_start.call_args.args[0], 7)


if __name__ == "__main__":
    unittest.main()
