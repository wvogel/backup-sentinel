"""What Sentinel runs right now for ONE cluster: another cluster's pull into a shared offsite datastore is not
counted (seen live: four clusters each said "3 syncs running" for the same three pulls). Pure."""

from datetime import UTC, datetime

from app import db
from app.services.conductor import timeline_view

NOW = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)
OFFSITE = ("pbs-off.example.de", "store-off")


def bar(src: tuple[str, str]) -> dict:
    return {"ours": True, "end": None, "kind": "sync", "lane": f"ds:{OFFSITE[0]}/{OFFSITE[1]}",
            "src_host": src[0], "src_store": src[1]}  # fmt: skip


def test_the_run_tab_counts_only_pulls_from_its_own_diagram() -> None:
    lanes = {f"ds:{OFFSITE[0]}/{OFFSITE[1]}", "ds:pbs-a.example.de/store-a"}
    real = [bar(("pbs-a.example.de", "store-a")), bar(("pbs-b.example.de", "store-b"))]
    assert timeline_view._own_counts(real, lanes, 1, lanes)["sync"] == 1
    assert timeline_view._own_counts(real, lanes, 1)["sync"] == 2  # without the diagram: as before


def test_the_overview_counts_only_pulls_from_its_own_diagram(monkeypatch) -> None:
    def topology(conn_id: int, store: str) -> dict:
        return {"columns": [[{"conn_id": conn_id, "stores": [{"id": "s", "store": store}]}],
                            [{"conn_id": 3, "stores": [{"id": "o", "store": OFFSITE[1]}]}]]}  # fmt: skip

    def pull(src: str, store: str) -> dict:
        return {"kind": "sync", "pbs_host": OFFSITE[0], "store": OFFSITE[1], "src_host": src, "src_store": store,
                "cluster_id": None}  # fmt: skip

    conns = [{"id": i, "api_url": f"https://{h}:8007"} for i, h in ((1, "pbs-a.example.de"), (2, "pbs-b.example.de"),
                                                                    (3, OFFSITE[0]))]  # fmt: skip
    monkeypatch.setattr(db, "open_own_tasks", lambda: [pull("pbs-a.example.de", "store-a")] * 2
                        + [pull("pbs-b.example.de", "store-b")])  # fmt: skip
    monkeypatch.setattr(db, "list_conductor_datastores", lambda: [{"pbs_host": OFFSITE[0], "store": OFFSITE[1],
                                                                   "mode": "active"}])  # fmt: skip
    monkeypatch.setattr(db, "list_pbs_connections", lambda: conns)
    monkeypatch.setattr(db, "list_cluster_topologies", lambda: {1: topology(1, "store-a"), 2: topology(2, "store-b")})
    found = timeline_view.own_counts_by_cluster(NOW)
    assert {cid: c["sync"] for cid, c in found.items()} == {1: 2, 2: 1}


def test_the_replication_badge_lists_each_running_pull_of_the_cluster(monkeypatch) -> None:
    def topology(conn_id: int, store: str) -> dict:
        return {"columns": [[{"conn_id": conn_id, "stores": [{"id": "s", "store": store}]}],
                            [{"conn_id": 3, "stores": [{"id": "o", "store": OFFSITE[1]}]}]]}  # fmt: skip

    def pull(src: str, store: str, group: str) -> dict:
        return {"kind": "sync", "pbs_host": OFFSITE[0], "store": OFFSITE[1], "ns": "a", "grp": group,
                "src_host": src, "src_store": store}  # fmt: skip

    conns = [{"id": i, "api_url": f"https://{h}:8007"} for i, h in ((1, "pbs-a.example.de"), (2, "pbs-b.example.de"),
                                                                    (3, OFFSITE[0]))]  # fmt: skip
    monkeypatch.setattr(db, "open_own_tasks", lambda: [pull("pbs-a.example.de", "store-a", "vm/100"),
                                                       pull("pbs-a.example.de", "store-a", "vm/101"),
                                                       pull("pbs-b.example.de", "store-b", "vm/100")])  # fmt: skip
    monkeypatch.setattr(db, "list_pbs_connections", lambda: conns)
    monkeypatch.setattr(db, "list_cluster_topologies", lambda: {1: topology(1, "store-a"), 2: topology(2, "store-b")})
    names = {(OFFSITE[0], OFFSITE[1], "a", "vm/100"): "web"}
    monkeypatch.setattr(timeline_view.guest_names, "labeller",
                        lambda: lambda key: f"{names[tuple(key)]} {key[3]}" if tuple(key) in names else key[3])  # fmt: skip
    found = timeline_view.own_pulls_by_cluster()
    assert found[1] == ["web vm/100: store-a → store-off / a", "vm/101: store-a → store-off / a"]
    assert len(found[2]) == 1
