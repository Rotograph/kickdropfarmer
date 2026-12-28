"""Finish while the sign-in window is minimised."""

from types import SimpleNamespace

from src.auth.desktop import ProfileChromium
from src.auth.session import SessionError


async def test_finish_closes_a_minimised_window(tmp_path):
    """openbox unmaps a minimised window, and xdotool --onlyvisible leaves those out."""
    browser = ProfileChromium({"DISPLAY": ":owned"}, tmp_path, "https://kick.com/")
    browser.process = SimpleNamespace(pid=123)
    closed = []

    async def xdotool(*command):
        if command[0] == "search":
            if "--onlyvisible" in command:
                raise SessionError("BROWSER_CLOSE")  # xdotool ends with 1 when it finds nothing
            return b"44\n45\n"
        if command[0] == "windowquit":
            closed.append(command[1])
        elif closed:
            raise SessionError("BROWSER_CLOSE")  # Chromium is gone, and its windows with it
        return b"123\n"

    browser.window_command = xdotool
    await browser.finish()
    assert "44" in closed
