"""The guest's name beside its backup group: a group ("vm/100") is never shown alone where the name is known.

A group on a PBS is a guest only by its place (PBS, datastore, namespace): two clusters sharing a datastore have
their own vm/100 each, so the name never comes from the bare vmid. The place is taken from the last tick's
observation (every guest's backup target and offsite copy). The places of the last tick are kept in the
database (`remember`), so the names are there right after an app start, before the first tick; only for a
group no guest writes the group stands alone."""

import json
import logging
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from app import db
from app.services.conductor.model import GroupKey

logger = logging.getLogger(__name__)

_KEY = "conductor.guest_places"
_saved: str | None = None  # what `remember` wrote last, so an unchanged tick writes nothing


def shown(name: str | None, group: str) -> str:
    """ "NAME vm/100"; the group alone only without a name."""
    return f"{name} {group}" if name else group


def of_cluster(cluster_id: int) -> dict[int, str]:
    """vmid -> name of one cluster's guests (empty when unreadable)."""
    try:
        return {int(vm["vmid"]): str(vm["name"]) for vm in db.list_cluster_guests(cluster_id) if vm.get("name")}
    except Exception:
        return {}


def guest_shown(names: Mapping[int, str], vmid: int | str) -> str:
    """ "NAME (100)" of a guest known by its cluster and vmid (the form of the guest lists)."""
    try:
        name = names.get(int(vmid))
    except TypeError, ValueError:
        name = None
    return f"{name} ({vmid})" if name else str(vmid)


def _owners(state: Any) -> dict[GroupKey, tuple[int, int] | None]:
    owners: dict[GroupKey, tuple[int, int] | None] = {}

    def put(key: GroupKey | None, owner: tuple[int, int]) -> None:
        if key is None:
            return
        key = (key[0], key[1], key[2] or "", key[3])
        owners[key] = owner if owners.get(key, owner) == owner else None  # two guests claim it: nobody's

    for g in getattr(state, "guests", ()):
        put(g.target, (g.cluster_id, g.vmid))
        put(g.offsite, (g.cluster_id, g.vmid))
    for c in getattr(state, "copies", ()):
        put(c.target, (c.cluster_id, c.vmid))
        put(c.offsite, (c.cluster_id, c.vmid))
    return owners


def remember(state: Any) -> None:
    """Keep the places of this tick's guests for the time before the next app start's first tick. Written
    only when they changed. Never raises."""
    global _saved
    try:
        rows = sorted([*key, *owner] for key, owner in _owners(state).items() if owner is not None)
        text = json.dumps(rows, separators=(",", ":"))
        if text != _saved:
            db.save_settings({_KEY: text})
            _saved = text
    except Exception:
        logger.debug("The guests' backup places could not be kept", exc_info=True)


def _remembered() -> dict[GroupKey, tuple[int, int] | None]:
    """The places kept by the last tick before this app start (empty when none or unreadable)."""
    try:
        rows = json.loads(db.get_settings_dict(_KEY).get(_KEY) or "[]")
        return {(str(h), str(s), str(ns), str(g)): (int(cid), int(vmid)) for h, s, ns, g, cid, vmid in rows}
    except Exception:
        return {}


def by_place(state: Any = None) -> Callable[[Iterable[str]], str | None]:
    """A lookup (pbs_host, store, ns, group) -> the guest's name or None. `state`: an observed state; the
    last tick's when omitted. Each cluster's guests are read once, only when asked."""
    if state is None:
        from app.services.conductor import engine

        state = engine.last_state()  # stays while a tick observes
    owners = _owners(state) if state is not None else _remembered()
    cache: dict[int, dict[int, str]] = {}

    def name(key: Iterable[str]) -> str | None:
        host, store, ns, group = key
        owner = owners.get((host, store, ns or "", group))
        if owner is None:
            return None
        cid, vmid = owner
        if cid not in cache:
            cache[cid] = of_cluster(cid)
        return cache[cid].get(vmid)

    return name


def labeller(state: Any = None) -> Callable[[Iterable[str]], str]:
    """(pbs_host, store, ns, group) -> "NAME vm/100" (the group alone without a name)."""
    name = by_place(state)

    def label(key: Iterable[str]) -> str:
        key = tuple(key)
        return shown(name(key), key[3])

    return label
