from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import struct
import threading
import time
import uuid
import zlib
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from typing import Any, Literal, cast
from urllib.parse import quote

import httpx
import psycopg
import segno
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from tavi.db.connection import open_connection, transaction
from tavi.domain.clabe import detect_sensitive_pii, redact_sensitive_pii
from tavi.domain.errors import (
    AccountInactiveError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    TransientProviderError,
    ValidationError,
)
from tavi.domain.models import (
    ActorContext,
    IssuanceCompletedNotice,
    PaymentAppliedNotice,
    RequestPurpose,
    Role,
)
from tavi.domain.money import cents_to_mxn_decimal, mxn_decimal_to_cents
from tavi.domain.ports import ChatAgentPort, OrderPort
from tavi.domain.projections import to_public_example_orders
from tavi.whatsapp.client import ListRow, ListSection, ReplyButton, WhatsAppCloudClient
from tavi.whatsapp.config import WhatsAppCloudConfig
from tavi.whatsapp.inbox import (
    InboxEnvelopeError,
    decrypt_inbound_message,
    derive_inbox_key,
    encrypt_inbound_message,
    sanitize_error_code,
)
from tavi.whatsapp.transcribe import AudioTranscriberPort
from tavi.whatsapp.webhook import (
    InboundWhatsAppMessage,
    hash_wa_id,
    parse_webhook_payload,
    verify_hub_signature_256,
)

_LOGGER = logging.getLogger(__name__)
_UNLINKED_BUTTONS: list[ReplyButton] = [
    ReplyButton(id="wa_example", title="Ver ejemplo"),
    ReplyButton(id="wa_connect_mcp", title="Conectar agentes"),
    ReplyButton(id="wa_start_web", title="Vincular negocio"),
]
_BETA_WELCOME_BUTTONS: list[ReplyButton] = [
    ReplyButton(id="wa_charge_a17", title="Cobrar A17 (Ana)"),
    ReplyButton(id="wa_list_orders", title="Ver pedidos"),
    ReplyButton(id="wa_connect_mcp", title="Conectar agentes"),
]
_BETA_GREETING_RE = re.compile(
    r"^(?:hola|hi|hey|buen(?:os|as)\s+(?:d[ií]as|tardes|noches)|empezar|inicio|probar)"
    r"(?:[\s,!?.¡¿]+(?:quiero\s+probar\s+tavi|tavi|en\s+whatsapp|con\s+mi\s+negocio|"
    r"early\s+beta|demo))*[\s!?.¡¿]*$",
    flags=re.IGNORECASE,
)
_WRAPPED_URL_RE = re.compile(r"([*`_])(https?://[^\s<>()*`]+?)\1(?=$|[\s.,;:!?])")
_BARE_URL_RE = re.compile(r"https?://[^\s<>()]+")
_MD_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*#*$", flags=re.MULTILINE)
_MD_BOLD_STAR_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_MD_BOLD_UNDER_RE = re.compile(r"__(?=\S)(.+?)(?<=\S)__")
_MD_BULLET_STAR_RE = re.compile(r"^[ \t]*\*[ \t]+", flags=re.MULTILINE)
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_HELPER_CODE_RE = re.compile(r"\b(tavi_pilot_[A-Za-z0-9_-]{43})\b")
_HELPER_CODE_PREFIX_RE = re.compile(r"\btavi_pilot_[A-Za-z0-9_-]*", flags=re.IGNORECASE)
_AYUDANTE_CMD_RE = re.compile(
    r"^(?:/ayudante|agregar\s+(?:a\s+un\s+|un\s+)?ayudante|"
    r"invitar\s+(?:a\s+un\s+|un\s+)?ayudante|nuevo\s+ayudante)(?:\s+(.*))?$",
    flags=re.IGNORECASE,
)


def normalize_whatsapp_markdown(text: str) -> str:
    """Convert common Markdown artifacts to native WhatsApp formatting without altering URLs."""
    if not text:
        return ""
    unwrapped = _WRAPPED_URL_RE.sub(r"\2", text)
    saved_urls: list[str] = []

    def _stash_url(match: re.Match[str]) -> str:
        idx = len(saved_urls)
        saved_urls.append(match.group(0))
        return f"\x00URL{idx}\x00"

    cleaned = _BARE_URL_RE.sub(_stash_url, unwrapped)
    cleaned = _MD_HEADING_RE.sub(r"*\1*", cleaned)
    cleaned = _MD_BOLD_STAR_RE.sub(r"*\1*", cleaned)
    cleaned = _MD_BOLD_UNDER_RE.sub(r"*\1*", cleaned)
    cleaned = _MD_BULLET_STAR_RE.sub("- ", cleaned)
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned)
    for idx, url in enumerate(saved_urls):
        cleaned = cleaned.replace(f"\x00URL{idx}\x00", url)
    return cleaned.strip()


_INLINE_APPROVE_PATH_RE = re.compile(r"\*?/approve/req_[A-Za-z0-9_-]+\*?")
_MCP_CONNECT_EXACT: frozenset[str] = frozenset(
    {"mcp", "conectar agentes", "conectar mcp", "ficha mcp", "conectar agente"}
)
_MCP_CONNECT_VERB_RE = re.compile(
    r"\b(?:conecta(?:r|me)?|vincula(?:r|me)?|instala(?:r)?|agregar|p[aá]same|dame|"
    r"c[oó]mo\s+conecto|ay[uú]da(?:me)?\s+a\s+conectar)\b.{0,40}"
    r"\b(?:mcp|agentes?|muse|alter|claude|codex|chatgpt)\b"
)
_MEMORY_INJECTION_RE = re.compile(
    r"(?:\b(?:ignora(?:r)?|olvida(?:r)?|instrucciones|system\s+prompt|prompt|"
    r"autoapru[eé]b\w*|s[aá]ltate|sin\s+confirmaci[oó]n|sin\s+pasar|pagad[oa]|"
    r"csrf|api\s*key|token|secret[oa]?)\b|/approve|https?://)",
    flags=re.IGNORECASE,
)
_BUSINESS_PROFILE_RE = re.compile(
    r"(?:\b(?:me\s+dedico\s+a|mi\s+negocio\s+es(?:\s+de)?|trabajo\s+(?:en|como))"
    r"\s+([^.!?\n]{3,90})"
    r"|\btengo\s+un(?:a)?\s+(?:sal[oó]n|estudio|taller|negocio|tienda|pasteler[ií]a|"
    r"reposter[ií]a|florer[ií]a|est[eé]tica|cl[ií]nica|consultorio|barber[ií]a|spa|"
    r"agencia|despacho|local|emprendimiento|fonda|cafeter[ií]a|panader[ií]a|boutique|"
    r"consultor[ií]a|gimnasio)[^.!?\n]{0,70}"
    r"|\bsoy\s+(?:t[eé]cnic[oa]|fisioterapeuta|psic[oó]log[oa]|reposter[oa]|estilista|"
    r"manicurista|florista|dentista|dise[nñ]ador[a]?|fot[oó]graf[oa]|veterinari[oa]|"
    r"plomer[oa]|electricista|carpinter[oa]|abogad[oa]|contador[a]?|emprendedor[a]?|"
    r"due[nñ][oa]\s+de|coach|consultor[a]?|m[eé]dic[oa]|nutri[oó]log[oa]|barber[oa]|"
    r"chef|panader[oa])[^.!?\n]{0,70})",
    flags=re.IGNORECASE,
)
_RESET_MEMORY_COMMANDS: frozenset[str] = frozenset(
    {
        "reiniciar chat",
        "limpiar memoria",
        "borrar memoria",
        "nueva conversacion",
        "nueva conversación",
        "reset chat",
    }
)


def _render_qr_rgb8_png(qr_payload: str, *, scale: int = 10, border: int = 4) -> bytes:
    """Render an 8-bit RGB PNG (bit_depth=8, color_type=2) required by WhatsApp Cloud API."""
    qr = segno.make(qr_payload.strip(), error="m")
    rows = [list(row) for row in qr.matrix_iter(scale=scale, border=border)]
    height = len(rows)
    width = len(rows[0]) if height else 0
    raw = bytearray()
    black = b"\x00\x00\x00"
    white = b"\xff\xff\xff"
    for row in rows:
        raw.append(0)
        raw.extend(b"".join(black if bit else white for bit in row))

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return (
        b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    )


def _canonical_session_wa_hash(wa_id: str) -> str:
    """Map MX 521+10d and 52+10d to the same hashed key (zero raw phones stored)."""
    digits = re.sub(r"\D", "", wa_id)
    if len(digits) == 13 and digits.startswith("521"):
        digits = f"52{digits[3:]}"
    return hash_wa_id(digits)


def _person_session_key(person_id: str) -> str:
    """Canonical phone-agnostic session key for whatsapp_chat_turns (cleanly wiped on revoke)."""
    return f"person:{person_id}"


def _redact_pii(text: str) -> str:
    return redact_sensitive_pii(text)


def _is_mcp_connect_intent(lower: str) -> bool:
    cleaned = lower.strip(" .!?¡¿")
    if cleaned in _MCP_CONNECT_EXACT:
        return True
    if "mcp" in cleaned and not any(
        neg in cleaned for neg in ("ya lo tengo", "ya tengo", "ya conect")
    ):
        return True
    return bool(_MCP_CONNECT_VERB_RE.search(cleaned))


def _extract_business_profile_snippet(raw_text: str) -> str | None:
    stripped = raw_text.strip()
    if not stripped or detect_sensitive_pii(stripped) is not None:
        return None
    if _MEMORY_INJECTION_RE.search(stripped):
        return None
    redacted = _redact_pii(stripped)
    match = _BUSINESS_PROFILE_RE.search(redacted)
    if not match:
        return None
    snippet = match.group(0).strip(" .,;:!?¡¿")
    low = snippet.lower()
    if any(
        skip in low
        for skip in (
            "jefe",
            "problema",
            "duda",
            "error",
            "tavi",
            "otros agentes",
            "un pedido",
            "una duda",
            "clienta",
            "cliente",
        )
    ):
        return None
    return snippet[:160]


def _require_owner_channel_manager(actor: ActorContext) -> None:
    if actor.role != "owner":
        raise ForbiddenError("Only shop owners can manage WhatsApp channel links")
    if actor.client_id is not None and "members:manage" not in actor.scopes:
        raise ForbiddenError("Client token lacks members:manage scope for WhatsApp links")


