from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

from tavi.domain.errors import ValidationError
from tavi.whatsapp.config import WhatsAppCloudConfig
from tavi.whatsapp.webhook import normalize_wa_id

_LOGGER = logging.getLogger(__name__)
_MAX_BUTTONS = 3
_MAX_BUTTON_TITLE = 20
_MAX_BUTTON_ID = 256
_MAX_INTERACTIVE_BODY = 1024
_MAX_HEADER_FOOTER = 60
_MAX_TEXT_BODY = 4096


@dataclass(frozen=True)
class ReplyButton:
    id: str
    title: str

    def __post_init__(self) -> None:
        if not (1 <= len(self.id) <= _MAX_BUTTON_ID):
            raise ValidationError("ReplyButton id must be 1-256 characters")
        if not (1 <= len(self.title) <= _MAX_BUTTON_TITLE):
            raise ValidationError("ReplyButton title must be 1-20 characters")


@dataclass(frozen=True)
class WhatsAppOutboundResult:
    ok: bool
    status_code: int | None = None
    message_id: str | None = None
    error: str | None = None


def _mx_fallback_recipient(to_wa_id: str) -> str | None:
    """Strip legacy Mexico mobile '1' prefix (521 + 10 digits -> 52 + 10 digits)."""
    if len(to_wa_id) == 13 and to_wa_id.startswith("521"):
        return f"52{to_wa_id[3:]}"
    return None


def _extract_meta_error_codes(response: httpx.Response) -> tuple[int | None, int | None]:
    try:
        data = response.json()
    except ValueError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    err = data.get("error")
    if not isinstance(err, dict):
        return None, None
    code = err.get("code")
    subcode = err.get("error_subcode")
    return (
        code if isinstance(code, int) else None,
        subcode if isinstance(subcode, int) else None,
    )


