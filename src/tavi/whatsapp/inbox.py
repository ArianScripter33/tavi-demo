from __future__ import annotations

import json
import os
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from tavi.whatsapp.webhook import InboundWhatsAppMessage

_ENVELOPE_VERSION = b"\x01"
_NONCE_BYTES = 12
_KEY_BYTES = 32
_ERROR_CODE_RE = re.compile(r"[^A-Za-z0-9_.:-]+")


class InboxEnvelopeError(Exception):
    """Raised when an encrypted WhatsApp inbox envelope cannot be decrypted or parsed."""


def derive_inbox_key(*, app_secret: str, phone_number_id: str) -> bytes:
    """Derive a deterministic 256-bit AES-GCM key from the WhatsApp app secret."""
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_BYTES,
        salt=f"tavi:whatsapp-inbox:v1:{phone_number_id}".encode(),
        info=b"aes-256-gcm-envelope",
    )
    return hkdf.derive(app_secret.encode("utf-8"))


def _envelope_aad(*, phone_number_id: str, wamid: str, sender_hash: str) -> bytes:
    return f"{phone_number_id}:{wamid}:{sender_hash}".encode()


def encrypt_inbound_message(
    msg: InboundWhatsAppMessage,
    *,
    key: bytes,
    phone_number_id: str,
    sender_hash: str,
) -> bytes:
    """Encrypt an inbound WhatsApp message envelope with AES-256-GCM."""
    payload = {
        "wamid": msg.wamid,
        "phone_number_id": msg.phone_number_id,
        "from_wa_id": msg.from_wa_id,
        "message_type": msg.message_type,
        "text": msg.text,
        "interactive_id": msg.interactive_id,
        "media_id": msg.media_id,
        "media_mime_type": msg.media_mime_type,
    }
    plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    nonce = os.urandom(_NONCE_BYTES)
    aad = _envelope_aad(
        phone_number_id=phone_number_id,
        wamid=msg.wamid,
        sender_hash=sender_hash,
    )
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
    return _ENVELOPE_VERSION + nonce + ciphertext


def decrypt_inbound_message(
    blob: bytes | memoryview | None,
    *,
    key: bytes,
    phone_number_id: str,
    wamid: str,
    sender_hash: str,
) -> InboundWhatsAppMessage:
    """Decrypt and validate an AES-256-GCM WhatsApp inbox envelope."""
    if blob is None:
        raise InboxEnvelopeError("missing_encrypted_payload")
    raw = bytes(blob)
    min_len = 1 + _NONCE_BYTES + 16
    if len(raw) < min_len or raw[:1] != _ENVELOPE_VERSION:
        raise InboxEnvelopeError("invalid_envelope_header")
    nonce = raw[1 : 1 + _NONCE_BYTES]
    ciphertext = raw[1 + _NONCE_BYTES :]
    aad = _envelope_aad(
        phone_number_id=phone_number_id,
        wamid=wamid,
        sender_hash=sender_hash,
    )
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise InboxEnvelopeError("envelope_decrypt_failed") from exc

    try:
        data = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InboxEnvelopeError("envelope_json_invalid") from exc
    if not isinstance(data, dict):
        raise InboxEnvelopeError("envelope_not_object")

    try:
        msg_wamid = str(data["wamid"])
        from_wa_id = str(data["from_wa_id"])
        message_type = str(data["message_type"])
        text = str(data.get("text") or "")
    except KeyError as exc:
        raise InboxEnvelopeError("envelope_missing_field") from exc

    if msg_wamid != wamid or not from_wa_id:
        raise InboxEnvelopeError("envelope_identity_mismatch")

    interactive_raw = data.get("interactive_id")
    media_id_raw = data.get("media_id")
    media_mime_raw = data.get("media_mime_type")

    return InboundWhatsAppMessage(
        wamid=msg_wamid,
        phone_number_id=str(data.get("phone_number_id") or phone_number_id),
        from_wa_id=from_wa_id,
        message_type=message_type,
        text=text,
        interactive_id=str(interactive_raw) if interactive_raw is not None else None,
        media_id=str(media_id_raw) if media_id_raw is not None else None,
        media_mime_type=str(media_mime_raw) if media_mime_raw is not None else None,
    )


def sanitize_error_code(exc: BaseException, *, transient: bool) -> str:
    """Return a bounded, PII-free error code suitable for whatsapp_webhook_inbox.last_error."""
    if isinstance(exc, InboxEnvelopeError):
        raw = str(exc) or "envelope_error"
        cleaned = _ERROR_CODE_RE.sub("_", raw).strip("_")[:64]
        return cleaned or "envelope_error"
    prefix = "transient" if transient else "permanent"
    cls_name = _ERROR_CODE_RE.sub("_", type(exc).__name__).strip("_")[:48] or "Error"
    return f"{prefix}:{cls_name}"
