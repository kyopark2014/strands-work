import boto3
from botocore.config import Config
import json
import logging
import sys

try:
    from application.agentcore_runtime import (
        bedrock_region,
        load_agentcore_config,
        projectName,
        runtime_session_id_for,
        workspace_session_id,
    )
    from application.agentcore_sse import (
        _finalize_agent_result,
        _process_strands_sse_event,
        add_notification,
        normalize_bedrock_message_content,
        tool_info_list,
        tool_name_list,
        tool_result_list,
        tool_slot_update,
        update_streaming_result,
    )
    from application.tool_result_parsers import get_tool_info
except ImportError:
    from agentcore_runtime import (
        bedrock_region,
        load_agentcore_config,
        projectName,
        runtime_session_id_for,
        workspace_session_id,
    )
    from agentcore_sse import (
        _finalize_agent_result,
        _process_strands_sse_event,
        add_notification,
        normalize_bedrock_message_content,
        tool_info_list,
        tool_name_list,
        tool_result_list,
        tool_slot_update,
        update_streaming_result,
    )
    from tool_result_parsers import get_tool_info

logging.basicConfig(
    level=logging.INFO,  # Default to INFO level
    format='%(filename)s:%(lineno)d | %(message)s',
    handlers=[
        logging.StreamHandler(sys.stderr)
    ]
)
logger = logging.getLogger("agentcore_client")

# Re-export public helpers used by other modules / callers.
__all__ = [
    "AgentCoreService",
    "run_agent",
    "load_agentcore_config",
    "runtime_session_id_for",
    "get_tool_info",
    "add_notification",
    "update_streaming_result",
    "tool_slot_update",
    "normalize_bedrock_message_content",
]


# AgentCore SSE streams can run for several minutes (tool use / long answers).
AGENTCORE_READ_TIMEOUT_SECONDS = 1200  # SSE gaps while agent runs tools / long LLM turns
# TCP connect to the AgentCore control plane should fail fast if the endpoint is unreachable.
AGENTCORE_CONNECT_TIMEOUT_SECONDS = 60
# Standard-mode retries for transient AgentCore API errors (throttling / brief outages).
AGENTCORE_MAX_ATTEMPTS = 3


