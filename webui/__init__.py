from __future__ import annotations

import uuid
from datetime import timedelta

import structlog
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from temporalio.client import (
    Client,
    WorkflowExecutionStatus,
    WorkflowHandle,
    WorkflowQueryFailedError,
)
from temporalio.service import RPCError, RPCStatusCode

from webui.config import SESSION_TIMEOUT
from worker.config import TASK_QUEUE, TEMPORAL_ADDRESS
from worker.models import SessionState

structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ],
)

app = FastAPI(title="Temporal Bedtime Agent")
logger = structlog.get_logger("webui")

# Lazy singleton — the webui does not need the PydanticAIPlugin since it only
# starts workflows by string name; the worker handles actual execution.
_client: Client | None = None


async def get_client() -> Client:
    global _client
    if _client is None:
        logger.info("Connecting to Temporal", address=TEMPORAL_ADDRESS)
        _client = await Client.connect(TEMPORAL_ADDRESS)
    return _client


def _http_error(e: RPCError, event: str, session_id: str) -> HTTPException:
    """404 only for an unknown session; anything else is a transient outage."""
    logger.error(event, session_id=session_id, error=str(e))
    status_code = 404 if e.status == RPCStatusCode.NOT_FOUND else 503
    return HTTPException(status_code=status_code, detail=e.message)


# Statuses of a session closed before its story was finished: by the execution
# timeout (TIMED_OUT) or by an operator (TERMINATED, CANCELED, FAILED). Such a
# session no longer accepts messages; the web UI reports it as expired.
_EXPIRED_STATUSES = frozenset(
    {
        WorkflowExecutionStatus.TIMED_OUT,
        WorkflowExecutionStatus.TERMINATED,
        WorkflowExecutionStatus.CANCELED,
        WorkflowExecutionStatus.FAILED,
    }
)


async def _expired_state(handle: WorkflowHandle, session_id: str) -> SessionState:
    """Last state of a closed session, frozen: nothing is in flight anymore."""
    try:
        # A closed workflow stays queryable: a worker replays its history.
        state = await handle.query(
            "get_state", result_type=SessionState, rpc_timeout=timedelta(seconds=10)
        )
    except (RPCError, WorkflowQueryFailedError) as e:
        # No worker could replay it (none running, or the history no longer
        # replays): the transcript is lost, but the session is still over.
        logger.warning("Failed to query expired session", session_id=session_id, error=str(e))
        state = SessionState()
    story = state.story
    if story.illustration_loading:
        # The illustration child workflow was terminated along with its parent.
        story = story.model_copy(
            update={"illustration_loading": False, "illustration_failed": True}
        )
    return state.model_copy(update={"expired": True, "processing": False, "story": story})


class CreateSessionResponse(BaseModel):
    session_id: str


class SendMessageRequest(BaseModel):
    message: str


@app.post("/api/sessions", response_model=CreateSessionResponse)
async def create_session() -> CreateSessionResponse:
    client = await get_client()
    session_id = f"story-{uuid.uuid4().hex[:8]}"

    logger.info("Creating session", session_id=session_id, task_queue=TASK_QUEUE)
    await client.start_workflow(
        "StorySessionWorkflow",
        id=session_id,
        task_queue=TASK_QUEUE,
        # Caps the session footprint on the server: abandoned sessions are
        # closed by Temporal itself, with no timer in the workflow code.
        execution_timeout=SESSION_TIMEOUT,
    )

    return CreateSessionResponse(session_id=session_id)


@app.get("/api/sessions/{session_id}/state", response_model=SessionState)
async def get_session_state(session_id: str) -> SessionState:
    client = await get_client()
    handle = client.get_workflow_handle(session_id, result_type=SessionState)
    try:
        desc = await handle.describe()
        if desc.status == WorkflowExecutionStatus.COMPLETED:
            # Workflow finished — get the result directly, no query needed
            return await handle.result()
        if desc.status not in _EXPIRED_STATUSES:
            # Workflow still running — query for current state
            return await handle.query("get_state", result_type=SessionState)
    except RPCError as e:
        raise _http_error(e, "Failed to get session state", session_id) from e
    return await _expired_state(handle, session_id)


@app.post("/api/sessions/{session_id}/messages")
async def send_message(session_id: str, req: SendMessageRequest) -> dict[str, str]:
    client = await get_client()
    handle = client.get_workflow_handle(session_id)
    try:
        await handle.signal("send_message", req.message)
    except RPCError as e:
        if e.status != RPCStatusCode.NOT_FOUND:
            raise _http_error(e, "Failed to send message", session_id) from e
        # Signalling a closed workflow also fails with NOT_FOUND: tell a
        # closed session apart from an unknown one.
        try:
            desc = await handle.describe()
        except RPCError as describe_error:
            raise _http_error(
                describe_error, "Failed to send message", session_id
            ) from describe_error
        if desc.status == WorkflowExecutionStatus.RUNNING:
            raise _http_error(e, "Failed to send message", session_id) from e
        logger.info("Message rejected: session closed", session_id=session_id)
        raise HTTPException(status_code=410, detail="Session expired") from e
    logger.info("Message sent", session_id=session_id)
    return {"status": "sent"}


# `/stories/<id>` deep links are routed client-side by the SPA.
@app.get("/")
@app.get("/stories/{story_id}")
async def index() -> FileResponse:
    return FileResponse("static/index.html")


app.mount("/static", StaticFiles(directory="static"), name="static")


def run(reload: bool = True) -> None:
    import uvicorn

    from webui.config import WEBUI_HOST, WEBUI_PORT

    logger.info("Starting webui", host=WEBUI_HOST, port=WEBUI_PORT)
    uvicorn.run(
        "webui:app",
        host=WEBUI_HOST,
        port=WEBUI_PORT,
        reload=reload,
        log_level="warning",
    )
