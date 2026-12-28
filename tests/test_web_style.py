"""What can break in the page without a browser noticing it here: ids the scripts need, the CSP and the
design tokens. The look itself is checked in headless Chromium."""

import re
from pathlib import Path

import pytest


WEB = Path(__file__).parents[1] / "web"
INDEX, LOGIN = ((WEB / name).read_text(encoding="utf-8") for name in ("index.html", "login.html"))
JS = "".join(
    (WEB / f"static/{name}.js").read_text(encoding="utf-8")
    for name in ("app", "inventory", "login")
)
CSS = re.sub(r"/\*.*?\*/", "", (WEB / "static/styles.css").read_text(encoding="utf-8"), flags=re.S)


def test_every_element_the_scripts_ask_for_by_id_is_in_the_page():
    asked = set(re.findall(r"""(?:\$|\belement|\bsay|\bsetOff|\boff)\('([\w-]+)'[),]""", JS))
    made = set(re.findall(r"id: '([\w-]+)'", JS))  # built by el()
    assert len(asked) > 50
    assert asked - made <= set(re.findall(r'\bid="([\w-]+)"', INDEX))


@pytest.mark.parametrize("page", [INDEX, LOGIN], ids=["index", "login"])
def test_pages_need_no_exception_in_the_csp(page):
    assert not re.search(r"<style|\sstyle=|\son\w+=|javascript:|<script(?![^>]*\ssrc=)", page)


@pytest.mark.parametrize("page", [INDEX, LOGIN], ids=["index", "login"])
def test_a_form_with_a_secret_never_puts_it_in_the_address(page):
    # Without its script a form submits itself, and the default is GET.
    forms = re.findall(r"(<form[^>]*>)(.*?)</form>", page, flags=re.S)
    secret = [tag for tag, body in forms if re.search(r'type="password"|class="token-input"', body)]
    assert secret and all('method="post"' in tag for tag in secret)


@pytest.mark.parametrize("page", [INDEX, LOGIN], ids=["index", "login"])
def test_the_browser_bar_has_the_page_colour(page):
    backgrounds = re.findall(r"--bg: (#\w+);", CSS)  # dark, then light
    assert re.findall(r'name="theme-color" content="(#\w+)"', page) == backgrounds


def luminance(colour):
    parts = (int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
    r, g, b = (p / 12.92 if p <= 0.03928 else ((p + 0.055) / 1.055) ** 2.4 for p in parts)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


@pytest.mark.parametrize("theme", [0, 1], ids=["dark", "light"])
@pytest.mark.parametrize("text", ["--text", "--muted", "--warn", "--bad"])
@pytest.mark.parametrize("background", ["--bg", "--surface", "--control"])
def test_every_text_colour_can_be_read(theme, text, background):
    a, b = (luminance(re.findall(rf"{name}: (#\w+);", CSS)[theme]) for name in (text, background))
    assert (max(a, b) + 0.05) / (min(a, b) + 0.05) >= 4.5


def test_green_is_only_on_what_earns():
    rules = re.findall(r"([^{}]+)\{[^{}]*:[^{};]*var\(--earning\)", CSS)
    assert {rule.strip() for rule in rules} == {
        ".mark.live",
        ".earns .bar span",
        ".row.watching .track .done",
    }


def test_every_css_variable_that_is_used_is_set():
    set_here = set(re.findall(r"(--[\w-]+):", CSS)) | set(
        re.findall(r"setProperty\('(--[\w-]+)'", JS)
    )
    assert set(re.findall(r"var\((--[\w-]+)", CSS)) <= set_here
