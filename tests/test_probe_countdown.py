"""Pure tests for the reachability-window countdown on the live restore card."""

from datetime import UTC, datetime, timedelta

from app.web.common import restore_probe_countdown

START = datetime(2026, 11, 15, 8, 0, tzinfo=UTC)


def _run(**over):
    base = {
        "status": "running",
        "phase": "probing",
        "probe_started_at": START,
        "probe_ends_at": START + timedelta(minutes=10),
    }
    base.update(over)
    return base


def test_counts_down_and_fills_the_bar():
    cd = restore_probe_countdown(_run(), now=START + timedelta(minutes=2, seconds=30))
    assert cd == {"remaining": 450, "total": 600, "text": "7:30", "pct": 25.0, "busy": False}


def test_also_runs_while_booting():
    assert restore_probe_countdown(_run(phase="booting"), now=START)["text"] == "10:00"


def test_hours_get_hh_mm_ss():
    run = _run(probe_ends_at=START + timedelta(hours=2))
    assert restore_probe_countdown(run, now=START + timedelta(seconds=1))["text"] == "1:59:59"


def test_never_below_zero():
    cd = restore_probe_countdown(_run(), now=START + timedelta(minutes=11))
    assert (cd["remaining"], cd["text"], cd["pct"]) == (0, "0:00", 100.0)


def test_none_outside_the_window():
    assert restore_probe_countdown(_run(phase="restoring"), now=START) is None
    assert restore_probe_countdown(_run(status="passed"), now=START) is None
    assert restore_probe_countdown(_run(probe_ends_at=None), now=START) is None


def test_the_live_block_says_what_the_guest_is_doing_and_which_checks_are_still_waited_for():
    from datetime import UTC, datetime, timedelta

    from app.web.common import restore_probe_live

    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    run = {
        "status": "running",
        "phase": "booting",
        "phase_marks": [["restoring", "2026-12-20T11:30:00+00:00"], ["booting", "2026-12-20T11:52:48+00:00"]],
        "probe_started_at": now - timedelta(minutes=7),
        "probe_ends_at": now + timedelta(minutes=21),
        "detected_ip": "100.64.0.200",
        "checks": {
            "100.64.0.200": {"icmp": False, "arp": True, "ports": {"445": False}},
            "since_boot": {"ARP": 46},
            "busy": True,
            "load": [3.96, 4.0, 9437184],
            "agent_state": "off",
        },
    }
    live = restore_probe_live(run, now)
    assert (live["elapsed"], live["elapsed_text"]) == (432, "7:12")
    assert (live["busy"], live["left"], live["left_text"], live["pct"]) == (True, 1260, "21:00", 25.0)
    assert (live["cpu_pct"], live["cpus"], live["write_bps"]) == (99, 4, 9437184)  # truncated, never rounded up
    assert (live["agent"], live["ip"]) == ("off", "100.64.0.200")
    assert live["chips"] == [
        {"label": "ICMP", "ok": False},
        {"label": "ARP", "ok": True, "since": "46 s"},
        {"label": "TCP 445", "ok": False},
    ]
    # a quiet guest without figures yet, and nothing outside booting/probing
    quiet = restore_probe_live(run | {"checks": {}}, now)
    assert (quiet["busy"], quiet["cpu_pct"], quiet["agent"], quiet["chips"]) == (False, None, "", [])
    assert restore_probe_live(run | {"phase": "restoring"}, now) is None


def test_a_check_that_answered_once_stays_green_in_the_live_block():
    from datetime import UTC, datetime, timedelta

    from app.web.common import restore_probe_live

    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    run = {
        "status": "running",
        "phase": "probing",
        "probe_started_at": now - timedelta(minutes=7),
        "probe_ends_at": now + timedelta(minutes=3),
        # the last round missed port 80, which answered 46 s after the start; port 9000 never did
        "checks": {
            "10.0.0.5": {"icmp": True, "arp": None, "ports": {"80": False, "9000": False}},
            "since_boot": {"ICMP": 40, "TCP 80": 46},
        },
    }
    assert restore_probe_live(run, now)["chips"] == [
        {"label": "ICMP", "ok": True, "since": "40 s"},
        {"label": "ARP", "ok": False},
        {"label": "TCP 80", "ok": True, "since": "46 s"},
        {"label": "TCP 9000", "ok": False},
    ]


def test_the_live_block_says_when_the_address_was_heard_on_the_test_network():
    from datetime import UTC, datetime, timedelta

    from app.web.common import restore_probe_live

    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    run = {
        "status": "running",
        "phase": "probing",
        "probe_started_at": now - timedelta(minutes=1),
        "probe_ends_at": now + timedelta(minutes=4),
        "checks": {"10.0.0.5": {"icmp": True, "arp": True, "ports": {}}, "agent_state": "wire"},
    }
    assert restore_probe_live(run, now)["agent"] == "wire"
