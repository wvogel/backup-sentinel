"""PVE prunes by itself (task 9c, amendments A8/A9): read-only.

After each vzdump PVE prunes that guest's group on the PBS when the PBS storage (`prune-backups`, legacy
`maxfiles`) or the backup job (`prune-backups`, overriding the storage's for the job's guests) carries a
retention; `keep-all=1` means PVE does not prune. These prunes bypass Sentinel. This module finds them from
what the regular cluster sync stored (`pve_storages.prune_backups`, the backup jobs' raw config in
`scheduled_jobs`) - never a PVE call from a web request - and compares each with the other rules in force in
its namespace (`job_retention.decisive`): the enabled PBS prune jobs covering it and, where the datastore is in
dry run or active, Sentinel's resolved retention.

`entries(cluster_id)` - one per storage or job that prunes; `compare(entry)` - the verdict for its namespace;
`box(cluster)` - the warning box of the cluster page; `counts()` - per cluster, for the markers;
`for_datastore(host, store)` - every cluster's entries into one datastore (the takeover checklist, the drift
guard).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app import db
from app.i18n import t
from app.services import pbs_topology
from app.services.conductor import app_defaults, job_retention, page, proposal_store
from app.services.conductor import settings as chain
from app.services.conductor.settings import MARK

MAX_NAMES = 10
Place = tuple[str, str, str]  # (pbs_host, store, ns)


@dataclass(frozen=True)
class Entry:
    """One PVE storage or backup job that prunes into a PBS datastore."""

    cluster_id: int
    cluster_name: str
    kind: str  # "storage" | "job"
    ident: str  # storage id or job id
    text: str  # PVE's own text (`keep-daily=7,keep-last=3`, `maxfiles=3`)
    keep: Mapping[str, int]
    guests: tuple[tuple[int, str], ...]  # (vmid, label)
    cadences: frozenset[str]  # "daily" / "weekly" of the guests covered
    place: Place

    @property
    def token(self) -> str:
        """What the takeover confirm box posts to accept that PVE keeps pruning here."""
        return f"pve:{self.cluster_id}:{self.kind}:{self.ident}"

    @property
    def label(self) -> str:
        return t(f"pve_prune.kind_{self.kind}", id=self.ident)


def keep_text(keep: Mapping[str, int] | None) -> str:
    if not keep:
        return t("readiness.ds_keeps_all")
    return ", ".join(f"{t('conductor.' + k)} {v}" for k, v in keep.items())


def _guest_label(row: Mapping[str, Any]) -> str:
    return f"{row['name']} ({row['vmid']})" if row.get("name") else str(row["vmid"])


def entries(cluster_id: int, cluster_name: str = "") -> list[Entry]:
    """The storages and backup jobs of one cluster that make PVE prune on a PBS (from stored data)."""
    hosts = proposal_store.pbs_hosts()
    targets = {tg["storage_id"]: tg for tg in db.list_pve_pbs_targets(cluster_id)}
    storages = {s["storage_id"]: s for s in db.list_pve_storages(cluster_id)}
    rows = db.list_cluster_guests(cluster_id)
    labels = {r["vmid"]: _guest_label(r) for r in rows}
    plans, _targets = page.load_plans(cluster_id, rows)
    jobs = [
        j
        for j in db.list_scheduled_jobs(cluster_id)
        if j["owner_kind"] == "cluster" and j["kind"] == "backup" and j.get("enabled", True)
    ]
    by_storage: dict[str, set[int]] = {}
    found: list[Entry] = []

    def entry(kind: str, ident: str, text: str, keep: Mapping[str, int], vmids: set[int], storage_id: str) -> None:
        target = targets.get(storage_id)
        if target is None:
            return  # not a PBS storage
        place = (
            proposal_store.target_host(target, hosts),
            str(target["datastore"]),
            str(target.get("namespace") or ""),
        )
        guests = tuple((v, labels.get(v, str(v))) for v in sorted(vmids))
        cadences = frozenset(plans[v].cadence for v in vmids if v in plans) or frozenset({"daily"})
        found.append(Entry(cluster_id, cluster_name, kind, ident, text, keep, guests, cadences, place))

    for job in jobs:
        raw = job.get("raw") or {}
        storage_id = str(job.get("storage") or raw.get("storage") or "")
        vmids = set(job.get("vmids") or [])
        if "prune-backups" in raw:  # the job's own retention overrides the storage's for its guests
            text = str(raw.get("prune-backups") or "")
            keep = job_retention.parse_pve(text)
            if keep:
                entry("job", str(job["job_id"]), text, keep, vmids, storage_id)
            continue
        by_storage.setdefault(storage_id, set()).update(vmids)
    for storage_id, row in storages.items():
        text = str(row.get("prune_backups") or "")
        keep = job_retention.parse_pve(text)
        if keep:
            entry("storage", storage_id, text, keep, by_storage.get(storage_id, set()), storage_id)
    return sorted(found, key=lambda e: (e.kind != "storage", e.ident))


def _all_entries() -> list[Entry]:
    return [e for c in db.list_clusters() for e in entries(c["id"], c["name"])]


def counts() -> dict[int, int]:
    """Cluster id -> how many storages/jobs make PVE prune (only clusters with any)."""
    result: dict[int, int] = {}
    for e in _all_entries():
        result[e.cluster_id] = result.get(e.cluster_id, 0) + 1
    return result


def for_datastore(host: str, store: str) -> list[Entry]:
    """Every cluster's entries that prune into (host, store)."""
    return [e for e in _all_entries() if e.place[:2] == (host, store)]


