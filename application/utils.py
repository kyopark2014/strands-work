import logging
import sys
import json
import traceback
import boto3
import os
import unicodedata
from contextlib import contextmanager
from urllib import parse
from botocore.config import Config

logging.basicConfig(
    level=logging.INFO,  # Default to INFO level
    format='%(filename)s:%(lineno)d | %(message)s',
    handlers=[
        logging.StreamHandler(sys.stderr)
    ]
)
logger = logging.getLogger("utils")

def _load_unicode_paths():
    """Import the app-local Hangul path helper in either layout."""
    try:
        from application import unicode_paths
    except ImportError:
        import unicode_paths
    return unicode_paths



def nfc_text(value: str | None) -> str:
    """Compose Hangul so an NFD upload and an NFC lookup share one spelling."""
    return unicodedata.normalize("NFC", value or "")


def nfc_filename(filename: str | None, *, default: str = "") -> str:
    """Return a basename in NFC.

    macOS file pickers send decomposed Hangul (NFD). Linux paths and the
    agent look up composed Hangul (NFC), so store and address one spelling.
    """
    name = nfc_text(os.path.basename(filename or "").strip())
    name = name.replace("\x00", "")
    if name in {".", ".."}:
        return default
    return name or default



script_dir = os.path.dirname(os.path.abspath(__file__))
config_path = os.path.join(script_dir, "config.json")
favorite_tools_path = os.path.join(script_dir, "favorite_tools.json")

# ECS: /mnt/app-data is the storage bucket root (graph, settings).
# Runtime: /mnt/workspace is an AgentCore s3BucketMount of ``users/{runtimeSessionId}/``
# (per-user prefix), NOT the bucket root. ECS therefore reaches runtime-visible files
# through the S3 API with ``session_object_key()``.
def _default_session_storage_dir() -> str:
    """Prefer ECS app-data mount, then Runtime workspace, then local fallback."""
    for candidate in ("/mnt/app-data", "/mnt/workspace"):
        if os.path.isdir(candidate):
            return candidate
    return os.path.join(script_dir, ".session_storage")


SESSION_STORAGE_DIR = os.environ.get("SESSION_STORAGE_DIR") or _default_session_storage_dir()

# Runtime mounts ``users/{runtimeSessionId}/`` (AgentCore s3BucketMount) at
# /mnt/workspace, so every key the runtime must see on its mount lives there.
# Keys served via CloudFront (``{user}/artifacts/``, ``images/``, ``docs/``)
# stay at the bucket root.
S3_FILES_SESSION_PREFIX = ""


def _on_shared_s3files_mount(path: str) -> bool:
    """Always False: ECS's bucket-root mount is not the runtime's mount.

    The runtime only sees ``users/{sid}/``, so data written under /mnt/app-data
    must still be mirrored with the S3 API.
    """
    return False


def workspace_object_prefix(user_id: str | None) -> str:
    """``users/{sid}/`` of the user's runtime mount."""
    try:
        from application import agentcore_runtime
    except ImportError:
        import agentcore_runtime  # type: ignore
    return agentcore_runtime.workspace_object_prefix(user_id)


def session_object_key(*parts: str) -> str:
    """Key of an object on the runtime mount: ``users/{sid}/{user}/...``.

    ``parts[0]`` must be the user path segment.
    """
    cleaned: list[str] = []
    for part in parts:
        text = str(part or "").strip("/")
        if text:
            cleaned.append(text)
    if not cleaned:
        return ""
    return workspace_object_prefix(cleaned[0]) + "/".join(cleaned)


_GRAPH_MIRROR_SKIP_DIR_NAMES = frozenset({"cache", "__pycache__"})


def sync_user_graph_to_runtime_storage(user_id: str | None) -> dict[str, int]:
    """Mirror ``{user}/graph/`` onto the user's runtime mount via the S3 API.

    ECS writes the Conversation Map under ``/mnt/app-data/{user}/graph``. The
    runtime only mounts ``users/{sid}/``, so ``recall_conversation_map`` would see no
    graph unless it is copied to ``users/{sid}/{user}/graph/``.
    """
    segment = sanitize_user_path_segment(user_id)
    if not segment:
        return {"uploaded": 0, "deleted": 0}
    graph_root = get_user_graph_dir(user_id)
    if not os.path.isfile(os.path.join(graph_root, "out", "graph.json")):
        return {"uploaded": 0, "deleted": 0}
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    bucket = (cfg.get("s3_bucket") if isinstance(cfg, dict) else None) or globals().get(
        "s3_bucket"
    )
    region = (cfg.get("region") if isinstance(cfg, dict) else None) or globals().get(
        "bedrock_region", "us-west-2"
    )
    if not bucket:
        logger.warning("skip graph→runtime mirror: s3_bucket not configured")
        return {"uploaded": 0, "deleted": 0}

    dest_prefix = session_object_key(segment, "graph") + "/"
    local: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(graph_root):
        dirnames[:] = [d for d in dirnames if d not in _GRAPH_MIRROR_SKIP_DIR_NAMES]
        for name in filenames:
            abs_path = os.path.join(dirpath, name)
            rel = os.path.relpath(abs_path, graph_root).replace(os.sep, "/")
            local[rel] = abs_path

    uploaded = deleted = 0
    with _without_env_proxies():
        s3 = boto3.client("s3", region_name=region)
        for rel, abs_path in sorted(local.items()):
            try:
                s3.upload_file(abs_path, bucket, f"{dest_prefix}{rel}")
                uploaded += 1
            except Exception as e:
                logger.warning("graph mirror failed %s: %s", rel, e)
        try:
            stale: list[str] = []
            paginator = s3.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=bucket, Prefix=dest_prefix):
                for obj in page.get("Contents") or []:
                    rel = obj["Key"][len(dest_prefix):]
                    if rel and rel not in local:
                        stale.append(obj["Key"])
            for key in stale:
                s3.delete_object(Bucket=bucket, Key=key)
                deleted += 1
        except Exception as e:
            logger.warning("graph mirror cleanup failed: %s", e)
    logger.info(
        "Mirrored graph → s3://%s/%s (uploaded=%d deleted=%d)",
        bucket, dest_prefix, uploaded, deleted,
    )
    return {"uploaded": uploaded, "deleted": deleted}


