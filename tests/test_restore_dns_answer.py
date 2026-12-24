"""The helper's quick "no such name" for a guest's name lookups on the sandbox leg (on for every test)."""

from app.i18n import tl
from app.services import restore_helper_agent as agent
from app.services.restore_notes import localize

OWN = bytes.fromhex("020000000001")
GUEST = bytes.fromhex("0a0b0c0d0e0f")


def _arp(sender_ip, target_ip, op=1, mac=GUEST):
    return (
        b"\xff" * 6 + mac + b"\x08\x06\x00\x01\x08\x00\x06\x04\x00" + bytes([op]) + mac + bytes(sender_ip) + bytes(6)
    ) + bytes(target_ip)


def _never(ip):
    return False


def test_the_guests_question_for_its_gateway_is_answered_with_our_card():
    reply = agent.arp_answer(_arp([10, 9, 0, 5], [10, 9, 0, 1]), OWN, _never)
    assert reply[0:6] == GUEST and reply[6:12] == OWN  # to the guest, from us
    assert reply[20:22] == b"\x00\x02"  # an ARP reply
    assert reply[22:28] == OWN and reply[28:32] == bytes([10, 9, 0, 1])  # "10.9.0.1 is at our card"
    assert reply[32:38] == GUEST and reply[38:42] == bytes([10, 9, 0, 5])


def test_questions_about_the_guests_own_address_stay_unanswered():
    # an answer would be an address conflict: the guest would not take its address
    assert agent.arp_answer(_arp([0, 0, 0, 0], [10, 9, 0, 5]), OWN, _never) is None  # ARP probe
    assert agent.arp_answer(_arp([10, 9, 0, 5], [10, 9, 0, 5]), OWN, _never) is None  # announcement
    assert agent.arp_answer(_arp([10, 9, 0, 5], [10, 9, 0, 6]), OWN, lambda ip: ip == "10.9.0.6") is None  # claimed
    assert agent.arp_answer(_arp([10, 9, 0, 5], [169, 254, 1, 1]), OWN, _never) is None
    assert agent.arp_answer(_arp([10, 9, 0, 5], [10, 9, 0, 1], op=2), OWN, _never) is None  # a reply, not a question
    assert agent.arp_answer(_arp([10, 9, 0, 254], [10, 9, 0, 1], mac=OWN), OWN, _never) is None  # our own question


QUESTION = b"\x03vpn\x07example\x03org\x00\x00\x01\x00\x01"


def _query(dst_mac=OWN, dport=53, flags=b"\x01\x00", frag=b"\x00\x00", proto=17):
    dns = b"\x12\x34" + flags + b"\x00\x01" + b"\x00" * 6 + QUESTION
    udp = (40000).to_bytes(2, "big") + dport.to_bytes(2, "big") + (8 + len(dns)).to_bytes(2, "big") + b"\x00\x00" + dns
    ip = (
        b"\x45\x00"
        + (20 + len(udp)).to_bytes(2, "big")
        + b"\x00\x01"
        + frag
        + bytes([64, proto])
        + b"\x00\x00"
        + bytes([10, 9, 0, 5])
        + bytes([9, 9, 9, 9])
    )
    return dst_mac + GUEST + b"\x08\x00" + ip + udp


def test_a_name_lookup_is_answered_no_such_name_in_the_asked_servers_name():
    reply = agent.dns_refusal(_query(), OWN)
    assert reply[0:6] == GUEST and reply[6:12] == OWN
    ip = reply[14:34]
    assert ip[12:16] == bytes([9, 9, 9, 9]) and ip[16:20] == bytes([10, 9, 0, 5])  # from the asked server
    assert agent._ip_checksum(ip) == 0  # a correct header sums to zero
    assert reply[34:36] == b"\x00\x35" and reply[36:38] == (40000).to_bytes(2, "big")
    dns = reply[42:]
    assert dns[0:2] == b"\x12\x34"
    assert dns[2] & 0x80 and dns[2] & 0x01  # an answer; recursion desired as asked
    assert dns[3] & 0x0F == 3  # NXDOMAIN
    assert dns[4:6] == b"\x00\x01" and dns[12:] == QUESTION