def _pbs_rules(place: Place) -> list[job_retention.Rule]:
    """The enabled, scheduled PBS prune jobs (not Sentinel's own) covering the namespace, each its own rule."""
    hosts = proposal_store.pbs_hosts()
    rules, seen = [], set()
    for job in db.list_pbs_jobs("prune"):
        raw = dict(job.get("raw") or {})
        if hosts.get(job["owner_id"]) != place[0] or job.get("store") != place[1]:
            continue
        if not job.get("enabled", True) or not str(job.get("schedule") or "").strip():
            continue
        if MARK in str(job.get("comment") or raw.get("comment") or ""):
            continue
        raw.setdefault("ns", job.get("ns") or "")
        if job["job_id"] in seen or not job_retention.covers(raw, place[2]):
            continue
        seen.add(job["job_id"])
        rules.append(job_retention.Rule(t("pve_prune.rule_pbs_job", id=job["job_id"]), job_retention.keep_of(raw)))
    return rules


def _sentinel_rules(place: Place, cadences: frozenset[str]) -> list[job_retention.Rule]:
    """Sentinel's resolved retention for the guests' cadences, where the datastore is in dry run or active."""
    mode = db.get_conductor_datastore(*place[:2]).get("mode") or "off"
    if mode not in ("dry_run", "active"):
        return []
    row = db.get_conductor_namespace(*place)
    if mode == "active" and not job_retention.has_own(row):
        return []  # an active datastore prunes no namespace without a row of its own
    pbs_row, app = db.get_conductor_pbs(place[0]), app_defaults.load()
    return [
        job_retention.Rule(
            t("pve_prune.rule_sentinel", kind=t(f"conductor.ret_{cadence}")),
            dict(chain.resolve_retention(None, cadence, row, pbs_row, app, pull_target=False) or {}),
        )
        for cadence in sorted(cadences)
    ]


def compare(entry: Entry) -> job_retention.Comparison:
    others = _pbs_rules(entry.place) + _sentinel_rules(entry.place, entry.cadences)
    return job_retention.decisive(job_retention.Rule("PVE", entry.keep), others)


def verdict_text(found: job_retention.Comparison) -> str:
    if found.verdict == "decisive" and found.alone:
        return t("pve_prune.verdict_alone")
    if found.verdict == "laxer":
        stricter = sorted({label for row in found.options for label in row.least if label != "PVE"})
        return t("pve_prune.verdict_laxer", rules=", ".join(stricter) or "–")
    return t(f"pve_prune.verdict_{found.verdict}")


def _option_lines(found: job_retention.Comparison) -> list[str]:
    lines = []
    for row in found.options:
        values = " · ".join(f"{label} {'–' if v is None else v}" for label, v in row.values)
        lines.append(
            t("pve_prune.option_line", option=t("conductor." + row.option), values=values, least=", ".join(row.least))
        )
    return lines


def _place_label(place: Place, names: Mapping[str, str]) -> str:
    host, store, ns = place
    return f"{names.get(host) or host}/{store}" + (f"/{ns}" if ns else "")


def _guests_text(entry: Entry) -> str:
    names = [label for _vmid, label in entry.guests]
    if not names:
        return t("pve_prune.guests_none")
    shown = ", ".join(names[:MAX_NAMES]) + (f" +{len(names) - MAX_NAMES}" if len(names) > MAX_NAMES else "")
    return t("pve_prune.guests_one" if len(names) == 1 else "pve_prune.guests", count=len(names), names=shown)


def item(entry: Entry, names: Mapping[str, str]) -> dict[str, Any]:
    found = compare(entry)
    return {
        "title": t("pve_prune.item_title", what=entry.label),
        "keep": keep_text(entry.keep),
        "text": entry.text,
        "guests": _guests_text(entry),
        "namespaces": [
            {
                "place": _place_label(entry.place, names),
                "verdict": verdict_text(found),
                "state": "missing" if found.verdict in ("decisive", "incomparable") else "info",
                "lines": _option_lines(found),
            }
        ],
    }


def box(cluster: Mapping[str, Any]) -> dict[str, Any] | None:
    """The warning box "PVE prunt selbst" of the cluster page (None: PVE prunes nowhere)."""
    found = entries(cluster["id"], cluster.get("name") or "")
    if not found:
        return None
    names = pbs_topology.display_names(db.list_pbs_connections())
    return {
        "items": [item(e, names) for e in found],
        "as_of": cluster.get("last_pve_sync_success_at"),
        "count": len(found),
    }
