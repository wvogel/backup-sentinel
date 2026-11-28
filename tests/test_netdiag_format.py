from app.services.netdiag_format import format_helper_netdiag, format_netdiag


def test_vlans_compressed_and_filtered_to_bridge_ports():
    out = format_netdiag(
        [
            ("bridge", "vmbr9 UP"),
            ("bridge ports", "tap9000i0\nveth9001i0"),
            (
                "bridge vlans",
                "port vlan-id\nnic2 1 PVID Egress Untagged\n 2-39\ntap9000i0 900 PVID Egress Untagged\nveth9001i0 900\n 901\n 902",
            ),
        ]
    )
    assert "tap9000i0: 900 (PVID, untagged)" in out
    assert "veth9001i0: 900–902" in out
    assert "nic2" not in out


def test_arp_incomplete_explains_l2_problem():
    out = format_netdiag([("neigh 10.0.0.5", "10.0.0.5 dev sbx INCOMPLETE")])
    assert "INCOMPLETE — no MAC" in out


def test_helper_netdiag_renders_readable_lines():
    addr = (
        "1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever preferred_lft forever\n"
        "2: sbx    inet 100.64.0.254/24 scope global sbx\\       valid_lft forever\n"
        "3: mgmt    inet 10.60.44.110/24 scope global mgmt\\       valid_lft forever"
    )
    route = (
        "default via 10.60.44.254 dev mgmt metric 1 onlink\n"
        "100.64.0.0/24 dev sbx proto kernel scope link src 100.64.0.254\n"
        "10.60.44.0/24 dev mgmt proto kernel scope link src 10.60.44.110"
    )
    out = format_helper_netdiag(
        [("addr", addr), ("route", route), ("gw-ping", "ERR ssh command failed: PING 10.60.44.254 ...")]
    )
    # One address summary line, each route on its own line, gateway verdict — no blob.
    assert "addresses" in out and "mgmt 10.60.44.110/24" in out and "sbx 100.64.0.254/24" in out
    assert "default via 10.60.44.254 dev mgmt" in out
    assert "10.60.44.0/24 dev mgmt" in out
    assert "gateway" in out and "no answer" in out
    assert "||" not in out and "helper netdiag [" not in out


def test_helper_netdiag_gateway_answers():
    out = format_helper_netdiag([("gw-ping", "PING x\n64 bytes from 10.60.44.254: icmp_seq=1 ttl=64 time=0.21 ms")])
    assert "gateway" in out and "answers (0.21 ms)" in out
