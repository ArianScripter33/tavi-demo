from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr

from tavi.domain.errors import NotFoundError, ValidationError
from tavi.domain.models import RequestPurpose, Role
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.requests.service import IssuanceService
from tavi.web.security import authenticate_bearer_or_web, authenticate_person_for_redemption


class CreateOrderPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reference: StrictStr
    product: StrictStr
    total_cents: StrictInt
    deposit_cents: StrictInt
    customer_alias: StrictStr = ""
    delivery_date: StrictStr | None = None
    idempotency_key: StrictStr
    order_id: StrictStr | None = None


class PatchOrderPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product: StrictStr | None = None
    delivery_date: StrictStr | None = None
    total_cents: StrictInt | None = None
    deposit_cents: StrictInt | None = None
    customer_alias: StrictStr | None = None


class CreatePaymentRequestPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: StrictStr
    order_revision: StrictInt
    idempotency_key: StrictStr
    purpose: RequestPurpose = "deposit"
    expiration_seconds: StrictInt = 1800


class CreateInvitationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intended_person_id: StrictStr
    role: Role
    ttl_hours: StrictInt = 24


class RedeemInvitationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    secret: StrictStr


def build_api_router(
    *,
    identity: IdentityService,
    orders: OrderService,
    issuance: IssuanceService | None = None,
    workers_by_binding: dict[str, ReconciliationWorker] | None = None,
) -> APIRouter:
    router = APIRouter()
    bindings = workers_by_binding or {}

    @router.post("/v1/orders", status_code=201)
    def create_order_endpoint(
        request: Request,
        payload: CreateOrderPayload,
    ) -> dict[str, Any]:
        actor, _ = authenticate_bearer_or_web(request, identity)
        return orders.create_order(
            actor=actor,
            idempotency_key=payload.idempotency_key,
            reference=payload.reference,
            product=payload.product,
            total_cents=payload.total_cents,
            deposit_cents=payload.deposit_cents,
            customer_alias=payload.customer_alias,
            delivery_date=payload.delivery_date,
            order_id=payload.order_id,
        )

    @router.patch("/v1/orders/{order_id}")
    def patch_order_endpoint(
        request: Request,
        order_id: str,
        payload: PatchOrderPayload,
        if_match: str | None = Header(default=None, alias="If-Match"),
    ) -> dict[str, Any]:
        actor, _ = authenticate_bearer_or_web(request, identity)
        if if_match is None or not if_match.strip():
            raise ValidationError("If-Match header with integer revision is required")
        cleaned = if_match.strip().strip('"')
        try:
            expected_rev = int(cleaned)
        except ValueError as exc:
            raise ValidationError("If-Match header must be a positive integer revision") from exc
        return orders.patch_order(
            actor=actor,
            order_id=order_id,
            expected_revision=expected_rev,
            product=payload.product,
            delivery_date=payload.delivery_date,
            total_cents=payload.total_cents,
            deposit_cents=payload.deposit_cents,
            customer_alias=payload.customer_alias,
        )

    @router.get("/v1/orders")
    def list_orders_endpoint(
        request: Request,
        delivery_date: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        actor, _ = authenticate_bearer_or_web(request, identity)
        items = orders.list_orders(
            actor=actor,
            delivery_date=delivery_date,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "count": len(items), "limit": limit, "offset": offset}

    @router.get("/v1/orders/{order_id}")
    def get_order_endpoint(request: Request, order_id: str) -> dict[str, Any]:
        actor, _ = authenticate_bearer_or_web(request, identity)
        return orders.get_order(actor=actor, order_id=order_id)

    @router.post("/v1/requests", status_code=201)
    def create_request_endpoint(
        request: Request,
        payload: CreatePaymentRequestPayload,
    ) -> dict[str, Any]:
        actor, _ = authenticate_bearer_or_web(request, identity)
        return orders.create_payment_request(
            actor=actor,
            order_id=payload.order_id,
            order_revision=payload.order_revision,
            idempotency_key=payload.idempotency_key,
            purpose=payload.purpose,
            expiration_seconds=payload.expiration_seconds,
        )

    @router.post("/v1/requests/{request_id}/approve")
    def approve_request_endpoint(request: Request, request_id: str) -> dict[str, Any]:
        actor, _ = authenticate_bearer_or_web(
            request,
            identity,
            require_web_session=True,
            require_csrf=True,
        )
        if issuance is not None:
            attempt = issuance.approve_and_issue(
                actor=actor,
                payment_request_id=request_id,
            )
            return {
                "attempt_id": attempt.id,
                "payment_request_id": attempt.payment_request_id,
                "status": attempt.status,
                "provider_qr_id": attempt.provider_qr_id,
                "provider_qr_string": attempt.provider_qr_string,
            }
        approval = orders.approve_payment_request(
            actor=actor,
            payment_request_id=request_id,
        )
        return {
            "approval_id": approval.id,
            "payment_request_id": approval.payment_request_id,
            "status": approval.status,
        }

    @router.post("/v1/invitations", status_code=201)
    def create_invitation_endpoint(
        request: Request,
        payload: CreateInvitationPayload,
    ) -> dict[str, Any]:
        actor, _ = authenticate_bearer_or_web(request, identity)
        inv = identity.create_invitation(
            actor=actor,
            intended_person_id=payload.intended_person_id,
            role=payload.role,
            ttl_hours=payload.ttl_hours,
        )
        return {
            "invitation_id": inv.id,
            "shop_id": inv.shop_id,
            "intended_person_id": inv.intended_person_id,
            "role": inv.role,
            "secret": inv.secret,
            "expires_at": inv.expires_at.isoformat(),
        }

    @router.post("/v1/invitations/redeem")
    def redeem_invitation_endpoint(
        request: Request,
        payload: RedeemInvitationPayload,
    ) -> dict[str, Any]:
        person_id = authenticate_person_for_redemption(request, identity)
        membership_id = identity.redeem_invitation(
            authenticated_person_id=person_id,
            raw_secret=payload.secret,
        )
        return {"membership_id": membership_id}

    @router.post("/v1/clients/{client_id}/revoke")
    def revoke_client_endpoint(request: Request, client_id: str) -> dict[str, Any]:
        actor, _ = authenticate_bearer_or_web(request, identity)
        identity.revoke_client(actor=actor, client_id=client_id)
        return {"revoked": True, "client_id": client_id}

    @router.post("/v1/members/{person_id}/offboard")
    def offboard_member_endpoint(request: Request, person_id: str) -> dict[str, Any]:
        actor, _ = authenticate_bearer_or_web(request, identity)
        identity.offboard_member(actor=actor, target_person_id=person_id)
        return {"offboarded": True, "person_id": person_id}

    @router.post("/callbacks/pey/{binding}")
    async def pey_webhook_callback(request: Request, binding: str) -> JSONResponse:
        worker = bindings.get(binding)
        if worker is None:
            raise NotFoundError("Unknown Pey callback binding")
        raw_body = await request.body()
        outcome = await run_in_threadpool(
            worker.ingest_webhook, raw_body=raw_body, headers=dict(request.headers)
        )
        if outcome == "conflict":
            return JSONResponse(status_code=409, content={"status": "conflict"})
        return JSONResponse(status_code=200, content={"status": outcome})

    return router
