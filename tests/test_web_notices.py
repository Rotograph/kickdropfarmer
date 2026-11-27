"""The notice bar's markup and its only writers. The behaviour is checked in headless Chromium: the
project has no JS test runner."""

import re
from pathlib import Path


WEB = Path(__file__).parents[1] / "web"
HTML = (WEB / "index.html").read_text(encoding="utf-8")
JS = (WEB / "static/app.js").read_text(encoding="utf-8")
CSS = (WEB / "static/styles.css").read_text(encoding="utf-8")


def test_notice_bar_has_two_live_regions_from_the_start():
    bar = re.search(r'<div class="notices">(.*)</div>\s*</body>', HTML, re.S)
    assert bar, "the notice bar sits at the end of body"
    assert re.search(r'id="error"[^>]*role="alert"', bar.group(1))
    assert re.search(r'id="action-status"[^>]*role="status"', bar.group(1))
    assert HTML.count('id="error"') == 1 and HTML.count('id="action-status"') == 1


def test_only_the_bar_functions_write_to_the_notice_bar():
    # A write to #error's textContent removes its paragraph and the Close button.
    assert "$('error').textContent" not in JS
    assert JS.count("$('action-status')") == 1  # notify()


def nested_has(css):
    """The selectors with a :has() inside another :has()."""
    found = []
    for start in re.finditer(r":has\(", css):
        depth, end = 1, start.end()
        while depth and end < len(css):
            depth += {"(": 1, ")": -1}.get(css[end], 0)
            end += 1
        if ":has(" in css[start.end() : end]:
            found.append(css[start.start() : end])
    return found


def test_no_has_inside_has():
    # Invalid CSS: the browser drops the whole rule without a message, so the bar covered the page end.
    assert nested_has("body:has(.a:not(:has(> p))) {}") and not nested_has(
        "a:has(b):not(:has(c)) {}"
    )
    assert nested_has(re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)) == []
