"""A check that answered in one probe round stays answered: the rounds are judged together."""

from app.services import restore_probe


def test_two_services_that_never_answer_in_the_same_round_still_pass():
    seen: dict = {}
    first = {"10.0.0.5": {"icmp": True, "arp": True, "ports": {"80": True, "10000": False}}, "note": "x"}
    merged = restore_probe.merge_rounds(seen, first)
    assert merged == {"10.0.0.5": {"icmp": True, "arp": True, "ports": {"80": True, "10000": False}}}
    kw = {"require_icmp": True, "tcp_ports": [80, 10000], "had_ip": True}
    assert restore_probe.classify_multi(merged, ["10.0.0.5"], **kw) == "limited"
    # the next round: port 10000 answers, port 80 and ICMP miss
    second = {"10.0.0.5": {"icmp": False, "arp": None, "ports": {"80": False, "10000": True}}}
    merged = restore_probe.merge_rounds(seen, second)
    assert merged["10.0.0.5"] == {"icmp": True, "arp": True, "ports": {"80": True, "10000": True}}
    assert restore_probe.classify_multi(merged, ["10.0.0.5"], **kw) == "passed"


def test_a_check_that_never_answered_stays_open_and_unprobed_stays_unprobed():
    seen: dict = {}
    for _ in range(3):
        merged = restore_probe.merge_rounds(seen, {"10.0.0.5": {"icmp": False, "arp": None, "ports": {"80": False}}})
    assert merged == {"10.0.0.5": {"icmp": False, "arp": None, "ports": {"80": False}}}
    assert restore_probe.merge_rounds({}, {"note": "probe pass failed"}) == {}
