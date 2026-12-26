import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

import pytest

import chat
import mcp_memory
import strands_agent
from tools import memory_recall


def _names(tools):
    return [getattr(t, "tool_name", getattr(t, "__name__", "")) for t in tools]


def test_tool_schema_has_no_user_argument():
    props = set(memory_recall.recall_memory.tool_spec["inputSchema"]["json"]["properties"])
    assert props == {"action", "query", "memory_record_id", "max_results", "next_token"}


def test_user_comes_from_chat_not_arguments(monkeypatch):
    seen = {}

    def fake(action, query, rid, max_results, next_token, user_id=None):
        seen["user_id"] = user_id
        return {"status": "success"}

    monkeypatch.setattr(mcp_memory, "recall_memory", fake)
    monkeypatch.setattr(chat, "user_id", "alice@example.com")
    out = memory_recall.recall_memory(action="retrieve", query="집")
    assert out == {"status": "success"}
    assert seen["user_id"] == "alice@example.com"


@pytest.mark.parametrize("uid", ["", "default", "agent", "  "])
def test_unauthenticated_user_is_refused(monkeypatch, uid):
    called = []
    monkeypatch.setattr(
        mcp_memory.agentcore_memory, "load_memory_variables", lambda u: called.append(u)
    )
    monkeypatch.delenv("AGENTCORE_USER_ID", raising=False)
    out = mcp_memory.recall_memory("retrieve", "x", None, 4, None, uid)
    assert out["status"] == "error"
    assert called == []


def test_registered_only_when_toggle_on(monkeypatch):
    monkeypatch.setattr(strands_agent.mcp_manager, "is_client_failed", lambda *_: True, raising=False)
    monkeypatch.setattr(chat, "memory_enabled", False)
    off = _names(strands_agent.update_tools([], []))
    monkeypatch.setattr(chat, "memory_enabled", True)
    on = _names(strands_agent.update_tools([], []))
    assert "recall_memory" not in off
    assert on.count("recall_memory") == 1


def test_guidance_follows_toggle(monkeypatch):
    monkeypatch.setattr(chat, "memory_enabled", True)
    on = strands_agent.append_tool_guidance_to_prompt("base", [])
    monkeypatch.setattr(chat, "memory_enabled", False)
    off = strands_agent.append_tool_guidance_to_prompt("base", [])
    assert "recall_memory" in on
    assert "recall_memory" not in off
    assert off == "base"
    assert "recall_memory" not in strands_agent.BASE_SYSTEM_PROMPT


def test_agent_cache_key_includes_toggle(monkeypatch):
    monkeypatch.setattr(chat, "memory_enabled", True)
    monkeypatch.setattr(strands_agent, "selected_memory_enabled", False)
    assert strands_agent._agent_configuration_changed(
        strands_agent.selected_strands_tools,
        strands_agent.selected_mcp_servers,
        strands_agent.selected_skill_list,
        strands_agent.selected_skill_mode,
        strands_agent.selected_session_id,
    )
