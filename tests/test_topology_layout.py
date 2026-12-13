"""The PBS boxes of the diagram: gear right after the PBS name, the maintenance light always last
(right-aligned) in the header, and the chips of a datastore on their own line below its name."""

import os
import re
import unittest
from pathlib import Path

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_page_fixture import ADMIN, ClusterPageCase

from app import db

ROOT = Path(__file__).resolve().parents[1]


def setUpModule() -> None:
    db.init_db()


class TopologyBoxes(unittest.TestCase):
    def test_header_order_is_icon_name_gear_then_the_light(self):
        template = (ROOT / "templates" / "_topology.html").read_text()
        header = template[
            template.index('<div class="topo-server-name">') : template.index('<div class="topo-stores">')
        ]
        order = [
            header.index(x)
            for x in ("pbs_icon", "{{ group.server }}", "topo-gear", "topo-unregistered", "light_badge(")
        ]
        self.assertEqual(order, sorted(order))
        self.assertTrue(header.rstrip().endswith("</div>"))
        self.assertTrue(header.rstrip()[:-6].rstrip().endswith("{% endif %}"))  # the badge is the last element

    def test_the_tooltip_of_a_datastore_says_its_last_and_next_gc(self):
        import html
        import re
        from datetime import UTC, datetime

        from app.i18n import set_language
        from app.web.common import templates

        set_language("de")
        last = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
        later = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
        cases = [
            {"last": last, "running": False, "next": later, "due": False, "hold": None},
            {"last": last, "running": False, "next": None, "due": True, "hold": None},
            {"last": last, "running": False, "next": None, "due": True, "hold": later},  # held: not "once idle"
            {"last": last, "running": True, "next": None, "due": False, "hold": None},
            {"last": None, "running": False, "next": None, "due": False, "hold": None},
            None,  # before the first tick: nothing about the GC
        ]
        stores = [
            {"id": f"s{i}", "store": f"store-{i}", "pct": 40, "used_bytes": 4 * 2**40, "total_bytes": 10 * 2**40}
            for i in range(len(cases))
        ]
        out = templates.env.get_template("_topology.html").render(
            topology={"columns": [[{"server": "pbs-a", "conn_id": None, "stores": stores}]], "edges": [], "lines": []},
            cluster={"id": 1, "slug": "c", "name": "c"},
            conductor={
                "datastores": {f"s{i}": {"gc_times": c, "row": {"mode": "active"}} for i, c in enumerate(cases)}
            },
            pbs_activity=lambda *a, **k: {},
            storages_by_vmid={},
        )
        tips = [html.unescape(m).split("\n")[1:] for m in re.findall(r'data-tooltip-base="([^"]*)"', out)]
        self.assertEqual([len(tip) for tip in tips], [2, 2, 2, 1, 1, 0])
        self.assertTrue(tips[0][0].startswith("Letzter GC: 06.12.2026"))
        self.assertTrue(tips[0][1].startswith("Nächster GC: frühestens 13.12.2026"))
        self.assertEqual(tips[1][1], "Nächster GC: fällig, sobald der Datastore frei ist")
        self.assertTrue(tips[2][1].startswith("Nächster GC: nach dem unterbrochenen Pull, spätestens 13.12.2026"))
        self.assertEqual(tips[3], ["GC läuft"])
        self.assertEqual(tips[4], ["Letzter GC: unbekannt"])

    def test_the_light_pushes_itself_to_the_right_edge(self):
        css = (ROOT / "static" / "style.css").read_text()
        rule = re.search(r"button\.topo-light \{[^}]*\}", css).group(0)
        self.assertIn("margin-left: auto", rule)
        phone = css[css.index("@media (max-width: 640px) {\n  .topo-store { flex-wrap: wrap; }") :]
        self.assertIn(".topo-server-name { flex-wrap: wrap; }", phone[: phone.index("\n}\n")])


class TopologyRendered(ClusterPageCase):
    def test_the_chips_are_a_block_of_their_own_between_the_name_line_and_the_sync_lines(self):
        html = self.page(ADMIN)
        block = html[html.index('<div class="topo-store-text">') :]
        name = block.index('<div class="topo-store-name">')
        chips = block.index('<div class="topo-store-chips">')
        self.assertLess(name, chips)
        self.assertNotIn("topo-tag", block[name:chips])  # no chip on the name line
        self.assertIn("PVE", block[chips:])
        sync = block.find('<div class="topo-sync')
        self.assertTrue(sync == -1 or chips < sync)

    def test_the_gear_of_a_datastore_follows_its_name_on_the_name_line(self):
        html = self.page(ADMIN)
        line = re.search(r'<div class="topo-store-name">(.*?)</div>', html, re.S).group(1)
        self.assertRegex(
            line.strip(),
            r'^<span class="topo-name-gear"><span class="topo-name-text">store-[a-c]</span>\s*<button type="button" class="topo-gear"',
        )


if __name__ == "__main__":
    unittest.main()
