"""The guest table's auto-sizer must keep the 30-day trend: optional columns
give way first, and they do it in steps: wrap the others, shrink to an icon,
hide, and only then show fewer days. The pieces live in three files and only
work together."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class OptionalColumns(unittest.TestCase):
    def test_backup_offsite_column_is_optional_in_head_and_rows(self):
        template = (ROOT / "templates" / "cluster.html").read_text()
        self.assertIn('class="sortable col-conductor col-optional"', template)
        self.assertIn('class="conductor-cell col-optional', template)

    def test_head_and_cells_carry_both_forms_of_the_column(self):
        template = (ROOT / "templates" / "cluster.html").read_text()
        for needle in ("conductor-th-full", "conductor-th-mini", "conductor-full", "conductor-mini"):
            self.assertIn(f'class="{needle}', template)
        # The compact form says the whole plan in its tooltip and keeps the warning marker.
        self.assertIn('data-tooltip="{{ plan_tip }}"><svg class="conductor-icon"', template)
        # No backup, an offsite copy and the plain plan look different at a glance.
        self.assertIn("{%- if not plan.backup %}<circle", template)
        self.assertIn("{%- elif plan.offsite %}", template)
        self.assertIn("{{ warn }}</span>", template)

    def test_autosizer_compacts_then_hides_optional_columns_then_shortens_the_trend(self):
        script = (ROOT / "static" / "js" / "tables.js").read_text()
        body = script[script.index("function autosizeTable") : script.index("let autosizeFrame")]
        wrap = body.index("if (wrapUntilFits())")
        compact = body.index("classList.add(OPTIONAL_COMPACT)")
        hidden = body.index("classList.add(OPTIONAL_HIDDEN)")
        days = body.index("setSparkDays(table, Math.max")
        self.assertLess(wrap, compact)
        self.assertLess(compact, hidden)
        self.assertLess(hidden, days)
        # Each step starts over with unwrapped columns and is re-checked.
        self.assertIn("table.classList.remove(OPTIONAL_COMPACT, OPTIONAL_HIDDEN);", body)
        self.assertEqual(body.count("setColumnWrap(table, () => false);\n    if (fits() || wrapUntilFits())"), 2)
        self.assertIn('const OPTIONAL_COMPACT = "optional-compact";', script)
        self.assertIn('const OPTIONAL_HIDDEN = "optional-hidden";', script)

    def test_css_swaps_and_hides_them_only_above_the_phone_layout(self):
        css = (ROOT / "static" / "style.css").read_text()
        media = css[css.index("@media (min-width: 641px) {\n  .optional-compact .conductor-full") :]
        media = media[: media.index("\n}\n") + 3]
        self.assertIn(".optional-compact .conductor-mini", media)
        self.assertIn("width: 52px", media)
        self.assertIn(".optional-hidden .col-optional", media)
        self.assertIn("display: none", media[media.index(".optional-hidden .col-optional") :])
        # Both forms are off by default: the phone layout shows the full content only.
        self.assertIn(".conductor-mini,\n.conductor-th-mini { display: none; }", css)


if __name__ == "__main__":
    unittest.main()