def sanitize_user_path_segment(user_id: str | None) -> str | None:
    """Return a safe single path segment for per-user workspace folders, or None."""
    if not user_id:
        return None
    # Collapse path separators so user_id cannot escape the intended prefix.
    segment = (
        str(user_id)
        .strip()
        .replace("/", "_")
        .replace("\\", "_")
        .replace("..", "_").lower()
    )
    return segment or None


def get_user_artifacts_dir(user_id: str | None) -> str:
    """Logical path for user artifacts (Runtime /mnt/workspace when present)."""
    segment = sanitize_user_path_segment(user_id) or "default"
    root = "/mnt/workspace" if os.path.isdir("/mnt/workspace") else SESSION_STORAGE_DIR
    return os.path.join(root, segment, "artifacts")


def ensure_user_artifacts_dir(user_id: str | None) -> str:
    """Create artifacts dir under Runtime workspace when available; skip on ECS app-data."""
    artifacts_dir = get_user_artifacts_dir(user_id)
    if not os.path.isdir("/mnt/workspace") and os.path.isdir("/mnt/app-data"):
        return artifacts_dir
    os.makedirs(artifacts_dir, exist_ok=True)
    logger.info("user artifacts dir ready: %s", artifacts_dir)
    return artifacts_dir


def get_user_skills_dir(user_id: str | None) -> str:
    """Logical path for user skills (Runtime /mnt/workspace only).

    Web UI discovers skill-creator skills via S3
    (``users/{sid}/{user}/skills/``), not under app-data.
    """
    segment = sanitize_user_path_segment(user_id) or "default"
    root = "/mnt/workspace" if os.path.isdir("/mnt/workspace") else SESSION_STORAGE_DIR
    return os.path.join(root, segment, "skills")


def ensure_user_skills_dir(user_id: str | None) -> str:
    """Create user skills dir under the Runtime workspace mount when available."""
    skills_dir = get_user_skills_dir(user_id)
    # ECS mounts app-data only — do not create a misleading skills/ tree there.
    if not os.path.isdir("/mnt/workspace") and os.path.isdir("/mnt/app-data"):
        return skills_dir
    os.makedirs(skills_dir, exist_ok=True)
    logger.info("user skills dir ready: %s", skills_dir)
    return skills_dir



def get_user_graph_dir(user_id: str | None) -> str:
    """Absolute path to {SESSION_STORAGE_DIR}/{user_id}/graph (does not create)."""
    segment = sanitize_user_path_segment(user_id)
    if not segment:
        segment = "default"
    return os.path.join(SESSION_STORAGE_DIR, segment, "graph")


def ensure_user_graph_dir(user_id: str | None) -> str:
    """Create session graph workspace: corpus/ + out/ (shared extract+publish).

    Returns the graph root: {SESSION_STORAGE_DIR}/{user_id}/graph
    """
    segment = sanitize_user_path_segment(user_id)
    if not segment:
        raise ValueError(
            "Invalid user_id for graph path; expected a plain user id, "
            "not a signed session cookie"
        )
    graph_dir = os.path.join(SESSION_STORAGE_DIR, segment, "graph")
    for name in ("corpus", "out"):
        os.makedirs(os.path.join(graph_dir, name), exist_ok=True)
    logger.info("user graph dir ready: %s", graph_dir)
    return graph_dir


def user_graph_html_path(user_id: str | None) -> str:
    """Published HTML: {SESSION_STORAGE_DIR}/{user_id}/graph/out/graph.html"""
    segment = sanitize_user_path_segment(user_id) or "default"
    return os.path.join(SESSION_STORAGE_DIR, segment, "graph", "out", "graph.html")

_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)


@contextmanager
def _without_env_proxies():
    """Drop HTTP(S)_PROXY for the block (Cursor agent proxies break local boto3)."""
    saved = {key: os.environ.pop(key, None) for key in _PROXY_ENV_KEYS}
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value


GRAPH_PATTERNS = ("pattern1", "pattern2", "pattern3")
DEFAULT_GRAPH_PATTERN = "pattern1"

_DEFAULT_USER_SETTINGS: dict[str, object] = {
    "knowledge_graph_enabled": True,
    "graph_pattern": DEFAULT_GRAPH_PATTERN,
}


