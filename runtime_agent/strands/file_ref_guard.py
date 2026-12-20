"""Ownership check for chat ``files[]`` references.

A reference is accepted only when it points into the caller's own storage:

* ``/mnt/workspace/{seg}/upload/<name>`` (Load-files), or
* a sharing URL / key under ``images/{seg}/`` or ``docs/{seg}/``.

``seg`` is the caller's sanitized path segment. Everything else (other users'
paths, extra sub-folders, ``..``, NUL, backslashes, unknown prefixes) is
rejected. Keep this file identical in ``application/`` and
``runtime_agent/langgraph/``.
"""

from __future__ import annotations

import posixpath
from urllib import parse

WORKSPACE_ROOT = "/mnt/workspace"
_USER_PREFIXES = ("images", "docs")


def _user_segment(user_id: str | None) -> str | None:
    if not user_id:
        return None
    segment = str(user_id).strip()
    if "@" in segment:
        segment = segment.split("@", 1)[0].strip()
    segment = segment.replace("/", "_").replace("\\", "_").replace("..", "_")
    return segment or None


def _bad_chars(value: str) -> bool:
    return "\0" in value or "\\" in value


def is_owned_workspace_path(path: str, user_id: str | None) -> bool:
    seg = _user_segment(user_id)
    if not seg or _bad_chars(path) or ".." in path.split("/"):
        return False
    if posixpath.normpath(path) != path:
        return False
    parts = path.split("/")
    # ['', 'mnt', 'workspace', seg, 'upload', name]
    return (
        len(parts) == 6
        and parts[:3] == ["", "mnt", "workspace"]
        and parts[3] == seg
        and parts[4] == "upload"
        and bool(parts[5])
    )


def _key_from_url_or_key(ref: str) -> str | None:
    raw = ref.split("?", 1)[0].split("#", 1)[0]
    if raw.startswith(("http://", "https://")):
        raw = parse.urlsplit(raw).path
    raw = parse.unquote(raw).lstrip("/")
    return raw or None


def is_owned_storage_ref(ref: str, user_id: str | None) -> bool:
    seg = _user_segment(user_id)
    if not seg or _bad_chars(ref):
        return False
    key = _key_from_url_or_key(ref)
    if not key or _bad_chars(key) or ".." in key.split("/"):
        return False
    if posixpath.normpath(key) != key:
        return False
    parts = key.split("/")
    return len(parts) >= 3 and parts[0] in _USER_PREFIXES and parts[1] == seg


def is_owned_file_ref(ref: str, user_id: str | None) -> bool:
    ref = (ref or "").strip()
    if not ref:
        return False
    if ref.startswith(WORKSPACE_ROOT + "/"):
        return is_owned_workspace_path(ref, user_id)
    return is_owned_storage_ref(ref, user_id)


def assert_owned_file_refs(refs: list[str], user_id: str | None) -> None:
    """Raise PermissionError listing the first reference the caller may not use."""
    for ref in refs:
        if not is_owned_file_ref(ref, user_id):
            raise PermissionError(f"file reference not allowed: {ref[:120]!r}")
