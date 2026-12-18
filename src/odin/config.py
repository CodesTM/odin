"""Configuration settings for Odin 1.0."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


@dataclass(frozen=True)
class MCPServerSpec:
    """Connection specification for a downstream Streamable HTTP MCP server."""

    name: str
    url: str
    token: str = ""


class OdinSettings(BaseSettings):
    """All Odin 1.0 runtime settings loaded from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    tz: str = Field(default="Europe/Budapest")
    odin_host: str = Field(default="0.0.0.0")
    odin_port: int = Field(default=8200, ge=1, le=65535)
    odin_data_dir: Path = Field(default=Path("/app/data"))
    odin_web_password: str = Field(default="")
    odin_session_secret: str = Field(default="")

    # Core MCP servers
    media_mcp_url: str = Field(default="")
    media_mcp_token: str = Field(default="")
    deployer_mcp_url: str = Field(default="")
    deployer_mcp_token: str = Field(default="")
    extra_mcp_servers_json: str = Field(default="[]")

    # Pluggable LLM provider
    llm_provider: str = Field(default="gemini")  # "gemini" | "openai"
    llm_model: str = Field(default="gemini-3.5-flash-lite")
    llm_fallback_models: str = Field(default="gemini-2.5-flash-lite,gemini-flash-latest,gemini-2.5-flash")
    llm_api_key: str = Field(default="")
    llm_base_url: str = Field(default="")

    # Telegram Bot & RBAC
    telegram_bot_token: str = Field(default="")
    telegram_admin_ids: str = Field(default="")
    telegram_requester_ids: str = Field(default="")
    requester_auto_approve: bool = Field(default=True)

    # Huginn Sentinel & Schedules
    huginn_enabled: bool = Field(default=True)
    huginn_interval_seconds: int = Field(default=300, ge=30, le=3600)
    huginn_auto_heal: bool = Field(default=True)
    brief_time: str = Field(default="20:00")
    watchtower_check_time: str = Field(default="04:15")
    immich_release_check_time: str = Field(default="12:00")
    disk_warn_pct: float = Field(default=95.0)
    min_free_gb_for_request: float = Field(default=50.0)
    min_free_gb_for_4k: float = Field(default=120.0)
    download_check_interval_seconds: int = Field(default=120, ge=30, le=900)

    # Optional read-only Heimdall Security Pulse integration (least privilege!)
    heimdall_url: str = Field(default="")
    heimdall_status_token: str = Field(default="")
    ssd_warn_pct: float = Field(default=85.0)

    @property
    def db_path(self) -> Path:
        return self.odin_data_dir / "muninn.db"

    @property
    def llm_enabled(self) -> bool:
        if self.llm_provider.lower() == "openai" and self.llm_base_url.strip():
            # Allows keyless local Ollama (e.g. http://IP:11434/v1)
            return True
        return bool(self.llm_api_key.strip())

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token.strip())

    @staticmethod
    def _parse_int_ids(raw: str) -> list[int]:
        ids: list[int] = []
        for part in raw.split(","):
            s = part.strip()
            if s.lstrip("-").isdigit():
                ids.append(int(s))
        return ids

    def admin_ids(self) -> list[int]:
        return self._parse_int_ids(self.telegram_admin_ids)

    def initial_requester_ids(self) -> list[int]:
        return self._parse_int_ids(self.telegram_requester_ids)

    def mcp_servers(self) -> list[MCPServerSpec]:
        servers: list[MCPServerSpec] = []
        if self.media_mcp_url.strip():
            servers.append(
                MCPServerSpec(
                    name="media-server",
                    url=self.media_mcp_url.strip(),
                    token=self.media_mcp_token.strip(),
                )
            )
        if self.deployer_mcp_url.strip():
            servers.append(
                MCPServerSpec(
                    name="omv-deployer",
                    url=self.deployer_mcp_url.strip(),
                    token=self.deployer_mcp_token.strip(),
                )
            )
        try:
            extra = json.loads(self.extra_mcp_servers_json or "[]")
            if isinstance(extra, list):
                for item in extra:
                    if isinstance(item, dict) and item.get("name") and item.get("url"):
                        servers.append(
                            MCPServerSpec(
                                name=str(item["name"]).strip(),
                                url=str(item["url"]).strip(),
                                token=str(item.get("token", "")).strip(),
                            )
                        )
        except json.JSONDecodeError:
            pass
        return servers
