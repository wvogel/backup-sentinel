"""What a node is built of and gives out, what a guest is given: parsing and the two tooltips."""

import unittest

from app.i18n import set_language, t
from app.services import hardware

GIB = 1024**3


def _guest(node: str, vcpus: int, gib: int, on: bool = True, **more) -> dict:
    return {"node_name": node, "vcpus": vcpus, "memory_bytes": gib * GIB, "powered_on": on, **more}


class CpuNameTests(unittest.TestCase):
    def test_the_filler_is_dropped(self) -> None:
        self.assertEqual(hardware.cpu_name("Intel(R) Xeon(R) Gold 6338 CPU @ 2.00GHz"), "Intel Xeon Gold 6338")
        self.assertEqual(hardware.cpu_name("AMD EPYC 9354 32-Core Processor"), "AMD EPYC 9354")
        self.assertEqual(hardware.cpu_name("Intel(R) Xeon(R) CPU E5-2680 v4 @ 2.40GHz"), "Intel Xeon E5-2680 v4")
        self.assertEqual(hardware.cpu_name("13th Gen Intel(R) Core(TM) i7-13700K"), "Intel Core i7-13700K")
        self.assertEqual(hardware.cpu_name(None), "")

    def test_the_base_clock_only_where_the_name_carries_it(self) -> None:
        self.assertEqual(hardware.cpu_clock("Intel(R) Xeon(R) Gold 5220R CPU @ 2.20GHz", "en"), "2.2 GHz")
        self.assertEqual(hardware.cpu_clock("Intel(R) Xeon(R) Gold 5220R CPU @ 2.20GHz", "de"), "2,2 GHz")
        self.assertEqual(hardware.cpu_clock("Intel(R) Xeon(R) Gold 6338 CPU @ 2.00GHz", "en"), "2 GHz")
        self.assertEqual(hardware.cpu_clock("Intel(R) Pentium(R) CPU @ 800MHz", "en"), "0.8 GHz")
        self.assertIsNone(hardware.cpu_clock("AMD EPYC 9354 32-Core Processor"))
        self.assertIsNone(hardware.cpu_clock(None))

    def test_a_generation_only_where_the_name_says_it(self) -> None:
        self.assertEqual(hardware.cpu_generation("AMD EPYC 9354 32-Core Processor"), "Zen 4")
        self.assertEqual(hardware.cpu_generation("AMD EPYC 7543P 32-Core Processor"), "Zen 3")
        self.assertEqual(hardware.cpu_generation("AMD EPYC 8324P 32-Core Processor"), "Zen 4c")
        self.assertEqual(hardware.cpu_generation("Intel(R) Xeon(R) Gold 6338 CPU @ 2.00GHz"), 3)
        self.assertEqual(hardware.cpu_generation("13th Gen Intel(R) Core(TM) i7-13700K"), 13)
        for unknown in (
            "Intel(R) Xeon(R) CPU E5-2680 v4 @ 2.40GHz",
            "Intel(R) Xeon(R) 6980P",
            "AMD Ryzen 9 5950X 16-Core Processor",
            "Intel(R) Xeon(R) Gold 6938",
            "",
        ):
            self.assertIsNone(hardware.cpu_generation(unknown), unknown)


