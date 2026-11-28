"""Settings resolver of the backup conductor (pure, no DB)."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from app.services.conductor.settings import (
    DAILY_DEFAULT,
    DEFAULT_WINDOWS,
    OFFSITE_DEFAULT,
    WEEKLY_DEFAULT,
    in_window,
    resolve_guest,
    resolve_retention,
)

BERLIN = ZoneInfo("Europe/Berlin")
CLUSTER = {"default_storage": "pbs-a", "default_offsite_route": 7, "default_fleecing": "local-lvm"}
VM = {"is_template": False}
STORAGES = {"pbs-a", "pbs-b"}


def test_untouched_guest_gets_cluster_default():
    plan = resolve_guest(VM, None, CLUSTER, None, STORAGES)
    assert plan.backup is True
    assert plan.storage == "pbs-a"
    assert plan.cadence == "daily"
    assert plan.route_id == 7
    assert plan.problem is None


def test_backup_none():
    assert resolve_guest(VM, {"c_backup": "none"}, CLUSTER, None, STORAGES).backup is False


def test_template_defaults_to_no_backup():
    tpl = {"is_template": True}
    assert resolve_guest(tpl, None, CLUSTER, None, STORAGES).backup is False
    assert resolve_guest(tpl, {"c_backup": "default"}, CLUSTER, None, STORAGES).backup is False


def test_template_with_explicit_storage():
    plan = resolve_guest({"is_template": True}, {"c_backup": "storage", "c_storage": "pbs-b"}, CLUSTER, None, STORAGES)
    assert plan.backup is True and plan.storage == "pbs-b" and plan.problem is None


def test_no_default_target_is_a_problem_not_a_skip():
    plan = resolve_guest(VM, None, {"default_storage": None}, None, STORAGES)
    assert plan.backup is True
    assert plan.storage is None
    assert plan.problem == "no_default_target"


def test_unknown_storage():
    plan = resolve_guest(VM, {"c_backup": "storage", "c_storage": "gone"}, CLUSTER, None, STORAGES)
    assert (plan.backup, plan.storage, plan.problem) == (True, "gone", "unknown_storage")


def test_cadence_and_offsite():
    assert resolve_guest(VM, {"c_cadence": "weekly"}, CLUSTER, None, STORAGES).cadence == "weekly"
    assert resolve_guest(VM, {"c_offsite": "none"}, CLUSTER, None, STORAGES).route_id is None
    assert resolve_guest(VM, {"c_offsite": "route", "c_route_id": 3}, CLUSTER, None, STORAGES).route_id == 3


def test_fleecing_precedence():
    def fl(policy, node):
        return resolve_guest(VM, policy, CLUSTER, node, STORAGES).fleecing

    assert fl(None, None) == "local-lvm"
    assert fl(None, {"fleecing": "node-store"}) == "node-store"
    assert fl(None, {"fleecing": ""}) == ""
    assert fl({"c_fleecing": "guest-store"}, {"fleecing": "node-store"}) == "guest-store"
    assert fl({"c_fleecing": ""}, {"fleecing": "node-store"}) == ""
    assert fl({"c_fleecing": None}, {"fleecing": None}) == "local-lvm"


def test_retention():
    own = {"keep-last": 2}
    assert resolve_retention(own, "weekly", {"retention_weekly": {"keep-weekly": 9}}, pull_target=False) == own
    assert resolve_retention(None, "weekly", None, pull_target=False) == WEEKLY_DEFAULT
    assert resolve_retention(None, "daily", None, pull_target=False) == DAILY_DEFAULT
    assert resolve_retention(None, None, None, pull_target=False) == DAILY_DEFAULT
    assert resolve_retention(None, "daily", None, pull_target=True) == OFFSITE_DEFAULT
    ns = {"retention_daily": {"keep-daily": 10}, "retention_weekly": {"keep-weekly": 3}}
    assert resolve_retention(None, "daily", ns, pull_target=False) == {"keep-daily": 10}
    assert resolve_retention(None, "weekly", ns, pull_target=False) == {"keep-weekly": 3}
    assert resolve_retention(None, None, ns, pull_target=False) == {"keep-daily": 10}


def _at(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=BERLIN)


def test_in_window_weekend():
    inside, end = in_window(DEFAULT_WINDOWS, _at(2026, 11, 28, 12, 0), BERLIN)  # Saturday
    assert inside
    assert end == _at(2026, 11, 30, 7, 0).astimezone(UTC)
    assert end.tzinfo is not None


def test_in_window_friday_1759_outside():
    assert in_window(DEFAULT_WINDOWS, _at(2026, 11, 27, 17, 59), BERLIN) == (False, None)
    assert in_window(DEFAULT_WINDOWS, _at(2026, 11, 27, 18, 0), BERLIN)[0]


def test_window_end_exact_is_outside():
    assert in_window(DEFAULT_WINDOWS, _at(2026, 11, 30, 7, 0), BERLIN) == (False, None)
    assert in_window(DEFAULT_WINDOWS, _at(2026, 11, 30, 6, 59), BERLIN)[0]


def test_weeknight_window_and_other_zone_input():
    inside, end = in_window(DEFAULT_WINDOWS, datetime(2026, 11, 24, 18, 0, tzinfo=UTC), BERLIN)  # Tue 19:00 local
    assert inside and end == datetime(2026, 11, 25, 6, 0, tzinfo=UTC)


def test_window_across_dst_change():
    # 2026-03-29 Berlin switches to summer time; Sat 28th 12:00 CET, Monday 07:00 CEST = 05:00 UTC.
    inside, end = in_window(DEFAULT_WINDOWS, _at(2026, 3, 28, 12, 0), BERLIN)
    assert inside
    assert end == datetime(2026, 3, 30, 5, 0, tzinfo=UTC)
    # Sunday after the change, 08:00 CEST: still inside.
    assert in_window(DEFAULT_WINDOWS, _at(2026, 3, 29, 8, 0), BERLIN)[0]
