"""What Backup Sentinel runs right now for ONE cluster: another cluster's pull into a shared offsite datastore is not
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


def test_the_overview_counts_a_verify_only_for_the_cluster_whose_namespace_it_reads(monkeypatch) -> None:
    """Seen live: a verify of one cluster's copy on a shared offsite datastore was "1 verify running" at every
    cluster with that datastore in its diagram."""
    diagram = {"columns": [[{"conn_id": 3, "stores": [{"id": "o", "store": OFFSITE[1]}]}]]}
    verify = {"kind": "verify", "pbs_host": OFFSITE[0], "store": OFFSITE[1], "ns": "two", "grp": "vm/100",
              "cluster_id": None}  # fmt: skip
    monkeypatch.setattr(db, "open_own_tasks", lambda: [verify])
    monkeypatch.setattr(db, "list_conductor_datastores", lambda: [{"pbs_host": OFFSITE[0], "store": OFFSITE[1],
                                                                   "mode": "active"}])  # fmt: skip
    monkeypatch.setattr(db, "list_pbs_connections", lambda: [{"id": 3, "api_url": f"https://{OFFSITE[0]}:8007"}])
    monkeypatch.setattr(db, "list_cluster_topologies", lambda: {1: diagram, 2: diagram, 3: diagram})
    monkeypatch.setattr(db, "list_conductor_routes", lambda: [])
    monkeypatch.setattr(db, "list_clusters", lambda: [{"id": 1}, {"id": 2}, {"id": 3}])
    places = {1: {(OFFSITE[0], OFFSITE[1], "one")}, 2: {(OFFSITE[0], OFFSITE[1], "two")}, 3: set()}
    monkeypatch.setattr(timeline_view.observer, "_cluster_places", lambda cid, hosts, routes: places[cid])
    found = timeline_view.own_counts_by_cluster(NOW)
    assert {cid: c["verify"] for cid, c in found.items()} == {2: 1}  # not cluster 1, not cluster 3 (no place there)


def test_the_run_tab_does_not_count_a_verify_in_another_clusters_namespace() -> None:
    lane = f"ds:{OFFSITE[0]}/{OFFSITE[1]}"
    verify = {"ours": True, "end": None, "kind": "verify", "lane": lane}
    assert timeline_view._own_counts([verify, verify | {"anothers": True}], {lane}, 1)["verify"] == 1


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
    assert found[1] == ["web vm/100: store-a → store-off | a", "vm/101: store-a → store-off | a"]
    assert len(found[2]) == 1


def test_one_page_reads_the_open_own_tasks_the_connections_and_the_diagrams_once(monkeypatch) -> None:
    asked = {"tasks": 0, "conns": 0, "topologies": 0}

    def counted(name: str, value):
        def read():
            asked[name] += 1
            return value

        return read

    pull = {"kind": "sync", "pbs_host": OFFSITE[0], "store": OFFSITE[1], "ns": "a", "grp": "vm/100",
            "src_host": "pbs-a.example.de", "src_store": "store-a"}  # fmt: skip
    conns = [{"id": 1, "api_url": "https://pbs-a.example.de:8007"}, {"id": 3, "api_url": f"https://{OFFSITE[0]}:8007"}]
    diagram = {"columns": [[{"conn_id": 1, "stores": [{"id": "s", "store": "store-a"}]}],
                           [{"conn_id": 3, "stores": [{"id": "o", "store": OFFSITE[1]}]}]]}  # fmt: skip
    monkeypatch.setattr(db, "open_own_tasks", counted("tasks", [pull]))
    monkeypatch.setattr(db, "list_pbs_connections", counted("conns", conns))
    monkeypatch.setattr(db, "list_cluster_topologies", counted("topologies", {1: diagram}))
    monkeypatch.setattr(db, "list_conductor_datastores",
                        lambda: [{"pbs_host": OFFSITE[0], "store": OFFSITE[1], "mode": "active"}])  # fmt: skip
    monkeypatch.setattr(timeline_view.guest_names, "labeller", lambda: lambda key: key[3])
    running = timeline_view.OwnRunning()
    counts = timeline_view.own_counts_by_cluster(NOW, running)
    pulls = timeline_view.own_pulls_by_cluster(running)
    assert counts[1]["sync"] == 1 and pulls[1] == ["vm/100: store-a → store-off | a"]
    assert asked == {"tasks": 1, "conns": 1, "topologies": 1}


def test_without_an_open_own_task_nothing_else_is_read(monkeypatch) -> None:
    monkeypatch.setattr(db, "open_own_tasks", lambda: [])
    monkeypatch.setattr(db, "list_pbs_connections", lambda: 1 / 0)
    monkeypatch.setattr(db, "list_cluster_topologies", lambda: 1 / 0)
    running = timeline_view.OwnRunning()
    assert timeline_view.own_counts_by_cluster(NOW, running) == {}
    assert timeline_view.own_pulls_by_cluster(running) == {}
