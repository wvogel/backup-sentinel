"""Worker pipeline tests: pure helpers always; branching logic DB-gated with a
fake RestoreServer."""

import json
import os
import unittest

from app.services.restore_worker import RunPlan, _error_log, _progress_fields, fits_disk, fits_ram, ram_reserve_bytes

GIB = 1024**3


def _min_plan(**over):
    base = dict(
        vm_id=1,
        restore_vmid=9000,
        helper_vmid=9001,
        vlan_tag=901,
        mgmt_ip="10.60.44.110",
        source={"storage": "pbs", "src_vmid": 100, "pbs": "pbs-a", "datastore": "ds", "namespace": "ns"},
        snapshot_id="snap",
        target_storage="zfs",
        reservations=[],
        probe_targets=[],
        primary_ip="100.64.0.200",
        require_icmp=True,
        tcp_ports=[443],
        retry_days=7,
        first_delay=0,
        interval=0,
        window=0,
    )
    base.update(over)
    return RunPlan(**base)


class ErrorLogTest(unittest.TestCase):
    """A run that errored out leads the log with the real reason, and only adds
    network diagnostics when a VM actually exists (a restore that failed at config
    extraction — e.g. a wrong PBS key — leaves no guest to diagnose)."""

    def test_no_vm_shows_only_the_reason_no_network_noise(self):
        reason = (
            "backup decryption failed — the PBS encryption key on the restore host does not match "
            "this backup's key (check the datastore/namespace key): wrong key"
        )

        class Srv:
            def exists(self, vmid, is_lxc=False):
                return False  # restore never produced a VM

            def __getattr__(self, name):  # any diag call would be a bug here
                raise AssertionError(f"network diagnostics must not run without a VM (called {name})")

        log = _error_log(Srv(), _min_plan(), reason)
        self.assertIn("Restore failed", log)
        self.assertIn(reason, log)
        self.assertNotIn("no NIC configured", log)
        self.assertNotIn("Sandbox bridge", log)

    def test_vm_exists_appends_diagnostics(self):
        class Srv:
            def exists(self, vmid, is_lxc=False):
                return True

            def guest_agent_nics(self, vmid):
                return []

            def probe_netdiag(self, *a, **k):
                return "Sandbox bridge vmbr9: UP"

            def mgmt_netdiag(self, *a, **k):
                return ""

        log = _error_log(Srv(), _min_plan(), "helper agent /probe timed out")
        self.assertIn("Restore failed", log)
        self.assertIn("helper agent /probe timed out", log)
        self.assertIn("Sandbox bridge vmbr9: UP", log)


class ProgressFieldsTest(unittest.TestCase):
    def test_under_100_is_restoring(self):
        # PBS logs "progress 100%" per disk, so a multi-disk guest briefly reads
        # 100 on its first disk; the phase must fall back to "restoring" while the
        # next disk copies — never stick at finalizing.
        out = _progress_fields({"percent": 42, "bytes_done": 5})
        self.assertEqual(out, {"percent": 42, "bytes_done": 5, "phase": "restoring"})

    def test_100_percent_marks_finalizing(self):
        # Copy done but task still running (volume rescan / cache flush).
        self.assertEqual(_progress_fields({"percent": 100})["phase"], "finalizing")


class FitsDiskTest(unittest.TestCase):
    def test_unknown_sizes_fit(self):
        self.assertTrue(fits_disk(None, 10))
        self.assertTrue(fits_disk(10, None))

    def test_fit_with_safety_margin(self):
        self.assertTrue(fits_disk(130, 100))  # 100*1.2 = 120 <= 130
        self.assertFalse(fits_disk(110, 100))  # 120 > 110


class FitsRamTest(unittest.TestCase):
    def test_reserve_is_ten_percent_min_ten_gib(self):
        self.assertEqual(ram_reserve_bytes(500 * GIB), 50 * GIB)  # 10%
        self.assertEqual(ram_reserve_bytes(50 * GIB), 10 * GIB)  # floor at 10 GiB
        self.assertEqual(ram_reserve_bytes(None), 10 * GIB)

    def test_unknown_guest_ram_fits(self):
        self.assertTrue(fits_ram(100 * GIB, 256 * GIB, None))

    def test_leaves_host_reserve(self):
        # 256 GiB host, reserve 25.6 GiB; 100 GiB free, guest needs 80 → 100-25.6=74.4 < 80 → no
        self.assertFalse(fits_ram(100 * GIB, 256 * GIB, 80 * GIB))
        # guest needs 70 → 74.4 >= 70 → yes
        self.assertTrue(fits_ram(100 * GIB, 256 * GIB, 70 * GIB))


if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db, db_restore
from app.services.restore_worker import execute, promote_held, reconcile_on_startup, resume_run


def setUpModule() -> None:
    db.init_db()


class FakeServer:
    def __init__(self):
        self.calls = []

    def exists(self, vmid, is_lxc=False):
        self.calls.append("exists")
        return True

    def lxc_nics(self, vmid):
        self.calls.append("lxc_nics")
        return [("10.0.0.50", 24)]

    def __getattr__(self, name):
        def rec(*a, **k):
            self.calls.append(name)
            if name == "restore" and "on_progress" in k and k["on_progress"]:
                k["on_progress"]({"percent": 100, "bytes_done": 5, "bytes_total": 5})

        return rec


