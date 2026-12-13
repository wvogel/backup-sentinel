"""The "Scheduled jobs" box on the cluster page and the view data behind it."""

from datetime import UTC, datetime, timedelta

from app.i18n import get_language, set_language
from app.services import job_view
from app.services.job_collisions import Collision
from app.web.common import templates

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _render(view, lang="en"):
    saved = get_language()
    set_language(lang)
    try:
        return templates.env.get_template("_scheduled_jobs.html").render(jobs_view=view)
    finally:
        set_language(saved)


def _jobs():
    return [
        {
            "owner_kind": "cluster",
            "owner_id": 1,
            "kind": "backup",
            "job_id": "b1",
            "storage": "pbs-a",
            "store": "",
            "ns": "",
            "schedule": "21:00",
            "enabled": True,
            "vmids": [100, 101],
        },
        {
            "owner_kind": "pbs",
            "owner_id": 7,
            "kind": "gc",
            "job_id": "g1",
            "storage": "",
            "store": "store-a",
            "ns": "",
            "schedule": "",
            "enabled": False,
            "vmids": [],
        },
        {
            "owner_kind": "pbs",
            "owner_id": 7,
            "kind": "prune",
            "job_id": "p1",
            "storage": "",
            "store": "store-a",
            "ns": "ns1",
            "schedule": "daily",
            "enabled": True,
            "vmids": [],
        },
    ]


def _collision(kind="gc_verify", **kw):
    base = dict(
        kind=kind,
        pbs_id=7,
        store="store-a",
        node="",
        start=NOW - timedelta(hours=3),
        end=NOW - timedelta(hours=2),
        detail={},
    )
    return Collision(**(base | kw))


def _view(collisions):
    return job_view.build_view(_jobs(), collisions, "pve-a", {7: "pbs-a"})


def test_groups_pve_first_then_pbs():
    view = _view([])
    assert [g["title"] for g in view["groups"]] == ["pve-a", "pbs-a"]
    assert [j["kind"] for j in view["groups"][1]["jobs"]] == ["prune", "gc"]
    assert view["groups"][0]["jobs"][0]["guests"] == 2
    assert view["groups"][1]["jobs"][0]["target"] == "pbs-a | store-a | ns1"  # places are written with a bar


def test_box_lists_jobs_with_marker_and_collision():
    html = _render(_view([_collision()]))
    for text in ("Scheduled jobs", "Backup", "GC", "Prune", "pbs-a", "21:00", "daily", "disabled"):
        assert text in html
    assert html.count(">disabled<") == 1
    assert "Enabled" not in html
    assert "GC and verify ran at the same time on pbs-a | store-a" in html
    assert "20.11. 10:00–11:00" in html  # local time (Europe/Berlin = UTC+1)


def test_no_jobs_no_box():
    assert _render(job_view.build_view([], [], "pve-a", {})).strip() == ""
    assert _render(None).strip() == ""


def test_no_collisions_says_so():
    assert "No collisions in the last 7 days" in _render(_view([]))


def test_german_sentences_for_every_kind():
    cols = [
        _collision("gc_verify"),
        _collision("prune_during_gc"),
        _collision("writers", detail={"writers": 3, "limit": 2}),
        _collision("node_two_passes", pbs_id=None, store="s1, s2", node="n1", detail={"storages": ["s1", "s2"]}),
    ]
    html = _render(_view(cols), "de")
    assert "Geplante Jobs" in html and "Kollisionen der letzten 7 Tage" in html
    assert "GC und Verify liefen gleichzeitig auf pbs-a | store-a" in html
    assert "Prune startete während eines laufenden GC auf pbs-a | store-a" in html
    assert "3 Nodes schrieben gleichzeitig auf pbs-a | store-a (Grenze 2)" in html
    assert "Node n1 lief in zwei Durchgängen auf verschiedene Ziele (s1, s2)" in html


