"""Settings resolver of the backup conductor (pure, no DB)."""

from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

from app.services.conductor import settings as chain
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


# --- The chain of inheritance: guest -> namespace -> PBS -> app -> built-in ---------------------------------


def test_retention_chain_names_the_level_it_comes_from():
    guest, ns, pbs, app = {"keep-last": 2}, {"keep-daily": 10}, {"keep-daily": 20}, {"keep-daily": 40}
    ns_row, pbs_row = {"retention_daily": ns}, {"retention_daily": pbs}
    app_row = {"retention_daily": app}

    def resolved(g, n, p, a):
        return chain.resolve_retention_sourced(g, "daily", n, p, a, pull_target=False)

    assert resolved(guest, ns_row, pbs_row, app_row) == chain.Resolved(guest, "guest")
    assert resolved(None, ns_row, pbs_row, app_row) == chain.Resolved(ns, "namespace")
    assert resolved(None, None, pbs_row, app_row) == chain.Resolved(pbs, "pbs")
    assert resolved(None, {"retention_daily": None}, pbs_row, app_row) == chain.Resolved(pbs, "pbs")
    assert resolved(None, None, None, app_row) == chain.Resolved(app, "app")
    assert resolved(None, None, None, None) == chain.Resolved(DAILY_DEFAULT, "builtin")
    # An empty override is no override (the whole set replaces, an empty set is not a set).
    assert resolved({}, {"retention_daily": {}}, {"retention_daily": {}}, {}) == chain.Resolved(
        DAILY_DEFAULT, "builtin"
    )


def test_retention_chain_by_cadence_and_offsite():
    pbs = {"retention_weekly": {"keep-weekly": 8}, "retention_offsite": {"keep-last": 9}}
    assert chain.resolve_retention_sourced(None, "weekly", None, pbs, None, pull_target=False) == chain.Resolved(
        {"keep-weekly": 8}, "pbs"
    )
    assert chain.resolve_retention_sourced(None, "daily", None, pbs, None, pull_target=False).source == "builtin"
    # A namespace a sync writes into: the offsite retention, whatever the cadence.
    assert chain.resolve_retention_sourced(None, "daily", None, pbs, None, pull_target=True) == chain.Resolved(
        {"keep-last": 9}, "pbs"
    )
    app = {"retention_offsite": {"keep-last": 6}}
    assert chain.resolve_retention_sourced(None, "weekly", None, None, app, pull_target=True) == chain.Resolved(
        {"keep-last": 6}, "app"
    )
    ns = {"retention_weekly": {"keep-last": 3}}
    assert chain.resolve_retention_sourced(None, "daily", ns, pbs, app, pull_target=True) == chain.Resolved(
        {"keep-last": 3}, "namespace"
    )


def test_a_stored_value_equal_to_the_inherited_one_is_still_that_levels():
    inherited = {"keep-daily": 30, "keep-monthly": 6}  # what the built-in says
    ns_row = {"retention_daily": dict(inherited)}
    found = chain.resolve_retention_sourced(None, "daily", ns_row, None, None, pull_target=False)
    assert (found.value, found.source) == (inherited, "namespace")
    assert chain.resolve_gc_interval({"gc_interval_days": 7}, None, None) == chain.Resolved(7, "namespace")
    assert chain.resolve_cluster_value("weekly_day", {"weekly_day": 4}, None) == chain.Resolved(4, "own")


def test_gc_verify_and_pulls_follow_datastore_pbs_app_builtin():
    ds, pbs, app = {"gc_interval_days": 3}, {"gc_interval_days": 5}, {"gc_interval_days": 9}
    assert chain.resolve_gc_interval(ds, pbs, app) == chain.Resolved(3, "namespace")
    assert chain.resolve_gc_interval({"gc_interval_days": None}, pbs, app) == chain.Resolved(5, "pbs")
    assert chain.resolve_gc_interval(None, {}, app) == chain.Resolved(9, "app")
    assert chain.resolve_gc_interval(None, None, {}) == chain.Resolved(7, "builtin")
    assert chain.resolve_verify_recheck(
        None, {"verify_recheck_days": 12}, {"verify_recheck_days": 40}
    ) == chain.Resolved(12, "pbs")
    assert chain.resolve_verify_recheck(None, None, None) == chain.Resolved(30, "builtin")
    assert chain.resolve_pulls({"pulls_per_direction": 2}, {"pulls_per_direction": 3}) == chain.Resolved(2, "pbs")
    assert chain.resolve_pulls(None, {"pulls_per_direction": 3}) == chain.Resolved(3, "app")
    assert chain.resolve_pulls(None, None) == chain.Resolved(1, "builtin")
    assert chain.resolve_link_pulls({"pulls_per_link": 2}, {"pulls_per_link": 3}) == chain.Resolved(2, "pbs")
    assert chain.resolve_link_pulls(None, {"pulls_per_link": 3}) == chain.Resolved(3, "app")
    assert chain.resolve_link_pulls(None, None) == chain.Resolved(8, "builtin")


