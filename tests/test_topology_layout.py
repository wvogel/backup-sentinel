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
