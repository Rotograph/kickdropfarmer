"""The dashboard login and log out on a disk that refuses writes."""

from unittest.mock import MagicMock

import pytest

from src.web.auth import WebAuth
from tests.test_web_auth import PASSWORD, login


@pytest.fixture(scope="module")
def hashed():
    return WebAuth.hash_password(PASSWORD)


@pytest.fixture
def protected(client, hashed, web_auth):
    web_auth.save(hashed, {})
    return client


def full_disk(monkeypatch):
    error = OSError(28, "No space left on device")
    monkeypatch.setattr("src.config.os.replace", MagicMock(side_effect=error))


def test_the_right_password_gets_in_while_the_disk_is_full(protected, monkeypatch, web_auth):
    before = web_auth.path.read_bytes()
    full_disk(monkeypatch)
    response = login(protected)
    assert response.status_code == 200
    assert web_auth.authenticated(protected.cookies.get(WebAuth.COOKIE))
    assert protected.get("/api/state").status_code == 200
    assert web_auth.path.read_bytes() == before  # the file stays whole
    assert not list(web_auth.path.parent.glob(f".{web_auth.path.name}-*"))


def test_a_wrong_password_stays_out_while_the_disk_is_full(protected, monkeypatch, web_auth):
    full_disk(monkeypatch)
    assert login(protected, password="wrong password").status_code == 401
    assert web_auth.sessions == {}


def test_log_out_ends_the_session_while_the_disk_is_full(protected, monkeypatch, web_auth):
    login(protected)
    token = protected.cookies.get(WebAuth.COOKIE)
    full_disk(monkeypatch)
    assert protected.post("/api/auth/logout").status_code == 200
    assert not web_auth.authenticated(token)
    assert protected.get("/api/state").status_code == 401
