"""The bandwidth and guest count each arrow of the diagram is drawn by (services/topology_store.py)."""

from datetime import UTC, datetime, timedelta

from app.services.topology_store import LOCAL_MBIT, line_bandwidths


def _topology(edges, stores):
    """`stores`: node id -> (PBS name, guests arriving by sync)."""
    columns = [
        [{"server": server, "stores": [{"id": node, "synced_vms": synced}]}]
        for node, (server, synced) in stores.items()
    ]
    return {"columns": columns, "edges": edges, "lines": [{} for _ in edges]}


def _primary(to, span=1, vms=None):
    return {"kind": "primary", "from": "cluster", "to": to, "span": span, "vms": vms}


def _sync(src, dst):
    return {"kind": "sync", "from": src, "to": dst, "span": 1}


HOSTS = {"near": "near.example", "far": "far.example"}
LINES = {"near.example": 600, "far.example": 1000}


def _mark(topology):
    line_bandwidths(topology, HOSTS, lambda host: LINES.get(host or "", 600))
    return topology["lines"]


def test_cluster_reaches_its_near_pbs_inside_its_own_network():
    lines = _mark(_topology([_primary("ds-0", vms=38)], {"ds-0": ("near", None)}))
    assert lines[0]["mbit"] == LOCAL_MBIT
    assert lines[0]["rate"] == "10 Gb/s"
    assert lines[0]["vms"] == 38


def test_sync_runs_over_the_slower_of_both_lines():
    topology = _topology([_primary("ds-0"), _sync("ds-0", "ds-1")], {"ds-0": ("near", None), "ds-1": ("far", 41)})
    lines = _mark(topology)
    assert lines[1]["mbit"] == 600  # the far PBS has 1000, the near one only 600
    assert lines[1]["rate"] == "600 Mb/s"
    assert lines[1]["vms"] == 41


def test_cluster_reaches_a_far_pbs_over_the_near_pbs_line_too():
    topology = _topology(
        [_primary("ds-0"), _primary("ds-1", span=2, vms=1), _sync("ds-0", "ds-1")],
        {"ds-0": ("near", None), "ds-1": ("far", 41)},
    )
    lines = _mark(topology)
    assert lines[1]["mbit"] == 600  # not the far PBS's own 1000
    assert lines[1]["vms"] == 1


def test_a_further_datastore_of_the_near_pbs_stays_local():
    topology = _topology(
        [_primary("ds-0"), _primary("ds-1", span=2), _sync("ds-0", "ds-1")],
        {"ds-0": ("near", None), "ds-1": ("near", 3)},
    )
    lines = _mark(topology)
    assert lines[1]["mbit"] == LOCAL_MBIT
    assert lines[2]["mbit"] == LOCAL_MBIT  # two datastores of one PBS


def test_guests_of_a_datastore_are_counted_once_and_only_from_one_source():
    stores = {"ds-0": ("near", None), "ds-1": ("near", None), "ds-2": ("far", 41), "ds-3": ("other", None)}
    one_source = _mark(_topology([_sync("ds-0", "ds-2"), _sync("ds-1", "ds-2")], stores))
    assert [line["vms"] for line in one_source] == [41, None]
    two_sources = _mark(_topology([_sync("ds-0", "ds-2"), _sync("ds-3", "ds-2")], stores))
    assert [line["vms"] for line in two_sources] == [None, None]


def test_ago_says_one_unit_and_never_rounds_up():
    from app.i18n import DEFAULT_LANGUAGE, set_language
    from app.web.common import ago

    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    set_language("de")
    try:
        assert ago(now - timedelta(minutes=59, seconds=59), now) == "vor 59 min"
        assert ago(now - timedelta(hours=47, minutes=59), now) == "vor 47 h"
        assert ago(now - timedelta(days=2, hours=23), now) == "vor 2 T"
        assert ago(None, now) == ""
    finally:
        set_language(DEFAULT_LANGUAGE)


def test_a_line_skipping_a_column_runs_under_the_boxes():
    """It leaves and enters through the lower edges (two bends); above where a box stands below; a line running
    back keeps the way through the gaps."""
    from pathlib import Path

    script = (Path(__file__).resolve().parents[1] / "static" / "js" / "topology.js").read_text(encoding="utf-8")
    assert 'if (!blocked(g.a, 1) && !blocked(g.b, 1)) g.way = "under";' in script
    assert 'else if (!blocked(g.a, -1) && !blocked(g.b, -1)) g.way = "over";' in script
    assert "if (g.lane && !g.back) {" in script
    assert "points: [[sx, from], [sx, lane], [tx, lane], [tx, to + down * tip]]," in script


def test_arrows_say_what_flows():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    script = (root / "static/js/topology.js").read_text(encoding="utf-8")
    for key in ("topology.flow_backup", "topology.flow_pull", "topology.flow_push"):
        assert key in script
        for lang in ("de", "en"):
            assert f'"{key}"' in (root / "app/i18n" / f"{lang}.json").read_text(encoding="utf-8")
    # The sync's direction reaches the diagram's lines.
    assert '"storage_id", "push")' in (root / "app/services/pbs_topology.py").read_text(encoding="utf-8")
    # A lane's outer words get their room.
    assert "LANE_GAP + words" in script
