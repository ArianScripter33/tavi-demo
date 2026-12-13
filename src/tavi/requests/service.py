from __future__ import annotations

import secrets
import uuid
from typing import Any

from psycopg.types.json import Jsonb

from tavi.db.connection import transaction
from tavi.domain.errors import (
    AccountInactiveError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UncertainIssuanceError,
    ValidationError,
    VersionConflictError,
)
from tavi.domain.models import ActorContext, IssuanceAttemptRecord
from tavi.identity.service import IdentityService
from tavi.pey.issue import PeyQrIssuer

_APPROVABLE_REQUEST_STATES: frozenset[str] = frozenset(
    {"draft", "awaiting_confirmation", "requested"}
)


def _row_to_attempt(row: dict[str, Any]) -> IssuanceAttemptRecord:
    return IssuanceAttemptRecord(
        id=str(row["id"]),
        payment_request_id=str(row["payment_request_id"]),
        approval_id=str(row["approval_id"]),
        shop_id=str(row["shop_id"]),
        order_id=str(row["order_id"]),
        order_revision=int(row["order_revision"]),
        purpose=row["purpose"],
        bank_account_id=str(row["bank_account_id"]),
        amount_cents=int(row["amount_cents"]),
        currency=str(row["currency"]),
        expiration_seconds=int(row["expiration_seconds"]),
        opaque_metadata_ref=str(row["opaque_metadata_ref"]),
        status=str(row["status"]),
        provider_qr_id=(str(row["provider_qr_id"]) if row["provider_qr_id"] is not None else None),
        provider_qr_string=(
            str(row["provider_qr_string"]) if row["provider_qr_string"] is not None else None
        ),
        last_error_code=(
            str(row["last_error_code"]) if row["last_error_code"] is not None else None
        ),
    )


