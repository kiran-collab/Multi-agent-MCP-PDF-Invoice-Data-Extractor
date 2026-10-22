"""Client for the orchestrator: turns its A2A event stream into typed events.

Used by the CLI (`invoice-agents run`), the web UI and the eval harness.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass

from a2a.helpers import proto_helpers as ph
from a2a.types import Message, Role, StreamResponse, TaskState

from .errors import RemoteAgentError
from .models import FolderReport
from .protocol import TERMINAL_FAILURES, RemoteAgent, data_message, first_data, text_of


@dataclass(frozen=True)
class ProgressEvent:
    stage: str
    done: int
    total: int
    label: str


def build_request(folder_id: str | None = None, text: str | None = None) -> Message:
    if folder_id is not None:
        return data_message({"folder_id": folder_id})
    if text:
        return ph.new_text_message(text, role=Role.ROLE_USER)
    raise ValueError("either folder_id or text is required")


def _progress(message: Message) -> ProgressEvent | None:
    data = first_data(message.parts)
    if data is None or "stage" not in data:
        return None
    return ProgressEvent(
        stage=str(data["stage"]),
        done=int(data.get("done", 0)),
        total=int(data.get("total", 0)),
        label=text_of(message.parts),
    )


def _failure(state: int, message: Message | None) -> RemoteAgentError:
    detail = text_of(message.parts) if message is not None else ""
    if state == TaskState.TASK_STATE_REJECTED:
        return RemoteAgentError(detail or "request rejected")
    return RemoteAgentError(detail or f"orchestrator task {TaskState.Name(state)}")


async def stream_folder(
    orchestrator: RemoteAgent, *, folder_id: str | None = None, text: str | None = None
) -> AsyncIterator[ProgressEvent | FolderReport]:
    """Yield progress events, then exactly one FolderReport. Raises RemoteAgentError on failure."""
    report: FolderReport | None = None
    event: StreamResponse
    async for event in orchestrator.stream(build_request(folder_id, text)):
        if event.HasField("status_update"):
            status = event.status_update.status
            message = status.message if status.HasField("message") else None
            if status.state in TERMINAL_FAILURES:
                raise _failure(status.state, message)
            if message is not None and (progress := _progress(message)) is not None:
                yield progress
        elif event.HasField("artifact_update"):
            artifact = event.artifact_update.artifact
            if artifact.name == "result" and (data := first_data(artifact.parts)) is not None:
                report = FolderReport.model_validate(data)
        elif event.HasField("task"):
            task = event.task
            if task.status.state in TERMINAL_FAILURES:
                raise _failure(
                    task.status.state,
                    task.status.message if task.status.HasField("message") else None,
                )
            for artifact in task.artifacts:
                if artifact.name == "result" and (data := first_data(artifact.parts)) is not None:
                    report = FolderReport.model_validate(data)
        elif event.HasField("message"):
            # A bare message (no task) is how some servers report rejections.
            raise RemoteAgentError(
                text_of(event.message.parts) or "orchestrator returned no report"
            )
    if report is None:
        raise RemoteAgentError("orchestrator finished without a report")
    yield report


async def run_folder(
    orchestrator: RemoteAgent, *, folder_id: str | None = None, text: str | None = None
) -> FolderReport:
    """Non-streaming convenience wrapper around `stream_folder`."""
    async for item in stream_folder(orchestrator, folder_id=folder_id, text=text):
        if isinstance(item, FolderReport):
            return item
    raise RemoteAgentError("orchestrator finished without a report")  # pragma: no cover
