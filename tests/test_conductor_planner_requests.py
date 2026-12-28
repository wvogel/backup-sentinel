"""Backups on request in the planner (pure): priority, what holds one and what does not, protection."""

from dataclasses import replace
from datetime import timedelta

import conductor_factories as f
import pytest
from conductor_factories import DAY_START, DS_A, DS_B, NOW, backup_task, cluster, guest, kinds, node, snap, started

from app.services.conductor.maintenance import Span
from app.services.conductor.model import BackupRequest, RequestProtection
from app.services.conductor.planner import plan, protected_without_copy, request_holds

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
DONE = (snap(DAY_START + timedelta(minutes=30)),)  # backed up in this backup day: not due
DAYTIME = replace(cluster(), night_end=NOW - HOUR)  # the night window is over


def req(vmid, *, rid=None, run="now", at=NOW - timedelta(minutes=5), not_before=None, expires=None, cluster_id=1):
    return BackupRequest(rid or vmid, cluster_id, vmid, run, at, not_before or at, expires or at + DAY)


def state(guests, requests=(), *, mode="off", **kw):
    kw.setdefault("datastores", (f.ds(mode=mode),))
    return f.state(guests, backup_requests=tuple(requests), **kw)


def test_a_requested_guest_starts_although_it_is_not_due():
    g = guest(100)
    s = state([g], [req(100)], snaps={g.target: DONE})
    (action,) = plan(s)
    assert (action.kind, action.group, action.reason) == ("start_backup", "vm/100", "requested")
    assert request_holds(s) == {100: ""}


def test_requested_goes_before_hourly_daily_and_weekly_on_its_node():
    slow_requested = guest(103, inc=9 * 3600)
    guests = [guest(100, inc=60), guest(101, cadence="weekly", inc=30), slow_requested]
    assert started(plan(state(guests, [req(103)]))) == [("pve-node-1", "vm/103")]


def test_requested_takes_the_last_datastore_slot_first():
    guests = [guest(100, "pve-node-1", inc=60), guest(101, "pve-node-2", inc=9 * 3600)]
    taken = [backup_task(900, "pve-node-9", cluster_id=2)]
    assert started(plan(state(guests, [req(101)], tasks=taken))) == [("pve-node-2", "vm/101")]


def test_the_oldest_request_first():
    guests = [guest(100, inc=60), guest(101, inc=60)]
    requests = [req(100, at=NOW - timedelta(minutes=1)), req(101, at=NOW - timedelta(minutes=9))]
    s = state(guests, requests)
    assert started(plan(s)) == [("pve-node-1", "vm/101")]
    assert request_holds(s) == {100: "node_busy", 101: ""}


def test_now_ignores_the_night_window_and_night_does_not():
    g, other = guest(100, "pve-node-1"), guest(101, "pve-node-2")
    assert started(plan(state([g, other], [req(100)], clusters=[DAYTIME]))) == [("pve-node-1", "vm/100")]
    s = state([g, other], [req(100, run="night")], clusters=[DAYTIME])
    assert plan(s) == []
    assert request_holds(s) == {100: "not_yet"}
    assert started(plan(state([g], [req(100, run="night")], snaps={g.target: DONE}))) == [("pve-node-1", "vm/100")]


def test_not_before_and_expiry():
    g = guest(100)
    early = state([g], [req(100, not_before=NOW + HOUR)], snaps={g.target: DONE})
    assert plan(early) == [] and request_holds(early) == {100: "not_yet"}
    late = state([g], [req(100, at=NOW - 2 * DAY)], snaps={g.target: DONE})
    assert plan(late) == [] and request_holds(late) == {100: "expired"}


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"global_stopped": True}, "global_stop"),
        ({"global_pause_until": NOW + HOUR}, "global_pause"),
        ({"clusters": [cluster(stopped=True)]}, "cluster_stopped"),
        ({"clusters": [cluster(pause_until=NOW + HOUR)]}, "cluster_paused"),
        ({"clusters": [replace(cluster(), maintenance=(Span(NOW - HOUR, NOW + HOUR, ()),))]}, "cluster_maintenance"),
        ({"clusters": [cluster(mode="off")]}, "cluster_off"),
        ({"nodes": [node(online=False)]}, "node_offline"),
        ({"nodes": [node(maintenance_until=NOW + HOUR)]}, "node_maintenance"),
        ({"tasks": [backup_task(999)]}, "node_busy"),
        ({"tasks": [backup_task(100)]}, "backup_running"),
        ({"pbs_maintenance": {DS_A[0]: NOW + HOUR}}, "pbs_maintenance"),
        ({"datastores": [f.ds(known=False, mode="off")]}, "datastore_unknown"),
        ({"tasks": [backup_task(900, "n8", cluster_id=2), backup_task(901, "n9", cluster_id=2)]}, "slot_full"),
    ],
)
def test_every_switch_and_resource_holds_a_request(kw, reason):
    s = state([guest(100)], [req(100)], **kw)
    assert started(plan(s)) == []
    assert request_holds(s) == {100: reason}


