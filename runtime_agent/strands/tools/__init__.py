"""Builtin @tool implementations for the Strands runtime agent."""

from tools.execute_code import execute_code
from tools.bash import bash
from tools.current_time import current_time
from tools.file_read import file_read
from tools.file_write import file_write
from tools.s3_upload import upload_file_to_s3, resolve_workspace_path, s3_uri_to_console_url
from tools.memory_tools import memory_search, memory_get
from tools.workspace import (
    set_user_artifacts,
    set_user_skills,
    set_user_workspace,
    WORKING_DIR,
    REPO_ROOT,
    SKILLS_DIR,
    USER_SKILLS_DIR,
    ARTIFACTS_DIR,
    ARTIFACTS_REL,
    force_artifacts_path,
    resolve_agent_file_path,
    ensure_user_skills_dir,
    ensure_user_skills_list,
    update_user_skills_list,
    get_user_skills_dir,
    get_user_skills_list_path,
)

__all__ = [
    "execute_code",
    "bash",
    "current_time",
    "file_read",
    "file_write",
    "upload_file_to_s3",
    "memory_search",
    "memory_get",
    "get_builtin_tools",
    "resolve_workspace_path",
    "s3_uri_to_console_url",
    "force_artifacts_path",
    "resolve_agent_file_path",
    "WORKING_DIR",
    "REPO_ROOT",
    "SKILLS_DIR",
    "USER_SKILLS_DIR",
    "ARTIFACTS_DIR",
    "set_user_artifacts",
    "set_user_skills",
    "set_user_workspace",
    "ensure_user_skills_dir",
    "ensure_user_skills_list",
    "update_user_skills_list",
    "get_user_skills_dir",
    "get_user_skills_list_path",
    "ARTIFACTS_REL",
]


def get_builtin_tools() -> list:
    """Built-in tools paired with AgentSkills (skills tool is registered by the plugin)."""
    return [execute_code, bash, upload_file_to_s3]
