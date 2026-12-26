"""In-process ``recall_memory`` tool (replaces the memory stdio MCP server).

The stdio server was a separate Python process that re-imported boto3 /
bedrock_agentcore on every spawn. As a Strands ``@tool`` it runs inside the agent
process. The user is never a tool argument: it is read from ``chat.user_id``, which
the authenticated invocation payload sets, and ``mcp_memory`` fails closed without it.
"""

import logging
from typing import Any, Dict, Optional

from strands import tool

logger = logging.getLogger("strands-agent")


@tool
def recall_memory(
    action: str,
    query: Optional[str] = None,
    memory_record_id: Optional[str] = None,
    max_results: Optional[int] = 4,
    next_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Look up the user's long-term memories and profile BEFORE answering personal questions.

    Call this whenever the answer depends on stored personal context, for example
    home/office address, commute, preferred transport, schedule, diet, brands, or
    anything the user previously shared (Korean: 집, 회사, 통근, 선호, 주소, 프로필).
    Do NOT guess personal facts. Prefer retrieve first; use list if retrieve is empty.

    Args:
        action: One of "retrieve" (semantic search, default), "list", "get".
        query: Search text; required for retrieve.
        memory_record_id: Required for get.
        max_results: Result cap (default: 4).
        next_token: Optional pagination token.

    Returns:
        Dict with matching memory content or operation status.
    """
    import chat
    import mcp_memory

    return mcp_memory.recall_memory(
        action, query, memory_record_id, max_results, next_token, user_id=chat.user_id
    )
