"""Local file_write tool (no strands_tools.file_write — removed in tools 0.9.0).

Path aliases are remapped onto ARTIFACTS_DIR or USER_SKILLS_DIR via workspace helpers.
"""

from __future__ import annotations

import logging
import os

from strands import tool

import tools.workspace as workspace
from tools.workspace import path_is_under, resolve_agent_file_path

logger = logging.getLogger("strands-agent")


@tool
def file_write(path: str, content: str = "") -> str:
    """Write text content to a file under artifacts/ or the per-user skills directory.

    Prefer a bare filename for artifacts (e.g. report.md). For skill-creator output
    use $USER_SKILLS_DIR/<skill-name>/SKILL.md. Paths like application/artifacts/...
    are remapped onto artifacts/.

    CRITICAL: content must always be passed. Calling without content will fail.

    Args:
        path: Absolute path, artifacts-relative path, or $USER_SKILLS_DIR path.
        content: Full file content to write. REQUIRED — must not be omitted.

    Returns:
        A success or error message.
    """
    if not isinstance(path, str) or not path.strip():
        return "Error: path is required"
    if not content:
        return (
            "Error: content parameter is required. "
            "Pass the full content as file_write(path='...', content='...')."
        )

    original = path.strip()
    logger.info("###### file_write: %s ######", original)

    try:
        remapped = resolve_agent_file_path(original)
    except ValueError as e:
        return f"Error: invalid path ({e})"

    parent = os.path.dirname(remapped) or remapped
    try:
        if path_is_under(remapped, workspace.USER_SKILLS_DIR):
            os.makedirs(parent, exist_ok=True)
        else:
            os.makedirs(workspace.ARTIFACTS_DIR, exist_ok=True)
            os.makedirs(parent, exist_ok=True)
    except OSError as e:
        return f"Error: could not create directory for {remapped}: {e}"

    if remapped != original:
        logger.info("file_write path remapped: %r -> %r", original, remapped)

    try:
        with open(remapped, "w", encoding="utf-8") as f:
            f.write(content)
    except OSError as e:
        return f"Error: failed to write {remapped}: {e}"

    return f"File saved: {remapped} ({len(content)} characters)"