def normalize_graph_pattern(value: object | None) -> str:
    raw = str(value or "").strip().lower().replace(" ", "").replace("_", "")
    aliases = {
        "pattern1": "pattern1",
        "p1": "pattern1",
        "1": "pattern1",
        "forceatlas": "pattern1",
        "pattern2": "pattern2",
        "p2": "pattern2",
        "2": "pattern2",
        "neo4j": "pattern2",
        "neo4jexplore": "pattern2",
        "pattern3": "pattern3",
        "p3": "pattern3",
        "3": "pattern3",
        "holistic": "pattern3",
        "holisticview": "pattern3",
    }
    return aliases.get(raw, DEFAULT_GRAPH_PATTERN)


def get_user_settings_path(user_id: str | None) -> str:
    """Absolute path to {SESSION_STORAGE_DIR}/{user_id}/settings.json (does not create)."""
    segment = sanitize_user_path_segment(user_id) or "default"
    return os.path.join(SESSION_STORAGE_DIR, segment, "settings.json")


# "memory" is no longer an MCP server: recall_memory is a built-in tool gated by
# the Settings Memory toggle (memory_enabled), so a saved "memory" selection is dropped.
_MCP_REMOVED = {"memory"}


def _normalize_mcp_list(value: object) -> list[str]:
    """Normalize a saved MCP selection, dropping removed MCPs."""
    kept = [
        item
        for item in (value if isinstance(value, list) else [])
        if not (isinstance(item, str) and item.strip().lower() in _MCP_REMOVED)
    ]
    return _normalize_string_list(kept)


