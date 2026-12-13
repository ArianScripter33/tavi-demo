from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from psycopg.types.json import Jsonb

from tavi.db.connection import open_connection, transaction
from tavi.domain.errors import NotFoundError, TransientProviderError, ValidationError
from tavi.domain.models import PaymentAppliedNotice
from tavi.domain.money import mxn_decimal_to_cents
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.events import verify_and_filter_pey_webhook
from tavi.pey.transactions import PeyTransactionClient, parse_and_verify_transaction

_LOGGER = logging.getLogger(__name__)
WebhookIngestOutcome = Literal["persisted", "idempotent_duplicate", "conflict"]
EXPECTED_QR_PAYMENT_EVENT_TYPE = "codi.qr.payment_received"
EXPECTED_PN_PAYMENT_EVENT_TYPE = "codi.pn.payment_received"
EXPECTED_BANK_ACCOUNT_UPDATED_EVENT_TYPE = "bank_account.updated"
_VALID_CODI_ACCOUNT_STATUSES: frozenset[str] = frozenset(
    {"PENDING", "PROCESSING", "ACTIVE", "ERROR"}
)


@dataclass(frozen=True)
class ReconciliationStats:
    distinct_receipts: int
    applications: int
    release_effects: int
    in_review: list[str]


class ReconciliationWorker:
    """Sole process authorized to verify Pey payments and transition orders to ready_to_prepare."""

    def __init__(
        self,
        dsn: str,
        config: PeyIntegrationConfig,
        tx_client: PeyTransactionClient,
        *,
        on_payment_applied: Callable[[PaymentAppliedNotice], Any] | None = None,
    ) -> None:
        self._dsn = dsn
        self._config = config
        self._tx_client = tx_client
        self._on_payment_applied = on_payment_applied

    def _notify_payment_applied(self, notice: PaymentAppliedNotice | None) -> None:
        if notice is None or self._on_payment_applied is None:
            return
        try:
            self._on_payment_applied(notice)
        except Exception as exc:
            _LOGGER.warning(
                "on_payment_applied callback failed error=%s",
                type(exc).__name__,
            )

    def ingest_webhook(
        self,
        *,
        raw_body: bytes,
        headers: Mapping[str, str],
        now_timestamp: int | None = None,
    ) -> WebhookIngestOutcome:
        """Verify Standard Webhooks signature on raw bytes, then persist idempotently to inbox."""
        verified = verify_and_filter_pey_webhook(
            raw_body=raw_body,
            headers=headers,
            webhook_secret=self._config.webhook_secret,
            tolerance_seconds=self._config.webhook_tolerance_seconds,
            now_timestamp=now_timestamp,
        )
        with transaction(self._dsn) as conn:
            inserted = conn.execute(
                """
                INSERT INTO webhook_inbox (
                    environment, integration_id, delivery_id, event_type,
                    payload_hash, filtered_payload_json, status
                )
                VALUES (%s, %s, %s, %s, %s, %s, 'pending')
                ON CONFLICT (environment, integration_id, delivery_id) DO NOTHING
                RETURNING id
                """,
                (
                    self._config.environment,
                    self._config.integration_id,
                    verified.delivery_id,
                    verified.event_type,
                    verified.payload_hash,
                    Jsonb(verified.filtered_payload),
                ),
            ).fetchone()
            if inserted is not None:
                return "persisted"

            existing = conn.execute(
                """
                SELECT id, payload_hash FROM webhook_inbox
                WHERE environment = %s AND integration_id = %s AND delivery_id = %s
                FOR UPDATE
                """,
                (self._config.environment, self._config.integration_id, verified.delivery_id),
            ).fetchone()
            if existing is None:
                return "persisted"
            if str(existing["payload_hash"]) == verified.payload_hash:
                return "idempotent_duplicate"

            conn.execute(
                """
                UPDATE webhook_inbox
                SET status = 'conflict', locked_until = NULL, last_error = 'payload_hash_mismatch'
                WHERE id = %s
                """,
                (existing["id"],),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, action, resource_type, resource_id, details_json
                )
                VALUES ('system', 'webhook_delivery_conflict', 'webhook_inbox', %s, %s)
                """,
                (
                    verified.delivery_id,
                    Jsonb({"integration_id": self._config.integration_id}),
                ),
            )
            return "conflict"

    def process_pending_inbox(self, *, batch_size: int = 20, lease_seconds: int = 60) -> int:
        """Claim pending inbox rows via lease, perform HTTP lookup outside DB tx, then reconcile."""
        processed = 0
        for _ in range(batch_size):
            # The attempt number fences off workers whose claim was superseded during HTTP I/O.
            with transaction(self._dsn) as conn:
                row = conn.execute(
                    """
                    WITH candidate AS (
                        SELECT id
                        FROM webhook_inbox
                        WHERE environment = %s
                          AND integration_id = %s
                          AND (
                              (status = 'pending' AND next_attempt_at <= NOW())
                              OR (status = 'processing' AND locked_until <= NOW())
                          )
                        ORDER BY CASE WHEN status = 'pending' THEN next_attempt_at
                                      ELSE locked_until END, id
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1
                    )
                    UPDATE webhook_inbox AS delivery
                    SET status = 'processing',
                        locked_until = NOW() + (%s * INTERVAL '1 second'),
                        attempts = delivery.attempts + 1
                    FROM candidate
                    WHERE delivery.id = candidate.id
                    RETURNING delivery.id, delivery.attempts, delivery.event_type,
                              delivery.filtered_payload_json
                    """,
                    (self._config.environment, self._config.integration_id, lease_seconds),
                ).fetchone()
            if row is None:
                break
            inbox_id = int(row["id"])
            attempt = int(row["attempts"])
            event_type = str(row["event_type"])
            payload = dict(row["filtered_payload_json"])

            if event_type == EXPECTED_BANK_ACCOUNT_UPDATED_EVENT_TYPE:
                processed += self._process_bank_account_updated(inbox_id, attempt, payload)
                continue

            if event_type not in {
                EXPECTED_QR_PAYMENT_EVENT_TYPE,
                EXPECTED_PN_PAYMENT_EVENT_TYPE,
            }:
                processed += self._mark_inbox_rejected(
                    inbox_id, attempt, f"unsupported_event_type:{event_type}"
                )
                continue

            tx_id = str(payload.get("transactionId", "")).strip()
            qr_id = str(
                payload.get("codiQrId")
                or payload.get("codiPnId")
                or payload.get("pushNotificationId")
                or ""
            ).strip()
            if not tx_id or (event_type == EXPECTED_QR_PAYMENT_EVENT_TYPE and not qr_id):
                processed += self._mark_inbox_rejected(inbox_id, attempt, "missing_correlation_ids")
                continue

            # Step 2 (outside any DB transaction): fetch authoritative transaction from Pey.
            try:
                tx_raw = self._tx_client.get_transaction(tx_id)
            except TransientProviderError as exc:
                retry_seconds = min(60, 2 ** min(attempt, 6))
                with transaction(self._dsn) as conn:
                    conn.execute(
                        """
                        UPDATE webhook_inbox
                        SET status = 'pending',
                            locked_until = NULL,
                            next_attempt_at = NOW() + (%s * INTERVAL '1 second'),
                            last_error = %s
                        WHERE id = %s AND status = 'processing' AND attempts = %s
                          AND locked_until > clock_timestamp()
                        """,
                        (retry_seconds, str(exc), inbox_id, attempt),
                    )
                continue
            except ValidationError as exc:
                processed += self._mark_inbox_rejected(
                    inbox_id, attempt, f"provider_validation_error:{exc}"
                )
                continue

            if not qr_id:
                qr_id = (
                    tx_id
                    if event_type == EXPECTED_PN_PAYMENT_EVENT_TYPE
                    else str(tx_raw.get("payableId", "")).strip()
                )
            if not qr_id:
                processed += self._mark_inbox_rejected(inbox_id, attempt, "missing_correlation_ids")
                continue

            if (
                payload.get("bankAccountId") is None
                and tx_raw.get("bankAccountId") is None
                and not self._config.allow_test_account_null_id
            ):
                processed += self._mark_inbox_rejected(
                    inbox_id, attempt, "missing_destination_evidence"
                )
                continue

            notice: PaymentAppliedNotice | None = None
            with transaction(self._dsn) as conn:
                settled = conn.execute(
                    """
                    UPDATE webhook_inbox
                    SET status = 'processed',
                        locked_until = NULL,
                        last_error = NULL,
                        processed_at = NOW()
                    WHERE id = %s AND status = 'processing' AND attempts = %s
                      AND locked_until > clock_timestamp()
                    RETURNING id
                    """,
                    (inbox_id, attempt),
                ).fetchone()
                if settled is None:
                    continue
                # The inbox state, verified payment and effect commit as one unit.
                notice = self._reconcile_verified_fact_in_tx(
                    conn,
                    qr_id=qr_id,
                    tx_raw=tx_raw,
                    source="webhook",
                    webhook_payload=payload,
                )
            self._notify_payment_applied(notice)
            processed += 1
        return processed

    def _process_bank_account_updated(
        self,
        inbox_id: int,
        attempt: int,
        payload: dict[str, Any],
    ) -> int:
        """Activate or pause shop CoDi collection upon signed Pey bank_account.updated webhook."""
        account_id = str(payload.get("bankAccountId") or payload.get("id") or "").strip()
        codi_status = str(payload.get("codiStatus", "")).strip().upper()
        if not account_id or codi_status not in _VALID_CODI_ACCOUNT_STATUSES:
            return self._mark_inbox_rejected(inbox_id, attempt, "invalid_bank_account_event")

        is_active = codi_status == "ACTIVE"
        with transaction(self._dsn) as conn:
            claimed = conn.execute(
                """
                UPDATE webhook_inbox
                SET status = 'processed',
                    locked_until = NULL,
                    last_error = NULL,
                    processed_at = NOW()
                WHERE id = %s
                  AND status = 'processing'
                  AND attempts = %s
                  AND locked_until > clock_timestamp()
                RETURNING id
                """,
                (inbox_id, attempt),
            ).fetchone()
            if claimed is None:
                return 0
            updated_shops = conn.execute(
                """
                UPDATE shops
                SET bank_account_active = %s
                WHERE active_bank_account_id = %s
                RETURNING id
                """,
                (is_active, account_id),
            ).fetchall()
            for shop in updated_shops:
                conn.execute(
                    """
                    INSERT INTO audit_log (
                        shop_id, action, resource_type, resource_id, details_json
                    )
                    VALUES (%s, 'bank_account_status_updated', 'shop', %s, %s)
                    """,
                    (
                        str(shop["id"]),
                        str(shop["id"]),
                        Jsonb({"codi_status": codi_status, "bank_account_active": is_active}),
                    ),
                )
            return 1

    def _mark_inbox_rejected(self, inbox_id: int, attempt: int, reason: str) -> int:
        with transaction(self._dsn) as conn:
            return conn.execute(
                """
                UPDATE webhook_inbox
                SET status = 'rejected',
                    locked_until = NULL,
                    last_error = %s,
                    processed_at = NOW()
                WHERE id = %s AND status = 'processing' AND attempts = %s
                  AND locked_until > clock_timestamp()
                """,
                (reason, inbox_id, attempt),
            ).rowcount

    def poll_qr_for_missing_events(self, *, provider_qr_id: str) -> int:
        """Recover missing webhook deliveries via GET /transaction/codi/qr/{id} + detail lookup."""
        tx_ids = self._tx_client.list_qr_transaction_ids(provider_qr_id)
        reconciled_count = 0
        for tx_id in tx_ids:
            tx_raw = self._tx_client.get_transaction(tx_id)
            if tx_raw.get("bankAccountId") is None and not self._config.allow_test_account_null_id:
                # The published detail can omit the destination. Wait for the signed notice
                # before recording a receipt so this lookup cannot preclude later application.
                continue
            with transaction(self._dsn) as conn:
                notice = self._reconcile_verified_fact_in_tx(
                    conn,
                    qr_id=provider_qr_id,
                    tx_raw=tx_raw,
                    source="provider_lookup",
                    webhook_payload=None,
                )
                reconciled_count += 1
            self._notify_payment_applied(notice)
        return reconciled_count

    def poll_push_for_missing_event(self, *, provider_transaction_id: str) -> int:
        """Recover a missed CoDi Push webhook directly via GET /transaction/{transactionId}."""
        tx_raw = self._tx_client.get_transaction(provider_transaction_id)
        if str(tx_raw.get("status", "")).strip() != "PAID":
            return 0
        if tx_raw.get("bankAccountId") is None and not self._config.allow_test_account_null_id:
            return 0
        with transaction(self._dsn) as conn:
            notice = self._reconcile_verified_fact_in_tx(
                conn,
                qr_id=provider_transaction_id,
                tx_raw=tx_raw,
                source="provider_lookup",
                webhook_payload=None,
            )
        self._notify_payment_applied(notice)
        return 1 if notice is not None else 0

    def reconcile_open_attempts(
        self,
        *,
        min_age_seconds: int = 8,
        max_age_hours: int = 24,
        limit: int = 10,
    ) -> int:
        """Active safety-net polling for recent issued QR/Push attempts if a webhook is delayed."""
        with open_connection(self._dsn) as conn:
            rows = conn.execute(
                """
                SELECT ia.provider_qr_id, ia.provider_qr_string
                FROM issuance_attempts AS ia
                JOIN payment_requests AS pr ON pr.id = ia.payment_request_id
                WHERE ia.status = 'issued'
                  AND ia.provider_qr_id IS NOT NULL
                  AND pr.state IN ('requested', 'awaiting_payment')
                  AND ia.created_at <= NOW() - (%s * INTERVAL '1 second')
                  AND ia.created_at >= NOW() - (%s * INTERVAL '1 hour')
                  AND NOT EXISTS (
                      SELECT 1
                      FROM payment_applications AS pa
                      WHERE pa.shop_id = ia.shop_id
                        AND pa.payment_request_id = ia.payment_request_id
                  )
                ORDER BY ia.created_at DESC
                LIMIT %s
                """,
                (max(0, min_age_seconds), max(1, max_age_hours), max(1, limit)),
            ).fetchall()

        reconciled = 0
        for row in rows:
            provider_id = str(row["provider_qr_id"] or "").strip()
            if not provider_id:
                continue
            is_push = str(row["provider_qr_string"] or "").startswith("CODI_PUSH_SENT:")
            try:
                if is_push:
                    reconciled += self.poll_push_for_missing_event(
                        provider_transaction_id=provider_id
                    )
                else:
                    reconciled += self.poll_qr_for_missing_events(provider_qr_id=provider_id)
            except (TransientProviderError, ValidationError) as exc:
                _LOGGER.warning(
                    "Active fallback poll skipped kind=%s error=%s",
                    "push" if is_push else "qr",
                    type(exc).__name__,
                )
        return reconciled

    @staticmethod
    def _webhook_matches_transaction(
        *,
        webhook_payload: Mapping[str, Any] | None,
        tx_raw: Mapping[str, Any],
    ) -> tuple[bool, str]:
        if webhook_payload is None:
            return True, "ok"

        wh_account = webhook_payload.get("bankAccountId")
        tx_account = tx_raw.get("bankAccountId")
        if (
            wh_account is not None
            and tx_account is not None
            and (
                not isinstance(wh_account, str)
                or not isinstance(tx_account, str)
                or wh_account.strip() != tx_account.strip()
            )
        ):
            return False, "webhook_lookup_account_mismatch"

        if "amount" in webhook_payload and webhook_payload["amount"] is not None:
            try:
                wh_cents = mxn_decimal_to_cents(webhook_payload["amount"])
                tx_cents = mxn_decimal_to_cents(tx_raw.get("amount"))
            except ValidationError:
                return False, "webhook_lookup_amount_invalid"
            if wh_cents != tx_cents:
                return False, "webhook_lookup_amount_mismatch"

        return True, "ok"

    def _reconcile_verified_fact_in_tx(
        self,
        conn: Any,
        *,
        qr_id: str,
        tx_raw: Mapping[str, Any],
        source: Literal["webhook", "provider_lookup"],
        webhook_payload: Mapping[str, Any] | None = None,
    ) -> PaymentAppliedNotice | None:
        tx_id = str(tx_raw.get("id", "")).strip()
        if not tx_id:
            return None

        # Non-locking lookup of (order_id, shop_id) first so we lock in canonical global order:
        # orders -> payment_requests -> issuance_attempts -> payment_receipts.
        correlation_candidates: list[str] = []
        for cand in (qr_id, tx_id, str(tx_raw.get("payableId", "")).strip()):
            if cand and cand not in correlation_candidates:
                correlation_candidates.append(cand)
        attempt_lookup = None
        for cand in correlation_candidates:
            attempt_lookup = conn.execute(
                """
                SELECT id, shop_id, order_id, payment_request_id
                FROM issuance_attempts
                WHERE provider_qr_id = %s
                """,
                (cand,),
            ).fetchone()
            if attempt_lookup is not None:
                break
        if attempt_lookup is None:
            ok, reason, fact = parse_and_verify_transaction(
                tx_raw,
                expected_qr_id=qr_id,
                expected_account_id="",
                expected_amount_cents=0,
            )
            if fact is not None:
                self._insert_review_receipt(
                    conn,
                    tx_id=fact.transaction_id,
                    qr_id=qr_id,
                    bank_account_id=fact.bank_account_id,
                    amount_cents=fact.amount_cents,
                    currency=fact.currency,
                    provider_status=fact.status,
                    source=source,
                    review_reason="unmatched_qr" if ok else reason,
                    order_id=None,
                    payment_request_id=None,
                )
            return None

        order_row = conn.execute(
            "SELECT * FROM orders WHERE id = %s AND shop_id = %s FOR UPDATE",
            (attempt_lookup["order_id"], attempt_lookup["shop_id"]),
        ).fetchone()
        if order_row is None:
            raise NotFoundError("Order referenced by issuance attempt not found")

        req_row = conn.execute(
            "SELECT * FROM payment_requests WHERE id = %s FOR UPDATE",
            (attempt_lookup["payment_request_id"],),
        ).fetchone()
        if req_row is None:
            raise NotFoundError("Payment request referenced by issuance attempt not found")

        attempt_row = conn.execute(
            "SELECT * FROM issuance_attempts WHERE id = %s FOR UPDATE",
            (attempt_lookup["id"],),
        ).fetchone()
        if attempt_row is None:
            raise NotFoundError("Issuance attempt disappeared")

        # Deduplicate transaction fact AFTER holding the canonical order lock.
        existing_receipt = conn.execute(
            """
            SELECT id FROM payment_receipts
            WHERE environment = %s AND integration_id = %s AND provider_transaction_id = %s
            """,
            (self._config.environment, self._config.integration_id, tx_id),
        ).fetchone()
        if existing_receipt is not None:
            return None

        wh_ok, wh_reason = self._webhook_matches_transaction(
            webhook_payload=webhook_payload,
            tx_raw=tx_raw,
        )
        signed_account = webhook_payload.get("bankAccountId") if webhook_payload else None
        matched_provider_id = str(attempt_row["provider_qr_id"] or qr_id)
        is_push = str(attempt_row["provider_qr_string"] or "").startswith("CODI_PUSH_SENT:")

        ok, reason, fact = parse_and_verify_transaction(
            tx_raw,
            expected_qr_id=matched_provider_id,
            expected_account_id=str(attempt_row["bank_account_id"]),
            expected_amount_cents=int(attempt_row["amount_cents"]),
            verified_webhook_account_id=signed_account if isinstance(signed_account, str) else None,
            expected_attempt_ref=str(attempt_row["opaque_metadata_ref"]),
            allow_default_key_null_account=self._config.allow_test_account_null_id,
            is_push_notification=is_push,
        )
        qr_id = matched_provider_id
        if fact is None:
            return None

        if not wh_ok or not ok:
            self._insert_review_receipt(
                conn,
                tx_id=fact.transaction_id,
                qr_id=qr_id,
                bank_account_id=fact.bank_account_id,
                amount_cents=fact.amount_cents,
                currency=fact.currency,
                provider_status=fact.status,
                source=source,
                review_reason=wh_reason if not wh_ok else reason,
                order_id=str(order_row["id"]),
                payment_request_id=str(req_row["id"]),
            )
            return None

        if int(order_row["revision"]) != int(attempt_row["order_revision"]) or str(
            req_row["state"]
        ) in {"cancelled", "expired"}:
            self._insert_review_receipt(
                conn,
                tx_id=fact.transaction_id,
                qr_id=qr_id,
                bank_account_id=fact.bank_account_id,
                amount_cents=fact.amount_cents,
                currency=fact.currency,
                provider_status=fact.status,
                source=source,
                review_reason="late_payment_on_superseded_or_closed_request",
                order_id=str(order_row["id"]),
                payment_request_id=str(req_row["id"]),
            )
            return None

        existing_app = conn.execute(
            """
            SELECT id FROM payment_applications
            WHERE shop_id = %s AND payment_request_id = %s
            """,
            (attempt_row["shop_id"], req_row["id"]),
        ).fetchone()
        if existing_app is not None or (
            int(order_row["deposit_applied_cents"]) + fact.amount_cents
            > int(order_row["total_cents"])
        ):
            self._insert_review_receipt(
                conn,
                tx_id=fact.transaction_id,
                qr_id=qr_id,
                bank_account_id=fact.bank_account_id,
                amount_cents=fact.amount_cents,
                currency=fact.currency,
                provider_status=fact.status,
                source=source,
                review_reason="additional_payment_for_covered_deposit",
                order_id=str(order_row["id"]),
                payment_request_id=str(req_row["id"]),
            )
            return None

        receipt_id = f"rcp_{uuid.uuid4().hex[:16]}"
        app_id = f"app_{uuid.uuid4().hex[:16]}"
        effect_id = f"eff_{uuid.uuid4().hex[:16]}"
        effect_key = f"{attempt_row['shop_id']}:{order_row['id']}:{order_row['revision']}:ready"

        conn.execute(
            """
            INSERT INTO payment_receipts (
                id, environment, integration_id, provider_transaction_id, provider_qr_id,
                bank_account_id, amount_cents, currency, provider_status, source,
                outcome, review_reason, order_id, payment_request_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'applied', NULL, %s, %s)
            """,
            (
                receipt_id,
                self._config.environment,
                self._config.integration_id,
                fact.transaction_id,
                qr_id,
                fact.bank_account_id,
                fact.amount_cents,
                fact.currency,
                fact.status,
                source,
                order_row["id"],
                req_row["id"],
            ),
        )
        conn.execute(
            """
            INSERT INTO payment_applications (
                id, shop_id, order_id, order_revision, receipt_id, payment_request_id, amount_cents
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                app_id,
                attempt_row["shop_id"],
                order_row["id"],
                order_row["revision"],
                receipt_id,
                req_row["id"],
                fact.amount_cents,
            ),
        )
        if not bool(order_row["ready_to_prepare"]):
            conn.execute(
                """
                INSERT INTO release_effects (
                    id, shop_id, order_id, order_revision, effect_type,
                    application_id, idempotency_effect_key
                )
                VALUES (%s, %s, %s, %s, 'ready_to_prepare', %s, %s)
                """,
                (
                    effect_id,
                    attempt_row["shop_id"],
                    order_row["id"],
                    order_row["revision"],
                    app_id,
                    effect_key,
                ),
            )
        conn.execute(
            """
            UPDATE orders
            SET deposit_applied_cents = deposit_applied_cents + %s,
                ready_to_prepare = TRUE,
                updated_at = NOW()
            WHERE id = %s AND shop_id = %s
            """,
            (fact.amount_cents, order_row["id"], attempt_row["shop_id"]),
        )
        conn.execute(
            "UPDATE payment_requests SET state = 'fulfilled', updated_at = NOW() WHERE id = %s",
            (req_row["id"],),
        )
        conn.execute(
            """
            INSERT INTO audit_log (
                shop_id, action, resource_type, resource_id, details_json
            )
            VALUES (%s, 'deposit_reconciled_and_released', 'order', %s, %s)
            """,
            (
                attempt_row["shop_id"],
                order_row["id"],
                Jsonb(
                    {
                        "receipt_id": receipt_id,
                        "transaction_id": fact.transaction_id,
                        "amount_cents": fact.amount_cents,
                        "source": source,
                    }
                ),
            ),
        )
        new_applied = int(order_row["deposit_applied_cents"]) + fact.amount_cents
        return PaymentAppliedNotice(
            shop_id=str(attempt_row["shop_id"]),
            order_id=str(order_row["id"]),
            reference=str(order_row["reference"]),
            customer_alias=str(order_row["customer_alias"]),
            product=str(order_row["product"]),
            amount_cents=fact.amount_cents,
            total_cents=int(order_row["total_cents"]),
            deposit_applied_cents=new_applied,
            transaction_id=fact.transaction_id,
            ready_to_prepare=True,
        )

    def _insert_review_receipt(
        self,
        conn: Any,
        *,
        tx_id: str,
        qr_id: str,
        bank_account_id: str,
        amount_cents: int,
        currency: str,
        provider_status: str,
        source: Literal["webhook", "provider_lookup"],
        review_reason: str,
        order_id: str | None,
        payment_request_id: str | None,
    ) -> None:
        receipt_id = f"rcp_{uuid.uuid4().hex[:16]}"
        inserted_receipt = conn.execute(
            """
            INSERT INTO payment_receipts (
                id, environment, integration_id, provider_transaction_id, provider_qr_id,
                bank_account_id, amount_cents, currency, provider_status, source,
                outcome, review_reason, order_id, payment_request_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'in_review', %s, %s, %s)
            ON CONFLICT (environment, integration_id, provider_transaction_id) DO NOTHING
            RETURNING id
            """,
            (
                receipt_id,
                self._config.environment,
                self._config.integration_id,
                tx_id,
                qr_id,
                bank_account_id,
                amount_cents,
                currency,
                provider_status,
                source,
                review_reason,
                order_id,
                payment_request_id,
            ),
        ).fetchone()
        if inserted_receipt is None:
            return
        conn.execute(
            """
            INSERT INTO audit_log (
                shop_id, action, resource_type, resource_id, details_json
            )
            VALUES ('system', 'payment_routed_to_review', 'payment_receipt', %s, %s)
            """,
            (
                receipt_id,
                Jsonb({"transaction_id": tx_id, "reason": review_reason, "source": source}),
            ),
        )

    def snapshot_stats(self) -> ReconciliationStats:
        conn = open_connection(self._dsn)
        try:
            receipts_cnt = int(
                (conn.execute("SELECT COUNT(*) AS cnt FROM payment_receipts").fetchone() or {})[
                    "cnt"
                ]
            )
            apps_cnt = int(
                (conn.execute("SELECT COUNT(*) AS cnt FROM payment_applications").fetchone() or {})[
                    "cnt"
                ]
            )
            effs_cnt = int(
                (conn.execute("SELECT COUNT(*) AS cnt FROM release_effects").fetchone() or {})[
                    "cnt"
                ]
            )
            review_rows = conn.execute(
                """
                SELECT provider_transaction_id FROM payment_receipts
                WHERE outcome = 'in_review'
                ORDER BY observed_at ASC, provider_transaction_id ASC
                """
            ).fetchall()
            return ReconciliationStats(
                distinct_receipts=receipts_cnt,
                applications=apps_cnt,
                release_effects=effs_cnt,
                in_review=[str(r["provider_transaction_id"]) for r in review_rows],
            )
        finally:
            conn.close()