def test_collisions_newest_first_and_capped():
    cols = [
        _collision(start=NOW - timedelta(hours=h), end=NOW - timedelta(hours=h) + timedelta(minutes=30))
        for h in range(1, 26)
    ]
    view = _view(cols)
    assert len(view["collisions"]) == 25
    assert view["collisions"][0]["start"] > view["collisions"][-1]["start"]
    html = _render(view)
    assert "<details" in html and html.count('class="job-collision"') == 25


def test_pbs_host_normalised():
    assert job_view.pbs_host("https://PBS-A.example:8007/") == "pbs-a.example"
    assert job_view.pbs_host("") == ""


def _stub_db(monkeypatch, jobs, tasks=()):
    from app import db

    calls = {}
    monkeypatch.setattr(db, "list_scheduled_jobs", lambda cid: jobs)
    monkeypatch.setattr(job_view, "own_emergency_jobs", lambda cid: [])
    monkeypatch.setattr(job_view, "own_places", lambda cid: None)
    monkeypatch.setattr(
        db,
        "pbs_connection_labels",
        lambda ids: {
            7: {"name": "pbs-a", "api_url": "https://PBS-A.example:8007"},
            8: {"name": "pbs-a-copy", "api_url": "https://pbs-a.example:8007/"},
        },
    )

    def list_tasks(ids, since):
        calls["pbs_ids"] = list(ids)
        return list(tasks)

    monkeypatch.setattr(db, "list_pbs_tasks", list_tasks)
    monkeypatch.setattr(db, "list_collision_events", lambda cid, since: [])
    return calls


def _gc_verify(pbs_id, upid_prefix):
    t0 = NOW - timedelta(hours=3)
    base = {"pbs_id": pbs_id, "store": "store-a", "group": "", "started": t0, "ended": t0 + timedelta(hours=1)}
    return [
        base | {"upid": f"{upid_prefix}-gc", "kind": "gc"},
        base | {"upid": f"{upid_prefix}-v", "kind": "verify"},
    ]


def test_load_merges_one_pbs_registered_twice(monkeypatch):
    jobs = [_jobs()[0], _jobs()[1] | {"owner_id": 8}, _jobs()[2]]
    tasks = _gc_verify(7, "a") + _gc_verify(8, "a")  # the same tasks, seen via both registrations
    calls = _stub_db(monkeypatch, jobs, tasks)
    view = job_view.load({"id": 1, "name": "pve-a"}, NOW)
    assert calls["pbs_ids"] == [7, 8]
    assert [g["title"] for g in view["groups"]] == ["pve-a", "pbs-a"]  # one host, one group
    assert [r["kind"] for r in view["groups"][1]["jobs"]] == ["prune", "gc"]
    assert len(view["collisions"]) == 1  # same host: counted once


def test_load_without_jobs_is_none(monkeypatch):
    _stub_db(monkeypatch, [])
    assert job_view.load({"id": 1, "name": "pve-a"}, NOW) is None


def test_load_safe_hides_box_on_error(monkeypatch, caplog):
    from app import db

    def boom(cid):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "list_scheduled_jobs", boom)
    assert job_view.load_safe({"id": 1, "name": "pve-a"}, NOW) is None
    assert "Scheduled jobs box failed" in caplog.text


def test_a_pbs_registered_twice_is_listed_once():
    twin = [dict(j, owner_id=8) for j in _jobs() if j["owner_kind"] == "pbs"]
    other = [dict(j, owner_id=9, job_id="p9") for j in _jobs() if j["kind"] == "prune"]
    hosts = {7: "pbs-a.example.com", 8: "pbs-a.example.com", 9: "pbs-b.example.com"}
    view = job_view.build_view(_jobs() + twin + other, [], "pve-a", {7: "pbs-a", 8: "pbs-a (2)", 9: "pbs-b"}, hosts)
    assert [g["title"] for g in view["groups"]] == ["pve-a", "pbs-a", "pbs-b"]
    assert [r["kind"] for r in view["groups"][1]["jobs"]] == ["prune", "gc"]
    assert len(view["groups"][2]["jobs"]) == 1


