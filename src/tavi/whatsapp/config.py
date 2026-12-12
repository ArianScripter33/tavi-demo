from __future__ import annotations

import re
from dataclasses import dataclass, field

from tavi.domain.errors import ValidationError

_PHONE_NUMBER_ID_RE = re.compile(r"^[0-9]{5,32}$")
_GRAPH_API_VERSION_RE = re.compile(r"^v\d+\.\d+$")


@dataclass(frozen=True)
class WhatsAppCloudConfig:
    """Isolated Meta WhatsApp Business Cloud API config; secrets excluded from repr()."""

    phone_number_id: str
    access_token: str = field(repr=False)
    app_secret: str = field(repr=False)
    verify_token: str = field(repr=False)
    graph_api_version: str = "v27.0"
    base_url: str = "https://graph.facebook.com"
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 10.0

    def __post_init__(self) -> None:
        if not _PHONE_NUMBER_ID_RE.match(self.phone_number_id):
            raise ValidationError("whatsapp phone_number_id must be 5-32 ASCII digits")
        if not _GRAPH_API_VERSION_RE.match(self.graph_api_version):
            raise ValidationError("whatsapp graph_api_version must match v<major>.<minor>")
        if not self.access_token.strip():
            raise ValidationError("whatsapp access_token is required")
        if not self.app_secret.strip():
            raise ValidationError("whatsapp app_secret is required")
        if not self.verify_token.strip():
            raise ValidationError("whatsapp verify_token is required")
        cleaned_base = self.base_url.strip().rstrip("/")
        if not cleaned_base.startswith(("https://", "http://")):
            raise ValidationError("whatsapp base_url must start with https:// or http://")
        object.__setattr__(self, "base_url", cleaned_base)
