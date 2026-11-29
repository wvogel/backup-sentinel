"""scripts/pbs-bootstrap.sh in conductor mode, run for real with a stubbed `proxmox-backup-manager`.

The stub logs every call (one line each) and answers `acl list` from a JSON file, so the tests see exactly
which ACL lines the script reads, adds and removes. Invented names only (backup-sentinel@pbs, pve-berlin, nas-a)."""

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "pbs-bootstrap.sh"
USER = "backup-sentinel@pbs"
TOKEN = "backup-sentinel@pbs!pve-berlin-collector"

STUB = r"""#!/usr/bin/env bash
echo "$*" >> "$STUB_LOG"
case "$1 $2" in
  "acl list")
    [[ -f "$STUB_ACL_FAIL" ]] && { echo "acl list failed" >&2; exit 1; }
    cat "$STUB_ACL"
    ;;
  "user list-tokens")
    [[ -f "$STUB_NO_TOKEN" ]] && { echo "[]"; exit 0; }
    [[ -f "$STUB_GARBAGE" ]] && { printf '%s\n' "| tokenid | enable |" "| pve-berlin-collector | 1 |"; exit 0; }
    if [[ -f "$STUB_FULL_ID" ]]; then
      echo "[{\"tokenid\":\"backup-sentinel@pbs!pve-berlin-collector\"}]"
    else
      echo "[{\"tokenid\":\"pve-berlin-collector\"}]"
    fi
    ;;
  "acl update") ;;
esac
exit 0
"""


def acl(path, role, who, propagate=True):
    return {"path": path, "propagate": propagate, "roleid": role, "ugid": who, "ugid_type": "user"}


class ConductorBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        stub = bindir / "proxmox-backup-manager"
        stub.write_text(STUB)
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        self.bindir = bindir
        self.log = self.tmp / "calls.log"
        self.log.write_text("")
        self.acl_file = self.tmp / "acl.json"
        self.set_acl([])

    def set_acl(self, entries):
        # Pretty-printed on purpose: the real command prints a multi-line document.
        self.acl_file.write_text(json.dumps(entries, indent=2))

    def run_script(self, *args, no_token=False, acl_fails=False, full_id=False, garbage=False):
        env = dict(os.environ)
        env.update(
            PATH=f"{self.bindir}:{env['PATH']}",
            STUB_LOG=str(self.log),
            STUB_ACL=str(self.acl_file),
            STUB_ACL_FAIL=str(self.tmp / "acl-fail") if acl_fails else str(self.tmp / "none"),
            STUB_NO_TOKEN=str(self.tmp / "no-token") if no_token else str(self.tmp / "none"),
            STUB_FULL_ID=str(self.tmp / "full-id") if full_id else str(self.tmp / "none"),
            STUB_GARBAGE=str(self.tmp / "garbage") if garbage else str(self.tmp / "none"),
        )
        if garbage:
            (self.tmp / "garbage").write_text("")
        if full_id:
            (self.tmp / "full-id").write_text("")
        if acl_fails:
            (self.tmp / "acl-fail").write_text("")
        if no_token:
            (self.tmp / "no-token").write_text("")
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )

    def calls(self):
        return [line for line in self.log.read_text().splitlines() if line]

    def updates(self):
        return [c for c in self.calls() if c.startswith("acl update")]

    def conductor(self, *stores, extra=(), **kw):
        return self.run_script("--conductor", *stores, "--cluster-slug", "pve-berlin", *extra, **kw)

    def test_the_token_is_matched_whole_not_as_a_substring(self):
        # slug "berlin" wants "berlin-collector"; only "pve-berlin-collector" exists: not found, nothing changed
        r = self.run_script("--conductor", "nas-a", "--cluster-slug", "berlin")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not found", r.stderr)
        self.assertEqual(self.updates(), [])

    def test_a_token_listed_with_its_full_id_is_found(self):
        r = self.conductor("nas-a", full_id=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_grants_the_role_on_exactly_the_named_stores_to_user_and_token(self):
        r = self.conductor("nas-a", "nas-b")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            sorted(self.updates()),
            sorted(
                f"acl update /datastore/{s} DatastoreAdmin --auth-id {who} --propagate 1"
                for s in ("nas-a", "nas-b")
                for who in (USER, TOKEN)
            ),
        )
        for line in self.updates():
            self.assertNotIn(" / ", line)
            self.assertFalse(line.startswith("acl update /datastore DatastoreAdmin"))
            self.assertFalse(line.startswith("acl update / "))

    def test_prints_what_it_added(self):
        r = self.conductor("nas-a")
        self.assertIn(f"added: /datastore/nas-a DatastoreAdmin {USER}", r.stdout)
        self.assertIn(f"added: /datastore/nas-a DatastoreAdmin {TOKEN}", r.stdout)

    def test_a_line_that_is_present_is_found_not_written_again(self):
        self.set_acl(
            [
                acl("/datastore/nas-a", "DatastoreAdmin", USER),
                acl("/datastore/nas-a", "DatastoreAdmin", TOKEN),
                acl("/datastore/nas-ab", "DatastoreAdmin", USER),  # a longer name is not nas-a
            ]
        )
        r = self.conductor("nas-a")
        self.assertEqual(self.updates(), [])
        self.assertIn(f"present: /datastore/nas-a DatastoreAdmin {USER}", r.stdout)
        self.assertIn(f"present: /datastore/nas-a DatastoreAdmin {TOKEN}", r.stdout)
        self.assertNotIn("added:", r.stdout)

    def test_only_the_missing_line_is_added(self):
        self.set_acl([acl("/datastore/nas-a", "DatastoreAdmin", USER)])
        r = self.conductor("nas-a")
        self.assertEqual(
            self.updates(), [f"acl update /datastore/nas-a DatastoreAdmin --auth-id {TOKEN} --propagate 1"]
        )
        self.assertIn(f"present: /datastore/nas-a DatastoreAdmin {USER}", r.stdout)
        self.assertIn(f"added: /datastore/nas-a DatastoreAdmin {TOKEN}", r.stdout)

    def test_another_role_or_path_does_not_count_as_present(self):
        self.set_acl(
            [
                acl("/datastore/nas-a", "DatastoreReader", USER),
                acl("/datastore", "DatastoreAdmin", USER),
                acl("/", "DatastoreAdmin", USER),
            ]
        )
        self.conductor("nas-a")
        self.assertEqual(len(self.updates()), 2)

    def test_second_run_adds_nothing(self):
        # The same script twice: the stub's ACL list is what the first run "wrote".
        first = self.conductor("nas-a")
        self.assertEqual(len(self.updates()), 2, first.stdout)
        self.set_acl([acl("/datastore/nas-a", "DatastoreAdmin", w) for w in (USER, TOKEN)])
        self.log.write_text("")
        again = self.conductor("nas-a")
        self.assertEqual(self.updates(), [])
        self.assertEqual(again.returncode, 0)

    def test_the_warning_names_the_role_and_says_sentinel_has_no_delete_call(self):
        r = self.conductor("nas-a")
        out = r.stdout
        self.assertIn("WARNING", out)
        self.assertIn("DatastoreAdmin", out)
        self.assertIn("delete snapshots and groups", out)
        self.assertIn("no call that does", out)

    def test_dry_run_changes_nothing_and_says_what_it_would_do(self):
        self.set_acl([acl("/datastore/nas-a", "DatastoreAdmin", USER)])
        r = self.conductor("nas-a", extra=("--dry-run",))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.updates(), [])
        self.assertIn(f"would add: /datastore/nas-a DatastoreAdmin {TOKEN}", r.stdout)
        self.assertIn(f"present: /datastore/nas-a DatastoreAdmin {USER}", r.stdout)
        self.assertIn("WARNING", r.stdout)
        # nothing but reads reached the stub
        self.assertTrue(all(c.startswith(("acl list", "user list-tokens")) for c in self.calls()), self.calls())

    def test_revoke_removes_exactly_those_lines(self):
        self.set_acl(
            [
                acl("/datastore/nas-a", "DatastoreAdmin", USER),
                acl("/datastore/nas-a", "DatastoreAdmin", TOKEN),
                acl("/datastore/nas-b", "DatastoreAdmin", USER),
            ]
        )
        r = self.conductor("nas-a", extra=("--revoke",))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            sorted(self.updates()),
            sorted(f"acl update /datastore/nas-a DatastoreAdmin --auth-id {who} --delete 1" for who in (USER, TOKEN)),
        )
        self.assertIn(f"removed: /datastore/nas-a DatastoreAdmin {TOKEN}", r.stdout)

    def test_revoke_of_a_line_that_is_not_there_is_reported_not_sent(self):
        r = self.conductor("nas-a", extra=("--revoke",))
        self.assertEqual(self.updates(), [])
        self.assertIn(f"absent: /datastore/nas-a DatastoreAdmin {USER}", r.stdout)

    def test_revoke_dry_run_changes_nothing(self):
        self.set_acl([acl("/datastore/nas-a", "DatastoreAdmin", USER)])
        r = self.conductor("nas-a", extra=("--revoke", "--dry-run"))
        self.assertEqual(self.updates(), [])
        self.assertIn(f"would remove: /datastore/nas-a DatastoreAdmin {USER}", r.stdout)

    def test_revoke_does_not_print_the_grant_warning(self):
        r = self.conductor("nas-a", extra=("--revoke",))
        self.assertNotIn("WARNING", r.stdout)

    def test_flags_may_come_in_any_order(self):
        r = self.run_script("--dry-run", "--cluster-slug", "pve-berlin", "--conductor", "nas-a", "nas-b")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would add: /datastore/nas-b DatastoreAdmin", r.stdout)

    def test_a_store_name_that_is_a_path_is_refused_and_nothing_is_called(self):
        for bad in ("/", "/datastore", "nas-a/x", "..", "-x", "a b"):
            self.log.write_text("")
            r = self.run_script("--conductor", bad, "--cluster-slug", "pve-berlin")
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertEqual(self.updates(), [], bad)

    def test_no_store_is_refused(self):
        r = self.run_script("--conductor", "--cluster-slug", "pve-berlin")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.updates(), [])

    def test_the_cluster_slug_is_needed_to_name_the_token(self):
        r = self.run_script("--conductor", "nas-a")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.updates(), [])

    def test_revoke_and_dry_run_alone_are_refused(self):
        for flag in ("--revoke", "--dry-run"):
            r = self.run_script(flag, "--cluster-slug", "pve-berlin")
            self.assertNotEqual(r.returncode, 0, flag)

    def test_a_token_list_of_another_shape_says_so_and_changes_nothing(self):
        r = self.conductor("nas-a", garbage=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn('expected a JSON list of objects with "tokenid"', r.stderr)
        self.assertIn("| tokenid | enable |", r.stderr)  # what was received, in one line
        self.assertNotIn("Onboard", r.stderr)
        self.assertEqual(self.updates(), [])

    def test_a_missing_token_is_an_error_and_nothing_is_granted(self):
        r = self.conductor("nas-a", no_token=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.updates(), [])
        self.assertIn("token", r.stderr.lower())

    def test_an_unreadable_acl_list_stops_before_any_write(self):
        r = self.conductor("nas-a", acl_fails=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.updates(), [])

    def test_conductor_mode_neither_creates_users_tokens_nor_registers(self):
        self.conductor("nas-a")
        for c in self.calls():
            self.assertFalse(c.startswith(("user create", "user generate-token", "user delete-token")), c)

    def test_without_the_flag_the_old_arguments_are_still_required(self):
        r = self.run_script("--cluster-slug", "pve-berlin")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Usage", r.stdout)
        self.assertEqual(self.calls(), [])

    # --- stage 4: offsite ---

    def test_bootstrap_conductor_remote_dry_run_prints_exactly_the_acl_lines(self):
        r = self.run_script("--conductor", "nas-off", "--conductor-remote", "berlin/nas-a", "--cluster-slug",
                            "pve-berlin", "--dry-run")  # fmt: skip
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        self.assertIn(f"would add: /remote/berlin/nas-a RemoteSyncOperator {TOKEN}", out)
        self.assertIn(f"would add: /remote/berlin/nas-a RemoteSyncOperator {USER}", out)
        self.assertIn(f"would add: /datastore/nas-off DatastoreAdmin {TOKEN}", out)
        self.assertNotIn("/remote/berlin RemoteSyncOperator", out.replace("/remote/berlin/nas-a", ""))  # never all
        self.assertEqual(self.updates(), [])

    def test_conductor_remote_adds_one_line_per_source_store_and_revokes_them(self):
        r = self.run_script("--conductor", "nas-off", "--conductor-remote", "berlin/nas-a", "berlin/nas-b",
                            "--cluster-slug", "pve-berlin")  # fmt: skip
        self.assertEqual(r.returncode, 0, r.stderr)
        remote = [u for u in self.updates() if "/remote/" in u]
        self.assertEqual(sorted(remote), sorted(
            f"acl update /remote/berlin/{s} RemoteSyncOperator --auth-id {who} --propagate 1"
            for s in ("nas-a", "nas-b") for who in (USER, TOKEN)
        ))  # fmt: skip

    def test_conductor_remote_refuses_anything_but_remote_slash_store(self):
        for bad in ("berlin", "berlin/", "/remote/berlin/nas-a", "berlin/nas-a/x", "berlin/../x"):
            r = self.run_script("--conductor", "nas-off", "--conductor-remote", bad, "--cluster-slug", "pve-berlin")
            self.assertEqual(r.returncode, 1, bad)
            self.assertEqual(self.updates(), [], bad)

    def test_conductor_remote_alone_revokes_only_the_remote_lines(self):
        self.set_acl([acl("/datastore/nas-off", "DatastoreAdmin", USER), acl("/datastore/nas-off", "DatastoreAdmin", TOKEN),
                      acl("/remote/berlin/nas-a", "RemoteSyncOperator", USER),
                      acl("/remote/berlin/nas-a", "RemoteSyncOperator", TOKEN)])  # fmt: skip
        r = self.run_script("--conductor-remote", "berlin/nas-a", "--cluster-slug", "pve-berlin", "--revoke")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(self.updates()), sorted(
            f"acl update /remote/berlin/nas-a RemoteSyncOperator --auth-id {who} --delete 1" for who in (USER, TOKEN)
        ))  # fmt: skip

    def test_conductor_remote_revoke_keeps_the_user_line_another_token_still_needs(self):
        other = "backup-sentinel@pbs!pve-hamburg-collector"
        self.set_acl([acl("/remote/berlin/nas-a", "RemoteSyncOperator", USER),
                      acl("/remote/berlin/nas-a", "RemoteSyncOperator", TOKEN),
                      acl("/remote/berlin/nas-a", "RemoteSyncOperator", other)])  # fmt: skip
        r = self.run_script("--conductor-remote", "berlin/nas-a", "--cluster-slug", "pve-berlin", "--revoke")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.updates(), [
            f"acl update /remote/berlin/nas-a RemoteSyncOperator --auth-id {TOKEN} --delete 1"
        ])  # fmt: skip
        self.assertIn(f"kept: /remote/berlin/nas-a RemoteSyncOperator {USER}", r.stdout)

    def test_the_datastore_admin_warning_only_with_conductor_stores(self):
        r = self.run_script("--conductor-remote", "berlin/nas-a", "--cluster-slug", "pve-berlin", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("DatastoreAdmin", r.stdout)
        r = self.run_script("--conductor", "nas-off", "--conductor-remote", "berlin/nas-a", "--cluster-slug",
                            "pve-berlin", "--dry-run")  # fmt: skip
        self.assertIn("WARNING: the role DatastoreAdmin", r.stdout)

    # --- end stage 4 ---


if __name__ == "__main__":
    unittest.main()
