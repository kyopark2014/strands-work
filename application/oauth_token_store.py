"""Per-user OAuth token storage (Notion / Google Drive / Canva) in DynamoDB.

Tokens used to live as JSON files under the shared session-storage mount, which
every user's code-executing agent can read and write. They now live in a table
only the ECS task role can reach (the AgentCore runtime role has no access).

Legacy files are migrated lazily on first read: the record is copied into the
table and the file is deleted.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Optional

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger("oauth_token_store")

_local = threading.local()
_ready_lock = threading.Lock()
_ready = False


def _app_config() -> dict[str, Any]:
    try:
        from application import utils

        cfg = utils.load_config()
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def table_name() -> str:
    explicit = (os.environ.get("OAUTH_TOKENS_TABLE") or "").strip()
    if explicit:
        return explicit
    project = (os.environ.get("TASK_DB_PROJECT") or "").strip()
    if not project:
        name = _app_config().get("projectName")
        project = name.strip() if isinstance(name, str) and name.strip() else "agentic-work"
    return f"{project}-oauth-tokens"


def table_spec() -> dict[str, Any]:
    return {
        "TableName": table_name(),
        "AttributeDefinitions": [
            {"AttributeName": "user_id", "AttributeType": "S"},
            {"AttributeName": "provider", "AttributeType": "S"},
        ],
        "KeySchema": [
            {"AttributeName": "user_id", "KeyType": "HASH"},
            {"AttributeName": "provider", "KeyType": "RANGE"},
        ],
        "BillingMode": "PAY_PER_REQUEST",
    }


def _endpoint_url() -> Optional[str]:
    return (os.environ.get("DYNAMODB_ENDPOINT_URL") or "").strip() or None


def _resource():
    res = getattr(_local, "resource", None)
    if res is None:
        region = (
            os.environ.get("AWS_REGION")
            or os.environ.get("AWS_DEFAULT_REGION")
            or str(_app_config().get("region") or "").strip()
            or "us-west-2"
        )
        kwargs: dict[str, Any] = {"region_name": region}
        endpoint = _endpoint_url()
        if endpoint:
            kwargs["endpoint_url"] = endpoint
            if not os.environ.get("AWS_ACCESS_KEY_ID"):
                kwargs["aws_access_key_id"] = "local"
                kwargs["aws_secret_access_key"] = "local"
        res = boto3.resource("dynamodb", **kwargs)
        _local.resource = res
    return res


def _ensure_table() -> None:
    """Create the table for DynamoDB Local / TASK_STORE_AUTO_CREATE; else no-op."""
    global _ready
    if _ready:
        return
    with _ready_lock:
        if _ready:
            return
        auto = bool(_endpoint_url()) or os.environ.get(
            "TASK_STORE_AUTO_CREATE", ""
        ).strip().lower() in {"1", "true", "yes", "on"}
        if auto:
            client = _resource().meta.client
            try:
                client.describe_table(TableName=table_name())
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                    raise
                try:
                    client.create_table(**table_spec())
                    client.get_waiter("table_exists").wait(TableName=table_name())
                except ClientError as create_exc:
                    if create_exc.response["Error"]["Code"] != "ResourceInUseException":
                        raise
        _ready = True


def _table():
    _ensure_table()
    return _resource().Table(table_name())


def _key(user_id: str, provider: str) -> dict[str, str]:
    uid = (user_id or "").strip()
    prov = (provider or "").strip()
    if not uid or not prov:
        raise ValueError("user_id and provider are required")
    if uid.startswith("pending#"):
        # Reserved for in-flight authorization state (see put_pending).
        raise ValueError("invalid user_id")
    return {"user_id": uid, "provider": prov}


def get(user_id: str, provider: str) -> Optional[dict[str, Any]]:
    item = _table().get_item(Key=_key(user_id, provider), ConsistentRead=True).get("Item")
    if not item:
        return None
    try:
        data = json.loads(item.get("data") or "{}")
    except json.JSONDecodeError:
        logger.warning("Corrupt %s token record for %s", provider, user_id)
        return None
    return data if isinstance(data, dict) else None


def put(user_id: str, provider: str, data: dict[str, Any]) -> None:
    _table().put_item(
        Item={
            **_key(user_id, provider),
            "data": json.dumps(data, ensure_ascii=False),
            "updated_at": int(time.time()),
        }
    )


def delete(user_id: str, provider: str) -> None:
    _table().delete_item(Key=_key(user_id, provider))


def migrate_legacy_file(user_id: str, provider: str, path: str) -> Optional[dict[str, Any]]:
    """Move a legacy token file into the table; return its record (or None).

    The file is removed only after the table write succeeded, so a failure
    leaves the old file in place for the next attempt.
    """
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read legacy %s token file %s: %s", provider, path, exc)
        return None
    if not isinstance(raw, dict):
        return None
    if (raw.get("access_token") or "").strip():
        put(user_id, provider, raw)
        logger.info("Migrated %s token for %s into DynamoDB", provider, user_id)
    try:
        os.remove(path)
    except OSError as exc:
        logger.warning("Could not remove legacy token file %s: %s", path, exc)
    return raw if (raw.get("access_token") or "").strip() else None


# ----------------------------------------------------------------- pending state
# An in-flight authorization (PKCE verifier, redirect uri, user) is stored under
# provider ``pending#<provider>`` and the state value as the sort suffix, in the
# same table. It is single use and short lived.

def _pending_key(provider: str, state: str) -> dict[str, str]:
    st = (state or "").strip()
    if not st:
        raise ValueError("state is required")
    return {"user_id": f"pending#{st}", "provider": (provider or "").strip()}


def put_pending(provider: str, state: str, data: dict[str, Any]) -> None:
    _table().put_item(
        Item={
            **_pending_key(provider, state),
            "data": json.dumps(data, ensure_ascii=False),
            "updated_at": int(time.time()),
            # DynamoDB TTL attribute (enable TTL on this attribute to auto-expire).
            "expires_at": int(time.time()) + 3600,
        }
    )


def pop_pending(provider: str, state: str) -> Optional[dict[str, Any]]:
    """Return and delete a pending record atomically (single use)."""
    try:
        resp = _table().delete_item(
            Key=_pending_key(provider, state), ReturnValues="ALL_OLD"
        )
    except ValueError:
        return None
    item = resp.get("Attributes")
    if not item:
        return None
    try:
        data = json.loads(item.get("data") or "{}")
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
