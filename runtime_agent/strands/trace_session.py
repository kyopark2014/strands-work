"""Group traces (and therefore AgentCore Evaluations) by task.

The AgentCore ``runtimeSessionId`` is one per user because it scopes the
runtime's S3 mount. Left alone, every task of a user lands in one evaluation
session, which outgrows the evaluator limits. Only the telemetry session id is
replaced here; the runtime session header is untouched.
"""

from opentelemetry import baggage, context, trace

SESSION_ID_KEY = "session.id"


def set_trace_session_id(session_id: str | None) -> None:
    """Record the rest of this request under ``session_id``.

    The baggage entry reaches spans started from now on; the span that is
    already open is updated directly. Nothing is detached: every request runs
    in its own copy of the context.
    """
    if not session_id:
        return
    context.attach(baggage.set_baggage(SESSION_ID_KEY, str(session_id)))
    trace.get_current_span().set_attribute(SESSION_ID_KEY, str(session_id))
