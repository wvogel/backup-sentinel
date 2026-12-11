"""An offsite copy's window follows the cycle of the route that pulls it (pure, mocked rows)."""

from datetime import UTC, datetime, timedelta
from unittest import mock

from app.services.conductor import copy_window

CONNS = [
    {"api_url": "https://pbs-b.example:8007", "name": "PBS-B"},
    {"api_url": "https://pbs-c.example:8007", "name": "pbs-c"},
]


def route(dst, mode="active", cycle=None):
    return {"id": 1, "dst_host": dst, "mode": mode, "cycle_start": cycle, "windows": None}


def windows(routes, now):
    with (
        mock.patch.object(copy_window.db, "list_pbs_connections", return_value=CONNS),
        mock.patch.object(copy_window.db, "list_conductor_routes", return_value=routes),
        mock.patch.object(copy_window.app_defaults, "load", return_value={}),
    ):
        return copy_window.route_windows(now)


def test_the_window_reaches_back_to_the_previous_cycle_plus_the_margin():
    friday = datetime(2026, 12, 11, 17, 0, tzinfo=UTC)  # 18:00 in Europe/Berlin: the default cycle begins
    just_begun = windows([route("pbs-b.example")], friday + timedelta(minutes=1))
    assert set(just_begun) == {"pbs:pbs-b"}
    assert 9 <= just_begun["pbs:pbs-b"] < 9.01  # a copy of the previous cycle is current, an older one is not
    before_the_next = windows([route("pbs-b.example")], friday + timedelta(days=7, minutes=-1))
    assert 15.99 < before_the_next["pbs:pbs-b"] < 16


def test_only_active_routes_and_the_longest_window_per_server():
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    assert windows([route("pbs-b.example", mode="dry_run"), route("pbs-c.example", mode="off")], now) == {}
    both = windows([route("pbs-b.example"), route("pbs-b.example", cycle=[5, "06:00"])], now)
    assert both["pbs:pbs-b"] == max(windows([route("pbs-b.example")], now)["pbs:pbs-b"],
                                    windows([route("pbs-b.example", cycle=[5, "06:00"])], now)["pbs:pbs-b"])  # fmt: skip
