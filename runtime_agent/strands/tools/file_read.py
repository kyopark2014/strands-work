"""Local file_read tool (no strands_tools.file_read — removed in tools 0.9.0).

Path aliases are remapped onto ARTIFACTS_DIR or USER_SKILLS_DIR via workspace helpers.
"""

from __future__ import annotations

import logging
import os

from strands import tool

from tools.workspace import resolve_agent_file_path

logger = logging.getLogger("strands-agent")

_MAX_CHARS = 200_000


@tool
def file_read(path: str) -> str:
    """Read a text file under artifacts/ or the per-user skills directory.

    Prefer a bare filename for artifacts (e.g. report.md). Paths like
    application/artifacts/... are remapped onto artifacts/. Skill files may use
    $USER_SKILLS_DIR/<skill-name>/.... Comma-separated paths are read in order.

    Args:
        path: Absolute path, artifacts-relative path, or $USER_SKILLS_DIR path.

    Returns:
        File contents as text, or an error message.
    """
    if not isinstance(path, str) or not path.strip():
        return "Error: path is required"

    raw = path.strip()
    logger.info("###### file_read: %s ######", raw)

    # Preserve historical multi-path support (comma-separated).
    targets = [p.strip() for p in raw.split(",") if p.strip()]
    chunks: list[str] = []
    for item in targets:
        try:
            full_path = resolve_agent_file_path(item)
        except ValueError as e:
            chunks.append(f"Error: invalid path {item!r} ({e})")
            continue

        if full_path != item:
            logger.info("file_read path remapped: %r -> %r", item, full_path)

        try:
            with open(full_path, "r", encoding="utf-8") as f:
                text = f.read()
        except FileNotFoundError:
            chunks.append(f"Error: file not found: {full_path}")
            continue
        except IsADirectoryError:
            chunks.append(f"Error: path is a directory: {full_path}")
            continue
        except UnicodeDecodeError:
            chunks.append(
                f"Error: {full_path} is not UTF-8 text. "
                "Use bash or a binary-aware tool for this file."
            )
            continue
        except OSError as e:
            chunks.append(f"Error: failed to read {full_path}: {e}")
            continue

        if len(text) > _MAX_CHARS:
            text = (
                text[:_MAX_CHARS]
                + f"\n\n...[truncated at {_MAX_CHARS} characters; "
                f"file size {os.path.getsize(full_path)} bytes]"
            )

        if len(targets) == 1:
            return text
        header = f"===== {full_path} =====\n"
        chunks.append(header + text)

    return "\n\n".join(chunks) if chunks else "Error: no readable paths"