class ParseTests(unittest.TestCase):
    def test_a_node_from_its_status_and_its_resource_row(self) -> None:
        status = {
            "cpuinfo": {"model": "AMD EPYC 9354 32-Core Processor", "sockets": 2, "cores": 64, "cpus": 128},
            "memory": {"total": 1024 * GIB},
        }
        self.assertEqual(
            hardware.node_hardware({"maxcpu": 128, "maxmem": 1}, status),
            {
                "model": "AMD EPYC 9354 32-Core Processor",
                "sockets": 2,
                "cores": 64,
                "threads": 128,
                "memory_bytes": 1024 * GIB,
            },
        )
        # the status not readable: what the row says; an offline node's row says nothing
        self.assertEqual(
            hardware.node_hardware({"maxcpu": 56, "maxmem": 8 * GIB}, None), {"threads": 56, "memory_bytes": 8 * GIB}
        )
        self.assertEqual(hardware.node_hardware({}, None), {})

    def test_a_vm_from_its_config(self) -> None:
        config = {
            "sockets": 2,
            "cores": 8,
            "cpu": "host,flags=+aes",
            "affinity": "0-7,16-23",
            "numa": 1,
            "numa0": "cpus=0-7,hostnodes=0,memory=32768,policy=bind",
            "numa1": "cpus=8-15,hostnodes=1,memory=32768,policy=bind",
            "hugepages": "1024",
            "balloon": 32768,
            "memory": "65536",
        }
        self.assertEqual(
            hardware.guest_hardware("qemu", config),
            {
                "sockets": 2,
                "cores": 8,
                "cpu": "host",
                "affinity": "0-7,16-23",
                "numa": True,
                "numa_nodes": 2,
                "numa_policy": "bind",
                "hugepages": "1024",
                "balloon_mib": 32768,
            },
        )
        self.assertEqual(hardware.guest_hardware("qemu", {"balloon": 0}), {"sockets": 1, "cores": 1})

    def test_a_container_from_its_config(self) -> None:
        self.assertEqual(
            hardware.guest_hardware("lxc", {"cores": 2, "swap": 512, "cpulimit": "1.5"}),
            {"cores": 2, "cpulimit": "1.5", "swap_mib": 512},
        )
        self.assertEqual(hardware.guest_hardware("lxc", {"cpulimit": 0, "swap": 0}), {})

    def test_a_container_without_a_core_limit_is_given_no_vcpus(self) -> None:
        self.assertEqual(hardware.guest_vcpus("qemu", 16, {"cores": 8}), 16)
        self.assertEqual(hardware.guest_vcpus("lxc", 128, {"cores": 2}), 2)
        self.assertEqual(hardware.guest_vcpus("lxc", 128, {}), 0)
        self.assertEqual(hardware.guest_vcpus("lxc", 128, None), 128)  # the config not read: PVE's figure


