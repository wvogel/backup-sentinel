"""The restored VM's address, heard by the helper in the VM's ARP packets — no guest agent needed."""

import socket

from app.services import restore_helper_agent as agent


def _arp(sender_mac: str, sender_ip: str, target_ip: str, oper: int = 1) -> bytes:
    mac = bytes.fromhex(sender_mac.replace(":", ""))
    return (
        b"\xff" * 6
        + mac
        + b"\x08\x06"  # ethernet: broadcast, from the sender, ARP
        + b"\x00\x01\x08\x00\x06\x04"
        + oper.to_bytes(2, "big")
        + mac
        + socket.inet_aton(sender_ip)
        + b"\x00" * 6
        + socket.inet_aton(target_ip)
    )


def test_an_arp_packet_names_its_senders_address():
    assert agent.arp_claim(_arp("bc:24:11:aa:bb:cc", "10.0.5.37", "10.0.5.1")) == ("bc:24:11:aa:bb:cc", "10.0.5.37")
    # an ARP probe (sender 0.0.0.0) names the address the card is about to take
    assert agent.arp_claim(_arp("bc:24:11:aa:bb:cc", "0.0.0.0", "10.0.5.37")) == ("bc:24:11:aa:bb:cc", "10.0.5.37")
    # link-local says nothing, nor does anything that is not IPv4 ARP over ethernet
    assert agent.arp_claim(_arp("bc:24:11:aa:bb:cc", "169.254.3.4", "169.254.3.4")) is None
    assert agent.arp_claim(_arp("bc:24:11:aa:bb:cc", "0.0.0.0", "0.0.0.0")) is None
    assert agent.arp_claim(b"\x00" * 60) is None
    assert agent.arp_claim(_arp("bc:24:11:aa:bb:cc", "10.0.5.37", "10.0.5.1")[:30]) is None


def test_the_helper_answers_with_what_it_heard_for_the_asked_cards_most_recent_first():
    agent._seen.clear()
    agent.note_claim("BC:24:11:AA:BB:CC", "100.64.0.200", 10.0)
    agent.note_claim("bc:24:11:aa:bb:cc", "10.0.5.37", 20.0)
    agent.note_claim("bc:24:11:00:00:01", "10.0.5.99", 30.0)  # another card: not asked for
    assert agent.seen_addresses(["bc:24:11:AA:BB:CC", "de:ad:be:ef:00:00"]) == {
        "bc:24:11:aa:bb:cc": ["10.0.5.37", "100.64.0.200"]
    }
    agent._seen.clear()


def test_the_server_asks_the_helper_for_the_vms_own_cards():
    from app.services.restore_server import RestoreServer

    asked = {}

    class Pve:
        def get(self, path, **kw):
            assert path.endswith("/qemu/9000/config")
            return {
                "net0": "virtio=BC:24:11:AA:BB:CC,bridge=vmbr9,tag=3001",
                "net1": "virtio=BC:24:11:00:00:02,bridge=vmbr9",
            }

    srv = RestoreServer.__new__(RestoreServer)
    srv.pve = Pve()
    srv.node = lambda: "r1"

    def post(mgmt_ip, path, body, timeout=15.0):
        asked.update(mgmt_ip=mgmt_ip, path=path, body=body)
        return {"bc:24:11:aa:bb:cc": ["10.0.5.37", "169.254.1.1", "not an ip"]}

    srv._agent_post = post
    assert srv.wire_nics(9000, "172.16.0.11") == [("10.0.5.37", 30)]
    assert asked == {
        "mgmt_ip": "172.16.0.11",
        "path": "/seen",
        "body": {"macs": ["bc:24:11:00:00:02", "bc:24:11:aa:bb:cc"]},
    }
    assert "10.0.5.37" in srv.wire_said

    # an older helper without the listener: nothing heard, nothing breaks
    def refused(*a, **k):
        raise RuntimeError("restore helper agent /seen returned HTTP 404")

    srv._agent_post = refused
    assert srv.wire_nics(9000, "172.16.0.11") == []
    assert srv.wire_said.startswith("not readable")


