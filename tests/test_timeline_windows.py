"""The Run tab's backgrounds and its week view: the cluster's night and each route's pull windows as bands behind
the bars (pure: `timeline_view.night_spans`, `pull_windows`, `window_bands`, `build`), and the wider window."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from test_conductor_timeline_view import DS, HOST, LANES, NAMES, NOW, data

from app.i18n import set_language
from app.services.conductor import timeline_view as tv

BERLIN = ZoneInfo("Europe/Berlin")
SINCE, UNTIL = NOW - tv.BACK, NOW + tv.AHEAD  # Fri 27.11. 19:00 .. Sun 29.11. 07:00 local
OFF = "pbs-off.example.de"
OFF_LANE = {"id": f"ds:{OFF}/store-off", "kind": "datastore", "label": f"{OFF}/store-off", "host": OFF,
            "store": "store-off"}  # fmt: skip
WEEKEND = [{"from": [4, "18:00"], "to": [0, "07:00"]}]
NIGHTLY = [{"from": [d, "22:00"], "to": [(d + 1) % 7, "05:00"]} for d in range(7)]


def route(i, windows=None, mode="active", src="store-a"):
    return {"id": i, "src_host": HOST, "src_store": src, "src_ns": "", "dst_host": OFF, "dst_store": "store-off",
            "dst_ns": "", "mode": mode, "windows": windows}  # fmt: skip


def local(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=BERLIN).astimezone(UTC)


def test_a_night_runs_from_the_days_start_to_the_first_night_end_after_it() -> None:
    found = tv.night_spans(time(20, 0), time(6, 0), SINCE, UNTIL, BERLIN)
    assert found == ((local(27, 20), local(28, 6)), (local(28, 20), local(29, 6)))
    # the times as the settings store them, and a start after midnight: the night ends the same day
    assert tv.night_spans("01:00", "05:30", SINCE, UNTIL, BERLIN)[0] == (local(28, 1), local(28, 5, 30))
    assert tv.night_spans(time(20, 0), None, SINCE, UNTIL, BERLIN) == ()  # no night end: backups all day


def test_each_route_has_the_windows_that_hold_for_it() -> None:
    app = {"windows": WEEKEND}
    found = tv.pull_windows(
        [route(1), route(2, NIGHTLY, src="store-b"), route(3, mode="off")], SINCE, UNTIL, BERLIN, app
    )
    by_app, own = found[(OFF, "store-off")]
    assert by_app["routes"] == [(HOST, "store-a", "")] and own["routes"] == [(HOST, "store-b", "")]
    # the weekend window with its real start and end, also where it reaches past the chart
    assert by_app["spans"] == ((local(27, 18), local(30, 7)),)
    assert own["spans"] == ((local(27, 22), local(28, 5)), (local(28, 22), local(29, 5)))
    # two routes by the same windows are one entry
    same = tv.pull_windows([route(1), route(2, src="store-b")], SINCE, UNTIL, BERLIN, app)[(OFF, "store-off")]
    assert len(same) == 1 and [r[1] for r in same[0]["routes"]] == ["store-a", "store-b"]


def test_bands_sit_at_their_share_of_the_window_and_say_from_when_until_when() -> None:
    set_language("de")
    band = tv.window_bands([(local(27, 20), local(28, 6)), (UNTIL, UNTIL + timedelta(hours=1))], SINCE, UNTIL, BERLIN,
                           "night", "Nacht")[0]  # fmt: skip
    assert (band["cls"], band["x"]) == ("night", tv._num(100 / 36))  # an hour after the left edge
    assert band["w"] == tv._num(1000 / 36)
    assert (band["title"], band["tip"]) == ("Nacht", "27.11. 20:00 – 28.11. 06:00")
    routes = tv.window_bands([(local(27, 20), local(28, 6))], SINCE, UNTIL, BERLIN, "pull", "Pull-Fenster",
                             ["pbs-a | store-a | ns", "pbs-b | store-b"])[0]  # fmt: skip
    assert routes["tip"].splitlines() == ["27.11. 20:00 – 28.11. 06:00", "pbs-a | store-a | ns", "pbs-b | store-b"]


def test_the_night_lies_behind_the_lanes_backups_run_on_and_the_pull_windows_behind_their_target() -> None:
    set_language("de")
    nights = tv.night_spans(time(20, 0), time(6, 0), SINCE, UNTIL, BERLIN)
    windows = tv.pull_windows([route(1), route(2, NIGHTLY, src="store-b")], SINCE, UNTIL, BERLIN, {"windows": WEEKEND})
    info = tv.Info(cluster_id=1, cluster_mode="active", ds_modes={(HOST, "store-a"): "active", (OFF, "store-off"): "active"},
                   nights=nights, pull_windows=windows, pull_targets={(OFF, "store-off")})  # fmt: skip
    box = tv.build(data(lanes=[*LANES, OFF_LANE]) | {"own_recent": True}, info, NAMES, BERLIN)
    lanes = {lane["id"]: lane for lane in box["lanes"]}
    assert {b["cls"] for b in lanes[DS]["bands"]} == {"night"} and len(lanes[DS]["bands"]) == 2
    off = lanes[OFF_LANE["id"]]["bands"]
    assert {b["cls"] for b in off} == {"pull"}
    assert {(b["y"], b["h"]) for b in off} == {("0", "50"), ("50", "50")}  # two routes, two halves of the lane
    assert off[0]["title"] == "Pull-Fenster"  # the headline; below it when, then one route a line
    assert off[0]["tip"].splitlines() == ["27.11. 18:00 – 30.11. 07:00", "pbs-main | store-a"]
    assert box["legend_night"] and box["legend_pull"]
    # a datastore a route that is off pulls into has neither, and a cluster without a night no band at all
    quiet = tv.Info(cluster_id=1, cluster_mode="active", ds_modes=info.ds_modes, pull_targets={(OFF, "store-off")})
    box = tv.build(data(lanes=[*LANES, OFF_LANE]) | {"own_recent": True}, quiet, NAMES, BERLIN)
    assert all(not lane["bands"] for lane in box["lanes"])
    assert not box["legend_night"] and not box["legend_pull"]


def test_the_week_view_has_a_tick_at_midnight_and_noon_and_keeps_more_bars() -> None:
    set_language("de")
    since = NOW - tv.WEEK
    labels = [(t["label"], t["date"]) for t in tv.ticks(since, UNTIL, BERLIN)]
    assert {label for label, _ in labels} == {"00:00", "12:00"}
    assert [date for label, date in labels if label == "00:00"][:2] == ["22.11.", "23.11."] and len(labels) == 15
    # 300 backups over the week on one row: the usual window keeps MAX_BARS, the week all of them
    real = [
        {"lane": DS, "kind": "verify", "group": f"vm/{100 + i}", "guest": "", "start": since + timedelta(minutes=30 * i),
         "end": since + timedelta(minutes=30 * i + 5), "ok": True, "ours": True, "host": HOST, "store": "store-a",
         "ns": ""}
        for i in range(300)
    ]  # fmt: skip
    info = tv.Info(cluster_id=1, cluster_mode="off", ds_modes={(HOST, "store-a"): "active"})
    week = tv.build(data(real=real) | {"since": since, "own_recent": True}, info, NAMES, BERLIN)
    row = next(lane for lane in week["lanes"] if lane["id"] == DS)["rows"][0]
    assert len(row["bars"]) == 300 and not row["more"]
    assert (week["week"], week["hours"]) == (True, 180) and "7 Tage" in week["span"]
    usual = tv.build(data() | {"own_recent": True}, info, NAMES, BERLIN)
    assert (usual["week"], usual["hours"]) == (False, 36) and "24 Stunden" in usual["span"]
