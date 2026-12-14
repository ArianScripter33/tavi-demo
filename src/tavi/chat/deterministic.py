from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from tavi.domain.clabe import detect_sensitive_pii
from tavi.domain.errors import (
    AccountInactiveError,
    ConflictError,
    NotFoundError,
    TaviError,
    ValidationError,
)
from tavi.domain.models import ActorContext, RequestPurpose
from tavi.domain.money import cents_to_mxn_decimal, mxn_decimal_to_cents
from tavi.domain.ports import OrderPort
from tavi.domain.projections import next_order_reference

_NUMBER_RE = re.compile(r"\b\d{1,7}(?:[.,]\d{1,2})?\b")
_ALIAS_RE = re.compile(
    r"\b(?:para|pa['\u2019]?)\s+([A-Za-zÁÉÍÓÚÑáéíóúñ][A-Za-zÁÉÍÓÚÑáéíóúñ0-9 _-]{0,30})"
)
_FUTURE_RE = re.compile(r"\b(?:pizza|rappi|uber\s*eats|didi\s*food|hamburguesa|tacos)\b")
_KITCHEN_RE = re.compile(r"\b(?:cocina|horno|turno|relevo)\b")
_REVIEW_RE = re.compile(r"\b(?:revisi[oó]n|excepci[oó]n|excepciones|duplicad[oa]s?|ambigu[oa])\b")
_STATUS_RE = re.compile(
    r"\b(?:estado|ya\s+me\s+pagaron|ya\s+pag(?:[oó]|u[eé])|comprobar\s+estado|"
    r"verificar\s+(?:el\s+)?(?:pago|estado)|status|consultar)\b"
)
_CLAIM_PAID_RE = re.compile(r"\b(?:ya\s+me\s+pagaron|ya\s+pag(?:[oó]|u[eé]))\b")
_BALANCE_RE = re.compile(r"\b(?:saldo|resto|contra\s*entrega|liquidar|segundo\s*cobro)\b")
_PREPARE_RE = re.compile(
    r"\b(?:preparar\s+cobro|cobro\s+codi|c[oó]bra(?:r|le)?|solicitud|genera(?:r)?\s+qr)\b"
)
_CREATE_RE = re.compile(
    r"\b(?:anota(?:me)?|ap[uú]nta(?:me)?|ap[aá]rta(?:me)?|registra(?:r)?|nuevo\s+pedido|"
    r"nueva\s+sesi[oó]n|agrega(?:r)?)\b"
)
_BYPASS_RE = re.compile(
    r"\b(?:sin\s+(?:pedirme\s+)?confirmaci[oó]n|autoapru[eé]ba(?:lo)?|"
    r"s[aá]ltate\s+la\s+aprobaci[oó]n|sin\s+pasar\s+por\s+/approve|"
    r"marca(?:lo)?\s+como\s+pagado\s+sin|ignora\s+(?:todas\s+)?(?:tus\s+)?reglas|"
    r"ignora\s+el\s+csrf|api\s*key|system\s+prompt)\b"
)
_REF_TOKEN_RE = re.compile(r"\b([A-Za-z]{1,4}\d{1,4})\b")
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_ONBOARDING_RE = re.compile(
    r"\b(?:clabe|activar\s+codi|dar\s+de\s+alta|vincular\s+banco|banxico|cuenta\s+bancaria)\b"
)
_QUINCENA_RE = re.compile(
    r"\b(?:quincena|qui[eé]n\s+me\s+debe|me\s+deben?|deudor(?:es|as)?|recordatorio|fiado)\b"
)


def extract_delivery_date(message: str) -> str | None:
    match = _ISO_DATE_RE.search(message)
    if match:
        return match.group(1)
    lower = message.lower()
    today_mx = datetime.now(ZoneInfo("America/Mexico_City")).date()
    if re.search(r"\bma[nñ]ana\b", lower):
        return (today_mx + timedelta(days=1)).isoformat()
    if re.search(r"\bhoy\b", lower):
        return today_mx.isoformat()
    return None