def _plan(vm_id, **over):
    base = dict(
        vm_id=vm_id,
        restore_vmid=9000,
        helper_vmid=9001,
        vlan_tag=901,
        mgmt_ip="10.9.0.10",
        source={"storage": "pbs", "src_vmid": 100, "pbs": "pbs-a", "datastore": "ds", "namespace": "ns"},
        snapshot_id="snap",
        target_storage="zfs",
        reservations=[{"mac": "aa", "ip": "10.0.0.50", "prefix": 24}],
        probe_targets=[{"ip": "10.0.0.50", "ports": [443]}],
        primary_ip="10.0.0.50",
        require_icmp=True,
        tcp_ports=[443],
        retry_days=7,
        first_delay=0,
        interval=0,
        window=0,
    )
    base.update(over)
    return RunPlan(**base)


class WorkerTest(unittest.TestCase):
    def setUp(self):
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters RESTART IDENTITY CASCADE")
            conn.commit()
        db.create_cluster("Test", "test", "https://pve.example:8006", "secret")
        self.cid = db.get_cluster_by_slug("test")["id"]
        db.sync_cluster_inventory(
            self.cid,
            [{"name": "pve1", "status": "online"}],
            [{"node_name": "pve1", "vmid": 100, "name": "web", "backup_kind": "daily", "last_backup_at": None}],
        )
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM vms WHERE vmid = 100")
            self.vm_id = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO vm_policies (vm_id, owner_name, criticality, rpo_hours, auto_restore_enabled) "
                "VALUES (%s, 'x', 'medium', 24, TRUE) ON CONFLICT (vm_id) DO UPDATE SET"
                " auto_restore_enabled = TRUE, restore_cadence = 'half_year'",
                (self.vm_id,),
            )
            conn.commit()

    def _run(self, **over):
        return db_restore.create_run(self.vm_id)

    def _restore_test_count(self):
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM restore_tests WHERE vm_id = %s", (self.vm_id,))
            return cur.fetchone()["n"]

    def _next_run(self):
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT next_run_at FROM vm_policies WHERE vm_id = %s", (self.vm_id,))
            return cur.fetchone()["next_run_at"]

    def _phase_timings(self, run_id):
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT phase_timings FROM restore_runs WHERE id = %s", (run_id,))
            return cur.fetchone()["phase_timings"]

    def test_passed_writes_test_row_and_tears_down(self):
        run_id = self._run()
        srv = FakeServer()
        res = execute(
            run_id,
            _plan(self.vm_id),
            srv,
            production_hosts=set(),
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {"10.0.0.50": {"icmp": True, "ports": {"443": True}}},
        )
        self.assertEqual(res, "passed")
        self.assertEqual(self._restore_test_count(), 1)
        self.assertIn("destroy", srv.calls)
        self.assertIsNone(self._next_run())

    def test_passed_records_per_phase_timings(self):
        # An advancing clock so each phase gets a non-zero slice; the full happy
        # path must record every pipeline phase (setup→…→probing) as an int.
        run_id = self._run()
        srv = FakeServer()
        clock = {"t": 0.0}

        def adv():
            clock["t"] += 1.0
            return clock["t"]

        res = execute(
            run_id,
            _plan(self.vm_id),
            srv,
            production_hosts=set(),
            now=adv,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {"10.0.0.50": {"icmp": True, "ports": {"443": True}}},
        )
        self.assertEqual(res, "passed")
        pt = self._phase_timings(run_id)
        self.assertIsInstance(pt, dict)
        for phase in ("setup", "preflight", "helper", "restoring", "network", "booting", "probing"):
            self.assertIn(phase, pt)
            self.assertIsInstance(pt[phase], int)
            self.assertGreaterEqual(pt[phase], 0)

    def _timed_run(self, passes, **plan_over):
        # Clock only moves in sleep(), so each phase's time is exactly the probe
        # cadence; `passes` gives one probe result per pass (last one repeats).
        run_id = self._run()
        clock = {"t": 0.0}
        results = iter(passes)
        last = {}

        def probe(s, hv, t):
            last["r"] = next(results, last.get("r"))
            return last["r"]

        res = execute(
            run_id,
            _plan(self.vm_id, **{"interval": 10, "window": 100, **plan_over}),
            FakeServer(),
            production_hosts=set(),
            now=lambda: clock["t"],
            sleep=lambda secs: clock.__setitem__("t", clock["t"] + secs),
            probe_fn=probe,
        )
        return res, self._phase_timings(run_id)

    def test_booting_lasts_until_the_first_green_check(self):
        nothing = {"10.0.0.50": {"icmp": False, "arp": False, "ports": {"443": False}}}
        arp_only = {"10.0.0.50": {"icmp": False, "arp": True, "ports": {"443": False}}}
        full = {"10.0.0.50": {"icmp": True, "ports": {"443": True}}}
        res, pt = self._timed_run([nothing, nothing, arp_only, full])
        self.assertEqual(res, "passed")
        self.assertEqual(pt["booting"], 20)  # start → ARP green on the 3rd pass
        self.assertEqual(pt["probing"], 10)  # ARP green → all green

    def test_probe_window_is_recorded_for_the_countdown(self):
        run_id = self._run()
        execute(
            run_id,
            _plan(self.vm_id, first_delay=30, window=600),
            FakeServer(),
            production_hosts=set(),
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {"10.0.0.50": {"icmp": True, "ports": {"443": True}}},
        )
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT probe_started_at, probe_ends_at FROM restore_runs WHERE id = %s", (run_id,))
            row = cur.fetchone()
        self.assertEqual((row["probe_ends_at"] - row["probe_started_at"]).total_seconds(), 630)

    def test_no_green_check_leaves_booting_unknown(self):
        # We don't know how fast it booted — not "it never booted": booting is
        # unknown (shown as "–"), the whole wait is probing.
        nothing = {"10.0.0.50": {"icmp": False, "arp": False, "ports": {"443": False}}}
        res, pt = self._timed_run([nothing], window=30)
        self.assertEqual(res, "failed")
        self.assertIsNone(pt["booting"])
        self.assertEqual(pt["probing"], 30)

    def test_lxc_run_passes_and_boots_via_start_lxc(self):
        # A container restore runs the full pipeline to `passed`, discovers its IP
        # via lxc_nics (no guest agent), and boots with start_lxc (not the VM start).
        run_id = self._run()
        srv = FakeServer()
        res = execute(
            run_id,
            _plan(self.vm_id, guest_type="lxc"),
            srv,
            production_hosts=set(),
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {"10.0.0.50": {"icmp": True, "ports": {"443": True}}},
        )
        self.assertEqual(res, "passed")
        self.assertIn("lxc_nics", srv.calls)
        self.assertIn("start_lxc", srv.calls)
        self.assertNotIn("start", srv.calls)  # the VM boot path is not used for a container
        self.assertIn("rewrite_config_for_sandbox", srv.calls)

    def test_cancel_tears_down_and_records_cancelled(self):
        run_id = self._run()
        srv = FakeServer()
        res = execute(
            run_id,
            _plan(self.vm_id, hold_on_failure=True),  # hold must NOT keep a cancelled env
            srv,
            production_hosts=set(),
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {},
            should_cancel=lambda: True,
        )
        self.assertEqual(res, "cancelled")
        self.assertEqual(self._restore_test_count(), 0)  # no test row for a cancel
        self.assertIn("destroy", srv.calls)  # environment torn down
        self.assertEqual(db_restore.get_run(run_id)["status"], "cancelled")

    def test_failed_with_hold_keeps_vm_discards_helper(self):
        run_id = self._run()
        srv = FakeServer()
        res = execute(
            run_id,
            _plan(self.vm_id, hold_on_failure=True),
            srv,
            production_hosts=set(),
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {"10.0.0.50": {"icmp": False, "ports": {"443": False}}},
        )
        self.assertEqual(res, "held")
        self.assertEqual(self._restore_test_count(), 0)
        self.assertEqual(db_restore.get_run(run_id)["status"], "held")
        # The helper is discarded (its mgmt IP freed) but the VM is kept: the run
        # no longer reserves a helper_vmid / mgmt_ip.
        self.assertIn("destroy", srv.calls)
        run = db_restore.get_run(run_id)
        self.assertIsNone(run["helper_vmid"])
        self.assertIsNone(run["mgmt_ip"])

    def test_failed_without_hold_tears_down_and_schedules_retry(self):
        run_id = self._run()
        srv = FakeServer()
        res = execute(
            run_id,
            _plan(self.vm_id, hold_on_failure=False),
            srv,
            production_hosts=set(),
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {"10.0.0.50": {"icmp": False, "ports": {"443": False}}},
        )
        self.assertEqual(res, "failed")
        self.assertEqual(self._restore_test_count(), 0)
        self.assertIn("destroy", srv.calls)
        self.assertIsNotNone(self._next_run())  # retry armed

    def test_limited_when_no_primary_ip(self):
        run_id = self._run()
        srv = FakeServer()
        res = execute(
            run_id,
            _plan(self.vm_id, primary_ip=None),
            srv,
            production_hosts=set(),
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {},
        )
        self.assertEqual(res, "limited")
        self.assertEqual(self._restore_test_count(), 1)

    def test_probe_discovers_ip_via_guest_agent_when_none_recorded(self):
        run_id = self._run()

        class Srv(FakeServer):
            def guest_agent_nics(self, vmid):
                self.calls.append("guest_agent_nics")
                return [("10.0.0.77", 24)]

        srv = Srv()
        res = execute(
            run_id,
            _plan(self.vm_id, primary_ip=None),
            srv,
            production_hosts=set(),
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, ip, t: {"10.0.0.77": {"icmp": True, "ports": {"443": True}}},
        )
        self.assertEqual(res, "passed")  # IP discovered from the agent, then probed
        self.assertIn("guest_agent_nics", srv.calls)

    def test_live_agent_ip_overrides_the_planned_ip(self):
        # A static guest kept its own IP and never took our DHCP: the live agent IP
        # (in a subnet we did not plan for) is probed, not the planned fallback.
        run_id = self._run()

        class Srv(FakeServer):
            def guest_agent_nics(self, vmid):
                return [("10.71.202.20", 24)]

        probed = {}

        def probe_fn(s, hv, targets):
            probed["targets"] = targets
            return {"10.71.202.20": {"icmp": True, "ports": {"443": True}}}

        res = execute(
            run_id,
            _plan(self.vm_id, primary_ip="10.9.0.200", sandbox_prefix=24, probe_override=None),
            Srv(),
            production_hosts=set(),
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=probe_fn,
        )
        self.assertEqual(res, "passed")
        self.assertEqual(probed["targets"], [{"ip": "10.71.202.20", "ports": [443], "prefix": 24}])

    def test_operator_override_is_not_replaced_by_the_agent_ip(self):
        # When the operator set an override, the agent IP must NOT win.
        run_id = self._run()

        class Srv(FakeServer):
            def guest_agent_nics(self, vmid):
                return [("10.71.202.20", 24)]

        probed = {}

        def probe_fn(s, hv, targets):
            probed["targets"] = targets
            return {"10.0.0.50": {"icmp": True, "ports": {"443": True}}}

        res = execute(
            run_id,
            _plan(self.vm_id, primary_ip="10.0.0.50", probe_override="10.0.0.50/24"),
            Srv(),
            production_hosts=set(),
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=probe_fn,
        )
        self.assertEqual(res, "passed")
        self.assertEqual(probed["targets"][0]["ip"], "10.0.0.50")

    def test_without_a_guest_agent_the_address_heard_on_the_sandbox_network_is_probed(self):
        # The agent never answers. From the third round on the helper has heard the VM's own address in its
        # ARP packets; the test probes it and passes without any agent.
        from app.services.restore_worker import _probe_loop

        state = {"asks": 0, "probed": []}

        class Srv:
            agent_said = "QEMU guest agent is not running"

            def guest_agent_nics(self, vmid):
                return []

            def wire_nics(self, vmid, mgmt_ip):
                state["asks"] += 1
                return [("10.250.10.6", 30)] if state["asks"] >= 3 else []

            def __getattr__(self, name):
                return lambda *a, **k: None

        clock = {"t": 0.0}

        def probe_fn(s, hv, targets):
            state["probed"].append((targets[0]["ip"], targets[0]["prefix"]))
            return {targets[0]["ip"]: {"icmp": targets[0]["ip"] == "10.250.10.6", "ports": {"443": True}}}

        plan = _plan(self.vm_id, primary_ip="10.9.0.200", probe_override=None, first_delay=0, interval=10, window=300)
        res, checks = _probe_loop(
            Srv(),
            plan,
            now=lambda: clock["t"],
            sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
            probe_fn=probe_fn,
            boot_at=0.0,
        )
        self.assertEqual(res, "passed")
        self.assertEqual(state["probed"][0][0], "10.9.0.200")  # the fallback while nothing is heard
        self.assertEqual(state["probed"][-1], ("10.250.10.6", 30))
        self.assertIn("address heard on the sandbox network (ARP): 10.250.10.6 20 s after the start", checks["agent"])

    def test_probes_dhcp_ip_until_the_agent_reports_then_switches(self):
        # No override: while the guest agent has no IP we probe the DHCP-assigned
        # management-range IP (.200); as soon as the agent reports its own IP we
        # switch to that (the helper reaches it in its own subnet).
        from app.services.restore_worker import _probe_loop

        state = {"polls": 0, "probed": []}

        class Srv:
            def guest_agent_nics(self, vmid):
                state["polls"] += 1
                return [("10.250.10.6", 24)] if state["polls"] >= 3 else []

            def __getattr__(self, name):
                return lambda *a, **k: None

        clock = {"t": 0.0}

        def probe_fn(s, hv, targets):
            state["probed"].append(targets[0]["ip"])
            # .200 never answers (static guest); the agent IP does.
            return {targets[0]["ip"]: {"icmp": targets[0]["ip"] == "10.250.10.6", "ports": {"443": True}}}

        plan = _plan(self.vm_id, primary_ip="10.9.0.200", probe_override=None, first_delay=0, interval=10, window=300)
        res, _ = _probe_loop(
            Srv(),
            plan,
            now=lambda: clock["t"],
            sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
            probe_fn=probe_fn,
        )
        self.assertEqual(res, "passed")
        self.assertEqual(state["probed"][0], "10.9.0.200")  # DHCP IP tried while waiting
        self.assertIn("10.250.10.6", state["probed"])  # switched to the agent IP

    def test_each_check_carries_when_it_first_answered_after_the_start(self):
        from app.services import restore_probe
        from app.services.restore_worker import _probe_loop

        clock = {"t": 100.0}

        class Srv:
            agent_said = "no answer after 3.0 s (limit 3 s): timed out"

            def guest_agent_nics(self, vmid):
                return [("10.250.10.6", 24)] if clock["t"] >= 140 else []

            def __getattr__(self, name):
                return lambda *a, **k: None

        def probe_fn(s, hv, targets):
            ip, t = targets[0]["ip"], clock["t"]
            real = ip == "10.250.10.6"
            return {ip: {"icmp": real and t >= 150, "arp": real, "ports": {"445": real and t >= 170}}}

        plan = _plan(self.vm_id, primary_ip="100.64.0.200", probe_override=None, first_delay=10, interval=10,
                     window=300, tcp_ports=[445])  # fmt: skip
        res, checks = _probe_loop(
            Srv(),
            plan,
            now=lambda: clock["t"],
            sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
            probe_fn=probe_fn,
            boot_at=90.0,  # the start command, 10 s before the loop
        )
        self.assertEqual(res, "passed")
        self.assertEqual(checks[restore_probe.SINCE_BOOT], {"ARP": 50, "ICMP": 60, "TCP 445": 80})
        self.assertEqual(checks[restore_probe.AGENT_NOTE], "reported 10.250.10.6 50 s after the start (query 4)")
        chips = {c["label"]: c.get("since") for c in restore_probe.check_chips(checks)}
        self.assertEqual(chips, {"ICMP": "1:00", "ARP": "50 s", "TCP 445": "1:20"})

    def test_a_test_without_an_agent_address_says_what_the_agent_answered(self):
        from app.services import restore_probe
        from app.services.restore_worker import _probe_loop

        clock = {"t": 0.0}

        class Srv:
            agent_said = "no answer after 3.0 s (limit 3 s): timed out"

            def guest_agent_nics(self, vmid):
                return []

            def __getattr__(self, name):
                return lambda *a, **k: None

        def probe_fn(s, hv, targets):
            return {targets[0]["ip"]: {"icmp": False, "arp": False, "ports": {}}}

        plan = _plan(self.vm_id, primary_ip="100.64.0.200", probe_override=None, first_delay=0, interval=10, window=20)
        res, checks = _probe_loop(
            Srv(),
            plan,
            now=lambda: clock["t"],
            sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
            probe_fn=probe_fn,
        )
        self.assertEqual(res, "failed")
        self.assertNotIn(restore_probe.SINCE_BOOT, checks)
        self.assertEqual(
            checks[restore_probe.AGENT_NOTE],
            "no address in 3 queries up to 20 s after the start; last answer: "
            "no answer after 3.0 s (limit 3 s): timed out",
        )

    def _updating_guest(self, busy_until, up_at, *, window=300):
        """A guest that works until `busy_until` and answers from `up_at` (None: never): (result, seconds, checks)."""
        from app.services.restore_worker import _probe_loop

        clock = {"t": 0.0}

        class Srv:
            def guest_agent_nics(self, vmid):
                return [("10.250.10.6", 24)] if up_at is not None and clock["t"] >= up_at else []

            def guest_activity(self, vmid, guest_type="qemu"):
                working = clock["t"] < busy_until
                return {"cores": 1.2 if working else 0.02, "write_bps": 9e6 if working else 2e4}

            def __getattr__(self, name):
                return lambda *a, **k: None

        def probe_fn(s, hv, targets):
            up = targets[0]["ip"] == "10.250.10.6"
            return {targets[0]["ip"]: {"icmp": up, "arp": up, "ports": {"443": up}}}

        plan = _plan(self.vm_id, primary_ip="100.64.0.200", probe_override=None, first_delay=0, interval=10,
                     window=window)  # fmt: skip
        res, checks = _probe_loop(
            Srv(),
            plan,
            now=lambda: clock["t"],
            sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
            probe_fn=probe_fn,
        )
        return res, clock["t"], checks

    def test_a_guest_that_is_working_is_waited_for_past_the_window(self):
        # Seen live: a Windows guest finishing its updates on the first boot answered nothing for longer than
        # the window of 5 minutes, and its test failed on the fallback address.
        res, waited, checks = self._updating_guest(busy_until=900, up_at=960)
        self.assertEqual((res, waited), ("passed", 960.0))
        self.assertNotIn("busy", checks)
        self.assertEqual(
            checks["activity"],
            "working until 14:50 after the start (last 1.2 CPU cores, 8.6 MiB/s written); "
            "then quiet (0.0 CPU cores, 0.0 MiB/s written)",
        )

    def test_once_the_guest_is_quiet_the_window_is_all_it_gets(self):
        res, waited, checks = self._updating_guest(busy_until=600, up_at=None)
        self.assertEqual((res, waited), ("failed", 890.0))  # last seen working at 590, plus the window
        res, waited, checks = self._updating_guest(busy_until=0, up_at=None)
        self.assertEqual((res, waited), ("failed", 300.0))
        self.assertEqual(checks["activity"], "never seen working (0.0 CPU cores, 0.0 MiB/s written)")

    def test_thirty_minutes_after_the_start_the_test_ends_whatever_the_guest_does(self):
        res, waited, checks = self._updating_guest(busy_until=10**6, up_at=None)
        self.assertEqual((res, waited), ("failed", 1800.0))
        self.assertNotIn("busy", checks)
        # a window of its own beyond that is kept
        res, waited, _ = self._updating_guest(busy_until=0, up_at=None, window=2400)
        self.assertEqual((res, waited), ("failed", 2400.0))

    def test_dhcp_ip_is_probed_first_when_the_agent_reports_it(self):
        # Our DHCP handed out .200 and the agent reports it next to the guest's other
        # real IP: .200 goes first, the other real IP is still probed after it.
        from app.services.restore_worker import _probe_loop

        seen = {}

        class Srv:
            def guest_agent_nics(self, vmid):
                return [("10.250.10.6", 24), ("100.64.0.200", 24)]

            def __getattr__(self, name):
                return lambda *a, **k: None

        def probe_fn(s, hv, targets):
            seen["ips"] = [t["ip"] for t in targets]
            return {"100.64.0.200": {"icmp": True, "ports": {"443": True}}}

        plan = _plan(self.vm_id, primary_ip="100.64.0.200", probe_override=None, first_delay=0, interval=0, window=0)
        res, _ = _probe_loop(Srv(), plan, now=lambda: 0.0, sleep=lambda s: None, probe_fn=probe_fn)
        self.assertEqual(res, "passed")
        self.assertEqual(seen["ips"], ["100.64.0.200", "10.250.10.6"])

    def test_a_failed_probe_pass_is_retried_not_fatal(self):
        # The helper call timed out once (slow pass): the run keeps probing and
        # passes on the next pass instead of ending as "error".
        from app.services.restore_worker import _probe_loop

        calls = {"n": 0}

        class Srv:
            def guest_agent_nics(self, vmid):
                return [("100.64.0.200", 24)]

            def __getattr__(self, name):
                return lambda *a, **k: None

        def probe_fn(s, hv, targets):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("restore helper agent /probe timed out")
            return {"100.64.0.200": {"icmp": True, "ports": {"443": True}}}

        clock = {"t": 0.0}
        plan = _plan(self.vm_id, primary_ip="100.64.0.200", probe_override=None, first_delay=0, interval=10, window=300)
        res, _ = _probe_loop(
            Srv(),
            plan,
            now=lambda: clock["t"],
            sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
            probe_fn=probe_fn,
        )
        self.assertEqual(res, "passed")
        self.assertEqual(calls["n"], 2)

    def test_a_probe_failure_on_the_last_pass_is_raised(self):
        from app.services.restore_worker import _probe_loop

        class Srv:
            def guest_agent_nics(self, vmid):
                return [("100.64.0.200", 24)]

            def __getattr__(self, name):
                return lambda *a, **k: None

        def probe_fn(s, hv, targets):
            raise RuntimeError("helper gone")

        plan = _plan(self.vm_id, primary_ip="100.64.0.200", probe_override=None, first_delay=0, interval=0, window=0)
        with self.assertRaises(RuntimeError):
            _probe_loop(Srv(), plan, now=lambda: 0.0, sleep=lambda s: None, probe_fn=probe_fn)

    def test_probes_all_agent_ipv4s_and_greens_across_them(self):
        # The agent reports two IPv4s in different subnets. The prober probes BOTH
        # (the helper adds the first host of each subnet); a check is green if it
        # passed on any IP — here ICMP on one, the port on the other.
        from app.services.restore_worker import _probe_loop

        seen = {}

        class Srv:
            def guest_agent_nics(self, vmid):
                return [("10.250.10.6", 24), ("10.9.9.9", 25)]

            def __getattr__(self, name):
                return lambda *a, **k: None

        def probe_fn(s, hv, targets):
            seen["targets"] = targets
            return {
                "10.250.10.6": {"icmp": True, "ports": {"443": False}},
                "10.9.9.9": {"icmp": False, "ports": {"443": True}},
            }

        plan = _plan(self.vm_id, primary_ip="10.9.0.200", probe_override=None, first_delay=0, interval=0, window=0)
        res, _ = _probe_loop(Srv(), plan, now=lambda: 0.0, sleep=lambda s: None, probe_fn=probe_fn)
        self.assertEqual(res, "passed")  # icmp green on .6, port green on .9.9 → all checks green
        self.assertEqual(
            seen["targets"],
            [
                {"ip": "10.250.10.6", "ports": [443], "prefix": 24},
                {"ip": "10.9.9.9", "ports": [443], "prefix": 25},
            ],
        )

    def test_host_identity_failure_is_error(self):
        run_id = self._run()
        srv = FakeServer()

        def boom(hosts):
            raise RuntimeError("overlap")

        srv.verify_host_identity = boom
        res = execute(run_id, _plan(self.vm_id), srv, production_hosts={"x"}, now=lambda: 0.0, sleep=lambda s: None)
        self.assertEqual(res, "error")
        self.assertEqual(self._restore_test_count(), 0)

    def test_a_backup_whose_efi_disk_does_not_fit_its_config_is_handed_to_the_server(self):
        from unittest import mock

        from app.services import restore_estimate

        run_id = self._run()
        srv = FakeServer()
        srv.preflight_check = lambda source, snapshot_id: (
            "bios: ovmf\nefidisk0: store:vm-100-disk-0,efitype=4m,size=528K\n"
        )
        with mock.patch.object(restore_estimate, "remember", return_value={"efidisk0": {"size": 131072}}):
            execute(run_id, _plan(self.vm_id), srv, production_hosts=set(), now=lambda: 0.0, sleep=lambda s: None)
        self.assertIn("EFI disk in the backup has the 2m format", srv.efi_unfit)
        self.assertIn("restore", srv.calls)  # the test goes on

    def test_preflight_failure_aborts_before_helper(self):
        # A wrong-key pre-flight must fail the run with the real reason and WITHOUT
        # provisioning a helper or starting a restore (no helper churn, clean log).
        run_id = self._run()
        srv = FakeServer()

        def boom(source, snapshot_id):
            raise RuntimeError("backup decryption failed — the PBS encryption key … does not match: wrong key")

        srv.preflight_check = boom
        res = execute(run_id, _plan(self.vm_id), srv, production_hosts=set(), now=lambda: 0.0, sleep=lambda s: None)
        self.assertEqual(res, "error")
        self.assertNotIn("provision_helper", srv.calls)
        self.assertNotIn("restore", srv.calls)
        log = db_restore.get_run(run_id)["log"] or ""
        self.assertIn("Restore failed", log)
        self.assertIn("decryption failed", log)
        self.assertNotIn("no NIC configured", log)

    def test_promote_held_writes_passed_and_reaps(self):
        run_id = self._run()
        db_restore.update_run(run_id, status="held", result="failed", restore_vmid=9000, helper_vmid=9001)
        srv = FakeServer()
        promote_held(run_id, _plan(self.vm_id), srv)
        self.assertEqual(self._restore_test_count(), 1)
        self.assertEqual(db_restore.get_run(run_id)["result"], "passed")
        self.assertIn("destroy", srv.calls)

    def test_reconcile_marks_running_as_error(self):
        # No restore server configured in the test DB → a running run can't be
        # resumed or reached, so it is marked error.
        run_id = self._run()
        db_restore.update_run(run_id, status="running")
        reconcile_on_startup()
        self.assertEqual(db_restore.get_run(run_id)["status"], "error")

    def test_resumed_run_records_phase_timings(self):
        # A deploy hit mid-copy: the marks from before the restart plus those the
        # resume adds give the full breakdown, as for an uninterrupted run.
        from datetime import UTC, datetime, timedelta

        run_id = self._run()
        t0 = datetime.now(UTC) - timedelta(hours=6)
        db_restore.update_run(run_id, status="running", restore_vmid=9000, helper_vmid=9001, started_at=t0)
        with db.connect() as conn, conn.cursor() as cur:
            marks = [
                ["preflight", t0 + timedelta(seconds=5)],
                ["helper", t0 + timedelta(seconds=8)],
                ["restoring", t0 + timedelta(seconds=20)],
            ]
            cur.execute(
                "UPDATE restore_runs SET phase_marks = %s::jsonb WHERE id = %s",
                (json.dumps([[p, ts.isoformat()] for p, ts in marks]), run_id),
            )
            conn.commit()

        class NotRunning(FakeServer):
            def is_running(self, vmid, is_lxc=False):
                return False

        res = resume_run(
            run_id,
            _plan(self.vm_id),
            NotRunning(),
            "UPID:restore:abcd",
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {"10.0.0.50": {"icmp": True, "ports": {"443": True}}},
        )
        self.assertEqual(res, "passed")
        pt = db_restore.get_run(run_id)["phase_timings"]
        self.assertEqual((pt["setup"], pt["preflight"], pt["helper"]), (5, 3, 12))
        self.assertGreater(pt["restoring"], 5 * 3600)
        self.assertEqual(set(pt), {"setup", "preflight", "helper", "restoring", "network", "booting", "probing"})

    def test_resume_reattaches_and_preserves_present_helper(self):
        # A deploy mid-restore must NOT kill the helper. Resume re-attaches to the
        # running task and, since the helper is still present, leaves it alone.
        run_id = self._run()
        db_restore.update_run(
            run_id,
            status="running",
            restore_vmid=9000,
            helper_vmid=9001,
            task_upid="UPID:restore:abcd",
            phase="finalizing",  # stale phase from the restore's last 100% progress
        )
        srv = FakeServer()  # exists() → True, so the helper is present
        res = resume_run(
            run_id,
            _plan(self.vm_id),
            srv,
            "UPID:restore:abcd",
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {"10.0.0.50": {"icmp": True, "ports": {"443": True}}},
        )
        self.assertEqual(res, "passed")
        self.assertIn("poll_task", srv.calls)  # re-attached to the running task
        self.assertIn("ensure_sandbox_bridge", srv.calls)  # bridge re-ensured
        self.assertNotIn("provision_helper", srv.calls)  # present helper kept, not rebuilt
        self.assertEqual(db_restore.get_run(run_id)["result"], "passed")
        # The resume must advance past the stale "finalizing" so the card doesn't
        # show "Cache-Flush" while it is really probing.
        self.assertEqual(db_restore.get_run(run_id)["phase"], "probing")

    def test_resume_measures_duration_from_recorded_start(self):
        # A deploy 20 minutes into a run resumes it; the duration must cover the
        # whole run (from started_at), not just the tail after the resume.
        from datetime import UTC, datetime, timedelta

        run_id = self._run()
        db_restore.update_run(
            run_id,
            status="running",
            restore_vmid=9000,
            helper_vmid=9001,
            started_at=datetime.now(UTC) - timedelta(minutes=20),
        )
        resume_run(
            run_id,
            _plan(self.vm_id),
            FakeServer(),
            "UPID:restore:abcd",
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {"10.0.0.50": {"icmp": True, "ports": {"443": True}}},
        )
        self.assertGreaterEqual(db_restore.get_run(run_id)["duration_seconds"], 20 * 60)

    def test_a_resumed_run_reads_the_backup_config_again_before_the_guest_starts(self):
        # the app restarted during the copy: the new server object must judge CPU model and EFI disk too
        run_id = self._run()
        db_restore.update_run(
            run_id, status="running", restore_vmid=9000, helper_vmid=9001, data_profile={"efidisk0": {"size": 131072}}
        )
        srv = FakeServer()
        asked = []

        def config_of(source, snapshot_id):
            asked.append(snapshot_id)
            return "bios: ovmf\nefidisk0: store:vm-100-disk-0,efitype=4m,size=528K\n"

        srv.preflight_check = config_of
        resume_run(
            run_id,
            _plan(self.vm_id),
            srv,
            "UPID:restore:abcd",
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {"10.0.0.50": {"icmp": True, "ports": {"443": True}}},
        )
        self.assertEqual(len(asked), 1)
        self.assertIn("EFI disk in the backup has the 2m format", srv.efi_unfit)

    def test_resume_rebuilds_only_a_missing_helper(self):
        run_id = self._run()
        db_restore.update_run(run_id, status="running", restore_vmid=9000, helper_vmid=9001)

        class HelperGone(FakeServer):
            def exists(self, vmid, is_lxc=False):
                self.calls.append("exists")
                return not is_lxc  # restore VM present, helper (lxc) gone

        srv = HelperGone()
        res = resume_run(
            run_id,
            _plan(self.vm_id),
            srv,
            "UPID:restore:abcd",
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {"10.0.0.50": {"icmp": True, "ports": {"443": True}}},
        )
        self.assertEqual(res, "passed")
        self.assertIn("provision_helper", srv.calls)  # gone helper rebuilt

    def test_resume_requeues_a_run_interrupted_before_its_restore(self):
        # A deploy hit while the helper was coming up: no restore task, no VM.
        # Nothing to resume — drop the helper and put the run back in the queue
        # instead of letting the stuck self-heal end it as an error.
        run_id = self._run()
        db_restore.update_run(run_id, status="running", restore_vmid=9000, helper_vmid=9001, phase="helper")

        class NoVm(FakeServer):
            def exists(self, vmid, is_lxc=False):
                self.calls.append(f"exists:{vmid}")
                return vmid == 9001  # only the half-built helper

        srv = NoVm()
        res = resume_run(run_id, _plan(self.vm_id), srv, None, now=lambda: 0.0, sleep=lambda s: None)
        self.assertEqual(res, "queued")
        self.assertIn("destroy", srv.calls)
        self.assertNotIn("start", srv.calls)
        run = db_restore.get_run(run_id)
        self.assertEqual(run["status"], "queued")
        self.assertIsNone(run["started_at"])
        self.assertIsNone(run["helper_vmid"])
        self.assertIsNone(run["result"])

    def test_resume_does_not_requeue_once_the_restore_began(self):
        # Phase "restoring" without a persisted UPID (deploy right after the task
        # started): must take the normal resume path, never start over.
        run_id = self._run()
        db_restore.update_run(run_id, status="running", restore_vmid=9000, helper_vmid=9001, phase="restoring")
        res = resume_run(
            run_id,
            _plan(self.vm_id),
            FakeServer(),
            None,
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {"10.0.0.50": {"icmp": True, "ports": {"443": True}}},
        )
        self.assertEqual(res, "passed")
        self.assertNotEqual(db_restore.get_run(run_id)["status"], "queued")

    def test_resume_leaves_a_still_locked_restore_running(self):
        # The restore is still copying (VM locked): resume must tear NOTHING down
        # and leave the run 'running' for the next pass.
        run_id = self._run()
        db_restore.update_run(run_id, status="running", restore_vmid=9000, helper_vmid=9001)

        class Locked(FakeServer):
            def wait_unlocked(self, vmid, **k):
                self.calls.append("wait_unlocked")
                raise RuntimeError("VM is locked (create)")

        srv = Locked()
        res = resume_run(
            run_id,
            _plan(self.vm_id),
            srv,
            "UPID:restore:abcd",
            now=lambda: 0.0,
            sleep=lambda s: None,
            probe_fn=lambda s, hv, t: {},
        )
        self.assertEqual(res, "running")
        self.assertEqual(db_restore.get_run(run_id)["status"], "running")  # left running
        self.assertNotIn("destroy", srv.calls)  # the live restore VM is untouched
        self.assertNotIn("provision_helper", srv.calls)
        self.assertNotIn("rewrite_nics", srv.calls)

    def test_teardown_returns_only_when_the_host_no_longer_lists_the_guests(self):
        # exists() reads an unreachable host as "not there" and skipped the helper: the next run met "CT 9001
        # already exists". The host's own list decides, and a guest still listed is destroyed again.
        from app.services.restore_worker import _teardown

        plan = _plan(self.vm_id)

        class Lingering(FakeServer):
            lists = 0

            def exists(self, vmid, is_lxc=False):
                return False  # the hiccup: nothing seems to be there

            def present_vmids(self):
                self.lists += 1
                if self.lists == 1:
                    raise RuntimeError("host not reachable")
                return {plan.helper_vmid, 4711} if self.lists < 4 else {4711}

            def destroy(self, vmid, is_lxc=False):
                self.calls.append(f"destroy:{vmid}:{is_lxc}")

        srv, waits = Lingering(), []
        _teardown(srv, plan, sleep=waits.append)
        self.assertEqual(srv.lists, 4)  # asked until the helper was gone
        self.assertEqual(srv.calls.count(f"destroy:{plan.helper_vmid}:True"), 2)
        self.assertFalse(any(c.startswith("destroy:4711") for c in srv.calls))  # a foreign guest is not ours
        self.assertEqual(len(waits), 3)

    def test_teardown_skips_shutdown_when_vm_absent(self):
        from app.services.restore_worker import _teardown

        class Absent(FakeServer):
            def exists(self, vmid, is_lxc=False):
                self.calls.append("exists")
                return False

        srv = Absent()
        _teardown(srv, _plan(self.vm_id))
        self.assertNotIn("shutdown", srv.calls)  # no blind shutdown of a VM that isn't there
        self.assertNotIn("destroy", srv.calls)
        self.assertIn("reap", srv.calls)  # the reaper still runs as the safety net


def test_seconds_since_handles_naive_aware_and_missing():
    from datetime import UTC, datetime, timedelta

    from app.services.restore_worker import _seconds_since

    assert _seconds_since(None) is None
    assert 595 <= _seconds_since(datetime.now(UTC) - timedelta(minutes=10)) <= 605
    naive = (datetime.now(UTC) - timedelta(minutes=10)).replace(tzinfo=None)
    assert 595 <= _seconds_since(naive) <= 605
