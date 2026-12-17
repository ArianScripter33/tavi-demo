from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, StrictStr

from tavi.domain.errors import NotFoundError
from tavi.identity.service import IdentityService
from tavi.web.security import authenticate_bearer_or_web
from tavi.whatsapp.service import WhatsAppChannelService
from tavi.whatsapp.webhook import verify_webhook_challenge


class CreateWhatsAppLinkPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_id: StrictStr
    client_grant_id: StrictStr
    wa_id: StrictStr


def build_whatsapp_router(
    identity: IdentityService,
    whatsapp_service: WhatsAppChannelService | None = None,
    *,
    on_enqueued: Callable[[], None] | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.get("/callbacks/whatsapp", response_class=PlainTextResponse)
    def verify_whatsapp_webhook(
        hub_mode: str | None = Query(default=None, alias="hub.mode"),
        hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
        hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
    ) -> PlainTextResponse:
        if whatsapp_service is None:
            raise NotFoundError("WhatsApp Cloud API is not configured")
        challenge = verify_webhook_challenge(
            hub_mode,
            hub_verify_token,
            hub_challenge,
            expected_token=whatsapp_service.verify_token,
        )
        return PlainTextResponse(content=challenge, status_code=200)

    @router.post("/callbacks/whatsapp")
    async def receive_whatsapp_webhook(request: Request) -> JSONResponse:
        if whatsapp_service is None:
            raise NotFoundError("WhatsApp Cloud API is not configured")
        raw_body = await request.body()
        signature = request.headers.get("x-hub-signature-256")
        result = await run_in_threadpool(
            whatsapp_service.handle_webhook,
            raw_body=raw_body,
            signature_header=signature,
        )
        if on_enqueued is not None and int(result.get("processed", 0)) > 0:
            on_enqueued()
        return JSONResponse(status_code=200, content=result)

    @router.post("/v1/whatsapp/links", status_code=201)
    def create_whatsapp_link(
        request: Request,
        payload: CreateWhatsAppLinkPayload,
    ) -> dict[str, Any]:
        if whatsapp_service is None:
            raise NotFoundError("WhatsApp Cloud API is not configured")
        actor, _ = authenticate_bearer_or_web(request, identity)
        return whatsapp_service.link_phone(
            actor=actor,
            person_id=payload.person_id,
            client_grant_id=payload.client_grant_id,
            wa_id=payload.wa_id,
        )

    @router.post("/v1/whatsapp/links/{link_id}/revoke")
    def revoke_whatsapp_link(request: Request, link_id: str) -> dict[str, Any]:
        if whatsapp_service is None:
            raise NotFoundError("WhatsApp Cloud API is not configured")
        actor, _ = authenticate_bearer_or_web(request, identity)
        whatsapp_service.revoke_link(actor=actor, link_id=link_id)
        return {"revoked": True, "link_id": link_id}

    return router