def test_within_a_slash_30_the_helpers_own_address_is_a_neighbour_inside_any_real_subnet():
    import ipaddress

    for ip in ("10.0.5.37", "10.0.5.0", "10.0.5.255", "192.168.1.130"):
        net = ipaddress.ip_network(f"{ip}/30", strict=False)
        host = next(h for h in net.hosts() if h != ipaddress.ip_address(ip))
        assert host != ipaddress.ip_address(ip) and abs(int(host) - int(ipaddress.ip_address(ip))) <= 2


def test_a_container_is_listened_for_like_a_vm_and_its_ports_carry_every_vlan():
    from app.services.restore_server import RestoreServer

    asked = []

    class Pve:
        def get(self, path, **kwargs):
            asked.append(path)
            return {"net0": "name=eth0,bridge=vmbr9,hwaddr=BC:24:11:AA:BB:CC,ip=10.0.5.37/24,tag=901", "net2": "name=x"}

    ran: list[str] = []

    class Ssh:
        def run(self, cmd):
            ran.append(cmd)
            return "VLANS_OPEN"

    srv = RestoreServer.__new__(RestoreServer)
    srv.pve, srv.ssh = Pve(), Ssh()
    srv.node = lambda: "r1"
    srv._agent_post = lambda mgmt_ip, path, body, timeout=15.0: {
        "bc:24:11:aa:bb:cc": ["10.0.5.37"],
        "vlans": {"10.0.5.37": 100},
    }
    assert srv.wire_nics(9000, "172.16.0.11", "lxc") == [("10.0.5.37", 30)]
    assert asked == ["/nodes/r1/lxc/9000/config"]  # the container's config, not a VM's
    assert srv.wire_vlans == {"10.0.5.37": 100}
    # a container's network line takes no VLAN ranges, so the bridge is told for each of its running ports
    assert srv.open_lxc_vlans(9000, 901) == ""
    assert [c.split(" && ")[0] for c in ran] == [
        "(bridge vlan add dev veth9000i0 vid 2-900",
        "(bridge vlan add dev veth9000i2 vid 2-900",
    ]


def test_the_arp_question_on_the_sandbox_leg_comes_from_the_probes_own_source(monkeypatch):
    """arp_announce 2 took the leg's first address for a guest reached over a /32: a guest without a default
    route (a container, its gateway removed) never answered that stranger."""
    ran = []
    monkeypatch.setattr(agent.subprocess, "run", lambda cmd, **kw: ran.append(cmd[-1]))
    agent._harden_sandbox()
    assert f"net.ipv4.conf.{agent.SBX_IFACE}.arp_announce=0" in ran
    assert "net.ipv4.conf.all.arp_announce=0" in ran  # the kernel takes the larger of "all" and the interface
    assert "net.ipv4.conf.mgmt.arp_announce=2" in ran


def test_the_fallback_network_leaves_the_leg_once_the_guest_is_known_elsewhere(monkeypatch):
    legs = ["100.64.0.254/24", "10.0.5.1/32"]
    assert agent.unused_legs(legs, ["10.0.5.37"]) == ["100.64.0.254/24"]  # the guest kept its own address
    assert agent.unused_legs(legs, ["100.64.0.200"]) == []  # it took our DHCP address: that network stays
    assert agent.unused_legs(legs, ["10.0.5.37", "100.64.0.200"]) == []
    assert agent.unused_legs(legs, []) == []  # nothing known yet: nothing leaves
    assert agent.unused_legs(["10.0.5.1/24", "100.64.0.254/24"], ["10.0.5.37"]) == ["100.64.0.254/24"]

    ran, stopped = [], []

    class Out:
        stdout = "2: sbx    inet 100.64.0.254/24 scope global sbx\n2: sbx    inet 10.0.5.1/32 scope global sbx\n"

    monkeypatch.setattr(agent.subprocess, "run", lambda cmd, **kw: ran.append(cmd) or Out())
    monkeypatch.setattr(agent, "_stop_dnsmasq", lambda: stopped.append(1))
    monkeypatch.setattr(agent, "_dhcp_ip", "100.64.0.200")
    agent._drop_unused_legs(["10.0.5.37"])
    assert ["ip", "addr", "del", "100.64.0.254/24", "dev", "sbx"] in ran
    assert stopped == [1] and agent._dhcp_ip == ""  # the DHCP server handing that network out goes with it