class WhatsAppCloudClient:
    """Edge HTTP client for Meta WhatsApp Business Cloud API messages."""

    def __init__(
        self,
        config: WhatsAppCloudConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._config = config
        self._transport = transport
        self._resolved_recipients: dict[str, str] = {}

    def _post_message(
        self,
        payload: dict[str, Any],
        *,
        _allow_mx_retry: bool = True,
    ) -> WhatsAppOutboundResult:
        raw_to_initial = payload.get("to")
        if isinstance(raw_to_initial, str) and raw_to_initial in self._resolved_recipients:
            payload = {**payload, "to": self._resolved_recipients[raw_to_initial]}
            _allow_mx_retry = False
        endpoint = f"/{self._config.graph_api_version}/{self._config.phone_number_id}/messages"
        headers = {
            "Authorization": f"Bearer {self._config.access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        timeout = httpx.Timeout(
            connect=self._config.connect_timeout_seconds,
            read=self._config.read_timeout_seconds,
            write=self._config.connect_timeout_seconds,
            pool=self._config.connect_timeout_seconds,
        )
        with httpx.Client(
            base_url=self._config.base_url,
            timeout=timeout,
            transport=self._transport,
        ) as client:
            try:
                response = client.post(endpoint, json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                return WhatsAppOutboundResult(ok=False, error=type(exc).__name__)

        if 200 <= response.status_code < 300:
            msg_id: str | None = None
            try:
                data = response.json()
                if isinstance(data, dict):
                    msgs = data.get("messages")
                    if isinstance(msgs, list) and msgs and isinstance(msgs[0], dict):
                        msg_id = str(msgs[0].get("id") or "") or None
            except ValueError:
                msg_id = None
            return WhatsAppOutboundResult(
                ok=True,
                status_code=response.status_code,
                message_id=msg_id,
            )

        if _allow_mx_retry and response.status_code == 400:
            raw_to = payload.get("to")
            if isinstance(raw_to, str):
                fallback_to = _mx_fallback_recipient(raw_to)
                if fallback_to is not None:
                    retry_res = self._post_message(
                        {**payload, "to": fallback_to},
                        _allow_mx_retry=False,
                    )
                    if retry_res.ok:
                        self._resolved_recipients[raw_to] = fallback_to
                    return retry_res

        meta_code, meta_subcode = _extract_meta_error_codes(response)
        _LOGGER.warning(
            "WhatsApp Cloud API outbound failed status=%s meta_code=%s subcode=%s",
            response.status_code,
            meta_code,
            meta_subcode,
        )
        return WhatsAppOutboundResult(
            ok=False,
            status_code=response.status_code,
            error=f"http_{response.status_code}",
        )

    def send_typing_indicator(self, *, message_id: str) -> WhatsAppOutboundResult:
        """Mark inbound message as read and show native WhatsApp typing dots (up to 25s)."""
        cleaned_id = message_id.strip()
        if not cleaned_id:
            return WhatsAppOutboundResult(ok=False, error="empty_message_id")
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": cleaned_id,
            "typing_indicator": {"type": "text"},
        }
        return self._post_message(payload, _allow_mx_retry=False)

    def send_text(
        self,
        *,
        to_wa_id: str,
        body: str,
        preview_url: bool = False,
    ) -> WhatsAppOutboundResult:
        cleaned_to = normalize_wa_id(to_wa_id)
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": cleaned_to,
            "type": "text",
            "text": {
                "preview_url": preview_url,
                "body": body[:_MAX_TEXT_BODY],
            },
        }
        return self._post_message(payload)

    def upload_media_png(
        self,
        *,
        png_bytes: bytes,
        filename: str = "tavi_codi_qr.png",
    ) -> str | None:
        """Upload a generated QR PNG to Meta WhatsApp Media API and return its media_id."""
        endpoint = f"/{self._config.graph_api_version}/{self._config.phone_number_id}/media"
        headers = {
            "Authorization": f"Bearer {self._config.access_token}",
            "Accept": "application/json",
        }
        timeout = httpx.Timeout(
            connect=self._config.connect_timeout_seconds,
            read=self._config.read_timeout_seconds,
            write=self._config.connect_timeout_seconds,
            pool=self._config.connect_timeout_seconds,
        )
        with httpx.Client(
            base_url=self._config.base_url,
            timeout=timeout,
            transport=self._transport,
        ) as client:
            try:
                response = client.post(
                    endpoint,
                    headers=headers,
                    data={"messaging_product": "whatsapp", "type": "image/png"},
                    files={"file": (filename, png_bytes, "image/png")},
                )
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                _LOGGER.warning("WhatsApp media upload error=%s", type(exc).__name__)
                return None

        if 200 <= response.status_code < 300:
            try:
                data = response.json()
            except ValueError:
                return None
            if isinstance(data, dict) and isinstance(data.get("id"), str) and data["id"].strip():
                return str(data["id"]).strip()
            return None

        meta_code, meta_subcode = _extract_meta_error_codes(response)
        _LOGGER.warning(
            "WhatsApp media upload failed status=%s meta_code=%s subcode=%s",
            response.status_code,
            meta_code,
            meta_subcode,
        )
        return None

    def send_image_by_media_id(
        self,
        *,
        to_wa_id: str,
        media_id: str,
        caption: str = "",
    ) -> WhatsAppOutboundResult:
        cleaned_to = normalize_wa_id(to_wa_id)
        image_obj: dict[str, Any] = {"id": media_id.strip()}
        if caption.strip():
            image_obj["caption"] = caption.strip()[:1024]
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": cleaned_to,
            "type": "image",
            "image": image_obj,
        }
        return self._post_message(payload)

    def send_reply_buttons(
        self,
        *,
        to_wa_id: str,
        body: str,
        buttons: list[ReplyButton],
        header: str | None = None,
        footer: str | None = None,
    ) -> WhatsAppOutboundResult:
        if not (1 <= len(buttons) <= _MAX_BUTTONS):
            raise ValidationError("WhatsApp interactive reply messages require 1-3 buttons")
        if not body.strip() or len(body) > _MAX_INTERACTIVE_BODY:
            raise ValidationError("WhatsApp interactive body must be 1-1024 characters")
        if header is not None and len(header) > _MAX_HEADER_FOOTER:
            raise ValidationError("WhatsApp interactive header must be at most 60 characters")
        if footer is not None and len(footer) > _MAX_HEADER_FOOTER:
            raise ValidationError("WhatsApp interactive footer must be at most 60 characters")

        cleaned_to = normalize_wa_id(to_wa_id)
        interactive: dict[str, Any] = {
            "type": "button",
            "body": {"text": body},
            "action": {
                "buttons": [
                    {
                        "type": "reply",
                        "reply": {"id": btn.id, "title": btn.title},
                    }
                    for btn in buttons
                ]
            },
        }
        if header is not None:
            interactive["header"] = {"type": "text", "text": header}
        if footer is not None:
            interactive["footer"] = {"text": footer}

        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": cleaned_to,
            "type": "interactive",
            "interactive": interactive,
        }
        return self._post_message(payload)
