from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from typing import Any

from tavi.domain.errors import ForbiddenError, ValidationError

_WA_ID_RE = re.compile(r"^[0-9]{8,15}$")
_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass(frozen=True)
class InboundWhatsAppMessage:
    wamid: str
    phone_number_id: str
    from_wa_id: str
    message_type: str
    text: str
    interactive_id: str | None = None
    media_id: str | None = None
    media_mime_type: str | None = None


def normalize_wa_id(raw_phone: str) -> str:
    cleaned = re.sub(r"[\s\-()]+", "", raw_phone.strip())
    if cleaned.startswith("+"):
        cleaned = cleaned[1:]
    if not _WA_ID_RE.match(cleaned):
        raise ValidationError("WhatsApp phone number must contain 8-15 digits in E.164 format")
    return cleaned


def hash_wa_id(wa_id: str) -> str:
    return hashlib.sha256(normalize_wa_id(wa_id).encode("utf-8")).hexdigest()


def verify_webhook_challenge(
    mode: str | None,
    verify_token: str | None,
    challenge: str | None,
    *,
    expected_token: str,
) -> str:
    if not mode or not verify_token or not challenge:
        raise ValidationError("Missing hub.mode, hub.verify_token, or hub.challenge")
    if mode != "subscribe" or not hmac.compare_digest(verify_token, expected_token):
        raise ForbiddenError("Invalid WhatsApp webhook verification token or mode")
    return challenge


def verify_hub_signature_256(
    raw_body: bytes,
    signature_header: str | None,
    *,
    app_secret: str,
) -> None:
    if not signature_header or not signature_header.startswith("sha256="):
        raise ForbiddenError("Missing or malformed X-Hub-Signature-256 header")
    provided_hex = signature_header[7:].strip()
    if not _HEX_64_RE.match(provided_hex):
        raise ForbiddenError("Malformed X-Hub-Signature-256 digest")
    expected_hex = hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(provided_hex.lower(), expected_hex):
        raise ForbiddenError("Invalid X-Hub-Signature-256 signature")


def parse_webhook_payload(payload: object) -> list[InboundWhatsAppMessage]:
    if not isinstance(payload, dict):
        raise ValidationError("WhatsApp webhook payload must be a JSON object")
    if payload.get("object") != "whatsapp_business_account":
        raise ValidationError("Unsupported WhatsApp webhook object type")

    entries = payload.get("entry")
    if not isinstance(entries, list):
        return []

    messages: list[InboundWhatsAppMessage] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get("changes")
        if not isinstance(changes, list):
            continue
        for change in changes:
            if not isinstance(change, dict) or change.get("field") != "messages":
                continue
            value = change.get("value")
            if not isinstance(value, dict):
                continue
            metadata = value.get("metadata")
            phone_number_id = ""
            if isinstance(metadata, dict):
                phone_number_id = str(metadata.get("phone_number_id") or "")

            raw_messages = value.get("messages")
            if not isinstance(raw_messages, list):
                continue

            for item in raw_messages:
                if not isinstance(item, dict):
                    continue
                wamid = str(item.get("id") or "").strip()
                sender = str(item.get("from") or "").strip()
                if not wamid or not sender:
                    continue
                normalized_sender = normalize_wa_id(sender)
                msg_type = str(item.get("type") or "unknown").strip()
                text = ""
                interactive_id: str | None = None
                media_id: str | None = None
                media_mime_type: str | None = None

                if msg_type == "text":
                    text_obj = item.get("text")
                    if isinstance(text_obj, dict):
                        text = str(text_obj.get("body") or "").strip()
                elif msg_type == "interactive":
                    inter = item.get("interactive")
                    if isinstance(inter, dict):
                        btn = inter.get("button_reply")
                        lst = inter.get("list_reply")
                        chosen: dict[str, Any] | None = (
                            btn
                            if isinstance(btn, dict)
                            else (lst if isinstance(lst, dict) else None)
                        )
                        if chosen is not None:
                            raw_id = str(chosen.get("id") or "").strip()
                            interactive_id = raw_id or None
                            text = str(chosen.get("title") or "").strip()
                elif msg_type in {"audio", "voice"}:
                    media_obj = item.get(msg_type) or item.get("audio")
                    if isinstance(media_obj, dict):
                        media_id = str(media_obj.get("id") or "").strip() or None
                        media_mime_type = str(media_obj.get("mime_type") or "").strip() or None

                messages.append(
                    InboundWhatsAppMessage(
                        wamid=wamid,
                        phone_number_id=phone_number_id,
                        from_wa_id=normalized_sender,
                        message_type=msg_type,
                        text=text,
                        interactive_id=interactive_id,
                        media_id=media_id,
                        media_mime_type=media_mime_type,
                    )
                )
    return messages
