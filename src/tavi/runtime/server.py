from __future__ import annotations

import uvicorn
from fastapi import FastAPI

from tavi.chat.deterministic import DeterministicChatAgent
from tavi.chat.openrouter import OpenRouterChatAgent
from tavi.db.migrations import apply_migrations
from tavi.domain.errors import ValidationError
from tavi.domain.ports import ChatAgentPort
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.pey.issue import PeyQrIssuer
from tavi.pey.transactions import PeyTransactionClient
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.requests.service import IssuanceService
from tavi.runtime.demo_boot import ensure_synthetic_demo_seeded
from tavi.runtime.settings import RuntimeSettings
from tavi.web.app import create_app
from tavi.whatsapp.client import WhatsAppCloudClient
from tavi.whatsapp.service import WhatsAppChannelService
from tavi.whatsapp.transcribe import GeminiAudioTranscriber


def create_runtime_app(settings: RuntimeSettings | None = None) -> FastAPI:
    cfg = settings or RuntimeSettings.from_env()
    pey_cfg = cfg.to_pey_config()
    or_cfg = cfg.to_openrouter_config()
    wa_cfg = cfg.to_whatsapp_config()
    gemini_cfg = cfg.to_gemini_transcribe_config()
    if cfg.enable_demo_login and pey_cfg is not None:
        raise ValidationError("TAVI_ENABLE_DEMO_LOGIN cannot be enabled with live Pey credentials")
    if cfg.enable_whatsapp_self_serve_beta and pey_cfg is not None:
        raise ValidationError(
            "TAVI_ENABLE_WHATSAPP_SELF_SERVE_BETA cannot be enabled with live Pey credentials"
        )
    if (
        cfg.enable_pilot_login
        and not cfg.public_base_url.lower().startswith("https://")
        and cfg.host not in {"127.0.0.1", "::1", "localhost"}
    ):
        raise ValidationError("HTTP pilot login requires a loopback bind")
    apply_migrations(cfg.database_url)
    if cfg.auto_seed_demo:
        ensure_synthetic_demo_seeded(cfg.database_url)

    identity = IdentityService(cfg.database_url)
    orders = OrderService(cfg.database_url, identity)
    chat_agent: ChatAgentPort | None = None
    if or_cfg is not None:
        chat_agent = OpenRouterChatAgent(
            or_cfg,
            orders,
            fallback=DeterministicChatAgent(orders),
        )

    whatsapp_service: WhatsAppChannelService | None = None
    if wa_cfg is not None:
        transcriber = GeminiAudioTranscriber(gemini_cfg) if gemini_cfg is not None else None
        whatsapp_service = WhatsAppChannelService(
            cfg.database_url,
            config=wa_cfg,
            orders=orders,
            client=WhatsAppCloudClient(wa_cfg),
            public_base_url=cfg.public_base_url,
            chat_agent=chat_agent,
            transcriber=transcriber,
            enable_self_serve_beta=cfg.enable_whatsapp_self_serve_beta,
            issue_beta_handoff=(
                (
                    lambda shop_id, person_id: identity.issue_beta_handoff_code(
                        shop_id=shop_id,
                        person_id=person_id,
                    )
                )
                if cfg.enable_whatsapp_self_serve_beta
                else None
            ),
        )

    issuance: IssuanceService | None = None
    workers: dict[str, ReconciliationWorker] = {}
    if pey_cfg is not None:
        issuance = IssuanceService(cfg.database_url, identity, PeyQrIssuer(pey_cfg))
        workers[cfg.pey_callback_binding] = ReconciliationWorker(
            cfg.database_url,
            pey_cfg,
            PeyTransactionClient(pey_cfg),
            on_payment_applied=(
                whatsapp_service.notify_payment_applied if whatsapp_service is not None else None
            ),
        )

    enable_beta_sandbox_approval = pey_cfg is None and (
        cfg.enable_demo_login or cfg.enable_whatsapp_self_serve_beta
    )

    return create_app(
        cfg.database_url,
        identity=identity,
        orders=orders,
        pool_config=cfg.to_pool_config(),
        issuance=issuance,
        workers_by_binding=workers,
        public_base_url=cfg.public_base_url,
        whatsapp_wa_me_url=cfg.whatsapp_wa_me_url,
        whatsapp_service=whatsapp_service,
        chat_agent=chat_agent,
        enable_demo_login=cfg.enable_demo_login,
        enable_pilot_login=cfg.enable_pilot_login,
        enable_beta_sandbox_approval=enable_beta_sandbox_approval,
        on_beta_payment_simulated=(
            whatsapp_service.notify_payment_applied if whatsapp_service is not None else None
        ),
        mount_mcp=True,
    )


def main() -> None:
    settings = RuntimeSettings.from_env()
    app = create_runtime_app(settings)
    if settings.enable_pilot_login:
        uvicorn.run(
            app, host=settings.host, port=settings.port, forwarded_allow_ips="127.0.0.1,::1"
        )
    else:
        uvicorn.run(app, host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
