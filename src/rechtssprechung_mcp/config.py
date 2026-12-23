"""Configuration for the Rechtsprechung MCP server."""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configuration for the German court decisions (Rechtsprechung) MCP server."""

    # OpenSearch backend settings
    opensearch_host: str = "localhost"
    opensearch_port: int = 9200
    opensearch_user: str = "admin"
    opensearch_password: str = "ComplexPassword123!"
    index_name: str = "court-decisions"

    # Server settings (accept legacy MCP_HOST / MCP_PORT / MCP_DEBUG aliases too)
    transport: Literal["streamable-http", "stdio"] = "streamable-http"
    host: str = Field(default="0.0.0.0", validation_alias=AliasChoices("HOST", "MCP_HOST"))
    port: int = Field(default=8002, validation_alias=AliasChoices("PORT", "MCP_PORT"))
    mcp_path: str = "/mcp"
    mcp_stateless: bool = True
    debug: bool = Field(default=False, validation_alias=AliasChoices("DEBUG", "MCP_DEBUG"))

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )


settings = Settings()
