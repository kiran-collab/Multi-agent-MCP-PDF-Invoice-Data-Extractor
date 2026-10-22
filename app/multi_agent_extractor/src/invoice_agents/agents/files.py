"""Files Agent: lists candidate invoice files in a Box folder (via Box MCP)."""

from __future__ import annotations

from typing import Any

from a2a.server.tasks import TaskUpdater
from a2a.types import AgentCard, AgentSkill

from ..box_mcp import BoxMCPClient
from ..config import Settings
from ..protocol import JsonSkillExecutor, build_agent_card
from .validation import require_box_id


class FilesAgentExecutor(JsonSkillExecutor):
    """Input `{"folder_id": "123"}` -> output `{"folder_id": ..., "files": [{"id", "name"}]}`."""

    agent_name = "FilesAgent"

    def __init__(self, box: BoxMCPClient) -> None:
        self._box = box

    async def handle(
        self, payload: dict[str, Any], text: str, updater: TaskUpdater
    ) -> dict[str, Any]:
        folder_id = require_box_id(payload.get("folder_id"), "folder_id")
        files = await self._box.list_invoice_files(folder_id)
        return {"folder_id": folder_id, "files": [f.model_dump(mode="json") for f in files]}


def files_agent_card(settings: Settings, url: str) -> AgentCard:
    return build_agent_card(
        name="FilesAgent",
        description="Lists invoice files (PDF, DOCX, images) in a Box folder.",
        url=url,
        settings=settings,
        skills=[
            AgentSkill(
                id="list_invoices",
                name="List invoices",
                description='Input data part {"folder_id": str}; returns {"files": [{"id", "name"}]}.',
                tags=["box", "files", "discovery"],
            )
        ],
    )
