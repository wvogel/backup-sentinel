"""scripts/proxmox-bootstrap.sh in conductor mode (task 9d), run for real with a stubbed `pveum`.

The stub logs every call (one line each) and answers `role list` from a JSON file, so the tests see exactly which
privileges the script reads, adds and removes. Invented names only."""

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "proxmox-bootstrap.sh"
ROLE = "BackupSentinelBackupList"
BASE = "Datastore.AllocateSpace,VM.Backup,VM.Config.Disk"

STUB = r"""#!/usr/bin/env bash
echo "$*" >> "$STUB_LOG"
case "$1 $2" in
  "role list")
    [[ -f "$STUB_FAIL" ]] && { echo "role list failed" >&2; exit 1; }
    cat "$STUB_ROLES"
    ;;
  "role modify")
    [[ -f "$STUB_FAIL_MODIFY" ]] && { echo "role modify failed" >&2; exit 1; }
    ;;
esac
exit 0
"""


class ConductorBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        stub = bindir / "pveum"
        stub.write_text(STUB)
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        self.bindir = bindir
        self.log = self.tmp / "calls.log"
        self.log.write_text("")
        self.roles = self.tmp / "roles.json"
        self.set_privs(BASE)

    def set_privs(self, privs, role=ROLE):
        rows = [
            {"roleid": "PVEAuditor", "privs": "Sys.Audit,Datastore.Audit", "special": 1},
            {"roleid": role, "privs": privs, "special": 0},
        ]
        self.roles.write_text(json.dumps(rows, indent=2))  # pretty-printed on purpose

    def run_script(self, *args, fail=False, fail_modify=False):
        env = dict(os.environ)
        env.update(
            PATH=f"{self.bindir}:{env['PATH']}",
            STUB_LOG=str(self.log),
            STUB_ROLES=str(self.roles),
            STUB_FAIL=str(self.tmp / ("fail" if fail else "none")),
            STUB_FAIL_MODIFY=str(self.tmp / ("fail" if fail_modify else "none")),
        )
        if fail_modify:
            (self.tmp / "fail").write_text("")
        if fail:
            (self.tmp / "fail").write_text("")
        return subprocess.run(
            ["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=30, check=False
        )

    def modifies(self):
        return [line for line in self.log.read_text().splitlines() if line.startswith("role modify")]

    def test_grant_adds_exactly_the_two_privileges_to_the_role(self):
        r = self.run_script("--conductor")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.modifies(), [f"role modify {ROLE} --privs Datastore.Allocate,Sys.Modify --append 1"])
        self.assertIn(f"added: {ROLE} Datastore.Allocate", r.stdout)
        self.assertIn(f"added: {ROLE} Sys.Modify", r.stdout)
        self.assertNotIn("aclmod", self.log.read_text())
        self.assertNotIn("token", self.log.read_text())

    def test_added_and_removed_are_printed_only_after_the_role_was_changed(self):
        r = self.run_script("--conductor", fail_modify=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("added:", r.stdout)
        self.set_privs(BASE + ",Datastore.Allocate,Sys.Modify")
        r = self.run_script("--conductor", "--revoke", fail_modify=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("removed:", r.stdout)

    def test_the_usage_is_english_and_names_the_button_in_both_languages(self):
        r = self.run_script("--bogus")
        self.assertIn('"Switch off in PVE (In PVE abstellen)"', r.stdout)
        text = SCRIPT.read_text()
        self.assertNotIn('"In PVE abstellen"', text.replace("(In PVE abstellen)", ""))

    def test_what_is_present_is_found_not_written_again(self):
        self.set_privs(BASE + ",Sys.Modify")
        r = self.run_script("--conductor")
        self.assertEqual(self.modifies(), [f"role modify {ROLE} --privs Datastore.Allocate --append 1"])
        self.assertIn(f"present: {ROLE} Sys.Modify", r.stdout)
        self.set_privs(BASE + ",Sys.Modify,Datastore.Allocate")
        self.log.write_text("")
        r = self.run_script("--conductor")
        self.assertEqual(self.modifies(), [])
        self.assertIn(f"present: {ROLE} Datastore.Allocate", r.stdout)

    def test_a_longer_privilege_name_is_not_the_one(self):
        self.set_privs("Datastore.AllocateSpace,Datastore.AllocateTemplate,VM.Backup")
        self.run_script("--conductor")
        self.assertEqual(self.modifies(), [f"role modify {ROLE} --privs Datastore.Allocate,Sys.Modify --append 1"])

    def test_revoke_removes_exactly_these_two_and_keeps_the_rest(self):
        self.set_privs(BASE + ",Datastore.Allocate,Sys.Modify")
        r = self.run_script("--conductor", "--revoke")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.modifies(), [f"role modify {ROLE} --privs {BASE}"])
        self.assertIn(f"removed: {ROLE} Datastore.Allocate", r.stdout)
        self.assertIn(f"removed: {ROLE} Sys.Modify", r.stdout)

    def test_revoke_of_what_is_absent_changes_nothing(self):
        r = self.run_script("--conductor", "--revoke")
        self.assertEqual(self.modifies(), [])
        self.assertIn(f"absent: {ROLE} Sys.Modify", r.stdout)

    def test_dry_run_prints_and_changes_nothing(self):
        r = self.run_script("--conductor", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.modifies(), [])
        self.assertIn(f"would add: {ROLE} Datastore.Allocate", r.stdout)
        self.assertIn("(dry run: nothing was changed)", r.stdout)
        self.set_privs(BASE + ",Sys.Modify")
        r = self.run_script("--conductor", "--revoke", "--dry-run")
        self.assertEqual(self.modifies(), [])
        self.assertIn(f"would remove: {ROLE} Sys.Modify", r.stdout)

    def test_without_the_role_or_the_list_it_stops_and_changes_nothing(self):
        self.set_privs(BASE, role="SomethingElse")
        r = self.run_script("--conductor")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not found", r.stderr)
        r = self.run_script("--conductor", fail=True)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.modifies(), [])

    def test_revoke_and_dry_run_need_the_conductor_mode(self):
        for args in (("--revoke",), ("--dry-run",)):
            r = self.run_script(*args)
            self.assertEqual(r.returncode, 1)
        self.assertEqual(self.log.read_text(), "")
