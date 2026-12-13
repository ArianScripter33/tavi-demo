from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any

import psycopg
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from tavi.db.connection import transaction
from tavi.domain.errors import (
    AccountInactiveError,
    ConflictError,
    ForbiddenError,
    IdempotencyConflictError,
    NotFoundError,
    ValidationError,
    VersionConflictError,
)
from tavi.domain.models import (
    ActorContext,
    ApprovalRecord,
    OrderRecord,
    PaymentAppliedNotice,
    PaymentRequestRecord,
    RequestPurpose,
    Role,
)
from tavi.domain.money import SUPPORTED_CURRENCY, is_strict_int, require_positive_cents
from tavi.domain.projections import to_kitchen_order_view, to_owner_order_view
from tavi.identity.service import IdentityService

_APPROVABLE_REQUEST_STATES: frozenset[str] = frozenset(
    {"draft", "awaiting_confirmation", "requested"}
)
_ORDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CLABE_18_RE = re.compile(r"(?<!\d)\d{18}(?!\d)")
_PHONE_10_RE = re.compile(r"(?<!\d)\d{10}(?!\d)")
_MAX_REFERENCE_LEN = 32
_MAX_ALIAS_LEN = 64
_MAX_PRODUCT_LEN = 120
_MAX_IDEMPOTENCY_LEN = 128
_MAX_DELIVERY_DATE_LEN = 32
_MAX_ORDER_REVISION = 2_147_483_647
_MAX_EXPIRATION_SECONDS = 2_592_000


def _validate_order_text_fields(
    *,
    reference: str | None = None,
    product: str | None = None,
    customer_alias: str | None = None,
    delivery_date: str | None = None,
    idempotency_key: str | None = None,
    order_id: str | None = None,
) -> None:
    if order_id is not None and not _ORDER_ID_RE.fullmatch(order_id):
        raise ValidationError("order_id must match ^[A-Za-z0-9_-]{1,64}$")
    if idempotency_key is not None and len(idempotency_key) > _MAX_IDEMPOTENCY_LEN:
        raise ValidationError("idempotency_key exceeds maximum length")
    if reference is not None:
        if len(reference) > _MAX_REFERENCE_LEN:
            raise ValidationError("reference exceeds maximum length")
        if "@" in reference or _CLABE_18_RE.search(reference) or _PHONE_10_RE.search(reference):
            raise ValidationError("reference must not contain email, phone, or CLABE patterns")
    if product is not None and len(product) > _MAX_PRODUCT_LEN:
        raise ValidationError("product exceeds maximum length")
    if customer_alias is not None and len(customer_alias) > _MAX_ALIAS_LEN:
        raise ValidationError("customer_alias exceeds maximum length")
    if delivery_date is not None and len(delivery_date) > _MAX_DELIVERY_DATE_LEN:
        raise ValidationError("delivery_date exceeds maximum length")


def _request_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _row_to_order(row: dict[str, Any]) -> OrderRecord:
    return OrderRecord(
        id=str(row["id"]),
        shop_id=str(row["shop_id"]),
        reference=str(row["reference"]),
        customer_alias=str(row["customer_alias"]),
        product=str(row["product"]),
        delivery_date=str(row["delivery_date"]) if row["delivery_date"] is not None else None,
        total_cents=int(row["total_cents"]),
        deposit_cents=int(row["deposit_cents"]),
        deposit_applied_cents=int(row["deposit_applied_cents"]),
        ready_to_prepare=bool(row["ready_to_prepare"]),
        revision=int(row["revision"]),
        updated_at=row["updated_at"],
    )


def _row_to_payment_request(row: dict[str, Any]) -> PaymentRequestRecord:
    return PaymentRequestRecord(
        id=str(row["id"]),
        shop_id=str(row["shop_id"]),
        order_id=str(row["order_id"]),
        order_revision=int(row["order_revision"]),
        purpose=row["purpose"],
        amount_cents=int(row["amount_cents"]),
        currency=str(row["currency"]),
        bank_account_id=str(row["bank_account_id"]),
        masked_destination=str(row["masked_destination"]),
        expiration_seconds=int(row["expiration_seconds"]),
        state=row["state"],
        created_by_person_id=str(row["created_by_person_id"]),
        updated_at=row["updated_at"],
    )


