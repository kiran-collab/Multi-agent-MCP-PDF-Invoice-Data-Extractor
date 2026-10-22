"""Typed runtime configuration, loaded from environment variables (and `.env`).

Every setting has a safe default except credentials. Variable names match the
prototype (`GOOGLE_API_KEY`, `BOX_MCP_COMMAND`, `FILES_AGENT_URL`, ...) so
existing deployments keep working.
"""

from __future__ import annotations

import shlex
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

AgentRole = Literal["files", "extraction", "orchestrator"]

DEFAULT_PORTS: dict[AgentRole, int] = {"orchestrator": 8000, "files": 8001, "extraction": 8002}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", frozen=True
    )

    # --- Logging -------------------------------------------------------------
    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"

    # --- LLM (Gemini via google-genai) --------------------------------------
    google_api_key: SecretStr | None = None
    llm_model: str = Field(default="gemini-2.5-flash", validation_alias="INVOICE_LLM_MODEL")
    llm_timeout_s: float = Field(default=60.0, gt=0)
    llm_max_attempts: int = Field(default=3, ge=1, le=10)
    # Invoices longer than this are truncated before prompting (and logged).
    max_invoice_chars: int = Field(default=30_000, ge=1_000)

    # --- Box MCP server -------------------------------------------------------
    box_mcp_transport: Literal["stdio", "http"] = "stdio"
    box_mcp_command: str = "box-mcp-server"
    box_mcp_args: Annotated[list[str], NoDecode] = Field(default_factory=list)
    box_mcp_url: str | None = None
    box_developer_token: SecretStr | None = None
    box_mcp_timeout_s: float = Field(default=60.0, gt=0)
    box_mcp_max_attempts: int = Field(default=3, ge=1, le=10)
    # Tool names and argument keys differ between Box MCP server releases; run
    # `invoice-agents box-tools` to list what your server exposes.
    box_mcp_list_tool: str = "list_folder"
    box_mcp_list_folder_arg: str = "folder_id"
    box_mcp_text_tool: str = "extract_text"
    box_mcp_text_file_arg: str = "file_id"
    invoice_extensions: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [".pdf", ".docx", ".png", ".jpg", ".jpeg", ".tif", ".tiff"]
    )

    # --- A2A topology ----------------------------------------------------------
    host: str = "0.0.0.0"  # noqa: S104 - container default  # nosec B104
    orchestrator_port: int = DEFAULT_PORTS["orchestrator"]
    files_agent_port: int = DEFAULT_PORTS["files"]
    extraction_agent_port: int = DEFAULT_PORTS["extraction"]
    # URL this process advertises in its agent card. Defaults to http://localhost:<port>.
    public_url: str | None = None
    orchestrator_url: str = "http://localhost:8000"
    files_agent_url: str = "http://localhost:8001"
    extraction_agent_url: str = "http://localhost:8002"
    # Shared secret for inter-agent calls. When set, every A2A endpoint requires
    # `Authorization: Bearer <key>` and every outbound call sends it.
    a2a_api_key: SecretStr | None = None
    a2a_timeout_s: float = Field(default=180.0, gt=0)
    a2a_max_attempts: int = Field(default=3, ge=1, le=10)

    # --- Web UI -------------------------------------------------------------------
    ui_port: int = 8080
    # "user:password". When set, the UI requires HTTP basic auth. Without it, put
    # the UI behind your SSO proxy: anyone who can reach it can run reports.
    ui_basic_auth: SecretStr | None = None
    ui_max_concurrent_runs: int = Field(default=4, ge=1, le=64)

    # --- Orchestration limits ---------------------------------------------------
    max_concurrency: int = Field(default=4, ge=1, le=64)
    max_files: int = Field(default=500, ge=1)
    pipeline_timeout_s: float = Field(default=1800.0, gt=0)

    @field_validator("box_mcp_args", mode="before")
    @classmethod
    def _split_args(cls, v: object) -> object:
        return shlex.split(v) if isinstance(v, str) else v

    @field_validator("invoice_extensions", mode="before")
    @classmethod
    def _split_extensions(cls, v: object) -> object:
        if isinstance(v, str):
            v = [e for e in (part.strip() for part in v.split(",")) if e]
        if isinstance(v, list):
            return [e.lower() if e.startswith(".") else f".{e.lower()}" for e in v]
        return v

    @field_validator("orchestrator_url", "files_agent_url", "extraction_agent_url", "public_url")
    @classmethod
    def _strip_slash(cls, v: str | None) -> str | None:
        return v.rstrip("/") if v else v

    def port_for(self, role: AgentRole) -> int:
        return {
            "orchestrator": self.orchestrator_port,
            "files": self.files_agent_port,
            "extraction": self.extraction_agent_port,
        }[role]

    def advertised_url(self, role: AgentRole, port: int | None = None) -> str:
        return self.public_url or f"http://localhost:{port or self.port_for(role)}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
