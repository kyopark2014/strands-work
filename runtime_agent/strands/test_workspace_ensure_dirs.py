import os

from tools import workspace as ws


def test_ensure_dirs_touch_filesystem_once(tmp_path, monkeypatch):
    monkeypatch.setattr(ws, "SESSION_STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(ws, "_ensured_dirs", set())
    a1 = ws.ensure_user_artifacts_dir("alice")
    s1 = ws.ensure_user_skills_dir("alice")
    assert os.path.isdir(a1) and os.path.isdir(s1)

    def boom(*args, **kwargs):
        raise AssertionError("makedirs called again for an ensured directory")

    monkeypatch.setattr(ws.os, "makedirs", boom)
    assert ws.ensure_user_artifacts_dir("alice") == a1
    assert ws.ensure_user_skills_dir("alice") == s1


def test_ensure_dirs_are_per_user(tmp_path, monkeypatch):
    monkeypatch.setattr(ws, "SESSION_STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(ws, "_ensured_dirs", set())
    a = ws.ensure_user_artifacts_dir("alice")
    b = ws.ensure_user_artifacts_dir("bob")
    assert a != b and os.path.isdir(a) and os.path.isdir(b)