def test_anything_else_is_left_alone():
    assert agent.dns_refusal(_query(dst_mac=b"\xff" * 6), OWN) is None  # not to our card
    assert agent.dns_refusal(_query(dport=123), OWN) is None  # not DNS
    assert agent.dns_refusal(_query(proto=6), OWN) is None  # TCP
    assert agent.dns_refusal(_query(frag=b"\x20\x00"), OWN) is None  # a fragment
    assert agent.dns_refusal(_query(flags=b"\x81\x80"), OWN) is None  # an answer, not a query
    assert agent.dns_refusal(_query(), OWN, own_ips={"9.9.9.9"}) is None  # meant for one of our own addresses
    assert agent.dns_refusal(_query()[:40], OWN) is None


def _time_request(mode=3, version=4, dport=123, dst=(192, 0, 2, 7)):
    ntp = bytes([(version << 3) | mode, 0, 6, 0]) + bytes(36) + b"\xaa\xbb\xcc\xdd\x01\x02\x03\x04"
    udp = (50123).to_bytes(2, "big") + dport.to_bytes(2, "big") + (8 + len(ntp)).to_bytes(2, "big") + b"\x00\x00" + ntp
    ip = b"\x45\x00" + (20 + len(udp)).to_bytes(2, "big") + b"\x00\x01\x00\x00\x40\x11\x00\x00"
    return OWN + GUEST + b"\x08\x00" + ip + bytes([10, 9, 0, 5]) + bytes(dst) + udp


def test_a_time_request_is_answered_with_our_time_in_the_asked_servers_name():
    reply = agent.ntp_answer(_time_request(), OWN, (), now=1_800_000_000.5)
    assert reply[0:6] == GUEST and reply[6:12] == OWN
    ip = reply[14:34]
    assert ip[12:16] == bytes([192, 0, 2, 7]) and ip[16:20] == bytes([10, 9, 0, 5])
    assert agent._ip_checksum(ip) == 0
    assert reply[34:36] == (123).to_bytes(2, "big") and reply[36:38] == (50123).to_bytes(2, "big")
    ntp = reply[42:]
    assert len(ntp) == 48
    assert ntp[0] == (4 << 3) | 4 and ntp[1] == 2 and ntp[2] == 6  # server, version as asked; stratum 2; poll kept
    assert ntp[24:32] == b"\xaa\xbb\xcc\xdd\x01\x02\x03\x04"  # origin: the asker's own transmit time
    seconds = int.from_bytes(ntp[40:44], "big")
    assert seconds == 1_800_000_000 + 2_208_988_800 and ntp[44] == 0x80  # our clock, half a second
    assert ntp[32:40] == ntp[40:48]


def test_only_a_clients_time_request_is_answered():
    assert agent.ntp_answer(_time_request(mode=4), OWN, (), 1.0) is None  # a server's answer
    assert agent.ntp_answer(_time_request(mode=1), OWN, (), 1.0) is None  # a peer
    assert agent.ntp_answer(_time_request(dport=124), OWN, (), 1.0) is None
    assert agent.ntp_answer(_time_request(), OWN, {"192.0.2.7"}, 1.0) is None  # meant for one of our addresses
    assert agent.ntp_answer(_time_request()[:60], OWN, (), 1.0) is None  # cut short
    assert agent.dns_refusal(_time_request(), OWN) is None


def test_off_unless_switched_on():
    assert agent.answer_state()["dns"] is False
    try:
        assert agent.answer_state(True)["dns"] is True
        assert agent.answer_state()["dns"] is True  # asking again leaves it
    finally:
        agent.answer_state(False)


def test_the_note_reads_in_the_readers_language():
    note = "12 name lookups answered with no such name"
    assert localize(note, lambda k, **kw: tl("en", k, **kw)) == note
    assert localize(note, lambda k, **kw: tl("de", k, **kw)) == "12 Namensanfragen mit „gibt es nicht“ beantwortet"


def test_the_note_counts_time_requests_too():
    note = "3 name lookups answered with no such name, 4 time requests answered"
    assert localize(note, lambda k, **kw: tl("en", k, **kw)) == note
    said = localize(note, lambda k, **kw: tl("de", k, **kw))
    assert said == "3 Namensanfragen mit „gibt es nicht“ beantwortet, 4 Zeitanfragen beantwortet"


