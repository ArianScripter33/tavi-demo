from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from tavi.chat.config import OpenRouterConfig
from tavi.db.connection import DEFAULT_POOL_CONFIG, PoolConfig
from tavi.domain.errors import ValidationError
from tavi.pey.config import PeyIntegrationConfig
from tavi.whatsapp.config import WhatsAppCloudConfig
from tavi.whatsapp.transcribe import (
    DEFAULT_GEMINI_BASE_URL,
    DEFAULT_GEMINI_TRANSCRIBE_MODEL,
    GeminiTranscribeConfig,
)


@dataclass(frozen=True)
class RuntimeSettings:
    """Environment-driven runtime configuration; secrets excluded from repr()."""

    database_url: str = field(repr=False)
    db_pool_min_size: int = DEFAULT_POOL_CONFIG.min_size
    db_pool_max_size: int = DEFAULT_POOL_CONFIG.max_size
    db_pool_timeout: float = DEFAULT_POOL_CONFIG.timeout
    db_pool_max_idle: float = DEFAULT_POOL_CONFIG.max_idle
    db_pool_max_lifetime: float = DEFAULT_POOL_CONFIG.max_lifetime
    public_base_url: str = "http://127.0.0.1:8000"
    host: str = "127.0.0.1"
    port: int = 8000
    whatsapp_wa_me_url: str | None = None
    enable_demo_login: bool = False
    auto_seed_demo: bool = False
    enable_pilot_login: bool = False
    enable_whatsapp_self_serve_beta: bool = False
    pey_environment: str = "sandbox"
    pey_base_url: str = "https://api.pey.mx"
    pey_integration_id: str = "pey-primary"
    pey_callback_binding: str = "primary"
    pey_api_key: str | None = field(default=None, repr=False)
    pey_webhook_secret: str | None = field(default=None, repr=False)
    pey_allow_test_account_null_id: bool = False
    whatsapp_phone_number_id: str | None = None
    whatsapp_access_token: str | None = field(default=None, repr=False)
    whatsapp_app_secret: str | None = field(default=None, repr=False)
    whatsapp_verify_token: str | None = field(default=None, repr=False)
    whatsapp_graph_api_version: str = "v27.0"
    whatsapp_base_url: str = "https://graph.facebook.com"
    openrouter_api_key: str | None = field(default=None, repr=False)
    openrouter_model: str = "meta/muse-ember-1.1"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_reasoning_effort: str = "low"
    gemini_api_key: str | None = field(default=None, repr=False)
    gemini_transcribe_model: str = DEFAULT_GEMINI_TRANSCRIBE_MODEL
    gemini_base_url: str = DEFAULT_GEMINI_BASE_URL

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> RuntimeSettings:
        source = os.environ if env is None else env
        database_url = source.get("TAVI_DATABASE_URL", "").strip()
        if not database_url:
            raise ValidationError("TAVI_DATABASE_URL environment variable is required")

        public_base_url = (
            source.get("TAVI_PUBLIC_BASE_URL", "").strip()
            or source.get("RENDER_EXTERNAL_URL", "").strip()
            or "http://127.0.0.1:8000"
        )
        host = source.get("TAVI_HOST", "127.0.0.1").strip() or "127.0.0.1"
        port_raw = source.get("TAVI_PORT", "").strip() or source.get("PORT", "").strip() or "8000"
        try:
            port = int(port_raw)
        except ValueError as exc:
            raise ValidationError("TAVI_PORT must be an integer") from exc

        wa_raw = source.get("TAVI_WHATSAPP_WA_ME_URL", "").strip()
        wa_url: str | None = None
        if wa_raw:
            if not wa_raw.startswith("https://wa.me/"):
                raise ValidationError("TAVI_WHATSAPP_WA_ME_URL must start with https://wa.me/")
            wa_url = wa_raw

        enable_demo = source.get("TAVI_ENABLE_DEMO_LOGIN", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        auto_seed_demo = source.get("TAVI_AUTO_SEED_DEMO", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        if auto_seed_demo and not enable_demo:
            raise ValidationError("TAVI_AUTO_SEED_DEMO requires TAVI_ENABLE_DEMO_LOGIN=true")
        api_key = source.get("TAVI_PEY_API_KEY", "").strip() or None
        webhook_secret = source.get("TAVI_PEY_WEBHOOK_SECRET", "").strip() or None
        wa_phone_id = source.get("TAVI_WHATSAPP_PHONE_NUMBER_ID", "").strip() or None
        wa_access_token = source.get("TAVI_WHATSAPP_ACCESS_TOKEN", "").strip() or None
        wa_app_secret = source.get("TAVI_WHATSAPP_APP_SECRET", "").strip() or None
        wa_verify_token = source.get("TAVI_WHATSAPP_VERIFY_TOKEN", "").strip() or None
        wa_graph_version = source.get("TAVI_WHATSAPP_GRAPH_API_VERSION", "v27.0").strip() or "v27.0"
        wa_base_url = (
            source.get("TAVI_WHATSAPP_BASE_URL", "https://graph.facebook.com").strip()
            or "https://graph.facebook.com"
        )
        or_api_key = (
            source.get("TAVI_OPENROUTER_API_KEY", "").strip()
            or source.get("OPENROUTER_API_KEY", "").strip()
            or None
        )
        or_model = (
            source.get("TAVI_OPENROUTER_MODEL", "meta/muse-ember-1.1").strip()
            or "meta/muse-ember-1.1"
        )
        if or_model == "meta/muse-ember-1.1:free":
            or_model = "meta/muse-ember-1.1"
        or_base_url = (
            source.get("TAVI_OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip()
            or "https://openrouter.ai/api/v1"
        )
        or_reasoning = (
            source.get("TAVI_OPENROUTER_REASONING_EFFORT", "low").strip().lower() or "low"
        )
        if or_reasoning not in {"low", "medium", "high"}:
            raise ValidationError(
                "TAVI_OPENROUTER_REASONING_EFFORT must be 'low', 'medium', or 'high'"
            )
        gemini_api_key = (
            source.get("TAVI_GEMINI_API_KEY", "").strip()
            or source.get("GEMINI_API_KEY", "").strip()
            or None
        )
        gemini_model = (
            source.get("TAVI_GEMINI_TRANSCRIBE_MODEL", DEFAULT_GEMINI_TRANSCRIBE_MODEL).strip()
            or DEFAULT_GEMINI_TRANSCRIBE_MODEL
        )
        gemini_base_url = (
            source.get("TAVI_GEMINI_BASE_URL", DEFAULT_GEMINI_BASE_URL).strip()
            or DEFAULT_GEMINI_BASE_URL
        )

        def _parse_int(key: str, default: int) -> int:
            raw = source.get(key, "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise ValidationError(f"{key} must be an integer") from exc

        def _parse_float(key: str, default: float) -> float:
            raw = source.get(key, "").strip()
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError as exc:
                raise ValidationError(f"{key} must be a number") from exc

        pool_cfg = PoolConfig(
            min_size=_parse_int("TAVI_DB_POOL_MIN_SIZE", DEFAULT_POOL_CONFIG.min_size),
            max_size=_parse_int("TAVI_DB_POOL_MAX_SIZE", DEFAULT_POOL_CONFIG.max_size),
            timeout=_parse_float("TAVI_DB_POOL_TIMEOUT", DEFAULT_POOL_CONFIG.timeout),
            max_idle=_parse_float("TAVI_DB_POOL_MAX_IDLE", DEFAULT_POOL_CONFIG.max_idle),
            max_lifetime=_parse_float(
                "TAVI_DB_POOL_MAX_LIFETIME", DEFAULT_POOL_CONFIG.max_lifetime
            ),
        )

        return cls(
            database_url=database_url,
            db_pool_min_size=pool_cfg.min_size,
            db_pool_max_size=pool_cfg.max_size,
            db_pool_timeout=pool_cfg.timeout,
            db_pool_max_idle=pool_cfg.max_idle,
            db_pool_max_lifetime=pool_cfg.max_lifetime,
            public_base_url=public_base_url.rstrip("/"),
            host=host,
            port=port,
            whatsapp_wa_me_url=wa_url,
            enable_demo_login=enable_demo,
            auto_seed_demo=auto_seed_demo,
            enable_pilot_login=source.get("TAVI_ENABLE_PILOT_LOGIN", "").strip().lower()
            in {"1", "true", "yes"},
            enable_whatsapp_self_serve_beta=source.get("TAVI_ENABLE_WHATSAPP_SELF_SERVE_BETA", "")
            .strip()
            .lower()
            in {"1", "true", "yes"},
            pey_environment=source.get("TAVI_PEY_ENV", "sandbox").strip() or "sandbox",
            pey_base_url=source.get("TAVI_PEY_BASE_URL", "https://api.pey.mx").strip(),
            pey_integration_id=source.get("TAVI_PEY_INTEGRATION_ID", "pey-primary").strip(),
            pey_callback_binding=source.get("TAVI_PEY_BINDING", "primary").strip() or "primary",
            pey_api_key=api_key,
            pey_webhook_secret=webhook_secret,
            pey_allow_test_account_null_id=source.get("TAVI_PEY_ALLOW_TEST_ACCOUNT_NULL_ID", "")
            .strip()
            .lower()
            in {"1", "true", "yes"},
            whatsapp_phone_number_id=wa_phone_id,
            whatsapp_access_token=wa_access_token,
            whatsapp_app_secret=wa_app_secret,
            whatsapp_verify_token=wa_verify_token,
            whatsapp_graph_api_version=wa_graph_version,
            whatsapp_base_url=wa_base_url,
            openrouter_api_key=or_api_key,
            openrouter_model=or_model,
            openrouter_base_url=or_base_url,
            openrouter_reasoning_effort=or_reasoning,
            gemini_api_key=gemini_api_key,
            gemini_transcribe_model=gemini_model,
            gemini_base_url=gemini_base_url,
        )

    def to_pool_config(self) -> PoolConfig:
        return PoolConfig(
            min_size=self.db_pool_min_size,
            max_size=self.db_pool_max_size,
            timeout=self.db_pool_timeout,
            max_idle=self.db_pool_max_idle,
            max_lifetime=self.db_pool_max_lifetime,
        )

    def to_pey_config(self) -> PeyIntegrationConfig | None:
        if not self.pey_api_key or not self.pey_webhook_secret:
            return None
        return PeyIntegrationConfig(
            environment=self.pey_environment,
            integration_id=self.pey_integration_id,
            base_url=self.pey_base_url,
            api_key=self.pey_api_key,
            webhook_secret=self.pey_webhook_secret,
            allow_test_account_null_id=self.pey_allow_test_account_null_id,
        )

    def to_whatsapp_config(self) -> WhatsAppCloudConfig | None:
        phone_id = self.whatsapp_phone_number_id
        access_token = self.whatsapp_access_token
        app_secret = self.whatsapp_app_secret
        verify_token = self.whatsapp_verify_token
        if (
            phone_id is None
            and access_token is None
            and app_secret is None
            and verify_token is None
        ):
            return None
        if phone_id is None or access_token is None or app_secret is None or verify_token is None:
            raise ValidationError(
                "Partial WhatsApp Cloud API config: set TAVI_WHATSAPP_PHONE_NUMBER_ID, "
                "TAVI_WHATSAPP_ACCESS_TOKEN, TAVI_WHATSAPP_APP_SECRET, and "
                "TAVI_WHATSAPP_VERIFY_TOKEN together"
            )
        return WhatsAppCloudConfig(
            phone_number_id=phone_id,
            access_token=access_token,
            app_secret=app_secret,
            verify_token=verify_token,
            graph_api_version=self.whatsapp_graph_api_version,
            base_url=self.whatsapp_base_url,
        )

    def to_openrouter_config(self) -> OpenRouterConfig | None:
        if not self.openrouter_api_key:
            return None
        return OpenRouterConfig(
            api_key=self.openrouter_api_key,
            model=self.openrouter_model,
            base_url=self.openrouter_base_url,
            reasoning_effort=self.openrouter_reasoning_effort,
            app_url=self.public_base_url,
        )

    def to_gemini_transcribe_config(self) -> GeminiTranscribeConfig | None:
        if not self.gemini_api_key:
            return None
        return GeminiTranscribeConfig(
            api_key=self.gemini_api_key,
            model=self.gemini_transcribe_model,
            base_url=self.gemini_base_url,
        )