def test_the_emergency_view_keeps_only_sentinels_emergency_jobs():
    jobs = [
        *_jobs(),
        dict(_jobs()[0], job_id="bs-emg-d-0123456789", storage="pbs-b", schedule="sat 03:00"),
        dict(_jobs()[2], job_id="bs-emg-0123456789abcdef01234567", schedule="2026-11-22 03:00"),
        dict(_jobs()[2], kind="sync", job_id="bs-esync-abc", ns="off", schedule="2026-11-23 01:00"),
        dict(_jobs()[2], kind="sync", job_id="bs-pull-abc-1", ns="off", schedule=""),  # on demand: no emergency job
    ]
    view = job_view.build_view(jobs, [_collision()], "pve-a", {7: "pbs-a"})
    assert [(g["title"], [j["kind"] for j in g["jobs"]]) for g in view["emergency"]] == [
        ("pve-a", ["backup"]),
        ("pbs-a", ["sync", "prune"]),
    ]
    saved = get_language()
    set_language("en")
    try:
        html = templates.env.get_template("_scheduled_jobs.html").render(jobs_view=view, jobs_emergency=True)
    finally:
        set_language(saved)
    assert "<legend>Emergency jobs" in html and "Scheduled jobs" not in html
    assert "sat 03:00" in html and "2026-11-23 01:00" in html
    assert "21:00" not in html and "daily" not in html  # the former jobs
    assert "jobs-collisions-title" not in html  # nothing scheduled runs: nothing collides


def test_without_emergency_jobs_the_emergency_view_says_so():
    view = _view([])
    assert view["emergency"] == []
    html = templates.env.get_template("_scheduled_jobs.html").render(jobs_view=view, jobs_emergency=True)
    assert "jobs-table" not in html and "jobs.emergency_none" not in html


def _stub_own_records(monkeypatch):
    from app import db
    from app.services.conductor import emergency_backup, proposal_store

    monkeypatch.setattr(
        db,
        "list_cluster_takeover",
        lambda cid, kind=None: [
            {"job_id": "bs-emg-d-0123456789", "original": {"storage": "pbs-b", "cadence": "daily"}}
        ],
        raising=False,
    )
    monkeypatch.setattr(emergency_backup, "last_schedule", lambda cid, jid: "2026-11-20..30 20:30")
    route = {"id": 4, "dst_host": "pbs-a.example", "dst_store": "store-off", "dst_ns": "a"}
    monkeypatch.setattr(proposal_store, "cluster_routes", lambda cid: [route])
    monkeypatch.setattr(
        db, "list_pbs_connections", lambda: [{"id": 7, "api_url": "https://pbs-a.example:8007"}], raising=False
    )
    monkeypatch.setattr(
        db,
        "list_route_jobs",
        lambda route_id, kind=None: [{"job_id": "bs-esync-abc", "original": {"schedule": "2026-11-27 01:00"}}],
        raising=False,
    )


def test_sentinels_own_backup_and_sync_jobs_come_from_its_records(monkeypatch):
    # The inventory leaves Backup Sentinel's own PVE jobs and sync jobs out: the list takes them from the takeover rows
    # and the route jobs (an active cluster showed only the emergency prune jobs).
    _stub_own_records(monkeypatch)
    own = job_view.own_emergency_jobs(1)
    assert [(j["owner_kind"], j["owner_id"], j["kind"], j["job_id"]) for j in own] == [
        ("cluster", 1, "backup", "bs-emg-d-0123456789"),
        ("pbs", 7, "sync", "bs-esync-abc"),
    ]
    view = job_view.build_view(_jobs(), [], "pve-a", {7: "pbs-a"}, own=own)
    assert [j["target"] for g in view["groups"] for j in g["jobs"]] == [
        "pbs-a",
        "pbs-a | store-a | ns1",
        "pbs-a | store-a",
    ]
    assert [(g["title"], [(j["kind"], j["target"], j["schedule"]) for j in g["jobs"]]) for g in view["emergency"]] == [
        ("pve-a", [("backup", "pbs-b", "2026-11-20..30 20:30")]),
        ("pbs-a", [("sync", "pbs-a | store-off | a", "2026-11-27 01:00")]),
    ]
    assert view["emergency"][0]["jobs"][0]["guests"] is None  # the job selects its guests itself: no count