class IssuanceService:
    """Orchestrates atomic local reservation before external Pey QR issuance."""

    def __init__(
        self,
        dsn: str,
        identity: IdentityService,
        issuer: PeyQrIssuer,
    ) -> None:
        self._dsn = dsn
        self._identity = identity
        self._issuer = issuer

    def approve_and_reserve(
        self,
        *,
        actor: ActorContext,
        payment_request_id: str,
    ) -> IssuanceAttemptRecord:
        """Atomically approve, consume approval, and reserve one attempt in canonical lock order."""
        if actor.web_session_id is None:
            raise ForbiddenError("Approving and issuing requires an authenticated web session")
        if "requests:approve" not in actor.scopes:
            raise ForbiddenError("Missing requests:approve scope")

        with transaction(self._dsn) as conn:
            # Canonical lock order: memberships -> web_sessions -> orders -> payment_requests
            # -> approvals -> issuance_attempts.
            verified_role = self._identity.lock_and_verify_actor(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only active owners can approve and reserve issuance")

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
                raise NotFoundError("Order not found")

            req_row = conn.execute(
                "SELECT * FROM payment_requests WHERE id = %s AND shop_id = %s FOR UPDATE",
                (payment_request_id, actor.shop_id),
            ).fetchone()
            if req_row is None:
                raise NotFoundError("Payment request not found")

            if int(order_row["revision"]) != int(req_row["order_revision"]):
                raise VersionConflictError(
                    "Order revision changed; cannot issue for stale revision",
                    current_revision=int(order_row["revision"]),
                    current_state={"order_id": order_row["id"], "revision": order_row["revision"]},
                    preserved_proposal={"payment_request_id": payment_request_id},
                )

            existing = conn.execute(
                """
                SELECT * FROM issuance_attempts
                WHERE shop_id = %s AND order_id = %s AND order_revision = %s AND purpose = %s
                  AND status IN ('reserved', 'in_flight', 'issued', 'outcome_unknown')
                FOR UPDATE
                """,
                (
                    actor.shop_id,
                    req_row["order_id"],
                    req_row["order_revision"],
                    req_row["purpose"],
                ),
            ).fetchone()
            if existing is not None:
                attempt = _row_to_attempt(existing)
                if attempt.status in {"in_flight", "outcome_unknown"}:
                    raise UncertainIssuanceError(
                        "Previous issuance is in flight or outcome unknown; resolve before retry",
                        details={"attempt_id": attempt.id, "status": attempt.status},
                    )
                return attempt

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
                raise AccountInactiveError("Receiving bank account is inactive")

            approval_row = conn.execute(
                """
                SELECT * FROM approvals
                WHERE payment_request_id = %s AND status = 'valid'
                FOR UPDATE
                """,
                (payment_request_id,),
            ).fetchone()
            if approval_row is None:
                approval_id = f"apr_{uuid.uuid4().hex[:16]}"
                conn.execute(
                    """
                    INSERT INTO approvals (
                        id, payment_request_id, shop_id, order_id, order_revision,
                        bank_account_id, amount_cents, currency, expiration_seconds,
                        approved_by_person_id, status, consumed_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'consumed', NOW())
                    """,
                    (
                        approval_id,
                        payment_request_id,
                        actor.shop_id,
                        req_row["order_id"],
                        int(req_row["order_revision"]),
                        str(req_row["bank_account_id"]),
                        int(req_row["amount_cents"]),
                        str(req_row["currency"]),
                        int(req_row["expiration_seconds"]),
                        actor.person_id,
                    ),
                )
            else:
                approval_id = str(approval_row["id"])
                conn.execute(
                    "UPDATE approvals SET status = 'consumed', consumed_at = NOW() WHERE id = %s",
                    (approval_id,),
                )

            attempt_id = f"att_{uuid.uuid4().hex[:16]}"
            opaque_ref = f"tavi_ref_{secrets.token_urlsafe(12)}"
            inserted = conn.execute(
                """
                INSERT INTO issuance_attempts (
                    id, payment_request_id, approval_id, shop_id, order_id, order_revision,
                    purpose, bank_account_id, amount_cents, currency, expiration_seconds,
                    opaque_metadata_ref, status
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'reserved')
                RETURNING *
                """,
                (
                    attempt_id,
                    payment_request_id,
                    approval_id,
                    actor.shop_id,
                    req_row["order_id"],
                    int(req_row["order_revision"]),
                    req_row["purpose"],
                    str(req_row["bank_account_id"]),
                    int(req_row["amount_cents"]),
                    str(req_row["currency"]),
                    int(req_row["expiration_seconds"]),
                    opaque_ref,
                ),
            ).fetchone()
            if inserted is None:
                raise NotFoundError("Issuance attempt reservation failed")

            conn.execute(
                "UPDATE payment_requests SET state = 'requested', updated_at = NOW() WHERE id = %s",
                (payment_request_id,),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, 'issuance_reserved', 'issuance_attempt', %s, %s)
                """,
                (
                    actor.shop_id,
                    actor.person_id,
                    attempt_id,
                    Jsonb({"payment_request_id": payment_request_id, "approval_id": approval_id}),
                ),
            )
            return _row_to_attempt(inserted)

    def execute_issuance(
        self,
        *,
        attempt_id: str,
        payer_phone: str | None = None,
    ) -> IssuanceAttemptRecord:
        """Atomically mark reserved -> in_flight before Pey POST (/codi/qr or /codi/pn)."""
        with transaction(self._dsn) as conn:
            row = conn.execute(
                """
                SELECT ia.*, o.reference AS order_reference
                FROM issuance_attempts ia
                JOIN orders o ON o.id = ia.order_id AND o.shop_id = ia.shop_id
                WHERE ia.id = %s
                FOR UPDATE OF ia
                """,
                (attempt_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("Issuance attempt not found")
            attempt = _row_to_attempt(row)
            order_reference = str(row["order_reference"])

            if attempt.status == "issued":
                return attempt
            if attempt.status in {"in_flight", "outcome_unknown"}:
                raise UncertainIssuanceError(
                    "Attempt is already in flight or outcome unknown; resolve before retrying",
                    details={"attempt_id": attempt.id, "status": attempt.status},
                )
            if attempt.status != "reserved":
                raise ConflictError(
                    f"Issuance attempt in terminal state {attempt.status!r} cannot be executed"
                )

            # Atomically claim the single allowed outbound POST before releasing the DB lock.
            conn.execute(
                """
                UPDATE issuance_attempts
                SET status = 'in_flight', updated_at = NOW()
                WHERE id = %s AND status = 'reserved'
                """,
                (attempt_id,),
            )

        # Network I/O strictly outside the database transaction.
        # Payer phone (for CoDi Push) is ephemeral in memory and NEVER persisted.
        try:
            if payer_phone is not None:
                result = self._issuer.create_push_notification(
                    amount_cents=attempt.amount_cents,
                    payer_phone=payer_phone,
                    order_reference=order_reference,
                    expiration_seconds=attempt.expiration_seconds,
                    bank_account_id=attempt.bank_account_id,
                    opaque_metadata_ref=attempt.opaque_metadata_ref,
                    purpose=attempt.purpose,
                )
            else:
                result = self._issuer.create_qr(
                    amount_cents=attempt.amount_cents,
                    order_reference=order_reference,
                    expiration_seconds=attempt.expiration_seconds,
                    bank_account_id=attempt.bank_account_id,
                    opaque_metadata_ref=attempt.opaque_metadata_ref,
                    purpose=attempt.purpose,
                )
        except ValidationError as exc:
            with transaction(self._dsn) as conn:
                conn.execute(
                    """
                    UPDATE issuance_attempts
                    SET status = 'failed_pre_send',
                        last_error_code = 'validation_error',
                        updated_at = NOW()
                    WHERE id = %s AND status = 'in_flight'
                    """,
                    (attempt_id,),
                )
            raise exc

        with transaction(self._dsn) as conn:
            if result.status == "issued":
                new_req_state = "awaiting_payment"
            elif result.status == "outcome_unknown":
                new_req_state = "outcome_unknown"
            else:
                # Deterministic 4xx pre-send rejection (failed_pre_send, e.g. payer phone not
                # enrolled in CoDi): revert to awaiting_confirmation so owner can fix phone
                # or fall back to QR CoDi on the same approval link.
                new_req_state = "awaiting_confirmation"

            updated = conn.execute(
                """
                UPDATE issuance_attempts
                SET status = %s,
                    provider_qr_id = %s,
                    provider_qr_string = %s,
                    last_error_code = %s,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING *
                """,
                (
                    result.status,
                    result.provider_qr_id,
                    result.provider_qr_string,
                    result.error_code,
                    attempt_id,
                ),
            ).fetchone()
            if updated is None:
                raise NotFoundError("Issuance attempt disappeared during update")

            conn.execute(
                "UPDATE payment_requests SET state = %s, updated_at = NOW() WHERE id = %s",
                (new_req_state, attempt.payment_request_id),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, 'issuance_attempt', %s, %s)
                """,
                (
                    attempt.shop_id,
                    f"issuance_{result.status}",
                    attempt_id,
                    Jsonb(
                        {
                            "provider_qr_id": result.provider_qr_id,
                            "error_code": result.error_code,
                        }
                    ),
                ),
            )
            return _row_to_attempt(updated)

    def approve_and_issue(
        self,
        *,
        actor: ActorContext,
        payment_request_id: str,
        payer_phone: str | None = None,
    ) -> IssuanceAttemptRecord:
        normalized_phone: str | None = None
        if payer_phone is not None:
            from tavi.pey.issue import validate_mx_payer_phone

            normalized_phone = validate_mx_payer_phone(payer_phone)
        attempt = self.approve_and_reserve(actor=actor, payment_request_id=payment_request_id)
        if attempt.status == "issued":
            return attempt
        return self.execute_issuance(attempt_id=attempt.id, payer_phone=normalized_phone)
