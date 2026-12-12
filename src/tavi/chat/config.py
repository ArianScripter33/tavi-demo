from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class OpenRouterConfig:
    """Configuration for OpenRouter chat-agent tool calling; api_key excluded from repr()."""

    api_key: str = field(repr=False)
    model: str = "meta/muse-ember-1.1:free"
    base_url: str = "https://openrouter.ai/api/v1"
    timeout_seconds: float = 35.0
    reasoning_effort: str = "medium"
    app_url: str = "https://tavi.mx"
    app_title: str = "TAVI"
