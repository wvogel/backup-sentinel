"""The guest table's auto-sizer must keep rows one line and the 30-day trend:
the optional column gives way first and in steps: shrink to an icon before
anything wraps, then dense cells, then a stacked date (only then may units
wrap), then hide it, and only then show fewer days. The pieces live in three files and only work together."""

import re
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
        self.assertIn(
            'data-tooltip="{{ plan_tip }}{% if osync %}&#10;{{ osync.tip }}{% endif %}"><svg class="conductor-icon"',
            template,
        )
        # No backup, an offsite copy and the plain plan look different at a glance.
        self.assertIn("{%- if not plan.backup %}<circle", template)
        self.assertIn("{%- elif plan.offsite %}", template)
        self.assertIn("{{ warn }}{% if plan.attention %}", template)  # (then the "braucht Aufmerksamkeit" dot)

    def test_autosizer_ladder_compact_dense_stacked_hide_days(self):
        script = (ROOT / "static" / "js" / "tables.js").read_text()
        body = script[script.index("function autosizeTable") : script.index("let autosizeFrame")]
        natural = body.index("if (fits()) {\n    return; // step 0")
        compact = body.index("classList.add(OPTIONAL_COMPACT)")
        dense = body.index("classList.add(DENSE)")
        stacked = body.index("classList.add(STACKED)")
        wrap = body.index("fits() || wrapUntilFits()")
        hidden = body.index("classList.add(OPTIONAL_HIDDEN)")
        days = body.index("setSparkDays(table, Math.max")
        # natural -> compact -> dense -> stacked date (+ wrapping) -> hide -> fewer days: last.
        order = [natural, compact, dense, stacked, wrap, hidden, days]
        self.assertEqual(order, sorted(order))
        # Each step is checked on its own before the next one is taken.
        self.assertIn("classList.add(OPTIONAL_COMPACT);\n    if (fits()) {\n      return;", body)
        self.assertIn("classList.add(DENSE);\n  if (fits()) {\n    return;", body)
        # Wrapping of units only after the date is stacked; nothing wraps before.
        self.assertNotIn("wrapUntilFits()", body[:stacked])
        # Every run starts clean; the phone layout drops all of the classes.
        self.assertEqual(body.count("OPTIONAL_COMPACT, OPTIONAL_HIDDEN, DENSE, STACKED"), 2)
        self.assertIn('const DENSE = "is-dense";', script)
        self.assertIn('const STACKED = "date-stacked";', script)
        self.assertIn('const OPTIONAL_COMPACT = "optional-compact";', script)
        self.assertIn('const OPTIONAL_HIDDEN = "optional-hidden";', script)

    def test_expanded_row_is_never_set_to_nowrap(self):
        # The opened details of a guest are one cell over all columns: "nowrap" there made a long hint
        # (the hourly cadence) as wide as its text, and the whole table with it.
        script = (ROOT / "static" / "js" / "tables.js").read_text()
        body = script[script.index("function setColumnWrap") : script.index("const SPARK_STEP")]
        skip = body.index('row.classList.contains("vm-detail-row")')
        self.assertLess(skip, body.index('? "" : "nowrap"'))
        self.assertIn('for (const cell of row.cells) cell.style.whiteSpace = "";\n      continue;', body)

    def test_dense_and_stacked_styles_apply_above_the_phone_layout_only(self):
        css = (ROOT / "static" / "style.css").read_text()
        dense = css[css.index("@media (min-width: 641px) {\n  #vm-table.is-dense .sparkline") :]
        dense = dense[: dense.index("\n}\n")]
        for needle in ("gap: 1px", "width: 3px", "padding-right: 7px", "width: 40px"):
            self.assertIn(needle, dense)
        stacked = css[css.index("@media (min-width: 641px) {\n  #vm-table.date-stacked") :]
        stacked = stacked[: stacked.index("\n}\n")]
        self.assertIn(".lb-day", stacked)
        self.assertIn("display: block", stacked)
        template = (ROOT / "templates" / "cluster.html").read_text()
        self.assertIn('<span class="lb-day">', template)
        self.assertIn('<span class="lb-time">', template)

    def test_the_compact_header_is_one_line_and_still_sortable(self):
        css = (ROOT / "static" / "style.css").read_text()
        self.assertIn("#vm-table.optional-compact th.col-optional::after { content: none; }", css)
        self.assertIn('th.col-optional[data-direction="asc"]::after { content: "↑"; }', css)
        self.assertIn("position: absolute", css[css.index("th.col-optional::after { content: none; }") :])
        template = (ROOT / "templates" / "cluster.html").read_text()
        self.assertIn('class="sortable col-conductor col-optional"', template)  # still a sortable header

    def test_the_full_form_never_wraps_inside_a_line_on_the_desktop(self):
        css = (ROOT / "static" / "style.css").read_text()
        rule = css[css.index("@media (min-width: 641px) {\n  .conductor-line") :]
        rule = rule[: rule.index("\n}\n")]
        self.assertIn("white-space: nowrap", rule)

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


class CompactHeaderStaysInItsRow(unittest.TestCase):
    """The guest table's header cells are sticky and, from 1200 px on, have a
    `top`. A compact-column rule that sets another `position` on its header
    turns that `top` into a shift: the header lands on the first row."""

    def test_no_rule_gives_the_optional_header_a_position(self):
        css = (ROOT / "static" / "style.css").read_text()
        for rule in re.findall(r"#vm-table[^{}]*th\.col-optional[^{}]*\{[^{}]*\}", css):
            if "::after" in rule.split("{")[0]:
                continue  # the arrow inside the cell may be positioned
            self.assertNotRegex(rule, r"position\s*:", rule)

    def test_the_plan_cell_itself_is_not_rounded(self):
        css = (ROOT / "static" / "style.css").read_text()
        rule = re.search(r"#vm-table td\.conductor-cell\.is-editable\s*\{[^{}]*\}", css).group(0)
        self.assertNotIn("border-radius", rule)
        self.assertNotIn("box-shadow", rule)


if __name__ == "__main__":
    unittest.main()
