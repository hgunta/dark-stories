"""Contract tests for the pixel case-stamp facelift (no JS/browser/network dependencies)."""
from html.parser import HTMLParser
from pathlib import Path
import re
import shutil
import subprocess
import pytest

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "frontend" / "index.html"
CSS = ROOT / "frontend" / "case-stamp.css"


class Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.tags = []
        self.links = []
        self.buttons = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        self.tags.append((tag, attr))
        if "id" in attr:
            self.ids.append(attr["id"])
        if tag == "link":
            self.links.append(attr.get("href"))
        if tag == "button":
            self.buttons.append(attr)


def test_all_expected_game_actions_remain_addressable():
    text = HTML.read_text(encoding="utf-8")
    parser = Tags()
    parser.feed(text)
    assert len(parser.ids) == len(set(parser.ids)), "Duplicate DOM IDs break listeners"
    assert {
        "landing-view", "game-view", "library-section", "case-grid",
        "mystery-select", "start-game", "browse-cases",
        "premise", "chat", "input", "send", "hint", "reveal",
        "voice-dictate", "case-finished", "finished-cases",
        "feedback-form", "feedback-panel", "share", "case-share",
        "rating-stars", "feedback-status", "case-result-share",
    }.issubset(set(parser.ids))
    assert any(link and link.startswith("/static/case-stamp.css") for link in parser.links)


def test_no_per_case_images_and_approved_fonts_and_magnifier():
    html = HTML.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")
    parser = Tags()
    parser.feed(html)
    assert not any(tag == "img" for tag, _ in parser.tags)
    assert "fonts.googleapis.com/css2?" in html and "family=Jersey+15" in html
    assert '--font-pixel: "Jersey 15"' in css
    assert "--font-body: var(--font-pixel)" in css
    image_rules = re.findall(r"([^{}]+)\{([^{}]*background-image\s*:\s*url\([^{}]+)\}", css, re.I)
    assert len(image_rules) == 1
    selector, rule = image_rules[0]
    assert ".case-stamp.pixel-magnifier-reference" in selector
    assert "data:image/png;base64," in rule
    assert "case-stamp" in html
    assert 'class="case-stamp pixel-magnifier-reference"' in html
    assert 'aria-label="Crack the Case home"' in html
    assert "image-rendering:pixelated" in css
    assert "balance" not in html.lower() and "scales" not in html.lower()
    assert "prefers-reduced-motion" in css
    assert ":focus-visible" in css


def test_library_uses_safe_text_rendering_and_existing_backend_contracts():
    html = HTML.read_text(encoding="utf-8")
    assert "card.append(n,title,meta)" in html
    assert "title.textContent = item.title" in html
    assert "el('case-grid').innerHTML" not in html
    for endpoint in (
        "/api/mysteries", "/api/create_room", "/api/join/",
        "/api/message", "/api/feedback",
        "/api/hint", "/api/reveal", "/api/room_state/",
    ):
        assert endpoint in html
    assert "else showView('landing')" in html
    assert "await joinRoom(invitedCode)" in html
    assert "await createRoom(caseId)" in html


def test_game_chat_and_case_library_are_mobile_responsive():
    css = CSS.read_text(encoding="utf-8")
    for marker in (".msg.user", ".msg.bot", ".case-grid", ".case-tile",
                   ".composer", ".send-in", "@media(max-width:650px)"):
        assert marker in css
    compact = "".join(css.split())
    assert "grid-template-columns:1fr" in compact
    assert ".composer{flex-basis:100%}" in compact


def test_browser_script_parses_as_valid_javascript():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable in this test environment")
    html = HTML.read_text(encoding="utf-8")
    scripts = re.findall(r"<script(?:\\s[^>]*)?>(.*?)</script>", html, re.S | re.I)
    assert len(scripts) >= 1
    for script in scripts:
        checked = subprocess.run([node, "--check", "-"], input=script,
                                 text=True, capture_output=True, timeout=10)
        assert checked.returncode == 0, checked.stderr


def test_case_file_skin_has_paper_surface_and_consistent_chat_font():
    css = CSS.read_text(encoding="utf-8")
    html = HTML.read_text(encoding="utf-8")
    assert "--paper: #f1cfa4" in css
    assert "--wine: #661f32" in css
    assert ".featured-case" in css and "background: var(--paper)" in css
    assert ".msg.user" in css and ".msg.bot" in css
    assert "font: 400 var(--size-body)/1.6 var(--font-body)" in css
    assert "No daily login required." not in html
    assert "Ask yes-or-no questions to uncover the truth." not in html
    assert html.count('id="browse-cases"') == 1
    assert 'id="nav-cases"' not in html
    assert "https://fonts.gstatic.com" in html


def test_minimal_typographic_hierarchy_and_no_redundant_chrome():
    css = CSS.read_text(encoding="utf-8")
    html = HTML.read_text(encoding="utf-8")
    assert "--size-title: 20px" in css
    assert "--size-body: 16px" in css
    assert "--size-small: 13px" in css
    assert '--font-pixel: "Jersey 15"' in css
    assert "--font-body: var(--font-pixel)" in css
    assert "var(--font-pixel)" in css
    assert "background: var(--paper)" in css
    assert 'class="brand-small"' not in html
    assert 'class="ui-eyebrow"' not in html
    assert "No spoilers</span>" not in html
    assert "No daily login required." not in html
    assert "Ask yes-or-no questions to uncover the truth." not in html
    assert html.count('id="browse-cases"') == 1
    assert 'id="nav-cases"' not in html
