from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class PeyIntegrationConfig:
    """Provider-isolated configuration; never exposed to MCP, kitchen views, or repr()."""

    environment: str
    integration_id: str
    base_url: str
    api_key: str = field(repr=False)
    webhook_secret: str = field(repr=False)
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 10.0
    webhook_tolerance_seconds: int = 300
    allow_test_account_null_id: bool = False
