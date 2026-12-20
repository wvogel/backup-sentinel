"""The notes a restore test keeps (English, written once) are shown in the reader's language."""

from app.i18n import tl
from app.services.restore_notes import localize


def _de(key, **kw):
    return tl("de", key, **kw)


def _en(key, **kw):
    return tl("en", key, **kw)


AGENT = (
    "no address in 8 queries up to 48 s after the start; last answer: no answer after 3.0 s (limit 8 s): "
    'PVE-Restore API returned HTTP 500: {"message":"QEMU guest agent is not running"}; '
    "address heard on the sandbox network (ARP): 10.0.0.13 23 s after the start"
)


TIMEOUT = "no address in 2 queries; last answer: no answer after 8.0 s (limit 8 s): PVE-Restore API request timed out"


def test_the_agent_note_reads_german_and_says_a_stopped_agent_in_words():
    assert localize(AGENT, _de) == (
        "keine Adresse in 8 Abfragen bis 48 s nach dem Start; der Gast-Agent läuft in der VM nicht; "
        "Adresse im Testnetz gehört (ARP): 10.0.0.13 23 s nach dem Start"
    )
    assert localize(AGENT, _en) == (
        "no address in 8 queries up to 48 s after the start; the guest agent is not running in the VM; "
        "address heard on the sandbox network (ARP): 10.0.0.13 23 s after the start"
    )
    # Any other answer of the host stays as it was said.
    assert localize(TIMEOUT, _de) == (
        "keine Adresse in 2 Abfragen; letzte Antwort: keine Antwort nach 8,0 s (Grenze 8 s): "
        "PVE-Restore API request timed out"
    )


def test_english_stays_as_written():
    for note in (
        TIMEOUT,
        "reported 10.0.0.20, 10.0.1.20 7:59 after the start (query 93)",
        "working until 1:07:59 after the start (last 2.1 CPU cores, 0.5 MiB/s written); then quiet (0.0 CPU cores, 0.0 MiB/s written)",
        "never seen working (0.1 CPU cores, 0.0 MiB/s written)",
        "answered in 0.4 s; VM config MACs: aa:bb; interfaces: lo=127.0.0.1 -> no usable IPv4 (loopback and 169.254.x.x do not count)",
    ):
        assert localize(note, _en) == note


def test_the_other_notes_read_german():
    assert localize("reported 10.0.0.20 7:59 after the start (query 93)", _de) == (
        "meldete 10.0.0.20 7:59 nach dem Start (Abfrage 93)"
    )
    assert localize(
        "working until 43 s after the start (last 1.8 CPU cores, 4.0 MiB/s written); then quiet (0.0 CPU cores, 0.0 MiB/s written)",
        _de,
    ) == (
        "arbeitete bis 43 s nach dem Start (zuletzt 1,8 CPU-Kerne, 4,0 MiB/s geschrieben)"
        "; danach ruhig (0,0 CPU-Kerne, 0,0 MiB/s geschrieben)"
    )
    assert localize("never seen working (0.1 CPU cores, 0.0 MiB/s written)", _de) == (
        "nie arbeitend gesehen (0,1 CPU-Kerne, 0,0 MiB/s geschrieben)"
    )
    assert localize("something the worker never wrote", _de) == "something the worker never wrote"
