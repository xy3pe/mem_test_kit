"""Loader for externalized zero-CDN HTML report CSS and JS static assets."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

_ASSETS_DIR = Path(__file__).resolve().with_name("assets")


@lru_cache(maxsize=16)
def load_report_asset(name: str) -> str:
    """Read a UTF-8 static asset from ``reporting/assets/`` with path-traversal protection."""
    candidate = (_ASSETS_DIR / name).resolve()
    if not candidate.is_relative_to(_ASSETS_DIR.resolve()) or not candidate.is_file():
        raise FileNotFoundError(f"Unknown report asset: {name!r}")
    return candidate.read_text(encoding="utf-8").rstrip("\n")


def daily_question_layout_html() -> str:
    """Return the inline ``<style>`` + ``<script>`` block for wide-screen question layout."""
    css = load_report_asset("daily_question_layout.css")
    script = load_report_asset("daily_question_layout.js")
    return f'<style id="daily-question-layout">\n{css}\n</style>\n<script>\n{script}\n</script>'


def theme_init_script() -> str:
    """Return the synchronous head script preventing dark-mode FOUC."""
    return f"<script>{load_report_asset('theme_init.js')}</script>"


def theme_toggle_script() -> str:
    """Return the theme toggle handler wired to ``#theme-toggle``."""
    return f"<script>{load_report_asset('theme_toggle.js')}</script>"


def report_theme_css() -> str:
    """Return the unified light/dark zero-CDN report stylesheet."""
    return load_report_asset("report_theme.css")