class AgentCoreService:
    """Orchestrates AgentCore runtime resolution, invoke, and stream processing."""

    def __init__(self, region: str | None = None):
        self.region = region or bedrock_region

    def create_runtime_client(self):
        boto_config = Config(
            read_timeout=AGENTCORE_READ_TIMEOUT_SECONDS,
            connect_timeout=AGENTCORE_CONNECT_TIMEOUT_SECONDS,
            retries={"mode": "standard", "max_attempts": AGENTCORE_MAX_ATTEMPTS},
        )
        return boto3.client(
            "bedrock-agentcore",
            region_name=self.region,
            config=boto_config,
        )

    def resolve_runtime_arn(self, agent_type: str = "strands") -> str | None:
        runtime_name = projectName.replace("-", "_") + "_" + agent_type
        return load_agentcore_config(runtime_name, agent_type=agent_type)

    @staticmethod
    def _schedule_token(user_id, task_id) -> str:
        """Per-user token for the my-schedule skill (never the shared HMAC)."""
        try:
            from application import schedule_auth

            return schedule_auth.mint_user_token(user_id, task_id or "")
        except Exception as exc:
            logger.warning("schedule token not minted: %s", exc)
            return ""

    @staticmethod
    def _workspace_session_id(user_id) -> str:
        """Per-user AgentCore session; its id scopes the runtime's S3 mount."""
        return workspace_session_id(user_id)

    def build_payload(
        self,
        *,
        prompt,
        user_id,
        mcp_servers,
        model_name,
        runtime_session_id,
        skill_list=None,
        strands_tools=None,
        guardrail_enabled=None,
        memory_enabled=None,
        files=None,
        task_id=None,
        notion_access_token=None,
    ) -> str:
        # The runtime mounts only users/{sid}/, so it cannot read the ECS-side
        # ``{user}/settings.json``; send the flag it needs in the payload.
        try:
            try:
                from application import utils as _utils
            except ImportError:
                import utils as _utils  # type: ignore

            knowledge_graph_enabled = _utils.is_knowledge_graph_enabled(user_id)
        except Exception:
            knowledge_graph_enabled = True
        return json.dumps(
            {
                "prompt": prompt,
                "knowledge_graph_enabled": bool(knowledge_graph_enabled),
                "mcp_servers": mcp_servers,
                "model_name": model_name,
                "user_id": user_id,
                "runtime_session_id": runtime_session_id,
                "skill_list": skill_list or [],
                "strands_tools": strands_tools or [],
                "guardrail_enabled": (
                    bool(guardrail_enabled) if guardrail_enabled is not None else True
                ),
                "memory_enabled": (
                    bool(memory_enabled) if memory_enabled is not None else True
                ),
                "task_id": task_id or "",
                "schedule_token": self._schedule_token(user_id, task_id),
                "files": files or [],
                "notion_access_token": notion_access_token or "",
            }
        )

    def process_event_stream(
        self,
        response,
        notification_queue,
        stream_state: dict,
        cancel_ids: list[str] | None = None,
    ) -> None:
        if "text/event-stream" not in response.get("contentType", ""):
            return

        cancel_ids = [cid for cid in (cancel_ids or []) if cid]
        # Small chunk size (bytes) keeps SSE lines responsive without large buffering.
        for line in response["response"].iter_lines(chunk_size=10):
            if cancel_ids:
                from application import run_cancel
                if any(run_cancel.is_cancelled(cid) for cid in cancel_ids):
                    stream_state["cancelled"] = True
                    logger.info(
                        "Cancel detected; stopping AgentCore stream consume (%s)",
                        cancel_ids,
                    )
                    try:
                        response["response"].close()
                    except Exception:
                        pass
                    break
            line = line.decode("utf-8")
            if line:
                print(f"-> {line}")

            if not line.startswith("data: "):
                continue

            data = line[6:].strip()
            # Do not dedupe by payload string: stream text deltas like
            # {"data": " "} / {"data": "니다."} legitimately repeat in one turn.
            if not data:
                continue

            try:
                data_json = json.loads(data)
                _process_strands_sse_event(data_json, notification_queue, stream_state)
            except json.JSONDecodeError:
                logger.info(f"Not JSON: {data}")
            except Exception as e:
                logger.error(f"Error processing data: {e}")
                break

    def run(
        self,
        prompt,
        user_id,
        mcp_servers,
        model_name,
        runtime_session_id,
        notification_queue=None,
        skill_list=None,
        strands_tools=None,
        guardrail_enabled=None,
        memory_enabled=None,
        files=None,
        task_id=None,
        notion_access_token=None,
    ):
        tool_info_list.clear()
        tool_result_list.clear()
        tool_name_list.clear()
        if notification_queue is not None:
            notification_queue.reset()

        references = []
        image_url = []

        logger.info(f"user_id: {user_id}")

        payload = self.build_payload(
            prompt=prompt,
            user_id=user_id,
            mcp_servers=mcp_servers,
            model_name=model_name,
            runtime_session_id=runtime_session_id,
            skill_list=skill_list,
            strands_tools=strands_tools,
            guardrail_enabled=guardrail_enabled,
            memory_enabled=memory_enabled,
            files=files,
            task_id=task_id,
            notion_access_token=notion_access_token,
        )

        agent_runtime_arn = self.resolve_runtime_arn("strands")
        print(f"agent_runtime_arn: {agent_runtime_arn}")
        logger.info(f"agent_runtime_arn: {agent_runtime_arn}")
        try:
            payload_log = json.loads(payload)
            if payload_log.get("notion_access_token"):
                payload_log["notion_access_token"] = "***"
            logger.info(f"Payload: {json.dumps(payload_log, ensure_ascii=False)}")
        except Exception:
            logger.info("Payload built (log masked)")

        if agent_runtime_arn is None:
            logger.error("agent_runtime_arn is not found")
            return "Error: agent_runtime_arn is not found", []

        try:
            agent_core_client = self.create_runtime_client()
            logger.info(f"runtime_session_id: {runtime_session_id}")
            # Header = per-user workspace session (scopes the runtime's
            # s3BucketMount prefix); payload ``runtime_session_id`` = the task's
            # conversation id (Strands session, cancel flag).
            workspace_sid = self._workspace_session_id(user_id)
            logger.info(f"workspace session (header): {workspace_sid}")
            response = agent_core_client.invoke_agent_runtime(
                agentRuntimeArn=agent_runtime_arn,
                runtimeSessionId=workspace_sid,
                payload=payload,
                qualifier="DEFAULT",  # DEFAULT or LATEST
            )

            stream_state = {
                "result": "",
                "current": "",
                "image_url": image_url,
                "references": references,
                "cancelled": False,
            }
            cancel_ids = []
            if runtime_session_id:
                cancel_ids.append(runtime_session_id)
            self.process_event_stream(
                response,
                notification_queue,
                stream_state,
                cancel_ids=cancel_ids,
            )

            from application import run_cancel

            if stream_state.get("cancelled") or (
                runtime_session_id and run_cancel.is_cancelled(runtime_session_id)
            ):
                # Prefer streamed partial text; never keep disconnect noise.
                partial = (stream_state.get("current") or "").strip()
                result = partial
                if run_cancel.is_cancel_noise(stream_state.get("result")):
                    result = partial
                elif (stream_state.get("result") or "").strip():
                    candidate = stream_state["result"]
                    if isinstance(candidate, str) and not run_cancel.is_cancel_noise(candidate):
                        result = candidate
                logger.info(
                    "AgentCore stream cancelled; returning partial (%s chars)",
                    len(result or ""),
                )
                if notification_queue is not None and result:
                    notification_queue.result(result)
                return result or "", stream_state.get("image_url") or []

            result = _finalize_agent_result(
                stream_state["result"],
                stream_state["current"],
                stream_state["references"],
                notification_queue,
            )
            image_url = stream_state["image_url"]

            logger.info(f"result: {result}")
            return result, image_url

        except Exception as exc:
            from botocore.exceptions import ReadTimeoutError

            if runtime_session_id:
                from application import run_cancel

                if run_cancel.is_cancelled(runtime_session_id):
                    logger.info(
                        "AgentCore invoke ended after cancel (%s)",
                        type(exc).__name__,
                    )
                    return "", []

            if isinstance(exc, ReadTimeoutError):
                logger.exception(
                    "AgentCore SSE read timed out after %ss (idle gap between stream chunks)",
                    AGENTCORE_READ_TIMEOUT_SECONDS,
                )
                return (
                    "AgentCore 응답 스트림이 시간 초과되었습니다. "
                    "작업이 길면 잠시 후 다시 시도하거나, 질문을 나눠 보내 주세요.",
                    [],
                )
            logger.exception("Unexpected error while running agent")
            return "An error occurred processing your request", []


def run_agent(
    prompt,
    user_id,
    mcp_servers,
    model_name,
    runtime_session_id,
    notification_queue=None,
    skill_list=None,
    strands_tools=None,
    guardrail_enabled=None,
    memory_enabled=None,
    files=None,
    task_id=None,
    notion_access_token=None,
):
    return AgentCoreService().run(
        prompt,
        user_id,
        mcp_servers,
        model_name,
        runtime_session_id,
        notification_queue=notification_queue,
        skill_list=skill_list,
        strands_tools=strands_tools,
        guardrail_enabled=guardrail_enabled,
        memory_enabled=memory_enabled,
        files=files,
        task_id=task_id,
        notion_access_token=notion_access_token,
    )