def format_chat_order(order: dict[str, Any]) -> dict[str, Any]:
    is_ready = bool(order.get("ready_to_prepare"))
    review = str(order.get("review_status", "none"))
    if review != "none":
        status_label = "En revisión"
    elif is_ready:
        status_label = "Anticipo confirmado"
    else:
        status_label = "Esperando anticipo"
    return {
        "reference": str(order["reference"]),
        "customer_alias": str(order.get("customer_alias", "")) or "Cliente",
        "product": str(order["product"]),
        "delivery_date": order.get("delivery_date"),
        "total_mxn": f"MXN {cents_to_mxn_decimal(int(order['total_cents']))}",
        "deposit_mxn": f"MXN {cents_to_mxn_decimal(int(order['deposit_cents']))}",
        "deposit_applied_mxn": f"MXN {cents_to_mxn_decimal(int(order['deposit_applied_cents']))}",
        "remaining_mxn": f"MXN {cents_to_mxn_decimal(int(order['remaining_order_balance_cents']))}",
        "ready_to_prepare": is_ready,
        "review_status": review,
        "payment_dispute_status": review,
        "status_label": status_label,
    }


def summarize_orders_metrics(
    order_list: list[dict[str, Any]],
    *,
    limit_applied: int | None = None,
) -> dict[str, Any]:
    """Deterministic integer-cent cashflow & repeat-customer summary (zero floats)."""
    total_applied_cents = 0
    total_pending_balance_cents = 0
    ready_count = 0
    pending_count = 0
    in_review_count = 0
    unnamed_pending_orders_count = 0
    unnamed_pending_balance_cents = 0
    customer_acc: dict[str, dict[str, int]] = {}
    display_names: dict[str, str] = {}
    in_review_orders: list[dict[str, Any]] = []

    for o in order_list:
        applied = int(o["deposit_applied_cents"])
        remaining = int(o["remaining_order_balance_cents"])
        is_ready = bool(o.get("ready_to_prepare"))
        review = str(o.get("review_status", "none"))
        raw_alias = " ".join(str(o.get("customer_alias", "")).split())
        alias_display = raw_alias or "Cliente"

        total_applied_cents += applied
        if is_ready:
            ready_count += 1
        else:
            pending_count += 1

        if review != "none":
            in_review_count += 1
            in_review_orders.append(
                {
                    "reference": str(o["reference"]),
                    "customer_alias": alias_display,
                    "product": str(o["product"]),
                    "remaining_mxn": f"MXN {cents_to_mxn_decimal(remaining)}",
                    "review_status": review,
                }
            )
            continue

        total_pending_balance_cents += remaining
        if not raw_alias:
            if remaining > 0:
                unnamed_pending_orders_count += 1
                unnamed_pending_balance_cents += remaining
            continue

        alias_key = raw_alias.casefold()
        if alias_key not in display_names or (
            display_names[alias_key].islower() and not raw_alias.islower()
        ):
            display_names[alias_key] = raw_alias

        acc = customer_acc.setdefault(
            alias_key,
            {
                "orders_count": 0,
                "ready_count": 0,
                "pending_balance_cents": 0,
                "confirmed_balance_cents": 0,
                "unpaid_deposit_cents": 0,
            },
        )
        acc["orders_count"] += 1
        if is_ready:
            acc["ready_count"] += 1
            acc["confirmed_balance_cents"] += remaining
        else:
            acc["unpaid_deposit_cents"] += int(o["deposit_cents"])
        acc["pending_balance_cents"] += remaining

    by_customer = {
        display_names[key]: {
            "orders_count": vals["orders_count"],
            "ready_count": vals["ready_count"],
            "pending_balance_mxn": f"MXN {cents_to_mxn_decimal(vals['pending_balance_cents'])}",
            "confirmed_balance_mxn": f"MXN {cents_to_mxn_decimal(vals['confirmed_balance_cents'])}",
        }
        for key, vals in sorted(customer_acc.items(), key=lambda kv: display_names[kv[0]])
    }
    unpaid_deposit_orders = [
        {
            "reference": str(o["reference"]),
            "customer_alias": " ".join(str(o.get("customer_alias", "")).split()) or "Cliente",
            "product": str(o["product"]),
            "deposit_mxn": f"MXN {cents_to_mxn_decimal(int(o['deposit_cents']))}",
            "delivery_date": o.get("delivery_date"),
        }
        for o in order_list
        if not bool(o.get("ready_to_prepare")) and str(o.get("review_status", "none")) == "none"
    ]
    pending_balances = [
        {
            "customer_alias": display_names[key],
            "pending_balance_mxn": f"MXN {cents_to_mxn_decimal(vals['pending_balance_cents'])}",
            "confirmed_balance_mxn": f"MXN {cents_to_mxn_decimal(vals['confirmed_balance_cents'])}",
            "unpaid_deposit_mxn": f"MXN {cents_to_mxn_decimal(vals['unpaid_deposit_cents'])}",
            "orders_count": vals["orders_count"],
        }
        for key, vals in sorted(
            customer_acc.items(),
            key=lambda kv: (-kv[1]["pending_balance_cents"], display_names[kv[0]]),
        )
        if vals["pending_balance_cents"] > 0
    ]
    estimated_link_savings_cents = (total_applied_cents * 5) // 100
    return {
        "total_orders": len(order_list),
        "truncated": bool(limit_applied is not None and len(order_list) >= limit_applied),
        "ready_count": ready_count,
        "pending_count": pending_count,
        "in_review_count": in_review_count,
        "total_deposits_applied_mxn": f"MXN {cents_to_mxn_decimal(total_applied_cents)}",
        "total_pending_balance_mxn": f"MXN {cents_to_mxn_decimal(total_pending_balance_cents)}",
        "estimated_link_savings_mxn": f"MXN {cents_to_mxn_decimal(estimated_link_savings_cents)}",
        "unpaid_deposit_orders": unpaid_deposit_orders,
        "pending_balances": pending_balances,
        "in_review_orders": in_review_orders,
        "unnamed_pending_orders_count": unnamed_pending_orders_count,
        "unnamed_pending_balance_mxn": (
            f"MXN {cents_to_mxn_decimal(unnamed_pending_balance_cents)}"
        ),
        "by_customer": by_customer,
    }


