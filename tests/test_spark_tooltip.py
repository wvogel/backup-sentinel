import unittest
from datetime import date

from app.i18n import set_language
from app.web.common import spark_tooltip


class SparkTooltipTests(unittest.TestCase):
    def setUp(self) -> None:
        set_language("de")

    def test_incremental_day_with_all_details(self) -> None:
        day = {
            "date": date(2026, 10, 8),
            "status": "ok",
            "size_bytes": 42 * 1024**3,
            "duration_seconds": 305,
            "throughput_bps": int(43.6 * 1024**2),
            "reused_pct": 90,
            "full_backup": False,
        }
        self.assertEqual(spark_tooltip(day), "08.10.: ok · 42 GiB · 5 min · ⌀ 44 MiB/s · 90 % wiederverwendet")

    def test_full_run_and_long_duration(self) -> None:
        day = {"date": date(2026, 10, 9), "status": "ok", "duration_seconds": 185000, "full_backup": True}
        self.assertEqual(spark_tooltip(day), "09.10.: ok · 51 h · Voll-Lauf")

    def test_day_without_backup(self) -> None:
        self.assertEqual(spark_tooltip({"date": date(2026, 10, 1), "status": "none"}), "01.10.: kein Backup")


if __name__ == "__main__":
    unittest.main()


class RestoreStatusTooltipTests(unittest.TestCase):
    def test_lists_every_probed_ip_with_per_check_detail(self):
        from app.web.common import restore_status_tooltip

        run = {
            "result": "limited",
            "checks": {
                "10.70.101.50": {"icmp": True, "ports": {"80": True, "443": False}},
                "10.70.203.10": {"icmp": True, "ports": {"80": True, "443": True}},
            },
        }
        tip = restore_status_tooltip(run)
        lines = tip.split("\n")
        assert lines[0] == "eingeschränkt"
        assert "10.70.101.50: ICMP ✓ · :80 ✓ · :443 ✗" in lines
        assert "10.70.203.10: ICMP ✓ · :80 ✓ · :443 ✓" in lines

    def test_error_run_shows_the_error(self):
        from app.web.common import restore_status_tooltip

        tip = restore_status_tooltip({"result": "error", "checks": {"error": "boom"}})
        assert tip == "Fehler (Infrastruktur)\nboom"

    def test_no_checks_is_just_the_word(self):
        from app.web.common import restore_status_tooltip

        assert restore_status_tooltip({"status": "queued", "checks": None}) == ""


def test_restore_check_chips_union_across_ips():
    from app.web.common import restore_check_chips

    checks = {
        "10.0.0.5": {"icmp": False, "arp": True, "ports": {"3389": False, "445": True}},
        "10.0.1.5": {"icmp": True, "arp": False, "ports": {"3389": True}},
    }
    assert restore_check_chips(checks) == [
        {"label": "ICMP", "ok": True},
        {"label": "ARP", "ok": True},
        {"label": "TCP 3389", "ok": True},
        {"label": "TCP 445", "ok": True},
    ]


def test_restore_check_chips_skips_unrequired_icmp_and_non_probe_results():
    from app.web.common import restore_check_chips

    assert restore_check_chips({"10.0.0.5": {"icmp": None, "arp": False, "ports": {}}}) == [
        {"label": "ARP", "ok": False}
    ]
    assert restore_check_chips({"error": "boom"}) == []
    assert restore_check_chips(None) == []


def test_restore_tooltip_and_chips_show_when_a_check_first_answered_and_what_the_agent_said():
    from app.web.common import restore_check_chips, restore_status_tooltip

    checks = {
        "10.0.0.5": {"icmp": True, "arp": True, "ports": {"445": True, "3389": False}},
        "since_boot": {"ICMP": 48, "ARP": 46, "TCP 445": 96, "TCP 3389": 70},
        "agent": "reported 10.0.0.5 40 s after the start (query 3)",
    }
    assert restore_check_chips(checks) == [
        {"label": "ICMP", "ok": True, "since": "48 s"},
        {"label": "ARP", "ok": True, "since": "46 s"},
        {"label": "TCP 445", "ok": True, "since": "1:36"},
        {"label": "TCP 3389", "ok": False},  # answered once, not at the end: no time beside a red check
    ]
    set_language("de")
    tip = restore_status_tooltip({"result": "limited", "checks": checks})
    assert "⏱ ICMP 48 s · ARP 46 s · TCP 445 1:36" in tip
    assert "Gast-Agent: meldete 10.0.0.5 40 s nach dem Start (Abfrage 3)" in tip


def test_a_kept_screens_tooltip_says_when_it_was_taken_and_how_long_after_the_start():
    from app.web.common import restore_screen_tip

    tip = restore_screen_tip({"t": 1798106752, "since_boot": 130, "text": False})
    assert tip.startswith("Aufgenommen: 24.12.2026 ")
    assert tip.endswith(" · 2:10 nach Start")
    assert " · " not in restore_screen_tip({"t": 1798106752, "since_boot": None, "text": False})


def test_the_tooltip_draws_the_picture_an_element_names():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    assert "target.dataset.tooltipImage" in (root / "static/js/common.js").read_text()
    for name in ("restore.html", "_vm_restore_tests.html"):
        page = (root / "templates" / name).read_text()
        assert 'data-tooltip-image="/restore/runs/' in page  # the picture in the tooltip ...
        assert '/screen.png" target="_blank"' in page  # ... and a click opens it
