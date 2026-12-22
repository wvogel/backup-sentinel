"""What a node is built of and what its guests are given: CPU model, sockets, cores and RAM of a node
(`/nodes/{node}/status`), sockets, cores, CPU type and pinning of a guest (its config, which the sync reads for the
disks anyway), and the tooltips the cluster page shows for both.

A node's vCPUs and RAM count as given out by the guests that run; what the guests that do not run would take on top is
shown dimmed beside it. Templates and guests gone from PVE count for nothing.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from app.services.human_format import _localize, format_size, short_number

MIB = 1024 * 1024

# From these shares on a bar is yellow, then red: RAM cannot be overbooked far, vCPUs commonly are.
RAM_WARN, RAM_BAD = 80, 90
VCPU_WARN, VCPU_BAD = 150, 200

_ZEN = {"1": "Zen", "2": "Zen 2", "3": "Zen 3", "4": "Zen 4", "5": "Zen 5"}


def cpu_name(model: str | None) -> str:
    """The model as PVE reports it, without the filler: "Intel(R) Xeon(R) Gold 6338 CPU @ 2.00GHz" is
    "Intel Xeon Gold 6338", "AMD EPYC 9354 32-Core Processor" is "AMD EPYC 9354"."""
    name = re.sub(r"\((R|TM|tm)\)", "", str(model or ""))
    name = re.sub(r"@.*$", "", name)
    name = re.sub(r"\b\d+(st|nd|rd|th) Gen\b", "", name)
    name = re.sub(r"\b\d+-Core\b|\bProcessor\b|\bCPU\b", "", name)
    return " ".join(name.split())


def cpu_generation(model: str | None) -> str | int | None:
    """The generation, only where the model's name says it by a fixed rule: a core's name for AMD EPYC ("Zen 4", the
    model number's last digit), a number for Intel Xeon Scalable (the second digit) and for a Core that names it
    ("13th Gen"). None for everything else: a guess is worth less than the model's name."""
    text = str(model or "")
    named = re.search(r"\b(\d+)(?:st|nd|rd|th) Gen\b", text)
    if named:
        return int(named.group(1))
    epyc = re.search(r"\bEPYC (\d)\d\d(\d)", text)
    if epyc and epyc.group(1) in "4789" and epyc.group(2) in _ZEN:
        zen = _ZEN[epyc.group(2)]
        return f"{zen}c" if epyc.group(1) == "8" else zen
    xeon = re.search(r"\b(?:Platinum|Gold|Silver|Bronze) \d([1-5])\d\d", text)
    if xeon and "Xeon" in text:
        return int(xeon.group(1))
    return None


def cpu_clock(model: str | None, lang: str | None = None) -> str | None:
    """The base clock where the model's name carries it ("… @ 2.20GHz" is "2.2 GHz": Intel names it, AMD does not).
    PVE reports no base clock of its own and no turbo clock at all, only the clock of the moment: nothing is made
    up for those."""
    named = re.search(r"@\s*(\d+(?:\.\d+)?)\s*([GM])Hz", str(model or ""))
    if not named:
        return None
    ghz = float(named.group(1)) / (1000 if named.group(2) == "M" else 1)
    return f"{_localize(short_number(ghz), lang)} GHz" if ghz > 0 else None


def _int(value: Any) -> int | None:
    try:
        number = int(value)
    except TypeError, ValueError:
        return None
    return number if number > 0 else None


def node_hardware(resource: Mapping[str, Any], status: Mapping[str, Any] | None) -> dict[str, Any]:
    """What the sync stores for a node: threads and RAM from its row of `/cluster/resources`, model, sockets and cores
    (all sockets' together, as PVE counts them) from `/nodes/{node}/status` (None: not readable, the row's figures
    alone). Only what was read is in it."""
    info = (status or {}).get("cpuinfo")
    info = info if isinstance(info, Mapping) else {}
    memory = (status or {}).get("memory")
    memory = memory if isinstance(memory, Mapping) else {}
    found = {
        "model": str(info.get("model") or "").strip() or None,
        "sockets": _int(info.get("sockets")),
        "cores": _int(info.get("cores")),
        "threads": _int(info.get("cpus")) or _int(resource.get("maxcpu")),
        "memory_bytes": _int(memory.get("total")) or _int(resource.get("maxmem")),
    }
    return {key: value for key, value in found.items() if value is not None}


def guest_hardware(kind: str, config: Mapping[str, Any]) -> dict[str, Any]:
    """What the sync stores of a guest's config: sockets, cores and CPU type of a VM, its pinning (`affinity`) with
    NUMA and hugepages, the balloon's floor; cores, CPU limit and swap of a container."""
    if kind == "lxc":
        found: dict[str, Any] = {
            "cores": _int(config.get("cores")),
            "cpulimit": str(config.get("cpulimit") or "").strip() or None,
            "swap_mib": _int(config.get("swap")),
        }
        if found["cpulimit"] in ("0", "0.0"):
            found["cpulimit"] = None
        return {key: value for key, value in found.items() if value is not None}
    cpu = str(config.get("cpu") or "").split(",")[0].strip()
    numa_nodes = [str(config[key]) for key in sorted(config) if re.fullmatch(r"numa\d+", key)]
    policies = sorted({m.group(1) for text in numa_nodes if (m := re.search(r"\bpolicy=(\w+)", text))})
    found = {
        "sockets": _int(config.get("sockets")) or 1,
        "cores": _int(config.get("cores")) or 1,
        "cpu": cpu.removeprefix("cputype=") or None,
        "affinity": str(config.get("affinity") or "").strip() or None,
        "numa": True if str(config.get("numa") or "0") == "1" or numa_nodes else None,
        "numa_nodes": len(numa_nodes) or None,
        "numa_policy": ", ".join(policies) or None,
        "hugepages": str(config.get("hugepages") or "").strip() or None,
        "balloon_mib": _int(config.get("balloon")),
    }
    return {key: value for key, value in found.items() if value is not None}


def guest_vcpus(kind: str, maxcpu: Any, config: Mapping[str, Any] | None) -> int | None:
    """The vCPUs a guest is given: PVE's `maxcpu` for a VM. A container without a core limit reports the node's whole
    CPU count there: it is given none of its own (0), so the config's `cores` count where the config was read."""
    if kind == "lxc" and config is not None:
        return _int(config.get("cores")) or 0
    return _int(maxcpu)


def _state(percent: int, warn: int, bad: int) -> str:
    return "bad" if percent >= bad else "warn" if percent >= warn else "ok"


def _meter_line(
    label: str, on: int, off: int, total: int, warn: int, bad: int, show: Callable[[int], str], of: str
) -> str:
    """ "vCPU: ⟦68+9 ok⟧ 88 von 128 · 68 % · ⟦dim⟧+12": the bar filled by what runs, dimmed on top what does not; the
    share whole and cut off, of what runs."""
    percent = on * 100 // total
    filled = min(100, percent)
    more = min(100 - filled, off * 100 // total)
    meter = f"{filled}+{more}" if more else str(filled)
    line = (
        f"{label}: ⟦{meter} {_state(percent, warn, bad)}⟧ {of.format(used=show(on), total=show(total))} · {percent} %"
    )
    return f"{line} · ⟦dim⟧+{show(off)}" if off else line


def node_load(node_name: str, vm_rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """The node's guests (no templates, none gone from PVE): how many run and how many do not, and the vCPUs and RAM
    of both."""
    load = {"on": 0, "off": 0, "vcpus_on": 0, "vcpus_off": 0, "ram_on": 0, "ram_off": 0}
    for row in vm_rows:
        if row.get("node_name") != node_name or row.get("is_template") or row.get("missing_since"):
            continue
        side = "on" if row.get("powered_on") else "off"
        load[side] += 1
        load[f"vcpus_{side}"] += int(row.get("vcpus") or 0)
        load[f"ram_{side}"] += int(row.get("memory_bytes") or 0)
    return load


def node_tooltip(
    node: Mapping[str, Any], vm_rows: Iterable[Mapping[str, Any]], t: Callable[..., str], lang: str | None = None
) -> str:
    """The node's tooltip, without its headline (the node's name): what it is built of, then what its guests are
    given. Empty when nothing of it is known yet (before the first sync that read it)."""
    hw = node.get("hw") or {}
    lines: list[str] = []
    if node.get("status") != "online":
        lines.append(f"Status: {node.get('status')}")
    if hw.get("model"):
        generation = cpu_generation(hw["model"])
        shown = t("hardware.generation", n=generation) if isinstance(generation, int) else generation
        parts = (cpu_name(hw["model"]), shown, cpu_clock(hw["model"], lang))
        lines.append("CPU: " + " · ".join(part for part in parts if part))
    threads = hw.get("threads")
    if hw.get("sockets") and hw.get("cores"):
        # PVE counts a node's cores over all its sockets: "2 × 32" is two sockets of 32 cores each.
        built = f"{hw['sockets']} × {hw['cores'] // hw['sockets']}" if hw["cores"] % hw["sockets"] == 0 else hw["cores"]
        lines.append(
            f"{t('hardware.cores')}: {built} · {t('hardware.threads', count=threads)}"
            if threads
            else f"{t('hardware.cores')}: {built}"
        )
    elif threads:
        lines.append(f"{t('hardware.cores')}: {t('hardware.threads', count=threads)}")
    total_ram = hw.get("memory_bytes")
    if total_ram:
        lines.append(f"RAM: {format_size(total_ram, lang)}")
    load = node_load(str(node.get("name")), vm_rows)
    rows: list[str] = []
    of = t("hardware.of")
    if threads and load["vcpus_on"] + load["vcpus_off"]:
        rows.append(_meter_line("vCPU", load["vcpus_on"], load["vcpus_off"], threads, VCPU_WARN, VCPU_BAD, str, of))
    if total_ram and load["ram_on"] + load["ram_off"]:
        rows.append(
            _meter_line(
                "RAM", load["ram_on"], load["ram_off"], total_ram, RAM_WARN, RAM_BAD, lambda b: format_size(b, lang), of
            )
        )
    if rows:
        note = t("hardware.guests_on", count=load["on"])
        if load["off"]:
            note += " · " + t("hardware.guests_off", count=load["off"])
        lines.append(f"§ {t('hardware.given')} · {note}")
        lines.extend(rows)
    return "\n".join(lines)


def _count(t: Callable[..., str], key: str, count: int) -> str:
    return t(f"{key}_one" if count == 1 else f"{key}_other", count=count)


def _hugepages(value: str) -> str:
    return {"1024": "1 GiB", "2": "2 MiB"}.get(value, value)


def guest_tooltip(row: Mapping[str, Any], t: Callable[..., str], lang: str | None = None) -> str:
    """A guest's tooltip, without its headline ("NAME vm/102"): CPU and RAM as configured, and its pinning."""
    hw = row.get("hw") or {}
    vcpus, memory = row.get("vcpus"), row.get("memory_bytes")
    lines: list[str] = []
    if row.get("guest_type") == "lxc":
        parts = [_count(t, "hardware.ct_cores", hw["cores"])] if hw.get("cores") else []
        if not parts and hw:
            parts.append(t("hardware.unlimited"))
        if hw.get("cpulimit"):
            parts.append(t("hardware.cpulimit", limit=hw["cpulimit"]))
    else:
        parts = [f"{hw['sockets']} × {hw['cores']}"] if hw.get("sockets") and hw.get("cores") else []
        if vcpus:
            parts.append(f"{vcpus} vCPU")
        if hw.get("cpu"):
            parts.append(str(hw["cpu"]))
    if parts:
        lines.append("CPU: " + " · ".join(parts))
    if memory:
        ram = [format_size(memory, lang)]
        balloon = hw.get("balloon_mib")
        if balloon and balloon * MIB < memory:
            ram.append(t("hardware.balloon", size=format_size(balloon * MIB, lang)))
        if hw.get("swap_mib"):
            ram.append(t("hardware.swap", size=format_size(hw["swap_mib"] * MIB, lang)))
        lines.append("RAM: " + " · ".join(ram))
    numa = []
    if hw.get("numa"):
        count = hw.get("numa_nodes")
        numa = [_count(t, "hardware.numa_nodes", count) if count else t("hardware.on")]
        if hw.get("numa_policy"):
            numa.append(str(hw["numa_policy"]))
    if hw.get("affinity"):
        lines.append(f"§ {t('hardware.pinning')}")
        lines.append(f"{t('hardware.cores')}: {str(hw['affinity']).replace(',', ', ')}")
    if numa:
        lines.append("NUMA: " + " · ".join(numa))
    if hw.get("hugepages"):
        lines.append(f"Hugepages: {_hugepages(str(hw['hugepages']))}")
    return "\n".join(lines)