def test_load_lists_the_own_jobs_even_without_inventoried_jobs(monkeypatch):
    _stub_db(monkeypatch, [])
    _stub_own_records(monkeypatch)
    monkeypatch.setattr(job_view, "own_emergency_jobs", lambda cid: OWN(cid))
    view = job_view.load({"id": 1, "name": "pve-a"}, NOW)
    assert view["groups"] == []
    assert [g["title"] for g in view["emergency"]] == ["pve-a", "pbs-a"]


def test_a_failure_reading_the_own_records_lists_none(monkeypatch, caplog):
    from app import db

    def boom(cid, kind=None):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "list_cluster_takeover", boom, raising=False)
    assert job_view.own_emergency_jobs(1) == []
    assert "Emergency jobs of cluster 1 could not be listed" in caplog.text


OWN = job_view.own_emergency_jobs


def test_the_backup_jobs_schedule_is_the_text_last_seen_on_it():
    from app.services.conductor import emergency_backup

    emergency_backup.reset()
    try:
        assert emergency_backup.last_schedule(1, "bs-emg-d-0123456789") == ""  # before the first tick
        emergency_backup._remember_text(1, "bs-emg-d-0123456789", "2026-11-20..30 20:30", NOW - timedelta(hours=1))
        emergency_backup._remember_text(1, "bs-emg-d-0123456789", "2026-11-20..30 21:00", NOW)
        assert emergency_backup.last_schedule(1, "bs-emg-d-0123456789") == "2026-11-20..30 21:00"
        assert emergency_backup.last_schedule(2, "bs-emg-d-0123456789") == ""
    finally:
        emergency_backup.reset()


def test_the_emergency_view_lists_prune_jobs_of_the_clusters_own_namespaces_only():
    # One PBS serves several clusters: its emergency prune jobs for the others' namespaces are not this cluster's.
    mine = dict(_jobs()[2], job_id="bs-emg-0123456789abcdef01234567", schedule="2026-11-22 03:00")
    other = dict(mine, job_id="bs-emg-fedcba9876543210fedcba98", ns="other")
    backup = dict(_jobs()[0], job_id="bs-emg-d-0123456789")
    args = ([*_jobs(), mine, other, backup], [], "pve-a", {7: "pbs-a"}, {7: "pbs-a.example"})
    targets = lambda view: [j["target"] for g in view["emergency"] for j in g["jobs"]]  # noqa: E731
    assert targets(job_view.build_view(*args)) == [
        "pbs-a",
        "pbs-a | store-a | ns1",
        "pbs-a | store-a | other",
    ]  # no filter
    places = {("pbs-a.example", "store-a", "ns1")}
    assert targets(job_view.build_view(*args, places=places)) == ["pbs-a", "pbs-a | store-a | ns1"]
    assert targets(job_view.build_view(*args, places={("pbs-b.example", "store-a", "ns1")})) == ["pbs-a"]


def test_own_places_are_the_backup_targets_and_the_route_destinations(monkeypatch):
    from app import db
    from app.services.conductor import proposal_store

    monkeypatch.setattr(
        db, "list_pbs_connections", lambda: [{"id": 7, "api_url": "https://pbs-a.example:8007"}], raising=False
    )
    monkeypatch.setattr(
        db,
        "list_pve_pbs_targets",
        lambda cid: [{"pbs_id": 7, "server": "x", "datastore": "store-a", "namespace": "ns1"}],
        raising=False,
    )
    route = {"id": 4, "dst_host": "pbs-b.example", "dst_store": "store-off", "dst_ns": "a"}
    monkeypatch.setattr(proposal_store, "cluster_routes", lambda cid, *a: [route])
    assert job_view.own_places(1) == {("pbs-a.example", "store-a", "ns1"), ("pbs-b.example", "store-off", "a")}

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "list_pbs_connections", boom, raising=False)
    assert job_view.own_places(1) is None  # unreadable: the list is not filtered
