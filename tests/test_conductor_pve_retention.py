"""Task 9d: "In PVE abstellen" - the service behind the two routes (app.services.conductor.pve_retention): it
remembers the original before the write, keeps the FIRST original when a human switched it on again, stores the
read-back at once, restores both ways, reads the token's rights (cached), says the consequence in numbers and
lists the rows at a datastore's hand-back. Against tests/fake_pve.py (gated: database tests truncate tables)."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import pytest
from fake_pve import FakePve

from app import db
from app.i18n import set_language
from app.services import proxmox
from app.services.api_client import APIError
from app.services.conductor import pve_prune, pve_retention

HOST, STORE = "pbs-frankfurt.example.com", "nas-a"
PVE_HOST = "pve-berlin.example.de"
ADMIN = "alice@example.com"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def setUpModule() -> None:
    db.init_db()


class PveRetentionCase(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def _monkeypatch(self, monkeypatch):
        self.monkeypatch = monkeypatch

    def setUp(self) -> None:
        set_language("de")
        self.addCleanup(set_language, "de")
        pve_retention.reset_rights()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, scheduled_jobs, conductor_datastore, conductor_namespace, conductor_route,"
                " conductor_pbs, conductor_takeover RESTART IDENTITY CASCADE"
            )
            cur.execute("SELECT coalesce(max(id), 0) AS n FROM settings_audit_log")
            self.audit_start = cur.fetchone()["n"]
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", f"https://{PVE_HOST}:8006", "secret")
        db.finalize_cluster_registration(
            {"cluster_slug": "pve-berlin", "api_user": "backup-sentinel@pve", "token_id": "pve-berlin-collector",
             "token_secret": "s3cret", "fingerprint": "x"}
        )  # fmt: skip
        self.cluster = db.get_cluster_by_slug("pve-berlin")
        self.cid = self.cluster["id"]
        with db.connect() as conn, conn.cursor() as cur:
            for vmid in (100, 101, 102):
                cur.execute(
                    "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'n1', %s, %s, 'daily')",
                    (self.cid, vmid, f"vm{vmid}"),
                )
            conn.commit()
        db.upsert_pbs_connection(
            self.cid,
            {"name": "pbs-frankfurt", "api_url": f"https://{HOST}:8007", "api_token_id": "t", "api_token_secret": "s"},
        )
        self.pid = db.list_pbs_connections(self.cid)[0]["id"]
        db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-a", "server": HOST, "fingerprint": "x", "datastore": STORE, "namespace": "berlin",
              "pbs_id": self.pid}],
        )  # fmt: skip
        self.stored_storage("keep-daily=7,keep-last=3")
        self.stored_jobs(job2="keep-weekly=4")
        self.fake = FakePve(PVE_HOST)
        self.fake.add_storage("pbs-a", "pbs", datastore=STORE, **{"prune-backups": "keep-daily=7,keep-last=3"})
        self.fake.add_job("backup-1", storage="pbs-a", schedule="21:00", vmid="100,101")
        self.fake.add_job(
            "backup-2", storage="pbs-a", schedule="22:00", vmid="102", **{"prune-backups": "keep-weekly=4"}
        )
        self.fake.patch(self.monkeypatch)

    # ----- helpers ---------------------------------------------------------------------

    def stored_storage(self, text: str) -> None:
        db.replace_pve_storages(
            self.cid,
            proxmox.pve_storages([{"storage": "pbs-a", "type": "pbs", "content": "backup", "prune-backups": text}]),
        )

    def stored_jobs(self, job2: str | None) -> None:
        rows = []
        for job_id, vmids, prune in (("backup-1", [100, 101], None), ("backup-2", [102], job2)):
            # As the sync stores it: PVE answers a job's prune-backups as a JSON object with string values.
            obj = dict(p.split("=", 1) for p in prune.split(",")) if prune else None
            raw = {"id": job_id, "storage": "pbs-a", "schedule": "21:00", **({"prune-backups": obj} if obj else {})}
            rows.append({"kind": "backup", "job_id": job_id, "storage": "pbs-a", "schedule": "21:00",
                         "enabled": True, "comment": "", "node": "", "vmids": vmids, "raw": raw})  # fmt: skip
        db.replace_scheduled_jobs(("cluster", self.cid), rows)

    def synced(self, at: datetime) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE clusters SET last_pve_sync_success_at = %s WHERE id = %s", (at, self.cid))
            conn.commit()
        self.cluster = db.get_cluster_by_slug("pve-berlin")

    def pbs_job(self, **keep) -> None:
        raw = {"id": "daily-prune", "store": STORE, "schedule": "0:30", **keep}
        db.replace_scheduled_jobs(
            ("pbs", self.pid),
            [{"kind": "prune", "job_id": "daily-prune", "store": STORE, "ns": "", "schedule": "0:30",
              "enabled": True, "comment": "", "raw": raw}],
            kinds={"prune"},
        )  # fmt: skip

    def audit(self, event: str) -> list[dict]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM settings_audit_log WHERE key = %s AND id > %s ORDER BY id", (event, self.audit_start)
            )
            return [dict(r) for r in cur.fetchall()]

    def entry(self, kind: str, ident: str):
        return next(e for e in pve_prune.entries(self.cid) if (e.kind, e.ident) == (kind, ident))

    def stored_value(self) -> str:
        return db.list_pve_storages(self.cid)[0]["prune_backups"]

    # ----- switching off --------------------------------------------------------------

    def test_switch_off_remembers_before_writing_and_stores_the_read_back(self) -> None:
        real = db.remember_pve_retention
        writes_when_remembered = []

        def remember(*args, **kw):
            writes_when_remembered.append(len(self.fake.writes()))
            return real(*args, **kw)

        with mock.patch.object(db, "remember_pve_retention", side_effect=remember):
            outcome = pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        self.assertEqual(outcome.code, "off")
        self.assertEqual(writes_when_remembered, [0])
        self.assertEqual(
            self.fake.writes(),
            [("PUT", "/storage/pbs-a", {"prune-backups": "keep-all=1", "digest": mock.ANY})],
        )
        (row,) = db.list_pve_retention(self.cid)
        self.assertEqual((row["kind"], row["job_id"], row["cluster_id"]), ("pve_retention", "storage:pbs-a", self.cid))
        self.assertEqual((row["pbs_host"], row["store"]), ("", ""))
        self.assertEqual(row["original"]["prune_backups"], "keep-last=3,keep-daily=7")  # canonical
        self.assertEqual(row["original"]["raw"], "keep-daily=7,keep-last=3")  # as PVE answered it
        self.assertEqual(row["original"]["object_kind"], "storage")
        self.assertEqual(row["original"]["by"], ADMIN)
        self.assertEqual(self.stored_value(), "keep-all=1")  # at once, not after the next sync
        self.assertNotIn(("storage", "pbs-a"), {(e.kind, e.ident) for e in pve_prune.entries(self.cid)})
        self.assertEqual(db.list_takeover(HOST, STORE), [])  # no datastore row
        self.assertNotIn(row["id"], [r["id"] for r in db.list_open_takeovers()])
        (entry,) = self.audit("conductor.pve_retention_off")
        self.assertEqual(entry["actor"], ADMIN)
        self.assertIn("pve-berlin", entry["old_value"])
        self.assertIn("keep-last=3,keep-daily=7 -> keep-all=1", entry["new_value"])

    def test_a_job_is_switched_off_explicitly_and_stays_out_of_the_storage(self) -> None:
        outcome = pve_retention.switch_off(self.cluster, "job", "backup-2", ADMIN, NOW)
        self.assertEqual(outcome.code, "off")
        self.assertEqual(self.fake.writes(), [("PUT", "/cluster/backup/backup-2", {"prune-backups": "keep-all=1"})])
        job = next(j for j in db.list_scheduled_jobs(self.cid) if j["job_id"] == "backup-2")
        self.assertEqual(job["raw"]["prune-backups"], "keep-all=1")
        (row,) = db.list_pve_retention(self.cid)
        self.assertEqual(row["original"]["prune_backups"], "keep-weekly=4")
        self.assertEqual(row["original"]["raw"], {"keep-weekly": "4"})  # a job's value comes as an object
        storage = self.entry("storage", "pbs-a")
        self.assertEqual([v for v, _ in storage.guests], [100, 101])  # 102 keeps everything now, by its job

    def test_a_human_switching_it_on_again_makes_the_latest_value_the_one_to_restore(self) -> None:
        pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        # a human sets it in PVE again; the next sync stores it
        self.fake.storages["pbs-a"]["prune-backups"] = "keep-last=5"
        self.stored_storage("keep-last=5")
        self.synced(NOW + timedelta(hours=1))
        card = pve_retention.cards(self.cluster, pve_prune.entries(self.cid))[("storage", "pbs-a")]
        self.assertEqual(card["state"], "re_enabled")
        self.assertIn("wurde in PVE wieder eingeschaltet (von Backup Sentinel abgestellt am 29.11.2026", card["text"])
        first = db.list_pve_retention(self.cid)[0]["id"]
        outcome = pve_retention.switch_off(
            self.cluster, "storage", "pbs-a", "dave@example.com", NOW + timedelta(hours=2)
        )
        self.assertEqual(outcome.code, "off")
        (row,) = db.list_pve_retention(self.cid)
        self.assertEqual(row["id"], first)
        # the value the human set last comes back on a restore (read just before this write), not the first
        self.assertEqual(row["original"]["prune_backups"], "keep-last=5")
        self.assertEqual(row["original"]["raw"], "keep-last=5")
        self.assertEqual(row["original"]["off_by"], "dave@example.com")
        self.assertEqual(self.fake.storages["pbs-a"]["prune-backups"], "keep-all=1")
        audit = self.audit("conductor.pve_retention_off")[-1]["new_value"]
        self.assertIn("keep-last=5 -> keep-all=1", audit)
        self.assertIn("remembered original replaced: keep-last=3,keep-daily=7 -> keep-last=5", audit)
        self.assertIn("keep-last=5", pve_retention.restore_confirm(row))
        # switching off again while it still shows Backup Sentinel's keep-all=1 never overwrites what is remembered
        again = pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW + timedelta(hours=3))
        self.assertNotEqual(again.code, "off")
        (row,) = db.list_pve_retention(self.cid)
        self.assertEqual(row["original"]["prune_backups"], "keep-last=5")

    def test_an_object_that_keeps_everything_already_says_so_and_leaves_the_box(self) -> None:
        # the stored value is stale: PVE keeps everything there already
        self.fake.storages["pbs-a"]["prune-backups"] = "keep-all=1"
        outcome = pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        self.assertEqual(outcome.code, "already")
        self.assertTrue(outcome.ok)
        self.assertEqual(self.fake.writes(), [])
        self.assertEqual(db.list_pve_retention(self.cid), [])
        self.assertEqual(self.stored_value(), "keep-all=1")
        self.assertNotIn(("storage", "pbs-a"), {(e.kind, e.ident) for e in pve_prune.entries(self.cid)})
        self.assertIn("schon alles", pve_retention.notice({"pve": "already", "pve_what": "storage:pbs-a"})["text"])

    def test_the_database_never_remembers_keep_all_over_a_remembered_value(self) -> None:
        row_id, created = db.remember_pve_retention(
            self.cid, "storage", "pbs-a", "keep-last=3", ADMIN, NOW, "keep-last=3"
        )
        self.assertTrue(created)
        same, created = db.remember_pve_retention(self.cid, "storage", "pbs-a", "keep-all=1", ADMIN, NOW, "keep-all=1")
        self.assertEqual((same, created), (row_id, False))
        self.assertEqual(db.get_takeover(row_id)["original"]["prune_backups"], "keep-last=3")

    def test_refused_by_pve_closes_a_row_made_for_it(self) -> None:
        self.fake.deny("/storage/pbs-a", "PUT")
        outcome = pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        self.assertEqual(outcome.code, "denied")
        self.assertEqual(db.list_pve_retention(self.cid), [])
        self.assertEqual(self.stored_value(), "keep-last=3,keep-daily=7")  # stored canonical (pve_write.canonical)
        self.assertIn("NOT changed", self.audit("conductor.pve_retention_off")[0]["new_value"])

    def test_an_unknown_outcome_keeps_the_row(self) -> None:
        self.fake.fail_next["PUT"] = APIError("PVE API request failed for PUT /storage/pbs-a: timed out")
        outcome = pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        self.assertEqual(outcome.code, "unknown")
        (row,) = db.list_pve_retention(self.cid)
        self.assertEqual(row["original"]["outcome"], "unknown")
        self.assertEqual(
            self.stored_value(), "keep-last=3,keep-daily=7"
        )  # stored canonical (pve_write.canonical)  # the next sync shows the truth
        card = pve_retention.cards(self.cluster, pve_prune.entries(self.cid))[("storage", "pbs-a")]
        self.assertEqual(card["state"], "pending")

    def test_a_digest_conflict_is_reported_as_such(self) -> None:
        digests = iter(["a" * 40, "b" * 40])
        with mock.patch.object(self.fake, "digest", side_effect=lambda: next(digests)):
            outcome = pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        self.assertEqual(outcome.code, "conflict")
        self.assertEqual(db.list_pve_retention(self.cid), [])

    def test_only_what_the_box_offers_is_sent(self) -> None:
        for kind, ident in (("storage", "pbs-z"), ("job", "backup-1"), ("node", "pbs-a")):
            with self.subTest(kind=kind, ident=ident):
                self.assertEqual(pve_retention.switch_off(self.cluster, kind, ident, ADMIN, NOW).code, "refused")
        self.assertEqual(self.fake.calls, [])

    def test_a_missing_right_sends_nothing(self) -> None:
        self.fake.permissions["/storage"] = {"Datastore.Audit": 1}
        outcome = pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        self.assertEqual(outcome.code, "denied")
        self.assertEqual(self.fake.writes(), [])

    # ----- task 9d fix round 1 -------------------------------------------------------------

    def test_a_job_write_also_needs_allocate_on_the_jobs_storage(self) -> None:
        self.fake.permissions["/storage"] = {"Datastore.Audit": 1}  # Sys.Modify on / is there, the storage right not
        outcome = pve_retention.switch_off(self.cluster, "job", "backup-2", ADMIN, NOW)
        self.assertEqual(outcome.code, "denied")
        self.assertIn("Datastore.Allocate auf /storage/pbs-a", outcome.detail)
        self.assertEqual(self.fake.writes(), [])

    def test_a_legacy_cron_job_is_refused_with_its_own_notice(self) -> None:
        self.fake.jobs["backup-2"]["_legacy"] = True
        del self.fake.jobs["backup-2"]["type"]
        outcome = pve_retention.switch_off(self.cluster, "job", "backup-2", ADMIN, NOW)
        self.assertEqual(outcome.code, "legacy")
        self.assertEqual(db.list_pve_retention(self.cid), [])  # the row made for it is closed
        self.assertIn("älterer Job (vzdump.cron): bitte in PVE selbst umstellen",
                      pve_retention.notice({"pve": "legacy", "pve_what": "job:backup-2"})["text"])  # fmt: skip

    def test_a_storage_with_the_legacy_maxfiles_has_its_button_disabled_with_the_true_reason(self) -> None:
        db.replace_pve_storages(
            self.cid, proxmox.pve_storages([{"storage": "pbs-a", "type": "pbs", "content": "backup", "maxfiles": 4}])
        )
        card = pve_retention.cards(self.cluster, pve_prune.entries(self.cid))[("storage", "pbs-a")]
        self.assertEqual(card["reason"], "alte maxfiles-Einstellung – in PVE von Hand umstellen")
        self.fake.storages["pbs-a"] = {"type": "pbs", "content": "backup", "datastore": STORE, "maxfiles": 4}
        outcome = pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        self.assertNotEqual(outcome.code, "ok")  # the writer's refusal stays
        self.assertEqual([m for m, _p, _d in self.fake.calls if m != "GET"], [])

    def test_a_storage_with_both_prune_backups_and_maxfiles_is_refused_with_the_true_reason(self) -> None:
        # the stored data shows only prune-backups (offered); PVE's own read shows maxfiles as well
        self.fake.storages["pbs-a"]["maxfiles"] = 4
        outcome = pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        self.assertEqual(outcome.code, "maxfiles")
        self.assertEqual([m for m, _p, _d in self.fake.calls if m != "GET"], [])
        self.assertEqual(db.list_pve_retention(self.cid), [])
        text = pve_retention.notice({"pve": "maxfiles", "pve_what": "storage:pbs-a"})["text"]
        self.assertIn("alte maxfiles-Einstellung – in PVE von Hand umstellen", text)
        self.assertNotIn("neu laden", text)

    def test_a_backup_job_with_maxfiles_is_refused_and_its_card_disabled(self) -> None:
        db.replace_scheduled_jobs(
            ("cluster", self.cid),
            [{"kind": "backup", "job_id": "backup-2", "storage": "pbs-a", "schedule": "22:00", "enabled": True,
              "comment": "", "node": "", "vmids": [102],
              "raw": {"id": "backup-2", "type": "vzdump", "storage": "pbs-a", "maxfiles": "3"}}],
        )  # fmt: skip
        card = pve_retention.cards(self.cluster, pve_prune.entries(self.cid))[("job", "backup-2")]
        self.assertEqual(card["reason"], "alte maxfiles-Einstellung – in PVE von Hand umstellen")
        self.fake.jobs["backup-2"]["maxfiles"] = "3"
        outcome = pve_retention.switch_off(self.cluster, "job", "backup-2", ADMIN, NOW)
        self.assertEqual(outcome.code, "maxfiles")
        self.assertEqual([m for m, _p, _d in self.fake.calls if m != "GET"], [])

    def test_a_page_render_never_waits_on_pve_for_the_rights(self) -> None:
        self.fake.calls.clear()
        rights = pve_retention.rights(self.cluster, [("storage", "pbs-a")], cached_only=True)
        self.assertEqual(rights.reason("storage", "pbs-a"), "")  # the button is enabled
        self.assertEqual(rights.note("storage", "pbs-a"), "Rechte werden beim Klick geprüft.")
        pve_retention.wait_for_rights()  # the cache is filled in the background (single flight per cluster)
        self.assertTrue(any(path == "/access/permissions" for _m, path, _d in self.fake.calls))
        warm = pve_retention.rights(self.cluster, [("storage", "pbs-a")], cached_only=True)
        self.assertEqual((warm.reason("storage", "pbs-a"), warm.note("storage", "pbs-a")), ("", ""))

    def test_a_row_whose_object_is_gone_in_pve_is_closed_by_the_sync(self) -> None:
        pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        self.assertEqual(len(db.list_pve_retention(self.cid)), 1)
        db.replace_pve_storages(self.cid, [])  # the next sync: the storage no longer exists
        self.assertEqual(pve_retention.close_gone(self.cid, NOW), 1)
        self.assertEqual(db.list_pve_retention(self.cid), [])

    def test_restore_names_the_value_that_comes_back(self) -> None:
        pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        self.stored_storage("keep-all=1")
        (off,) = pve_retention.off_items(self.cluster, pve_prune.entries(self.cid))
        self.assertEqual(off["restore_confirm"], "Zurück kommt: keep-last=3,keep-daily=7.")
        (item,) = pve_retention.for_datastore(HOST, STORE)
        self.assertEqual(item["next"], "/clusters/pve-berlin#pve-prune")  # the box on the tab "Bereitschaft"
        self.assertEqual(item["restore_confirm"], off["restore_confirm"])

    def test_restoring_a_job_without_its_own_value_says_the_storage_rule_applies_again(self) -> None:
        self.fake.jobs["backup-1"]["prune-backups"] = "keep-last=1"
        self.stored_jobs(job2="keep-weekly=4")
        row_id, _ = db.remember_pve_retention(self.cid, "job", "backup-1", None, ADMIN, NOW, None)
        row = db.get_takeover(row_id)
        self.assertIn("gilt wieder die Regel des Storages", pve_retention.restore_confirm(row))

    # ----- restoring ---------------------------------------------------------------------

    def test_restore_puts_the_original_string_back(self) -> None:
        pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        (row,) = db.list_pve_retention(self.cid)
        self.fake.calls.clear()
        outcome = pve_retention.restore(row["id"], "dave@example.com", NOW + timedelta(hours=1))
        self.assertEqual(outcome.code, "restored")
        self.assertEqual(
            self.fake.writes(),
            [("PUT", "/storage/pbs-a", {"prune-backups": "keep-last=3,keep-daily=7", "digest": mock.ANY})],
        )
        self.assertEqual(db.list_pve_retention(self.cid), [])
        self.assertEqual(self.stored_value(), "keep-last=3,keep-daily=7")
        (entry,) = self.audit("conductor.pve_retention_restore")
        self.assertEqual(entry["actor"], "dave@example.com")
        self.assertIn("keep-all=1 -> keep-last=3,keep-daily=7", entry["new_value"])

    def test_restore_of_a_job_that_had_none_deletes_the_property(self) -> None:
        self.fake.jobs["backup-1"]["prune-backups"] = "keep-all=1"
        row_id, _ = db.remember_pve_retention(self.cid, "job", "backup-1", None, ADMIN, NOW)
        outcome = pve_retention.restore(row_id, ADMIN, NOW)
        self.assertEqual(outcome.code, "restored")
        self.assertEqual(self.fake.writes(), [("PUT", "/cluster/backup/backup-1", {"delete": "prune-backups"})])
        job = next(j for j in db.list_scheduled_jobs(self.cid) if j["job_id"] == "backup-1")
        self.assertNotIn("prune-backups", job["raw"])
        self.assertIn(
            "keep-all=1 -> (none: the storage's rule applies)",
            self.audit("conductor.pve_retention_restore")[0]["new_value"],
        )

    def test_restore_does_not_overwrite_a_human_change(self) -> None:
        pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        self.fake.storages["pbs-a"]["prune-backups"] = "keep-last=5"
        (row,) = db.list_pve_retention(self.cid)
        self.fake.calls.clear()
        outcome = pve_retention.restore(row["id"], ADMIN, NOW)
        self.assertEqual(outcome.code, "changed")
        self.assertEqual(self.fake.writes(), [])
        self.assertEqual(len(db.list_pve_retention(self.cid)), 1)

    def test_restore_of_an_unknown_or_closed_row_is_refused(self) -> None:
        self.assertEqual(pve_retention.restore(999, ADMIN, NOW).code, "refused")
        other = db.remember_takeover(HOST, STORE, "prune_job", "daily-prune", {}, NOW)
        self.assertEqual(pve_retention.restore(other, ADMIN, NOW).code, "refused")
        self.assertEqual(self.fake.calls, [])

    # ----- rights -----------------------------------------------------------------------

    def test_rights_name_what_is_missing_and_are_cached(self) -> None:
        rights = pve_retention.rights(self.cluster, [("storage", "pbs-a"), ("job", "backup-2")])
        self.assertEqual(rights.reason("storage", "pbs-a"), "")
        self.assertEqual(rights.reason("job", "backup-2"), "")
        asked = len(self.fake.calls)
        pve_retention.rights(self.cluster, [("storage", "pbs-a"), ("job", "backup-2")])
        self.assertEqual(len(self.fake.calls), asked)  # within a minute: not asked again
        pve_retention.reset_rights()
        self.fake.permissions = {"/": {"Sys.Audit": 1}}
        rights = pve_retention.rights(self.cluster, [("storage", "pbs-a"), ("job", "backup-2")])
        self.assertEqual(
            rights.reason("storage", "pbs-a"),
            "Dem Backup-Sentinel-Token fehlt Datastore.Allocate auf /storage – proxmox-bootstrap.sh --conductor",
        )
        self.assertEqual(
            rights.reason("job", "backup-2"),
            "Dem Backup-Sentinel-Token fehlt Sys.Modify auf / – proxmox-bootstrap.sh --conductor",
        )

    def test_rights_that_cannot_be_read_disable_the_button_too(self) -> None:
        self.fake.deny("/access")
        rights = pve_retention.rights(self.cluster, [("storage", "pbs-a")])
        self.assertIn("Rechte des Backup-Sentinel-Tokens nicht lesbar", rights.reason("storage", "pbs-a"))

    # ----- the confirm box: before / after ---------------------------------------------

    def test_the_consequence_has_before_after_and_the_more_space_warning(self) -> None:
        # PVE keeps the newest one only; the PBS job alone keeps a month: afterwards more stay
        self.stored_storage("keep-last=1")
        self.pbs_job(**{"keep-daily": 30})
        (line,) = pve_retention.consequence(self.entry("storage", "pbs-a"), NOW)
        self.assertEqual(line["cadence"], "daily")
        self.assertLessEqual(line["before"], 1)
        self.assertEqual(line["after"], 30)  # a single rule alone
        self.assertIn("danach gilt nur noch: PBS-Prune-Job daily-prune (tägliche 30)", line["text"])
        self.assertIn(f"es bleiben 30 statt {line['before']} Sicherungen (bis ", line["text"])
        self.assertTrue(line["more"])
        self.assertIn("braucht mehr Platz", line["warning"])
        self.assertFalse(line["nothing"])

    def test_through_one_function(self) -> None:
        self.stored_storage("keep-last=1")
        self.pbs_job(**{"keep-daily": 30})
        real = pve_retention.before_after
        with mock.patch.object(pve_retention, "before_after", side_effect=real) as seen:
            pve_retention.consequence(self.entry("storage", "pbs-a"), NOW)
        ((args, _kw),) = [(c.args, c.kwargs) for c in seen.call_args_list]
        self.assertEqual(args[0], [{"keep-last": 1}, {"keep-daily": 30}])
        self.assertEqual(args[1], {"keep-last": 1})

    def test_when_no_rule_prunes_afterwards_it_says_so(self) -> None:
        (line,) = pve_retention.consequence(self.entry("storage", "pbs-a"), NOW)
        self.assertIsNone(line["after"])
        self.assertTrue(line["nothing"])
        self.assertIn("danach prunt dort nichts mehr", line["warning"])

    def test_sentinel_counts_only_where_it_prunes(self) -> None:
        self.stored_storage("keep-last=3")
        db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        db.set_conductor_namespace(HOST, STORE, "berlin", {"keep-last": 3}, {"keep-last": 3}, no_prune=False)
        (line,) = pve_retention.consequence(self.entry("storage", "pbs-a"), NOW)
        self.assertIsNone(line["after"])  # a dry run prunes nothing
        self.assertIn("Dry-Run", line["dry_run"])
        db.set_conductor_datastore(HOST, STORE, mode="active")
        (line,) = pve_retention.consequence(self.entry("storage", "pbs-a"), NOW)
        self.assertEqual(line["before"], line["after"])  # the same rule: the same
        self.assertIn("danach gilt nur noch: Backup Sentinel (letzte 3)", line["text"])
        self.assertFalse(line["more"])
        self.assertEqual(line["warning"], "")

    # ----- the card states ------------------------------------------------------------

    def test_the_card_after_a_write_until_and_after_the_sync(self) -> None:
        self.synced(NOW - timedelta(hours=1))
        card = pve_retention.cards(self.cluster, pve_prune.entries(self.cid))[("storage", "pbs-a")]
        self.assertEqual((card["state"], card["row_id"]), ("on", None))
        pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        (off,) = pve_retention.off_items(self.cluster, pve_prune.entries(self.cid))
        self.assertEqual(off["state"], "off_unconfirmed")
        self.assertIn("in PVE abgestellt am 29.11.2026 13:00 von alice@example.com", off["text"])
        self.assertIn("der nächste PVE-Sync bestätigt es", off["text"])
        self.synced(NOW + timedelta(hours=1))
        (off,) = pve_retention.off_items(self.cluster, pve_prune.entries(self.cid))
        self.assertEqual(off["state"], "off")
        self.assertNotIn("bestätigt es", off["text"])
        self.assertEqual(off["row_id"], db.list_pve_retention(self.cid)[0]["id"])

    # ----- hand back -----------------------------------------------------------------------

    def test_the_rows_of_clusters_backing_up_into_a_datastore(self) -> None:
        pve_retention.switch_off(self.cluster, "storage", "pbs-a", ADMIN, NOW)
        pve_retention.switch_off(self.cluster, "job", "backup-2", ADMIN, NOW)
        rows = pve_retention.for_datastore(HOST, STORE)
        self.assertEqual([r["label"] for r in rows], ["pve-berlin · Storage pbs-a", "pve-berlin · Backup-Job backup-2"])
        self.assertTrue(all(r["id"] for r in rows))
        self.assertIn("keep-last=3,keep-daily=7", rows[0]["original"])
        self.assertEqual(pve_retention.for_datastore(HOST, "nas-b"), [])

    def test_a_cluster_without_a_token_says_so(self) -> None:
        cluster = {**self.cluster, "token_secret": None}
        reason = pve_retention.rights(cluster, [("storage", "pbs-a")]).reason("storage", "pbs-a")
        self.assertIn("Kein PVE-Token hinterlegt", reason)
        self.assertEqual(self.fake.calls, [])
