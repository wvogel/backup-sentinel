"""The notes a restore test keeps with its checks, in the reader's language.

The worker writes them once, in English, into the run (`checks["agent"]`, `checks["activity"]`); runs keep
them for good. The page puts them into words when it shows them, so old runs read the same as new ones. What
the host or the guest said (an API error, interface names) stays as it was said, except the host's refusal
when the guest agent is not running: that is put into words."""

from __future__ import annotations

import re
from collections.abc import Callable

_T = r"(?P<t>\d+(?::\d\d){1,2}|\d+ s)"
_LOAD = r"(?P<cores>\d+\.\d) CPU cores, (?P<mib>\d+\.\d) MiB/s written"
# (pattern, i18n key): tried in this order; every match is replaced.
_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), key)
    for pattern, key in (
        (rf"reported (?P<ips>[0-9a-f.:, ]+?) {_T} after the start \(query (?P<n>\d+)\)", "restore.note_reported_at"),
        (r"reported (?P<ips>[0-9a-f.:, ]+?) \(query (?P<n>\d+)\)", "restore.note_reported"),
        (rf"no address in (?P<n>\d+) queries up to {_T} after the start", "restore.note_no_address_at"),
        (r"no address in (?P<n>\d+) queries", "restore.note_no_address"),
        # The host's refusal when the agent is not running in the guest, in words (not the API's wording).
        (
            r"; last answer: (?:no answer after [\d.]+ s \(limit [\d.]+ s\): )?[^;]*?QEMU guest agent is not running"
            r"[^;]*",
            "restore.note_agent_down_last",
        ),
        (
            r"(?:no answer after [\d.]+ s \(limit [\d.]+ s\): )?[^;]*?QEMU guest agent is not running[^;]*",
            "restore.note_agent_down",
        ),
        (r"; last answer: ", "restore.note_last_answer"),
        (r"no answer after (?P<took>\d+\.\d) s \(limit (?P<limit>[\d.]+) s\)", "restore.note_no_answer"),
        (r"answered in (?P<took>\d+\.\d) s", "restore.note_answered"),
        (r"VM config MACs: ", "restore.note_macs"),
        (r"(?<=; )interfaces: ", "restore.note_interfaces"),
        (r" -> no usable IPv4 \(loopback and 169\.254\.x\.x do not count\)", "restore.note_no_ipv4"),
        (
            rf"address heard on the sandbox network \(ARP\): (?P<ips>[0-9.:, ()VLAN]+?) {_T} after the start",
            "restore.note_heard_at",
        ),
        (r"address heard on the sandbox network \(ARP\): (?P<ips>[0-9.:, ()VLAN]+)", "restore.note_heard"),
        (r"(?P<n>\d+) name lookups answered with no such name", "restore.note_dns_answered"),
        (r"(?P<n>\d+) time requests answered", "restore.note_ntp_answered"),
        (
            r"EFI disk in the backup has the (?P<have>2m|4m) format \((?P<size>\d+) bytes\), its config says "
            r"efitype=(?P<want>2m|4m): the guest does not start reliably from this backup; give the VM a new EFI disk",
            "restore.note_efi_mismatch",
        ),
        (
            r"EFI disk in the backup has the (?P<have>2m|4m) format \((?P<size>\d+) bytes\), its config says "
            r"efitype=(?P<want>2m|4m): the test VM got a new EFI disk; the real VM needs one too",
            "restore.note_efi_replaced",
        ),
        (r"; giving the test VM a new one failed: ", "restore.note_efi_failed"),
        (
            r"custom model (?P<model>\S+) is unknown on the restore host: started with host",
            "restore.note_cpu_host",
        ),
        (rf"working until {_T} after the start", "restore.note_working_until"),
        (rf"\(last {_LOAD}\)", "restore.note_last_load"),
        (rf"; then quiet \({_LOAD}\)", "restore.note_then_quiet"),
        (rf"never seen working \({_LOAD}\)", "restore.note_never_working"),
    )
)


def localize(note: str, t: Callable[..., str]) -> str:
    """``note`` with every phrase the worker wrote put into the language of ``t``."""
    mark = t("restore.note_decimal")

    def words(key: str) -> Callable[[re.Match[str]], str]:
        def put(m: re.Match[str]) -> str:
            found = {
                k: (v.replace(".", mark) if k in ("cores", "mib", "took", "limit") else v)
                for k, v in m.groupdict().items()
            }
            return t(key, **found)

        return put

    for pattern, key in _PHRASES:
        note = pattern.sub(words(key), note)
    return note