def test_a_quoted_api_path_keeps_its_words():
    note = "last answer: HTTP 500 for /qemu/9000/agent/network-get-interfaces: not running; interfaces: none"
    said = localize(note, lambda k, **kw: tl("de", k, **kw))
    assert "network-get-interfaces:" in said and "; interfaces: " not in said


def test_the_note_of_a_replaced_cpu_model_reads_in_german():
    note = "custom model x86-64-v3-win is unknown on the restore host: started with host"
    said = localize(note, lambda k, **kw: tl("de", k, **kw))
    assert said == "eigenes Modell x86-64-v3-win ist auf dem Restore-Host unbekannt: mit „host“ gestartet"


def test_the_note_of_an_unfit_efi_disk_reads_in_german():
    note = (
        "EFI disk in the backup has the 2m format (131072 bytes), its config says efitype=4m: "
        "the guest does not start reliably from this backup; give the VM a new EFI disk"
    )
    said = localize(note, lambda k, **kw: tl("de", k, **kw))
    assert said.startswith("EFI-Disk im Backup hat das 2m-Format (131072 Bytes), die Konfiguration sagt efitype=4m")


def test_the_note_of_a_replaced_efi_disk_reads_in_german():
    note = (
        "EFI disk in the backup has the 2m format (131072 bytes), its config says efitype=4m: "
        "the test VM got a new EFI disk; the real VM needs one too"
    )
    said = localize(note, lambda k, **kw: tl("de", k, **kw))
    assert said.endswith("efitype=4m: Test-VM mit neuer EFI-Disk gestartet; die echte VM braucht ebenfalls eine neue")


def test_the_hover_card_of_a_run_has_its_checks_per_address_and_its_notes():
    from app.web.common import restore_status_card, templates

    run = {
        "result": "passed",
        "checks": {
            "100.64.0.200": {"icmp": False, "arp": False, "ports": {"445": False}},
            "10.0.8.14": {"icmp": True, "arp": True, "ports": {"445": True}},
            "since_boot": {"ICMP": 21, "ARP": 21, "TCP 445": 98},
            "agent": "reported 10.0.8.14 36 s after the start (query 5); last answer: x",
            "cpu": "custom model x86-64-v3-win is unknown on the restore host: started with host",
        },
    }
    card = restore_status_card(run)
    assert [row["ip"] for row in card["rows"]] == ["10.0.8.14"]  # the silent fallback address is left out
    assert card["rows"][0]["chips"] == [
        {"label": "ICMP", "ok": True, "since": "21 s"},
        {"label": "ARP", "ok": True, "since": "21 s"},
        {"label": ":445", "ok": True, "since": "1:38"},
    ]
    silent = {"result": "failed", "checks": {"100.64.0.200": {"icmp": False, "arp": False, "ports": {}}}}
    dead = restore_status_card(silent)["rows"]  # nothing answered at all: what was tried stays
    assert [row["ip"] for row in dead] == ["100.64.0.200"] and not dead[0]["alive"]
    down = (
        "no address in 31 queries up to 2:49 after the start; last answer: no answer after 3.0 s (limit 8 s): "
        "PVE-Restore API returned HTTP 500 for /nodes/n/qemu/9000/agent/network-get-interfaces: "
        '{"data":null,"message":"QEMU guest agent is not running\\n"}; '
        "address heard on the sandbox network (ARP): 10.0.8.14 28 s after the start"
    )
    notes = restore_status_card({"result": "passed", "checks": {"agent": down}})["notes"]
    # Where the address came from stands first, as a note of its own; the agent's note keeps the rest.
    assert [(n["label"], n["lines"]) for n in notes] == [
        ("Adresse", ["10.0.8.14", "ARP 28 s"]),
        (
            "Gast-Agent",
            ["keine Adresse in 31 Abfragen bis 2:49 nach dem Start", "der Gast-Agent läuft in der VM nicht"],
        ),
    ]
    assert [(n["label"], n["warn"], n["lines"]) for n in card["notes"]] == [
        ("Adresse", False, ["10.0.8.14", "Gast-Agent 36 s (Abfrage 5)"]),
        ("Gast-Agent", False, ["letzte Antwort: x"]),
        ("CPU", True, card["notes"][2]["lines"]),
    ]
    assert not card["rows"][0]["show_ip"]  # one address, named by the note: the chips stand alone
    html = templates.env.get_template("_run_tip.html").render(card=card)
    assert "erfolgreich" in html  # a run without a name keeps the result word as its headline
    assert '<template class="tip-card">' in html and "tipc-passed" in html and "x86-64-v3-win" in html
    failed = restore_status_card({"result": "error", "checks": {"error": "boom <b>"}})
    assert failed["error"] == "boom <b>" and not failed["rows"]
    assert "boom &lt;b&gt;" in templates.env.get_template("_run_tip.html").render(card=failed)  # escaped
    assert restore_status_card({"status": "queued", "checks": None}) is None
    assert templates.env.get_template("_run_tip.html").render(card=None).strip() == ""


