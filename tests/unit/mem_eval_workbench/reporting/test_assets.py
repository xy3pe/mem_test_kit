"""Offline unit tests for externalized zero-CDN HTML report static assets."""

from __future__ import annotations

import unittest

from mem_eval_workbench.reporting.assets import (
    daily_question_layout_html,
    load_report_asset,
    report_theme_css,
    theme_init_script,
    theme_toggle_script,
)


class ReportAssetsTests(unittest.TestCase):
    """Verify report CSS/JS assets load cleanly and block path traversal."""

    def test_assets_load_expected_markers(self) -> None:
        layout = daily_question_layout_html()
        self.assertIn('<style id="daily-question-layout">', layout)
        self.assertIn("MutationObserver", layout)
        self.assertIn("<script>", theme_init_script())
        self.assertIn("mem-eval-report-theme", theme_init_script())
        self.assertIn("theme-toggle", theme_toggle_script())
        css = report_theme_css()
        self.assertIn(":root{", css)
        self.assertIn(':root[data-theme="dark"]', css)

    def test_path_traversal_is_rejected(self) -> None:
        with self.assertRaises(FileNotFoundError):
            load_report_asset("../assets.py")
        with self.assertRaises(FileNotFoundError):
            load_report_asset("does-not-exist.css")


if __name__ == "__main__":
    unittest.main()
