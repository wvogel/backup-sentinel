"""PVE prunes by itself (task 9c, amendments A8/A9): read-only.

After each vzdump PVE prunes that guest's group on the PBS when the PBS storage (`prune-backups`, legacy
`maxfiles`) or the backup job (`prune-backups`, overriding the storage's for the job's guests) carries a
retention; `keep-all=1` means PVE does not prune. These prunes bypass Sentinel. This module finds them from
what the regular cluster sync stored (`pve_storages.prune_backups`, the backup jobs' raw config in
`scheduled_jobs`) - never a PVE call from a web request - and compares each with the other rules in force in
its namespace by SIMULATION (`job_retention.simulate`: PBS's own prune selection on a regular history of one
snapshot a day or a week): the enabled PBS prune jobs covering it and, where the datastore is in dry run or
active, Sentinel's resolved retention - each alone and all together, and which one decides.

`entries(cluster_id)` - one per storage or job that prunes; `compare(entry)` - per cadence the simulated kept sets (`job_retention.simulate`), `sentences(entry)` - them in
words;
`box(cluster)` - the warning box of the cluster page; `counts()` - per cluster, for the markers;
`for_datastore(host, store)` - every cluster's entries into one datastore (the takeover checklist, the drift
guard).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.config import DEFAULT_TIMEZONE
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


def _pbs_keeps(place: Place) -> list[dict[str, int]]:
    """The keep values of the enabled, scheduled PBS prune jobs (not Sentinel's own) covering the namespace; a job
    without any keep option keeps everything (`{}`)."""
    return [keep for _job_id, keep in pbs_rules(place)]


def pbs_rules(place: Place) -> list[tuple[str, dict[str, int]]]:
    """(job id, keep values) of the enabled, scheduled PBS prune jobs (not Sentinel's own) covering the
    namespace; a job without any keep option keeps everything (`{}`)."""
    hosts = proposal_store.pbs_hosts()
    keeps, seen = [], set()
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
        keeps.append((str(job["job_id"]), job_retention.keep_of(raw)))
    return keeps


def mode_of(place: Place) -> str:
    return db.get_conductor_datastore(*place[:2]).get("mode") or "off"


def sentinel_keep(place: Place, cadence: str) -> dict[str, int] | None:
    return _sentinel_keep(place, cadence)


def _sentinel_keep(place: Place, cadence: str) -> dict[str, int] | None:
    """Sentinel's resolved retention for a cadence where the datastore is in dry run or active (None: not in
    force; `{}`: it keeps everything - "do not prune", or an active namespace without a row of its own)."""
    mode = db.get_conductor_datastore(*place[:2]).get("mode") or "off"
    if mode not in ("dry_run", "active"):
        return None
    row = db.get_conductor_namespace(*place)
    if mode == "active" and not job_retention.has_own(row):
        return {}
    pbs_row, app = db.get_conductor_pbs(place[0]), app_defaults.load()
    return dict(chain.resolve_retention(None, cadence, row, pbs_row, app, pull_target=False) or {})


def compare(entry: Entry, now: datetime | None = None) -> dict[str, job_retention.Simulated]:
    """Per cadence of the guests covered: PVE alone, the PBS jobs alone, Sentinel alone, all together
    (`job_retention.simulate` on a regular history)."""
    now = now or datetime.now(UTC)
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    pbs = _pbs_keeps(entry.place)
    return {
        cadence: job_retention.simulate(entry.keep, pbs, _sentinel_keep(entry.place, cadence), now, cadence, tz)
        for cadence in sorted(entry.cadences)
    }


def age_text(delta: timedelta) -> str:
    """How far back the oldest kept snapshot is: days up to 60, then months, then years (whole, truncated)."""
    days = max(0, delta.days)
    if days <= 60:
        return t("pve_prune.age_day" if days == 1 else "pve_prune.age_days", count=days)
    if days < 730:
        months = int(days / 30.44)
        return t("pve_prune.age_month" if months == 1 else "pve_prune.age_months", count=months)
    years = int(days / 365.25)
    return t("pve_prune.age_year" if years == 1 else "pve_prune.age_years", count=years)


def _alone(kept: job_retention.Kept, now: datetime) -> str:
    if kept.everything:
        return t("pve_prune.keeps_all")
    return t("pve_prune.kept", count=kept.count, age=age_text(now - kept.oldest) if kept.oldest else "–")


def sentence(found: job_retention.Simulated, cadence: str, pbs_jobs: int, now: datetime) -> str:
    """ "Bei täglichen Sicherungen behält PVE allein 3 (bis 2 Tage zurück) · der PBS-Job allein 36 (bis ca. 6 Monate
    zurück) · zusammen bleiben 3 → PVE ist die ausschlaggebende Regel." """
    parts = [t("pve_prune.part_pve", kept=_alone(found.pve, now))]
    if found.pbs is not None:
        key = "pve_prune.part_pbs_one" if pbs_jobs == 1 else "pve_prune.part_pbs_many"
        parts.append(t(key, kept=_alone(found.pbs, now)))
    if found.sentinel is not None:
        parts.append(t("pve_prune.part_sentinel", kept=_alone(found.sentinel, now)))
    parts.append(t("pve_prune.part_combined", count=found.combined.count))
    if found.verdict == "decisive" and not found.others_prune:
        verdict = t("pve_prune.verdict_alone")
    elif found.verdict == "laxer":
        who = []
        if found.pbs is not None:
            who.append(t("pve_prune.who_pbs_one" if pbs_jobs == 1 else "pve_prune.who_pbs_many"))
        if found.sentinel is not None and not found.sentinel.everything:
            who.append(t("pve_prune.who_sentinel"))
        verdict = t("pve_prune.verdict_laxer", who=t("pve_prune.and").join(who) or "–")
    else:
        verdict = t(f"pve_prune.verdict_{found.verdict}")
    return t(f"pve_prune.cadence_{cadence}") + " " + " · ".join(parts) + " → " + verdict