class NodeTooltipTests(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")
        self.addCleanup(set_language, "de")
        self.node = {
            "name": "pve1",
            "status": "online",
            "hw": {
                "model": "AMD EPYC 9354 32-Core Processor",
                "sockets": 2,
                "cores": 64,
                "threads": 128,
                "memory_bytes": 1024 * GIB,
            },
        }

    def tip(self, rows: list[dict], **node) -> list[str]:
        return hardware.node_tooltip(self.node | node, rows, t).split("\n")

    def test_what_runs_counts_and_what_does_not_stands_dimmed_beside_it(self) -> None:
        rows = [
            _guest("pve1", 80, 600),
            _guest("pve1", 8, 100),
            _guest("pve1", 12, 64, on=False),
            _guest("pve1", 99, 999, is_template=True),
            _guest("pve1", 99, 999, missing_since="2026-01-01"),
            _guest("pve2", 99, 999),
        ]
        self.assertEqual(
            self.tip(rows),
            [
                "CPU: AMD EPYC 9354 · Zen 4",
                "Cores: 2 × 32 · 128 threads",
                "RAM: 1 TiB",
                "§ Allocated · 2 on · 1 off",
                "vCPU: ⟦68+9 ok⟧ 88 of 128 · 68 % · ⟦dim⟧+12",
                "RAM: ⟦68+6 ok⟧ 700 GiB of 1 TiB · 68 % · ⟦dim⟧+64 GiB",
            ],
        )

    def test_ram_turns_yellow_at_80_and_red_at_90_percent(self) -> None:
        for gib, state in ((819, "79 ok"), (820, "80 warn"), (921, "89 warn"), (922, "90 bad")):
            self.assertIn(f"RAM: ⟦{state}⟧", self.tip([_guest("pve1", 1, gib)])[-1])

    def test_vcpus_turn_yellow_at_150_and_red_at_200_percent_and_the_bar_ends_at_the_whole(self) -> None:
        for vcpus, shown in ((191, "⟦100 ok⟧ 191 of 128 · 149 %"), (192, "⟦100 warn⟧"), (256, "⟦100 bad⟧")):
            self.assertIn(shown, self.tip([_guest("pve1", vcpus, 1)])[-2])
        # what does not run never reaches past the bar's end
        line = self.tip([_guest("pve1", 96, 1), _guest("pve1", 96, 1, on=False)])[-2]
        self.assertIn("⟦75+25 ok⟧ 96 of 128 · 75 % · ⟦dim⟧+96", line)

    def test_no_section_without_guests_and_nothing_before_the_first_read(self) -> None:
        self.assertEqual(len(self.tip([])), 3)
        self.assertEqual(hardware.node_tooltip({"name": "pve1", "status": "online", "hw": None}, [], t), "")

    def test_an_offline_node_says_so_above_what_was_known(self) -> None:
        self.assertEqual(self.tip([], status="offline")[:2], ["Status: offline", "CPU: AMD EPYC 9354 · Zen 4"])

    def test_an_intel_generation_is_a_number(self) -> None:
        hw = self.node["hw"] | {"model": "Intel(R) Xeon(R) Gold 6338 CPU @ 2.00GHz"}
        self.assertEqual(self.tip([], hw=hw)[0], "CPU: Intel Xeon Gold 6338 · gen 3 · 2 GHz")


class GuestTooltipTests(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")
        self.addCleanup(set_language, "de")

    def test_a_pinned_vm(self) -> None:
        row = {
            "guest_type": "qemu",
            "vcpus": 16,
            "memory_bytes": 64 * GIB,
            "hw": {
                "sockets": 2,
                "cores": 8,
                "cpu": "host",
                "affinity": "0-7,16-23",
                "numa": True,
                "numa_nodes": 2,
                "numa_policy": "bind",
                "hugepages": "1024",
                "balloon_mib": 32768,
            },
        }
        self.assertEqual(
            hardware.guest_tooltip(row, t).split("\n"),
            [
                "CPU: 2 × 8 · 16 vCPU · host",
                "RAM: 64 GiB · ballooning from 32 GiB",
                "§ Pinning",
                "Cores: 0-7, 16-23",
                "NUMA: 2 nodes · bind",
                "Hugepages: 1 GiB",
            ],
        )

    def test_a_plain_vm_and_one_whose_config_was_not_read(self) -> None:
        row = {"guest_type": "qemu", "vcpus": 4, "memory_bytes": 8 * GIB, "hw": {"sockets": 1, "cores": 4}}
        self.assertEqual(hardware.guest_tooltip(row, t), "CPU: 1 × 4 · 4 vCPU\nRAM: 8 GiB")
        self.assertEqual(hardware.guest_tooltip(row | {"hw": None}, t), "CPU: 4 vCPU\nRAM: 8 GiB")
        self.assertEqual(hardware.guest_tooltip({"guest_type": "qemu"}, t), "")

    def test_a_container(self) -> None:
        row = {"guest_type": "lxc", "vcpus": 2, "memory_bytes": 2 * GIB, "hw": {"cores": 2, "swap_mib": 512}}
        self.assertEqual(hardware.guest_tooltip(row, t), "CPU: 2 cores\nRAM: 2 GiB · swap 512 MiB")
        row = {"guest_type": "lxc", "vcpus": 0, "memory_bytes": GIB, "hw": {"cpulimit": "1.5"}}
        self.assertEqual(hardware.guest_tooltip(row, t), "CPU: unlimited · limit 1.5\nRAM: 1 GiB")


if __name__ == "__main__":
    unittest.main()