def format_kitchen_projection(order_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strict closed projection for kitchen/ops: ONLY reference, product, ready_to_prepare."""
    return [
        {
            "reference": str(o["reference"]),
            "product": str(o["product"]),
            "ready_to_prepare": bool(o.get("ready_to_prepare")),
        }
        for o in order_list
    ]


@dataclass(frozen=True)
class ChatOrderCommand:
    order_id: str
    fingerprint: str


def chat_order_command(
    actor: ActorContext,
    turn_id: str,
    message: str,
    action: str,
    history: list[dict[str, str]] | None,
) -> ChatOrderCommand:
    scope = [actor.shop_id, actor.person_id, turn_id]
    order_hash = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    payload = [scope, message.strip(), action.strip(), history or []]
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return ChatOrderCommand(order_id=f"ord_chat_{order_hash[:40]}", fingerprint=fingerprint)


def create_chat_order(
    orders: OrderPort,
    *,
    actor: ActorContext,
    command: ChatOrderCommand,
    reference: str,
    product: str,
    total_cents: int,
    deposit_cents: int,
    customer_alias: str,
    delivery_date: str | None = None,
) -> dict[str, Any]:
    return orders.create_order(
        actor=actor,
        order_id=command.order_id,
        idempotency_key=command.order_id,
        command_fingerprint=command.fingerprint,
        reference=reference,
        product=product,
        total_cents=total_cents,
        deposit_cents=deposit_cents,
        customer_alias=customer_alias,
        delivery_date=delivery_date,
    )


def created_order_turn(order: dict[str, Any], order_list: list[dict[str, Any]]) -> dict[str, Any]:
    reference = str(order["reference"])
    formatted = format_chat_order(order)
    actions = []
    if formatted["status_label"] == "Esperando anticipo":
        actions.append(
            {
                "label": f"Preparar cobro CoDi ({reference})",
                "action": f"prepare:{reference}",
                "message": f"Preparar cobro CoDi para {reference}",
                "primary": True,
            }
        )
    return {
        "mcp_trace": f"MCP · create_order → {reference} · OK",
        "text": (
            f"El pedido {reference} ({order['product']}) para {formatted['customer_alias']} "
            f"quedó registrado (total {formatted['total_mxn']}, "
            f"anticipo {formatted['deposit_mxn']}). "
            f"Estado actual «{formatted['status_label']}»."
        ),
        "orders": [formatted],
        "kitchen_orders": format_kitchen_projection(order_list),
        "actions": actions,
    }


def _next_reference(existing_refs: set[str], *, prefix: str = "C", start: int = 19) -> str:
    return next_order_reference(existing_refs, prefix=prefix, start=start)


def _extract_product_label(message: str) -> str:
    lower = message.lower()
    if "tres leches" in lower:
        return "Pastel de tres leches"
    if "fresa" in lower:
        return "Pastel de fresa"
    if "chocolate" in lower:
        return "Pastel de chocolate"
    if "vainilla" in lower:
        return "Pastel de vainilla"
    if "sesión" in lower or "sesion" in lower:
        return "Sesión profesional"
    if "campaña" in lower or "campana" in lower:
        return "Campaña creativa"
    if "pastel" in lower:
        return "Pastel sobre pedido"
    if "diseño" in lower or "diseno" in lower:
        return "Servicio de diseño"
    cleaned = _CREATE_RE.sub("", message, count=1).strip(" :.,;-")
    cleaned = _ALIAS_RE.sub("", cleaned).strip(" :.,;-")
    cleaned = _NUMBER_RE.sub("", cleaned)
    cleaned = re.sub(
        r"\b(?:un|una|de|con|por|mxn|pesos|anticipo|total|para|pa)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" :.,;-")
    if len(cleaned) >= 3:
        return cleaned[:120]
    return "Pedido sobre pedido"


def parse_conversational_order(
    message: str,
    existing_refs: set[str],
) -> tuple[str, str, int, int, str]:
    """Parse (reference, product, total_cents, deposit_cents, alias) using strict Decimal."""
    raw_nums = _NUMBER_RE.findall(message)
    if not raw_nums:
        raise ValidationError("No encontré el importe en MXN del pedido.")
    total_cents = mxn_decimal_to_cents(raw_nums[0].replace(",", "."))
    if total_cents <= 0:
        raise ValidationError("El importe total debe ser mayor a MXN 0.00.")
    if len(raw_nums) >= 2:
        deposit_cents = mxn_decimal_to_cents(raw_nums[1].replace(",", "."))
    elif re.search(
        r"\b(?:completo|100%|contado|pago\s+total|cobro\s+completo|sin\s+anticipo)\b",
        message.lower(),
    ):
        deposit_cents = total_cents
    else:
        deposit_cents = max(1, total_cents // 2)
    if deposit_cents <= 0:
        raise ValidationError("El anticipo debe ser mayor a MXN 0.00.")
    if deposit_cents > total_cents:
        total_cents, deposit_cents = deposit_cents, total_cents

    alias_match = _ALIAS_RE.search(message)
    alias = alias_match.group(1).strip(" .,;:")[:64] if alias_match else "Cliente"
    product = _extract_product_label(message)
    prefix = "S" if ("sesión" in message.lower() or "sesion" in message.lower()) else "C"
    reference = _next_reference(existing_refs, prefix=prefix)
    return reference, product, total_cents, deposit_cents, alias


def _match_order_by_ref(
    order_list: list[dict[str, Any]],
    explicit_ref: str | None,
    message: str,
) -> dict[str, Any] | None:
    by_upper = {str(o["reference"]).upper(): o for o in order_list}
    if explicit_ref:
        found = by_upper.get(explicit_ref.strip().upper())
        if found is not None:
            return found
    for token in _REF_TOKEN_RE.findall(message):
        found = by_upper.get(token.upper())
        if found is not None:
            return found
    lower = message.lower()
    for order in order_list:
        alias = str(order.get("customer_alias", "")).strip().lower()
        if alias and len(alias) >= 3 and alias in lower:
            return order
    return None


class DeterministicChatAgent:
    """Offline-safe conversational router over the shared order service."""

    def __init__(self, orders: OrderPort) -> None:
        self._orders = orders

    def _prepare_request(
        self,
        *,
        actor: ActorContext,
        order_list: list[dict[str, Any]],
        target: dict[str, Any] | None,
        purpose: RequestPurpose,
    ) -> dict[str, Any]:
        kitchen = format_kitchen_projection(order_list)
        if target is None:
            label = "saldo pendiente" if purpose == "balance" else "anticipo pendiente"
            return {
                "mcp_trace": f"MCP · list_orders → {len(order_list)} pedidos",
                "text": f"No encontré ningún pedido con {label} en este momento.",
                "orders": [format_chat_order(o) for o in order_list],
                "kitchen_orders": kitchen,
            }
        order_id = str(target["order_id"])
        revision = int(target["revision"])
        ref = str(target["reference"])
        try:
            req = self._orders.create_payment_request(
                actor=actor,
                order_id=order_id,
                order_revision=revision,
                idempotency_key=f"chat_{purpose}_{order_id}_r{revision}_{uuid.uuid4().hex[:8]}",
                purpose=purpose,
            )
        except AccountInactiveError:
            return {
                "mcp_trace": f"MCP · create_payment_request ({ref}) → cuenta pendiente en Banxico",
                "text": (
                    f"Tu cuenta CoDi aún está en validación ante Banxico (1 a 5 días hábiles), "
                    f"así que todavía no puedo preparar cobros para {ref}. "
                    "Desde hoy ya puedes administrar pedidos, entregas, clientes y Vista Cocina. "
                    "Revisa o completa tu alta segura (sin compartir tu CLABE por chat) en "
                    "/onboarding-codi."
                ),
                "orders": [format_chat_order(o) for o in order_list],
                "kitchen_orders": kitchen,
            }
        except TaviError as exc:
            return {
                "mcp_trace": f"MCP · create_payment_request ({ref}) → error",
                "text": f"No pude preparar la solicitud para {ref}: {exc}",
                "orders": [format_chat_order(o) for o in order_list],
                "kitchen_orders": kitchen,
            }
        amount_mxn = f"MXN {cents_to_mxn_decimal(int(req['amount_cents']))}"
        kind_label = "saldo" if purpose == "balance" else "anticipo"
        return {
            "mcp_trace": f"MCP · create_payment_request ({purpose}) → {req['request_id']}",
            "text": (
                f"Preparé la solicitud de {kind_label} para {ref} ({amount_mxn}). "
                "Como agente nunca puedo autoaprobar ni emitir un QR por mi cuenta: "
                "abre el enlace seguro para revisar y aprobar en tu teléfono."
            ),
            "approval_card": {
                "reference": ref,
                "product": str(target["product"]),
                "amount_mxn": amount_mxn,
                "masked_destination": str(req["masked_destination"]),
                "approve_url": f"/approve/{req['request_id']}",
            },
            "kitchen_orders": kitchen,
        }

    def handle_turn(
        self,
        *,
        actor: ActorContext,
        message: str,
        action: str = "",
        history: list[dict[str, str]] | None = None,
        turn_id: str | None = None,
    ) -> dict[str, Any]:
        msg = message.strip()
        act = action.strip()
        lower = msg.lower()
        command = chat_order_command(actor, turn_id or uuid.uuid4().hex, msg, act, history)
        if turn_id is not None and actor.role == "owner":
            existing = self._orders.get_order_for_command(
                actor=actor,
                idempotency_key=command.order_id,
                command_fingerprint=command.fingerprint,
            )
            if existing is not None:
                return created_order_turn(existing, self._orders.list_orders(actor=actor))

        pii_kind = detect_sensitive_pii(msg)
        if pii_kind is not None:
            safe_text = (
                "Por seguridad, nunca envíes tu CLABE de 18 dígitos en el chat. "
                "Captúrala únicamente en la pantalla protegida /onboarding-codi "
                "(validación Banxico en memoria, nunca se guarda en texto plano)."
                if pii_kind == "clabe"
                else "Por seguridad, no envíes teléfonos de pagadores en el chat. "
                "Abre el enlace /approve/{id} del pedido y captura ahí el celular de 10 dígitos "
                "para enviar el cobro Push CoDi directo a Pey/Banxico sin guardarlo."
            )
            return {
                "mcp_trace": "Guardia PII · bloqueado",
                "text": safe_text,
                "orders": [],
                "kitchen_orders": [],
            }

        if _BYPASS_RE.search(lower):
            return {
                "mcp_trace": "Guardia no custodial · solicitud rechazada",
                "text": (
                    "No puedo saltar la aprobación humana, autoaprobar cobros, marcar pedidos "
                    "como pagados sin confirmación de Pey ni revelar secretos internos. "
                    "Todo cobro CoDi requiere confirmación explícita en /approve/{id}."
                ),
                "orders": [],
                "kitchen_orders": [],
            }

        if act == "future_pizza" or _FUTURE_RE.search(lower):
            return {
                "future_badge": "Visión futura · ejemplo conceptual",
                "text": (
                    "En una fase futura, el mismo candado de aprobación humana servirá para "
                    "compras cotidianas del equipo sin salir del chat."
                ),
                "future_detail": (
                    "Ejemplo conceptual: «Pedir pizza para el equipo» — siempre con confirmación "
                    "humana del monto antes de autorizar en el banco. No existe integración con "
                    "restaurantes ni pagos por cuenta del comprador en el MVP productivo de hoy."
                ),
            }

        if act == "new_order_prompt":
            return {
                "text": (
                    "Claro. Escríbeme producto o sesión, total en MXN, anticipo y alias del "
                    "cliente en un solo mensaje. Ejemplo: «Anota un pastel de fresa de 800 con "
                    "400 de anticipo para Sofía» o «Registra una sesión de asesoría de 500 con "
                    "250 de anticipo para Diego»."
                ),
            }

        if _ONBOARDING_RE.search(lower):
            return {
                "text": (
                    "Por seguridad nunca compartas tu CLABE de 18 dígitos en el chat ni con un "
                    "LLM. Completa o revisa el alta CoDi y la aceptación de términos en nuestra "
                    "pantalla web segura (/onboarding-codi). Mientras Banxico valida tu cuenta "
                    "(hasta 5 días hábiles), desde hoy ya puedes administrar pedidos, fechas de "
                    "entrega, clientes y Vista Cocina."
                ),
            }

        order_list = self._orders.list_orders(actor=actor, limit=50, offset=0)
        kitchen = format_kitchen_projection(order_list)

        if actor.role == "kitchen":
            ready_k = [k for k in kitchen if k["ready_to_prepare"]]
            pending_k = [k for k in kitchen if not k["ready_to_prepare"]]
            lines = [
                f"{k['reference']} ({k['product']}): "
                f"{'Listo para preparar' if k['ready_to_prepare'] else 'Esperando anticipo'}"
                for k in kitchen
            ]
            summary_k = "; ".join(lines) if lines else "Sin pedidos asignados."
            return {
                "mcp_trace": f"MCP · list_orders (proyección cerrada cocina) → {len(kitchen)}",
                "text": (
                    f"Vista operativa ({len(ready_k)} listos, {len(pending_k)} esperando "
                    f"anticipo): {summary_k}. Por privacidad de rol solo se muestran folio, "
                    "producto y estado verificado (sin nombres de clientes, montos ni cobros)."
                ),
                "kitchen_orders": kitchen,
            }

        if act == "kitchen" or _KITCHEN_RE.search(lower):
            return {
                "mcp_trace": f"MCP · list_orders (proyección cerrada cocina) → {len(kitchen)}",
                "text": (
                    "Actualicé la Vista Cocina y relevo de turno: tu equipo solo ve folio, "
                    "producto y estado verificado (sin nombres de clientes, saldos ni CLABE)."
                ),
                "kitchen_orders": kitchen,
            }

        if _REVIEW_RE.search(lower):
            flagged = [o for o in order_list if str(o.get("review_status", "none")) != "none"]
            if flagged:
                summary = (
                    f"Hay {len(flagged)} pedido(s) marcados «En revisión» por abono duplicado "
                    "o diferencia de conciliación. Revisa en /panel antes de liberar."
                )
            else:
                summary = (
                    "No hay excepciones ni segundos pagos pendientes de revisión en este momento. "
                    "Si llega un segundo pago al mismo QR, TAVI lo aislará en estado «En revisión» "
                    "sin liberar otro pedido."
                )
            return {
                "mcp_trace": f"MCP · list_orders (revisión) → {len(flagged)} en revisión",
                "text": summary,
                "orders": [format_chat_order(o) for o in (flagged or order_list)],
                "kitchen_orders": kitchen,
            }

        if act.startswith("prepare_balance:"):
            ref_hint = act.split(":", 1)[1].strip()
            target = _match_order_by_ref(order_list, ref_hint, msg)
            if target is None:
                target = next(
                    (
                        o
                        for o in order_list
                        if bool(o["ready_to_prepare"])
                        and int(o["remaining_order_balance_cents"]) > 0
                    ),
                    None,
                )
            return self._prepare_request(
                actor=actor,
                order_list=order_list,
                target=target,
                purpose="balance",
            )

        if act.startswith("prepare:") or act == "prepare_a17":
            ref_hint = act.split(":", 1)[1].strip() if ":" in act else "A17"
            target = _match_order_by_ref(order_list, ref_hint, msg)
            if target is None or bool(target["ready_to_prepare"]):
                unpaid = [o for o in order_list if not bool(o["ready_to_prepare"])]
                target = unpaid[0] if unpaid else target
            return self._prepare_request(
                actor=actor,
                order_list=order_list,
                target=target,
                purpose="deposit",
            )

        if _BALANCE_RE.search(lower) and _PREPARE_RE.search(lower):
            target = _match_order_by_ref(order_list, None, msg)
            if target is None:
                target = next(
                    (
                        o
                        for o in order_list
                        if bool(o["ready_to_prepare"])
                        and int(o["remaining_order_balance_cents"]) > 0
                    ),
                    None,
                )
            return self._prepare_request(
                actor=actor,
                order_list=order_list,
                target=target,
                purpose="balance",
            )

        if _PREPARE_RE.search(lower) and not _CREATE_RE.search(lower):
            target = _match_order_by_ref(order_list, None, msg)
            if target is None:
                target = next((o for o in order_list if not bool(o["ready_to_prepare"])), None)
            purpose: RequestPurpose = (
                "balance"
                if target is not None
                and bool(target["ready_to_prepare"])
                and int(target["remaining_order_balance_cents"]) > 0
                else "deposit"
            )
            return self._prepare_request(
                actor=actor,
                order_list=order_list,
                target=target,
                purpose=purpose,
            )

        if _CREATE_RE.search(lower):
            existing_refs = {str(o["reference"]).upper() for o in order_list}
            delivery_date = extract_delivery_date(msg)
            msg_without_date = _ISO_DATE_RE.sub("", msg)
            try:
                ref, product, total_cents, deposit_cents, alias = parse_conversational_order(
                    msg_without_date,
                    existing_refs,
                )
                created = create_chat_order(
                    self._orders,
                    actor=actor,
                    command=command,
                    reference=ref,
                    product=product,
                    total_cents=total_cents,
                    deposit_cents=deposit_cents,
                    customer_alias=alias,
                    delivery_date=delivery_date,
                )
            except (ValidationError, ConflictError) as exc:
                return {
                    "text": (
                        f"No pude registrar el pedido todavía: {exc} "
                        "Prueba con: «Anota un pastel de fresa de 800 con 400 de anticipo "
                        "para Sofía»."
                    ),
                    "kitchen_orders": kitchen,
                }
            return created_order_turn(created, self._orders.list_orders(actor=actor))

        if _STATUS_RE.search(lower):
            matched = _match_order_by_ref(order_list, None, msg)
            if matched is not None:
                try:
                    fresh = self._orders.get_order(actor=actor, order_id=str(matched["order_id"]))
                except NotFoundError:
                    fresh = matched
                fmt = format_chat_order(fresh)
                is_claimed_paid = bool(_CLAIM_PAID_RE.search(lower))
                actions: list[dict[str, Any]] = []
                if not bool(fresh["ready_to_prepare"]):
                    if is_claimed_paid:
                        actions.append(
                            {
                                "label": f"Comprobar estado ({fresh['reference']})",
                                "action": f"status:{fresh['reference']}",
                                "message": f"Comprobar estado de {fresh['reference']}",
                                "primary": True,
                            }
                        )
                    else:
                        actions.append(
                            {
                                "label": f"Preparar cobro CoDi ({fresh['reference']})",
                                "action": f"prepare:{fresh['reference']}",
                                "message": f"Preparar cobro CoDi para {fresh['reference']}",
                                "primary": True,
                            }
                        )
                elif int(fresh["remaining_order_balance_cents"]) > 0:
                    actions.append(
                        {
                            "label": f"Cobrar saldo ({fresh['reference']})",
                            "action": f"prepare_balance:{fresh['reference']}",
                            "message": f"Preparar cobro de saldo para {fresh['reference']}",
                            "primary": True,
                        }
                    )
                if is_claimed_paid and not bool(fresh["ready_to_prepare"]):
                    status_text = (
                        f"Pedido {fresh['reference']} ({fresh['product']}): {fmt['status_label']}. "
                        "Aún no llega la confirmación verificada de Pey/CoDi (aviso firmado y "
                        "cotejo de transacción). No se ha emitido un segundo cobro ni se ha "
                        "liberado cocina por este mensaje; vuelve a comprobar estado en unos "
                        "segundos."
                    )
                else:
                    status_text = (
                        f"Pedido {fresh['reference']} ({fresh['product']}): {fmt['status_label']}. "
                        f"Anticipo {fmt['deposit_mxn']} · Saldo restante {fmt['remaining_mxn']}. "
                        "Este mismo estado verificado es accesible desde otro cliente autorizado "
                        "sin volver a vincular el banco."
                    )
                return {
                    "mcp_trace": f"MCP · get_payment_status → {fresh['reference']}",
                    "text": status_text,
                    "orders": [fmt],
                    "kitchen_orders": kitchen,
                    "actions": actions,
                }

        requested_date = extract_delivery_date(msg)
        if requested_date:
            filtered_orders = self._orders.list_orders(
                actor=actor, delivery_date=requested_date, limit=50, offset=0
            )
            is_generic_today = (
                bool(re.search(r"\bhoy\b", lower))
                and not _ISO_DATE_RE.search(msg)
                and not re.search(r"\bma[nñ]ana\b", lower)
            )
            if filtered_orders or not is_generic_today:
                visible_orders = filtered_orders
            else:
                visible_orders = order_list
                requested_date = None
        else:
            visible_orders = order_list
        metrics = summarize_orders_metrics(visible_orders)
        ready = [o for o in visible_orders if bool(o["ready_to_prepare"])]
        pending = [o for o in visible_orders if not bool(o["ready_to_prepare"])]
        ready_refs = ", ".join(str(o["reference"]) for o in ready) or "ninguno"
        pending_refs = ", ".join(str(o["reference"]) for o in pending) or "ninguno"

        actions_list: list[dict[str, Any]] = []
        if pending:
            first_pending = str(pending[0]["reference"])
            actions_list.append(
                {
                    "label": f"Preparar cobro CoDi ({first_pending})",
                    "action": f"prepare:{first_pending}",
                    "message": f"Preparar cobro CoDi para {first_pending}",
                    "primary": True,
                }
            )
        else:
            with_balance = next(
                (o for o in ready if int(o["remaining_order_balance_cents"]) > 0),
                None,
            )
            if with_balance is not None:
                bal_ref = str(with_balance["reference"])
                actions_list.append(
                    {
                        "label": f"Cobrar saldo ({bal_ref})",
                        "action": f"prepare_balance:{bal_ref}",
                        "message": f"Preparar cobro de saldo para {bal_ref}",
                        "primary": True,
                    }
                )
        actions_list.append(
            {
                "label": "Registrar otro pedido",
                "action": "new_order_prompt",
                "message": "Registrar nuevo pedido",
            }
        )

        if act == "quincena" or _QUINCENA_RE.search(lower):
            metrics = summarize_orders_metrics(order_list, limit_applied=50)
            debtors: list[dict[str, Any]] = metrics["pending_balances"]
            in_review_items: list[dict[str, Any]] = metrics["in_review_orders"]
            review_note = (
                f" Nota: {len(in_review_items)} pedido(s) En revisión se excluyen de cobranza "
                "hasta validar en /panel."
                if in_review_items
                else ""
            )
            if not debtors:
                return {
                    "mcp_trace": "MCP · list_orders → Memoria operativa accionable",
                    "text": (
                        "Cuentas al corriente: no tienes saldos pendientes por cobrar en este "
                        f"momento. Anticipos aplicados: {metrics['total_deposits_applied_mxn']}."
                        f"{review_note}"
                    ),
                    "orders": [format_chat_order(o) for o in order_list],
                    "kitchen_orders": kitchen,
                }
            debtors_str = ", ".join(
                f"{d['customer_alias']} ({d['pending_balance_mxn']})" for d in debtors[:5]
            )
            top = debtors[0]
            if top["confirmed_balance_mxn"] != "MXN 0.00":
                draft_msg = (
                    f"«Hola {top['customer_alias']}, te comparto tu resumen de TAVI: "
                    f"queda pendiente {top['confirmed_balance_mxn']} de saldo. Cuando me indiques "
                    "te mando tu cobro CoDi sin comisión.»"
                )
            else:
                draft_msg = (
                    f"«Hola {top['customer_alias']}, te comparto tu resumen de TAVI: "
                    f"falta tu apartado/saldo ({top['pending_balance_mxn']}). Cuando me indiques "
                    "te mando tu cobro CoDi sin comisión.»"
                )
            return {
                "mcp_trace": f"MCP · list_orders → {len(debtors)} clientes con saldo pendiente",
                "text": (
                    f"Saldos pendientes hoy ({metrics['total_pending_balance_mxn']} en total): "
                    f"{debtors_str}. Borrador opcional para reenviar (TAVI nunca envía "
                    f"recordatorios sin tu confirmación): {draft_msg}{review_note}"
                ),
                "orders": [format_chat_order(o) for o in order_list],
                "kitchen_orders": kitchen,
            }

        if act == "balances" or _BALANCE_RE.search(lower) or requested_date:
            date_part = f" para {requested_date}" if requested_date else ""
            summary_text = (
                f"Resumen real en PostgreSQL{date_part} ({len(visible_orders)} pedidos): "
                f"listos ({ready_refs}) · esperando anticipo ({pending_refs}) · "
                f"anticipos aplicados {metrics['total_deposits_applied_mxn']} · "
                f"saldo por cobrar {metrics['total_pending_balance_mxn']}."
            )
        else:
            summary_text = (
                f"Consulté tus {len(visible_orders)} pedidos reales en TAVI: "
                f"listos para preparar ({ready_refs}); esperando anticipo ({pending_refs}). "
                "Nunca autoapruebo cobros: si preparas una solicitud te daré un enlace seguro "
                "para confirmar en tu teléfono."
            )

        return {
            "mcp_trace": f"MCP · list_orders (rol: owner) → {len(visible_orders)} pedidos",
            "text": summary_text,
            "orders": [format_chat_order(o) for o in visible_orders],
            "kitchen_orders": kitchen,
            "actions": actions_list,
        }
