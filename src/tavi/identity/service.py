from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import psycopg
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from tavi.db.connection import open_connection, transaction
from tavi.domain.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UnauthorizedError,
    ValidationError,
)
from tavi.domain.models import ActorContext, InvitationCreated, Role


def hash_secret(raw_secret: str) -> str:
    return hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()


def _now_utc() -> datetime:
    return datetime.now(UTC)


class IdentityService:
    """Manages shops, persons, memberships, client grants, web sessions, and invitations."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def create_shop(
        self,
        *,
        shop_id: str,
        name: str,
        active_bank_account_id: str | None = None,
        bank_account_active: bool = False,
        masked_destination: str = "****",
    ) -> str:
        with transaction(self._dsn) as conn:
            conn.execute(
                """
                INSERT INTO shops (
                    id, name, active_bank_account_id, bank_account_active, masked_destination
                )
                VALUES (%s, %s, %s, %s, %s)
                """,
                (shop_id, name, active_bank_account_id, bank_account_active, masked_destination),
            )
        return shop_id

    def set_shop_bank_account_status(
        self,
        *,
        shop_id: str,
        active_bank_account_id: str | None,
        bank_account_active: bool,
        masked_destination: str | None = None,
    ) -> None:
        with transaction(self._dsn) as conn:
            updated = conn.execute(
                """
                UPDATE shops
                SET active_bank_account_id = %s,
                    bank_account_active = %s,
                    masked_destination = COALESCE(%s, masked_destination)
                WHERE id = %s
                """,
                (active_bank_account_id, bank_account_active, masked_destination, shop_id),
            )
            if updated.rowcount != 1:
                raise NotFoundError("Shop not found")

    def get_shop_onboarding_status(self, *, actor: ActorContext) -> dict[str, Any]:
        """Return owner-visible CoDi activation state without exposing raw CLABE or secrets."""
        with transaction(self._dsn) as conn:
            verified_role = self.lock_and_verify_actor(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only owners can view shop onboarding status")
            row = conn.execute(
                """
                SELECT id, name, active_bank_account_id, bank_account_active, masked_destination
                FROM shops
                WHERE id = %s
                """,
                (actor.shop_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("Shop not found")
            return {
                "shop_id": str(row["id"]),
                "name": str(row["name"]),
                "bank_account_active": bool(row["bank_account_active"]),
                "has_bank_account_id": bool(row["active_bank_account_id"]),
                "masked_destination": str(row["masked_destination"]),
            }

    def record_onboarding_submission(
        self,
        *,
        actor: ActorContext,
        entity: str,
        masked_destination: str,
        terms_accepted: bool,
    ) -> None:
        """Audit an owner's web CoDi onboarding submission without ever persisting raw CLABE."""
        if entity not in {"PERSON", "BUSINESS"}:
            raise ValidationError("entity must be 'PERSON' or 'BUSINESS'")
        if not terms_accepted:
            raise ValidationError("Terms acceptance is required")
        with transaction(self._dsn) as conn:
            verified_role = self.lock_and_verify_actor(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only owners can submit CoDi onboarding")
            conn.execute(
                """
                UPDATE shops
                SET masked_destination = %s
                WHERE id = %s AND bank_account_active = FALSE
                """,
                (masked_destination, actor.shop_id),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, actor_client_id,
                    action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, %s, 'codi_onboarding_submitted', 'shop', %s, %s)
                """,
                (
                    actor.shop_id,
                    actor.person_id,
                    actor.client_id,
                    actor.shop_id,
                    Jsonb(
                        {
                            "entity": entity,
                            "masked_destination": masked_destination,
                            "terms_accepted": True,
                        }
                    ),
                ),
            )

    def create_person(
        self,
        *,
        person_id: str,
        external_issuer: str,
        external_sub: str,
        display_name: str,
    ) -> str:
        with transaction(self._dsn) as conn:
            conn.execute(
                """
                INSERT INTO persons (id, external_issuer, external_sub, display_name)
                VALUES (%s, %s, %s, %s)
                """,
                (person_id, external_issuer, external_sub, display_name),
            )
        return person_id

    def add_membership(self, *, shop_id: str, person_id: str, role: Role) -> str:
        membership_id = f"mem_{uuid.uuid4().hex[:16]}"
        with transaction(self._dsn) as conn:
            conn.execute(
                """
                INSERT INTO memberships (id, shop_id, person_id, role, status)
                VALUES (%s, %s, %s, %s, 'active')
                """,
                (membership_id, shop_id, person_id, role),
            )
        return membership_id

    def assign_order_to_person(self, *, shop_id: str, order_id: str, person_id: str) -> None:
        with transaction(self._dsn) as conn:
            conn.execute(
                """
                INSERT INTO order_assignments (shop_id, order_id, person_id)
                VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (shop_id, order_id, person_id),
            )

    def grant_client(
        self,
        *,
        shop_id: str,
        person_id: str,
        client_name: str,
        scopes: list[str],
        ttl_hours: int = 24,
    ) -> tuple[str, str]:
        grant_id = f"cli_{uuid.uuid4().hex[:16]}"
        raw_token = f"tavi_tok_{secrets.token_urlsafe(32)}"
        token_hash = hash_secret(raw_token)
        expires_at = _now_utc() + timedelta(hours=ttl_hours)

        with transaction(self._dsn) as conn:
            mem = conn.execute(
                """
                SELECT status FROM memberships
                WHERE shop_id = %s AND person_id = %s
                FOR UPDATE
                """,
                (shop_id, person_id),
            ).fetchone()
            if mem is None or mem["status"] != "active":
                raise ForbiddenError("Person does not have an active membership in this shop")
            conn.execute(
                """
                INSERT INTO client_grants (
                    id, shop_id, person_id, client_name, token_hash, scopes, status, expires_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, 'active', %s)
                """,
                (grant_id, shop_id, person_id, client_name, token_hash, scopes, expires_at),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, actor_client_id,
                    action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, %s, 'client_granted', 'client_grant', %s, %s)
                """,
                (shop_id, person_id, grant_id, grant_id, Jsonb({"client_name": client_name})),
            )
        return grant_id, raw_token

    def create_web_session(
        self,
        *,
        shop_id: str,
        person_id: str,
        ttl_hours: int = 8,
    ) -> tuple[str, str, str]:
        return self._create_web_session(
            shop_id=shop_id,
            person_id=person_id,
            raw_token=f"tavi_web_{secrets.token_urlsafe(32)}",
            ttl_hours=ttl_hours,
            status="active",
        )

    def issue_pilot_access_code(self, *, shop_id: str, person_id: str) -> str:
        raw_code = f"tavi_pilot_{secrets.token_urlsafe(32)}"
        self._create_web_session(
            shop_id=shop_id,
            person_id=person_id,
            raw_token=raw_code,
            ttl_hours=1,
            status="pending",
        )
        return raw_code

    def _create_web_session(
        self,
        *,
        shop_id: str,
        person_id: str,
        raw_token: str,
        ttl_hours: int,
        status: Literal["pending", "active"],
    ) -> tuple[str, str, str]:
        session_id = f"web_{uuid.uuid4().hex[:16]}"
        csrf_token = secrets.token_urlsafe(24)
        expires_at = _now_utc() + timedelta(hours=ttl_hours)

        with transaction(self._dsn) as conn:
            mem = conn.execute(
                """
                SELECT status FROM memberships
                WHERE shop_id = %s AND person_id = %s
                FOR UPDATE
                """,
                (shop_id, person_id),
            ).fetchone()
            if mem is None or mem["status"] != "active":
                raise ForbiddenError("Person does not have an active membership in this shop")
            conn.execute(
                """
                INSERT INTO web_sessions (
                    id, person_id, shop_id, session_token_hash, csrf_token, status, expires_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    session_id,
                    person_id,
                    shop_id,
                    hash_secret(raw_token),
                    csrf_token,
                    status,
                    expires_at,
                ),
            )
        return session_id, raw_token, csrf_token

    def redeem_pilot_access_code(self, raw_code: str) -> tuple[str, Role]:
        invalid = "Código privado inválido o vencido"
        if not raw_code.startswith("tavi_pilot_") or len(raw_code) != 54:
            raise UnauthorizedError(invalid)
        raw_session = f"tavi_web_{secrets.token_urlsafe(32)}"
        code_hash = hash_secret(raw_code)
        with transaction(self._dsn) as conn:
            pending = conn.execute(
                """
                SELECT shop_id, person_id FROM web_sessions
                WHERE session_token_hash = %s AND status = 'pending'
                """,
                (code_hash,),
            ).fetchone()
            if pending is None:
                raise UnauthorizedError(invalid)
            membership = conn.execute(
                """
                SELECT role FROM memberships
                WHERE shop_id = %s AND person_id = %s AND status = 'active'
                FOR UPDATE
                """,
                (pending["shop_id"], pending["person_id"]),
            ).fetchone()
            if membership is None:
                raise UnauthorizedError(invalid)
            redeemed = conn.execute(
                """
                UPDATE web_sessions SET session_token_hash = %s, status = 'active'
                WHERE session_token_hash = %s AND status = 'pending'
                  AND expires_at > clock_timestamp()
                RETURNING id
                """,
                (hash_secret(raw_session), code_hash),
            ).fetchone()
            if redeemed is None:
                raise UnauthorizedError(invalid)
            role: Role = membership["role"]
            return raw_session, role

    def redeem_helper_access_code(self, raw_code: str) -> tuple[str, Role]:
        invalid = "Código de ayudante inválido o vencido"
        if not raw_code.startswith("tavi_pilot_") or len(raw_code) != 54:
            raise UnauthorizedError(invalid)
        raw_session = f"tavi_web_{secrets.token_urlsafe(32)}"
        code_hash = hash_secret(raw_code)
        with transaction(self._dsn) as conn:
            pending = conn.execute(
                """
                SELECT shop_id, person_id FROM web_sessions
                WHERE session_token_hash = %s AND status = 'pending'
                """,
                (code_hash,),
            ).fetchone()
            if pending is None:
                raise UnauthorizedError(invalid)
            membership = conn.execute(
                """
                SELECT role FROM memberships
                WHERE shop_id = %s AND person_id = %s AND status = 'active'
                FOR UPDATE
                """,
                (pending["shop_id"], pending["person_id"]),
            ).fetchone()
            if membership is None or membership["role"] != "kitchen":
                raise UnauthorizedError(invalid)
            redeemed = conn.execute(
                """
                UPDATE web_sessions SET session_token_hash = %s, status = 'active'
                WHERE session_token_hash = %s AND status = 'pending'
                  AND expires_at > clock_timestamp()
                RETURNING id
                """,
                (hash_secret(raw_session), code_hash),
            ).fetchone()
            if redeemed is None:
                raise UnauthorizedError(invalid)
            return raw_session, "kitchen"

    def issue_beta_handoff_code(
        self,
        *,
        shop_id: str,
        person_id: str,
        ttl_minutes: int = 30,
    ) -> str:
        """Create a single-use web handoff token strictly scoped to an isolated beta-* shop."""
        if not shop_id.startswith("beta-"):
            raise ForbiddenError("Beta handoff codes are restricted to isolated beta-* shops")
        raw_code = f"tavi_beta_{secrets.token_urlsafe(32)}"
        session_id = f"web_{uuid.uuid4().hex[:16]}"
        csrf_token = secrets.token_urlsafe(24)
        expires_at = _now_utc() + timedelta(minutes=max(5, min(ttl_minutes, 60)))
        with transaction(self._dsn) as conn:
            mem = conn.execute(
                """
                SELECT role, status FROM memberships
                WHERE shop_id = %s AND person_id = %s
                FOR UPDATE
                """,
                (shop_id, person_id),
            ).fetchone()
            if mem is None or mem["status"] != "active" or mem["role"] != "owner":
                raise ForbiddenError("Beta handoff requires an active owner membership")
            conn.execute(
                """
                INSERT INTO web_sessions (
                    id, person_id, shop_id, session_token_hash, csrf_token, status, expires_at
                )
                VALUES (%s, %s, %s, %s, %s, 'pending', %s)
                """,
                (
                    session_id,
                    person_id,
                    shop_id,
                    hash_secret(raw_code),
                    csrf_token,
                    expires_at,
                ),
            )
        return raw_code

    def redeem_beta_handoff_code(self, raw_code: str) -> tuple[str, str]:
        """Atomically redeem a single-use beta-* handoff code into an active owner web session."""
        invalid = "Enlace beta inválido o vencido; solicita uno nuevo desde WhatsApp"
        if not raw_code.startswith("tavi_beta_") or len(raw_code) != 53:
            raise UnauthorizedError(invalid)
        raw_session = f"tavi_web_{secrets.token_urlsafe(32)}"
        code_hash = hash_secret(raw_code)
        with transaction(self._dsn) as conn:
            pending = conn.execute(
                """
                SELECT shop_id, person_id FROM web_sessions
                WHERE session_token_hash = %s
                  AND status = 'pending'
                  AND shop_id LIKE 'beta-%%'
                """,
                (code_hash,),
            ).fetchone()
            if pending is None:
                raise UnauthorizedError(invalid)
            membership = conn.execute(
                """
                SELECT role FROM memberships
                WHERE shop_id = %s AND person_id = %s AND status = 'active' AND role = 'owner'
                FOR UPDATE
                """,
                (pending["shop_id"], pending["person_id"]),
            ).fetchone()
            if membership is None:
                raise UnauthorizedError(invalid)
            redeemed = conn.execute(
                """
                UPDATE web_sessions
                SET session_token_hash = %s,
                    status = 'active',
                    expires_at = clock_timestamp() + INTERVAL '8 hours'
                WHERE session_token_hash = %s
                  AND status = 'pending'
                  AND shop_id LIKE 'beta-%%'
                  AND expires_at > clock_timestamp()
                RETURNING id
                """,
                (hash_secret(raw_session), code_hash),
            ).fetchone()
            if redeemed is None:
                raise UnauthorizedError(invalid)
            return raw_session, str(pending["shop_id"])

    def authenticate_client_token(self, raw_token: str) -> ActorContext:
        if not raw_token:
            raise UnauthorizedError("Missing client token")
        token_hash = hash_secret(raw_token)
        conn = open_connection(self._dsn)
        try:
            row = conn.execute(
                """
                SELECT
                    cg.id AS client_id,
                    cg.shop_id,
                    cg.person_id,
                    cg.scopes,
                    cg.status AS client_status,
                    cg.expires_at,
                    m.role,
                    m.status AS membership_status
                FROM client_grants cg
                JOIN memberships m
                  ON m.shop_id = cg.shop_id AND m.person_id = cg.person_id
                WHERE cg.token_hash = %s
                """,
                (token_hash,),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise UnauthorizedError("Unknown client token")
        if row["client_status"] != "active" or row["membership_status"] != "active":
            raise UnauthorizedError("Client or membership has been revoked")
        if row["expires_at"] <= _now_utc():
            raise UnauthorizedError("Client token expired")

        role: Role = row["role"]
        return ActorContext(
            shop_id=str(row["shop_id"]),
            person_id=str(row["person_id"]),
            role=role,
            scopes=frozenset(str(s) for s in row["scopes"]),
            client_id=str(row["client_id"]),
        )

    def authenticate_web_session(
        self,
        raw_session_token: str,
        *,
        csrf_token: str | None = None,
        require_csrf: bool = False,
    ) -> tuple[ActorContext, str]:
        if not raw_session_token:
            raise UnauthorizedError("Missing web session token")
        token_hash = hash_secret(raw_session_token)
        conn = open_connection(self._dsn)
        try:
            row = conn.execute(
                """
                SELECT
                    ws.id AS session_id,
                    ws.shop_id,
                    ws.person_id,
                    ws.csrf_token,
                    ws.status AS session_status,
                    ws.expires_at,
                    m.role,
                    m.status AS membership_status
                FROM web_sessions ws
                JOIN memberships m
                  ON m.shop_id = ws.shop_id AND m.person_id = ws.person_id
                WHERE ws.session_token_hash = %s
                """,
                (token_hash,),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise UnauthorizedError("Unknown web session")
        if row["session_status"] != "active" or row["membership_status"] != "active":
            raise UnauthorizedError("Web session or membership revoked")
        if row["expires_at"] <= _now_utc():
            raise UnauthorizedError("Web session expired")

        expected_csrf = str(row["csrf_token"])
        if require_csrf and (
            csrf_token is None or not hmac.compare_digest(csrf_token, expected_csrf)
        ):
            raise ForbiddenError("Invalid or missing CSRF token", error_code="csrf_invalid")

        role: Role = row["role"]
        scopes = (
            frozenset(
                {
                    "orders:read",
                    "orders:write",
                    "requests:prepare",
                    "requests:approve",
                    "members:manage",
                }
            )
            if role == "owner"
            else frozenset({"orders:read"})
        )
        return (
            ActorContext(
                shop_id=str(row["shop_id"]),
                person_id=str(row["person_id"]),
                role=role,
                scopes=scopes,
                web_session_id=str(row["session_id"]),
            ),
            expected_csrf,
        )

    def revoke_web_session(self, *, actor: ActorContext) -> None:
        """Revoke the caller's active web session server-side so replayed cookies fail."""
        if actor.web_session_id is None:
            raise UnauthorizedError("Authenticated web session required")
        with transaction(self._dsn) as conn:
            conn.execute(
                """
                UPDATE web_sessions
                SET status = 'revoked'
                WHERE id = %s AND shop_id = %s AND person_id = %s
                """,
                (actor.web_session_id, actor.shop_id, actor.person_id),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, actor_client_id,
                    action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, NULL, 'web_session_revoked', 'web_session', %s, '{}'::jsonb)
                """,
                (actor.shop_id, actor.person_id, actor.web_session_id),
            )

    def resolve_payment_request_shop_id(self, request_id: str) -> str | None:
        """Resolve owning shop_id for a payment_request without leaking data to callers."""
        conn = open_connection(self._dsn)
        try:
            row = conn.execute(
                "SELECT shop_id FROM payment_requests WHERE id = %s",
                (request_id,),
            ).fetchone()
        finally:
            conn.close()
        return str(row["shop_id"]) if row is not None else None

    def verify_actor_readonly(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        actor: ActorContext,
    ) -> Role:
        """Non-exclusive actor verification for read-only paths (no FOR UPDATE contention)."""
        mem = conn.execute(
            """
            SELECT role, status FROM memberships
            WHERE shop_id = %s AND person_id = %s
            """,
            (actor.shop_id, actor.person_id),
        ).fetchone()
        if mem is None or mem["status"] != "active":
            raise UnauthorizedError("Membership revoked or missing")

        if actor.client_id is not None:
            cg = conn.execute(
                """
                SELECT status, expires_at FROM client_grants
                WHERE id = %s AND shop_id = %s AND person_id = %s
                """,
                (actor.client_id, actor.shop_id, actor.person_id),
            ).fetchone()
            if cg is None or cg["status"] != "active" or cg["expires_at"] <= _now_utc():
                raise UnauthorizedError("Client grant revoked or expired")

        if actor.web_session_id is not None:
            ws = conn.execute(
                """
                SELECT status, expires_at FROM web_sessions
                WHERE id = %s AND shop_id = %s AND person_id = %s
                """,
                (actor.web_session_id, actor.shop_id, actor.person_id),
            ).fetchone()
            if ws is None or ws["status"] != "active" or ws["expires_at"] <= _now_utc():
                raise UnauthorizedError("Web session revoked or expired")

        role: Role = mem["role"]
        return role

    def lock_and_verify_actor(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        actor: ActorContext,
    ) -> Role:
        """Canonical lock order step 1 & 2: lock membership then client_grant/web_session."""
        mem = conn.execute(
            """
            SELECT role, status FROM memberships
            WHERE shop_id = %s AND person_id = %s
            FOR UPDATE
            """,
            (actor.shop_id, actor.person_id),
        ).fetchone()
        if mem is None or mem["status"] != "active":
            raise UnauthorizedError("Membership revoked or missing")

        if actor.client_id is not None:
            cg = conn.execute(
                """
                SELECT status, expires_at FROM client_grants
                WHERE id = %s AND shop_id = %s AND person_id = %s
                FOR UPDATE
                """,
                (actor.client_id, actor.shop_id, actor.person_id),
            ).fetchone()
            if cg is None or cg["status"] != "active" or cg["expires_at"] <= _now_utc():
                raise UnauthorizedError("Client grant revoked or expired")

        if actor.web_session_id is not None:
            ws = conn.execute(
                """
                SELECT status, expires_at FROM web_sessions
                WHERE id = %s AND shop_id = %s AND person_id = %s
                FOR UPDATE
                """,
                (actor.web_session_id, actor.shop_id, actor.person_id),
            ).fetchone()
            if ws is None or ws["status"] != "active" or ws["expires_at"] <= _now_utc():
                raise UnauthorizedError("Web session revoked or expired")

        role: Role = mem["role"]
        return role

    @staticmethod
    def _require_admin_scope(actor: ActorContext) -> None:
        if actor.web_session_id is None and "members:manage" not in actor.scopes:
            raise ForbiddenError("Administrative operation requires web session or members:manage")

    def list_shop_clients(self, *, actor: ActorContext) -> list[dict[str, Any]]:
        """List connected agent clients for the owner's shop (never returns token hashes)."""
        with transaction(self._dsn) as conn:
            verified_role = self.verify_actor_readonly(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only active owners can list shop client connections")
            rows = conn.execute(
                """
                SELECT id, person_id, client_name, scopes, status, expires_at, created_at
                FROM client_grants
                WHERE shop_id = %s
                ORDER BY created_at DESC, id ASC
                LIMIT 100
                """,
                (actor.shop_id,),
            ).fetchall()
            return [
                {
                    "client_id": str(r["id"]),
                    "person_id": str(r["person_id"]),
                    "client_name": str(r["client_name"]),
                    "scopes": [str(s) for s in r["scopes"]],
                    "status": str(r["status"]),
                    "expires_at": r["expires_at"].isoformat(),
                }
                for r in rows
            ]

    def list_shop_members(self, *, actor: ActorContext) -> list[dict[str, Any]]:
        """List shop members (owner and helpers/kitchen) for the owner's shop."""
        with transaction(self._dsn) as conn:
            verified_role = self.verify_actor_readonly(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only active owners can list shop members")
            rows = conn.execute(
                """
                SELECT m.person_id, p.display_name, m.role, m.status
                FROM memberships m
                JOIN persons p ON p.id = m.person_id
                WHERE m.shop_id = %s
                ORDER BY CASE WHEN m.role = 'owner' THEN 0 ELSE 1 END, p.display_name ASC
                LIMIT 100
                """,
                (actor.shop_id,),
            ).fetchall()
            return [
                {
                    "person_id": str(r["person_id"]),
                    "display_name": str(r["display_name"]),
                    "role": str(r["role"]),
                    "status": str(r["status"]),
                }
                for r in rows
            ]

    def create_helper_member(
        self,
        *,
        actor: ActorContext,
        display_name: str,
        assign_order_id: str | None = None,
    ) -> dict[str, Any]:
        """Onboard a read-only helper/crew member (role='kitchen') and issue a one-time code."""
        self._require_admin_scope(actor)
        clean_name = display_name.strip()
        if len(clean_name) < 2 or len(clean_name) > 80:
            raise ValidationError("El nombre del ayudante debe tener entre 2 y 80 caracteres")

        person_id = f"hlp_{uuid.uuid4().hex[:14]}"
        membership_id = f"mem_{uuid.uuid4().hex[:16]}"
        assigned_ref: str | None = None

        access_code = f"tavi_pilot_{secrets.token_urlsafe(32)}"
        session_id = f"web_{uuid.uuid4().hex[:16]}"
        csrf_token = secrets.token_urlsafe(24)
        expires_at = _now_utc() + timedelta(hours=1)

        with transaction(self._dsn) as conn:
            verified_role = self.lock_and_verify_actor(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only active owners can onboard helpers")

            conn.execute(
                """
                INSERT INTO persons (id, external_issuer, external_sub, display_name)
                VALUES (%s, %s, %s, %s)
                """,
                (person_id, "https://tavi.local/helpers", f"helper-{person_id}", clean_name),
            )
            conn.execute(
                """
                INSERT INTO memberships (id, shop_id, person_id, role, status)
                VALUES (%s, %s, %s, 'kitchen', 'active')
                """,
                (membership_id, actor.shop_id, person_id),
            )
            if assign_order_id and assign_order_id.strip():
                ord_row = conn.execute(
                    """
                    SELECT id, reference FROM orders
                    WHERE id = %s AND shop_id = %s
                    """,
                    (assign_order_id.strip(), actor.shop_id),
                ).fetchone()
                if ord_row is None:
                    raise NotFoundError("Order to assign was not found in this shop")
                conn.execute(
                    """
                    INSERT INTO order_assignments (shop_id, order_id, person_id)
                    VALUES (%s, %s, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    (actor.shop_id, str(ord_row["id"]), person_id),
                )
                assigned_ref = str(ord_row["reference"])

            conn.execute(
                """
                INSERT INTO web_sessions (
                    id, person_id, shop_id, session_token_hash, csrf_token, status, expires_at
                )
                VALUES (%s, %s, %s, %s, %s, 'pending', %s)
                """,
                (
                    session_id,
                    person_id,
                    actor.shop_id,
                    hash_secret(access_code),
                    csrf_token,
                    expires_at,
                ),
            )

            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, 'helper_onboarded', 'person', %s, %s)
                """,
                (
                    actor.shop_id,
                    actor.person_id,
                    person_id,
                    Jsonb({"role": "kitchen", "assigned_reference": assigned_ref}),
                ),
            )

        return {
            "person_id": person_id,
            "display_name": clean_name,
            "role": "kitchen",
            "assigned_reference": assigned_ref,
            "access_code": access_code,
        }

    def revoke_client(self, *, actor: ActorContext, client_id: str) -> None:
        self._require_admin_scope(actor)
        with transaction(self._dsn) as conn:
            verified_role = self.lock_and_verify_actor(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only active owners can revoke clients")
            row = conn.execute(
                """
                UPDATE client_grants
                SET status = 'revoked', revoked_at = NOW()
                WHERE id = %s AND shop_id = %s
                RETURNING id, person_id
                """,
                (client_id, actor.shop_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("Client grant not found")
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, actor_client_id,
                    action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, %s, 'client_revoked', 'client_grant', %s, %s)
                """,
                (
                    actor.shop_id,
                    actor.person_id,
                    actor.client_id,
                    client_id,
                    Jsonb({"target_person_id": row["person_id"]}),
                ),
            )

    def offboard_member(self, *, actor: ActorContext, target_person_id: str) -> None:
        """Atomically revoke membership, clients, and web sessions in canonical lock order."""
        self._require_admin_scope(actor)
        if target_person_id == actor.person_id:
            raise ValidationError("Owner cannot offboard themselves via this operation")

        with transaction(self._dsn) as conn:
            # Lock memberships in deterministic person_id order to guarantee zero deadlocks.
            ordered_ids = sorted([actor.person_id, target_person_id])
            rows = conn.execute(
                """
                SELECT person_id, role, status FROM memberships
                WHERE shop_id = %s AND person_id = ANY(%s)
                ORDER BY person_id
                FOR UPDATE
                """,
                (actor.shop_id, ordered_ids),
            ).fetchall()
            by_person = {str(r["person_id"]): r for r in rows}
            actor_mem = by_person.get(actor.person_id)
            if actor_mem is None or actor_mem["status"] != "active" or actor_mem["role"] != "owner":
                raise ForbiddenError("Actor is not an active owner")
            target_mem = by_person.get(target_person_id)
            if target_mem is None:
                raise NotFoundError("Target membership not found")

            # Verify actor's own client_grant or web_session inside the same transaction.
            if actor.client_id is not None:
                cg = conn.execute(
                    """
                    SELECT status, expires_at FROM client_grants
                    WHERE id = %s AND shop_id = %s AND person_id = %s
                    FOR UPDATE
                    """,
                    (actor.client_id, actor.shop_id, actor.person_id),
                ).fetchone()
                if cg is None or cg["status"] != "active" or cg["expires_at"] <= _now_utc():
                    raise UnauthorizedError("Client grant revoked or expired")
            if actor.web_session_id is not None:
                ws = conn.execute(
                    """
                    SELECT status, expires_at FROM web_sessions
                    WHERE id = %s AND shop_id = %s AND person_id = %s
                    FOR UPDATE
                    """,
                    (actor.web_session_id, actor.shop_id, actor.person_id),
                ).fetchone()
                if ws is None or ws["status"] != "active" or ws["expires_at"] <= _now_utc():
                    raise UnauthorizedError("Web session revoked or expired")

            conn.execute(
                """
                UPDATE memberships
                SET status = 'revoked', revoked_at = NOW()
                WHERE shop_id = %s AND person_id = %s
                """,
                (actor.shop_id, target_person_id),
            )
            # Lock and revoke all client_grants for target in canonical order.
            conn.execute(
                """
                UPDATE client_grants
                SET status = 'revoked', revoked_at = NOW()
                WHERE shop_id = %s AND person_id = %s AND status = 'active'
                """,
                (actor.shop_id, target_person_id),
            )
            conn.execute(
                """
                UPDATE web_sessions
                SET status = 'revoked'
                WHERE shop_id = %s AND person_id = %s AND status IN ('pending', 'active')
                """,
                (actor.shop_id, target_person_id),
            )
            conn.execute(
                """
                UPDATE whatsapp_channel_links
                SET status = 'revoked', revoked_at = NOW()
                WHERE shop_id = %s AND person_id = %s AND status = 'active'
                """,
                (actor.shop_id, target_person_id),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, actor_client_id,
                    action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, %s, 'member_offboarded', 'membership', %s, %s)
                """,
                (
                    actor.shop_id,
                    actor.person_id,
                    actor.client_id,
                    target_person_id,
                    Jsonb({"shop_id": actor.shop_id}),
                ),
            )

    def create_invitation(
        self,
        *,
        actor: ActorContext,
        intended_person_id: str,
        role: Role,
        ttl_hours: int = 24,
    ) -> InvitationCreated:
        self._require_admin_scope(actor)
        if ttl_hours <= 0:
            raise ValidationError("ttl_hours must be positive")

        inv_id = f"inv_{uuid.uuid4().hex[:16]}"
        raw_secret = f"tavi_inv_{secrets.token_urlsafe(32)}"
        expires_at = _now_utc() + timedelta(hours=ttl_hours)

        with transaction(self._dsn) as conn:
            verified_role = self.lock_and_verify_actor(conn, actor)
            if verified_role != "owner":
                raise ForbiddenError("Only active owners can create invitations")
            conn.execute(
                """
                INSERT INTO invitations (
                    id, shop_id, inviter_person_id, intended_person_id,
                    role, secret_hash, status, expires_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s)
                """,
                (
                    inv_id,
                    actor.shop_id,
                    actor.person_id,
                    intended_person_id,
                    role,
                    hash_secret(raw_secret),
                    expires_at,
                ),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, actor_client_id,
                    action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, %s, 'invitation_created', 'invitation', %s, %s)
                """,
                (
                    actor.shop_id,
                    actor.person_id,
                    actor.client_id,
                    inv_id,
                    Jsonb({"intended_person_id": intended_person_id, "role": role}),
                ),
            )
        return InvitationCreated(
            id=inv_id,
            shop_id=actor.shop_id,
            intended_person_id=intended_person_id,
            role=role,
            secret=raw_secret,
            expires_at=expires_at,
        )

    def redeem_invitation(self, *, authenticated_person_id: str, raw_secret: str) -> str:
        """Atomically verify recipient + inviter + single-use invitation and create membership."""
        secret_digest = hash_secret(raw_secret)
        with transaction(self._dsn) as conn:
            inv = conn.execute(
                """
                SELECT id, shop_id, inviter_person_id, intended_person_id, role, status, expires_at
                FROM invitations
                WHERE secret_hash = %s
                FOR UPDATE
                """,
                (secret_digest,),
            ).fetchone()
            if inv is None:
                raise ForbiddenError("Invalid invitation")
            if inv["status"] != "pending":
                raise ConflictError("Invitation is no longer usable")
            if inv["expires_at"] <= _now_utc():
                raise ForbiddenError("Invitation expired")
            if str(inv["intended_person_id"]) != authenticated_person_id:
                raise ForbiddenError("Invitation does not belong to this identity")

            inviter_mem = conn.execute(
                """
                SELECT role, status FROM memberships
                WHERE shop_id = %s AND person_id = %s
                FOR UPDATE
                """,
                (inv["shop_id"], inv["inviter_person_id"]),
            ).fetchone()
            if (
                inviter_mem is None
                or inviter_mem["status"] != "active"
                or inviter_mem["role"] != "owner"
            ):
                raise ForbiddenError("Inviter no longer has permission to invite")

            membership_id = f"mem_{uuid.uuid4().hex[:16]}"
            try:
                conn.execute(
                    """
                    INSERT INTO memberships (id, shop_id, person_id, role, status)
                    VALUES (%s, %s, %s, %s, 'active')
                    """,
                    (membership_id, inv["shop_id"], authenticated_person_id, inv["role"]),
                )
            except UniqueViolation as exc:
                raise ConflictError("Membership already exists for this shop and person") from exc

            conn.execute(
                """
                UPDATE invitations
                SET status = 'redeemed', redeemed_at = NOW()
                WHERE id = %s
                """,
                (inv["id"],),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, 'invitation_redeemed', 'membership', %s, %s)
                """,
                (
                    inv["shop_id"],
                    authenticated_person_id,
                    membership_id,
                    Jsonb({"invitation_id": inv["id"], "role": inv["role"]}),
                ),
            )
            return membership_id

    def issue_person_identity_token(
        self,
        *,
        person_id: str,
        ttl_hours: int = 1,
    ) -> str:
        """Issue a short-lived verified identity token for invitation redemption."""
        token_id = f"pit_{uuid.uuid4().hex[:16]}"
        raw_token = f"tavi_id_{secrets.token_urlsafe(32)}"
        expires_at = _now_utc() + timedelta(hours=ttl_hours)
        with transaction(self._dsn) as conn:
            exists = conn.execute("SELECT 1 FROM persons WHERE id = %s", (person_id,)).fetchone()
            if exists is None:
                raise NotFoundError("Person not found")
            conn.execute(
                """
                INSERT INTO person_identity_tokens (id, person_id, token_hash, expires_at, status)
                VALUES (%s, %s, %s, %s, 'active')
                """,
                (token_id, person_id, hash_secret(raw_token), expires_at),
            )
        return raw_token

    def authenticate_person_identity_token(self, raw_token: str) -> str:
        """Verify an identity token and return the server-authenticated person_id."""
        if not raw_token:
            raise UnauthorizedError("Missing identity token")
        conn = open_connection(self._dsn)
        try:
            row = conn.execute(
                """
                SELECT person_id, status, expires_at
                FROM person_identity_tokens
                WHERE token_hash = %s
                """,
                (hash_secret(raw_token),),
            ).fetchone()
        finally:
            conn.close()
        if row is None or row["status"] != "active" or row["expires_at"] <= _now_utc():
            raise UnauthorizedError("Invalid or expired identity token")
        return str(row["person_id"])

    def save_pending_login_draft(
        self,
        *,
        order_id: str | None,
        shop_id: str | None,
        payload: dict[str, Any],
        ttl_minutes: int = 30,
    ) -> str:
        opaque_ref = f"drf_{secrets.token_urlsafe(24)}"
        expires_at = _now_utc() + timedelta(minutes=ttl_minutes)
        with transaction(self._dsn) as conn:
            conn.execute("DELETE FROM pending_login_drafts WHERE expires_at <= NOW()")
            conn.execute(
                """
                INSERT INTO pending_login_drafts (
                    opaque_ref, shop_id, order_id, payload_json, expires_at
                )
                VALUES (%s, %s, %s, %s, %s)
                """,
                (opaque_ref, shop_id, order_id, Jsonb(payload), expires_at),
            )
        return opaque_ref

    def consume_pending_login_draft(
        self,
        *,
        actor: ActorContext,
        opaque_ref: str,
    ) -> dict[str, Any]:
        with transaction(self._dsn) as conn:
            self.lock_and_verify_actor(conn, actor)
            row = conn.execute(
                """
                SELECT opaque_ref, shop_id, order_id, payload_json, expires_at, consumed_at
                FROM pending_login_drafts
                WHERE opaque_ref = %s
                FOR UPDATE
                """,
                (opaque_ref,),
            ).fetchone()
            if row is None or row["consumed_at"] is not None or row["expires_at"] <= _now_utc():
                raise NotFoundError("Draft reference invalid or expired")
            if row["shop_id"] is not None and str(row["shop_id"]) != actor.shop_id:
                raise ForbiddenError("Draft reference does not belong to this shop")
            conn.execute(
                """
                UPDATE pending_login_drafts
                SET consumed_at = NOW(), person_id = %s
                WHERE opaque_ref = %s
                """,
                (actor.person_id, opaque_ref),
            )
            payload = row["payload_json"]
            if not isinstance(payload, dict):
                raise ValidationError("Corrupted draft payload")
            return {
                "order_id": row["order_id"],
                "shop_id": row["shop_id"],
                "payload": payload,
            }