def test_cluster_times_and_weekday_zero_is_a_value():
    app = {"start_time": "19:15", "weekly_day": 0}
    assert chain.resolve_cluster_value("start_time", {"start_time": time(20, 0)}, app) == chain.Resolved("20:00", "own")
    assert chain.resolve_cluster_value("start_time", {"start_time": None}, app) == chain.Resolved("19:15", "app")
    assert chain.resolve_cluster_value("start_time", None, None) == chain.Resolved("18:30", "builtin")
    assert chain.resolve_cluster_value("night_end", None, None) == chain.Resolved("07:00", "builtin")
    # Monday is 0: a stored 0 must not read as "empty".
    assert chain.resolve_cluster_value("weekly_day", {"weekly_day": 0}, {"weekly_day": 2}) == chain.Resolved(0, "own")
    assert chain.resolve_cluster_value("weekly_day", None, app) == chain.Resolved(0, "app")
    assert chain.resolve_cluster_value("weekly_day", None, None) == chain.Resolved(4, "builtin")


def test_route_windows_and_cycle():
    own = [{"from": [1, "20:00"], "to": [2, "06:00"]}]
    app = {"windows": [{"from": [5, "10:00"], "to": [6, "10:00"]}], "cycle_start": [2, "12:00"]}
    assert chain.resolve_route_value("windows", {"windows": own}, app) == chain.Resolved(own, "own")
    assert chain.resolve_route_value("windows", {"windows": None}, app) == chain.Resolved(app["windows"], "app")
    assert chain.resolve_route_value("windows", None, None) == chain.Resolved(DEFAULT_WINDOWS, "builtin")
    assert chain.resolve_route_value("cycle_start", {"cycle_start": None}, app) == chain.Resolved([2, "12:00"], "app")
    assert chain.resolve_route_value("cycle_start", None, None) == chain.Resolved([4, "18:00"], "builtin")


def test_the_builtin_is_returned_as_a_copy():
    found = chain.resolve_route_value("windows", None, None).value
    found.append("junk")
    assert chain.resolve_route_value("windows", None, None).value == DEFAULT_WINDOWS
    keep = chain.resolve_retention(None, "daily", None, pull_target=False)
    keep["keep-last"] = 1
    assert chain.resolve_retention(None, "daily", None, pull_target=False) == DAILY_DEFAULT


def test_app_defaults_are_read_from_the_settings_store_and_bad_values_are_ignored():
    raw = {
        "conductor.retention_daily": '{"keep-daily": 14}',
        "conductor.retention_weekly": "not json",
        "conductor.retention_offsite": '{"keep-last": "x"}',
        "conductor.gc_interval_days": "3",
        "conductor.verify_recheck_days": "999",  # out of range
        "conductor.start_time": "19:30",
        "conductor.night_end": "25:00",
        "conductor.weekly_day": "0",
        "conductor.windows": '[{"from": [1, "20:00"], "to": [2, "06:00"]}]',
        "conductor.cycle_start": '[3, "09:00"]',
        "conductor.pulls_per_direction": "2",
        "conductor.bogus": "1",
        "unrelated": "1",
    }
    app = chain.parse_app_defaults(raw)
    assert app == {
        "retention_daily": {"keep-daily": 14},
        "gc_interval_days": 3,
        "start_time": "19:30",
        "weekly_day": 0,
        "windows": [{"from": [1, "20:00"], "to": [2, "06:00"]}],
        "cycle_start": [3, "09:00"],
        "pulls_per_direction": 2,
    }
    assert chain.parse_app_defaults({}) == {}


def test_app_default_text_round_trips():
    for field, value in (
        ("retention_daily", {"keep-daily": 14, "keep-monthly": 2}),
        ("windows", [{"from": [1, "20:00"], "to": [2, "06:00"]}]),
        ("cycle_start", [3, "09:00"]),
        ("gc_interval_days", 3),
        ("start_time", "19:30"),
        ("weekly_day", 0),
    ):
        assert chain.parse_app_defaults({"conductor." + field: chain.app_default_text(value)}) == {field: value}


def test_a_stored_gc_interval_over_the_history_resolves_to_30_days():
    assert chain.resolve_gc_interval({"gc_interval_days": 60}, None, None) == chain.Resolved(30, "namespace")
    assert chain.resolve_gc_interval(None, {"gc_interval_days": 90}, None) == chain.Resolved(30, "pbs")
    app = chain.parse_app_defaults({"conductor.gc_interval_days": "60"})
    assert chain.resolve_gc_interval(None, None, app) == chain.Resolved(30, "app")
    assert chain.resolve_gc_interval({"gc_interval_days": 30}, None, None).value == 30


def test_one_history_constant_for_the_observer_and_the_sync():
    from app.services.conductor import observer
    from app.web import sync

    assert observer.HISTORY_DAYS == sync.PBS_TASK_KEEP_DAYS == chain.HISTORY_DAYS
    assert chain.GC_INTERVAL_MAX_DAYS < chain.HISTORY_DAYS
