from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from temporalio.client import WorkflowExecutionStatus, WorkflowQueryFailedError
from temporalio.service import RPCError, RPCStatusCode

import webui
from webui.config import SESSION_TIMEOUT
from worker.models import ChatMessage, SessionState, Story

_ALREADY_COMPLETED = RPCError(
    "workflow execution already completed", RPCStatusCode.NOT_FOUND, b""
)
_UNKNOWN = RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")
_OUTAGE = RPCError("connection refused", RPCStatusCode.UNAVAILABLE, b"")


class FakeHandle:
    """Stands in for a Temporal workflow handle."""

    def __init__(
        self,
        status: WorkflowExecutionStatus | None = WorkflowExecutionStatus.RUNNING,
        state: SessionState | None = None,
        signal_error: RPCError | None = None,
        describe_error: RPCError | None = None,
        query_error: Exception | None = None,
    ) -> None:
        self.status = status  # None: no such workflow
        self.state = state or SessionState()
        self.signal_error = signal_error
        self.describe_error = describe_error
        self.query_error = query_error
        self.signals: list[tuple[str, Any]] = []

    async def describe(self) -> SimpleNamespace:
        if self.describe_error is not None:
            raise self.describe_error
        if self.status is None:
            raise _UNKNOWN
        return SimpleNamespace(status=self.status)

    async def query(self, name: str, result_type: type, **kwargs: Any) -> SessionState:
        if self.query_error is not None:
            raise self.query_error
        return self.state

    async def result(self) -> SessionState:
        return self.state

    async def signal(self, name: str, arg: Any) -> None:
        if self.signal_error is not None:
            raise self.signal_error
        self.signals.append((name, arg))


class FakeClient:
    def __init__(self, handle: FakeHandle | None = None) -> None:
        self.handle = handle or FakeHandle()
        self.started: list[dict[str, Any]] = []

    def get_workflow_handle(self, workflow_id: str, **kwargs: Any) -> FakeHandle:
        return self.handle

    async def start_workflow(self, workflow: str, **kwargs: Any) -> None:
        self.started.append({"workflow": workflow, **kwargs})


@pytest.fixture
def use_client(monkeypatch: pytest.MonkeyPatch):
    def install(client: FakeClient) -> FakeClient:
        async def get_client() -> FakeClient:
            return client

        monkeypatch.setattr(webui, "get_client", get_client)
        return client

    return install


def _mid_conversation_state() -> SessionState:
    return SessionState(
        messages=[ChatMessage(role="assistant", content="Who is the hero?")],
        processing=True,
    )


def test_session_starts_with_execution_timeout(use_client) -> None:
    client = use_client(FakeClient())

    asyncio.run(webui.create_session())

    assert client.started[0]["execution_timeout"] == SESSION_TIMEOUT


def test_running_session_is_not_expired(use_client) -> None:
    use_client(FakeClient(FakeHandle(state=_mid_conversation_state())))

    state = asyncio.run(webui.get_session_state("story-1"))

    assert not state.expired
    assert state.processing


@pytest.mark.parametrize(
    "status",
    [
        WorkflowExecutionStatus.TIMED_OUT,
        WorkflowExecutionStatus.TERMINATED,
        WorkflowExecutionStatus.CANCELED,
        WorkflowExecutionStatus.FAILED,
    ],
)
def test_closed_session_is_expired(use_client, status: WorkflowExecutionStatus) -> None:
    use_client(FakeClient(FakeHandle(status=status, state=_mid_conversation_state())))

    state = asyncio.run(webui.get_session_state("story-1"))

    assert state.expired
    # The conversation is kept, but no reply will ever come.
    assert state.messages[0].content == "Who is the hero?"
    assert not state.processing


def test_expired_session_never_leaves_illustration_loading(use_client) -> None:
    state = SessionState(
        story=Story(title="Ember", text="Once upon a time", illustration_loading=True),
        finished=True,
    )
    use_client(FakeClient(FakeHandle(status=WorkflowExecutionStatus.TIMED_OUT, state=state)))

    result = asyncio.run(webui.get_session_state("story-1"))

    assert result.finished and result.expired
    assert not result.story.illustration_loading
    assert result.story.illustration_failed


@pytest.mark.parametrize(
    "error",
    [
        RPCError("deadline exceeded", RPCStatusCode.DEADLINE_EXCEEDED, b""),
        WorkflowQueryFailedError("nondeterminism during replay"),
    ],
)
def test_expired_session_survives_query_failure(use_client, error: Exception) -> None:
    """No worker can replay the closed workflow: the session is still over."""
    use_client(
        FakeClient(FakeHandle(status=WorkflowExecutionStatus.TIMED_OUT, query_error=error))
    )

    state = asyncio.run(webui.get_session_state("story-1"))

    assert state.expired
    assert state.messages == []


def test_completed_session_is_not_expired(use_client) -> None:
    use_client(
        FakeClient(
            FakeHandle(
                status=WorkflowExecutionStatus.COMPLETED,
                state=SessionState(finished=True),
            )
        )
    )

    state = asyncio.run(webui.get_session_state("story-1"))

    assert state.finished
    assert not state.expired


def test_send_to_running_session(use_client) -> None:
    client = use_client(FakeClient())

    response = asyncio.run(
        webui.send_message("story-1", webui.SendMessageRequest(message="A dragon"))
    )

    assert response == {"status": "sent"}
    assert client.handle.signals == [("send_message", "A dragon")]


def test_send_to_expired_session_is_gone(use_client) -> None:
    use_client(
        FakeClient(
            FakeHandle(
                status=WorkflowExecutionStatus.TIMED_OUT,
                signal_error=_ALREADY_COMPLETED,
            )
        )
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(webui.send_message("story-1", webui.SendMessageRequest(message="Hi")))

    assert exc.value.status_code == 410


def test_send_to_completed_session_is_gone(use_client) -> None:
    use_client(
        FakeClient(
            FakeHandle(
                status=WorkflowExecutionStatus.COMPLETED,
                signal_error=_ALREADY_COMPLETED,
            )
        )
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(webui.send_message("story-1", webui.SendMessageRequest(message="Hi")))

    assert exc.value.status_code == 410


def test_send_to_unknown_session_is_not_found(use_client) -> None:
    use_client(FakeClient(FakeHandle(status=None, signal_error=_UNKNOWN)))

    with pytest.raises(HTTPException) as exc:
        asyncio.run(webui.send_message("story-1", webui.SendMessageRequest(message="Hi")))

    assert exc.value.status_code == 404


@pytest.mark.parametrize(
    "handle",
    [
        FakeHandle(signal_error=_OUTAGE),
        # The signal says NOT_FOUND, but checking whether the session is
        # closed hits an outage: not an unknown session.
        FakeHandle(signal_error=_ALREADY_COMPLETED, describe_error=_OUTAGE),
    ],
)
def test_send_during_outage_is_unavailable(use_client, handle: FakeHandle) -> None:
    use_client(FakeClient(handle))

    with pytest.raises(HTTPException) as exc:
        asyncio.run(webui.send_message("story-1", webui.SendMessageRequest(message="Hi")))

    assert exc.value.status_code == 503