class OrderService:
    """Core order, draft payment request, and human approval service."""

    def __init__(self, dsn: str, identity: IdentityService) -> None:
        self._dsn = dsn
        self._identity = identity

    def _project_for_role(
        self,
        verified_role: Role,
        order: OrderRecord,
        *,
        review_status: str = "none",
    ) -> dict[str, Any]:
        if verified_role == "owner":
            return to_owner_order_view(order, review_status=review_status)
        return to_kitchen_order_view(order)

    @staticmethod
    def _has_receipts_table(conn: psycopg.Connection[dict[str, Any]]) -> bool:
        exists = conn.execute("SELECT to_regclass('public.payment_receipts') AS tbl").fetchone()
        return exists is not None and exists["tbl"] is not None

    def create_order(
        self,
        *,
        actor: ActorContext,
        idempotency_key: str,
        reference: str,
        product: str,
        total_cents: int,
        deposit_cents: int,
        customer_alias: str = "",
        delivery_date: str | None = None,
        order_id: str | None = None,
        command_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        if "orders:write" not in actor.scopes:
            raise ForbiddenError("Missing orders:write scope")
        if not idempotency_key.strip():
            raise ValidationError("idempotency_key is required")
        if not reference.strip() or not product.strip():
            raise ValidationError("reference and product are required")
        _validate_order_text_fields(
            reference=reference,
            product=product,
            customer_alias=customer_alias,
            delivery_date=delivery_date,
            idempotency_key=idempotency_key,
            order_id=order_id,
        )
        total = require_positive_cents(total_cents, field_name="total_cents")
        deposit = require_positive_cents(deposit_cents, field_name="deposit_cents")
        if deposit > total:
            raise ValidationError("deposit_cents cannot exceed total_cents")

        fingerprint = command_fingerprint or _request_hash(
            {
                "reference": reference,
                "product": product,
                "total_cents": total,
                "deposit_cents": deposit,
                "customer_alias": customer_alias,
                "delivery_date": delivery_date,
            }
        )

        with transaction(self._dsn) as conn:
            verified_role = self._identity.lock_and_verify_actor(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only owners can create orders")

            new_id = order_id or f"ord_{uuid.uuid4().hex[:16]}"
            claimed = conn.execute(
                """
                INSERT INTO idempotency_records (
                    shop_id, operation, idempotency_key,
                    request_hash, resource_id, response_json
                )
                VALUES (%s, 'create_order', %s, %s, %s, '{}'::jsonb)
                ON CONFLICT (shop_id, operation, idempotency_key) DO NOTHING
                RETURNING resource_id
                """,
                (actor.shop_id, idempotency_key, fingerprint, new_id),
            ).fetchone()
            if claimed is None:
                idem = conn.execute(
                    """
                    SELECT request_hash, resource_id FROM idempotency_records
                    WHERE shop_id = %s AND operation = 'create_order' AND idempotency_key = %s
                    FOR UPDATE
                    """,
                    (actor.shop_id, idempotency_key),
                ).fetchone()
                if idem is None:
                    raise NotFoundError("Idempotency record not found")
                if str(idem["request_hash"]) != fingerprint:
                    raise IdempotencyConflictError(
                        "Idempotency key already used with different order payload"
                    )
                existing_row = conn.execute(
                    "SELECT * FROM orders WHERE id = %s AND shop_id = %s",
                    (idem["resource_id"], actor.shop_id),
                ).fetchone()
                if existing_row is None:
                    raise NotFoundError("Order referenced by idempotency key not found")
                return self._project_for_role(verified_role, _row_to_order(existing_row))

            try:
                row = conn.execute(
                    """
                    INSERT INTO orders (
                        id, shop_id, reference, customer_alias, product, delivery_date,
                        total_cents, deposit_cents, deposit_applied_cents,
                        ready_to_prepare, revision
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0, FALSE, 1)
                    RETURNING *
                    """,
                    (
                        new_id,
                        actor.shop_id,
                        reference,
                        customer_alias,
                        product,
                        delivery_date,
                        total,
                        deposit,
                    ),
                ).fetchone()
            except UniqueViolation as exc:
                raise ConflictError("Order reference or ID already exists for this shop") from exc
            if row is None:
                raise NotFoundError("Order insertion did not return a row")
            order = _row_to_order(row)
            projected = self._project_for_role(verified_role, order)

            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, actor_client_id,
                    action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, %s, 'order_created', 'order', %s, %s)
                """,
                (
                    actor.shop_id,
                    actor.person_id,
                    actor.client_id,
                    order.id,
                    Jsonb({"revision": order.revision, "deposit_cents": order.deposit_cents}),
                ),
            )
            return projected

    def get_order_for_command(
        self,
        *,
        actor: ActorContext,
        idempotency_key: str,
        command_fingerprint: str,
    ) -> dict[str, Any] | None:
        if "orders:read" not in actor.scopes:
            raise ForbiddenError("Missing orders:read scope")
        with transaction(self._dsn) as conn:
            if self._identity.verify_actor_readonly(conn, actor) != "owner":
                raise ForbiddenError("Only owners can recover order commands")
            record = conn.execute(
                """
                SELECT request_hash, resource_id FROM idempotency_records
                WHERE shop_id = %s AND operation = 'create_order' AND idempotency_key = %s
                """,
                (actor.shop_id, idempotency_key),
            ).fetchone()
        if record is None:
            return None
        if record["request_hash"] != command_fingerprint:
            raise IdempotencyConflictError("Chat turn already used with different input")
        return self.get_order(actor=actor, order_id=str(record["resource_id"]))

    def get_order(self, *, actor: ActorContext, order_id: str) -> dict[str, Any]:
        if "orders:read" not in actor.scopes:
            raise ForbiddenError("Missing orders:read scope")
        with transaction(self._dsn) as conn:
            verified_role = self._identity.verify_actor_readonly(conn, actor)
            has_receipts = verified_role == "owner" and self._has_receipts_table(conn)
            if has_receipts:
                row = conn.execute(
                    """
                    SELECT o.*,
                           EXISTS(
                               SELECT 1 FROM payment_receipts pr
                               WHERE pr.order_id = o.id AND pr.outcome = 'in_review'
                           ) AS has_review
                    FROM orders o
                    WHERE o.id = %s AND o.shop_id = %s
                    """,
                    (order_id, actor.shop_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT *, FALSE AS has_review FROM orders WHERE id = %s AND shop_id = %s",
                    (order_id, actor.shop_id),
                ).fetchone()
            if row is None:
                raise NotFoundError("Order not found")
            if verified_role == "kitchen":
                assigned = conn.execute(
                    """
                    SELECT 1 FROM order_assignments
                    WHERE shop_id = %s AND order_id = %s AND person_id = %s
                    """,
                    (actor.shop_id, order_id, actor.person_id),
                ).fetchone()
                if assigned is None:
                    raise NotFoundError("Order not assigned to this user")
            review_status = "needs_review" if bool(row["has_review"]) else "none"
            return self._project_for_role(
                verified_role, _row_to_order(row), review_status=review_status
            )

    def list_orders(
        self,
        *,
        actor: ActorContext,
        delivery_date: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if "orders:read" not in actor.scopes:
            raise ForbiddenError("Missing orders:read scope")
        if limit <= 0 or limit > 100:
            raise ValidationError("limit must be between 1 and 100")
        if offset < 0:
            raise ValidationError("offset must be non-negative")

        with transaction(self._dsn) as conn:
            verified_role = self._identity.verify_actor_readonly(conn, actor)
            has_receipts = verified_role == "owner" and self._has_receipts_table(conn)
            params: list[Any] = [actor.shop_id]
            if verified_role == "owner":
                if has_receipts:
                    sql = (
                        "SELECT o.*, EXISTS("
                        "SELECT 1 FROM payment_receipts pr "
                        "WHERE pr.order_id = o.id AND pr.outcome = 'in_review'"
                        ") AS has_review FROM orders o WHERE o.shop_id = %s"
                    )
                else:
                    sql = "SELECT o.*, FALSE AS has_review FROM orders o WHERE o.shop_id = %s"
            else:
                sql = (
                    "SELECT o.*, FALSE AS has_review FROM orders o "
                    "JOIN order_assignments oa "
                    "  ON oa.shop_id = o.shop_id AND oa.order_id = o.id "
                    "WHERE o.shop_id = %s AND oa.person_id = %s"
                )
                params.append(actor.person_id)

            if delivery_date is not None:
                sql += " AND o.delivery_date = %s"
                params.append(delivery_date)

            sql += " ORDER BY o.id ASC LIMIT %s OFFSET %s"
            params.extend([limit, offset])

            rows = conn.execute(sql, tuple(params)).fetchall()
            return [
                self._project_for_role(
                    verified_role,
                    _row_to_order(row),
                    review_status="needs_review" if bool(row["has_review"]) else "none",
                )
                for row in rows
            ]

    def patch_order(
        self,
        *,
        actor: ActorContext,
        order_id: str,
        expected_revision: int,
        product: str | None = None,
        delivery_date: str | None = None,
        total_cents: int | None = None,
        deposit_cents: int | None = None,
        customer_alias: str | None = None,
    ) -> dict[str, Any]:
        """Optimistic concurrency update (If-Match); bumps revision and invalidates approvals."""
        if "orders:write" not in actor.scopes:
            raise ForbiddenError("Missing orders:write scope")
        if not is_strict_int(expected_revision) or expected_revision < 1:
            raise ValidationError("expected_revision must be a positive integer")

        proposal: dict[str, Any] = {}
        if product is not None:
            proposal["product"] = product
        if delivery_date is not None:
            proposal["delivery_date"] = delivery_date
        if total_cents is not None:
            proposal["total_cents"] = require_positive_cents(total_cents, field_name="total_cents")
        if deposit_cents is not None:
            proposal["deposit_cents"] = require_positive_cents(
                deposit_cents, field_name="deposit_cents"
            )
        if customer_alias is not None:
            proposal["customer_alias"] = customer_alias
        if not proposal:
            raise ValidationError("At least one field must be provided for patch")

        with transaction(self._dsn) as conn:
            # Canonical lock order: memberships -> client_grants -> orders -> approvals
            verified_role = self._identity.lock_and_verify_actor(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only owners can edit orders")

            row = conn.execute(
                "SELECT * FROM orders WHERE id = %s AND shop_id = %s FOR UPDATE",
                (order_id, actor.shop_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("Order not found")

            current = _row_to_order(row)
            if current.revision != expected_revision:
                raise VersionConflictError(
                    "Order revision changed since it was read",
                    current_revision=current.revision,
                    current_state=self._project_for_role(verified_role, current),
                    preserved_proposal=proposal,
                )

            new_total = proposal.get("total_cents", current.total_cents)
            new_deposit = proposal.get("deposit_cents", current.deposit_cents)
            if new_deposit > new_total:
                raise ValidationError("deposit_cents cannot exceed total_cents")

            updated_row = conn.execute(
                """
                UPDATE orders
                SET product = %s,
                    delivery_date = %s,
                    total_cents = %s,
                    deposit_cents = %s,
                    customer_alias = %s,
                    revision = revision + 1,
                    updated_at = NOW()
                WHERE id = %s AND shop_id = %s
                RETURNING *
                """,
                (
                    proposal.get("product", current.product),
                    proposal.get("delivery_date", current.delivery_date),
                    new_total,
                    new_deposit,
                    proposal.get("customer_alias", current.customer_alias),
                    order_id,
                    actor.shop_id,
                ),
            ).fetchone()
            if updated_row is None:
                raise NotFoundError("Order update did not return a row")
            updated = _row_to_order(updated_row)

            # Invalidate any prior valid approvals for this order (CurrentConsent invariant).
            conn.execute(
                """
                UPDATE approvals
                SET status = 'invalidated', invalidated_at = NOW()
                WHERE shop_id = %s AND order_id = %s AND status = 'valid'
                """,
                (actor.shop_id, order_id),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, actor_client_id,
                    action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, %s, 'order_patched', 'order', %s, %s)
                """,
                (
                    actor.shop_id,
                    actor.person_id,
                    actor.client_id,
                    order_id,
                    Jsonb({"from_revision": current.revision, "to_revision": updated.revision}),
                ),
            )
            return self._project_for_role(verified_role, updated)

    def create_payment_request(
        self,
        *,
        actor: ActorContext,
        order_id: str,
        order_revision: int,
        idempotency_key: str,
        purpose: RequestPurpose = "deposit",
        expiration_seconds: int = 1800,
    ) -> dict[str, Any]:
        """Prepare a draft request, idempotent per key and unique per order revision/purpose."""
        if "requests:prepare" not in actor.scopes:
            raise ForbiddenError("Missing requests:prepare scope")
        if not idempotency_key.strip():
            raise ValidationError("idempotency_key is required")
        _validate_order_text_fields(idempotency_key=idempotency_key)
        if not is_strict_int(order_revision) or not (1 <= order_revision <= _MAX_ORDER_REVISION):
            raise ValidationError("order_revision must be a valid positive 32-bit integer")
        if not is_strict_int(expiration_seconds) or not (
            1 <= expiration_seconds <= _MAX_EXPIRATION_SECONDS
        ):
            raise ValidationError(
                f"expiration_seconds must be between 1 and {_MAX_EXPIRATION_SECONDS}"
            )

        fingerprint = _request_hash(
            {
                "order_id": order_id,
                "order_revision": order_revision,
                "purpose": purpose,
                "expiration_seconds": expiration_seconds,
            }
        )

        with transaction(self._dsn) as conn:
            verified_role = self._identity.lock_and_verify_actor(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only owners can prepare payment requests")

            order_row = conn.execute(
                "SELECT * FROM orders WHERE id = %s AND shop_id = %s FOR UPDATE",
                (order_id, actor.shop_id),
            ).fetchone()
            if order_row is None:
                raise NotFoundError("Order not found")

            idem = conn.execute(
                """
                SELECT request_hash, resource_id FROM idempotency_records
                WHERE shop_id = %s AND operation = 'create_payment_request' AND idempotency_key = %s
                FOR UPDATE
                """,
                (actor.shop_id, idempotency_key),
            ).fetchone()
            if idem is not None:
                if str(idem["request_hash"]) != fingerprint:
                    raise IdempotencyConflictError(
                        "Idempotency key already used with different request payload"
                    )
                req_row = conn.execute(
                    "SELECT * FROM payment_requests WHERE id = %s AND shop_id = %s",
                    (idem["resource_id"], actor.shop_id),
                ).fetchone()
                if req_row is None:
                    raise NotFoundError("Payment request not found")
                return self._serialize_payment_request(_row_to_payment_request(req_row))

            order = _row_to_order(order_row)
            if order.revision != order_revision:
                raise VersionConflictError(
                    "Order revision mismatch while preparing payment request",
                    current_revision=order.revision,
                    current_state=self._project_for_role(verified_role, order),
                    preserved_proposal={"order_id": order_id, "order_revision": order_revision},
                )

            shop_row = conn.execute(
                "SELECT active_bank_account_id, masked_destination FROM shops WHERE id = %s",
                (actor.shop_id,),
            ).fetchone()
            if shop_row is None or not shop_row["active_bank_account_id"]:
                raise AccountInactiveError("Shop has no configured receiving bank account")

            # Order row is locked FOR UPDATE, serializing active-request creation for this order.
            existing_active = conn.execute(
                """
                SELECT * FROM payment_requests
                WHERE shop_id = %s AND order_id = %s AND order_revision = %s AND purpose = %s
                  AND state NOT IN ('cancelled', 'expired')
                FOR UPDATE
                """,
                (actor.shop_id, order_id, order_revision, purpose),
            ).fetchone()
            if existing_active is not None:
                serialized = self._serialize_payment_request(
                    _row_to_payment_request(existing_active)
                )
                claimed = conn.execute(
                    """
                    INSERT INTO idempotency_records (
                        shop_id, operation, idempotency_key,
                        request_hash, resource_id, response_json
                    )
                    VALUES (%s, 'create_payment_request', %s, %s, %s, '{}'::jsonb)
                    ON CONFLICT (shop_id, operation, idempotency_key) DO NOTHING
                    RETURNING resource_id
                    """,
                    (
                        actor.shop_id,
                        idempotency_key,
                        fingerprint,
                        existing_active["id"],
                    ),
                ).fetchone()
                if claimed is None:
                    existing_idem = conn.execute(
                        """
                        SELECT request_hash FROM idempotency_records
                        WHERE shop_id = %s AND operation = 'create_payment_request'
                          AND idempotency_key = %s
                        """,
                        (actor.shop_id, idempotency_key),
                    ).fetchone()
                    if (
                        existing_idem is not None
                        and str(existing_idem["request_hash"]) != fingerprint
                    ):
                        raise IdempotencyConflictError(
                            "Idempotency key already used with different request payload"
                        )
                return serialized

            amount_cents = (
                order.deposit_cents
                if purpose == "deposit"
                else max(1, order.total_cents - order.deposit_applied_cents)
            )
            req_id = f"req_{uuid.uuid4().hex[:16]}"
            inserted = conn.execute(
                """
                INSERT INTO payment_requests (
                    id, shop_id, order_id, order_revision, purpose, amount_cents, currency,
                    bank_account_id, masked_destination, expiration_seconds,
                    state, created_by_person_id
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'awaiting_confirmation', %s)
                RETURNING *
                """,
                (
                    req_id,
                    actor.shop_id,
                    order_id,
                    order_revision,
                    purpose,
                    amount_cents,
                    SUPPORTED_CURRENCY,
                    str(shop_row["active_bank_account_id"]),
                    str(shop_row["masked_destination"]),
                    expiration_seconds,
                    actor.person_id,
                ),
            ).fetchone()
            if inserted is None:
                raise NotFoundError("Payment request insertion did not return a row")
            serialized = self._serialize_payment_request(_row_to_payment_request(inserted))
            claimed_new = conn.execute(
                """
                INSERT INTO idempotency_records (
                    shop_id, operation, idempotency_key,
                    request_hash, resource_id, response_json
                )
                VALUES (%s, 'create_payment_request', %s, %s, %s, '{}'::jsonb)
                ON CONFLICT (shop_id, operation, idempotency_key) DO NOTHING
                RETURNING resource_id
                """,
                (actor.shop_id, idempotency_key, fingerprint, inserted["id"]),
            ).fetchone()
            if claimed_new is None:
                raise IdempotencyConflictError(
                    "Idempotency key already claimed concurrently by another request"
                )
            return serialized

    def approve_payment_request(
        self,
        *,
        actor: ActorContext,
        payment_request_id: str,
    ) -> ApprovalRecord:
        """Human web-only approval bound to shop, account, amount, currency, and order revision."""
        if actor.web_session_id is None:
            raise ForbiddenError("Payment request approval requires an authenticated web session")
        if "requests:approve" not in actor.scopes:
            raise ForbiddenError("Missing requests:approve scope")

        with transaction(self._dsn) as conn:
            # Canonical lock order: memberships -> web_sessions -> orders -> requests -> approvals.
            verified_role = self._identity.lock_and_verify_actor(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only active owners can approve payment requests")

            req_lookup = conn.execute(
                "SELECT order_id FROM payment_requests WHERE id = %s AND shop_id = %s",
                (payment_request_id, actor.shop_id),
            ).fetchone()
            if req_lookup is None:
                raise NotFoundError("Payment request not found")

            order_row = conn.execute(
                "SELECT * FROM orders WHERE id = %s AND shop_id = %s FOR UPDATE",
                (req_lookup["order_id"], actor.shop_id),
            ).fetchone()
            if order_row is None:
                raise NotFoundError("Order not found for payment request")

            req_row = conn.execute(
                """
                SELECT * FROM payment_requests
                WHERE id = %s AND shop_id = %s
                FOR UPDATE
                """,
                (payment_request_id, actor.shop_id),
            ).fetchone()
            if req_row is None:
                raise NotFoundError("Payment request not found")

            order = _row_to_order(order_row)
            if order.revision != int(req_row["order_revision"]):
                raise VersionConflictError(
                    "Order changed before approval; prepare a new request for current revision",
                    current_revision=order.revision,
                    current_state=self._project_for_role(verified_role, order),
                    preserved_proposal={"payment_request_id": payment_request_id},
                )

            if str(req_row["state"]) not in _APPROVABLE_REQUEST_STATES:
                raise ConflictError(
                    f"Payment request in state {req_row['state']!r} cannot be approved"
                )

            shop_row = conn.execute(
                "SELECT active_bank_account_id, bank_account_active FROM shops WHERE id = %s",
                (actor.shop_id,),
            ).fetchone()
            if (
                shop_row is None
                or not shop_row["bank_account_active"]
                or str(shop_row["active_bank_account_id"]) != str(req_row["bank_account_id"])
            ):
                raise AccountInactiveError("Receiving bank account is not active")

            existing_valid = conn.execute(
                """
                SELECT * FROM approvals
                WHERE payment_request_id = %s AND status = 'valid'
                """,
                (payment_request_id,),
            ).fetchone()
            if existing_valid is not None:
                return ApprovalRecord(
                    id=str(existing_valid["id"]),
                    payment_request_id=str(existing_valid["payment_request_id"]),
                    shop_id=str(existing_valid["shop_id"]),
                    order_id=str(existing_valid["order_id"]),
                    order_revision=int(existing_valid["order_revision"]),
                    bank_account_id=str(existing_valid["bank_account_id"]),
                    amount_cents=int(existing_valid["amount_cents"]),
                    currency=str(existing_valid["currency"]),
                    expiration_seconds=int(existing_valid["expiration_seconds"]),
                    approved_by_person_id=str(existing_valid["approved_by_person_id"]),
                    status=str(existing_valid["status"]),
                )

            approval_id = f"apr_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO approvals (
                    id, payment_request_id, shop_id, order_id, order_revision,
                    bank_account_id, amount_cents, currency, expiration_seconds,
                    approved_by_person_id, status
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'valid')
                """,
                (
                    approval_id,
                    payment_request_id,
                    actor.shop_id,
                    order.id,
                    order.revision,
                    str(req_row["bank_account_id"]),
                    int(req_row["amount_cents"]),
                    str(req_row["currency"]),
                    int(req_row["expiration_seconds"]),
                    actor.person_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, 'payment_request_approved', 'approval', %s, %s)
                """,
                (
                    actor.shop_id,
                    actor.person_id,
                    approval_id,
                    Jsonb(
                        {
                            "payment_request_id": payment_request_id,
                            "order_id": order.id,
                            "order_revision": order.revision,
                            "amount_cents": int(req_row["amount_cents"]),
                        }
                    ),
                ),
            )
            return ApprovalRecord(
                id=approval_id,
                payment_request_id=payment_request_id,
                shop_id=actor.shop_id,
                order_id=order.id,
                order_revision=order.revision,
                bank_account_id=str(req_row["bank_account_id"]),
                amount_cents=int(req_row["amount_cents"]),
                currency=str(req_row["currency"]),
                expiration_seconds=int(req_row["expiration_seconds"]),
                approved_by_person_id=actor.person_id,
                status="valid",
            )

    def get_payment_request_summary(
        self,
        *,
        actor: ActorContext,
        request_id: str,
    ) -> dict[str, Any]:
        with transaction(self._dsn) as conn:
            verified_role = self._identity.lock_and_verify_actor(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only active owners can view payment request approval details")
            row = conn.execute(
                """
                SELECT
                    pr.id,
                    pr.order_id,
                    pr.order_revision,
                    pr.purpose,
                    pr.amount_cents,
                    pr.masked_destination,
                    pr.expiration_seconds,
                    pr.state,
                    o.reference,
                    o.customer_alias,
                    o.product,
                    o.ready_to_prepare
                FROM payment_requests pr
                JOIN orders o ON o.id = pr.order_id AND o.shop_id = pr.shop_id
                WHERE pr.id = %s AND pr.shop_id = %s
                """,
                (request_id, actor.shop_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("Payment request not found")
            result = dict(row)
            result["attempt_id"] = None
            result["provider_qr_id"] = None
            result["provider_qr_string"] = None
            has_attempts = conn.execute(
                "SELECT to_regclass('public.issuance_attempts') AS tbl"
            ).fetchone()
            if has_attempts is not None and has_attempts["tbl"] is not None:
                att_row = conn.execute(
                    """
                    SELECT id, provider_qr_id, provider_qr_string
                    FROM issuance_attempts
                    WHERE payment_request_id = %s
                      AND shop_id = %s
                      AND status = 'issued'
                      AND provider_qr_id IS NOT NULL
                      AND provider_qr_string IS NOT NULL
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                    """,
                    (request_id, actor.shop_id),
                ).fetchone()
                if att_row is not None:
                    result["attempt_id"] = str(att_row["id"])
                    result["provider_qr_id"] = str(att_row["provider_qr_id"])
                    result["provider_qr_string"] = str(att_row["provider_qr_string"])
            return result

    def get_approval_status(self, *, approval_id: str) -> str:
        with transaction(self._dsn) as conn:
            row = conn.execute(
                "SELECT status FROM approvals WHERE id = %s",
                (approval_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("Approval not found")
            return str(row["status"])

    def simulate_sandbox_payment(
        self,
        *,
        actor: ActorContext,
        payment_request_id: str,
    ) -> PaymentAppliedNotice:
        """Simulate a verified CoDi payment ONLY for synthetic beta-*/obrador-A demo shops."""
        if actor.web_session_id is None:
            raise ForbiddenError("Sandbox simulation requires an authenticated web session")
        if "requests:approve" not in actor.scopes:
            raise ForbiddenError("Missing requests:approve scope")
        if not (actor.shop_id.startswith("beta-") or actor.shop_id == "obrador-A"):
            raise ForbiddenError(
                "Sandbox payment simulation is restricted to synthetic Early Beta/demo shops"
            )

        with transaction(self._dsn) as conn:
            verified_role = self._identity.lock_and_verify_actor(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only active owners can simulate sandbox demo payments")

            req_lookup = conn.execute(
                "SELECT order_id FROM payment_requests WHERE id = %s AND shop_id = %s",
                (payment_request_id, actor.shop_id),
            ).fetchone()
            if req_lookup is None:
                raise NotFoundError("Payment request not found")

            order_row = conn.execute(
                "SELECT * FROM orders WHERE id = %s AND shop_id = %s FOR UPDATE",
                (req_lookup["order_id"], actor.shop_id),
            ).fetchone()
            if order_row is None:
                raise NotFoundError("Order not found for payment request")

            req_row = conn.execute(
                "SELECT * FROM payment_requests WHERE id = %s AND shop_id = %s FOR UPDATE",
                (payment_request_id, actor.shop_id),
            ).fetchone()
            if req_row is None:
                raise NotFoundError("Payment request not found")

            if str(req_row["state"]) in {"fulfilled", "cancelled", "expired"}:
                raise ConflictError(f"Payment request already in state {req_row['state']!r}")

            amount_cents = int(req_row["amount_cents"])
            total_cents = int(order_row["total_cents"])
            new_applied = min(total_cents, int(order_row["deposit_applied_cents"]) + amount_cents)

            conn.execute(
                """
                UPDATE orders
                SET deposit_applied_cents = %s,
                    ready_to_prepare = TRUE,
                    updated_at = NOW()
                WHERE id = %s AND shop_id = %s
                """,
                (new_applied, order_row["id"], actor.shop_id),
            )
            conn.execute(
                """
                UPDATE payment_requests
                SET state = 'fulfilled', updated_at = NOW()
                WHERE id = %s AND shop_id = %s
                """,
                (payment_request_id, actor.shop_id),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, 'sandbox_beta_payment_simulated', 'order', %s, %s)
                """,
                (
                    actor.shop_id,
                    actor.person_id,
                    order_row["id"],
                    Jsonb(
                        {
                            "payment_request_id": payment_request_id,
                            "amount_cents": amount_cents,
                        }
                    ),
                ),
            )
            return PaymentAppliedNotice(
                shop_id=actor.shop_id,
                order_id=str(order_row["id"]),
                reference=str(order_row["reference"]),
                customer_alias=str(order_row["customer_alias"]),
                product=str(order_row["product"]),
                amount_cents=amount_cents,
                total_cents=total_cents,
                deposit_applied_cents=new_applied,
                transaction_id=f"tx_beta_{payment_request_id}",
                ready_to_prepare=True,
            )

    @staticmethod
    def _serialize_payment_request(req: PaymentRequestRecord) -> dict[str, Any]:
        return {
            "request_id": req.id,
            "order_id": req.order_id,
            "order_revision": req.order_revision,
            "purpose": req.purpose,
            "amount_cents": req.amount_cents,
            "currency": req.currency,
            "masked_destination": req.masked_destination,
            "expiration_seconds": req.expiration_seconds,
            "state": req.state,
            "review_url": f"/approve/{req.id}",
            "updated_at": req.updated_at.isoformat(),
        }