def note(cadence: str) -> str:
    return t(f"pve_prune.note_{cadence}")


def sentences(entry: Entry, now: datetime | None = None) -> list[dict[str, str]]:
    """Per cadence: the sentence, its verdict key and the muted note."""
    now = now or datetime.now(UTC)
    pbs_jobs = len([k for k in _pbs_keeps(entry.place) if k])
    return [
        {"cadence": cadence, "sentence": sentence(found, cadence, pbs_jobs, now), "verdict": found.verdict,
         "note": note(cadence)}
        for cadence, found in compare(entry, now).items()
    ]  # fmt: skip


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
    return {
        "title": t("pve_prune.item_title", what=entry.label),
        "keep": keep_text(entry.keep),
        "text": entry.text,
        "guests": _guests_text(entry),
        "place": _place_label(entry.place, names),
        "namespaces": [
            {
                **line,
                "place": _place_label(entry.place, names),
                "state": "missing" if line["verdict"] != "laxer" else "info",
            }
            for line in sentences(entry)
        ],
    }


def box(cluster: Mapping[str, Any], admin: bool = False) -> dict[str, Any] | None:
    """The warning box "PVE prunt selbst" of the cluster page (None: PVE prunes nowhere and Sentinel switched
    nothing off). Per storage/job its card state (task 9d, app.services.conductor.pve_retention); for an admin
    also the token's rights (the button's disabled reason) and the confirm box's numbers. `off`: what Sentinel
    switched off in PVE (to restore)."""
    from app.services.conductor import pve_retention  # it builds on this module

    found = entries(cluster["id"], cluster.get("name") or "")
    granted = None
    if admin:
        objects = [(e.kind, e.ident) for e in found] + [
            (r["original"]["object_kind"], r["original"]["object_id"]) for r in db.list_pve_retention(cluster["id"])
        ]
        granted = pve_retention.rights(cluster, list(dict.fromkeys(objects))) if objects else None
    off = pve_retention.off_items(cluster, found, granted)
    if not found and not off:
        return None
    names = pbs_topology.display_names(db.list_pbs_connections())
    cards = pve_retention.cards(cluster, found, granted)
    items = []
    for e in found:
        shown = item(e, names)
        shown["card"] = cards[(e.kind, e.ident)]
        shown["kind"], shown["id"] = e.kind, e.ident
        shown["dom"] = "pve-off-" + e.kind + "-" + "".join(c if c.isalnum() else "-" for c in e.ident)
        if admin:
            shown["confirm"] = [
                {**line, "place": _place_label(e.place, names)} for line in pve_retention.consequence(e)
            ]
        items.append(shown)
    return {
        "items": items,
        "off": off,
        "admin": admin,
        "as_of": cluster.get("last_pve_sync_success_at"),
        "count": len(found),
    }
