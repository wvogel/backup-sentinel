"""The helper finds the VLAN a restored guest tags itself: the sandbox ports carry every VLAN, the helper
hears the guest's ARP with its tag and talks to it over an interface of its own in that VLAN."""

import struct

from app.i18n import tl
from app.services import restore_helper_agent as agent
from app.services.restore_notes import localize
from app.services.restore_server import RestoreServer, all_vlans_but, helper_legs
from tests.test_restore_server import FakePve, FakeSsh

GUEST = bytes.fromhex("0a0b0c0d0e0f")
ARP = b"\xff" * 6 + GUEST + b"\x08\x06\x00\x01\x08\x00\x06\x04\x00\x01" + GUEST + bytes([198, 51, 100, 49]) + bytes(10)


def test_every_vlan_but_the_ports_own():
    assert all_vlans_but(901) == "2-900;902-4094"
    assert all_vlans_but(2) == "3-4094" and all_vlans_but(3) == "2;4-4094"
    assert all_vlans_but(4094) == "2-4093" and all_vlans_but(4093) == "2-4092;4094"


def test_the_tag_is_read_from_the_frame_or_from_what_the_kernel_took_off():
    tagged = ARP[:12] + b"\x81\x00" + (0x6000 | 2001).to_bytes(2, "big") + ARP[12:]
    assert agent.split_tag(tagged) == (2001, ARP)  # priority bits are not part of the VLAN
    assert agent.split_tag(ARP) == (None, ARP)
    assert agent.split_tag(ARP, 2001) == (2001, ARP)
    aux = struct.pack("IIIHHHH", 0x10, 60, 60, 0, 0, 2001, 0x8100)
    assert agent.aux_vlan([(263, 8, aux)]) == 2001
    assert agent.aux_vlan([(263, 8, struct.pack("IIIHHHH", 0, 60, 60, 0, 0, 0, 0))]) is None
    assert agent.aux_vlan([]) is None


def test_an_address_heard_with_a_tag_is_reached_over_its_vlan(monkeypatch):
    ran = []
    monkeypatch.setattr(agent.subprocess, "run", lambda cmd, **kw: ran.append(cmd) or type("R", (), {"stdout": ""})())
    monkeypatch.setattr(agent, "_seen", {})
    monkeypatch.setattr(agent, "_vlan_of", {})
    monkeypatch.setattr(agent, "_vlan_legs", {2001: "sbx.2001"})  # the interface is there already
    agent.note_claim("0a:0b:0c:0d:0e:0f", "198.51.100.49", 1.0, 2001)
    agent.note_claim("0a:0b:0c:0d:0e:0f", "10.9.0.5", 1.0)
    assert agent.heard_vlans() == {"198.51.100.49": 2001}
    assert agent.leg_for("198.51.100.49") == "sbx.2001" and agent.leg_for("10.9.0.5") == "sbx"
    agent._ensure_reachable("198.51.100.49", 30)
    assert ["ip", "route", "replace", "198.51.100.49/32", "dev", "sbx.2001", "src", "198.51.100.50"] in ran
    agent.note_claim("0a:0b:0c:0d:0e:0f", "198.51.100.49", 2.0)  # heard untagged later: no VLAN any more
    assert agent.leg_for("198.51.100.49") == "sbx"


def test_a_vlan_that_cannot_get_an_interface_falls_back_to_the_leg(monkeypatch):
    monkeypatch.setattr(agent.subprocess, "run", lambda cmd, **kw: type("R", (), {"stdout": ""})())
    monkeypatch.setattr(agent, "_vlan_legs", {})
    assert agent.vlan_leg(2001) == "sbx"  # nothing made it (no such interface on this machine)


CFG = {"ssh_host": "10.0.0.9", "api_url": "https://10.0.0.9:8006", "sandbox_bridge": "vmbr9"}
VM = {
    "/nodes": [{"node": "r1", "status": "online"}],
    "/nodes/r1/qemu/9000/config": {"net0": "virtio=AA:BB:CC:DD:EE:01"},
}


def test_without_an_entered_vlan_the_guests_port_carries_every_vlan():
    srv = RestoreServer(CFG, FakePve(VM), FakeSsh())
    srv.rewrite_nics(9000, 901)
    assert srv.pve.posts[0][1]["net0"].endswith("tag=901,trunks=2-900;902-4094")
    srv = RestoreServer(CFG, FakePve(VM), FakeSsh())
    srv.rewrite_nics(9000, 901, guest_vlan=20)  # an entered VLAN goes the way it always did
    assert srv.pve.posts[0][1]["net0"].endswith("tag=901,trunks=20")


def test_a_host_that_refuses_the_trunk_gets_the_port_without_it():
    class Refusing(FakePve):
        def post(self, path, data):
            if "trunks=" in str(data.get("net0", "")):
                raise RuntimeError("400 Parameter verification failed: net0")
            return super().post(path, data)

    srv = RestoreServer(CFG, Refusing(VM), FakeSsh())
    srv.rewrite_nics(9000, 901)
    assert srv.pve.posts == [
        ("/nodes/r1/qemu/9000/config", {"net0": "virtio=AA:BB:CC:DD:EE:01,bridge=vmbr9,mtu=1500,tag=901"})
    ]


def test_the_running_helpers_port_is_opened_for_every_vlan_on_the_bridge():
    # a container's network line takes no VLAN ranges (PVE refuses them), so the bridge is told directly
    ssh = FakeSsh()
    srv = RestoreServer(CFG, FakePve(VM), ssh)
    ssh.run = lambda cmd: ssh_ran.append(cmd) or "VLANS_OPEN"
    ssh_ran: list[str] = []
    assert srv._open_helper_vlans(9001, 901) == ""
    assert "bridge vlan add dev veth9001i0 vid 2-900 && bridge vlan add dev veth9001i0 vid 902-4094" in ssh_ran[0]
    ssh.run = lambda cmd: "RTNETLINK answers: Operation not supported"
    assert "Operation not supported" in srv._open_helper_vlans(9001, 901)
    assert "trunks" not in helper_legs("vmbr9", 901, "vmbr0", "10.20.0.10", 24, None, "", "10.0.5.1", 26)["net0"]


def test_the_note_names_the_vlan_in_the_readers_language():
    note = "address heard on the sandbox network (ARP): 198.51.100.49 (VLAN 2001) 23 s after the start"
    said = localize(note, lambda k, **kw: tl("de", k, **kw))
    assert "198.51.100.49 (VLAN 2001)" in said and "sandbox" not in said
