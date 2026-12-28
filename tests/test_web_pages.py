"""The sections of Settings and Help: every link opens one, and every control is in the one it belongs to.
What the router does with them is checked in headless Chromium: the project has no JS test runner."""

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from src.discord import EVENTS


WEB = Path(__file__).parents[1] / "web"
HTML = (WEB / "index.html").read_text(encoding="utf-8")
README = (WEB.parent / "README.md").read_text(encoding="utf-8")
JS = "".join(
    (WEB / f"static/{name}.js").read_text(encoding="utf-8") for name in ("app", "inventory")
)
PAGES = ["main", "inventory", "history", "settings", "help"]
SETTINGS = ["mining", "skip", "idle", "discord", "kick", "password"]
HELP = ["status", "order", "signin", "idle", "claims", "problems"]
SECTIONS = {"settings": SETTINGS, "help": HELP}
CONTROLS = {
    "settings/mining": "priority mining-status priority-list priority-add priority-add-btn"
    " priority-status priority-empty mining-empty-skip mine-unlinked unlinked-status",
    "settings/skip": "blocked blocked-form blocked-list blocked-empty blocked-status"
    " ignored-title ignored-list ignored-empty ignored-status",
    "settings/idle": "cases-open cases-status idle-on idle-watch-status idle-list idle-form"
    " idle-status idle-empty followed-find-row followed-find followed-count followed-list"
    " followed-empty",
    "settings/discord": "discord-hint discord-test discord-remove discord-mention-hint"
    " discord-form discord-status discord-alert discord-unsaved discord-events-status"
    " discord-mention-form discord-mention-help discord-mention-remove discord-mention-status",
    "settings/kick": "kick-session-expiry kick-session-check session-check-on"
    " session-check-status kick-signed-out kick-replace settings-kick-slot kick-logout",
    "settings/password": "web-auth-settings web-auth-result web-auth-logout",
    "help/problems": "diagnostics-link",
}
VOID = {"input", "meta", "link", "br", "img", "hr"}


class Page(HTMLParser):
    """Every element with the section it is in, such as "settings/mining"; None outside the sections."""

    def __init__(self, html):
        super().__init__()
        self.stack, self.found = [], []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        page, panel = self.stack[-1][1:] if self.stack else (None, None)
        if attrs.get("id", "").startswith("page-"):
            page = attrs["id"].removeprefix("page-")
        panel = attrs.get("data-panel", panel)
        self.found.append((tag, attrs, page, panel))
        if tag not in VOID:
            self.stack.append((tag, page, panel))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        assert self.stack.pop()[0] == tag, f"</{tag}> closes another element, near {self.getpos()}"


FOUND = Page(HTML).found
HREFS = [a["href"] for _, a, _, _ in FOUND if a.get("href", "").startswith("#")]
JS_HREFS = re.findall(r"""['"`](#[a-z]+(?:/[^'"`]*)?)['"`]""", JS)


@pytest.mark.parametrize("page", SECTIONS)
def test_menu_links_and_panels_match(page):
    panels = [a["data-panel"] for _, a, on, _ in FOUND if on == page and "data-panel" in a]
    menu = [
        a["href"]
        for tag, a, on, panel in FOUND
        if tag == "a" and on == page and panel is None and "href" in a
    ]
    assert panels == SECTIONS[page]
    assert menu == [f"#{page}/{name}" for name in panels]


def test_ids_are_unique():
    ids = [a["id"] for _, a, _, _ in FOUND if "id" in a]
    assert sorted(ids) == sorted(set(ids))


def test_internal_links_open_something():
    assert len(HREFS) > 20 and len(JS_HREFS) > 5
    for href in HREFS + JS_HREFS:
        page, _, rest = href[1:].partition("/")
        if href == "#content" or href.endswith("/"):  # the skip link; an id is added in the script
            continue
        assert page in PAGES, href
        assert not rest or rest in SECTIONS.get(page, []), href


@pytest.mark.parametrize("panel", CONTROLS)
def test_controls_sit_in_their_section(panel):
    here = {a["id"] for _, a, on, name in FOUND if "id" in a and f"{on}/{name}" == panel}
    assert set(CONTROLS[panel].split()) - here == set()


def test_diagnostics_is_a_download():
    link = next(a for _, a, _, _ in FOUND if a.get("id") == "diagnostics-link")
    assert link["href"] == "/api/diagnostics" and "download" in link


def test_settings_links_name_a_section():
    # Only the page's own tab and the way back to the menu open Settings or Help without a section.
    bare = [a for _, a, _, _ in FOUND if a.get("href") in ("#settings", "#help")]
    assert all("data-page" in a or a.get("class") == "back" for a in bare)
    assert not {"#settings", "#help"} & set(JS_HREFS)


def panels_text(page):
    """What the sections of a page say, without the menu and the commands."""
    html = HTML.split(f'id="page-{page}"')[1].split('id="page-')[0].split("</main>")[0]
    html = re.sub(r"<pre.*?</pre>|<!--.*?-->", " ", html.split("</nav>")[1], flags=re.S)
    return re.sub(r"<[^>]*>", " ", html)


def test_help_is_short():
    assert 1200 <= len(panels_text("help").split()) <= 1850


@pytest.mark.parametrize("page", SECTIONS)
def test_help_uses_one_name_per_thing(page):
    text = " ".join(panels_text(page).lower().split())
    old = "watch path,viewer websocket,idle card,needs link,link your account,embedded window"
    for name in [*old.split(","), "remote window", "blocklist"]:
        assert name not in text, name


def test_help_has_no_dates_or_unproven_notes():
    text = " ".join(panels_text("help").split())
    assert not re.search(r"20\d\d-\d\d-\d\d", text)
    assert "real Kick" not in text


def test_help_update_commands_match_the_readme():
    problems = HTML.split('id="page-help"')[1].split('data-panel="problems"')[1]
    shown = re.search(r"<pre[^>]*>(.*?)</pre>", problems, flags=re.S)
    readme = re.search(r"## Updating and monitoring\n+```sh\n(.*?)\n```", README, flags=re.S)
    assert shown and shown[1].replace("&amp;", "&") == readme[1]


def test_every_discord_event_has_a_switch():
    assert set(re.findall(r'data-event="(\w+)"', HTML)) == set(EVENTS)
