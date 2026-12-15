from __future__ import annotations

import html
import logging
import re
import time
from collections.abc import Callable
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from tavi.domain.errors import (
    AccountInactiveError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UnauthorizedError,
    UncertainIssuanceError,
    ValidationError,
)
from tavi.domain.models import IssuanceCompletedNotice, PaymentAppliedNotice
from tavi.domain.money import cents_to_mxn_decimal
from tavi.domain.ports import IssuancePort
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.web.qr_render import render_qr_data_uri
from tavi.web.security import SESSION_COOKIE_NAME, authenticate_bearer_or_web, http_origin
from tavi.web.ui import (
    APPROVE_JS_VERSION,
    ICON_QR,
    ICON_SHIELD,
    render_page,
    render_tagline_html,
)

_LOGGER = logging.getLogger(__name__)
_DRAFT_REF_RE = re.compile(r"^drf_[A-Za-z0-9_-]{8,64}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_RETURN_PATH_RE = re.compile(
    r"^(/|/chat|/panel|/cocina|/onboarding-codi|/approve/[A-Za-z0-9_-]{1,64})$"
)


def _enforce_same_origin_post(request: Request) -> None:
    """Reject cross-site browser form submissions (Fetch Metadata + Origin Login CSRF guard)."""
    sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "same-site", "none"}:
        raise ForbiddenError("Cross-site demo login request rejected")
    origin = request.headers.get("origin", "").strip()
    if origin:
        if origin.lower() == "null":
            if sec_fetch_site != "same-origin":
                raise ForbiddenError("Null-origin demo login request rejected")
            return
        origin_host = urlsplit(origin).netloc.lower()
        req_host = (request.headers.get("host") or request.url.netloc).lower()
        if not origin_host or origin_host != req_host:
            raise ForbiddenError("Cross-origin demo login request rejected")


def _codi_scan_instruction_html() -> str:
    return (
        "<p class='tavi-note'><strong>Cómo pagarlo:</strong> abre tu app bancaria "
        "(ej. <strong>BBVA → CoDi® → Pagar / Leer QR</strong>) y escanea este código desde "
        "ahí. No uses la cámara normal del celular, porque iOS/Android puede confundir los "
        "dígitos del código CoDi con un número telefónico.</p>"
    )


def _safe_return_target(raw_target: str, *, fallback: str) -> str:
    if not raw_target or "\\" in raw_target or "\r" in raw_target or "\n" in raw_target:
        return fallback
    parsed = urlsplit(raw_target)
    if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
        return fallback
    if not _SAFE_RETURN_PATH_RE.fullmatch(parsed.path):
        return fallback
    return parsed.path


