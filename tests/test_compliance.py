"""Static compliance & ToS guardrail tests enforced on every build."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
EXT_DIR = ROOT / "extension"
SCRIPTS_DIR = ROOT / "scripts"

FORBIDDEN_CAPTCHA_TERMS = [
    "2captcha",
    "anticaptcha",
    "capsolver",
    "turnstile",
    "hcaptcha",
    "g-recaptcha",
    "captcha_solver",
    "solve_captcha",
]

LOTTERY_DOMAINS = (
    "broadwaydirect.com",
    "luckyseat.com",
    "telecharge.com",
    "socialtoaster.com",
    "todaytix.com",
    "hamiltonmusical.com",
)


def _iter_source_files() -> list[Path]:
    files: list[Path] = []
    for base in (SRC_DIR, EXT_DIR, SCRIPTS_DIR):
        if base.exists():
            files.extend(
                p
                for p in base.rglob("*")
                if p.is_file() and p.suffix in (".py", ".js", ".gs", ".html")
            )
    return files


def test_no_captcha_bypass_or_solver_references() -> None:
    for path in _iter_source_files():
        low = path.read_text(encoding="utf-8").lower()
        for term in FORBIDDEN_CAPTCHA_TERMS:
            assert term not in low, f"Forbidden anti-bot/CAPTCHA term '{term}' found in {path}"


def test_extension_never_auto_submits_or_clicks_page_controls() -> None:
    for js_file in EXT_DIR.glob("*.js"):
        content = js_file.read_text(encoding="utf-8")
        assert ".submit(" not in content, f"Programmatic .submit() forbidden in {js_file}"
        assert ".click(" not in content, f"Programmatic .click() forbidden in {js_file}"


def test_python_and_scripts_never_post_to_lottery_platforms() -> None:
    post_re = re.compile(r"\.(post|put|patch)\s*\([^)]*?(broadwaydirect|luckyseat|telecharge|socialtoaster|todaytix|hamiltonmusical)", re.I | re.S)
    for path in list(SRC_DIR.rglob("*.py")) + list(SCRIPTS_DIR.glob("*.gs")):
        content = path.read_text(encoding="utf-8")
        assert not post_re.search(content), f"Automated write HTTP call to lottery domain in {path}"
        # Also verify no Playwright/Selenium headless form automation imports
        assert "import playwright" not in content
        assert "from playwright" not in content
        assert "import selenium" not in content
        assert "from selenium" not in content