def _normalize_string_list(value: object) -> list[str]:
    """Return a cleaned list of non-empty strings (stable order, no duplicates)."""
    if not isinstance(value, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def load_user_settings(user_id: str | None) -> dict[str, object]:
    """Load per-user UI/feature settings. Missing file → defaults (KG on).

    ``skills`` / ``mcp_servers`` are omitted until the user has saved them so
    callers can fall back to favorite_tools.json.
    """
    settings = dict(_DEFAULT_USER_SETTINGS)
    path = get_user_settings_path(user_id)
    if not os.path.isfile(path):
        return settings
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            if "knowledge_graph_enabled" in raw:
                settings["knowledge_graph_enabled"] = bool(raw["knowledge_graph_enabled"])
            if "graph_pattern" in raw:
                settings["graph_pattern"] = normalize_graph_pattern(raw.get("graph_pattern"))
            if "skills" in raw:
                settings["skills"] = _normalize_string_list(raw.get("skills"))
            if "mcp_servers" in raw:
                settings["mcp_servers"] = _normalize_mcp_list(raw.get("mcp_servers"))
            for flag in (
                "guardrail_enabled",
                "memory_enabled",
            ):
                if flag in raw:
                    settings[flag] = bool(raw[flag])
            if "model_name" in raw and isinstance(raw.get("model_name"), str):
                name = raw["model_name"].strip()
                if name:
                    settings["model_name"] = name
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("Failed to load user settings %s: %s", path, e)
    return settings


def save_user_settings(user_id: str | None, **updates: object) -> dict[str, object]:
    """Merge updates into per-user settings.json and return the full settings."""
    segment = sanitize_user_path_segment(user_id)
    if not segment:
        raise ValueError(
            "Invalid user_id for settings path; expected a plain user id, "
            "not a signed session cookie"
        )
    user_dir = os.path.join(SESSION_STORAGE_DIR, segment)
    os.makedirs(user_dir, exist_ok=True)
    settings = load_user_settings(user_id)
    for key, value in updates.items():
        if key == "knowledge_graph_enabled":
            settings[key] = bool(value)
        elif key == "graph_pattern":
            settings[key] = normalize_graph_pattern(value)
        elif key in (
            "guardrail_enabled",
            "memory_enabled",
        ):
            settings[key] = bool(value)
        elif key == "model_name":
            name = str(value or "").strip()
            if name:
                settings[key] = name
        elif key == "skills":
            settings[key] = _normalize_string_list(value)
        elif key == "mcp_servers":
            settings[key] = _normalize_mcp_list(value)
    path = get_user_settings_path(user_id)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
        f.write("\n")
    logger.info("user settings saved: %s -> %s", path, settings)
    return settings


def is_knowledge_graph_enabled(user_id: str | None) -> bool:
    """True when Conversation Map feature is on (default)."""
    return bool(load_user_settings(user_id).get("knowledge_graph_enabled", True))


def is_hybrid_graph_search_enabled() -> bool:
    """True when config.json hybrid_graph_search is enable (embedding vector search)."""
    cfg = load_config() or {}
    raw = str(cfg.get("hybrid_graph_search") or "").strip().lower()
    return raw in {"enable", "enabled", "on", "true", "1", "yes"}


def get_graph_pattern(user_id: str | None) -> str:
    """Selected Conversation Map HTML pattern (pattern1|pattern2|pattern3)."""
    return normalize_graph_pattern(
        load_user_settings(user_id).get("graph_pattern", DEFAULT_GRAPH_PATTERN)
    )



def get_user_skills_list_path(user_id: str | None) -> str:
    """Absolute path to {SESSION_STORAGE_DIR}/{user_id}/skills.list (does not create)."""
    segment = sanitize_user_path_segment(user_id) or "default"
    return os.path.join(SESSION_STORAGE_DIR, segment, "skills.list")


def _list_skill_dir_names(skills_dir: str) -> list[str]:
    """Return subdirectory names that contain SKILL.md."""
    if not os.path.isdir(skills_dir):
        return []
    names: list[str] = []
    try:
        entries = sorted(os.listdir(skills_dir))
    except OSError as e:
        logger.warning("Failed to list skills directory %s: %s", skills_dir, e)
        return []
    for entry in entries:
        if os.path.isfile(os.path.join(skills_dir, entry, "SKILL.md")):
            names.append(entry)
    return names


def _list_user_skill_names_from_s3(user_id: str | None) -> list[str]:
    """List skill-creator skill dirs under s3://{bucket}/users/{sid}/{user}/skills/.

    ECS mounts app-data only; user skills always come from this S3 prefix.
    Only directories that contain SKILL.md are included.
    """
    if not user_id:
        return []
    segment = sanitize_user_path_segment(user_id)
    if not segment:
        return []
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    bucket = (cfg.get("s3_bucket") if isinstance(cfg, dict) else None) or globals().get(
        "s3_bucket"
    )
    region = (cfg.get("region") if isinstance(cfg, dict) else None) or globals().get(
        "bedrock_region", "us-west-2"
    )
    if not bucket:
        # Fall back to local workspace mount when present (local/runtime).
        return _list_skill_dir_names(get_user_skills_dir(user_id))

    prefix = session_object_key(segment, "skills") + "/"
    try:
        s3 = boto3.client("s3", region_name=region)
        paginator = s3.get_paginator("list_objects_v2")
        names: list[str] = []
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"):
            for entry in page.get("CommonPrefixes") or []:
                child = (entry.get("Prefix") or "").rstrip("/")
                name = child.rsplit("/", 1)[-1] if child else ""
                if name:
                    names.append(name)

        confirmed: list[str] = []
        for name in sorted(names):
            key = f"{prefix}{name}/SKILL.md"
            try:
                s3.head_object(Bucket=bucket, Key=key)
            except Exception:
                continue
            confirmed.append(name)
            logger.info("Skill discovered (s3): %s", name)
        return confirmed
    except Exception as e:
        logger.warning("Failed to list user skills from S3 for %s: %s", user_id, e)
        return _list_skill_dir_names(get_user_skills_dir(user_id))


def _load_skills_list_file(path: str) -> list[str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return [
                line.strip()
                for line in f
                if line.strip() and not line.strip().startswith("#")
            ]
    except FileNotFoundError:
        return []
    except OSError as e:
        logger.warning("Failed to read skills.list %s: %s", path, e)
        return []


def _seed_skill_names(user_id: str | None) -> list[str]:
    """Builtin application/skills.list + skill-creator skills from S3 session prefix."""
    default_path = os.path.join(script_dir, "skills.list")
    builtin = _load_skills_list_file(default_path)
    user_skills = _list_user_skill_names_from_s3(user_id)
    merged: list[str] = []
    seen: set[str] = set()
    for name in builtin + user_skills:
        if name not in seen:
            merged.append(name)
            seen.add(name)
    return merged


def write_user_skills_list(user_id: str | None, names: list[str] | None = None) -> str:
    """Write {SESSION_STORAGE_DIR}/{user_id}/skills.list and return its path."""
    path = get_user_skills_list_path(user_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    merged = names if names is not None else _seed_skill_names(user_id)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(merged) + ("\n" if merged else ""))
    logger.info(
        "wrote user skills.list (%d skills) -> %s",
        len(merged),
        path,
    )
    return path


def update_user_skills_list(user_id: str | None) -> str:
    """Rewrite per-user skills.list from application/skills.list + S3 user skills."""
    return write_user_skills_list(user_id)


def ensure_user_skills_list(user_id: str | None) -> str:
    """Sync skills.list to builtins + S3 users/{sid}/{user}/skills/.

    ECS mounts app-data only; user-created skills are listed via S3 API, not the
    local mount. Builtin names come from ``application/skills.list``.
    """
    path = get_user_skills_list_path(user_id)
    desired = _seed_skill_names(user_id)
    existing = _load_skills_list_file(path) if os.path.isfile(path) else []
    if existing == desired:
        logger.info(
            "user skills.list up to date (%d skills) -> %s",
            len(existing),
            path,
        )
        return path
    return write_user_skills_list(user_id, desired)


def _account_id_from_config(config: dict) -> str | None:
    for value in config.values():
        if isinstance(value, str) and value.startswith("arn:aws:"):
            parts = value.split(":")
            if len(parts) > 4 and parts[4].isdigit():
                return parts[4]
    account_id = config.get("accountId")
    return account_id if isinstance(account_id, str) and account_id else None

def _fill_missing_config_defaults(config: dict) -> dict:
    if not config.get("projectName"):
        config["projectName"] = "agentcore"

    if not config.get("region"):
        gateway_region = config.get("agentcore_websearch_gateway_region")
        config["region"] = gateway_region if isinstance(gateway_region, str) and gateway_region else "us-west-2"

    if not config.get("accountId"):
        account_id = _account_id_from_config(config)
        if account_id:
            config["accountId"] = account_id
        else:
            try:
                session = boto3.Session()
                if not config.get("region"):
                    config["region"] = session.region_name or config["region"]
                sts = boto3.client("sts", region_name=config["region"])
                config["accountId"] = sts.get_caller_identity()["Account"]
            except Exception as e:
                logger.warning("Could not resolve accountId from AWS: %s", e)
                config.setdefault("accountId", "000000000000")
    return config

def load_config():
    # Application-layer config loader: fills app defaults via
    # _fill_missing_config_defaults (accountId, region, projectName).
    # JSON file read pattern is shared with runtime_agent/strands/config_loader.py,
    # but this loader stays distinct to avoid import-path/circular-import risk.
    config: dict = {}
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise ValueError("config.json must contain a JSON object")
        config = _fill_missing_config_defaults(loaded)
    except Exception as e:
        logger.error(f"Error loading config: {e}")
        config = _fill_missing_config_defaults({})
    return config


def load_favorite_tools() -> dict[str, list[str]]:
    fallback = {"MCP": [], "SKILL": []}
    try:
        with open(favorite_tools_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        logger.warning("favorite_tools.json not found: %s", favorite_tools_path)
        return fallback
    except Exception as e:
        logger.warning("Failed to load favorite_tools.json: %s", e)
        return fallback

    if not isinstance(data, dict):
        return fallback

    favorites: dict[str, list[str]] = {}
    for key in ("MCP", "SKILL"):
        values = data.get(key, [])
        if isinstance(values, list):
            favorites[key] = [v for v in values if isinstance(v, str) and v.strip()]
        else:
            favorites[key] = []
    return favorites


def get_initial_tool_defaults() -> tuple[list[str], list[str]]:
    favorite_tools = load_favorite_tools()
    default_skills = favorite_tools.get("SKILL") or []
    default_mcp_servers = _normalize_mcp_list(favorite_tools.get("MCP") or [])
    return default_skills, default_mcp_servers


def get_user_tool_defaults(user_id: str | None) -> tuple[list[str], list[str]]:
    """Per-user skill/MCP defaults from settings.json, else favorite_tools.json."""
    fav_skills, fav_mcp = get_initial_tool_defaults()
    settings = load_user_settings(user_id)
    skills = settings.get("skills")
    mcp_servers = settings.get("mcp_servers")
    return (
        list(skills) if isinstance(skills, list) else fav_skills,
        list(mcp_servers) if isinstance(mcp_servers, list) else fav_mcp,
    )


def save_user_tool_defaults(
    user_id: str | None,
    *,
    skills: list[str] | None = None,
    mcp_servers: list[str] | None = None,
) -> dict[str, object]:
    """Persist the user's last skill/MCP selection into settings.json."""
    updates: dict[str, object] = {}
    if skills is not None:
        updates["skills"] = skills
    if mcp_servers is not None:
        updates["mcp_servers"] = mcp_servers
    if not updates:
        return load_user_settings(user_id)
    return save_user_settings(user_id, **updates)


def get_user_task_feature_flags(user_id: str | None) -> dict[str, bool]:
    """Per-user Guardrail / Memory defaults (all-tasks scope)."""
    settings = load_user_settings(user_id)
    return {
        "guardrail_enabled": bool(settings.get("guardrail_enabled", False)),
        "memory_enabled": bool(settings.get("memory_enabled", True)),
    }


def get_user_preferred_model(user_id: str | None) -> str | None:
    """Per-user model preference shared across all tasks, if saved."""
    settings = load_user_settings(user_id)
    raw = settings.get("model_name")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def save_user_task_feature_flags(
    user_id: str | None,
    *,
    guardrail_enabled: bool | None = None,
    memory_enabled: bool | None = None,
    model_name: str | None = None,
) -> dict[str, object]:
    """Persist shared task settings so new tasks inherit them."""
    updates: dict[str, object] = {}
    if guardrail_enabled is not None:
        updates["guardrail_enabled"] = guardrail_enabled
    if memory_enabled is not None:
        updates["memory_enabled"] = memory_enabled
    if model_name is not None and str(model_name).strip():
        updates["model_name"] = str(model_name).strip()
    if not updates:
        return load_user_settings(user_id)
    return save_user_settings(user_id, **updates)

config = load_config()

bedrock_region = config['region']
projectName = config['projectName']
accountId = config['accountId']

s3_bucket = config.get('s3_bucket')
s3_prefix = "docs"
s3_image_prefix = "images"
sharing_url = config.get('sharing_url', '')
knowledge_base_id = config.get('knowledge_base_id')
data_source_id = config.get('data_source_id')


def get_contents_type(file_name: str) -> str:
    lower = file_name.lower()
    if lower.endswith((".jpg", ".jpeg")):
        content_type = "image/jpeg"
    elif lower.endswith(".png"):
        content_type = "image/png"
    elif lower.endswith(".webp"):
        content_type = "image/webp"
    elif lower.endswith(".gif"):
        content_type = "image/gif"
    elif lower.endswith(".pdf"):
        content_type = "application/pdf"
    elif lower.endswith(".txt"):
        content_type = "text/plain"
    elif lower.endswith(".csv"):
        content_type = "text/csv"
    elif lower.endswith((".ppt", ".pptx")):
        content_type = "application/vnd.ms-powerpoint"
    elif lower.endswith((".doc", ".docx")):
        content_type = "application/msword"
    elif lower.endswith(".xls"):
        content_type = "application/vnd.ms-excel"
    elif lower.endswith(".py"):
        content_type = "text/x-python"
    elif lower.endswith(".js"):
        content_type = "application/javascript"
    elif lower.endswith(".md"):
        content_type = "text/markdown"
    elif lower.endswith((".html", ".htm")):
        content_type = "text/html; charset=utf-8"
    else:
        content_type = "no info"
    return content_type


def _sanitize_s3_user_segment(user_id: str | None) -> str | None:
    """Return a safe single path segment for per-user S3 folders, or None.

    Email logins use the local-part only (``user@domain`` → ``user``).
    """
    if not user_id:
        return None
    segment = str(user_id).strip()
    segment = (
        segment.replace("/", "_").replace("\\", "_").replace("..", "_")
    )
    return segment or None



def upload_to_s3(
    file_bytes: bytes,
    file_name: str,
    user_id: str | None = None,
) -> dict | None:
    """Upload a file to S3 under docs/ (or images/) and return upload metadata.

    When ``user_id`` is provided, the object key becomes
    ``{prefix}/{user_id}/{file_name}`` so each user has a separate folder.
    """
    if not s3_bucket:
        logger.error("s3_bucket is not configured")
        return None

    try:
        s3_client = boto3.client(
            service_name="s3",
            region_name=bedrock_region,
            config=Config(retries={"max_attempts": 5, "mode": "standard"}),
        )
        content_type = get_contents_type(file_name)
        logger.info("content_type: %s", content_type)

        if content_type.startswith("image/"):
            prefix = s3_image_prefix
        else:
            prefix = s3_prefix

        user_segment = _sanitize_s3_user_segment(user_id)
        if user_segment:
            s3_key = f"{prefix}/{user_segment}/{file_name}"
            relative_url_path = f"{prefix}/{parse.quote(user_segment)}/{parse.quote(file_name)}"
        else:
            s3_key = f"{prefix}/{file_name}"
            relative_url_path = f"{prefix}/{parse.quote(file_name)}"
        user_meta = {"content_type": content_type}

        put_params = {
            "Bucket": s3_bucket,
            "Key": s3_key,
            "Metadata": user_meta,
            "Body": file_bytes,
        }
        if content_type != "no info":
            put_params["ContentType"] = content_type
        if content_type == "application/pdf":
            put_params["ContentDisposition"] = "inline"

        response = s3_client.put_object(**put_params)
        logger.info("upload response: %s", response)

        url = None
        if sharing_url:
            url = f"{sharing_url.rstrip('/')}/{relative_url_path}"

        return {
            "file_name": file_name,
            "s3_key": s3_key,
            "content_type": content_type,
            "url": url,
        }
    except Exception:
        logger.error("Error uploading to S3: %s", traceback.format_exc())
        return None


def rag_docs_s3_key(file_name: str, user_id: str | None = None) -> str:
    """Build ``docs/{user}/{file}`` key used by Knowledge Base ingest."""
    safe_name = os.path.basename(file_name or "").strip() or "upload.bin"
    user_segment = _sanitize_s3_user_segment(user_id)
    if user_segment:
        return f"{s3_prefix}/{user_segment}/{safe_name}"
    return f"{s3_prefix}/{safe_name}"


def rag_docs_public_url(file_name: str, user_id: str | None = None) -> str | None:
    """CloudFront/sharing URL for a docs/ object, if configured."""
    if not sharing_url:
        return None
    safe_name = os.path.basename(file_name or "").strip() or "upload.bin"
    user_segment = _sanitize_s3_user_segment(user_id)
    if user_segment:
        relative = f"{s3_prefix}/{parse.quote(user_segment)}/{parse.quote(safe_name)}"
    else:
        relative = f"{s3_prefix}/{parse.quote(safe_name)}"
    return f"{sharing_url.rstrip('/')}/{relative}"


def generate_rag_upload_presigned_put(
    file_name: str,
    user_id: str | None = None,
    *,
    expires_in: int = 900,
) -> dict | None:
    """Return a browser-usable presigned PUT URL for RAG docs uploads.

    Only ``Content-Type`` is signed (same as Load-files) so browser PUT
    matches CORS/signature.
    """
    if not s3_bucket:
        logger.error("s3_bucket is not configured")
        return None

    safe_name = os.path.basename(file_name or "").strip() or "upload.bin"
    s3_key = rag_docs_s3_key(safe_name, user_id=user_id)
    content_type = _session_upload_content_type(safe_name)
    headers = {"Content-Type": content_type}
    params: dict = {
        "Bucket": s3_bucket,
        "Key": s3_key,
        "ContentType": content_type,
    }

    try:
        with _without_env_proxies():
            s3_client = _s3_client_for_presign()
            upload_url = s3_client.generate_presigned_url(
                ClientMethod="put_object",
                Params=params,
                ExpiresIn=max(60, int(expires_in)),
                HttpMethod="PUT",
            )
        logger.info(
            "rag upload presign key=%s host=%s",
            s3_key,
            parse.urlparse(upload_url).netloc,
        )
        return {
            "file_name": safe_name,
            "s3_key": s3_key,
            "content_type": content_type,
            "upload_url": upload_url,
            "headers": headers,
            "expires_in": max(60, int(expires_in)),
            "url": rag_docs_public_url(safe_name, user_id=user_id),
        }
    except Exception:
        logger.error(
            "Error generating rag upload presign: %s", traceback.format_exc()
        )
        return None


def _s3_client_for_presign():
    """S3 client for browser-safe regional, virtual-hosted presigned URLs.

    Global ``*.s3.amazonaws.com`` hosts often 307-redirect to the region
    endpoint; browsers then fail the signed PUT (403/CORS) and our API never
    sees ``/complete``. Prefer virtual-hosted
    ``https://{bucket}.s3.{region}.amazonaws.com/...`` via SigV4 + regional
    endpoint so the browser PUT never follows a TemporaryRedirect.
    """
    from botocore.config import Config

    region = bedrock_region or "us-west-2"
    return boto3.client(
        service_name="s3",
        region_name=region,
        endpoint_url=f"https://s3.{region}.amazonaws.com",
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "virtual"},
        ),
    )


def session_upload_s3_key(file_name: str, user_id: str | None = None) -> str:
    """Build ``users/{sid}/{user}/upload/{file}`` object key."""
    segment = _sanitize_s3_user_segment(user_id) or "default"
    safe_name = nfc_filename(file_name, default="upload.bin")
    return session_object_key(segment, "upload", safe_name)


def _session_upload_content_type(file_name: str) -> str:
    """Content-Type for session uploads; never returns ``no info``."""
    content_type = get_contents_type(file_name)
    if content_type == "no info":
        return "application/octet-stream"
    return content_type


def upload_to_session_upload(
    file_bytes: bytes,
    file_name: str,
    user_id: str | None = None,
) -> dict | None:
    """Upload a chat Load-files attachment under users/{sid}/{user}/upload/.

    AgentCore Runtime mounts ``users/{sid}/`` at ``/mnt/workspace``, so the
    object is visible to the agent as
    ``/mnt/workspace/{user}/upload/{file_name}``.
    """
    if not s3_bucket:
        logger.error("s3_bucket is not configured")
        return None

    safe_name = os.path.basename(file_name or "").strip() or "upload.bin"
    s3_key = session_upload_s3_key(safe_name, user_id=user_id)
    content_type = _session_upload_content_type(safe_name)

    try:
        with _without_env_proxies():
            s3_client = boto3.client(service_name="s3", region_name=bedrock_region)
            put_params: dict = {
                "Bucket": s3_bucket,
                "Key": s3_key,
                "Body": file_bytes,
                "Metadata": {"content_type": content_type},
                "ContentType": content_type,
            }
            if content_type == "application/pdf":
                put_params["ContentDisposition"] = "inline"
            response = s3_client.put_object(**put_params)
            logger.info(
                "session upload response user=%s key=%s: %s",
                _sanitize_s3_user_segment(user_id) or "default",
                s3_key,
                response,
            )

        return {
            "file_name": safe_name,
            "s3_key": s3_key,
            "content_type": content_type,
        }
    except Exception:
        logger.error("Error uploading to session storage: %s", traceback.format_exc())
        return None


def generate_session_upload_presigned_put(
    file_name: str,
    user_id: str | None = None,
    *,
    expires_in: int = 900,
) -> dict | None:
    """Return a browser-usable presigned PUT URL for Load-files uploads.

    The client must PUT the raw body with the returned ``headers`` (especially
    ``Content-Type``) so the signature matches.

    Only ``Content-Type`` is signed — extra headers (e.g. Content-Disposition)
    often break browser CORS/signature for direct PUT.
    """
    if not s3_bucket:
        logger.error("s3_bucket is not configured")
        return None

    safe_name = os.path.basename(file_name or "").strip() or "upload.bin"
    s3_key = session_upload_s3_key(safe_name, user_id=user_id)
    content_type = _session_upload_content_type(safe_name)
    headers = {"Content-Type": content_type}
    params: dict = {
        "Bucket": s3_bucket,
        "Key": s3_key,
        "ContentType": content_type,
    }

    try:
        with _without_env_proxies():
            s3_client = _s3_client_for_presign()
            upload_url = s3_client.generate_presigned_url(
                ClientMethod="put_object",
                Params=params,
                ExpiresIn=max(60, int(expires_in)),
                HttpMethod="PUT",
            )
        logger.info(
            "session upload presign key=%s host=%s",
            s3_key,
            parse.urlparse(upload_url).netloc,
        )
        return {
            "file_name": safe_name,
            "s3_key": s3_key,
            "content_type": content_type,
            "upload_url": upload_url,
            "headers": headers,
            "expires_in": max(60, int(expires_in)),
        }
    except Exception:
        logger.error(
            "Error generating session upload presign: %s", traceback.format_exc()
        )
        return None


def download_s3_object_to_path(s3_key: str, dest_path: str) -> int:
    """Download an S3 object to ``dest_path`` (streamed to disk). Return size."""
    if not s3_bucket or not s3_key:
        raise ValueError("s3_bucket/s3_key required")
    parent = os.path.dirname(dest_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with _without_env_proxies():
        s3_client = boto3.client(service_name="s3", region_name=bedrock_region)
        s3_client.download_file(s3_bucket, s3_key, dest_path)
    size = os.path.getsize(dest_path) if os.path.isfile(dest_path) else 0
    logger.info("downloaded s3://%s/%s → %s (%s bytes)", s3_bucket, s3_key, dest_path, size)
    return size


def head_session_upload_object(s3_key: str) -> dict | None:
    """HEAD an object; return ``{content_length, content_type}`` or None.

    Tries the NFC and NFD spellings so a Mac-placed object is found from an
    NFC key.
    """
    if not s3_bucket or not s3_key:
        return None
    unicode_paths = _load_unicode_paths()
    keys = unicode_paths.path_spellings(s3_key)
    last_error = ""
    for key in keys:
        try:
            with _without_env_proxies():
                s3_client = _s3_client_for_presign()
                response = s3_client.head_object(Bucket=s3_bucket, Key=key)
            return {
                "content_length": int(response.get("ContentLength") or 0),
                "content_type": response.get("ContentType"),
            }
        except Exception:
            last_error = traceback.format_exc()
    logger.error("Error head_object keys=%s: %s", keys, last_error)
    return None


def wait_for_workspace_file(
    workspace_path: str,
    *,
    expected_size: int | None = None,
    timeout_sec: float = 90.0,
    interval_sec: float = 0.5,
) -> bool:
    """Poll until ``workspace_path`` is visible on the workspace mount.

    Returns True when the file exists (and optionally matches ``expected_size``).
    If ``/mnt/workspace`` is not mounted in this process, returns False immediately
    after a debug log — the AgentCore Runtime mount will still catch up later.
    """
    import time

    path = (workspace_path or "").strip()
    if not path:
        return False

    if not os.path.isdir("/mnt/workspace"):
        logger.info(
            "skip workspace wait: /mnt/workspace not mounted here (path=%s)",
            path,
        )
        return False

    unicode_paths = _load_unicode_paths()
    candidates = unicode_paths.path_spellings(path) or [path]
    deadline = time.monotonic() + max(0.0, timeout_sec)
    last_size: int | None = None
    while True:
        for cand in candidates:
            try:
                found = unicode_paths.resolve_existing_path(cand)
                if not os.path.isfile(found):
                    continue
                size = os.path.getsize(found)
                last_size = size
                if expected_size is None or size == expected_size:
                    logger.info(
                        "workspace file ready: %s (%s bytes)",
                        found,
                        size,
                    )
                    return True
            except OSError:
                pass

        if time.monotonic() >= deadline:
            logger.warning(
                "workspace file not visible after %.1fs: %s (last_size=%s expected=%s)",
                timeout_sec,
                path,
                last_size,
                expected_size,
            )
            return False
        time.sleep(max(0.05, interval_sec))


ACTIVE_INGESTION_STATUSES = ("STARTING", "IN_PROGRESS")


def _bedrock_agent_client():
    return boto3.client(
        service_name="bedrock-agent",
        region_name=bedrock_region,
    )


def get_active_ingestion_job() -> dict | None:
    """Return an in-flight ingestion job if Knowledge Base sync is already running."""
    if not knowledge_base_id or not data_source_id:
        logger.error("knowledge_base_id or data_source_id is not configured")
        return None

    try:
        bedrock_client = _bedrock_agent_client()
        # Single call with all active statuses (EQ values list = match any).
        response = bedrock_client.list_ingestion_jobs(
            knowledgeBaseId=knowledge_base_id,
            dataSourceId=data_source_id,
            filters=[
                {
                    "attribute": "STATUS",
                    "operator": "EQ",
                    "values": list(ACTIVE_INGESTION_STATUSES),
                }
            ],
            maxResults=1,
            sortBy={
                "attribute": "STARTED_AT",
                "order": "DESCENDING",
            },
        )
        summaries = response.get("ingestionJobSummaries") or []
        if not summaries:
            return None
        job = summaries[0]
        logger.info("Active ingestion job found: %s", job)
        return {
            "ingestion_job_id": job.get("ingestionJobId"),
            "status": job.get("status"),
            "started_at": str(job["startedAt"]) if job.get("startedAt") else None,
        }
    except Exception:
        logger.error("Error listing ingestion jobs: %s", traceback.format_exc())
        raise


def sync_data_source() -> dict | None:
    """Start a Knowledge Base ingestion job for the configured data source."""
    if not knowledge_base_id or not data_source_id:
        logger.error("knowledge_base_id or data_source_id is not configured")
        return None

    try:
        bedrock_client = _bedrock_agent_client()
        response = bedrock_client.start_ingestion_job(
            knowledgeBaseId=knowledge_base_id,
            dataSourceId=data_source_id,
        )
        logger.info("start_ingestion_job response: %s", response)
        job = response.get("ingestionJob", {})
        return {
            "ingestion_job_id": job.get("ingestionJobId"),
            "status": job.get("status"),
        }
    except Exception:
        logger.error("Error syncing data source: %s", traceback.format_exc())
        return None