def test_attention_and_back_off_do_not_hold_a_request():
    g = guest(100, attempts=2, needs_attention=True)
    s = state([g], [req(100)], not_before={("backup", g.target): NOW + HOUR})
    assert started(plan(s)) == [("pve-node-1", "vm/100")]
    assert plan(state([g], not_before={("backup", g.target): NOW + HOUR})) == []


def test_a_request_of_a_guest_gone_or_without_target_waits_visibly():
    gone = replace(guest(100), gone=True)
    assert request_holds(state([gone], [req(100)])) == {100: "guest_gone"}
    assert request_holds(state([guest(100, target=False)], [req(100)])) == {100: "no_target"}
    assert request_holds(state([], [req(100)])) == {100: "guest_gone"}


# --- protection of the snapshot a request made ---

SRC = (DS_A[0], DS_A[1], "", "vm/100")
AT = NOW - 2 * HOUR


def psnap(protected):
    return replace(f.vsnap(AT), protected=protected)


def pstate(protected, protection, **kw):
    g = guest(100)
    kw.setdefault("last_prune", {SRC: NOW})
    return state([g], mode="active", snaps={SRC: (psnap(protected),)},
                 request_protect={(SRC, AT): protection} if protection else {},
                 datastores=[f.ds(last_gc_end=NOW - DAY)], **kw)  # fmt: skip


def protections(s):
    return [(a.kind, a.group, a.snapshots, a.reason) for a in plan(s) if a.kind in ("protect", "unprotect")]


def test_the_snapshot_of_a_request_is_protected_and_released():
    until = NOW + 7 * DAY
    assert protections(pstate(False, RequestProtection(1, until, own=False))) == [
        ("protect", "vm/100", (AT,), "requested")
    ]
    assert protections(pstate(True, RequestProtection(1, until, own=True))) == []
    assert protections(pstate(True, RequestProtection(1, NOW - HOUR, own=True))) == [
        ("unprotect", "vm/100", (AT,), "request_over")
    ]
    assert protections(pstate(True, RequestProtection(1, until, own=True, release_now=True))) == [
        ("unprotect", "vm/100", (AT,), "request_over")
    ]


def test_a_humans_flag_and_an_unknown_flag_decide_nothing():
    until = NOW - HOUR
    assert protections(pstate(True, RequestProtection(1, until, own=False))) == []  # not ours: stays
    assert protections(pstate(None, RequestProtection(1, until, own=True))) == []
    assert protections(pstate(None, RequestProtection(1, NOW + DAY, own=False))) == []
    assert protections(pstate(False, RequestProtection(1, until, own=False))) == []  # too late: never protected


def test_a_snapshot_the_listing_does_not_show_yet_is_protected_at_once():
    wanted = RequestProtection(1, NOW + DAY, own=False)
    older = replace(f.vsnap(AT - DAY), protected=False)

    def unlisted(at, protection):
        return state([guest(100)], mode="active", snaps={SRC: (older,)}, last_prune={SRC: NOW},
                     request_protect={(SRC, at): protection}, datastores=[f.ds(last_gc_end=NOW - DAY)])  # fmt: skip

    assert protections(unlisted(AT, wanted)) == [("protect", "vm/100", (AT,), "requested")]
    assert protections(unlisted(AT, replace(wanted, own=True))) == []  # set already
    assert protections(unlisted(AT, replace(wanted, until=NOW - HOUR))) == []  # its time is over
    assert protections(unlisted(NOW - 7 * HOUR, wanted)) == []  # long gone from the listing: not asked for ever


def test_no_protection_on_a_datastore_that_is_not_active():
    g = guest(100)
    s = state([g], mode="dry_run", snaps={SRC: (psnap(False),)},
              request_protect={(SRC, AT): RequestProtection(1, NOW + DAY, own=False)})  # fmt: skip
    assert protections(s) == [("protect", "vm/100", (AT,), "requested")]  # planned; the engine's gate holds it
    off = state([g], mode="off", snaps={SRC: (psnap(False),)},
                request_protect={(SRC, AT): RequestProtection(1, NOW + DAY, own=False)})  # fmt: skip
    assert protections(off) == []


def test_the_group_is_not_pruned_before_its_protect():
    pending = pstate(False, RequestProtection(1, NOW + DAY, own=False), last_prune={})
    assert kinds(plan(pending), "prune") == []
    done = pstate(True, RequestProtection(1, NOW + DAY, own=True), last_prune={})
    assert len(kinds(plan(done), "prune")) == 1
    unidentified = pstate(False, None, last_prune={}, request_pending_groups=frozenset({SRC}))
    assert kinds(plan(unidentified), "prune") == []


def test_a_requested_snapshot_without_a_copy_is_not_reported():
    g = guest(100, offsite=DS_B, route_id=1)
    copy = (DS_B[0], DS_B[1], "", "vm/100")
    base = {"snaps": {SRC: (psnap(True),)}, "datastores": [f.ds(), f.ds(DS_B)], "copies": f_copies([g]),
            "last_sync": {copy: NOW}}  # fmt: skip
    assert len(protected_without_copy(f.state([g], **base))) == 1
    ours = f.state([g], request_protect={(SRC, AT): RequestProtection(1, NOW + DAY, own=True)}, **base)
    assert protected_without_copy(ours) == []


def f_copies(guests):
    from app.services.conductor.planner import copies_of

    return copies_of(guests)
