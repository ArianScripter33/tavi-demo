from __future__ import annotations

import base64
import logging
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import httpx

from tavi.domain.errors import ValidationError

_LOGGER = logging.getLogger(__name__)

DEFAULT_GEMINI_TRANSCRIBE_MODEL = "gemini-transcribe-1"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_TRANSCRIBE_VOCABULARY: tuple[str, ...] = (
    "TAVI",
    "CoDi",
    "Pey",
    "CLABE",
    "Banxico",
    "MXN",
    "SPEI",
    "anticipo",
    "quincena",
    "gelish",
    "minisplit",
    "fisioterapia",
    "A17",
    "B18",
)
MAX_TRANSCRIBE_AUDIO_BYTES = 5 * 1024 * 1024

_SUPPORTED_AUDIO_MIMES: frozenset[str] = frozenset(
    {
        "audio/ogg",
        "audio/opus",
        "audio/mpeg",
        "audio/mp3",
        "audio/m4a",
        "audio/aac",
        "audio/wav",
        "audio/flac",
        "audio/aiff",
        "audio/webm",
    }
)
_MIME_ALIASES: dict[str, str] = {
    "audio/mp4": "audio/m4a",
    "audio/x-m4a": "audio/m4a",
    "audio/x-wav": "audio/wav",
    "audio/vorbis": "audio/ogg",
    "application/ogg": "audio/ogg",
}


def normalize_audio_mime_type(raw_mime: str | None) -> str:
    """Normalize a WhatsApp MIME header (e.g. 'audio/ogg; codecs=opus') for Gemini Transcribe."""
    if raw_mime is None or not raw_mime.strip():
        return "audio/ogg"
    base_mime = raw_mime.split(";", 1)[0].strip().lower()
    mapped = _MIME_ALIASES.get(base_mime, base_mime)
    if mapped not in _SUPPORTED_AUDIO_MIMES:
        raise ValidationError(f"Unsupported audio MIME type for transcription: {base_mime}")
    return mapped


@dataclass(frozen=True)
class GeminiTranscribeConfig:
    """Isolated Gemini Transcribe 1 Interactions API config; API key excluded from repr()."""

    api_key: str = field(repr=False)
    model: str = DEFAULT_GEMINI_TRANSCRIBE_MODEL
    base_url: str = DEFAULT_GEMINI_BASE_URL
    api_version: str = "v1beta"
    language_codes: tuple[str, ...] = ("es-419",)
    custom_vocabulary: tuple[str, ...] = DEFAULT_TRANSCRIBE_VOCABULARY
    mode: Literal["smart", "verbatim"] = "smart"
    timeout_seconds: float = 25.0

    def __post_init__(self) -> None:
        if not self.api_key.strip():
            raise ValidationError("gemini api_key is required")
        if not self.model.strip():
            raise ValidationError("gemini transcribe model is required")
        cleaned_base = self.base_url.strip().rstrip("/")
        if not cleaned_base.startswith(("https://", "http://")):
            raise ValidationError("gemini base_url must start with https:// or http://")
        if self.timeout_seconds <= 0:
            raise ValidationError("gemini timeout_seconds must be positive")
        object.__setattr__(self, "base_url", cleaned_base)


class AudioTranscriberPort(Protocol):
    def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str | None = None,
    ) -> str | None: ...


def extract_interaction_text(payload: object) -> str | None:
    """Extract concatenated text from a Gemini Interactions REST API response."""
    if not isinstance(payload, dict):
        return None
    top_text = payload.get("output_text")
    if isinstance(top_text, str) and top_text.strip():
        return top_text.strip()

    chunks: list[str] = []
    steps = payload.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict):
                continue
            content_list = step.get("content")
            if not isinstance(content_list, list):
                continue
            for block in content_list:
                if not isinstance(block, dict):
                    continue
                if block.get("type") in {None, "text"}:
                    text_val = block.get("text")
                    if isinstance(text_val, str) and text_val.strip():
                        chunks.append(text_val.strip())

    if not chunks:
        outputs = payload.get("outputs")
        if isinstance(outputs, list):
            for block in outputs:
                if isinstance(block, dict) and block.get("type") in {None, "text"}:
                    text_val = block.get("text")
                    if isinstance(text_val, str) and text_val.strip():
                        chunks.append(text_val.strip())

    joined = " ".join(chunks).strip()
    return joined or None


class GeminiAudioTranscriber:
    """Ephemeral in-memory audio transcriber backed by Gemini Transcribe 1 Interactions REST."""

    def __init__(
        self,
        config: GeminiTranscribeConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._config = config
        self._transport = transport

    def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str | None = None,
    ) -> str | None:
        if not audio_bytes or len(audio_bytes) > MAX_TRANSCRIBE_AUDIO_BYTES:
            _LOGGER.warning(
                "Skipping voice transcription due to empty or oversized audio bytes=%s",
                len(audio_bytes),
            )
            return None
        try:
            normalized_mime = normalize_audio_mime_type(mime_type)
        except ValidationError:
            _LOGGER.warning("Skipping voice transcription due to unsupported audio MIME")
            return None

        transcription_cfg: dict[str, Any] = {"mode": self._config.mode}
        if self._config.language_codes:
            transcription_cfg["language_codes"] = list(self._config.language_codes)
        if self._config.custom_vocabulary:
            transcription_cfg["custom_vocabulary"] = list(self._config.custom_vocabulary)

        payload: dict[str, Any] = {
            "model": self._config.model,
            "input": [
                {
                    "type": "audio",
                    "data": base64.b64encode(audio_bytes).decode("ascii"),
                    "mime_type": normalized_mime,
                }
            ],
            "store": False,
            "generation_config": {
                "transcription_config": transcription_cfg,
            },
        }
        endpoint = f"/{self._config.api_version}/interactions"
        headers = {
            "x-goog-api-key": self._config.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        timeout = httpx.Timeout(
            connect=min(10.0, self._config.timeout_seconds),
            read=self._config.timeout_seconds,
            write=min(15.0, self._config.timeout_seconds),
            pool=min(10.0, self._config.timeout_seconds),
        )
        try:
            with httpx.Client(
                base_url=self._config.base_url,
                timeout=timeout,
                transport=self._transport,
            ) as client:
                response = client.post(endpoint, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            _LOGGER.warning("Gemini transcribe request error=%s", type(exc).__name__)
            return None

        if not (200 <= response.status_code < 300):
            _LOGGER.warning("Gemini transcribe failed status=%s", response.status_code)
            return None

        try:
            data = response.json()
        except ValueError:
            _LOGGER.warning("Gemini transcribe returned non-JSON body")
            return None
        return extract_interaction_text(data)
