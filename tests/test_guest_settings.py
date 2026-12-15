"""A guest's backup settings in its expanded row (gated: database tests truncate tables)."""

import os
import re
import unittest

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_page_fixture import ADMIN, VIEWER, ClusterPageCase
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db
from app.db_migrations import MIGRATIONS
from app.i18n import set_language, t
from app.web import auth
from app.web.routes_conductor import router as conductor_router


def setUpModule() -> None:
    db.init_db()


def options(html: str, name: str) -> list[tuple[str, str, bool]]:
    """(value, text, selected) of the options of the select called `name`."""
    select = re.search(rf'<select name="{re.escape(name)}"[^>]*>(.*?)</select>', html, re.S).group(1)
    return [
        (m.group(1), re.sub(r"\s+", " ", m.group(3)).strip(), "selected" in m.group(2))
        for m in re.finditer(r'<option value="([^"]*)"([^>]*)>(.*?)</option>', select, re.S)
    ]


def storage(name: str, **fields) -> dict:
    return {
        "storage_id": name, "type": "zfspool", "content": ["images"], "nodes": [], "shared": False,
        "disabled": False, **fields,
    }  # fmt: skip


class GuestSettingsTestCase(ClusterPageCase):
    def setUp(self) -> None:
        super().setUp()
        # What the migration makes of the fixture's weekly guest: monitoring expects weekly, too.
        db.upsert_guest_conductor(self.ids[101], backup_policy_override="weekly")

    def fragment(self, vmid: int, headers: dict = ADMIN) -> str:
        response = self.client.get(f"/clusters/a/vms/{self.ids[vmid]}/backup-settings", headers=headers)
        self.assertEqual(response.status_code, 200)
        return response.text

    # --- the box for admins ---------------------------------------------------

    def test_the_form_holds_the_guests_stored_values_and_the_default_labels(self) -> None:
        db.set_conductor_cluster(self.cid, default_offsite_route=self.route)
        html = self.fragment(101)  # weekly, own route
        self.assertEqual(
            options(html, "target"),
            [
                ("default", "default (= pbs-a)", True),
                ("none", "no backup", False),
                ("storage:pbs-a", "pbs-a", False),
                ("storage:pbs-b", "pbs-b", False),
            ],
        )
        self.assertEqual(
            options(html, "offsite"),
            [
                ("default", "default (= pbs-a | store-a → pbs-c.example.de | store-c)", False),
                ("none", "none", False),
                (f"route:{self.route}", "pbs-a | store-a → pbs-c.example.de | store-c", True),
            ],
        )
        self.assertEqual([o for o in options(html, "cadence") if o[2]], [("weekly", "weekly", True)])
        self.assertEqual(
            [o[0] for o in options(html, "cadence")], ["inferred", "daily", "weekly", "hourly"]
        )  # always four
        self.assertEqual([o for o in options(self.fragment(102), "target") if o[2]], [("none", "no backup", True)])

    def test_one_form_posts_to_the_guests_route_for_this_guest_only(self) -> None:
        html = self.fragment(100)
        self.assertIn('action="/clusters/a/conductor/guests"', html)
        self.assertEqual(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', html), [
            ("vm_ids", str(self.ids[100])), ("open", str(self.ids[100])), ("retention_change", "1"),
            ("retention_offsite_change", "1"),
        ])  # fmt: skip
        self.assertEqual(html.count("<form"), 1)
        self.assertIn('<button type="submit" class="button-primary">Save</button>', html)
        self.assertNotIn("backup-policy", html)

    def test_an_untouched_guest_preselects_what_the_jobs_say(self) -> None:
        html = self.fragment(100)
        self.assertEqual(
            options(html, "cadence"),
            [
                ("inferred", "automatic (detected: daily)", True),
                ("daily", "daily", False),
                ("weekly", "weekly", False),
                ("hourly", "every N hours (daytime)", False),
            ],
        )
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vms SET backup_kind = 'weekly' WHERE vmid = 100")
            conn.commit()
        self.assertEqual(options(self.fragment(100), "cadence")[0], ("inferred", "automatic (detected: weekly)", True))

    def test_a_cadence_chosen_in_the_old_place_counts_as_own(self) -> None:
        # Monitoring's override alone (the migration copies it, but the form must not lose it either).
        db.upsert_guest_conductor(self.ids[100], backup_policy_override="weekly")
        options_ = options(self.fragment(100), "cadence")
        self.assertEqual([o for o in options_ if o[2]], [("weekly", "weekly", True)])
        self.assertIn("inferred", [o[0] for o in options_])  # the way back is always there

    def test_an_hourly_guest_shows_its_cadence_n_and_the_nightly_box(self) -> None:
        """Stage 3 (D1/D2): "hourly" selected, N selected, the box as stored; viewers read it in words."""
        db.upsert_guest_conductor(self.ids[100], c_cadence="hourly", c_hourly_every=4, c_hourly_nightly=False,
                                  backup_policy_override="daily")  # fmt: skip
        html = self.fragment(100)
        self.assertEqual([o for o in options(html, "cadence") if o[2]], [("hourly", "every N hours (daytime)", True)])
        self.assertEqual([o for o in options(html, "hourly_every") if o[2]], [("4", "every 4 h", True)])
        box = re.search(r'<input type="checkbox" name="hourly_nightly"[^>]*>', html).group(0)
        self.assertNotIn("checked", box)
        self.assertNotIn('class="conductor-hourly js-hourly" hidden', html)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", self.fragment(100, VIEWER))).strip()
        self.assertIn("Cadence: every 4 h in the day (not at night)", text)
        self.assertIn('class="conductor-hourly js-hourly" hidden', self.fragment(103))  # not hourly: hidden

    def test_saving_an_untouched_form_pins_nothing(self) -> None:
        html = self.fragment(100)
        data = {
            "vm_ids": str(self.ids[100]), "open": str(self.ids[100]), "retention_change": "1",
            **{name: next(v for v, _, selected in options(html, name) if selected) for name in ("target", "cadence", "offsite", "fleecing")},
        }  # fmt: skip
        self.assertEqual(data["cadence"], "inferred")
        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(conductor_router)
        response = TestClient(app, follow_redirects=False).post(
            "/clusters/a/conductor/guests", data=data, headers=ADMIN
        )
        self.assertEqual(response.status_code, 303)
        policy = db.get_guest_conductor(self.ids[100])
        self.assertEqual((policy["c_cadence"], policy["backup_policy_override"]), ("daily", None))
        self.assertEqual((policy["c_backup"], policy["c_offsite"], policy["c_fleecing"]), ("default", "default", None))

    def test_there_is_no_backup_frequency_select_any_more(self) -> None:
        html = self.page(ADMIN)
        for text in ("backup_policy_override", "vm-backup-freq", "backup-policy", "Backup frequency</span>"):
            self.assertNotIn(text, html)
        for vmid in (100, 101):
            for headers in (ADMIN, VIEWER):
                self.assertNotIn("backup_policy_override", self.fragment(vmid, headers))

    def test_the_retention_row_has_its_header_once_and_the_greys_of_this_guest(self) -> None:
        db.set_conductor_namespace("pbs-a.example.de", "store-a", "", {"keep-daily": 14}, None)
        db.upsert_guest_conductor(self.ids[101], c_retention={"keep-weekly": 9})
        html = self.fragment(100)
        inputs = re.findall(r'<input type="number"[^>]*name="(keep-[a-z]+)"([^>]*)>', html)
        self.assertEqual(
            [n for n, _ in inputs],
            ["keep-last", "keep-hourly", "keep-daily", "keep-weekly", "keep-monthly", "keep-yearly"],
        )
        self.assertEqual(html.count('class="conductor-keep"'), 2)  # the backup target's row and the offsite copy's
        grey = {n: re.search(r'placeholder="([^"]*)"', a).group(1) if "placeholder" in a else None for n, a in inputs}
        self.assertEqual(grey, {"keep-last": None, "keep-hourly": None, "keep-daily": "14", "keep-weekly": None,
                                "keep-monthly": None, "keep-yearly": None})  # fmt: skip
        own = self.fragment(101)  # an own retention replaces the default whole: its value, nothing in grey
        self.assertIn('name="keep-weekly" data-key="keep-weekly" value="9">', own)
        self.assertIn('name="keep-monthly" data-key="keep-monthly">', own)
        self.assertNotIn("placeholder=", re.search(r'<div class="conductor-keep">.*?</div>', own, re.S).group(0))

    def test_a_target_namespace_set_to_do_not_prune_locks_the_fields_and_keeps_the_greys(self) -> None:
        db.set_conductor_namespace("pbs-a.example.de", "store-a", "", {"keep-daily": 14}, None, no_prune=True)
        self.addCleanup(db.set_conductor_namespace, "pbs-a.example.de", "store-a", "", None, None, no_prune=False)
        html = self.fragment(100)
        row = re.search(r'<div class="conductor-keep is-locked">.*?</div>', html, re.S).group(0)
        self.assertIn('placeholder="14"', row)  # what would apply without "do not prune"
        self.assertEqual(row.count(" readonly"), 6)  # read-only: still sent, so saving changes nothing
        self.assertRegex(html, r'<p class="conductor-hint conductor-keep-noprune js-keep-noprune">')

    # --- the offsite copy's retention -----------------------------------------

    def offsite_row(self, html: str) -> tuple[str, dict[str, str | None]]:
        """(the opening tag of the offsite box, keep option -> the rest of its input tag) of the offsite row."""
        box = re.search(r'<div class="conductor-keep-offsite js-keep-offsite"[^>]*>', html).group(0)
        inputs = re.findall(r'<input type="number"[^>]*name="offsite\.(keep-[a-z]+)"([^>]*)>', html)
        return box, dict(inputs)

    def test_the_offsite_row_shows_the_default_of_the_copys_namespace_in_grey(self) -> None:
        import json
        from html import unescape

        db.set_conductor_namespace("pbs-c.example.de", "store-c", "", {"keep-last": 3}, None)
        html = self.fragment(101)  # copied by the route
        box, inputs = self.offsite_row(html)
        self.assertNotIn("hidden", box)
        self.assertEqual(list(inputs), ["keep-last", "keep-hourly", "keep-daily", "keep-weekly", "keep-monthly",
                                        "keep-yearly"])  # fmt: skip
        self.assertIn('placeholder="3"', inputs["keep-last"])
        self.assertIn(f'title="{t("conductor.src_namespace")}"', inputs["keep-last"])
        self.assertNotIn("placeholder", inputs["keep-daily"])
        data = json.loads(unescape(re.search(r'data-retention-offsite="([^"]*)"', html).group(1)))
        entry = data[str(self.route)]["pbs-a"]
        self.assertEqual((entry["keep"], entry["no_prune"]), ({"keep-last": 3}, False))
        self.assertEqual(entry["place"], "pbs-c.example.de | store-c")
        self.assertNotIn("pbs-b", data[str(self.route)])  # the route does not copy that storage's datastore

    def test_the_guests_own_offsite_retention_is_its_own_value(self) -> None:
        db.upsert_guest_conductor(self.ids[101], c_retention_offsite={"keep-last": 2, "keep-monthly": 12})
        _, inputs = self.offsite_row(self.fragment(101))
        self.assertIn('value="2"', inputs["keep-last"])
        self.assertIn('value="12"', inputs["keep-monthly"])
        self.assertFalse(any("placeholder" in rest for rest in inputs.values()))  # an own retention replaces whole

    def test_a_guest_without_an_offsite_copy_has_the_offsite_row_hidden(self) -> None:
        box, _ = self.offsite_row(self.fragment(100))
        self.assertIn(" hidden", box)
        db.set_conductor_cluster(self.cid, default_offsite_route=self.route)
        box, _ = self.offsite_row(self.fragment(100))  # the cluster's default route copies it now
        self.assertNotIn("hidden", box)
        self.assertIn(f'data-default-route="{self.route}"', self.fragment(100))

    def test_do_not_prune_on_the_copys_namespace_locks_the_offsite_row(self) -> None:
        db.set_conductor_namespace("pbs-c.example.de", "store-c", "", {"keep-last": 3}, None, no_prune=True)
        html = self.fragment(101)
        row = re.search(r'<div class="conductor-keep is-locked" data-keep="offsite">.*?</div>', html, re.S).group(0)
        self.assertIn('placeholder="3"', row)
        self.assertEqual(row.count(" readonly"), 6)
        self.assertNotIn('class="conductor-keep is-locked">', html)  # the backup target's row stays open

    def test_the_form_carries_the_numbers_the_greys_follow_the_choices_with(self) -> None:
        import json
        from html import unescape

        html = self.fragment(100)
        data = json.loads(unescape(re.search(r'data-retention="([^"]*)"', html).group(1)))
        self.assertEqual(data["pbs-b"]["weekly"]["keep"], {"keep-weekly": 5, "keep-monthly": 6})
        self.assertEqual(data[""]["daily"]["keep"], {"keep-daily": 30, "keep-monthly": 6})
        self.assertEqual(data[""]["daily"]["source"], "built-in default")  # and where it comes from
        self.assertIn('data-default-storage="pbs-a"', html)
        self.assertIn('data-kind="daily"', html)  # what "detected" means for the greys

    def test_the_greys_follow_the_chain_and_say_where_they_come_from(self) -> None:
        import json
        from html import unescape

        from app.i18n import t
        from app.services.conductor import app_defaults

        def seen() -> tuple[dict, str]:
            html = self.fragment(100)
            data = json.loads(unescape(re.search(r'data-retention="([^"]*)"', html).group(1)))
            tag = re.search(r'<input[^>]*name="keep-daily"[^>]*>', html).group(0)
            return data["pbs-a"]["daily"], tag

        entry, tag = seen()
        self.assertEqual(
            (entry["keep"], entry["source"]), ({"keep-daily": 30, "keep-monthly": 6}, t("conductor.src_builtin"))
        )
        self.assertIn('placeholder="30"', tag)
        self.assertIn(f'title="{t("conductor.src_builtin")}"', tag)
        app_defaults.save("retention", {"retention_daily": {"keep-daily": 20}}, "tester")
        self.addCleanup(app_defaults.reset, "retention", "tester")
        entry, tag = seen()
        self.assertEqual((entry["keep"], entry["source"]), ({"keep-daily": 20}, t("conductor.src_app")))
        self.assertIn('placeholder="20"', tag)
        db.set_conductor_pbs("pbs-a.example.de", retention_daily={"keep-daily": 40})
        entry, tag = seen()
        self.assertEqual((entry["keep"], entry["source"]), ({"keep-daily": 40}, t("conductor.src_pbs", name="pbs-a")))
        self.assertIn(f'title="{t("conductor.src_pbs", name="pbs-a")}"', tag)
        db.set_conductor_namespace("pbs-a.example.de", "store-a", "", {"keep-daily": 14}, None)
        entry, tag = seen()
        self.assertEqual((entry["keep"], entry["source"]), ({"keep-daily": 14}, t("conductor.src_namespace")))
        # A guest's own retention is its own value, not grey.
        db.upsert_guest_conductor(self.ids[100], c_retention={"keep-daily": 2})
        self.assertIn('value="2"', seen()[1])

    # --- fleecing ---------------------------------------------------------------

    def give_storages(self) -> None:
        db.replace_pve_storages(
            self.cid,
            [
                storage("local-zfs"), storage("nfs-fleece", nodes=["node-b"]),
                storage("pbs-images", type="pbs", content=["images", "backup"]), storage("old-nfs", disabled=True),
            ],
        )  # fmt: skip

    def test_fleecing_choices_are_the_storages_of_the_guests_node(self) -> None:
        self.give_storages()
        db.set_conductor_cluster(self.cid, default_fleecing="local-zfs")
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vms SET node_name = 'node-b' WHERE vmid = 101")
            conn.commit()
        self.assertEqual(
            [o[:2] for o in options(self.fragment(100), "fleecing")],
            [("default", "default (= local-zfs)"), ("off", "off"), ("local-zfs", "local-zfs")],
        )
        self.assertEqual(
            [o[:2] for o in options(self.fragment(101), "fleecing")],
            [
                ("default", "default (= local-zfs)"),
                ("off", "off"),
                ("local-zfs", "local-zfs"),
                ("nfs-fleece", "nfs-fleece"),
            ],
        )

    def test_default_means_what_applies_on_the_guests_node(self) -> None:
        self.give_storages()
        db.set_conductor_cluster(self.cid, default_fleecing="local-zfs")
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM nodes WHERE cluster_id = %s AND name = 'node-a'", (self.cid,))
            db.set_conductor_node(cur.fetchone()["id"], "")
            conn.commit()
        self.assertIn("default (= off)", self.fragment(100))

    def test_an_unknown_or_offline_node_offers_the_clusters_storages(self) -> None:
        self.give_storages()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vms SET node_name = 'node-gone' WHERE vmid = 100")
            cur.execute("UPDATE nodes SET status = 'offline' WHERE name = 'node-b'")
            cur.execute("UPDATE vms SET node_name = 'node-b' WHERE vmid = 101")
            conn.commit()
        everywhere = [
            ("default", "default (= off)"),
            ("off", "off"),
            ("local-zfs", "local-zfs"),
            ("nfs-fleece", "nfs-fleece"),
        ]
        for vmid in (100, 101):
            self.assertEqual([o[:2] for o in options(self.fragment(vmid), "fleecing")], everywhere)

    def test_a_stale_stored_value_stays_selected_and_marked(self) -> None:
        self.give_storages()
        db.upsert_guest_conductor(self.ids[100], c_fleecing="old-ceph", c_backup="storage", c_storage="pbs-gone")
        html = self.fragment(100)
        self.assertIn(("old-ceph", "old-ceph (no longer exists)", True), options(html, "fleecing"))
        self.assertIn(("storage:pbs-gone", "pbs-gone (no longer exists)", True), options(html, "target"))

    # --- other roles ----------------------------------------------------------------

    def test_a_viewer_gets_the_same_values_as_text(self) -> None:
        db.set_conductor_cluster(self.cid, default_offsite_route=self.route)
        html = self.fragment(101, VIEWER)
        for tag in ("<form", "<select", "<input", "<button"):
            self.assertNotIn(tag, html)
        text = re.sub(r"<[^>]+>", "", html)
        self.assertEqual(
            re.sub(r"\s+", " ", text).strip(),
            "Target: pbs-a · Cadence: weekly · Offsite: pbs-a | store-a → pbs-c.example.de | store-c · Fleecing: off"
            " · Retention: default",
        )

    def test_the_summary_resolves_defaults_and_own_values(self) -> None:
        db.upsert_guest_conductor(self.ids[100], c_retention={"keep-daily": 9, "keep-monthly": 2}, c_fleecing="")
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", self.fragment(100, VIEWER))).strip()
        self.assertEqual(
            text,
            "Target: pbs-a · Cadence: daily · Offsite: none · Fleecing: off · Retention: daily 9, monthly 2",
        )
        self.assertIn("Target: no backup", re.sub(r"<[^>]+>", "", self.fragment(102, VIEWER)))

    def test_a_viewer_gets_nothing_while_the_conductor_is_off(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        self.assertEqual(self.fragment(100, VIEWER).strip(), "")
        self.assertIn("<form", self.fragment(100, ADMIN))

    def test_other_guests_and_clusters_are_not_found(self) -> None:
        self.assertEqual(self.client.get("/clusters/a/vms/999999/backup-settings", headers=ADMIN).status_code, 404)
        self.assertEqual(
            self.client.get(f"/clusters/zz/vms/{self.ids[100]}/backup-settings", headers=ADMIN).status_code, 404
        )

    def test_german_wording(self) -> None:
        set_language("de")
        html = self.fragment(100)
        self.assertEqual(options(html, "cadence")[0][:2], ("inferred", "automatisch (erkannt: täglich)"))
        self.assertIn("Standard (= pbs-a)", html)
        self.assertIn("kein Backup", html)
        self.assertIn("Speichern", html)
        self.assertIn("Aufbewahrung", html)

    def test_the_fragment_is_built_from_a_bounded_number_of_reads(self) -> None:
        import psycopg

        counts = []
        original = psycopg.Cursor.execute

        def counting(cursor, *args, **kwargs):
            counts.append(1)
            return original(cursor, *args, **kwargs)

        psycopg.Cursor.execute = counting
        try:
            self.fragment(100)
            few = len(counts)
            with db.connect() as conn, conn.cursor() as cur:
                for vmid in range(500, 540):
                    cur.execute(
                        "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-a', %s, %s, 'daily')",
                        (self.cid, vmid, f"x{vmid}"),
                    )
                conn.commit()
            counts.clear()
            self.fragment(100)
            many = len(counts)
        finally:
            psycopg.Cursor.execute = original
        self.assertEqual(few, many)  # no query per guest of the cluster
        self.assertLessEqual(many, 20)

    # --- the page ---------------------------------------------------------------------

    def test_the_plan_cell_has_no_dialog_trigger_and_the_dialog_is_for_selections(self) -> None:
        html = self.page(ADMIN)
        self.assertNotIn("data-conductor-edit", html)
        self.assertNotIn("data-mode", html)
        self.assertEqual(html.count('id="conductor-bulk"'), 1)
        self.assertEqual(html.count("js-open-settings"), 4)  # one per guest

    def test_the_saved_notice_names_the_guest_of_this_cluster_only(self) -> None:
        notice = 'data-title="Saved" data-msg="The backup settings of vm101 are saved."'
        self.assertIn(notice, self.page(ADMIN, f"?vm={self.ids[101]}&saved=1"))
        for query in (
            "",
            f"?vm={self.ids[101]}",
            "?vm=x&saved=1",
            "?vm=999999&saved=1",
            f"?vm={self.ids[101]}&saved=2",
        ):
            self.assertNotIn('data-title="Saved"', self.page(ADMIN, query), query)

    # --- the migration --------------------------------------------------------------------

    def test_a_fragment_that_cannot_be_built_says_so_to_admins(self) -> None:
        from unittest import mock

        with mock.patch("app.services.conductor.page.guest_settings", side_effect=RuntimeError("boom")):
            with self.assertLogs("app.web.routes_clusters", level="ERROR"):
                html = self.fragment(100)
            self.assertIn("The backup settings could not be loaded.", html)
            self.assertNotIn("<form", html)
            self.assertEqual(self.fragment(100, VIEWER).strip(), "")

    def test_the_migration_carries_the_old_choice_into_the_conductor_fields_once(self) -> None:
        version, _, statements = next(m for m in MIGRATIONS if m[0] == 21)
        ids = self.ids
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM vm_policies")
            conn.commit()
        db.upsert_guest_conductor(ids[100], backup_policy_override="weekly")
        db.upsert_guest_conductor(ids[101], backup_policy_override="none")
        db.upsert_guest_conductor(ids[102], backup_policy_override="daily")
        # Already set in the new place: not touched.
        db.upsert_guest_conductor(
            ids[103], backup_policy_override="weekly", c_cadence="daily", c_backup="storage", c_storage="pbs-b"
        )

        def state() -> dict:
            return {
                vmid: (p["c_cadence"], p["c_backup"], p["backup_policy_override"])
                for vmid, p in db.list_guest_conductor(self.cid).items()
            }

        before = state()
        self.assertEqual(before[100], ("daily", "default", "weekly"))
        for _ in range(2):  # twice: it is idempotent
            with db.connect() as conn, conn.cursor() as cur:
                for statement in statements:
                    cur.execute(statement)
                conn.commit()
            after = state()
            self.assertEqual(after[100], ("weekly", "default", "weekly"))
            self.assertEqual(after[101], ("daily", "none", "none"))
            self.assertEqual(after[102], ("daily", "default", "daily"))
            self.assertEqual(after[103], ("weekly", "storage", "weekly"))  # its cadence was a default: copied
        self.assertEqual(version, 21)

    def test_the_migration_also_carries_conductor_choices_to_monitoring(self) -> None:
        _, _, statements = next(m for m in MIGRATIONS if m[0] == 21)
        ids = self.ids
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM vm_policies")
            conn.commit()
        db.upsert_guest_conductor(ids[100], c_backup="none", c_cadence="weekly")  # both: "no backup" wins
        db.upsert_guest_conductor(ids[101], c_cadence="weekly")
        db.upsert_guest_conductor(ids[102], c_cadence="daily", c_offsite="none")  # default cadence: stays detected
        db.upsert_guest_conductor(ids[103], c_cadence="weekly", backup_policy_override="daily")  # explicit: kept

        def state() -> dict:
            return {v: p["backup_policy_override"] for v, p in db.list_guest_conductor(self.cid).items()}

        for _ in range(2):
            with db.connect() as conn, conn.cursor() as cur:
                for statement in statements:
                    cur.execute(statement)
                conn.commit()
            self.assertEqual(state(), {100: "none", 101: "weekly", 102: None, 103: "daily"})
