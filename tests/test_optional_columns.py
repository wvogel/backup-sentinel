"""The guest table's auto-sizer must keep the 30-day trend: optional columns
give way first. The pieces live in three files and only work together."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class OptionalColumns(unittest.TestCase):
    def test_backup_offsite_column_is_optional_in_head_and_rows(self):
        template = (ROOT / "templates" / "cluster.html").read_text()
        self.assertIn('class="sortable col-conductor col-optional"', template)
        self.assertIn('class="conductor-cell col-optional"', template)

    def test_autosizer_hides_optional_columns_before_shortening_the_trend(self):
        script = (ROOT / "static" / "js" / "tables.js").read_text()
        body = script[script.index("function autosizeTable") : script.index("let autosizeFrame")]
        self.assertLess(body.index("OPTIONAL_HIDDEN);\n    setColumnWrap"), body.index("setSparkDays(table, Math.max"))
        self.assertIn('const OPTIONAL_HIDDEN = "optional-hidden";', script)

    def test_css_hides_them_only_above_the_phone_layout(self):
        css = (ROOT / "static" / "style.css").read_text()
        rule = css[css.index(".optional-hidden .col-optional") - 40 :]
        self.assertIn("@media (min-width: 641px)", rule[:60])
        self.assertIn("display: none", rule[:120])


if __name__ == "__main__":
    unittest.main()