def build_approve_router(
    identity: IdentityService,
    orders: OrderService,
    *,
    issuance: IssuancePort | None = None,
    on_issuance_completed: Callable[[IssuanceCompletedNotice], bool] | None = None,
    enable_demo_login: bool = False,
    pilot_origin: str | None = None,
    enable_beta_sandbox_approval: bool = False,
    on_beta_payment_simulated: Callable[[PaymentAppliedNotice], bool] | None = None,
    secure_cookies: bool = False,
) -> APIRouter:
    router = APIRouter()

    @router.get("/login", response_class=HTMLResponse)
    def login_page(
        request: Request,
        draft_ref: str = Query(default=""),
        err: str = Query(default=""),
    ) -> HTMLResponse:
        demo_section = ""
        if enable_demo_login:
            escaped_ref = html.escape(draft_ref)
            helper_err_banner = (
                "<div class='tavi-alert-err'>Código de ayudante inválido, vencido o ya "
                "utilizado. Pide uno nuevo desde <code>/panel</code> o con "
                "<code>/ayudante</code> en WhatsApp.</div>"
                if err == "invalid_helper_code"
                else ""
            )
            demo_section = (
                "<section class='tavi-card tavi-stack'>"
                "<h2 class='tavi-h2'>Acceso de evaluación (datos sintéticos)</h2>"
                "<p class='tavi-note tavi-mt0'>Entorno de demostración acotado para "
                "probar ambos roles sin dinero real.</p>"
                "<div class='tavi-btn-row'>"
                "<form method='post' action='/login/demo'>"
                f"<input type='hidden' name='draft_ref' value='{escaped_ref}'/>"
                "<input type='hidden' name='profile' value='owner'/>"
                "<button class='tavi-btn tavi-btn-primary' type='submit'>"
                "Entrar como Dueña · Obrador A</button>"
                "</form>"
                "<form method='post' action='/login/demo'>"
                f"<input type='hidden' name='draft_ref' value='{escaped_ref}'/>"
                "<input type='hidden' name='profile' value='kitchen'/>"
                "<button class='tavi-btn tavi-btn-outline' type='submit'>"
                "Entrar como Cocina · Obrador A</button>"
                "</form>"
                "</div>"
                "</section>"
                "<section class='tavi-card tavi-stack'>"
                "<h2 class='tavi-h2'>Acceso con código de ayudante</h2>"
                "<p class='tavi-note tavi-mt0'>Si recibiste un código único "
                "(<code>tavi_pilot_...</code>) desde <code>/panel</code> o WhatsApp, "
                "ingrésalo aquí para entrar a <code>/cocina</code> con solo tus pedidos "
                "asignados.</p>"
                f"{helper_err_banner}"
                "<form method='post' action='/login/helper-code' class='tavi-stack'>"
                f"<input type='hidden' name='draft_ref' value='{escaped_ref}'/>"
                "<label for='helper-code'>Código de ayudante (1 solo uso)</label>"
                "<input type='password' id='helper-code' name='code' "
                "autocomplete='off' spellcheck='false' placeholder='tavi_pilot_...' required/>"
                "<button class='tavi-btn tavi-btn-primary' type='submit'>"
                "Entrar como ayudante</button>"
                "</form>"
                "</section>"
            )

        access_section = (
            "<p><strong>Continuar con Google (OpenID Connect)</strong> — configurar credenciales "
            "OIDC en despliegue productivo.</p>"
        )
        if pilot_origin is not None and pilot_origin == http_origin(str(request.url)):
            escaped_ref = html.escape(draft_ref)
            access_section = (
                "<form method='post' action='/login/pilot' class='tavi-stack'>"
                f"<input type='hidden' name='draft_ref' value='{escaped_ref}'/>"
                "<label for='pilot-code'>Código privado de acceso</label>"
                "<input type='password' id='pilot-code' name='code' "
                "autocomplete='off' spellcheck='false' required/>"
                "<button class='tavi-btn tavi-btn-primary' type='submit'>Entrar</button>"
                "</form>"
                "<p class='tavi-note'>Usa una ventana o un perfil separado para cada rol.</p>"
            )
        elif pilot_origin is not None:
            access_section = "<p>Abre la dirección privada configurada para este piloto.</p>"
        content = (
            "<section class='tavi-card tavi-stack'>"
            "<h1 class='tavi-title'>Inicia sesión en TAVI</h1>"
            "<p class='tavi-lead'>TAVI conserva tu borrador al regresar del inicio de sesión "
            "sin exponer datos del pedido en la URL.</p>"
            f"{access_section}"
            "</section>"
            f"{demo_section}"
            "<a class='tavi-btn tavi-btn-outline' href='/simulador'>"
            "Ver simulador interactivo sin iniciar sesión</a>"
        )
        body = render_page(
            title="TAVI · Iniciar sesión",
            body_html=content,
            header_right_html="<a class='tavi-nav-link' href='/'>Inicio</a>",
            footer_html=render_tagline_html(),
        )
        return HTMLResponse(content=body, status_code=200)

    @router.post("/login/pilot", response_class=RedirectResponse)
    def login_pilot_submit(
        request: Request,
        code: str = Form(default=""),
        draft_ref: str = Form(default=""),
    ) -> RedirectResponse:
        if pilot_origin is None:
            raise ForbiddenError("El acceso privado está deshabilitado")
        if (
            http_origin(str(request.url)) != pilot_origin
            or request.headers.get("origin") != pilot_origin
        ):
            raise ForbiddenError("El formulario debe enviarse desde TAVI")
        prior_cookie = request.cookies.get(SESSION_COOKIE_NAME)
        if prior_cookie:
            try:
                identity.authenticate_web_session(prior_cookie)
            except UnauthorizedError:
                pass
            else:
                raise ForbiddenError("Cierra la sesión actual o utiliza otro perfil del navegador")

        raw_session, role = identity.redeem_pilot_access_code(code.strip())
        target = "/chat" if role == "owner" else "/cocina"
        cleaned_ref = draft_ref.strip()
        if role == "owner" and _DRAFT_REF_RE.fullmatch(cleaned_ref):
            target = f"/login/return?draft_ref={quote(cleaned_ref, safe='')}"
        response = RedirectResponse(url=target, status_code=303)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=raw_session,
            httponly=True,
            samesite="lax",
            secure=secure_cookies,
        )
        return response

    @router.post("/login/demo", response_class=RedirectResponse)
    def login_demo_submit(
        request: Request,
        profile: str = Form(default="owner"),
        draft_ref: str = Form(default=""),
    ) -> RedirectResponse:
        if not enable_demo_login:
            raise ForbiddenError("Demo login is disabled in this environment")
        _enforce_same_origin_post(request)
        if profile not in {"owner", "kitchen"}:
            raise ValidationError("Demo profile must be 'owner' or 'kitchen'")

        prior_cookie = request.cookies.get(SESSION_COOKIE_NAME)
        if prior_cookie:
            try:
                prior_actor, _ = identity.authenticate_web_session(prior_cookie)
                identity.revoke_web_session(actor=prior_actor)
            except (UnauthorizedError, ForbiddenError):
                pass

        person_id = "duena-ficticia" if profile == "owner" else "ayudante-ficticio"
        _, raw_session, _ = identity.create_web_session(shop_id="obrador-A", person_id=person_id)

        cleaned_ref = draft_ref.strip()
        if cleaned_ref and _DRAFT_REF_RE.fullmatch(cleaned_ref):
            target = f"/login/return?draft_ref={quote(cleaned_ref, safe='')}"
        else:
            target = "/chat" if profile == "owner" else "/cocina"

        response = RedirectResponse(url=target, status_code=303)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=raw_session,
            httponly=True,
            samesite="lax",
            secure=secure_cookies,
        )
        return response

    @router.post("/login/helper-code", response_class=RedirectResponse)
    def login_helper_code_submit(
        request: Request,
        code: str = Form(default=""),
        draft_ref: str = Form(default=""),
    ) -> RedirectResponse:
        del draft_ref
        if not enable_demo_login:
            raise ForbiddenError("El acceso de ayudante por código demo está deshabilitado")
        _enforce_same_origin_post(request)

        try:
            raw_session, _ = identity.redeem_helper_access_code(code.strip())
        except UnauthorizedError:
            return RedirectResponse(url="/login?err=invalid_helper_code", status_code=303)

        prior_cookie = request.cookies.get(SESSION_COOKIE_NAME)
        if prior_cookie:
            try:
                prior_actor, _ = identity.authenticate_web_session(prior_cookie)
                identity.revoke_web_session(actor=prior_actor)
            except (UnauthorizedError, ForbiddenError):
                pass

        response = RedirectResponse(url="/cocina", status_code=303)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=raw_session,
            httponly=True,
            samesite="lax",
            secure=secure_cookies,
        )
        return response

    @router.get("/approve/{request_id}", response_class=HTMLResponse, response_model=None)
    def view_approval_screen(request: Request, request_id: str) -> HTMLResponse | RedirectResponse:
        try:
            actor, csrf_token = authenticate_bearer_or_web(
                request,
                identity,
                require_web_session=True,
                require_csrf=False,
            )
        except UnauthorizedError:
            if not _REQUEST_ID_RE.fullmatch(request_id):
                raise NotFoundError("Payment request not found") from None
            bound_shop_id = identity.resolve_payment_request_shop_id(request_id)
            draft_ref = identity.save_pending_login_draft(
                order_id=None,
                shop_id=bound_shop_id,
                payload={"redirect_to": f"/approve/{request_id}", "request_id": request_id},
            )
            return RedirectResponse(url=f"/login?draft_ref={draft_ref}", status_code=303)

        summary = orders.get_payment_request_summary(actor=actor, request_id=request_id)

        amount_mxn = cents_to_mxn_decimal(int(summary["amount_cents"]))
        escaped_req_id = html.escape(request_id, quote=True)
        existing_qr_id = summary.get("provider_qr_id")
        existing_qr_string = summary.get("provider_qr_string")
        req_purpose = str(summary.get("purpose") or "deposit")
        is_balance = req_purpose == "balance"

        if isinstance(existing_qr_id, str) and isinstance(existing_qr_string, str):
            is_paid = str(summary.get("state") or "") == "fulfilled"
            is_push = existing_qr_string.startswith("CODI_PUSH_SENT:")
            if is_balance:
                status_pill = (
                    "<span class='tavi-pill tavi-pill-verified'>"
                    "Saldo confirmado · Pedido liquidado</span>"
                    if is_paid
                    else "<span class='tavi-pill tavi-pill-pending'>Esperando saldo</span>"
                )
            else:
                status_pill = (
                    "<span class='tavi-pill tavi-pill-verified'>"
                    "Anticipo confirmado · Listo para preparar</span>"
                    if is_paid
                    else "<span class='tavi-pill tavi-pill-pending'>Esperando anticipo</span>"
                )
            if is_push:
                paid_copy = (
                    "<p class='tavi-m0'><strong>¡Saldo Push CoDi verificado por Pey!</strong> "
                    "Este pedido quedó liquidado al 100%.</p>"
                    if is_balance
                    else "<p class='tavi-m0'><strong>¡Pago Push CoDi verificado por Pey!</strong> "
                    "Este pedido ya está listo para preparar en Vista Cocina.</p>"
                )
                status_note = (
                    paid_copy
                    if is_paid
                    else (
                        "<p class='tavi-m0'><strong>Notificación Push CoDi enviada directo al "
                        "banco de tu cliente.</strong> Sin escanear QR ni guardar su celular en "
                        "TAVI. Cuando confirme en su app bancaria, actualizaremos tu chat y a tu "
                        "equipo automáticamente.</p>"
                    )
                )
                media_box = (
                    "<div class='tavi-qr-box'>"
                    f"{status_pill}"
                    f"{status_note}"
                    f"<p class='tavi-note'>Notificación Push emitida: "
                    f"<code>{html.escape(existing_qr_id)}</code></p>"
                    "</div>"
                )
                page_h1 = "Notificación Push CoDi enviada"
                page_title = "TAVI · Push CoDi enviado"
            else:
                qr_uri = render_qr_data_uri(existing_qr_string)
                paid_qr_copy = (
                    "<p class='tavi-m0'><strong>¡Saldo verificado por Pey!</strong> Este pedido "
                    "quedó liquidado al 100%.</p>"
                    if is_balance
                    else "<p class='tavi-m0'><strong>¡Pago verificado por Pey!</strong> Este "
                    "pedido ya está listo para preparar en Vista Cocina.</p>"
                )
                status_note = (
                    paid_qr_copy
                    if is_paid
                    else (
                        "<p class='tavi-m0'><strong>Ahora sí ya puedes compartir este código QR "
                        "con tu cliente.</strong> Cuando el banco confirme el abono, TAVI "
                        "actualizará tu chat y Vista Cocina automáticamente.</p>"
                    )
                )
                media_box = (
                    "<div class='tavi-qr-box'>"
                    f"<img src='{qr_uri}' alt='Código QR CoDi' width='240' height='240'/>"
                    f"{status_pill}"
                    f"{status_note}"
                    f"{_codi_scan_instruction_html()}"
                    f"<p class='tavi-note'>QR emitido: "
                    f"<code>{html.escape(existing_qr_id)}</code></p>"
                    "</div>"
                )
                page_h1 = "QR CoDi emitido"
                page_title = "TAVI · QR CoDi emitido"
            content = (
                "<section class='tavi-card tavi-stack'>"
                f"<h1 class='tavi-title'>{page_h1}</h1>"
                "<dl class='tavi-kv'>"
                "<dt>Pedido</dt>"
                f"<dd><strong>{html.escape(str(summary['reference']))}</strong> · "
                f"{html.escape(str(summary['product']))}</dd>"
                "<dt>Importe</dt>"
                f"<dd class='tavi-amount'><strong>MXN {amount_mxn}</strong></dd>"
                "<dt>Destino</dt>"
                f"<dd class='tavi-amount'>{html.escape(str(summary['masked_destination']))}</dd>"
                "</dl>"
                "</section>"
                f"{media_box}"
                "<div class='tavi-btn-row'>"
                f"<a class='tavi-btn tavi-btn-primary' "
                f"href='/chat?approved_req={escaped_req_id}'>← Volver al chat de TAVI</a>"
                f"<a class='tavi-btn tavi-btn-outline' href='/approve/{escaped_req_id}'>"
                "Actualizar estado del pago</a>"
                "<a class='tavi-btn tavi-btn-outline' href='/panel'>Panel del negocio</a>"
                "</div>"
            )
            body = render_page(
                title=page_title,
                body_html=content,
                header_right_html=(
                    f"<a class='tavi-nav-link' href='/chat?approved_req={escaped_req_id}'>"
                    "← Volver al chat</a>"
                ),
            )
            return HTMLResponse(content=body, status_code=200)

        confirm_h1 = (
            "Confirmar solicitud de saldo" if is_balance else "Confirmar solicitud de anticipo"
        )
        content = (
            "<section class='tavi-card tavi-stack'>"
            f"<h1 class='tavi-title'>{confirm_h1}</h1>"
            "<dl class='tavi-kv'>"
            "<dt>Pedido</dt>"
            f"<dd><strong>{html.escape(str(summary['reference']))}</strong> "
            f"(versión {int(summary['order_revision'])})</dd>"
            "<dt>Producto</dt>"
            f"<dd>{html.escape(str(summary['product']))}</dd>"
            "<dt>Importe</dt>"
            f"<dd class='tavi-amount'><strong>MXN {amount_mxn}</strong></dd>"
            "<dt>Destino</dt>"
            f"<dd class='tavi-amount'>{html.escape(str(summary['masked_destination']))}</dd>"
            "<dt>Vigencia</dt>"
            f"<dd class='tavi-amount'>{int(summary['expiration_seconds'])} segundos</dd>"
            "</dl>"
            f"<form method='post' action='/approve/{escaped_req_id}'>"
            f"<input type='hidden' name='csrf_token' value='{html.escape(csrf_token or '')}'/>"
            "<input type='hidden' name='delivery_mode' value='qr'/>"
            f"<button class='tavi-btn tavi-btn-primary' type='submit'>"
            f"{ICON_QR} Aprobar emisión de QR</button>"
            "</form>"
            "<hr class='tavi-divider'/>"
            f"<form class='tavi-stack' method='post' action='/approve/{escaped_req_id}'>"
            f"<input type='hidden' name='csrf_token' value='{html.escape(csrf_token or '')}'/>"
            "<input type='hidden' name='delivery_mode' value='push'/>"
            "<label class='tavi-field'>"
            "<strong>O enviar cobro Push CoDi directo al celular (sin escanear QR)</strong>"
            "<input class='tavi-input tavi-amount' name='payer_phone' inputmode='numeric' "
            "autocomplete='off' spellcheck='false' maxlength='14' placeholder='5512345678' "
            "required/>"
            "</label>"
            "<button class='tavi-btn tavi-btn-outline' type='submit'>"
            "Aprobar y enviar Push CoDi al celular</button>"
            "<p class='tavi-note tavi-m0'>Ideal cuando tu clienta paga desde su mismo celular: "
            "el número de 10 dígitos se envía directo a Pey/Banxico y nunca se guarda en TAVI.</p>"
            "</form>"
            "<a class='tavi-btn tavi-btn-outline' href='/chat'>← Cancelar y volver al chat</a>"
            "<p class='tavi-note'>TAVI nunca retiene dinero. Tu cliente autorizará el pago "
            "directamente en su banco vía CoDi.</p>"
            "</section>"
            f"<script src='/static/tavi-approve.js?v={APPROVE_JS_VERSION}' defer></script>"
        )
        body = render_page(
            title="TAVI · Confirmar emisión",
            body_html=content,
            header_right_html=(
                "<div class='tavi-header-actions'>"
                "<a class='tavi-nav-link' href='/chat'>← Volver al chat</a>"
                f"<span class='tavi-pill tavi-pill-pending'>{ICON_SHIELD} CSRF</span>"
                "</div>"
            ),
        )
        return HTMLResponse(content=body, status_code=200)

    @router.post("/approve/{request_id}", response_class=HTMLResponse, response_model=None)
    def submit_approval_screen(
        request: Request,
        request_id: str,
        csrf_token: str = Form(default=""),
        delivery_mode: str = Form(default="qr"),
        payer_phone: str = Form(default=""),
    ) -> HTMLResponse | RedirectResponse:
        actor, session_csrf = authenticate_bearer_or_web(
            request,
            identity,
            require_web_session=True,
            require_csrf=True,
            form_csrf_token=csrf_token,
        )
        escaped_req_id = html.escape(request_id, quote=True)
        use_push = delivery_mode.strip().lower() == "push"
        if issuance is not None:
            pre_summary = orders.get_payment_request_summary(actor=actor, request_id=request_id)
            if isinstance(pre_summary.get("provider_qr_id"), str) and isinstance(
                pre_summary.get("provider_qr_string"), str
            ):
                return RedirectResponse(url=f"/approve/{request_id}", status_code=303)
            try:
                attempt = issuance.approve_and_issue(
                    actor=actor,
                    payment_request_id=request_id,
                    payer_phone=payer_phone if use_push else None,
                )
            except UncertainIssuanceError:
                for _ in range(7):
                    time.sleep(0.4)
                    polled = orders.get_payment_request_summary(actor=actor, request_id=request_id)
                    if isinstance(polled.get("provider_qr_id"), str) and isinstance(
                        polled.get("provider_qr_string"), str
                    ):
                        return RedirectResponse(url=f"/approve/{request_id}", status_code=303)
                refresh_label = (
                    "Actualizar estado del cobro Push" if use_push else "Actualizar estado del QR"
                )
                pending_content = (
                    "<section class='tavi-card tavi-stack'>"
                    "<span class='tavi-pill tavi-pill-review'>Emisión incierta</span>"
                    "<h1 class='tavi-title'>Emisión en verificación con Pey</h1>"
                    "<p class='tavi-note tavi-m0'>La solicitud anterior sigue en vuelo o en "
                    "verificación con Pey. Por seguridad TAVI nunca duplica el cobro: toca "
                    f"<strong>{refresh_label}</strong> en unos segundos para ver el estado si ya "
                    "fue emitido.</p>"
                    "<div class='tavi-btn-row'>"
                    f"<a class='tavi-btn tavi-btn-primary' href='/approve/{escaped_req_id}'>"
                    f"{refresh_label}</a>"
                    f"<a class='tavi-btn tavi-btn-outline' "
                    f"href='/chat?approved_req={escaped_req_id}'>"
                    "← Volver al chat de TAVI</a>"
                    "</div>"
                    "</section>"
                )
                pending_body = render_page(
                    title="TAVI · Emisión en verificación",
                    body_html=pending_content,
                    header_right_html=(
                        f"<a class='tavi-nav-link' href='/chat?approved_req={escaped_req_id}'>"
                        "← Volver al chat</a>"
                    ),
                )
                return HTMLResponse(content=pending_body, status_code=409)
            except (ValidationError, AccountInactiveError, ConflictError) as exc:
                err_content = (
                    "<section class='tavi-card tavi-stack'>"
                    "<span class='tavi-pill tavi-pill-review'>Revisa antes de continuar</span>"
                    "<h1 class='tavi-title'>No se pudo completar la emisión</h1>"
                    f"<p class='tavi-note tavi-m0'>{html.escape(str(exc))}</p>"
                    "<div class='tavi-btn-row'>"
                    f"<a class='tavi-btn tavi-btn-primary' href='/approve/{escaped_req_id}'>"
                    "← Volver a la solicitud</a>"
                    "<a class='tavi-btn tavi-btn-outline' href='/chat'>Volver al chat de TAVI</a>"
                    "</div>"
                    "</section>"
                )
                err_body = render_page(
                    title="TAVI · Revisa la solicitud",
                    body_html=err_content,
                    header_right_html="<a class='tavi-nav-link' href='/chat'>← Volver al chat</a>",
                )
                return HTMLResponse(content=err_body, status_code=exc.status_code)
            if attempt.status == "failed_pre_send":
                err_code = html.escape(attempt.last_error_code or "http_400")
                retry_reason = (
                    "Pey rechazó el envío Push CoDi antes de generar el cobro (es posible que "
                    "ese celular no tenga CoDi activado en su banco o el formato sea inválido). "
                    "No se creó ningún cargo: puedes corregir el número o emitir un código QR "
                    "CoDi desde la misma solicitud."
                    if use_push
                    else "Pey rechazó la emisión del QR antes de generarlo. No se creó ningún "
                    "cargo: revisa los datos e intenta nuevamente."
                )
                failed_content = (
                    "<section class='tavi-card tavi-stack'>"
                    "<span class='tavi-pill tavi-pill-review'>No emitido · Sin cargo</span>"
                    "<h1 class='tavi-title'>Pey no pudo enviar el cobro</h1>"
                    f"<p class='tavi-note tavi-m0'>{retry_reason}</p>"
                    f"<p class='tavi-note tavi-m0'>Código del proveedor: "
                    f"<code>{err_code}</code></p>"
                    "<div class='tavi-btn-row'>"
                    f"<a class='tavi-btn tavi-btn-primary' href='/approve/{escaped_req_id}'>"
                    "← Volver para corregir número o emitir QR CoDi</a>"
                    "<a class='tavi-btn tavi-btn-outline' href='/chat'>Volver al chat de TAVI</a>"
                    "</div>"
                    "</section>"
                )
                failed_body = render_page(
                    title="TAVI · Cobro no emitido",
                    body_html=failed_content,
                    header_right_html="<a class='tavi-nav-link' href='/chat'>← Volver al chat</a>",
                )
                return HTMLResponse(content=failed_body, status_code=422)
            amount_mxn = cents_to_mxn_decimal(attempt.amount_cents)
            sent_to_whatsapp = False
            if (
                on_issuance_completed is not None
                and attempt.provider_qr_id
                and attempt.provider_qr_string
            ):
                try:
                    sent_to_whatsapp = bool(
                        on_issuance_completed(
                            IssuanceCompletedNotice(
                                shop_id=actor.shop_id,
                                order_id=str(pre_summary["order_id"]),
                                reference=str(pre_summary["reference"]),
                                customer_alias=str(pre_summary.get("customer_alias") or ""),
                                product=str(pre_summary["product"]),
                                amount_cents=attempt.amount_cents,
                                purpose=attempt.purpose,
                                provider_qr_id=attempt.provider_qr_id,
                                provider_qr_string=attempt.provider_qr_string,
                            )
                        )
                    )
                except Exception:
                    _LOGGER.warning("WhatsApp issuance delivery callback failed", exc_info=True)
            if attempt.provider_qr_id and attempt.provider_qr_string:
                if attempt.provider_qr_string.startswith("CODI_PUSH_SENT:"):
                    wa_note = (
                        "<p class='tavi-note'><strong>También enviamos esta confirmación a tu "
                        "WhatsApp de TAVI.</strong></p>"
                        if sent_to_whatsapp
                        else ""
                    )
                    qr_info = (
                        "<div class='tavi-qr-box'>"
                        "<span class='tavi-pill tavi-pill-pending'>"
                        "Notificación Push CoDi enviada</span>"
                        "<p class='tavi-m0'><strong>Listo: el cobro Push CoDi ya llegó al "
                        "banco de tu cliente.</strong> Sin escanear QR y sin almacenar su "
                        "teléfono en TAVI. En cuanto confirme en su app bancaria, avisaremos "
                        "automáticamente en tu chat y a tu equipo.</p>"
                        f"{wa_note}"
                        f"<p class='tavi-note'>Push emitido: "
                        f"<code>{html.escape(attempt.provider_qr_id)}</code></p>"
                        "</div>"
                    )
                else:
                    qr_uri = render_qr_data_uri(attempt.provider_qr_string)
                    wa_note = (
                        "<p class='tavi-note'><strong>También enviamos este código QR listo "
                        "para reenviar a tu WhatsApp de TAVI.</strong></p>"
                        if sent_to_whatsapp
                        else ""
                    )
                    pending_pill = (
                        "Esperando saldo" if attempt.purpose == "balance" else "Esperando anticipo"
                    )
                    qr_info = (
                        "<div class='tavi-qr-box'>"
                        f"<img src='{qr_uri}' alt='Código QR CoDi' width='240' height='240'/>"
                        f"<span class='tavi-pill tavi-pill-pending'>{pending_pill}</span>"
                        "<p class='tavi-m0'><strong>Ahora sí ya puedes compartir este código QR "
                        "con tu cliente.</strong> Cuando el banco confirme el abono, TAVI avisará "
                        "en tu chat y actualizará cocina.</p>"
                        f"{wa_note}"
                        f"{_codi_scan_instruction_html()}"
                        f"<p class='tavi-note'>QR emitido: "
                        f"<code>{html.escape(attempt.provider_qr_id)}</code></p>"
                        "</div>"
                    )
            else:
                qr_info = (
                    "<div class='tavi-card'>"
                    "<span class='tavi-pill tavi-pill-review'>Emisión incierta</span>"
                    "</div>"
                )
            content = (
                "<section class='tavi-card tavi-stack'>"
                "<h1 class='tavi-title'>Aprobación registrada</h1>"
                "<dl class='tavi-kv'>"
                "<dt>Intento</dt>"
                f"<dd><code>{html.escape(attempt.id)}</code></dd>"
                "<dt>Importe</dt>"
                f"<dd class='tavi-amount'><strong>MXN {amount_mxn}</strong></dd>"
                "</dl>"
                "</section>"
                f"{qr_info}"
                "<div class='tavi-btn-row'>"
                f"<a class='tavi-btn tavi-btn-primary' "
                f"href='/chat?approved_req={escaped_req_id}'>← Volver al chat de TAVI</a>"
                f"<a class='tavi-btn tavi-btn-outline' href='/approve/{escaped_req_id}'>"
                "Actualizar estado del pago</a>"
                "<a class='tavi-btn tavi-btn-outline' href='/panel'>Volver al panel del negocio</a>"
                "</div>"
            )
            body = render_page(
                title="TAVI · Emisión aprobada",
                body_html=content,
                header_right_html=(
                    f"<a class='tavi-nav-link' href='/chat?approved_req={escaped_req_id}'>"
                    "← Volver al chat</a>"
                ),
            )
            return HTMLResponse(content=body, status_code=200)

        approval = orders.approve_payment_request(actor=actor, payment_request_id=request_id)
        amount_mxn = cents_to_mxn_decimal(approval.amount_cents)
        if enable_beta_sandbox_approval:
            summary = orders.get_payment_request_summary(actor=actor, request_id=request_id)
            beta_qr_id = f"beta_{request_id}"
            beta_qr_payload = (
                f"CODI_PUSH_SENT:{beta_qr_id}" if use_push else f"CODI_BETA_SINTETICO:{request_id}"
            )
            sent_to_wa = False
            if on_issuance_completed is not None:
                try:
                    req_purpose_raw = str(summary.get("purpose") or "deposit")
                    sent_to_wa = bool(
                        on_issuance_completed(
                            IssuanceCompletedNotice(
                                shop_id=actor.shop_id,
                                order_id=str(summary["order_id"]),
                                reference=str(summary["reference"]),
                                customer_alias=str(summary.get("customer_alias") or ""),
                                product=str(summary["product"]),
                                amount_cents=approval.amount_cents,
                                purpose="balance" if req_purpose_raw == "balance" else "deposit",
                                provider_qr_id=beta_qr_id,
                                provider_qr_string=beta_qr_payload,
                            )
                        )
                    )
                except Exception:
                    _LOGGER.warning("WhatsApp beta issuance delivery failed", exc_info=True)
            wa_note = (
                "<p class='tavi-note'><strong>También enviamos este código demo a tu WhatsApp "
                "de TAVI.</strong></p>"
                if sent_to_wa
                else ""
            )
            if use_push:
                sandbox_media = (
                    "<div class='tavi-qr-box'>"
                    "<span class='tavi-pill tavi-pill-pending'>"
                    "Demo Beta · Push CoDi simulado (sin dinero real)</span>"
                    "<p class='tavi-m0'>En producción este botón dispara el aviso Push CoDi "
                    "real vía Pey/Banxico sin guardar el teléfono.</p>"
                    f"{wa_note}"
                    "</div>"
                )
            else:
                qr_uri = render_qr_data_uri(beta_qr_payload)
                sandbox_media = (
                    "<div class='tavi-qr-box'>"
                    f"<img src='{qr_uri}' alt='QR CoDi Demo Beta' width='240' height='240'/>"
                    "<span class='tavi-pill tavi-pill-pending'>"
                    "Demo Beta · QR sintético (sin dinero real)</span>"
                    "<p class='tavi-m0'>Puedes probar el flujo completo simulando el abono "
                    "verificado aquí debajo y ver cómo avisa a tu WhatsApp y Vista Cocina.</p>"
                    f"{wa_note}"
                    "</div>"
                )
            csrf_escaped = html.escape(session_csrf or csrf_token, quote=True)
            content = (
                "<section class='tavi-card tavi-stack'>"
                "<h1 class='tavi-title'>Aprobación registrada (Early Beta)</h1>"
                "<dl class='tavi-kv'>"
                "<dt>Pedido</dt>"
                f"<dd><strong>{html.escape(str(summary['reference']))}</strong> · "
                f"{html.escape(str(summary['product']))}</dd>"
                "<dt>Importe</dt>"
                f"<dd class='tavi-amount'><strong>MXN {amount_mxn}</strong></dd>"
                "</dl>"
                "</section>"
                f"{sandbox_media}"
                f"<form method='post' action='/approve/{escaped_req_id}/simulate-paid'>"
                f"<input type='hidden' name='csrf_token' value='{csrf_escaped}'/>"
                "<button class='tavi-btn tavi-btn-primary' type='submit'>"
                "Simular abono CoDi verificado (Demo Beta)</button>"
                "</form>"
                "<div class='tavi-btn-row'>"
                "<a class='tavi-btn tavi-btn-outline' href='/cocina'>Ver Vista Cocina</a>"
                "<a class='tavi-btn tavi-btn-outline' href='/panel'>Panel del negocio</a>"
                "</div>"
            )
            body = render_page(
                title="TAVI · Early Beta aprobado",
                body_html=content,
                header_right_html="<a class='tavi-nav-link' href='/chat'>← Volver al chat</a>",
            )
            return HTMLResponse(content=body, status_code=200)

        content = (
            "<section class='tavi-card tavi-stack'>"
            "<h1 class='tavi-title'>Aprobación registrada</h1>"
            "<dl class='tavi-kv'>"
            "<dt>Aprobación</dt>"
            f"<dd><code>{html.escape(approval.id)}</code></dd>"
            "<dt>Importe</dt>"
            f"<dd class='tavi-amount'>MXN {amount_mxn}</dd>"
            "<dt>Versión</dt>"
            f"<dd>{approval.order_revision}</dd>"
            "</dl>"
            "</section>"
        )
        body = render_page(
            title="TAVI · Emisión aprobada",
            body_html=content,
            header_right_html="<a class='tavi-nav-link' href='/panel'>Panel</a>",
        )
        return HTMLResponse(content=body, status_code=200)

    @router.post("/approve/{request_id}/simulate-paid", response_class=HTMLResponse)
    def simulate_beta_payment_screen(
        request: Request,
        request_id: str,
        csrf_token: str = Form(default=""),
    ) -> HTMLResponse:
        if issuance is not None or not enable_beta_sandbox_approval:
            raise ForbiddenError(
                "Sandbox payment simulation is disabled when live Pey issuance is active"
            )
        actor, _ = authenticate_bearer_or_web(
            request,
            identity,
            require_web_session=True,
            require_csrf=True,
            form_csrf_token=csrf_token,
        )
        notice = orders.simulate_sandbox_payment(actor=actor, payment_request_id=request_id)
        notified_wa = False
        if on_beta_payment_simulated is not None:
            try:
                notified_wa = bool(on_beta_payment_simulated(notice))
            except Exception:
                _LOGGER.warning("WhatsApp beta payment alert failed", exc_info=True)
        paid_mxn = cents_to_mxn_decimal(notice.amount_cents)
        wa_badge = (
            "<p class='tavi-note'><strong>También enviamos la confirmación automática a tu "
            "WhatsApp de TAVI.</strong></p>"
            if notified_wa
            else ""
        )
        content = (
            "<section class='tavi-card tavi-stack'>"
            "<span class='tavi-pill tavi-pill-verified'>"
            "Demo Beta · Abono CoDi verificado · Listo para preparar</span>"
            f"<h1 class='tavi-title'>Pedido {html.escape(notice.reference)} liberado</h1>"
            f"<p class='tavi-m0'>Se registró el abono sintético de "
            f"<strong>MXN {paid_mxn}</strong> para <strong>{html.escape(notice.product)}</strong> "
            "(sin dinero real). Tu Vista Cocina ya lo muestra en verde.</p>"
            f"{wa_badge}"
            "<div class='tavi-btn-row'>"
            "<a class='tavi-btn tavi-btn-primary' href='/cocina'>Ver Vista Cocina en verde</a>"
            "<a class='tavi-btn tavi-btn-outline' href='/chat'>Volver al chat web</a>"
            "<a class='tavi-btn tavi-btn-outline' href='/panel'>Panel del negocio</a>"
            "</div>"
            "</section>"
        )
        body = render_page(
            title="TAVI · Abono verificado (Demo Beta)",
            body_html=content,
            header_right_html="<a class='tavi-nav-link' href='/panel'>Panel</a>",
        )
        return HTMLResponse(content=body, status_code=200)

    @router.get("/beta/enter", response_class=RedirectResponse)
    def beta_magic_enter(
        code: str = Query(default=""),
        next_path: str = Query(default="/chat", alias="next"),
    ) -> RedirectResponse:
        if issuance is not None or not enable_beta_sandbox_approval:
            raise ForbiddenError("Beta handoff is disabled in live Pey environments")
        raw_session, _shop_id = identity.redeem_beta_handoff_code(code.strip())
        target = _safe_return_target(next_path.strip(), fallback="/chat")
        response = RedirectResponse(url=target, status_code=303)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=raw_session,
            httponly=True,
            samesite="lax",
            secure=secure_cookies,
        )
        return response

    @router.get("/login/return", response_class=RedirectResponse)
    def login_return(request: Request, draft_ref: str) -> RedirectResponse:
        actor, _ = authenticate_bearer_or_web(
            request,
            identity,
            require_web_session=True,
            require_csrf=False,
        )
        fallback = "/panel" if actor.role == "owner" else "/cocina"
        try:
            restored = identity.consume_pending_login_draft(actor=actor, opaque_ref=draft_ref)
        except NotFoundError:
            return RedirectResponse(url=fallback, status_code=303)
        raw_target = str(restored["payload"].get("redirect_to", fallback))
        target = _safe_return_target(raw_target, fallback=fallback)
        return RedirectResponse(url=target, status_code=303)

    return router
