from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.services.job_collisions import find_collisions

T0 = datetime(2026, 11, 20, 1, 0, tzinfo=UTC)
NOW = T0 + timedelta(days=2)


def m(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


_n = 0


def task(kind, start, end, *, pbs=1, store="store-a", group="", ns=""):
    global _n
    _n += 1
    return {
        "pbs_id": pbs,
        "upid": f"upid-{_n}",
        "kind": kind,
        "store": store,
        "ns": ns,
        "group": group,
        "started": m(start),
        "ended": None if end is None else m(end),
        "ok": True,
        "user": "u",
    }


def event(vmid, node, start, end, storage="store-a"):
    return {"vmid": vmid, "node": node, "storage": storage, "started": m(start), "finished": m(end)}


def never(pbs_id, store):
    return False


def run(tasks, events=(), slow=never, **kw):
    return find_collisions(tasks, list(events), slow, NOW, **kw)


def kinds(cs):
    return [c.kind for c in cs]


def test_gc_verify_overlap():
    cs = run([task("gc", 0, 60), task("verify", 30, 90)])
    assert kinds(cs) == ["gc_verify"]
    assert (cs[0].start, cs[0].end) == (m(30), m(60))
    assert (cs[0].pbs_id, cs[0].store) == (1, "store-a")


def test_gc_verify_other_store_is_fine():
    assert run([task("gc", 0, 60), task("verify", 30, 90, store="store-b")]) == []


def test_prune_during_gc():
    cs = run([task("gc", 0, 60), task("prune", 20, 25), task("prune", 70, 80)])
    assert kinds(cs) == ["prune_during_gc"]
    assert (cs[0].start, cs[0].end) == (m(20), m(25))


def test_touching_intervals_do_not_collide():
    assert run([task("gc", 0, 60), task("verify", 60, 90), task("prune", 60, 61)]) == []


def test_running_task_ends_at_now():
    cs = run([task("gc", 0, None), task("verify", 30, 40)])
    assert kinds(cs) == ["gc_verify"]
    cs = run([task("gc", 0, None), task("verify", 30, None)])
    assert cs[0].end == NOW


def _writers(n, nodes, length=30):
    tasks, events = [], []
    for i in range(n):
        vmid = 100 + i
        tasks.append(task("backup", 0, length, group=f"vm/{vmid}"))
        events.append(event(vmid, nodes[i % len(nodes)], 0, length))
    return tasks, events


def test_writers_three_nodes_collide():
    tasks, events = _writers(3, ["pve-node-1", "pve-node-2", "pve-node-3"])
    cs = run(tasks, events)
    assert kinds(cs) == ["writers"]
    assert cs[0].detail == {"writers": 3, "limit": 2}
    assert (cs[0].start, cs[0].end) == (m(0), m(30))


def test_two_nodes_are_fine():
    tasks, events = _writers(3, ["pve-node-1", "pve-node-2"])
    assert run(tasks, events) == []


def test_same_node_two_guests_is_not_writers():
    tasks, events = _writers(4, ["pve-node-1"])
    assert run(tasks, events) == []


def test_slow_store_limit_one():
    tasks, events = _writers(2, ["pve-node-1", "pve-node-2"])
    assert run(tasks, events) == []
    cs = run(tasks, events, slow=lambda pbs, store: store == "store-a")
    assert kinds(cs) == ["writers"]
    assert cs[0].detail == {"writers": 2, "limit": 1}


def test_writers_shorter_than_five_minutes_ignored():
    tasks, events = _writers(3, ["pve-node-1", "pve-node-2", "pve-node-3"], length=4)
    assert run(tasks, events) == []


def test_writers_one_collision_per_maximal_interval():
    tasks, events = [], []
    for base, off in ((0, 0), (200, 10)):
        for i, node in enumerate(["pve-node-1", "pve-node-2", "pve-node-3"]):
            vmid = 100 + off + i
            tasks.append(task("backup", base, base + 30, group=f"vm/{vmid}"))
            events.append(event(vmid, node, base, base + 30))
    cs = run(tasks, events)
    assert kinds(cs) == ["writers", "writers"]


def test_writers_node_from_closest_event_of_same_guest():
    tasks = [
        task("backup", 0, 30, group="vm/100"),
        task("backup", 0, 30, group="ct/101"),
        task("backup", 0, 30, group="vm/102"),
    ]
    events = [
        event(100, "pve-node-9", -600, -580),  # too far away
        event(100, "pve-node-1", 2, 20),
        event(101, "pve-node-2", 1, 20),
        event(102, "pve-node-2", 0, 20),
    ]
    # vm/100 is node-1, ct/101 and vm/102 both node-2 -> two writers only
    assert run(tasks, events) == []


def test_unknown_node_counts_as_own_writer():
    tasks = [task("backup", 0, 30, group=f"vm/{100 + i}") for i in range(3)]
    cs = run(tasks, [])
    assert kinds(cs) == ["writers"]
    assert cs[0].detail["writers"] == 3


def test_two_registrations_counted_once():
    a = task("backup", 0, 30, pbs=1, group="vm/100")
    b = dict(a, pbs_id=2)  # same upid seen through the second registration
    tasks = [a, b, task("backup", 0, 30, pbs=2, group="vm/101"), task("backup", 0, 30, pbs=1, group="vm/102")]
    events = [event(100, "pve-node-1", 0, 30), event(101, "pve-node-2", 0, 30), event(102, "pve-node-3", 0, 30)]
    # without merging these are two stores of 1-2 writers each; merged: 3 nodes
    assert run(tasks, events) == []
    cs = run(tasks, events, same_pbs=lambda pid: "host-a")
    assert kinds(cs) == ["writers"]
    assert cs[0].detail["writers"] == 3


def test_node_two_passes():
    events = [
        event(100, "pve-node-1", 0, 60, storage="store-a"),
        event(101, "pve-node-1", 300, 360, storage="store-b"),
    ]
    cs = run([], events)
    assert kinds(cs) == ["node_two_passes"]
    assert cs[0].node == "pve-node-1"
    assert cs[0].pbs_id is None


def test_one_pass_with_two_guests_is_not_two_passes():
    events = [
        event(100, "pve-node-1", 0, 60, storage="store-a"),
        event(101, "pve-node-1", 60, 90, storage="store-a"),
        event(102, "pve-node-2", 300, 360, storage="store-b"),
    ]
    assert run([], events) == []


def test_two_passes_on_different_days_are_fine():
    events = [
        event(100, "pve-node-1", 0, 60, storage="store-a"),
        event(100, "pve-node-1", 24 * 60, 24 * 60 + 60, storage="store-b"),
    ]
    assert run([], events) == []