def test_the_recognised_places_name_the_cluster_once_and_the_place_in_parts():
    from app.web.routes_restore import diag_by_cluster, diag_place

    assert diag_place("pbs:pbs-a/store-a/site/deeper") == ["pbs-a", "store-a", "site/deeper"]
    assert diag_place("pbs:pbs-a/store-a") == ["pbs-a", "store-a"]
    assert diag_by_cluster(["c1:vm-a", "c1:vm-b", "c2:vm-c", "bare"]) == [
        ("c1", ["vm-a", "vm-b"]),
        ("c2", ["vm-c"]),
        ("", ["bare"]),
    ]
    assert diag_by_cluster([]) == []


def test_the_hover_card_names_the_guest_its_cluster_and_the_whole_restore_in_its_headline():
    from app.web.common import restore_status_card, templates

    run = {
        "result": "passed",
        "vm_name": "db01",
        "vmid_src": 102,
        "cluster_name": "cluster-a",
        "disk_bytes": 200 * 2**30,
        "bytes_done": 100 * 2**30,
        "duration_seconds": 877,
        "phase_timings": {"restoring": 500, "booting": 60},
        "checks": {
            "10.0.8.14": {"icmp": True, "arp": True, "ports": {"445": True, "3389": True}},
            "since_boot": {"ICMP": 29, "ARP": 29, "TCP 445": 52, "TCP 3389": 49},
            "agent": (
                "reported 10.0.8.14 52 s after the start (query 8); "
                "address heard on the sandbox network (ARP): 10.0.8.14 29 s after the start"
            ),
        },
    }
    card = restore_status_card(run)
    assert (card["name"], card["word"], card["cluster"]) == ("db01 (102)", "", "cluster-a")
    assert card["meta"] == ["200 GB", "205 MiB/s", "14:37"]  # size, bytes copied by the copy's seconds, the whole test
    assert [ch["label"] for ch in card["rows"][0]["chips"]] == ["ICMP", "ARP", ":3389", ":445"]  # as they answered
    # What was heard first stands first; one address from both, so it is said once.
    assert card["notes"][0] == {
        "label": "Adresse",
        "warn": False,
        "lines": ["10.0.8.14", "ARP 29 s · Gast-Agent 52 s (Abfrage 8)"],
        "mono": True,
    }
    html = templates.env.get_template("_run_tip.html").render(card=card)
    assert "db01 (102)" in html and "erfolgreich" not in html and html.count("10.0.8.14") == 1
    other = dict(
        run, checks=dict(run["checks"], agent=run["checks"]["agent"].replace("ARP): 10.0.8.14", "ARP): 10.0.8.99"))
    )
    assert restore_status_card(other)["notes"][0]["lines"] == [
        "ARP 10.0.8.99 29 s",
        "Gast-Agent 10.0.8.14 52 s (Abfrage 8)",
    ]
    failed = restore_status_card(dict(run, result="failed"))
    assert failed["word"] == "fehlgeschlagen"


def test_no_colour_of_the_stylesheet_is_defined_as_itself():
    """`--x: var(--x)` leaves the colour empty: text set in it falls back to black (v4.69.0, the tooltip's muted text)."""
    import re
    from pathlib import Path

    css = (Path(__file__).resolve().parent.parent / "static" / "style.css").read_text()
    own = re.findall(r"(--[\w-]+):\s*var\(\1\)\s*;", css)
    assert own == []