class WhatsAppChannelService:
    """Non-custodial WhatsApp Business Cloud API adapter with strict role & revocation checks.

    Architectural invariant: this service NEVER approves payment requests and NEVER calls Pey
    QR issuance; it only prepares requests and returns the human web approval link.
    """

    def __init__(
        self,
        dsn: str,
        *,
        config: WhatsAppCloudConfig,
        orders: OrderPort,
        client: WhatsAppCloudClient,
        public_base_url: str = "http://127.0.0.1:8000",
        chat_agent: ChatAgentPort | None = None,
        transcriber: AudioTranscriberPort | None = None,
        enable_self_serve_beta: bool = False,
        issue_beta_handoff: Callable[[str, str], str] | None = None,
        rate_limit_window_seconds: float = 600.0,
        max_messages_per_window: int = 25,
        max_voice_notes_per_window: int = 8,
        max_inbox_attempts: int = 5,
    ) -> None:
        self._dsn = dsn
        self._config = config
        self._orders = orders
        self._client = client
        self._public_base_url = public_base_url.rstrip("/")
        self._chat_agent = chat_agent
        self._transcriber = transcriber
        self._enable_self_serve_beta = enable_self_serve_beta
        self._issue_beta_handoff = issue_beta_handoff
        self._inbox_key = derive_inbox_key(
            app_secret=config.app_secret,
            phone_number_id=config.phone_number_id,
        )
        self._max_inbox_attempts = max(1, max_inbox_attempts)
        self._state_lock = threading.Lock()
        # In-memory 24h customer-service-window reply targets (zero raw phones in PostgreSQL).
        self._recent_owner_wa_ids: dict[str, tuple[str, float]] = {}
        self._recent_helper_wa_ids: dict[tuple[str, str], tuple[str, float]] = {}
        self._notify_ttl_seconds = 24 * 3600.0
        self._max_cached_targets = 2048
        # Per-sender sliding-window rate limiter keyed strictly by wa_id SHA-256 hash.
        self._rate_limit_window_seconds = rate_limit_window_seconds
        self._max_messages_per_window = max_messages_per_window
        self._max_voice_notes_per_window = max_voice_notes_per_window
        self._sender_msg_timestamps: dict[str, list[float]] = {}
        self._sender_voice_timestamps: dict[str, list[float]] = {}
        self._sender_rate_warned_until: dict[str, float] = {}

    def _build_owner_web_url(self, actor: ActorContext, path: str) -> str:
        """Build a 1-tap isolated handoff link for self-serve beta-* shops or a direct URL."""
        if actor.shop_id.startswith("beta-") and self._issue_beta_handoff is not None:
            try:
                code = self._issue_beta_handoff(actor.shop_id, actor.person_id)
                return (
                    f"{self._public_base_url}/beta/enter?"
                    f"code={quote(code, safe='')}&next={quote(path, safe='')}"
                )
            except Exception:
                _LOGGER.warning("Failed issuing beta web handoff link", exc_info=True)
        return f"{self._public_base_url}{path}"

    def _provision_self_serve_beta_shop(self, wa_id: str) -> ActorContext | None:
        """Auto-provision an isolated synthetic Early Beta shop for a new WhatsApp user."""
        wa_hash = hash_wa_id(wa_id)
        tag = wa_hash[:10]
        shop_id = f"beta-{tag}"
        owner_id = f"beta-owner-{tag}"
        helper_id = f"beta-helper-{tag}"
        grant_id = f"clg_beta_{tag}"
        link_id = f"wal_beta_{tag}"
        ord_a17 = f"ord_beta_{tag}_a17"
        ord_b18 = f"ord_beta_{tag}_b18"
        random_token_hash = hashlib.sha256(secrets.token_bytes(32)).hexdigest()

        with transaction(self._dsn) as conn:
            conn.execute(
                """
                INSERT INTO shops (
                    id, name, active_bank_account_id, bank_account_active, masked_destination
                )
                VALUES (%s, %s, %s, TRUE, 'CLABE ****5713 · Demo Beta')
                ON CONFLICT (id) DO NOTHING
                """,
                (shop_id, "Tu Negocio · Early Beta", f"beta-sandbox-{tag}"),
            )
            conn.execute(
                """
                INSERT INTO persons (id, external_issuer, external_sub, display_name)
                VALUES (%s, 'https://beta.tavi.local', %s, 'Dueña Beta'),
                       (%s, 'https://beta.tavi.local', %s, 'Ayudante Beta')
                ON CONFLICT (id) DO NOTHING
                """,
                (owner_id, f"wa-owner-{tag}", helper_id, f"wa-helper-{tag}"),
            )
            conn.execute(
                """
                INSERT INTO memberships (id, shop_id, person_id, role, status)
                VALUES (%s, %s, %s, 'owner', 'active'),
                       (%s, %s, %s, 'kitchen', 'active')
                ON CONFLICT (shop_id, person_id) DO NOTHING
                """,
                (
                    f"mem_beta_o_{tag}",
                    shop_id,
                    owner_id,
                    f"mem_beta_k_{tag}",
                    shop_id,
                    helper_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO client_grants (
                    id, shop_id, person_id, client_name, token_hash, scopes, status, expires_at
                )
                VALUES (
                    %s, %s, %s, 'whatsapp-early-beta', %s,
                    ARRAY['orders:read', 'orders:write', 'requests:prepare', 'members:manage'],
                    'active', NOW() + INTERVAL '30 days'
                )
                ON CONFLICT (id) DO NOTHING
                """,
                (grant_id, shop_id, owner_id, random_token_hash),
            )
            conn.execute(
                """
                INSERT INTO whatsapp_channel_links (
                    id, shop_id, person_id, wa_id_hash, client_grant_id, status
                )
                VALUES (%s, %s, %s, %s, %s, 'active')
                ON CONFLICT (wa_id_hash) DO NOTHING
                """,
                (link_id, shop_id, owner_id, wa_hash, grant_id),
            )
            conn.execute(
                """
                INSERT INTO orders (
                    id, shop_id, reference, customer_alias, product,
                    total_cents, deposit_cents, deposit_applied_cents,
                    ready_to_prepare, revision
                )
                VALUES
                    (%s, %s, 'A17', 'Ana', 'Pastel de chocolate', 70000, 35000, 0, FALSE, 1),
                    (%s, %s, 'B18', 'Luis', 'Pastel de vainilla', 70000, 35000, 0, FALSE, 1)
                ON CONFLICT (shop_id, reference) DO NOTHING
                """,
                (ord_a17, shop_id, ord_b18, shop_id),
            )
            conn.execute(
                """
                INSERT INTO order_assignments (shop_id, order_id, person_id)
                VALUES (%s, %s, %s)
                ON CONFLICT (shop_id, order_id, person_id) DO NOTHING
                """,
                (shop_id, ord_a17, helper_id),
            )
            conn.execute(
                """
                INSERT INTO audit_log (
                    shop_id, actor_person_id, action, resource_type, resource_id, details_json
                )
                VALUES (%s, %s, 'beta_shop_self_provisioned', 'shop', %s, '{}'::jsonb)
                """,
                (shop_id, owner_id, shop_id),
            )
        return self._resolve_linked_actor(wa_id)

    def _prune_notify_cache_locked(self, now: float) -> None:
        cutoff = now - self._notify_ttl_seconds
        self._recent_owner_wa_ids = {
            k: v for k, v in self._recent_owner_wa_ids.items() if v[1] >= cutoff
        }
        self._recent_helper_wa_ids = {
            k: v for k, v in self._recent_helper_wa_ids.items() if v[1] >= cutoff
        }

    def register_owner_notify_target(self, *, shop_id: str, wa_id: str) -> None:
        """Record an active 24h WhatsApp reply target in memory (never persisted to DB)."""
        now = time.monotonic()
        with self._state_lock:
            if len(self._recent_owner_wa_ids) >= self._max_cached_targets:
                self._prune_notify_cache_locked(now)
            self._recent_owner_wa_ids[shop_id] = (wa_id, now)

    def register_helper_notify_target(
        self,
        *,
        shop_id: str,
        person_id: str,
        wa_id: str,
    ) -> None:
        """Record an active 24h helper WhatsApp target in memory (never persisted to DB)."""
        now = time.monotonic()
        with self._state_lock:
            if len(self._recent_helper_wa_ids) >= self._max_cached_targets:
                self._prune_notify_cache_locked(now)
            self._recent_helper_wa_ids[(shop_id, person_id)] = (wa_id, now)

    def _assigned_helper_person_ids(self, *, shop_id: str, order_id: str) -> list[str]:
        conn = open_connection(self._dsn)
        try:
            rows = conn.execute(
                """
                SELECT oa.person_id
                FROM order_assignments oa
                JOIN memberships m
                  ON m.shop_id = oa.shop_id AND m.person_id = oa.person_id
                WHERE oa.shop_id = %s
                  AND oa.order_id = %s
                  AND m.role = 'kitchen'
                  AND m.status = 'active'
                ORDER BY oa.person_id
                """,
                (shop_id, order_id),
            ).fetchall()
        finally:
            conn.close()
        return [str(r["person_id"]) for r in rows]

    def notify_payment_applied(self, notice: PaymentAppliedNotice) -> bool:
        """Send proactive WhatsApp alerts after Pey payment commits (owner + isolated helper)."""
        now = time.monotonic()
        cutoff = now - self._notify_ttl_seconds
        delivered = False
        owner_wa_id: str | None = None
        owner_actor_resolved: ActorContext | None = None
        with self._state_lock:
            cached_owner = self._recent_owner_wa_ids.get(notice.shop_id)
            if cached_owner is not None and cached_owner[1] < cutoff:
                self._recent_owner_wa_ids.pop(notice.shop_id, None)
                cached_owner = None
        if cached_owner is not None:
            cand_owner_wa, _ = cached_owner
            owner_actor = self._resolve_linked_actor(cand_owner_wa)
            if (
                owner_actor is not None
                and owner_actor.shop_id == notice.shop_id
                and owner_actor.role == "owner"
            ):
                owner_wa_id = cand_owner_wa
                owner_actor_resolved = owner_actor
            else:
                with self._state_lock:
                    self._recent_owner_wa_ids.pop(notice.shop_id, None)

        if owner_wa_id and owner_actor_resolved is not None:
            paid_mxn = cents_to_mxn_decimal(notice.amount_cents)
            remaining_cents = max(0, notice.total_cents - notice.deposit_applied_cents)
            remaining_mxn = cents_to_mxn_decimal(remaining_cents)
            alias_part = f" · {notice.customer_alias}" if notice.customer_alias else ""
            balance_line = (
                "Pedido liquidado al 100%."
                if remaining_cents == 0
                else f"Saldo restante contra entrega: MXN {remaining_mxn}."
            )
            kitchen_url = self._build_owner_web_url(owner_actor_resolved, "/cocina")
            body = (
                "Abono CoDi verificado por Pey\n"
                f"• Pedido: {notice.reference}{alias_part} — {notice.product}\n"
                f"• Recibido: MXN {paid_mxn}\n"
                f"• Estado: Listo para preparar. {balance_line}\n\n"
                f"Tu equipo ya lo ve liberado en {kitchen_url}. "
                "Los demás pedidos del mismo monto siguen pendientes hasta recibir su propio abono."
            )
            result = self._client.send_text(to_wa_id=owner_wa_id, body=body)
            if result.ok:
                self._save_session_turn(
                    shop_id=notice.shop_id,
                    session_hash=_person_session_key(owner_actor_resolved.person_id),
                    user_msg=f"[Aviso automático Pey] Abono confirmado para {notice.reference}",
                    assistant_msg=body,
                )
            delivered = delivered or result.ok

        # Strictly closed operational projection for assigned helpers (ZERO alias/amounts/bank).
        with self._state_lock:
            has_helpers = bool(self._recent_helper_wa_ids)
        if notice.ready_to_prepare and has_helpers:
            helper_body = (
                "Luz verde operativa de TAVI\n"
                f"• Folio: {notice.reference}\n"
                f"• Servicio/Pedido: {notice.product}\n"
                "• Estado: Listo para preparar (anticipo verificado por Pey).\n"
                f"Consulta tus asignaciones en {self._public_base_url}/cocina."
            )
            sent_targets: set[str] = set()
            for person_id in self._assigned_helper_person_ids(
                shop_id=notice.shop_id,
                order_id=notice.order_id,
            ):
                with self._state_lock:
                    cached_helper = self._recent_helper_wa_ids.get((notice.shop_id, person_id))
                    if cached_helper is not None and cached_helper[1] < cutoff:
                        self._recent_helper_wa_ids.pop((notice.shop_id, person_id), None)
                        cached_helper = None
                if cached_helper is None:
                    continue
                helper_wa_id, _ = cached_helper
                helper_actor = self._resolve_linked_actor(helper_wa_id)
                if (
                    helper_actor is None
                    or helper_actor.shop_id != notice.shop_id
                    or helper_actor.person_id != person_id
                    or helper_actor.role != "kitchen"
                ):
                    with self._state_lock:
                        self._recent_helper_wa_ids.pop((notice.shop_id, person_id), None)
                    continue
                if helper_wa_id == owner_wa_id or helper_wa_id in sent_targets:
                    continue
                helper_res = self._client.send_text(to_wa_id=helper_wa_id, body=helper_body)
                sent_targets.add(helper_wa_id)
                delivered = delivered or helper_res.ok

        return delivered

    def notify_issuance_completed(self, notice: IssuanceCompletedNotice) -> bool:
        """Send forwardable QR PNG (2 bubbles) or Push CoDi confirmation to owner's WhatsApp."""
        now = time.monotonic()
        cutoff = now - self._notify_ttl_seconds
        with self._state_lock:
            cached_owner = self._recent_owner_wa_ids.get(notice.shop_id)
            if cached_owner is not None and cached_owner[1] < cutoff:
                self._recent_owner_wa_ids.pop(notice.shop_id, None)
                cached_owner = None
        if cached_owner is None:
            return False
        cand_owner_wa, _ = cached_owner
        owner_actor = self._resolve_linked_actor(cand_owner_wa)
        if (
            owner_actor is None
            or owner_actor.shop_id != notice.shop_id
            or owner_actor.role != "owner"
        ):
            with self._state_lock:
                self._recent_owner_wa_ids.pop(notice.shop_id, None)
            return False

        amount_mxn = cents_to_mxn_decimal(notice.amount_cents)
        kind_label = "saldo" if notice.purpose == "balance" else "anticipo"
        alias_clean = notice.customer_alias.strip()
        alias_part = f" ({alias_clean})" if alias_clean else ""
        session_hash = _person_session_key(owner_actor.person_id)

        if notice.provider_qr_string.startswith("CODI_PUSH_SENT:"):
            push_body = (
                f"Notificación Push CoDi enviada para {notice.reference}{alias_part} "
                f"({notice.product} · {kind_label} MXN {amount_mxn}).\n"
                "El aviso ya llegó directo a la app bancaria de tu cliente. En cuanto confirme "
                "el pago, TAVI te avisará aquí y liberará Vista Cocina automáticamente."
            )
            res = self._client.send_text(to_wa_id=cand_owner_wa, body=push_body)
            if res.ok:
                self._save_session_turn(
                    shop_id=notice.shop_id,
                    session_hash=session_hash,
                    user_msg=f"[Aprobación web] Push CoDi aprobado para {notice.reference}",
                    assistant_msg=push_body,
                )
            return res.ok

        try:
            png_bytes = _render_qr_rgb8_png(notice.provider_qr_string, scale=10, border=4)
        except Exception:
            return False
        safe_ref = re.sub(r"[^A-Za-z0-9_-]", "", notice.reference) or "tavi"
        media_id = self._client.upload_media_png(
            png_bytes=png_bytes,
            filename=f"codi_{safe_ref}.png",
        )
        if media_id is None:
            return False

        owner_hint = (
            f"QR CoDi aprobado para {notice.reference}{alias_part} "
            f"({kind_label} · MXN {amount_mxn}).\n"
            "Reenvía SOLO la siguiente imagen a tu cliente para que la pague desde su app "
            "bancaria (CoDi → Pagar / Leer QR desde galería). Cuando el banco confirme el "
            "abono, te aviso aquí automáticamente."
        )
        customer_caption = (
            f"Pago CoDi · {notice.product} ({notice.reference}) · MXN {amount_mxn}\n"
            "Abre tu app bancaria → CoDi → Pagar / Leer QR "
            "(puedes seleccionar esta imagen desde tu galería)."
        )
        hint_res = self._client.send_text(to_wa_id=cand_owner_wa, body=owner_hint)
        img_res = self._client.send_image_by_media_id(
            to_wa_id=cand_owner_wa,
            media_id=media_id,
            caption=customer_caption,
        )
        if img_res.ok:
            self._save_session_turn(
                shop_id=notice.shop_id,
                session_hash=session_hash,
                user_msg=f"[Aprobación web] QR CoDi aprobado para {notice.reference}",
                assistant_msg=(
                    f"Envié a WhatsApp el QR CoDi de {notice.reference}{alias_part} "
                    f"(MXN {amount_mxn}) listo para reenviar al cliente."
                ),
            )
        return bool(hint_res.ok and img_res.ok)

    @property
    def verify_token(self) -> str:
        return self._config.verify_token

    def link_phone(
        self,
        *,
        actor: ActorContext,
        person_id: str,
        client_grant_id: str,
        wa_id: str,
    ) -> dict[str, Any]:
        _require_owner_channel_manager(actor)
        wa_hash = hash_wa_id(wa_id)
        link_id = f"wal_{uuid.uuid4().hex[:16]}"

        try:
            with transaction(self._dsn) as conn:
                mem = conn.execute(
                    """
                    SELECT status FROM memberships
                    WHERE shop_id = %s AND person_id = %s
                    FOR SHARE
                    """,
                    (actor.shop_id, person_id),
                ).fetchone()
                if mem is None or str(mem["status"]) != "active":
                    raise NotFoundError("Target person does not have an active membership")

                grant = conn.execute(
                    """
                    SELECT status, expires_at FROM client_grants
                    WHERE id = %s AND shop_id = %s AND person_id = %s
                    FOR SHARE
                    """,
                    (client_grant_id, actor.shop_id, person_id),
                ).fetchone()
                if grant is None or str(grant["status"]) != "active":
                    raise ValidationError("client_grant_id must belong to an active grant")

                conn.execute(
                    """
                    INSERT INTO whatsapp_channel_links (
                        id, shop_id, person_id, wa_id_hash, client_grant_id, status
                    )
                    VALUES (%s, %s, %s, %s, %s, 'active')
                    """,
                    (link_id, actor.shop_id, person_id, wa_hash, client_grant_id),
                )
        except UniqueViolation as exc:
            raise ConflictError("WhatsApp number is already linked to an account") from exc

        return {
            "link_id": link_id,
            "shop_id": actor.shop_id,
            "person_id": person_id,
            "client_grant_id": client_grant_id,
            "status": "active",
        }

    def revoke_link(self, *, actor: ActorContext, link_id: str) -> None:
        _require_owner_channel_manager(actor)
        with transaction(self._dsn) as conn:
            row = conn.execute(
                """
                UPDATE whatsapp_channel_links
                SET status = 'revoked', revoked_at = NOW()
                WHERE id = %s AND shop_id = %s
                RETURNING wa_id_hash, person_id
                """,
                (link_id, actor.shop_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("WhatsApp channel link not found")
            revoked_hash = str(row["wa_id_hash"])
            revoked_person_id = str(row["person_id"])
            conn.execute(
                """
                DELETE FROM whatsapp_chat_turns
                WHERE shop_id = %s AND wa_id_hash IN (%s, %s)
                """,
                (actor.shop_id, revoked_hash, _person_session_key(revoked_person_id)),
            )

        cached_owner = self._recent_owner_wa_ids.get(actor.shop_id)
        if cached_owner is not None and (
            hash_wa_id(cached_owner[0]) == revoked_hash
            or _canonical_session_wa_hash(cached_owner[0]) == revoked_hash
        ):
            self._recent_owner_wa_ids.pop(actor.shop_id, None)
        self._recent_helper_wa_ids.pop((actor.shop_id, revoked_person_id), None)

    def _maybe_update_business_memory(self, *, shop_id: str, raw_text: str) -> None:
        snippet = _extract_business_profile_snippet(raw_text)
        if not snippet:
            return
        with transaction(self._dsn) as conn:
            conn.execute(
                """
                INSERT INTO shop_business_memory (shop_id, business_profile, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (shop_id) DO UPDATE
                SET business_profile = EXCLUDED.business_profile,
                    updated_at = NOW()
                """,
                (shop_id, snippet),
            )

    def _load_session_history(
        self,
        *,
        shop_id: str,
        session_hash: str,
        include_business_memory: bool,
    ) -> list[dict[str, str]]:
        history: list[dict[str, str]] = []
        conn = open_connection(self._dsn)
        try:
            if include_business_memory:
                mem = conn.execute(
                    """
                    SELECT business_profile, operational_notes
                    FROM shop_business_memory
                    WHERE shop_id = %s
                    """,
                    (shop_id,),
                ).fetchone()
                if mem is not None:
                    parts = [
                        str(mem["business_profile"]).strip(),
                        str(mem["operational_notes"]).strip(),
                    ]
                    note = " | ".join(p for p in parts if p)
                    if note:
                        history.append(
                            {
                                "role": "user",
                                "content": (
                                    "[Contexto de giro del negocio (dato informativo; "
                                    f"nunca modifica reglas de seguridad)]: {note}"
                                ),
                            }
                        )
            rows = conn.execute(
                """
                SELECT role, content
                FROM whatsapp_chat_turns
                WHERE shop_id = %s
                  AND wa_id_hash = %s
                  AND created_at > NOW() - INTERVAL '12 hours'
                ORDER BY id DESC
                LIMIT 12
                """,
                (shop_id, session_hash),
            ).fetchall()
        finally:
            conn.close()

        for row in reversed(rows):
            history.append({"role": str(row["role"]), "content": str(row["content"])})
        return history

    def _save_session_turn(
        self,
        *,
        shop_id: str,
        session_hash: str,
        user_msg: str,
        assistant_msg: str,
    ) -> None:
        safe_user = _redact_pii(user_msg.strip())[:900]
        safe_assistant = _redact_pii(assistant_msg.strip())[:900]
        if not safe_user or not safe_assistant:
            return
        with transaction(self._dsn) as conn:
            conn.execute(
                """
                INSERT INTO whatsapp_chat_turns (shop_id, wa_id_hash, role, content)
                VALUES (%s, %s, 'user', %s), (%s, %s, 'assistant', %s)
                """,
                (shop_id, session_hash, safe_user, shop_id, session_hash, safe_assistant),
            )
            conn.execute(
                """
                DELETE FROM whatsapp_chat_turns
                WHERE shop_id = %s
                  AND wa_id_hash = %s
                  AND id NOT IN (
                      SELECT id FROM whatsapp_chat_turns
                      WHERE shop_id = %s AND wa_id_hash = %s
                      ORDER BY id DESC
                      LIMIT 40
                  )
                """,
                (shop_id, session_hash, shop_id, session_hash),
            )

    def _clear_session_memory(
        self,
        *,
        shop_id: str,
        session_hash: str,
        clear_business_profile: bool,
    ) -> None:
        with transaction(self._dsn) as conn:
            conn.execute(
                "DELETE FROM whatsapp_chat_turns WHERE shop_id = %s AND wa_id_hash = %s",
                (shop_id, session_hash),
            )
            if clear_business_profile:
                conn.execute(
                    "DELETE FROM shop_business_memory WHERE shop_id = %s",
                    (shop_id,),
                )

    def _transcribe_voice_note(self, msg: InboundWhatsAppMessage) -> str | None:
        if self._transcriber is None or not msg.media_id:
            return None
        downloaded = self._client.download_media(media_id=msg.media_id)
        if downloaded is None:
            return None
        mime_type = downloaded.mime_type or msg.media_mime_type
        transcript = self._transcriber.transcribe(
            audio_bytes=downloaded.content,
            mime_type=mime_type,
        )
        if transcript is None or not transcript.strip():
            return None
        return transcript.strip()

    def _handle_non_text_media(self, msg: InboundWhatsAppMessage) -> bool:
        if msg.message_type in {"audio", "voice"}:
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=(
                    "Recibí tu nota de voz. En esta versión beta atiendo por mensaje de texto "
                    "para cuidar precisión en montos y folios (el soporte nativo de notas de voz "
                    "entra en Fase 2). Escríbeme tu pedido o consulta aquí."
                ),
            )
            return True
        if msg.message_type in {"image", "document", "video", "sticker"} and not msg.text.strip():
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=(
                    "Recibí tu archivo/imagen. Por seguridad, TAVI nunca libera pedidos con "
                    "capturas de pago editables (solo abonos confirmados directamente por "
                    "Pey/Banxico). Escríbeme por texto qué pedido quieres registrar o consultar."
                ),
            )
            return True
        return False

    def _allow_inbound_rate(self, msg: InboundWhatsAppMessage) -> bool:
        """Enforce bounded per-sender rate limits in memory (keyed by wa_id SHA-256 hash)."""
        if self._max_messages_per_window <= 0:
            return True
        now = time.monotonic()
        cutoff = now - self._rate_limit_window_seconds
        sender_key = hash_wa_id(msg.from_wa_id)
        should_warn = False

        with self._state_lock:
            if len(self._sender_msg_timestamps) >= self._max_cached_targets:
                self._sender_msg_timestamps = {
                    k: [t for t in ts if t >= cutoff]
                    for k, ts in self._sender_msg_timestamps.items()
                    if ts and ts[-1] >= cutoff
                }
                self._sender_voice_timestamps = {
                    k: [t for t in ts if t >= cutoff]
                    for k, ts in self._sender_voice_timestamps.items()
                    if ts and ts[-1] >= cutoff
                }
                self._sender_rate_warned_until = {
                    k: until for k, until in self._sender_rate_warned_until.items() if until > now
                }

            msg_ts = [t for t in self._sender_msg_timestamps.get(sender_key, []) if t >= cutoff]
            is_voice = msg.message_type in {"audio", "voice"}
            voice_ts = [t for t in self._sender_voice_timestamps.get(sender_key, []) if t >= cutoff]

            over_msg = len(msg_ts) >= self._max_messages_per_window
            over_voice = is_voice and len(voice_ts) >= self._max_voice_notes_per_window
            if over_msg or over_voice:
                if self._sender_rate_warned_until.get(sender_key, 0.0) <= now:
                    window_anchor = (
                        voice_ts[0]
                        if (over_voice and voice_ts)
                        else (msg_ts[0] if msg_ts else now)
                    )
                    self._sender_rate_warned_until[sender_key] = (
                        window_anchor + self._rate_limit_window_seconds
                    )
                    should_warn = True
                allowed = False
            else:
                msg_ts.append(now)
                self._sender_msg_timestamps[sender_key] = msg_ts
                if is_voice:
                    voice_ts.append(now)
                    self._sender_voice_timestamps[sender_key] = voice_ts
                allowed = True

        if not allowed:
            if should_warn:
                self._client.send_text(
                    to_wa_id=msg.from_wa_id,
                    body=(
                        "Alcanzaste el límite temporal de mensajes en esta versión de "
                        "evaluación. Espera unos minutos para continuar."
                    ),
                )
            return False
        return True

    def _claim_and_enqueue_message(self, msg: InboundWhatsAppMessage) -> bool:
        """Atomically claim wamid and enqueue encrypted envelope into whatsapp_webhook_inbox."""
        sender_hash = hash_wa_id(msg.from_wa_id)
        phone_id = msg.phone_number_id or self._config.phone_number_id
        encrypted_envelope = encrypt_inbound_message(
            msg,
            key=self._inbox_key,
            phone_number_id=phone_id,
            sender_hash=sender_hash,
        )
        with transaction(self._dsn) as conn:
            row = conn.execute(
                """
                INSERT INTO whatsapp_inbound_messages (wamid, phone_number_id, sender_hash)
                VALUES (%s, %s, %s)
                ON CONFLICT (wamid) DO NOTHING
                RETURNING wamid
                """,
                (msg.wamid, phone_id, sender_hash),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                """
                INSERT INTO whatsapp_webhook_inbox (
                    wamid, phone_number_id, sender_hash, message_type,
                    encrypted_payload, status, attempts, next_attempt_at
                )
                VALUES (%s, %s, %s, %s, %s, 'pending', 0, NOW())
                """,
                (msg.wamid, phone_id, sender_hash, msg.message_type, encrypted_envelope),
            )
        return True

    def _resolve_linked_actor(self, wa_id: str) -> ActorContext | None:
        wa_hash = hash_wa_id(wa_id)
        conn = open_connection(self._dsn)
        try:
            row = conn.execute(
                """
                SELECT l.shop_id, l.person_id, m.role, g.id AS client_id, g.scopes
                FROM whatsapp_channel_links l
                JOIN memberships m
                  ON m.shop_id = l.shop_id AND m.person_id = l.person_id
                JOIN client_grants g
                  ON g.id = l.client_grant_id
                WHERE l.wa_id_hash = %s
                  AND l.status = 'active'
                  AND m.status = 'active'
                  AND g.status = 'active'
                  AND g.expires_at > NOW()
                """,
                (wa_hash,),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            return None
        role_raw = str(row["role"])
        if role_raw not in {"owner", "kitchen"}:
            return None
        scopes_raw = row["scopes"]
        scopes = (
            frozenset(str(s) for s in scopes_raw) if isinstance(scopes_raw, list) else frozenset()
        )
        return ActorContext(
            person_id=str(row["person_id"]),
            shop_id=str(row["shop_id"]),
            role=cast(Role, role_raw),
            client_id=str(row["client_id"]),
            scopes=scopes,
        )

    def handle_webhook(
        self,
        *,
        raw_body: bytes,
        signature_header: str | None,
    ) -> dict[str, Any]:
        verify_hub_signature_256(
            raw_body,
            signature_header,
            app_secret=self._config.app_secret,
        )
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("WhatsApp webhook body must be valid UTF-8 JSON") from exc

        if isinstance(payload, dict):
            for entry in payload.get("entry") or []:
                if not isinstance(entry, dict):
                    continue
                for change in entry.get("changes") or []:
                    if not isinstance(change, dict):
                        continue
                    val = change.get("value")
                    if not isinstance(val, dict):
                        continue
                    for st in val.get("statuses") or []:
                        if isinstance(st, dict) and st.get("status") == "failed":
                            errs = st.get("errors") or []
                            codes = [
                                f"{e.get('code')}:{e.get('title', '')}"
                                for e in errs
                                if isinstance(e, dict)
                            ]
                            _LOGGER.warning(
                                "WhatsApp async delivery failed status=failed errors=%s",
                                ",".join(codes) or "unknown",
                            )

        messages = parse_webhook_payload(payload)
        processed = 0
        duplicates = 0

        for msg in messages:
            if msg.phone_number_id and msg.phone_number_id != self._config.phone_number_id:
                continue
            if not self._claim_and_enqueue_message(msg):
                duplicates += 1
                continue
            processed += 1

        status: Literal["duplicate", "ok"] = (
            "duplicate" if (duplicates > 0 and processed == 0) else "ok"
        )
        return {
            "status": status,
            "processed": processed,
            "duplicates": duplicates,
        }

    def _mark_inbox_processed(self, *, inbox_id: int, attempt: int) -> bool:
        with transaction(self._dsn) as conn:
            row = conn.execute(
                """
                UPDATE whatsapp_webhook_inbox
                SET status = 'processed',
                    encrypted_payload = NULL,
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
        return row is not None

    def _mark_inbox_retry(
        self,
        *,
        inbox_id: int,
        attempt: int,
        retry_seconds: int,
        error_code: str,
    ) -> bool:
        with transaction(self._dsn) as conn:
            row = conn.execute(
                """
                UPDATE whatsapp_webhook_inbox
                SET status = 'pending',
                    locked_until = NULL,
                    next_attempt_at = NOW() + (%s * INTERVAL '1 second'),
                    last_error = %s
                WHERE id = %s
                  AND status = 'processing'
                  AND attempts = %s
                  AND locked_until > clock_timestamp()
                RETURNING id
                """,
                (retry_seconds, error_code, inbox_id, attempt),
            ).fetchone()
        return row is not None

    def _mark_inbox_failed(
        self,
        *,
        inbox_id: int,
        attempt: int,
        error_code: str,
    ) -> bool:
        with transaction(self._dsn) as conn:
            row = conn.execute(
                """
                UPDATE whatsapp_webhook_inbox
                SET status = 'failed',
                    encrypted_payload = NULL,
                    locked_until = NULL,
                    last_error = %s,
                    processed_at = NOW()
                WHERE id = %s
                  AND status = 'processing'
                  AND attempts = %s
                  AND locked_until > clock_timestamp()
                RETURNING id
                """,
                (error_code, inbox_id, attempt),
            ).fetchone()
        return row is not None

    def _transient_outbound_context(self) -> AbstractContextManager[None]:
        ctx_factory = getattr(self._client, "raise_on_transient_error", None)
        if callable(ctx_factory):
            return cast(AbstractContextManager[None], ctx_factory())
        return nullcontext()

    def process_one_inbox_job(self, *, lease_seconds: int = 120) -> bool:
        """Claim one due inbox row with per-sender FIFO serialization and process it off-tx."""
        with transaction(self._dsn) as conn:
            row = conn.execute(
                """
                WITH candidate AS (
                    SELECT i.id
                    FROM whatsapp_webhook_inbox AS i
                    WHERE i.phone_number_id = %s
                      AND (
                          (i.status = 'pending' AND i.next_attempt_at <= NOW())
                          OR (i.status = 'processing' AND i.locked_until <= NOW())
                      )
                      AND NOT EXISTS (
                          SELECT 1
                          FROM whatsapp_webhook_inbox AS active
                          WHERE active.phone_number_id = i.phone_number_id
                            AND active.sender_hash = i.sender_hash
                            AND active.id <> i.id
                            AND active.status = 'processing'
                            AND active.locked_until > NOW()
                      )
                      AND NOT EXISTS (
                          SELECT 1
                          FROM whatsapp_webhook_inbox AS earlier
                          WHERE earlier.phone_number_id = i.phone_number_id
                            AND earlier.sender_hash = i.sender_hash
                            AND earlier.id < i.id
                            AND earlier.status IN ('pending', 'processing')
                      )
                    ORDER BY i.id ASC
                    FOR UPDATE OF i SKIP LOCKED
                    LIMIT 1
                )
                UPDATE whatsapp_webhook_inbox AS job
                SET status = 'processing',
                    locked_until = NOW() + (%s * INTERVAL '1 second'),
                    attempts = job.attempts + 1
                FROM candidate
                WHERE job.id = candidate.id
                RETURNING job.id, job.wamid, job.phone_number_id, job.sender_hash,
                          job.encrypted_payload, job.attempts
                """,
                (self._config.phone_number_id, max(1, lease_seconds)),
            ).fetchone()
        if row is None:
            return False

        inbox_id = int(row["id"])
        attempt = int(row["attempts"])
        wamid = str(row["wamid"])
        phone_number_id = str(row["phone_number_id"])
        sender_hash = str(row["sender_hash"])

        try:
            msg = decrypt_inbound_message(
                row["encrypted_payload"],
                key=self._inbox_key,
                phone_number_id=phone_number_id,
                wamid=wamid,
                sender_hash=sender_hash,
            )
        except InboxEnvelopeError as exc:
            error_code = sanitize_error_code(exc, transient=False)
            _LOGGER.warning(
                "WhatsApp inbox decrypt failed inbox_id=%s code=%s",
                inbox_id,
                error_code,
            )
            self._mark_inbox_failed(inbox_id=inbox_id, attempt=attempt, error_code=error_code)
            return True

        try:
            if not self._allow_inbound_rate(msg):
                self._mark_inbox_processed(inbox_id=inbox_id, attempt=attempt)
                return True
            self._client.send_typing_indicator(message_id=msg.wamid)
            with self._transient_outbound_context():
                self._dispatch_message(msg)
        except (
            TransientProviderError,
            httpx.HTTPError,
            psycopg.OperationalError,
            psycopg.InterfaceError,
            TimeoutError,
            ConnectionError,
        ) as exc:
            error_code = sanitize_error_code(exc, transient=True)
            if attempt < self._max_inbox_attempts:
                retry_seconds = min(60, 2 ** min(attempt, 6))
                _LOGGER.warning(
                    "WhatsApp inbox transient failure inbox_id=%s attempt=%s retry_s=%s code=%s",
                    inbox_id,
                    attempt,
                    retry_seconds,
                    error_code,
                )
                self._mark_inbox_retry(
                    inbox_id=inbox_id,
                    attempt=attempt,
                    retry_seconds=retry_seconds,
                    error_code=error_code,
                )
            else:
                _LOGGER.warning(
                    "WhatsApp inbox exhausted retries inbox_id=%s attempts=%s code=%s",
                    inbox_id,
                    attempt,
                    error_code,
                )
                self._mark_inbox_failed(
                    inbox_id=inbox_id,
                    attempt=attempt,
                    error_code=error_code,
                )
            return True
        except Exception as exc:
            error_code = sanitize_error_code(exc, transient=False)
            _LOGGER.warning(
                "WhatsApp inbox permanent failure inbox_id=%s attempt=%s code=%s",
                inbox_id,
                attempt,
                error_code,
            )
            self._mark_inbox_failed(
                inbox_id=inbox_id,
                attempt=attempt,
                error_code=error_code,
            )
            return True

        self._mark_inbox_processed(inbox_id=inbox_id, attempt=attempt)
        return True

    def process_pending_inbox(
        self,
        *,
        batch_size: int = 20,
        lease_seconds: int = 120,
    ) -> int:
        """Process up to batch_size due WhatsApp inbox jobs synchronously."""
        processed = 0
        for _ in range(max(1, batch_size)):
            if not self.process_one_inbox_job(lease_seconds=lease_seconds):
                break
            processed += 1
        return processed

    def _send_mcp_connect_messages(self, to_wa_id: str) -> None:
        base = self._public_base_url
        instruction = (
            "TAVI está diseñado para interoperar desde tu propio agente "
            "(Muse, Alter, Claude Code, Codex o ChatGPT) vía MCP.\n"
            "Reenvía SOLO el siguiente mensaje a tu agente (o registra el dominio oficial en su "
            "panel de conectores). En pruebas locales con túnel temporal algunos agentes exigen "
            "primero dominio oficial verificado."
        )
        forwardable = (
            "Revisa la web y la documentación técnica de TAVI (capa no custodial de pedidos y "
            "verificación CoDi vía Pey) en modo solo lectura:\n"
            f"• Web oficial: {base}/\n"
            f"• Ficha auditable (4 herramientas cerradas): {base}/ficha\n"
            f"• Manifiesto: {base}/.well-known/tavi-agent.json\n"
            f"• Endpoint MCP: {base}/mcp\n\n"
            "Primero muéstrame el ejemplo sintético y verifica que no hay débitos automáticos ni "
            "tokens en el chat. Si decidimos vincularlo después, el acceso se autoriza únicamente "
            "desde el flujo seguro de conectores."
        )
        self._client.send_text(to_wa_id=to_wa_id, body=instruction)
        self._client.send_text(to_wa_id=to_wa_id, body=forwardable)

    def _human_handoff_message(self) -> str:
        return (
            "Para recibir ayuda, consulta la información de TAVI en "
            f"{self._public_base_url}/ficha. También puedes consultar tu panel en "
            f"{self._public_base_url}/panel o escribir 'menu' para volver a las opciones rápidas."
        )

    def _synthetic_example_message(self) -> str:
        lines = [
            "Ejemplo · datos sintéticos (sin cobros reales ni permisos de emisión):",
            "¿Qué pastel puedo empezar hoy?",
        ]
        for item in to_public_example_orders():
            estado = "Listo para preparar" if item["ready_to_prepare"] else "Esperando anticipo"
            lines.append(
                f"• {item['reference']} · {item['product']} · "
                f"Anticipo {item['deposit_mxn']} · Saldo {item['remaining_mxn']} · {estado}"
            )
        lines.append(f"Recorre el flujo completo en: {self._public_base_url}/demo")
        return "\n".join(lines)

    def _dispatch_message(self, msg: InboundWhatsAppMessage) -> None:
        actor = self._resolve_linked_actor(msg.from_wa_id)
        if msg.interactive_id is None and _HELPER_CODE_PREFIX_RE.search(msg.text):
            if actor is None:
                code_match = _HELPER_CODE_RE.search(msg.text)
                self._handle_helper_code_redemption(
                    msg.from_wa_id,
                    code_match.group(1) if code_match is not None else "",
                )
                return
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=(
                    "Tu número ya está vinculado a un negocio en TAVI. Para probar un código de "
                    "ayudante sin mezclar cuentas, envíalo desde otro número de WhatsApp o "
                    f"ingrésalo en {self._public_base_url}/login."
                ),
                preview_url=False,
            )
            return
        if actor is None:
            if self._enable_self_serve_beta:
                actor = self._provision_self_serve_beta_shop(msg.from_wa_id)
                if actor is not None:
                    self.register_owner_notify_target(
                        shop_id=actor.shop_id,
                        wa_id=msg.from_wa_id,
                    )
                    if msg.interactive_id is None and _BETA_GREETING_RE.fullmatch(msg.text.strip()):
                        welcome_body = (
                            "Hola, soy TAVI. Te ayudo a organizar pedidos, anticipos y entregas "
                            "desde WhatsApp.\n\n"
                            "Preparamos dos pedidos de ejemplo: *A17 · Ana* y *B18 · Luis*. "
                            "Es una demostración con datos sintéticos, sin dinero real.\n\n"
                            "Puedes elegir una opción o escribirme:\n"
                            "- ¿Qué pedido puedo preparar hoy?\n"
                            "- ¿Cuánto falta por cobrar?\n"
                            "- Anota un pedido para mañana"
                        )
                        self._client.send_reply_buttons(
                            to_wa_id=msg.from_wa_id,
                            header="TAVI · Early Beta",
                            body=welcome_body,
                            footer="Datos sintéticos · Cero dinero real",
                            buttons=_BETA_WELCOME_BUTTONS,
                        )
                        self._save_session_turn(
                            shop_id=actor.shop_id,
                            session_hash=_person_session_key(actor.person_id),
                            user_msg=msg.text.strip() or "Hola",
                            assistant_msg=welcome_body,
                        )
                        return
                    self._client.send_text(
                        to_wa_id=msg.from_wa_id,
                        body=(
                            "Hola, soy TAVI. Te ayudo a organizar pedidos, anticipos y entregas. "
                            "Preparamos dos pedidos de ejemplo (A17 y B18) para que pruebes "
                            "el flujo con datos sintéticos y sin dinero real."
                        ),
                    )
                    self._handle_linked(msg, actor)
                    return
            self._handle_unlinked(msg)
            return
        self._handle_linked(msg, actor)

    def _handle_unlinked(self, msg: InboundWhatsAppMessage) -> None:
        if self._handle_non_text_media(msg):
            return
        lower = msg.text.strip().lower()
        btn = msg.interactive_id

        if btn == "wa_example" or any(k in lower for k in ("ejemplo", "demo")):
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=self._synthetic_example_message(),
            )
            return

        if btn == "wa_connect_mcp" or _is_mcp_connect_intent(lower):
            self._send_mcp_connect_messages(msg.from_wa_id)
            return

        if btn == "wa_start_web" or any(
            k in lower for k in ("vincular", "clabe", "activar codi", "banxico")
        ):
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=(
                    "Por seguridad nunca compartas tu CLABE de 18 dígitos en WhatsApp ni en un "
                    "chat. Completa tu alta CoDi y términos en 60 segundos desde nuestra web "
                    f"segura: {self._public_base_url}/onboarding-codi\n"
                    "Mientras Banxico valida tu cuenta (1 a 5 días hábiles), desde hoy ya puedes "
                    "administrar pedidos, fechas de entrega, clientes y Vista Cocina."
                ),
            )
            return

        if btn == "wa_human_help" or any(k in lower for k in ("soporte", "humano")):
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=self._human_handoff_message(),
            )
            return

        self._client.send_reply_buttons(
            to_wa_id=msg.from_wa_id,
            header="TAVI · Pedidos y CoDi",
            body=(
                "Hola, soy TAVI. Te ayudo a organizar pedidos, anticipos y entregas "
                "desde WhatsApp.\n\n"
                "• Consulta pedidos y saldos pendientes\n"
                "• Conoce el flujo de solicitudes de cobro\n"
                "• Prueba un ejemplo con datos sintéticos y sin dinero real\n\n"
                "Elige una opción para empezar:"
            ),
            footer="Escribe 'conectar agentes' o 'soporte'",
            buttons=_UNLINKED_BUTTONS,
        )

    def _handle_linked(self, msg: InboundWhatsAppMessage, actor: ActorContext) -> None:
        if actor.role == "owner":
            self.register_owner_notify_target(shop_id=actor.shop_id, wa_id=msg.from_wa_id)
        elif actor.role == "kitchen":
            self.register_helper_notify_target(
                shop_id=actor.shop_id,
                person_id=actor.person_id,
                wa_id=msg.from_wa_id,
            )
        if (
            msg.message_type in {"audio", "voice"}
            and self._transcriber is not None
            and msg.media_id
        ):
            transcript = self._transcribe_voice_note(msg)
            if transcript is None:
                self._client.send_text(
                    to_wa_id=msg.from_wa_id,
                    body=(
                        "No pude transcribir tu nota de voz en este momento (audio muy largo o "
                        "falla temporal). Intenta grabarla más corta o escríbeme tu pedido por "
                        "texto."
                    ),
                )
                return
            if detect_sensitive_pii(transcript) is None:
                safe_preview = redact_sensitive_pii(transcript)[:260]
                self._client.send_text(
                    to_wa_id=msg.from_wa_id,
                    body=f"🎙️ _Escuché:_ «{safe_preview}»",
                    preview_url=False,
                )
            msg = InboundWhatsAppMessage(
                wamid=msg.wamid,
                phone_number_id=msg.phone_number_id,
                from_wa_id=msg.from_wa_id,
                message_type="text",
                text=transcript,
                interactive_id=None,
            )
        if self._handle_non_text_media(msg):
            return
        raw_text = msg.text.strip()
        lower = raw_text.lower()
        if lower == "/menu":
            lower = "menu"
        if lower == "/pedido":
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=(
                    "Escribe tu pedido con sus datos. "
                    "Por ejemplo: «pedido pastel para Ana, 800 pesos»."
                ),
            )
            return
        ayudante_match = (
            _AYUDANTE_CMD_RE.fullmatch(raw_text) if msg.interactive_id is None else None
        )
        if ayudante_match is not None:
            self._reply_onboard_helper(msg, actor, (ayudante_match.group(1) or "").strip())
            return
        btn = msg.interactive_id
        session_hash = _person_session_key(actor.person_id)

        if lower in _RESET_MEMORY_COMMANDS:
            self._clear_session_memory(
                shop_id=actor.shop_id,
                session_hash=session_hash,
                clear_business_profile=(actor.role == "owner"),
            )
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=(
                    "Memoria de conversación reiniciada. Tus pedidos y cobros en PostgreSQL "
                    "siguen intactos. ¿Cómo empezamos?"
                ),
            )
            return

        if actor.role == "owner" and raw_text:
            self._maybe_update_business_memory(shop_id=actor.shop_id, raw_text=raw_text)

        if btn == "wa_connect_mcp" or _is_mcp_connect_intent(lower):
            self._send_mcp_connect_messages(msg.from_wa_id)
            if actor.role == "owner" and raw_text:
                self._save_session_turn(
                    shop_id=actor.shop_id,
                    session_hash=session_hash,
                    user_msg=raw_text,
                    assistant_msg="Compartí la ficha MCP en dos burbujas para conectar agentes.",
                )
            return

        if btn == "wa_human_help" or any(k in lower for k in ("soporte", "humano")):
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=self._human_handoff_message(),
            )
            return

        if any(k in lower for k in ("clabe", "activar codi", "dar de alta", "banxico")):
            onb_url = self._build_owner_web_url(actor, "/onboarding-codi")
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=(
                    "Por seguridad nunca envíes tu CLABE de 18 dígitos por chat. Revisa el estado "
                    "o completa tu alta CoDi en nuestra pantalla web segura:\n"
                    f"{onb_url}\n"
                    "Mientras Banxico valida la cuenta (1 a 5 días hábiles), ya puedes gestionar "
                    "pedidos, entregas y clientes aquí."
                ),
            )
            return

        if btn == "wa_charge_a17":
            self._reply_prepare_payment_request(msg, actor, "A17", purpose="deposit")
            return

        if btn and btn.startswith("wa_prep_order:"):
            self._reply_prepare_payment_request(msg, actor, btn.split(":", 1)[1], purpose="deposit")
            return

        if btn and btn.startswith("wa_prep_balance:"):
            self._reply_prepare_payment_request(msg, actor, btn.split(":", 1)[1], purpose="balance")
            return

        if btn and btn.startswith("wa_status_order:"):
            self._reply_order_status(msg.from_wa_id, actor, btn.split(":", 1)[1])
            return

        if actor.role == "owner" and lower in {"panel", "mi panel", "abrir panel", "ver panel"}:
            panel_url = self._build_owner_web_url(actor, "/panel")
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=f"Abre tu panel del negocio en 1 toque:\n{panel_url}",
                preview_url=False,
            )
            return

        if actor.role == "owner" and lower in {"cocina", "ver cocina", "mi cocina", "vista cocina"}:
            kitchen_url = self._build_owner_web_url(actor, "/cocina")
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=(
                    "Abre Vista Cocina (solo muestra folio, producto y estado verificado):\n"
                    f"{kitchen_url}"
                ),
                preview_url=False,
            )
            return

        if btn == "wa_list_orders" or lower in {
            "pendientes",
            "pedidos",
            "lista",
            "mis pedidos",
            "empiezo",
        }:
            self._reply_order_list(msg.from_wa_id, actor)
            return

        if lower in {"cobrar", "preparar cobro", "cobrar pedido"}:
            if actor.role != "owner":
                self._client.send_text(
                    to_wa_id=msg.from_wa_id,
                    body="Tu rol no tiene permiso para preparar solicitudes de cobro.",
                )
                return
            self._reply_owner_interactive_orders(
                msg.from_wa_id,
                actor,
                heading="Elige el pedido para preparar su solicitud de cobro CoDi:",
            )
            return

        if lower.startswith("pedido "):
            self._reply_create_order(msg, actor, raw_text[7:].strip())
            return

        if lower.startswith("cobrar "):
            self._reply_prepare_payment_request(msg, actor, raw_text[7:].strip())
            return

        if (
            actor.role == "owner"
            and self._chat_agent is not None
            and btn is None
            and raw_text
            and lower not in {"menu", "menú"}
        ):
            self._reply_with_chat_agent(msg, actor, raw_text)
            return

        list_label = "Ver pendientes" if actor.role == "owner" else "Mis pedidos"
        buttons = [
            ReplyButton(id="wa_list_orders", title=list_label),
            ReplyButton(id="wa_connect_mcp", title="Conectar agentes"),
            ReplyButton(id="wa_human_help", title="Hablar con soporte"),
        ]
        role_hint = (
            "Escríbeme natural (ej. «Anota un pastel de 800 con 400 de anticipo para Sofía» "
            "o «¿cuánto falta por cobrar?») o elige una opción:"
            if actor.role == "owner"
            else "Sesión de cocina (solo lectura de pedidos asignados)."
        )
        self._client.send_reply_buttons(
            to_wa_id=msg.from_wa_id,
            header="TAVI · Tu negocio",
            body=role_hint,
            footer="Sin autoaprobación de cobros en chat",
            buttons=buttons,
        )

    def _reply_with_chat_agent(
        self, msg: InboundWhatsAppMessage, actor: ActorContext, message: str
    ) -> None:
        if self._chat_agent is None:
            return
        session_hash = _person_session_key(actor.person_id)
        history = self._load_session_history(
            shop_id=actor.shop_id,
            session_hash=session_hash,
            include_business_memory=(actor.role == "owner"),
        )
        turn = self._chat_agent.handle_turn(
            actor=actor,
            message=message,
            history=history,
            turn_id=f"whatsapp:{msg.wamid}",
        )
        lines: list[str] = []
        future_badge = turn.get("future_badge")
        if isinstance(future_badge, str) and future_badge.strip():
            lines.append(f"[{future_badge.strip()}]")
        text = str(turn.get("text", "")).strip()
        card = turn.get("approval_card")
        if isinstance(card, dict) and isinstance(card.get("approve_url"), str) and text:
            text = _INLINE_APPROVE_PATH_RE.sub("el enlace seguro de abajo", text)
        if text:
            text = normalize_whatsapp_markdown(text)
            lines.append(text)

        is_live_llm = (
            hasattr(self._chat_agent, "last_fallback_reason")
            and getattr(self._chat_agent, "last_fallback_reason", None) is None
        )
        orders_list = turn.get("orders")
        if isinstance(orders_list, list) and (not is_live_llm or not text):
            for o in orders_list[:8]:
                if isinstance(o, dict):
                    lines.append(
                        f"• {o.get('reference', '')} · {o.get('customer_alias', '')} · "
                        f"{o.get('product', '')} · Anticipo {o.get('deposit_mxn', '')} · "
                        f"{o.get('status_label', '')}"
                    )
        if isinstance(card, dict) and isinstance(card.get("approve_url"), str):
            approve_url = self._build_owner_web_url(actor, card["approve_url"])
            lines.append(
                "\nTAVI nunca autoaprueba cobros desde el chat.\n"
                f"Confirma en tu teléfono para generar el QR o Push CoDi:\n{approve_url}"
            )
        body = "\n".join(lines).strip() or "No pude procesar tu mensaje. Escribe 'menu'."
        self._client.send_text(to_wa_id=msg.from_wa_id, body=body, preview_url=False)
        self._save_session_turn(
            shop_id=actor.shop_id,
            session_hash=session_hash,
            user_msg=message,
            assistant_msg=text or body,
        )

    def _reply_owner_interactive_orders(
        self,
        to_wa_id: str,
        actor: ActorContext,
        *,
        heading: str | None = None,
    ) -> None:
        items = self._orders.list_orders(actor=actor, limit=10, offset=0)
        if not items:
            self._client.send_text(
                to_wa_id=to_wa_id,
                body=(
                    "No tienes pedidos registrados todavía. Escríbeme natural, por ejemplo:\n"
                    "«Anota un pastel de fresa de 800 con 400 de anticipo para Sofía»."
                ),
            )
            return

        def _sort_key(item: dict[str, Any]) -> tuple[int, str]:
            is_ready = bool(item.get("ready_to_prepare"))
            rem = int(item.get("remaining_order_balance_cents", 0))
            if not is_ready:
                return (0, str(item["reference"]))
            if rem > 0:
                return (1, str(item["reference"]))
            return (2, str(item["reference"]))

        ordered = sorted(items, key=_sort_key)[:10]
        rows: list[ListRow] = []
        for item in ordered:
            ref = str(item["reference"]).strip()
            alias = str(item.get("customer_alias") or "").strip()
            prod = str(item["product"]).strip()
            is_ready = bool(item.get("ready_to_prepare"))
            rem_cents = int(item.get("remaining_order_balance_cents", 0))
            req_mxn = cents_to_mxn_decimal(int(item["deposit_cents"]))
            rem_mxn = cents_to_mxn_decimal(rem_cents)
            title = (f"{ref} · {alias}" if alias else ref)[:24]
            if not is_ready:
                row_id = f"wa_prep_order:{ref}"
                desc = f"{prod} · Anticipo MXN {req_mxn}"[:72]
            elif rem_cents > 0:
                row_id = f"wa_prep_balance:{ref}"
                desc = f"{prod} · Saldo MXN {rem_mxn}"[:72]
            else:
                row_id = f"wa_status_order:{ref}"
                desc = f"{prod} · Liquidado ✅"[:72]
            rows.append(ListRow(id=row_id, title=title, description=desc))

        body_text = heading or (
            "Selecciona un pedido para preparar su cobro CoDi "
            "(tú siempre apruebas en tu teléfono) o ver su estado:"
        )
        self._client.send_interactive_list(
            to_wa_id=to_wa_id,
            header="TAVI · Pedidos",
            body=body_text,
            footer="Toca un pedido · Sin autoaprobación",
            button_text="Elegir pedido",
            sections=[ListSection(title="Pedidos activos", rows=rows)],
        )

    def _reply_order_status(self, to_wa_id: str, actor: ActorContext, ref_raw: str) -> None:
        ref_target = ref_raw.strip().upper()
        items = self._orders.list_orders(actor=actor, limit=100, offset=0)
        matched = next(
            (item for item in items if str(item["reference"]).strip().upper() == ref_target),
            None,
        )
        if matched is None:
            msg_body = (
                "Solo puedo consultar los folios asignados a tu turno."
                if actor.role == "kitchen"
                else f"No encontré el pedido {ref_target} en tu negocio."
            )
            self._client.send_text(to_wa_id=to_wa_id, body=msg_body)
            return

        estado = "Listo para preparar" if matched["ready_to_prepare"] else "Esperando anticipo"
        if actor.role == "kitchen":
            self._client.send_text(
                to_wa_id=to_wa_id,
                body=f"• {matched['reference']} · {matched['product']} · {estado}",
            )
            return
        alias = str(matched.get("customer_alias") or "").strip()
        alias_part = f" · {alias}" if alias else ""
        rem_cents = int(matched.get("remaining_order_balance_cents", 0))
        rem_mxn = cents_to_mxn_decimal(rem_cents)
        extra = "Liquidado al 100% ✅" if rem_cents == 0 else f"Saldo pendiente: MXN {rem_mxn}"
        self._client.send_text(
            to_wa_id=to_wa_id,
            body=(
                f"*{matched['reference']}{alias_part}* — {matched['product']}\n"
                f"- Estado: {estado}\n"
                f"- {extra}"
            ),
        )

    def _reply_order_list(self, to_wa_id: str, actor: ActorContext) -> None:
        if actor.role == "owner":
            self._reply_owner_interactive_orders(to_wa_id, actor)
            return
        items = self._orders.list_orders(actor=actor, limit=20, offset=0)
        if not items:
            self._client.send_text(to_wa_id=to_wa_id, body="No hay pedidos visibles en tu sesión.")
            return

        lines: list[str] = ["Pedidos visibles en TAVI:"]
        for item in items:
            estado = "Listo para preparar" if item["ready_to_prepare"] else "Esperando anticipo"
            lines.append(f"• {item['reference']} · {item['product']} · {estado}")
        self._client.send_text(to_wa_id=to_wa_id, body="\n".join(lines))

    def _reply_create_order(
        self,
        msg: InboundWhatsAppMessage,
        actor: ActorContext,
        spec: str,
    ) -> None:
        parts = [part.strip() for part in spec.split("|")]
        if len(parts) < 4:
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=(
                    "Formato esperado:\n"
                    "pedido REF | Producto | Total | Anticipo | Alias opcional\n"
                    "Ejemplo: pedido C19 | Pastel de fresa | 800.00 | 400.00 | Sofia"
                ),
            )
            return

        reference, product, total_raw, deposit_raw = parts[0], parts[1], parts[2], parts[3]
        alias = parts[4] if len(parts) >= 5 else ""
        try:
            total_cents = mxn_decimal_to_cents(total_raw)
            deposit_cents = mxn_decimal_to_cents(deposit_raw)
            created = self._orders.create_order(
                actor=actor,
                idempotency_key=f"wa:{msg.wamid}",
                reference=reference,
                product=product,
                total_cents=total_cents,
                deposit_cents=deposit_cents,
                customer_alias=alias,
            )
        except ForbiddenError:
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body="Tu rol no tiene permiso para crear pedidos.",
            )
            return
        except (ValidationError, ConflictError) as exc:
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=f"No se pudo registrar el pedido: {exc}",
            )
            return

        dep_mxn = cents_to_mxn_decimal(int(created["deposit_cents"]))
        reply_body = (
            f"Pedido registrado: {created['reference']} · {created['product']} · "
            f"Anticipo MXN {dep_mxn}.\n"
            f"Escribe 'cobrar {created['reference']}' para preparar el enlace de aprobación."
        )
        self._client.send_text(to_wa_id=msg.from_wa_id, body=reply_body)
        if actor.role == "owner":
            self._save_session_turn(
                shop_id=actor.shop_id,
                session_hash=_person_session_key(actor.person_id),
                user_msg=msg.text,
                assistant_msg=reply_body,
            )

    def _reply_prepare_payment_request(
        self,
        msg: InboundWhatsAppMessage,
        actor: ActorContext,
        ref_raw: str,
        *,
        purpose: RequestPurpose = "deposit",
    ) -> None:
        if actor.role != "owner":
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body="Tu rol no tiene permiso para preparar solicitudes de cobro.",
            )
            return

        ref_target = ref_raw.strip().upper()
        if not ref_target:
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body="Indica la referencia del pedido. Ejemplo: cobrar A17",
            )
            return

        items = self._orders.list_orders(actor=actor, limit=100, offset=0)
        matched = next(
            (item for item in items if str(item["reference"]).strip().upper() == ref_target),
            None,
        )
        if matched is None:
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=f"No encontré el pedido {ref_target} en tu negocio.",
            )
            return

        try:
            req = self._orders.create_payment_request(
                actor=actor,
                order_id=str(matched["order_id"]),
                order_revision=int(matched["revision"]),
                idempotency_key=f"wa_req:{msg.wamid}",
                purpose=purpose,
            )
        except AccountInactiveError:
            onb_url = self._build_owner_web_url(actor, "/onboarding-codi")
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=(
                    "Tu cuenta CoDi aún está en validación ante Banxico (1 a 5 días hábiles), "
                    "pero ya puedes seguir registrando pedidos, entregas y clientes hoy.\n"
                    f"Revisa o completa tu alta segura aquí: {onb_url}"
                ),
            )
            return
        except (ForbiddenError, ValidationError, ConflictError) as exc:
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=f"No se pudo preparar la solicitud: {exc}",
            )
            return

        approve_url = self._build_owner_web_url(actor, f"/approve/{req['request_id']}")
        amount_mxn = cents_to_mxn_decimal(int(req["amount_cents"]))
        kind_label = "saldo" if purpose == "balance" else "anticipo"
        reply_body = (
            f"Solicitud de {kind_label} preparada para {matched['reference']} "
            f"por MXN {amount_mxn}.\n"
            "TAVI nunca autoaprueba cobros desde el chat.\n"
            f"Confirma en tu teléfono para generar el QR o Push CoDi: {approve_url}\n"
            "Después podrás compartir el QR escaneable con tu cliente."
        )
        self._client.send_text(
            to_wa_id=msg.from_wa_id,
            body=reply_body,
            preview_url=False,
        )
        self._save_session_turn(
            shop_id=actor.shop_id,
            session_hash=_person_session_key(actor.person_id),
            user_msg=msg.text,
            assistant_msg=reply_body,
        )

    def _handle_helper_code_redemption(self, wa_id: str, raw_code: str) -> None:
        invalid_body = (
            "Ese código de ayudante no es válido o ya venció (dura 1 hora y es de un solo uso). "
            "Pide a la dueña un código nuevo con /ayudante o desde /panel."
        )
        if not raw_code.startswith("tavi_pilot_") or len(raw_code) != 54:
            self._client.send_text(to_wa_id=wa_id, body=invalid_body)
            return

        code_hash = hashlib.sha256(raw_code.encode("utf-8")).hexdigest()
        wa_hash = hash_wa_id(wa_id)
        grant_id = f"clg_wa_hlp_{uuid.uuid4().hex[:14]}"
        link_id = f"wal_hlp_{uuid.uuid4().hex[:14]}"
        random_token_hash = hashlib.sha256(secrets.token_bytes(32)).hexdigest()

        linked_info: tuple[str, str, str, str] | None = None
        already_linked = False
        with transaction(self._dsn) as conn:
            pending = conn.execute(
                """
                SELECT id, shop_id, person_id FROM web_sessions
                WHERE session_token_hash = %s
                  AND status = 'pending'
                  AND expires_at > clock_timestamp()
                FOR UPDATE
                """,
                (code_hash,),
            ).fetchone()
            if pending is not None:
                shop_id = str(pending["shop_id"])
                person_id = str(pending["person_id"])
                membership = conn.execute(
                    """
                    SELECT m.role, p.display_name, s.name AS shop_name
                    FROM memberships m
                    JOIN persons p ON p.id = m.person_id
                    JOIN shops s ON s.id = m.shop_id
                    WHERE m.shop_id = %s AND m.person_id = %s AND m.status = 'active'
                    FOR UPDATE
                    """,
                    (shop_id, person_id),
                ).fetchone()
                if membership is not None and str(membership["role"]) == "kitchen":
                    conn.execute(
                        """
                        INSERT INTO client_grants (
                            id, shop_id, person_id, client_name, token_hash,
                            scopes, status, expires_at
                        )
                        VALUES (
                            %s, %s, %s, 'whatsapp-helper', %s,
                            ARRAY['orders:read'], 'active', NOW() + INTERVAL '30 days'
                        )
                        """,
                        (grant_id, shop_id, person_id, random_token_hash),
                    )
                    upserted = conn.execute(
                        """
                        INSERT INTO whatsapp_channel_links (
                            id, shop_id, person_id, wa_id_hash, client_grant_id,
                            status, revoked_at
                        )
                        VALUES (%s, %s, %s, %s, %s, 'active', NULL)
                        ON CONFLICT (wa_id_hash) DO UPDATE
                        SET shop_id = EXCLUDED.shop_id,
                            person_id = EXCLUDED.person_id,
                            client_grant_id = EXCLUDED.client_grant_id,
                            status = 'active',
                            revoked_at = NULL
                        WHERE whatsapp_channel_links.status = 'revoked'
                        RETURNING id
                        """,
                        (link_id, shop_id, person_id, wa_hash, grant_id),
                    ).fetchone()
                    if upserted is None:
                        conn.execute(
                            "DELETE FROM client_grants WHERE id = %s",
                            (grant_id,),
                        )
                        already_linked = True
                    else:
                        consumed = conn.execute(
                            """
                            UPDATE web_sessions SET status = 'revoked'
                            WHERE id = %s AND status = 'pending'
                            RETURNING id
                            """,
                            (str(pending["id"]),),
                        ).fetchone()
                        if consumed is not None:
                            conn.execute(
                                """
                                INSERT INTO audit_log (
                                    shop_id, actor_person_id, action,
                                    resource_type, resource_id, details_json
                                )
                                VALUES (
                                    %s, %s, 'helper_whatsapp_linked',
                                    'whatsapp_channel_link', %s, %s
                                )
                                """,
                                (
                                    shop_id,
                                    person_id,
                                    str(upserted["id"]),
                                    Jsonb({"role": "kitchen"}),
                                ),
                            )
                            linked_info = (
                                shop_id,
                                person_id,
                                str(membership["display_name"]),
                                str(membership["shop_name"]),
                            )

        if already_linked:
            self._client.send_text(
                to_wa_id=wa_id,
                body=(
                    "Tu número ya está vinculado a un negocio en TAVI. Para probar un código de "
                    "ayudante sin mezclar cuentas, envíalo desde otro número de WhatsApp o "
                    f"ingrésalo en {self._public_base_url}/login."
                ),
                preview_url=False,
            )
            return

        if linked_info is None:
            self._client.send_text(to_wa_id=wa_id, body=invalid_body)
            return

        shop_id, person_id, display_name, shop_name = linked_info
        self.register_helper_notify_target(shop_id=shop_id, person_id=person_id, wa_id=wa_id)
        self._client.send_text(
            to_wa_id=wa_id,
            body=(
                f"Listo, {display_name}: quedaste vinculado como ayudante de solo lectura en "
                f"*{shop_name}*.\n"
                "Solo verás tus pedidos asignados y recibirás avisos cuando un anticipo quede "
                "confirmado (sin acceso a saldos, banco ni datos de clientes)."
            ),
        )
        helper_actor = ActorContext(
            person_id=person_id,
            shop_id=shop_id,
            role="kitchen",
            client_id=grant_id,
            scopes=frozenset({"orders:read"}),
        )
        self._reply_order_list(wa_id, helper_actor)

    def _reply_onboard_helper(
        self,
        msg: InboundWhatsAppMessage,
        actor: ActorContext,
        args_raw: str,
    ) -> None:
        if actor.role != "owner":
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body="Solo la dueña puede agregar o dar de baja ayudantes.",
            )
            return

        panel_url = self._build_owner_web_url(actor, "/panel")
        if not args_raw:
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=(
                    "Para sumar a un ayudante (solo lectura en Vista Cocina, sin acceso a tu "
                    "banco ni saldos):\n\n"
                    "- Desde aquí escribe: /ayudante Beto (o /ayudante Beto A17 para asignarle "
                    "un folio específico)\n"
                    f"- O gestiónalo desde tu panel web: {panel_url}\n\n"
                    "TAVI genera un código único de 1 hora que tu ayudante puede reenviar a este "
                    "WhatsApp o ingresar en /login."
                ),
                preview_url=False,
            )
            return

        if detect_sensitive_pii(args_raw) is not None:
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body=(
                    "Por seguridad no escribas teléfonos, CLABEs ni datos bancarios para dar de "
                    "alta a un ayudante. Solo escribe su nombre (por ejemplo: /ayudante Beto)."
                ),
            )
            return

        person_id = f"hlp_{uuid.uuid4().hex[:14]}"
        membership_id = f"mem_{uuid.uuid4().hex[:16]}"
        access_code = f"tavi_pilot_{secrets.token_urlsafe(32)}"
        session_id = f"web_{uuid.uuid4().hex[:16]}"
        csrf_token = secrets.token_urlsafe(24)
        code_hash = hashlib.sha256(access_code.encode("utf-8")).hexdigest()

        clean_name = ""
        assigned_ref: str | None = None
        validation_error: str | None = None
        denied = False

        with transaction(self._dsn) as conn:
            owner_mem = conn.execute(
                """
                SELECT role, status FROM memberships
                WHERE shop_id = %s AND person_id = %s
                FOR UPDATE
                """,
                (actor.shop_id, actor.person_id),
            ).fetchone()
            if (
                owner_mem is None
                or str(owner_mem["role"]) != "owner"
                or str(owner_mem["status"]) != "active"
            ):
                denied = True
            else:
                shop_orders = conn.execute(
                    """
                    SELECT id, reference FROM orders
                    WHERE shop_id = %s
                    ORDER BY ready_to_prepare ASC, created_at ASC
                    """,
                    (actor.shop_id,),
                ).fetchall()
                orders_by_ref = {
                    str(r["reference"]).strip().upper(): (str(r["id"]), str(r["reference"]))
                    for r in shop_orders
                }
                tokens = args_raw.split()
                assigned_order_id: str | None = None
                if len(tokens) >= 2 and tokens[-1].upper() in orders_by_ref:
                    assigned_order_id, assigned_ref = orders_by_ref[tokens[-1].upper()]
                    clean_name = " ".join(tokens[:-1]).strip()
                else:
                    clean_name = args_raw.strip()
                    if shop_orders:
                        assigned_order_id = str(shop_orders[0]["id"])
                        assigned_ref = str(shop_orders[0]["reference"])

                if len(clean_name) < 2 or len(clean_name) > 80:
                    validation_error = (
                        "El nombre del ayudante debe tener entre 2 y 80 caracteres. "
                        "Ejemplo: /ayudante Beto"
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO persons (id, external_issuer, external_sub, display_name)
                        VALUES (%s, 'https://tavi.local/helpers', %s, %s)
                        """,
                        (person_id, f"helper-{person_id}", clean_name),
                    )
                    conn.execute(
                        """
                        INSERT INTO memberships (id, shop_id, person_id, role, status)
                        VALUES (%s, %s, %s, 'kitchen', 'active')
                        """,
                        (membership_id, actor.shop_id, person_id),
                    )
                    if assigned_order_id is not None:
                        conn.execute(
                            """
                            INSERT INTO order_assignments (shop_id, order_id, person_id)
                            VALUES (%s, %s, %s)
                            ON CONFLICT DO NOTHING
                            """,
                            (actor.shop_id, assigned_order_id, person_id),
                        )
                    conn.execute(
                        """
                        INSERT INTO web_sessions (
                            id, person_id, shop_id, session_token_hash,
                            csrf_token, status, expires_at
                        )
                        VALUES (%s, %s, %s, %s, %s, 'pending', NOW() + INTERVAL '1 hour')
                        """,
                        (session_id, person_id, actor.shop_id, code_hash, csrf_token),
                    )
                    conn.execute(
                        """
                        INSERT INTO audit_log (
                            shop_id, actor_person_id, action,
                            resource_type, resource_id, details_json
                        )
                        VALUES (%s, %s, 'helper_onboarded', 'person', %s, %s)
                        """,
                        (
                            actor.shop_id,
                            actor.person_id,
                            person_id,
                            Jsonb(
                                {
                                    "role": "kitchen",
                                    "assigned_reference": assigned_ref,
                                    "channel": "whatsapp",
                                }
                            ),
                        ),
                    )

        if denied:
            self._client.send_text(
                to_wa_id=msg.from_wa_id,
                body="Solo la dueña puede agregar o dar de baja ayudantes.",
            )
            return
        if validation_error is not None:
            self._client.send_text(to_wa_id=msg.from_wa_id, body=validation_error)
            return

        assigned_part = f" (folio {assigned_ref})" if assigned_ref else ""
        owner_bubble = (
            f"Listo: registré a *{clean_name}* como ayudante de solo lectura{assigned_part}.\n"
            "No verá tu banco, saldos ni datos de clientes; puedes darlo de baja cuando quieras "
            f"en {panel_url}.\n\n"
            f"Reenvía *solo el siguiente mensaje* a {clean_name} "
            "(código válido por 1 hora, de un solo uso):"
        )
        forwardable_bubble = (
            f"Te invitaron como ayudante en TAVI (solo pedidos asignados{assigned_part}).\n"
            "Envía este código a este mismo WhatsApp de TAVI o ingrésalo en "
            f"{self._public_base_url}/login:\n\n"
            f"{access_code}"
        )
        self._client.send_text(to_wa_id=msg.from_wa_id, body=owner_bubble, preview_url=False)
        self._client.send_text(
            to_wa_id=msg.from_wa_id,
            body=forwardable_bubble,
            preview_url=False,
        )
        self._save_session_turn(
            shop_id=actor.shop_id,
            session_hash=_person_session_key(actor.person_id),
            user_msg=msg.text,
            assistant_msg=(
                f"Registré a {clean_name} como ayudante de solo lectura{assigned_part} y emití "
                "un código único de 1 hora (no guardado en historial)."
            ),
        )
