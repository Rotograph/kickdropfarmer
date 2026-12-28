"""A browser/ folder that was restored or copied as root."""

import os

from src.auth.desktop import prepare_profile
from tests.test_desktop import config_paths, isolation_for_test


def test_a_restored_profile_belongs_to_the_browser_again(tmp_path, monkeypatch):
    iso = isolation_for_test(monkeypatch)
    config_paths(tmp_path, monkeypatch)
    owned, linked = set(), tmp_path / "outside"
    linked.write_text("not ours")
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: owned.add(os.fstat(fd).st_ino))
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: None)

    def chown(path, uid, gid, *, dir_fd=None, follow_symlinks=True):
        assert (uid, gid) == (10001, 10001)
        owned.add(os.stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks).st_ino)

    monkeypatch.setattr(os, "chown", chown)
    profile = tmp_path / "browser" / "profile"
    (profile / "Default" / "Network").mkdir(parents=True)
    jar = profile / "Default" / "Network" / "Cookies"
    jar.write_text("")
    (profile / "Default" / "link").symlink_to(linked)
    hard = tmp_path / "hard"
    hard.write_text("not ours either")
    os.link(hard, profile / "Default" / "hard")
    prepare_profile(iso, profile)
    assert {(profile / "Default").stat().st_ino, jar.stat().st_ino} <= owned
    assert not {linked.stat().st_ino, hard.stat().st_ino} & owned
