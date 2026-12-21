"""The takeover in the datastore dialog of the cluster page: "Switch to active …" in dry run, "Hand back …"
with what it switches on again, the result notice, and the grid's "do not prune" box (gated: database
tests truncate tables)."""

import os
import unittest
from datetime import UTC, datetime

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_page_fixture import ADMIN, ClusterPageCase

from app import db

HOST, STORE = "pbs-a.example.de", "store-a"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def setUpModule() -> None:
    db.init_db()


class TakeoverDialog(ClusterPageCase):
    def setUp(self) -> None:
        super().setUp()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_takeover RESTART IDENTITY")
            conn.commit()

    def dialog(self, html: str) -> str:
        """The datastore dialog of store-a and the confirm boxes that follow it."""
        chunks = html.split('<dialog class="log-dialog conductor-dialog conductor-ds-dialog"')[1:]
        return next(c for c in chunks if f'name="store" value="{STORE}"' in c)

    def test_dry_run_offers_switch_to_active_with_the_preview_url(self) -> None:
        db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        part = self.dialog(self.page(ADMIN))
        self.assertIn("Switch to active …", part)
        self.assertRegex(
            part,
            r'data-takeover-url="/conductor/datastore/activate-preview\?pbs=pbs-a.example.de&amp;store=store-a&amp;next=',
        )
        self.assertIn('id="conductor-take-', part)
        self.assertIn("<legend>Active operation</legend>", part)
        self.assertNotIn("Hand back …", part)
        self.assertIn('<option value="dry_run" selected', part)

    def test_off_offers_neither(self) -> None:
        part = self.dialog(self.page(ADMIN))
        self.assertNotIn("Switch to active …", part)
        self.assertNotIn("Hand back …", part)
        self.assertIn("look at the dry run first", part)

    def test_active_shows_since_and_hand_back_with_what_is_switched_on_again(self) -> None:
        db.set_conductor_datastore(HOST, STORE, mode="active", active_since=NOW)
        db.remember_takeover(HOST, STORE, "prune_job", "daily-prune", {"id": "daily-prune", "schedule": "0:30"}, NOW)
        db.remember_takeover(HOST, STORE, "verify_job", "v-1", {"id": "v-1", "schedule": "sat 1:00"}, NOW)
        db.remember_takeover(HOST, STORE, "gc_schedule", "", {"gc-schedule": "daily"}, NOW)
        part = self.dialog(self.page(ADMIN))
        self.assertIn("Active since 29.11.2026", part)
        self.assertIn("Hand back …", part)
        self.assertNotIn("Switch to active …", part)
        self.assertNotIn('<select name="mode">', part)  # active is left only by the hand-back
        for text in ("Restore prune job daily-prune (schedule 0:30)", "Restore verify job v-1 (schedule sat 1:00)",
                     "Set GC schedule daily again", 'action="/conductor/datastore/hand-back"'):  # fmt: skip
            self.assertIn(text, part)

    def test_a_takeover_stopped_half_way_offers_the_hand_back_in_dry_run(self) -> None:
        db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        db.remember_takeover(HOST, STORE, "prune_job", "daily-prune", {"id": "daily-prune", "schedule": "0:30"}, NOW)
        part = self.dialog(self.page(ADMIN))
        self.assertIn("1 item is still switched off on the PBS and remembered", part)
        self.assertIn("Hand back …", part)
        self.assertNotIn("Switch to active …", part)

    def test_the_result_notice(self) -> None:
        html = self.page(ADMIN, "?takeover=ok&ds=pbs-a.example.de/store-a")
        self.assertRegex(
            html, r'class="js-save-status" hidden data-ok="1" data-sticky="0" data-title="Switched to active"'
        )
        html = self.page(ADMIN, "?takeover=stopped&ds=pbs-a.example.de/store-a")
        self.assertRegex(
            html,
            r'data-ok="0" data-sticky="1" data-title="Takeover stopped" data-msg="pbs-a.example.de/store-a: a write',
        )
        self.assertIn('data-ok="1" data-sticky="0" data-title="Switched to active"',
                      self.page(ADMIN, "?takeover=ok&ds=pbs-a.example.de/store-a"))  # a plain success hides itself  # fmt: skip
        html = self.page(ADMIN, "?takeover=bogus&ds=x")
        self.assertNotIn('data-title="Switched to active"', html)
        self.assertNotIn('data-title="Takeover stopped"', html)

    def test_the_grid_has_a_do_not_prune_box_that_disables_the_keep_fields(self) -> None:
        db.set_conductor_namespace(HOST, STORE, "", {"keep-daily": 9}, None, no_prune=True)
        part = self.dialog(self.page(ADMIN))
        self.assertIn('name="ret.0.no_prune_field" value="1"', part)
        self.assertRegex(part, r'name="ret.0.no_prune" value="1" class="js-conductor-no-prune" checked')
        self.assertIn("conductor-keepgrid is-no-prune", part)
        self.assertRegex(part, r'name="ret.0.daily.keep-daily" value="9"[^>]* disabled')

    def test_a_hand_back_notice_with_a_left_as_is_list_stays_until_dismissed(self) -> None:
        from app.services.conductor import takeover_view

        db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        row = db.remember_takeover(
            HOST, STORE, "prune_job", "daily-prune", {"id": "daily-prune", "schedule": "0:30"}, NOW
        )
        db.update_takeover_original(row, {"id": "daily-prune", "schedule": "0:30", "skipped": "changed"})
        found = takeover_view.notice({"takeover": "handed_back_skipped", "ds": f"{HOST}/{STORE}"})
        self.assertTrue(found["sticky"])
        self.assertTrue(takeover_view.notice({"takeover": "hand_back_partial", "ds": f"{HOST}/{STORE}"})["sticky"])
        db.mark_restored(row, NOW)
        plain = takeover_view.notice({"takeover": "handed_back", "ds": f"{HOST}/{STORE}"})
        self.assertFalse(plain["sticky"])

    def test_a_job_left_off_at_hand_back_is_listed_until_it_is_back(self) -> None:
        db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        original = {"id": "daily-prune", "schedule": "0:30", "skipped": "changed"}
        db.remember_takeover(HOST, STORE, "prune_job", "daily-prune", original, NOW)
        part = self.dialog(self.page(ADMIN))
        self.assertIn("Still to check:", part)
        self.assertIn(
            "Prune job daily-prune was changed on the PBS and is still switched off – please switch it on by hand.",
            part,
        )
        html = self.page(ADMIN, f"?takeover=handed_back_skipped&ds={HOST}/{STORE}")
        self.assertIn('data-title="Handed back – not everything switched on"', html)
        self.assertIn("Prune job daily-prune was changed on the PBS", html)

    def test_an_item_left_off_offers_mark_as_done_and_then_switch_to_active_again(self) -> None:
        db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        original = {"id": "daily-prune", "schedule": "0:30", "skipped": "changed"}
        row_id = db.remember_takeover(HOST, STORE, "prune_job", "daily-prune", original, NOW)
        part = self.dialog(self.page(ADMIN))
        self.assertIn('action="/conductor/datastore/takeover-dismiss"', part)
        self.assertIn(f'name="takeover_id" value="{row_id}"', part)
        self.assertIn("Backup Sentinel will NOT switch it on", part)
        self.assertNotIn("Switch to active …", part)
        db.mark_restored(row_id, NOW)
        self.assertIn("Switch to active …", self.dialog(self.page(ADMIN)))

    def test_an_emergency_job_left_behind_is_said(self) -> None:
        html = self.page(ADMIN, f"?takeover=emergency_left&ds={HOST}/{STORE}")
        self.assertIn('data-ok="0" data-sticky="1" data-title="Emergency prune job not removed"', html)


def test_the_takeover_dialog_drops_a_late_answer_and_listens_for_close_before_fetching() -> None:
    from pathlib import Path

    js = Path("static/js/conductor.js").read_text()
    body = js[
        js.index("async function openTakeover") : js.index(
            "document.addEventListener", js.index("async function openTakeover")
        )
    ]
    assert body.index('addEventListener("close"') < body.index("await fetch(")
    assert body.count("if (!current()) return;") == 2  # the answer and the failure text alike
    common = Path("static/js/common.js").read_text()
    assert "const sticky = !ok || !(durationMs > 0);" in common  # 0, and every failure: stays until closed
