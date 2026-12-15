from __future__ import annotations

import html
import re
import uuid
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from tavi.chat.deterministic import DeterministicChatAgent
from tavi.domain.clabe import mask_clabe, validate_mx_clabe, validate_optional_rfc
from tavi.domain.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    TaviError,
    UnauthorizedError,
    ValidationError,
)
from tavi.domain.models import RequestPurpose
from tavi.domain.money import cents_to_mxn_decimal, mxn_decimal_to_cents
from tavi.domain.ports import ChatAgentPort
from tavi.domain.projections import to_public_example_orders
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.web.qr_render import render_qr_data_uri
from tavi.web.security import SESSION_COOKIE_NAME, authenticate_bearer_or_web
from tavi.web.ui import (
    AVATAR_VERSION,
    CHAT_CSS_VERSION,
    CHAT_JS_VERSION,
    FAVICON_VERSION,
    ICON_WEB,
    ICON_WHATSAPP,
    TAVI_LOGO_SVG,
    render_page,
    render_tagline_html,
)

_APPROVED_REQ_RE = re.compile(r"^req_[A-Za-z0-9_-]{1,64}$")
_DEFAULT_WA_TEXT_QUERY = "text=Hola%2C%20quiero%20probar%20TAVI"


def _wa_me_cta_href(raw_url: str) -> str:
    """Ensure bare wa.me links prefill a ready-to-send greeting while preserving explicit params."""
    cleaned = raw_url.strip()
    if "?" in cleaned:
        return cleaned
    return f"{cleaned}?{_DEFAULT_WA_TEXT_QUERY}"


class ChatHistoryItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: StrictStr = Field(max_length=500)


class ChatTurnPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: StrictStr = Field(default="", max_length=500)
    action: StrictStr = Field(default="", max_length=64)
    history: list[ChatHistoryItem] = Field(default_factory=list, max_length=12)
    turn_id: uuid.UUID | None = None


_PUBLIC_MCP_TOOLS: list[str] = [
    "create_order",
    "create_payment_request",
    "get_payment_status",
    "list_orders",
]

_PANEL_MESSAGES: dict[str, str] = {
    "order_created": "Pedido registrado en PostgreSQL.",
    "client_revoked": "Cliente revocado de inmediato.",
    "member_offboarded": "Ayudante dado de baja y sesiones revocadas de inmediato.",
}

_PANEL_ERRORS: dict[str, str] = {
    "invalid_order": "Revisa los datos del pedido (referencia, producto e importes MXN válidos).",
    "duplicate_order": "Ya existe un pedido con esa referencia en este comercio.",
    "request_failed": "No se pudo preparar la solicitud de cobro para este pedido.",
    "client_not_found": "No se encontró el cliente indicado en este comercio.",
    "invalid_helper": "Indica un nombre válido para el ayudante (2 a 80 caracteres).",
    "member_not_found": "No se encontró el miembro indicado en este comercio.",
}

_ONBOARDING_MESSAGES: dict[str, str] = {
    "submitted": (
        "Datos validados con dígito verificador de Banxico y términos registrados en bitácora. "
        "Tu CLABE completa nunca se guardó en PostgreSQL ni pasó por el chat."
    ),
}

_ONBOARDING_ERRORS: dict[str, str] = {
    "invalid_clabe": "CLABE inválida: debe tener 18 dígitos y dígito verificador Banxico válido.",
    "invalid_fields": "Revisa nombre legal, entidad (Persona física / Persona moral) y RFC.",
    "terms_required": "Debes aceptar explícitamente los términos del alta CoDi vía Pey.",
}


@dataclass(frozen=True)
class _DemoScenario:
    slug: str
    tab_label: str
    business_label: str
    ref_a: str
    alias_a: str
    product_a: str
    ref_b: str
    alias_b: str
    product_b: str
    total_mxn: str
    deposit_mxn: str
    balance_after_a: str
    owner_prompt: str
    ops_role_label: str
    ready_label: str
    qr_payload: str


_DEMO_SCENARIOS: dict[str, _DemoScenario] = {
    "reposteria": _DemoScenario(
        slug="reposteria",
        tab_label="Repostería",
        business_label="La pastelería",
        ref_a="A17",
        alias_a="Ana",
        product_a="Pastel de chocolate",
        ref_b="B18",
        alias_b="Luis",
        product_b="Pastel de vainilla",
        total_mxn="MXN 700.00",
        deposit_mxn="MXN 350.00",
        balance_after_a="MXN 350.00",
        owner_prompt="«Cobra el anticipo del pastel de Ana»",
        ops_role_label="Cocina",
        ready_label="Listo para preparar",
        qr_payload="CODI_DEMO_SINTETICO_A17_MXN_350",
    ),
    "estudio": _DemoScenario(
        slug="estudio",
        tab_label="Encargos y relevo",
        business_label="El taller de producción local",
        ref_a="A17",
        alias_a="Café Aurora",
        product_a="Paquete de menús impresos y señalética · entrega viernes",
        ref_b="B18",
        alias_b="Panadería Norte",
        product_b="Empaque impreso y etiquetas · entrega lunes",
        total_mxn="MXN 4,800.00",
        deposit_mxn="MXN 2,400.00",
        balance_after_a="MXN 2,400.00",
        owner_prompt="«Cobra el anticipo del encargo de Café Aurora»",
        ops_role_label="Producción",
        ready_label="Listo para producir",
        qr_payload="CODI_DEMO_SINTETICO_AURORA_A17_MXN_2400",
    ),
    "servicios": _DemoScenario(
        slug="servicios",
        tab_label="Servicios técnicos",
        business_label="La cuadrilla de mantenimiento e instalación",
        ref_a="E12",
        alias_a="Terraza Juárez",
        product_a="Instalación de equipo de clima · servicio sábado",
        ref_b="E13",
        alias_b="Foro Roma",
        product_b="Instalación de equipo de clima · servicio sábado",
        total_mxn="MXN 4,000.00",
        deposit_mxn="MXN 2,000.00",
        balance_after_a="MXN 2,000.00",
        owner_prompt="«Cobra el anticipo del servicio de Terraza Juárez»",
        ops_role_label="Cuadrilla",
        ready_label="Autorizado para iniciar",
        qr_payload="CODI_DEMO_SINTETICO_TERRAZA_E12_MXN_2000",
    ),
}


def _mcp_forward_card_html(base: str) -> str:
    esc_base = html.escape(base)
    prompt_text = (
        "Quiero conectar TAVI para gestionar pedidos y verificar anticipos CoDi. "
        f"Abre la ficha oficial {esc_base}/ficha (endpoint MCP: {esc_base}/mcp) "
        "y muéstrame los pedidos activos."
    )
    return (
        "<section class='tavi-side-card'>"
        "<p class='tavi-side-eyebrow'>Conectar otros agentes · MCP</p>"
        "<h2 class='tavi-side-title'>Probar ficha oficial en otro agente</h2>"
        "<p class='tavi-side-note'>Comparte este mensaje con un agente compatible con MCP "
        "(como Claude Code o Codex) para revisar la ficha pública en modo solo lectura. "
        "Los accesos se revocan por separado desde /panel; catálogos cerrados como Alter o "
        "Muse exigen conector verificado.</p>"
        f"<div id='tavi-mcp-prompt' class='tavi-mcp-share-box'>{prompt_text}</div>"
        "<button id='tavi-copy-mcp-btn' class='tavi-copy-btn' type='button' "
        "data-copy-target='tavi-mcp-prompt'>Copiar mensaje para reenviar</button>"
        "</section>"
    )


def _logout_form_html(csrf_token: str) -> str:
    return (
        "<form class='tavi-inline-form' method='post' action='/logout'>"
        f"<input type='hidden' name='csrf_token' value='{html.escape(csrf_token, quote=True)}'/>"
        "<button class='tavi-btn tavi-btn-outline tavi-btn-sm' type='submit'>"
        "Cerrar sesión</button>"
        "</form>"
    )


def build_kitchen_and_landing_router(
    identity: IdentityService,
    orders: OrderService,
    *,
    public_base_url: str = "http://127.0.0.1:8000",
    whatsapp_wa_me_url: str | None = None,
    whatsapp_webhook_configured: bool = False,
    chat_agent: ChatAgentPort | None = None,
    secure_cookies: bool = False,
) -> APIRouter:
    router = APIRouter()
    active_chat_agent: ChatAgentPort = chat_agent or DeterministicChatAgent(orders)
    base = public_base_url.rstrip("/")
    og_image_url = f"{base}/static/og-tavi.png"

    @router.api_route("/healthz", methods=["GET", "HEAD"])
    def healthz() -> JSONResponse:
        return JSONResponse(status_code=200, content={"status": "ok", "service": "tavi"})

    @router.get("/.well-known/tavi-agent.json")
    def agent_discovery_manifest() -> JSONResponse:
        payload: dict[str, Any] = {
            "name": "TAVI",
            "version": "0.1.0",
            "description": (
                "Capa no custodial de pedidos y verificación de anticipos CoDi por comercio y rol."
            ),
            "non_custodial": True,
            "mcp_endpoint": f"{base}/mcp",
            "docs_url": f"{base}/ficha",
            "example_url": f"{base}/ejemplo",
            "demo_url": f"{base}/demo",
            "evidence_url": f"{base}/evidencia",
            "onboarding_url": f"{base}/onboarding-codi",
            "bank_onboarding_channel": "authenticated_web_only_never_chat_or_mcp",
            "day_one_capabilities": [
                "create_order",
                "list_orders",
                "get_payment_status",
                "kitchen_view",
            ],
            "tools": _PUBLIC_MCP_TOOLS,
            "auth_model": "tool_arg_client_token_with_individual_revocation",
            "whatsapp_webhook_configured": whatsapp_webhook_configured,
        }
        return JSONResponse(status_code=200, content=payload)

    @router.api_route("/ficha", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def public_agent_card() -> HTMLResponse:
        content = (
            "<section class='tavi-card tavi-stack'>"
            "<span class='tavi-pill tavi-pill-verified'>Ficha oficial MCP</span>"
            "<h1 class='tavi-title'>TAVI · Coordinación de pedidos y anticipos CoDi</h1>"
            "<p class='tavi-lead'>Servicio no custodial para registrar pedidos, preparar "
            "solicitudes de anticipo y consultar estados verificados por rol. TAVI no custodia "
            "fondos ni realiza débitos automáticos; la aprobación de emisión ocurre en la web "
            "autenticada y el pago lo autoriza el cliente en su banco.</p>"
            "<dl class='tavi-kv'>"
            "<dt>Endpoint MCP</dt>"
            f"<dd><code>{html.escape(base)}/mcp</code></dd>"
            "<dt>Manifiesto JSON</dt>"
            f"<dd><code>{html.escape(base)}/.well-known/tavi-agent.json</code></dd>"
            "<dt>Autenticación MCP (MVP)</dt>"
            "<dd>Credencial <code>client_token</code> revocable por agente desde "
            "<code>/panel</code> (pasada como parámetro de herramienta; nunca por chat).</dd>"
            "</dl>"
            "</section>"
            "<section class='tavi-card tavi-stack'>"
            "<h2 class='tavi-h2'>Herramientas MCP permitidas (superficie cerrada)</h2>"
            "<ul class='tavi-list'>"
            "<li class='tavi-list-item'><code>create_order</code></li>"
            "<li class='tavi-list-item'><code>create_payment_request</code></li>"
            "<li class='tavi-list-item'><code>get_payment_status</code></li>"
            "<li class='tavi-list-item'><code>list_orders</code></li>"
            "</ul>"
            "<div class='tavi-btn-row'>"
            "<a class='tavi-btn tavi-btn-primary' href='/simulador'>Probar demo interactiva</a>"
            "<a class='tavi-btn tavi-btn-outline' href='/ejemplo'>Ver ejemplo rápido</a>"
            "</div>"
            "</section>"
        )
        body = render_page(
            title="TAVI · Ficha oficial para agentes",
            body_html=content,
            header_right_html="<a class='tavi-nav-pill' href='/'>Inicio</a>",
            footer_html=render_tagline_html(),
            og_image_path=og_image_url,
        )
        return HTMLResponse(content=body, status_code=200)

    @router.api_route("/privacidad", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def privacy_policy_page() -> HTMLResponse:
        content = (
            "<section class='tavi-card tavi-stack'>"
            "<span class='tavi-pill tavi-pill-verified'>Aviso de privacidad y seguridad</span>"
            "<h1 class='tavi-title'>Política de privacidad · TAVI (Early Beta)</h1>"
            "<p class='tavi-lead'>TAVI es una capa no custodial de coordinación de pedidos y "
            "verificación de anticipos CoDi® (vía Pey). Nunca custodiamos dinero, nunca "
            "pedimos contraseñas bancarias ni OTPs, y aplicamos minimización estricta de datos "
            "personales.</p>"
            "<ul class='tavi-list'>"
            "<li class='tavi-list-item'><strong>Teléfonos de WhatsApp:</strong> los enlaces "
            "de canal almacenan únicamente un hash criptográfico SHA-256 (sin guardar números "
            "telefónicos en texto plano en PostgreSQL).</li>"
            "<li class='tavi-list-item'><strong>CLABE y teléfonos pagadores:</strong> la CLABE "
            "de 18 dígitos solo se valida en memoria en la pantalla protegida "
            "<code>/onboarding-codi</code> y nunca se persiste en texto plano ni se envía a "
            "modelos de lenguaje. Los teléfonos pagadores de Push CoDi son efímeros en memoria "
            "en <code>/approve/{id}</code>.</li>"
            "<li class='tavi-list-item'><strong>Notas de voz efímeras:</strong> los audios de "
            "WhatsApp (máx. 5 MiB) se descargan solo en memoria RAM, se transcriben con "
            "<code>gemini-transcribe-1</code> (<code>store=false</code>), jamás se guardan en "
            "disco ni en PostgreSQL y pasan por las mismas guardias PII pre-LLM y no custodiales "
            "que el texto.</li>"
            "<li class='tavi-list-item'><strong>Memoria conversacional acotada y cuota anti-abuso:"
            "</strong> los turnos de WhatsApp se redactan de datos sensibles antes de guardarse, "
            "operan en ventana deslizante de 12 horas por comercio, aplican límites por "
            "remitente (hash) y pueden borrarse al instante escribiendo "
            "<code>reiniciar chat</code> o revocando el enlace.</li>"
            "<li class='tavi-list-item'><strong>Control y revocación:</strong> cada agente MCP "
            "o ayudante cuenta con credenciales independientes y revocables desde "
            "<code>/panel</code>.</li>"
            "</ul>"
            "<p class='tavi-note'>TAVI es un proyecto técnico independiente compatible con "
            "CoDi® (marca registrada de Banco de México) vía Pey. En el entorno Early Beta "
            "público las operaciones son sintéticas sin dinero real.</p>"
            "<div class='tavi-btn-row'>"
            "<a class='tavi-btn tavi-btn-primary' href='/'>Volver al inicio</a>"
            "<a class='tavi-btn tavi-btn-outline' href='/ficha'>Ver ficha MCP</a>"
            "</div>"
            "</section>"
        )
        body = render_page(
            title="TAVI · Aviso de privacidad",
            body_html=content,
            header_right_html="<a class='tavi-nav-pill' href='/'>Inicio</a>",
            footer_html=render_tagline_html(),
            og_image_path=og_image_url,
        )
        return HTMLResponse(content=body, status_code=200)

    @router.get("/whatsapp", response_class=RedirectResponse)
    def whatsapp_direct_redirect() -> RedirectResponse:
        if whatsapp_wa_me_url and whatsapp_wa_me_url.startswith("https://wa.me/"):
            return RedirectResponse(url=_wa_me_cta_href(whatsapp_wa_me_url), status_code=302)
        return RedirectResponse(url="/simulador", status_code=302)

    @router.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def landing_page() -> HTMLResponse:
        whatsapp_link = ""
        demo_note = "Demo web simplificada. Sin registro ni dinero real."
        if whatsapp_wa_me_url and whatsapp_wa_me_url.startswith("https://wa.me/"):
            whatsapp_link = (
                "<a class='tavi-btn tavi-btn-primary' "
                f"href='{html.escape(_wa_me_cta_href(whatsapp_wa_me_url), quote=True)}'>"
                f"{ICON_WHATSAPP} Empezar en WhatsApp</a>"
            )
            demo_note = (
                "Experiencia principal en WhatsApp (Early Beta sintética) o espejo web "
                "simplificado. Sin registro ni dinero real."
            )

        content = (
            "<section class='tavi-hero-grid'>"
            "<div class='tavi-hero-intro'>"
            "<h1 class='tavi-title'>Cobra con CoDi y organiza tu negocio "
            "desde el chat que ya usas</h1>"
            "<p class='tavi-lead'>Para microempresas y autoempleados en México (servicios de "
            "MXN 350 a MXN 6,000; anticipos desde MXN 150). Organiza citas, pedidos y saldos "
            "fiados por texto o nota de voz y cobra con 0% comisión CoDi (QR o Push) directo a "
            "tu banco — ahorrando 4.1% a 7.1% frente a links remotos, y desambiguando anticipos "
            "iguales para tu equipo sin compartir tu banca ni custodiar tu dinero.</p>"
            "<div class='tavi-hero-actions'>"
            f"{whatsapp_link}"
            "<a class='tavi-btn tavi-btn-primary' href='/demo?step=1'>Ver cómo funciona</a>"
            "<a class='tavi-btn tavi-btn-outline' href='/login'>Abrir panel y chat</a>"
            "</div>"
            "<div class='tavi-hero-channels'>"
            "<a class='tavi-hero-channel' href='/simulador'>"
            f"{ICON_WEB} Pruébalo en la web</a>"
            "</div>"
            f"<p class='tavi-note'>{demo_note}</p>"
            "</div>"
            "<div class='tavi-hero-stage'>"
            "<div class='tavi-hero-backdrop'>"
            "<img class='tavi-hero-photo' src='/static/hero-taller.webp' "
            "alt='Mostrador de negocio artesanal mexicano'/>"
            "</div>"
            "<div class='tavi-floating-proof' role='group' aria-labelledby='tavi-proof-title'>"
            "<div class='tavi-proof-heading'>"
            "<h2 id='tavi-proof-title'>Dos anticipos de MXN 350.00</h2>"
            "<span class='tavi-note tavi-m0'>Ejemplo ficticio</span>"
            "</div>"
            "<input class='tavi-role-radio' type='radio' name='tavi-role' "
            "id='tavi-role-owner' checked/>"
            "<input class='tavi-role-radio' type='radio' name='tavi-role' "
            "id='tavi-role-kitchen'/>"
            "<div class='tavi-role-tabs'>"
            "<label class='tavi-role-tab' for='tavi-role-owner'>Vista Dueña</label>"
            "<label class='tavi-role-tab' for='tavi-role-kitchen'>Vista Cocina</label>"
            "</div>"
            "<div class='tavi-view-owner'>"
            "<div class='tavi-proof-row'>"
            "<span><strong>A17 · Ana</strong><br>Pastel de chocolate</span>"
            "<span class='tavi-pill tavi-pill-verified'>Anticipo confirmado</span>"
            "</div>"
            "<div class='tavi-proof-row'>"
            "<span><strong>B18 · Luis</strong><br>Pastel de vainilla</span>"
            "<span class='tavi-pill tavi-pill-pending'>Esperando anticipo</span>"
            "</div>"
            "</div>"
            "<div class='tavi-view-kitchen'>"
            "<div class='tavi-proof-row'>"
            "<span><strong>A17</strong><br>Pastel de chocolate</span>"
            "<span class='tavi-pill tavi-pill-verified'>Listo para preparar</span>"
            "</div>"
            "<p class='tavi-note tavi-m0'>Tu equipo ve solo el pedido asignado y su estado.</p>"
            "</div>"
            "</div>"
            "</div>"
            "</section>"
            "<section class='tavi-stack'>"
            "<div class='tavi-section-head'>"
            "<h2 class='tavi-h2 tavi-m0'>Tus pedidos, clientes y cobros en lenguaje natural</h2>"
            "<p class='tavi-note tavi-m0'>En lugar de llenar formularios o perder cuentas entre "
            "capturas, escribes o envías una nota de voz en WhatsApp y TAVI mantiene cada pedido "
            "y saldo al centavo.</p>"
            "</div>"
            "<div class='tavi-prompt-grid'>"
            "<article class='tavi-prompt-card'>"
            "<p class='tavi-prompt-quote'>«Anótame a Fer mañana a las 11 para uñas de "
            "MXN 450, pídele MXN 150 de anticipo y dime cuánto debe de la chamarra»</p>"
            "<strong>Agenda citas, anticipos y saldos fiados en un mensaje</strong>"
            "<p class='tavi-note tavi-m0'>Cada pedido guarda un folio único para que dos "
            "personas nunca pisen los cambios del otro por error.</p>"
            "</article>"
            "<article class='tavi-prompt-card'>"
            "<p class='tavi-prompt-quote'>«¿Qué pedidos de mañana ya tienen anticipo "
            "confirmado y quién me debe esta quincena?»</p>"
            "<strong>Memoria operativa de cobranza, sin capturas perdidas</strong>"
            "<p class='tavi-note tavi-m0'>Responde preguntas de liquidez hoy sobre tus "
            "saldos reales al centavo — sin dashboards complejos ni hojas de cálculo.</p>"
            "</article>"
            "<article class='tavi-prompt-card'>"
            "<p class='tavi-prompt-quote'>«Prepara el cobro CoDi de Ana por MXN 350 y "
            "avisa a cocina en cuanto caiga»</p>"
            "<strong>Tú apruebas en 1 toque; tu equipo recibe luz verde real</strong>"
            "<p class='tavi-note tavi-m0'>El asistente prepara la solicitud y te entrega un "
            "enlace seguro. Al verificarse el abono en Pey, el pedido cambia solo a confirmado.</p>"
            "</article>"
            "</div>"
            "</section>"
            "<section class='tavi-stack'>"
            "<div class='tavi-section-head'>"
            "<h2 class='tavi-h2 tavi-m0'>Un mismo motor para cada negocio</h2>"
            "<p class='tavi-note tavi-m0'>Diseñado para microempresas de 1 a 5 personas donde "
            "un anticipo confirmado o un cobro en ruta evita pérdidas todos los días.</p>"
            "</div>"
            "<div class='tavi-personas-grid'>"
            "<article class='tavi-persona-card'>"
            "<span class='tavi-persona-tag'>Autoempleados y citas</span>"
            "<strong>Estudios de uñas, pestañas y venta social</strong>"
            "<p class='tavi-note tavi-m0'>Blinda citas de 90 minutos con anticipo CoDi contra "
            "cancelaciones, despersonaliza el cobro de ropa fiada en quincena y ahorra frente "
            "a links con 5% a 7% de comisión.</p>"
            "<a class='tavi-persona-link' href='/simulador'>"
            "Probar en el recorrido interactivo →</a>"
            "</article>"
            "<article class='tavi-persona-card'>"
            "<span class='tavi-persona-tag'>Repostería, florerías y encargos</span>"
            "<strong>Dos anticipos iguales, cero dudas ni comprobantes editados</strong>"
            "<p class='tavi-note tavi-m0'>Si Ana y Luis depositan MXN 350.00 el mismo día, "
            "el webhook verificado de Pey libera solo el pedido pagado y avisa a tu ayudante "
            "sin compartir acceso bancario.</p>"
            "<a class='tavi-persona-link' href='/demo?caso=reposteria'>Ver caso repostería →</a>"
            "</article>"
            "<article class='tavi-persona-card'>"
            "<span class='tavi-persona-tag'>Oficios móviles y talleres</span>"
            "<strong>Técnicos de aire acondicionado, plomería y talleres (1 a 5 personas)</strong>"
            "<p class='tavi-note tavi-m0'>Tu cuadrilla cobra en domicilio directo a la cuenta "
            "del dueño sin cargar efectivo ni comprar terminales; 0% comisión CoDi en tickets "
            "de MXN 800 a MXN 4,000.</p>"
            "<a class='tavi-persona-link' href='/demo?caso=servicios'>Ver caso servicios →</a>"
            "</article>"
            "<article class='tavi-persona-card'>"
            "<span class='tavi-persona-tag'>Profesionistas independientes</span>"
            "<strong>Psicólogos, fisioterapeutas y consultorios (RESICO)</strong>"
            "<p class='tavi-note tavi-m0'>Cobros electrónicos deducibles para tus pacientes, "
            "recordatorios de citas sin confirmar y resúmenes conciliados desde tu agente de "
            "IA vía MCP.</p>"
            "<div class='tavi-persona-links'>"
            "<a class='tavi-persona-link' href='/login'>Probar en panel y chat real →</a>"
            "<a class='tavi-persona-link' href='/demo?caso=estudio'>Ver relevo de equipo →</a>"
            "</div>"
            "</article>"
            "</div>"
            "</section>"
            "<section class='tavi-stack'>"
            "<div class='tavi-section-head'>"
            "<h2 class='tavi-h2 tavi-m0'>Por qué tu negocio se queda en TAVI</h2>"
            "<p class='tavi-note tavi-m0'>No te encierra en una app cerrada: el estado real de "
            "tu negocio vive en un solo lugar y puede conectarse con tu agente vía MCP.</p>"
            "</div>"
            "<div class='tavi-story-grid'>"
            "<article class='tavi-story-step'>"
            "<strong>Puente activo desde el Día 1</strong>"
            "<p class='tavi-note tavi-m0'>Mientras Banxico activa tu CLABE en CoDi (1 a 5 días "
            "hábiles desde el <a href='/onboarding-codi'>alta rápida CoDi</a>), hoy mismo "
            "gestionas citas y pedidos, pruebas un cobro real de MXN 0.01 y recibes seguimiento "
            "automático hasta activar cobros conciliados.</p>"
            "</article>"
            "<article class='tavi-story-step'>"
            "<strong>Funciona con tu agente vía MCP</strong>"
            "<p class='tavi-note tavi-m0'>TAVI expone un servidor MCP estándar (4 herramientas "
            "cerradas) para clientes compatibles como Claude Code o Codex, con revocación "
            "individual desde tu panel. Catálogos cerrados como Alter o Muse exigen conector "
            "verificado.</p>"
            "</article>"
            "<article class='tavi-story-step'>"
            "<strong>No custodial y 0% comisión CoDi (QR y Push)</strong>"
            "<p class='tavi-note tavi-m0'>Ningún modelo de IA mueve dinero ni autoaprueba QRs ni "
            "envíos Push. Tu CLABE nunca pasa por el chat y cada abono se verifica directo con "
            "Pey vía Standard Webhooks.</p>"
            "</article>"
            "</div>"
            "</section>"
            "<section class='tavi-stack'>"
            "<h2 class='tavi-h2 tavi-m0'>Comercio, CoDi y regulación en México · 2026</h2>"
            "<div class='tavi-stats-grid-4'>"
            "<article class='tavi-stat-card'>"
            "<span class='tavi-stat-num'>95.4%</span>"
            "<strong>son microempresas (87.6% de 0 a 5 personas) y 73.9% opera sin sistema "
            "contable</strong>"
            "<span class='tavi-stat-source'>El uso de sistemas contables en microempresas cayó "
            "a la mitad entre 2018 y 2023. "
            "<a href='https://www.inegi.org.mx/contenidos/programas/ce/2024/doc/"
            "ro_infsc_ce24.pdf' target='_blank' rel='noopener'>"
            "INEGI, Censos Económicos 2024</a> y DENUE 05/2026.</span>"
            "</article>"
            "<article class='tavi-stat-card'>"
            "<span class='tavi-stat-num'>97.3%</span>"
            "<strong>de los 104.9 millones de internautas usa smartphone (90.6% mensajería), "
            "frente a 25.4% de negocios con computadora</strong>"
            "<span class='tavi-stat-source'>La brecha digital administrativa convierte al chat "
            "en el escritorio real del negocio. "
            "<a href='https://www.inegi.org.mx/contenidos/saladeprensa/boletines/2025/ce/"
            "CE2024_def.pdf' target='_blank' rel='noopener'>"
            "INEGI, ENDUTIH 2025 y CE 2024</a>.</span>"
            "</article>"
            "<article class='tavi-stat-card'>"
            "<span class='tavi-stat-num'>23.2M → 2.6M</span>"
            "<strong>cuentas validadas en CoDi, pero solo ~11% ha ejecutado al menos un "
            "pago</strong>"
            "<span class='tavi-stat-source'>El cuello de botella ya no es el riel bancario, "
            "sino la capa operativa post-QR que concilia quién pagó. Banxico (jul 2026) y "
            "<a href='https://www.cnbv.gob.mx/Inclusi%C3%B3n/Documents/"
            "Panorama_2026_Version_Accesible.pdf' target='_blank' rel='noopener'>"
            "CNBV, PAIF 2026</a>.</span>"
            "</article>"
            "<article class='tavi-stat-card'>"
            "<span class='tavi-stat-num'>14 dic 2026</span>"
            "<strong>entra el botón unificado SPEI/CoDi/DiMo (máx. 4 pasos, incluido Nu), "
            "tope de 6,000 UDIs y cuenta Nivel 2 Bis sin RFC</strong>"
            "<span class='tavi-stat-source'>Ventana regulatoria que destraba cobros remotos "
            "y oficios sin comisiones de terminal. "
            "<a href='https://www.banxico.org.mx/marco-normativo/normativa-emitida-por-el-"
            "banco-de-mexico/circular-14-2017/%7B7D40F0A1-70F8-74D8-8F82-D96401557147%7D.pdf' "
            "target='_blank' rel='noopener'>"
            "Banxico, Circulares 9/2026, 2/2025 y 11/2026</a>.</span>"
            "</article>"
            "</div>"
            "</section>"
        )
        footer = (
            f"{render_tagline_html()}"
            "<p class='tavi-m0'>TAVI coordina pedidos y anticipos CoDi sin custodiar tu dinero.</p>"
            "<nav class='tavi-footer-links' aria-label='Recursos de TAVI'>"
            "<a href='/ejemplo'>Ver ejemplo sin conversación</a>"
            "<a href='/ficha'>Ficha técnica MCP</a>"
            "<a href='/evidencia'>Evidencia formal (TLA+/TLC)</a>"
            "<a href='/onboarding-codi'>Alta rápida CoDi</a>"
            "<a href='/privacidad'>Privacidad</a>"
            "</nav>"
        )
        body = render_page(
            title="TAVI · Pedidos y anticipos CoDi",
            body_html=content,
            header_right_html="<a class='tavi-nav-pill' href='/login'>Iniciar sesión</a>",
            footer_html=footer,
            wide=True,
            og_image_path=og_image_url,
        )
        return HTMLResponse(content=body, status_code=200)

    @router.api_route("/evidencia", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def formal_evidence_page() -> HTMLResponse:
        content = (
            "<section class='tavi-card tavi-stack'>"
            "<span class='tavi-pill tavi-pill-verified'>TLA+/TLC · 0 errores</span>"
            "<h1 class='tavi-title'>Evidencia formal de concurrencia y límites</h1>"
            "<p class='tavi-lead'>Con dos clientes autorizados y hasta tres revisiones del "
            "mismo pedido, TLC 2.19 exploró <strong>5,333 estados generados</strong> y "
            "<strong>2,448 estados distintos</strong> (profundidad 15, cola vacía) con "
            "cero violaciones en las cuatro propiedades de seguridad.</p>"
            "<table class='tavi-table'>"
            "<thead><tr><th>Propiedad</th><th>Garantía observable</th></tr></thead>"
            "<tbody>"
            "<tr><td><code>NoLostEdit</code></td><td>Toda edición aceptada parte de la revisión "
            "vigente; una lectura obsoleta recibe conflicto <code>409</code> antes de pisar "
            "datos.</td></tr>"
            "<tr><td><code>RevocationRespected</code></td><td>Al revocar un cliente, sus "
            "escrituras futuras se rechazan mientras el otro cliente autorizado mantiene "
            "continuidad.</td></tr>"
            "<tr><td><code>CurrentConsent</code></td><td>Cualquier cambio de versión invalida "
            "automáticamente una aprobación previa de la dueña.</td></tr>"
            "<tr><td><code>OneIntentPerRevision</code></td><td>La reserva previa a red "
            "(<code>reserved → in_flight</code>) ocurre a lo sumo una vez por versión "
            "aprobada.</td></tr>"
            "</tbody></table>"
            "</section>"
            "<section class='tavi-card tavi-stack'>"
            "<h2 class='tavi-h2'>El contraejemplo en lenguaje simple</h2>"
            "<p class='tavi-m0'>La dueña y su ayudante abren el pedido en versión 1. La dueña "
            "cambia la entrega al sábado (versión 2). El ayudante sigue viendo la versión 1 y "
            "añade una nota: sin el control <code>If-Match</code> de revisión, su guardado "
            "devolvería accidentalmente la entrega al viernes. Al retirar cualquiera de las "
            "tres reglas en copias de control, TLC halló un contraejemplo en 3 pasos.</p>"
            "</section>"
            "<section class='tavi-card tavi-stack'>"
            "<h2 class='tavi-h2'>6 contratos mecánicos en CI (import-linter)</h2>"
            "<ul class='tavi-list'>"
            "<li class='tavi-list-item'><strong>Aislamiento MCP:</strong> <code>tavi.mcp</code> "
            "no puede importar credenciales Pey, BD ni clientes HTTP.</li>"
            "<li class='tavi-list-item'><strong>Aislamiento del canal de chat:</strong> "
            "<code>tavi.whatsapp</code> no puede importar emisión ni conciliación Pey.</li>"
            "<li class='tavi-list-item'><strong>Aislamiento de cocina y dominio puro:</strong> "
            "la vista de cocina y el dominio no acceden a secretos ni I/O externo.</li>"
            "</ul>"
            "</section>"
            "<section class='tavi-card tavi-stack'>"
            "<span class='tavi-pill tavi-pill-verified'>"
            "163 pruebas PG17 · Piloto Pey · TAVI-Simula</span>"
            "<h2 class='tavi-h2'>"
            "Verificación productiva, suite automatizada y evaluación sintética</h2>"
            "<ul class='tavi-list'>"
            "<li class='tavi-list-item'><strong>Piloto productivo con Pey "
            "(12-13 dic 2026):</strong> "
            "QR CoDi de <code>MXN 0.01</code> <strong>liquidado E2E</strong> (<code>POST /codi/qr "
            "201</code>, <code>GET /transaction/{id} 200</code>, webhook <code>200</code>, "
            "alerta automática en WhatsApp y liberación de <code>A17</code> en "
            "<code>/cocina</code> "
            "con <code>B18</code> pendiente), más envío API Push CoDi verificado "
            "(<code>POST /codi/pn 200</code>).</li>"
            "<li class='tavi-list-item'><strong>Suite offline reproducible:</strong> "
            "<code>163</code> pruebas sobre PostgreSQL 17 efímero sin red ni dinero real, "
            "<code>mypy --strict</code> y <code>6/6</code> contratos "
            "<code>import-linter</code>.</li>"
            "<li class='tavi-list-item'><strong>TAVI-Simula (basado en <em>Simula</em>, "
            "<code>arXiv:2603.29791</code>):</strong> <code>24/24</code> (<code>100%</code>) en "
            "<code>discovery_v2</code> y <code>12/12</code> (<code>100%</code>, "
            "<code>IC95 Wilson: 75.7%-100.0%</code>) en <code>holdout_v2</code> congelado sobre "
            "verticales DENUE inéditas (<code>docs/EVALUACION_SIMULA.md</code>).</li>"
            "</ul>"
            "</section>"
            "<section class='tavi-card tavi-stack'>"
            "<span class='tavi-pill tavi-pill-verified'>13 rondas · 707 páginas</span>"
            "<h2 class='tavi-h2'>Evidencia empírica de mercado y regulación (diciembre 2026)</h2>"
            "<p class='tavi-m0'>Cada decisión de diseño y experiencia de TAVI surge de un "
            "proceso de falsación previa con fuentes primarias (INEGI CE 2024, DENUE 05/2026, "
            "ENDUTIH 2025, CNBV PAIF 2026 y Circulares 9/2026, 2/2025 y 11/2026 de Banxico), "
            "documentado en <code>docs/INVESTIGACION_Y_DECISIONES.md</code>:</p>"
            "<ul class='tavi-list'>"
            "<li class='tavi-list-item'><strong>Zona Dulce (MXN 350 a MXN 6,000 de valor total; "
            "anticipos desde MXN 150-250):</strong> ahorro de 4.1% a 7.1% frente a links de pago "
            "remotos (0% CoDi), descartando explícitamente mostrador menor a MXN 150 y "
            "distribuidoras de 6 a 50 empleados (85.7% ya opera con software contable).</li>"
            "<li class='tavi-list-item'><strong>Contrapunto empírico (SPEI manual 0%):</strong> "
            "para un autoempleado con pocos cobros al mes, SPEI manual ya es gratuito; TAVI "
            "apunta al punto donde SPEI manual se rompe (anticipos iguales, ayudante sin acceso "
            "bancario y comprobantes editados), sujeto a validación de retención en campo.</li>"
            "<li class='tavi-list-item'><strong>Clúster Ganador (6 verticales micro):</strong> "
            "uñas y venta social (26/30), repostería con ayudante (26/30), florerías por "
            "WhatsApp (26/30), técnicos móviles de aire acondicionado y plomería (26/30), "
            "fisioterapeutas y psicólogos en RESICO (24/30) y estética canina (24/30).</li>"
            "<li class='tavi-list-item'><strong>Ventana del 14 de diciembre de 2026:</strong> "
            "Circular 9/2026 (botón unificado SPEI/CoDi/DiMo de máximo 4 pasos, incluido Nu), "
            "tope de 6,000 UDIs y cuenta Nivel 2 Bis sin RFC.</li>"
            "</ul>"
            "</section>"
            "<section class='tavi-card tavi-stack'>"
            "<h2 class='tavi-h2'>Límites conocidos del MVP y próximos retos (Fase 2)</h2>"
            "<ul class='tavi-list'>"
            "<li class='tavi-list-item'><strong>Pooling de BD:</strong> hoy abre conexión por "
            "transacción; &gt;25-30 solicitudes concurrentes requieren <code>psycopg_pool</code> "
            "/ <code>PgBouncer</code> y RLS por <code>shop_id</code>.</li>"
            "<li class='tavi-list-item'><strong>Alertas de WhatsApp tras reinicio y webhook "
            "asíncrono:</strong> persistir destinos cifrados con AEAD (TTL 24 h) y procesar "
            "turnos LLM en cola tras devolver <code>200 OK</code> inmediato a Meta.</li>"
            "<li class='tavi-list-item'><strong>MCP y cobertura:</strong> migrar "
            "<code>client_token</code> a cabecera ASGI <code>Authorization: Bearer</code>, "
            "escalar <code>TAVI-Simula</code> a <code>N &gt;= 500</code> y añadir "
            "<code>update_order</code> / <code>cancel_order</code>.</li>"
            "</ul>"
            "<div class='tavi-btn-row'>"
            "<a class='tavi-btn tavi-btn-primary' href='/simulador'>"
            "Probar las 6 verticales en el simulador</a>"
            "<a class='tavi-btn tavi-btn-outline' href='/login'>Probar en PostgreSQL real</a>"
            "<a class='tavi-btn tavi-btn-outline' href='/'>Volver al inicio</a>"
            "</div>"
            "</section>"
        )
        body = render_page(
            title="TAVI · Evidencia formal TLC y contratos",
            body_html=content,
            header_right_html="<a class='tavi-nav-pill' href='/'>Inicio</a>",
            footer_html=render_tagline_html(),
            og_image_path=og_image_url,
        )
        return HTMLResponse(content=body, status_code=200)

    @router.get("/demo", response_class=HTMLResponse)
    def interactive_demo_page(
        step: int = Query(default=1, ge=1, le=5),
        caso: str = Query(default="reposteria"),
    ) -> HTMLResponse:
        sc = _DEMO_SCENARIOS.get(caso.strip().lower(), _DEMO_SCENARIOS["reposteria"])
        qr_demo_uri = render_qr_data_uri(sc.qr_payload)
        steps_content: dict[int, tuple[str, str]] = {
            1: (
                f"Paso 1 · Dos pedidos con el mismo anticipo ({sc.deposit_mxn})",
                f"<p>{html.escape(sc.business_label)} tiene dos encargos abiertos por el mismo "
                "importe:</p>"
                "<ul class='tavi-list'>"
                "<li class='tavi-list-item is-pending'>"
                "<div class='tavi-row-between'>"
                f"<strong>{html.escape(sc.ref_a)} · {html.escape(sc.alias_a)}</strong>"
                "<span class='tavi-pill tavi-pill-pending'>Esperando anticipo</span>"
                "</div>"
                f"<span>{html.escape(sc.product_a)} · Total "
                f"<span class='tavi-amount'>{html.escape(sc.total_mxn)}</span> · Anticipo "
                f"<span class='tavi-amount'>{html.escape(sc.deposit_mxn)}</span></span>"
                "</li>"
                "<li class='tavi-list-item is-pending'>"
                "<div class='tavi-row-between'>"
                f"<strong>{html.escape(sc.ref_b)} · {html.escape(sc.alias_b)}</strong>"
                "<span class='tavi-pill tavi-pill-pending'>Esperando anticipo</span>"
                "</div>"
                f"<span>{html.escape(sc.product_b)} · Total "
                f"<span class='tavi-amount'>{html.escape(sc.total_mxn)}</span> · Anticipo "
                f"<span class='tavi-amount'>{html.escape(sc.deposit_mxn)}</span></span>"
                "</li>"
                "</ul>",
            ),
            2: (
                "Paso 2 · El agente prepara la solicitud vía MCP (sin poder autoaprobar)",
                f"<p>La dueña escribe en su chat: {html.escape(sc.owner_prompt)}. "
                "El agente invoca <code>create_payment_request</code> y devuelve un enlace seguro "
                "para aprobación humana en el teléfono.</p>",
            ),
            3: (
                "Paso 3 · Aprobación humana con CSRF y QR CoDi escaneable",
                f"<p>La dueña revisa pedido {html.escape(sc.ref_a)}, importe "
                f"<strong class='tavi-amount'>{html.escape(sc.deposit_mxn)}</strong> y destino "
                "enmascarado <code>Cuenta ****1234</code>, y aprueba la emisión:</p>"
                "<div class='tavi-qr-box'>"
                f"<img src='{qr_demo_uri}' alt='QR CoDi de ejemplo sintético' "
                "width='220' height='220'/>"
                "<span class='tavi-pill tavi-pill-pending'>Esperando anticipo</span>"
                "<p class='tavi-m0'><strong>Ahora sí ya puedes compartir este código QR con tu "
                "cliente.</strong> El pagador autoriza directamente en su banco.</p>"
                "</div>",
            ),
            4: (
                "Paso 4 · Abono verificado por Pey y control de excepciones",
                "<p>TAVI verifica la firma Standard Webhooks en bytes crudos y coteja la "
                "transacción en Pey:</p>"
                "<ul class='tavi-list'>"
                "<li class='tavi-list-item'>"
                "<div class='tavi-row-between'>"
                f"<strong>{html.escape(sc.ref_a)} · {html.escape(sc.alias_a)}</strong>"
                f"<span class='tavi-pill tavi-pill-verified'>{html.escape(sc.ready_label)}</span>"
                "</div>"
                f"<span>Anticipo <span class='tavi-amount'>{html.escape(sc.deposit_mxn)}</span> "
                f"aplicado · Saldo "
                f"<span class='tavi-amount'>{html.escape(sc.balance_after_a)}</span></span>"
                "</li>"
                "<li class='tavi-list-item is-pending'>"
                "<div class='tavi-row-between'>"
                f"<strong>{html.escape(sc.ref_b)} · {html.escape(sc.alias_b)}</strong>"
                "<span class='tavi-pill tavi-pill-pending'>Esperando anticipo</span>"
                "</div>"
                "<span>Anticipo <span class='tavi-amount'>MXN 0.00</span> · Saldo "
                f"<span class='tavi-amount'>{html.escape(sc.total_mxn)}</span></span>"
                "</li>"
                "<li class='tavi-list-item'>"
                "<div class='tavi-row-between'>"
                "<strong>Segundo pago al mismo QR</strong>"
                "<span class='tavi-pill tavi-pill-review'>En revisión</span>"
                "</div>"
                "<span>Preservado para conciliación sin liberar otro pedido.</span>"
                "</li>"
                "</ul>",
            ),
            5: (
                f"Paso 5 · Vistas por rol (Dueña vs {sc.ops_role_label}) y continuidad",
                f"<p>{html.escape(sc.ops_role_label)} consulta desde su propia sesión con "
                f"proyección cerrada (sin alias «{html.escape(sc.alias_a)}» ni datos "
                "bancarios):</p>"
                "<ul class='tavi-list'>"
                "<li class='tavi-list-item'>"
                "<div class='tavi-row-between'>"
                f"<span class='tavi-kitchen-code'>{html.escape(sc.ref_a)}</span>"
                f"<span class='tavi-pill tavi-pill-verified'>{html.escape(sc.ready_label)}</span>"
                "</div>"
                f"<span>{html.escape(sc.product_a)}</span>"
                "</li>"
                "</ul>"
                "<p>Si la dueña revoca el agente de su teléfono, conserva continuidad desde otro "
                "cliente autorizado sin perder historial.</p>",
            ),
        }
        title, content_html = steps_content[step]
        case_tabs = "".join(
            f"<span class='tavi-step is-active'>{html.escape(item.tab_label)}</span>"
            if item.slug == sc.slug
            else f"<a class='tavi-step' href='/demo?step={step}&caso={item.slug}'>"
            f"{html.escape(item.tab_label)}</a>"
            for item in _DEMO_SCENARIOS.values()
        )
        nav_links = "".join(
            f"<span class='tavi-step is-active'>Paso {i}</span>"
            if i == step
            else f"<a class='tavi-step' href='/demo?step={i}&caso={sc.slug}'>Paso {i}</a>"
            for i in range(1, 6)
        )
        next_block = (
            f"<a class='tavi-btn tavi-btn-primary' href='/demo?step={step + 1}&caso={sc.slug}'>"
            f"Siguiente: Paso {step + 1} →</a>"
            if step < 5
            else "<div class='tavi-btn-row'>"
            "<a class='tavi-btn tavi-btn-primary' href='/login'>Probar entorno de evaluación</a>"
            "<a class='tavi-btn tavi-btn-outline' href='/'>Volver al inicio</a>"
            "</div>"
        )
        content = (
            "<div class='tavi-banner'><strong>Ejemplo interactivo · datos sintéticos</strong> "
            "(sin cobros reales ni permisos de emisión)</div>"
            "<a class='tavi-btn tavi-btn-primary' href='/simulador'>"
            "Abrir simulador interactivo tipo chat →</a>"
            f"<nav class='tavi-steps' aria-label='Escenario de negocio'>{case_tabs}</nav>"
            f"<nav class='tavi-steps' aria-label='Pasos del flujo'>{nav_links}</nav>"
            "<section class='tavi-card tavi-stack'>"
            f"<h1 class='tavi-title'>{html.escape(title)}</h1>"
            f"{content_html}"
            "</section>"
            f"{next_block}"
        )
        body = render_page(
            title=f"TAVI · Demo interactiva · Paso {step}",
            body_html=content,
            header_right_html="<a class='tavi-nav-pill' href='/'>Inicio</a>",
            footer_html=render_tagline_html(),
            og_image_path=og_image_url,
        )
        return HTMLResponse(content=body, status_code=200)

    @router.get("/ejemplo", response_class=HTMLResponse)
    def public_example_page() -> HTMLResponse:
        cards: list[str] = []
        for item in to_public_example_orders():
            is_ready = bool(item["ready_to_prepare"])
            estado = "Listo para preparar" if is_ready else "Esperando anticipo"
            pill_cls = "tavi-pill-verified" if is_ready else "tavi-pill-pending"
            item_cls = "tavi-list-item" if is_ready else "tavi-list-item is-pending"
            cards.append(
                f"<article class='{item_cls}'>"
                "<div class='tavi-row-between'>"
                f"<h2 class='tavi-h2 tavi-m0'>{html.escape(str(item['reference']))} · "
                f"{html.escape(str(item['product']))}</h2>"
                f"<span class='tavi-pill {pill_cls}'>{estado}</span>"
                "</div>"
                f"<p class='tavi-m0'>Anticipo: <span class='tavi-amount'>"
                f"{html.escape(str(item['deposit_mxn']))}</span> · Saldo: "
                f"<span class='tavi-amount'>{html.escape(str(item['remaining_mxn']))}</span></p>"
                "</article>"
            )
        content = (
            "<div class='tavi-banner'><strong>Ejemplo · datos sintéticos</strong> "
            "(vista pública aislada sin permisos de cobro ni emisión)</div>"
            "<h1 class='tavi-title'>¿Qué pastel puedo empezar?</h1>"
            "<div class='tavi-stack'>" + "".join(cards) + "</div>"
            "<a class='tavi-btn tavi-btn-primary' href='/simulador'>"
            "Abrir simulador interactivo →</a>"
        )
        body = render_page(
            title="TAVI · Ejemplo · datos sintéticos",
            body_html=content,
            header_right_html="<a class='tavi-nav-pill' href='/'>Inicio</a>",
            footer_html=render_tagline_html(),
            og_image_path=og_image_url,
        )
        return HTMLResponse(content=body, status_code=200)

    @router.get("/panel", response_class=HTMLResponse, response_model=None)
    def owner_panel(
        request: Request,
        msg: str = Query(default=""),
        err: str = Query(default=""),
    ) -> HTMLResponse | RedirectResponse:
        try:
            actor, csrf_token = authenticate_bearer_or_web(
                request,
                identity,
                require_web_session=True,
                require_csrf=False,
            )
        except UnauthorizedError:
            draft_ref = identity.save_pending_login_draft(
                order_id=None,
                shop_id=None,
                payload={"redirect_to": "/panel"},
            )
            return RedirectResponse(url=f"/login?draft_ref={draft_ref}", status_code=303)

        if actor.role != "owner":
            raise ForbiddenError("Only owners can view the business panel")

        csrf_val = csrf_token or ""
        escaped_csrf = html.escape(csrf_val, quote=True)
        order_list = orders.list_orders(actor=actor, limit=50, offset=0)
        clients = identity.list_shop_clients(actor=actor)
        members = identity.list_shop_members(actor=actor)

        banner_html = ""
        notice = _PANEL_MESSAGES.get(msg.strip())
        err_notice = _PANEL_ERRORS.get(err.strip())
        if err_notice is not None:
            banner_html = f"<div class='tavi-alert-err'>{html.escape(err_notice)}</div>"
        elif notice is not None:
            banner_html = f"<div class='tavi-alert-ok'>{html.escape(notice)}</div>"

        order_rows: list[str] = []
        for o in order_list:
            oid = str(o["order_id"])
            rev = int(o["revision"])
            is_ready = bool(o["ready_to_prepare"])
            review_status = str(o.get("review_status", "none"))
            remaining_cents = int(o["remaining_order_balance_cents"])
            delivery_date_val = o.get("delivery_date")
            delivery_part = (
                f" · Entrega {html.escape(str(delivery_date_val))}" if delivery_date_val else ""
            )
            req_idem = f"web_req_{uuid.uuid4().hex[:16]}"
            encoded_oid = html.escape(quote(oid, safe=""), quote=True)
            action_html = ""
            if not is_ready:
                action_html = (
                    f"<form class='tavi-inline-form' method='post' "
                    f"action='/panel/orders/{encoded_oid}/request'>"
                    f"<input type='hidden' name='csrf_token' value='{escaped_csrf}'/>"
                    f"<input type='hidden' name='order_revision' value='{rev}'/>"
                    "<input type='hidden' name='purpose' value='deposit'/>"
                    f"<input type='hidden' name='idempotency_key' "
                    f"value='{html.escape(req_idem, quote=True)}'/>"
                    "<button class='tavi-btn tavi-btn-primary tavi-btn-sm' type='submit'>"
                    "Preparar cobro CoDi</button>"
                    "</form>"
                )
            elif remaining_cents > 0:
                bal_mxn = cents_to_mxn_decimal(remaining_cents)
                action_html = (
                    f"<form class='tavi-inline-form' method='post' "
                    f"action='/panel/orders/{encoded_oid}/request'>"
                    f"<input type='hidden' name='csrf_token' value='{escaped_csrf}'/>"
                    f"<input type='hidden' name='order_revision' value='{rev}'/>"
                    "<input type='hidden' name='purpose' value='balance'/>"
                    f"<input type='hidden' name='idempotency_key' "
                    f"value='{html.escape(req_idem, quote=True)}'/>"
                    "<button class='tavi-btn tavi-btn-outline tavi-btn-sm' type='submit'>"
                    f"Preparar cobro de saldo (MXN {bal_mxn})</button>"
                    "</form>"
                )
            if review_status != "none":
                pill_cls = "tavi-pill-review"
                pill_lbl = "En revisión"
            elif is_ready:
                pill_cls = "tavi-pill-verified"
                pill_lbl = "Listo para preparar"
            else:
                pill_cls = "tavi-pill-pending"
                pill_lbl = "Esperando anticipo"
            order_rows.append(
                f"<li class='tavi-list-item{'' if is_ready else ' is-pending'}'>"
                "<div class='tavi-row-between'>"
                f"<strong>{html.escape(str(o['reference']))} · "
                f"{html.escape(str(o['customer_alias']))}</strong>"
                f"<span class='tavi-pill {pill_cls}'>{pill_lbl}</span>"
                "</div>"
                f"<span>{html.escape(str(o['product']))}{delivery_part} · "
                f"Anticipo <span class='tavi-amount'>MXN "
                f"{cents_to_mxn_decimal(int(o['deposit_cents']))}</span> · "
                f"Saldo <span class='tavi-amount'>MXN "
                f"{cents_to_mxn_decimal(remaining_cents)}</span></span>"
                f"{action_html}"
                "</li>"
            )

        client_rows: list[str] = []
        for c in clients:
            cid = str(c["client_id"])
            c_status = str(c["status"])
            revoke_html = ""
            if c_status == "active":
                encoded_cid = html.escape(quote(cid, safe=""), quote=True)
                revoke_html = (
                    f"<form class='tavi-inline-form' method='post' "
                    f"action='/panel/clients/{encoded_cid}/revoke'>"
                    f"<input type='hidden' name='csrf_token' value='{escaped_csrf}'/>"
                    "<button class='tavi-btn tavi-btn-danger tavi-btn-sm' type='submit'>"
                    "Revocar</button>"
                    "</form>"
                )
            client_rows.append(
                "<li class='tavi-list-item'>"
                "<div class='tavi-row-between'>"
                f"<strong>{html.escape(str(c['client_name']))}</strong>"
                f"<span class='tavi-pill tavi-pill-pending'>{html.escape(c_status)}</span>"
                "</div>"
                f"<span>Permisos: <code>{html.escape(', '.join(c['scopes']))}</code></span>"
                f"{revoke_html}"
                "</li>"
            )

        create_idem = f"web_ord_{uuid.uuid4().hex[:16]}"
        create_form_html = (
            "<section class='tavi-card tavi-stack'>"
            "<h2 class='tavi-h2 tavi-m0'>Registrar nuevo pedido</h2>"
            "<form class='tavi-form-grid' method='post' action='/panel/orders'>"
            f"<input type='hidden' name='csrf_token' value='{escaped_csrf}'/>"
            f"<input type='hidden' name='idempotency_key' value='{create_idem}'/>"
            "<label class='tavi-field'>Referencia"
            "<input class='tavi-input' name='reference' required maxlength='32' "
            "placeholder='C21'/></label>"
            "<label class='tavi-field'>Alias del cliente (opcional)"
            "<input class='tavi-input' name='customer_alias' maxlength='64' "
            "placeholder='Sofia'/></label>"
            "<label class='tavi-field tavi-field-full'>Producto o servicio"
            "<input class='tavi-input' name='product' required maxlength='120' "
            "placeholder='Pastel de tres leches'/></label>"
            "<label class='tavi-field'>Total (MXN)"
            "<input class='tavi-input tavi-amount' name='total_mxn' required "
            "placeholder='900.00'/></label>"
            "<label class='tavi-field'>Anticipo solicitado (MXN)"
            "<input class='tavi-input tavi-amount' name='deposit_mxn' required "
            "placeholder='450.00'/></label>"
            "<label class='tavi-field tavi-field-full'>Fecha de entrega (opcional)"
            "<input class='tavi-input' name='delivery_date' maxlength='32' "
            "placeholder='2026-12-12'/></label>"
            "<div class='tavi-field-full'>"
            "<button class='tavi-btn tavi-btn-primary' type='submit'>Registrar pedido</button>"
            "</div>"
            "</form>"
            "</section>"
        )

        helper_rows: list[str] = []
        for m in members:
            if m["role"] == "owner":
                continue
            mid = str(m["person_id"])
            m_status = str(m["status"])
            offboard_html = ""
            if m_status == "active":
                encoded_mid = html.escape(quote(mid, safe=""), quote=True)
                offboard_html = (
                    f"<form class='tavi-inline-form' method='post' "
                    f"action='/panel/members/{encoded_mid}/offboard'>"
                    f"<input type='hidden' name='csrf_token' value='{escaped_csrf}'/>"
                    "<button class='tavi-btn tavi-btn-danger tavi-btn-sm' type='submit'>"
                    "Dar de baja</button>"
                    "</form>"
                )
            helper_rows.append(
                "<li class='tavi-list-item'>"
                "<div class='tavi-row-between'>"
                f"<strong>{html.escape(str(m['display_name']))}</strong>"
                f"<span class='tavi-pill tavi-pill-pending'>Rol: Cocina / Equipo · "
                f"{html.escape(m_status)}</span>"
                "</div>"
                "<span>Solo ve pedidos asignados y estado verificado (cero datos bancarios)."
                "</span>"
                f"{offboard_html}"
                "</li>"
            )

        assign_options = ["<option value=''>Sin asignar pedido inicial</option>"]
        for o in order_list:
            assign_options.append(
                f"<option value='{html.escape(str(o['order_id']), quote=True)}'>"
                f"{html.escape(str(o['reference']))} · {html.escape(str(o['product']))}</option>"
            )

        helper_form_html = (
            "<section class='tavi-card tavi-stack'>"
            "<h2 class='tavi-h2 tavi-m0'>Equipo y ayudantes (rol solo lectura)</h2>"
            "<p class='tavi-note tavi-m0'>Agrega a tu ayudante de cocina o cuadrilla para que "
            "vea solo sus pedidos asignados en /cocina sin acceder a tu banco ni a saldos.</p>"
            f"<ul class='tavi-list'>{''.join(helper_rows)}</ul>"
            "<form class='tavi-form-grid' method='post' action='/panel/helpers'>"
            f"<input type='hidden' name='csrf_token' value='{escaped_csrf}'/>"
            "<label class='tavi-field'>Nombre del ayudante"
            "<input class='tavi-input' name='display_name' required maxlength='80' "
            "placeholder='Beto · Cocina o Chavo · Cuadrilla'/></label>"
            "<label class='tavi-field'>Asignar pedido inicial (opcional)"
            f"<select class='tavi-input' name='assign_order_id'>{''.join(assign_options)}"
            "</select></label>"
            "<div class='tavi-field-full'>"
            "<button class='tavi-btn tavi-btn-outline' type='submit'>"
            "Agregar ayudante y generar código de acceso</button>"
            "</div>"
            "</form>"
            "</section>"
        )

        content = (
            "<h1 class='tavi-title'>Panel del negocio (micro-ERP ligero)</h1>"
            f"{banner_html}"
            f"{create_form_html}"
            "<section class='tavi-stack'>"
            "<h2 class='tavi-h2'>Pedidos y saldos</h2>"
            f"<ul class='tavi-list'>{''.join(order_rows)}</ul>"
            "</section>"
            f"{helper_form_html}"
            "<section class='tavi-stack'>"
            "<h2 class='tavi-h2'>Agentes y clientes conectados</h2>"
            f"<ul class='tavi-list'>{''.join(client_rows)}</ul>"
            "</section>"
            "<div class='tavi-btn-row'>"
            "<a class='tavi-btn tavi-btn-outline' href='/ficha'>Ficha oficial MCP</a>"
            "<a class='tavi-btn tavi-btn-outline' href='/evidencia'>Evidencia formal TLC</a>"
            "</div>"
        )
        header_actions = (
            "<div class='tavi-header-actions'>"
            "<a class='tavi-nav-link' href='/chat'>Chat MCP</a>"
            "<a class='tavi-nav-link' href='/onboarding-codi'>Alta CoDi</a>"
            "<a class='tavi-nav-link' href='/'>Inicio</a>"
            f"{_logout_form_html(csrf_val)}"
            "</div>"
        )
        body = render_page(
            title="TAVI · Panel del negocio",
            body_html=content,
            header_right_html=header_actions,
            footer_html=render_tagline_html(),
            og_image_path=og_image_url,
        )
        return HTMLResponse(content=body, status_code=200)

    @router.post("/panel/orders", response_class=RedirectResponse)
    def panel_create_order(
        request: Request,
        csrf_token: str = Form(default=""),
        idempotency_key: str = Form(default=""),
        reference: str = Form(default=""),
        product: str = Form(default=""),
        total_mxn: str = Form(default=""),
        deposit_mxn: str = Form(default=""),
        customer_alias: str = Form(default=""),
        delivery_date: str = Form(default=""),
    ) -> RedirectResponse:
        actor, _ = authenticate_bearer_or_web(
            request,
            identity,
            require_web_session=True,
            require_csrf=True,
            form_csrf_token=csrf_token,
        )
        if actor.role != "owner":
            raise ForbiddenError("Only owners can create orders from the panel")

        try:
            total_cents = mxn_decimal_to_cents(total_mxn)
            deposit_cents = mxn_decimal_to_cents(deposit_mxn)
            idem = idempotency_key.strip() or f"web_ord_{uuid.uuid4().hex[:16]}"
            orders.create_order(
                actor=actor,
                idempotency_key=idem,
                reference=reference.strip(),
                product=product.strip(),
                total_cents=total_cents,
                deposit_cents=deposit_cents,
                customer_alias=customer_alias.strip(),
                delivery_date=delivery_date.strip() or None,
            )
        except ConflictError:
            return RedirectResponse(url="/panel?err=duplicate_order", status_code=303)
        except ValidationError:
            return RedirectResponse(url="/panel?err=invalid_order", status_code=303)
        return RedirectResponse(url="/panel?msg=order_created", status_code=303)

    @router.post("/panel/orders/{order_id}/request", response_class=RedirectResponse)
    def panel_prepare_payment_request(
        request: Request,
        order_id: str,
        csrf_token: str = Form(default=""),
        order_revision: int = Form(...),
        idempotency_key: str = Form(default=""),
        purpose: str = Form(default="deposit"),
    ) -> RedirectResponse:
        actor, _ = authenticate_bearer_or_web(
            request,
            identity,
            require_web_session=True,
            require_csrf=True,
            form_csrf_token=csrf_token,
        )
        if actor.role != "owner":
            raise ForbiddenError("Only owners can prepare payment requests from the panel")

        idem = idempotency_key.strip() or f"web_req_{uuid.uuid4().hex[:16]}"
        purpose_clean: RequestPurpose = (
            "balance" if purpose.strip().lower() == "balance" else "deposit"
        )
        try:
            req = orders.create_payment_request(
                actor=actor,
                order_id=order_id,
                order_revision=order_revision,
                idempotency_key=idem,
                purpose=purpose_clean,
            )
        except TaviError:
            return RedirectResponse(url="/panel?err=request_failed", status_code=303)
        return RedirectResponse(url=f"/approve/{req['request_id']}", status_code=303)

    @router.post("/panel/clients/{client_id}/revoke", response_class=RedirectResponse)
    def panel_revoke_client(
        request: Request,
        client_id: str,
        csrf_token: str = Form(default=""),
    ) -> RedirectResponse:
        actor, _ = authenticate_bearer_or_web(
            request,
            identity,
            require_web_session=True,
            require_csrf=True,
            form_csrf_token=csrf_token,
        )
        if actor.role != "owner":
            raise ForbiddenError("Only owners can revoke clients from the panel")

        try:
            identity.revoke_client(actor=actor, client_id=client_id)
        except NotFoundError:
            return RedirectResponse(url="/panel?err=client_not_found", status_code=303)
        return RedirectResponse(url="/panel?msg=client_revoked", status_code=303)

    @router.post("/panel/helpers", response_class=HTMLResponse, response_model=None)
    def panel_create_helper(
        request: Request,
        csrf_token: str = Form(default=""),
        display_name: str = Form(default=""),
        assign_order_id: str = Form(default=""),
    ) -> HTMLResponse | RedirectResponse:
        actor, _ = authenticate_bearer_or_web(
            request,
            identity,
            require_web_session=True,
            require_csrf=True,
            form_csrf_token=csrf_token,
        )
        if actor.role != "owner":
            raise ForbiddenError("Only owners can onboard helpers from the panel")

        try:
            created = identity.create_helper_member(
                actor=actor,
                display_name=display_name,
                assign_order_id=assign_order_id.strip() or None,
            )
        except (ValidationError, NotFoundError):
            return RedirectResponse(url="/panel?err=invalid_helper", status_code=303)

        assigned_txt = (
            f" · Pedido asignado: <strong>{html.escape(str(created['assigned_reference']))}"
            "</strong>"
            if created["assigned_reference"]
            else ""
        )
        content = (
            "<section class='tavi-card tavi-stack'>"
            "<span class='tavi-pill tavi-pill-verified'>Ayudante registrado · Solo lectura</span>"
            "<h1 class='tavi-title'>Código único de acceso para tu ayudante</h1>"
            f"<p class='tavi-m0'><strong>{html.escape(str(created['display_name']))}</strong>"
            f"{assigned_txt}</p>"
            "<div class='tavi-alert-ok'>"
            "<p class='tavi-m0'>Comparte este código de un solo uso (vigente 1 hora) para que "
            "entre en <code>/login</code> o lo reenvíe directo al WhatsApp de TAVI y vea "
            "únicamente sus pedidos asignados en <code>/cocina</code> (sin acceso a tu banco "
            "ni a saldos):</p>"
            f"<p class='tavi-m0'><code>{html.escape(str(created['access_code']))}</code></p>"
            "</div>"
            "<div class='tavi-btn-row'>"
            "<a class='tavi-btn tavi-btn-primary' href='/panel'>Volver al panel</a>"
            "<a class='tavi-btn tavi-btn-outline' href='/chat'>Ir al chat</a>"
            "</div>"
            "</section>"
        )
        body = render_page(
            title="TAVI · Código de acceso para ayudante",
            body_html=content,
            header_right_html="<a class='tavi-nav-link' href='/panel'>← Volver al panel</a>",
            footer_html=render_tagline_html(),
            og_image_path=og_image_url,
        )
        return HTMLResponse(
            content=body,
            status_code=200,
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/panel/members/{person_id}/offboard", response_class=RedirectResponse)
    def panel_offboard_member(
        request: Request,
        person_id: str,
        csrf_token: str = Form(default=""),
    ) -> RedirectResponse:
        actor, _ = authenticate_bearer_or_web(
            request,
            identity,
            require_web_session=True,
            require_csrf=True,
            form_csrf_token=csrf_token,
        )
        if actor.role != "owner":
            raise ForbiddenError("Only owners can offboard members from the panel")

        try:
            identity.offboard_member(actor=actor, target_person_id=person_id)
        except (NotFoundError, ValidationError):
            return RedirectResponse(url="/panel?err=member_not_found", status_code=303)
        return RedirectResponse(url="/panel?msg=member_offboarded", status_code=303)

    @router.post("/logout", response_class=RedirectResponse)
    def logout_session(
        request: Request,
        csrf_token: str = Form(default=""),
    ) -> RedirectResponse:
        actor, _ = authenticate_bearer_or_web(
            request,
            identity,
            require_web_session=True,
            require_csrf=True,
            form_csrf_token=csrf_token,
        )
        identity.revoke_web_session(actor=actor)
        response = RedirectResponse(url="/login", status_code=303)
        response.delete_cookie(
            SESSION_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=secure_cookies,
        )
        return response

    @router.get("/cocina", response_class=HTMLResponse, response_model=None)
    def kitchen_board(request: Request) -> HTMLResponse | RedirectResponse:
        try:
            actor, csrf_token = authenticate_bearer_or_web(
                request,
                identity,
                require_web_session=True,
                require_csrf=False,
            )
        except UnauthorizedError:
            draft_ref = identity.save_pending_login_draft(
                order_id=None,
                shop_id=None,
                payload={"redirect_to": "/cocina"},
            )
            return RedirectResponse(url=f"/login?draft_ref={draft_ref}", status_code=303)

        visible = orders.list_orders(actor=actor, limit=50, offset=0)
        rows_html: list[str] = []
        for item in visible:
            is_ready = bool(item["ready_to_prepare"])
            status_label = "Listo para preparar" if is_ready else "Esperando anticipo"
            pill_cls = "tavi-pill-verified" if is_ready else "tavi-pill-pending"
            item_cls = "tavi-list-item" if is_ready else "tavi-list-item is-pending"
            rows_html.append(
                f"<li class='{item_cls}'>"
                "<div class='tavi-row-between'>"
                f"<span class='tavi-kitchen-code'>{html.escape(str(item['reference']))}</span>"
                f"<span class='tavi-pill {pill_cls}'>{status_label}</span>"
                "</div>"
                f"<span>{html.escape(str(item['product']))}</span>"
                "</li>"
            )
        content = (
            "<h1 class='tavi-title'>Pedidos autorizados para cocina</h1>"
            f"<ul class='tavi-list'>{''.join(rows_html)}</ul>"
        )
        role_badge = "Rol: Dueña" if actor.role == "owner" else "Rol: Cocina"
        header_actions = (
            "<div class='tavi-header-actions'>"
            f"<span class='tavi-pill tavi-pill-pending'>{role_badge}</span>"
            f"{_logout_form_html(csrf_token or '')}"
            "</div>"
        )
        body = render_page(
            title="TAVI · Vista de cocina",
            body_html=content,
            header_right_html=header_actions,
            footer_html=render_tagline_html(),
            og_image_path=og_image_url,
        )
        return HTMLResponse(content=body, status_code=200)

    @router.get("/chat", response_class=HTMLResponse, response_model=None)
    def conversational_chat_workspace(
        request: Request,
        approved_req: str = Query(default=""),
    ) -> HTMLResponse | RedirectResponse:
        try:
            actor, csrf_token = authenticate_bearer_or_web(
                request,
                identity,
                require_web_session=True,
                require_csrf=False,
            )
        except UnauthorizedError:
            draft_ref = identity.save_pending_login_draft(
                order_id=None,
                shop_id=None,
                payload={"redirect_to": "/chat"},
            )
            return RedirectResponse(url=f"/login?draft_ref={draft_ref}", status_code=303)

        if actor.role != "owner":
            raise ForbiddenError("Only owners can open the conversational chat workspace")

        csrf_val = csrf_token or ""
        escaped_csrf = html.escape(csrf_val, quote=True)
        order_list = orders.list_orders(actor=actor, limit=50, offset=0)

        cleaned_approved_req = approved_req.strip()
        approved_summary: dict[str, Any] | None = None
        if cleaned_approved_req and _APPROVED_REQ_RE.fullmatch(cleaned_approved_req):
            try:
                approved_summary = orders.get_payment_request_summary(
                    actor=actor,
                    request_id=cleaned_approved_req,
                )
            except (NotFoundError, ForbiddenError):
                approved_summary = None
        escaped_approved_req = (
            html.escape(cleaned_approved_req, quote=True) if approved_summary is not None else ""
        )

        first_unpaid_ref = next(
            (str(o["reference"]) for o in order_list if not bool(o["ready_to_prepare"])),
            str(order_list[0]["reference"]) if order_list else "A17",
        )
        escaped_target_ref = html.escape(first_unpaid_ref, quote=True)

        fallback_rows: list[str] = []
        kitchen_rows: list[str] = []
        for o in order_list:
            ref_esc = html.escape(str(o["reference"]))
            alias_esc = html.escape(str(o.get("customer_alias", "")) or "Cliente")
            prod_esc = html.escape(str(o["product"]))
            dep_mxn = f"MXN {cents_to_mxn_decimal(int(o['deposit_cents']))}"
            is_ready = bool(o["ready_to_prepare"])
            pill_cls = "tavi-pill-verified" if is_ready else "tavi-pill-pending"
            light_pill_cls = "tavi-pill-light-verified" if is_ready else "tavi-pill-light-pending"
            owner_lbl = "Anticipo confirmado" if is_ready else "Esperando anticipo"
            kitchen_lbl = "Listo para preparar" if is_ready else "Esperando anticipo"
            fallback_rows.append(
                "<div class='tavi-inbubble-row'>"
                f"<span><strong>{ref_esc} · {alias_esc} ({prod_esc})</strong> · "
                f"<span class='tavi-amount'>{dep_mxn}</span></span>"
                f"<span class='tavi-pill {pill_cls}'>{owner_lbl}</span>"
                "</div>"
            )
            kitchen_rows.append(
                f"<li class='tavi-kitchen-item{'' if is_ready else ' is-pending'}'>"
                "<div class='tavi-kitchen-head'>"
                f"<span class='tavi-kitchen-code'>{ref_esc}</span>"
                f"<span class='tavi-pill {light_pill_cls}'>{kitchen_lbl}</span>"
                "</div>"
                f"<strong>{prod_esc}</strong>"
                "</li>"
            )

        approved_bubble_html = ""
        if approved_summary is not None:
            app_ref = html.escape(str(approved_summary["reference"]))
            app_prod = html.escape(str(approved_summary["product"]))
            app_mxn = f"MXN {cents_to_mxn_decimal(int(approved_summary['amount_cents']))}"
            if bool(approved_summary.get("ready_to_prepare")):
                approved_bubble_html = (
                    "<article class='tavi-msg tavi-msg-agent'>"
                    "<div class='tavi-mcp-trace'><span class='tavi-mcp-dot'></span>"
                    f"<span>MCP · get_payment_status → {app_ref} · CONFIRMADO</span></div>"
                    "<div class='tavi-bubble'>"
                    f"¡Anticipo verificado por Pey! <strong>{app_ref} ({app_prod})</strong> "
                    f"por <span class='tavi-amount'>{app_mxn}</span> ya está en "
                    "<strong>Listo para preparar</strong> en Vista Cocina."
                    "</div></article>"
                )
            else:
                approved_bubble_html = (
                    "<article class='tavi-msg tavi-msg-agent'>"
                    "<div class='tavi-mcp-trace'><span class='tavi-mcp-dot'></span>"
                    f"<span>MCP · get_payment_status → {app_ref} · QR EMITIDO</span></div>"
                    "<div class='tavi-bubble'>"
                    f"QR CoDi emitido para <strong>{app_ref} ({app_prod})</strong> por "
                    f"<span class='tavi-amount'>{app_mxn}</span>. "
                    "Escanea desde tu app bancaria (<strong>BBVA → CoDi® → Pagar / Leer QR"
                    "</strong>), no con la cámara normal del celular."
                    "<div class='tavi-inbubble-card'>"
                    f"<a class='tavi-approve-cta' href='/approve/{escaped_approved_req}'>"
                    f"Ver código QR de {app_ref} →</a>"
                    "</div></div></article>"
                )

        body = (
            "<!doctype html><html lang='es'><head>"
            "<meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>TAVI · Chat operativo conectado al MCP</title>"
            "<meta name='description' content='Opera pedidos y anticipos CoDi desde una "
            "conversación conectada al servidor MCP real de TAVI, con aprobación humana y "
            "Vista Cocina en vivo.'>"
            f"<link rel='icon' type='image/svg+xml' href='/static/favicon.svg?v={FAVICON_VERSION}'>"
            f"<link rel='stylesheet' href='/static/tavi-chat.css?v={CHAT_CSS_VERSION}'>"
            "</head><body>"
            "<main id='tavi-chat-app' class='tavi-chat-page' "
            "data-api-url='/v1/chat/turn' "
            "data-demo-fallback='false' "
            f"data-approved-req='{escaped_approved_req}' "
            f"data-csrf-token='{escaped_csrf}'>"
            "<header class='tavi-chat-topbar'>"
            f"<a class='tavi-chat-brand' href='/'>{TAVI_LOGO_SVG}</a>"
            "<nav class='tavi-chat-top-links' aria-label='Navegación principal'>"
            "<a class='tavi-top-pill' href='/panel'>Panel y revocación</a>"
            "<a class='tavi-top-pill' href='/onboarding-codi'>Alta CoDi</a>"
            "<a class='tavi-top-pill' href='/cocina'>Vista Cocina</a>"
            "<a class='tavi-top-pill' href='/ficha'>Ficha MCP</a>"
            "<form class='tavi-top-pill-form' method='post' action='/logout'>"
            f"<input type='hidden' name='csrf_token' value='{escaped_csrf}'/>"
            "<button class='tavi-top-pill' type='submit'>Cerrar sesión</button>"
            "</form>"
            "</nav>"
            "</header>"
            "<div class='tavi-mobile-tabs' role='tablist' aria-label='Cambiar vista móvil'>"
            "<button id='tavi-tab-chat' class='tavi-mobile-tab is-active' type='button' "
            "role='tab' aria-selected='true'>Chat Dueña</button>"
            "<button id='tavi-tab-kitchen' class='tavi-mobile-tab' type='button' "
            "role='tab' aria-selected='false'>Vista Cocina</button>"
            "</div>"
            "<div class='tavi-workspace-grid'>"
            "<section id='tavi-pane-chat' class='tavi-pane tavi-chat-frame' "
            "aria-label='Chat de TAVI'>"
            "<header class='tavi-chat-header'>"
            "<a class='tavi-icon-btn' href='/' aria-label='Volver al inicio'>←</a>"
            "<div class='tavi-chat-agent-meta'>"
            f"<img class='tavi-agent-avatar' src='/static/tavi-avatar.svg?v={AVATAR_VERSION}' "
            "alt='Avatar de TAVI'>"
            "<span class='tavi-agent-name'>TAVI</span>"
            "<span class='tavi-agent-status'>"
            "<span class='tavi-status-dot'></span>"
            "Agente MCP conectado · No custodial"
            "</span>"
            "</div>"
            "<a class='tavi-icon-btn' href='/panel' aria-label='Panel y roles'>⋮</a>"
            "</header>"
            "<div id='tavi-messages' class='tavi-chat-messages' aria-live='polite'>"
            "<div class='tavi-date-divider'>Hoy · Sesión MCP en vivo</div>"
            "<article class='tavi-msg tavi-msg-owner'>"
            "<div class='tavi-bubble'>¿Qué pasteles puedo empezar hoy?</div>"
            "</article>"
            "<article class='tavi-msg tavi-msg-agent'>"
            "<div class='tavi-mcp-trace'>"
            "<span class='tavi-mcp-dot'></span>"
            f"<span>MCP · list_orders (rol: owner) → {len(order_list)} pedidos</span>"
            "</div>"
            "<div class='tavi-bubble'>"
            "Estado real en PostgreSQL 17. Ningún cobro se autoaprueba desde el chat."
            f"<div class='tavi-inbubble-card'>{''.join(fallback_rows)}</div>"
            "</div>"
            "</article>"
            f"{approved_bubble_html}"
            "</div>"
            "<div id='tavi-chips-rail' class='tavi-chips-rail' aria-label='Acciones rápidas'>"
            "<button class='tavi-chip' type='button' data-chip-action='list_orders' "
            "data-chip-message='¿Qué pedidos puedo empezar?'>¿Qué pedidos puedo empezar?</button>"
            "<button class='tavi-chip' type='button' data-chip-action='new_order_prompt' "
            "data-chip-message='Registrar nuevo pedido'>Registrar nuevo pedido</button>"
            "<button class='tavi-chip' type='button' "
            f"data-chip-action='prepare:{escaped_target_ref}' "
            f"data-chip-message='Preparar cobro CoDi ({escaped_target_ref})'>"
            f"Preparar cobro CoDi ({escaped_target_ref})</button>"
            "<button class='tavi-chip' type='button' data-chip-action='balances' "
            "data-chip-message='Últimos cobros y pendientes'>Últimos cobros y pendientes</button>"
            "<button class='tavi-chip' type='button' data-chip-action='kitchen' "
            "data-chip-message='Ver qué ve Cocina'>Ver qué ve Cocina</button>"
            "<button class='tavi-chip tavi-chip-future' type='button' "
            "data-chip-action='future_pizza' data-chip-message='Pedir pizza para el equipo'>"
            "Pedir pizza · Visión futura</button>"
            "</div>"
            "<form id='tavi-composer-form' class='tavi-composer' autocomplete='off'>"
            "<button id='tavi-plus-btn' class='tavi-icon-btn' type='button' "
            "aria-label='Insertar ejemplo de pedido'>+</button>"
            "<input id='tavi-composer-input' class='tavi-composer-input' type='text' "
            "maxlength='500' placeholder='Escribe un pedido o pregunta por tus cobros...' "
            "aria-label='Mensaje para el agente de TAVI'>"
            "<button class='tavi-send-btn' type='submit' aria-label='Enviar mensaje'>↑</button>"
            "</form>"
            "</section>"
            "<aside id='tavi-pane-kitchen' class='tavi-pane tavi-side-column is-hidden-mobile' "
            "aria-label='Vista Cocina y estado del servidor MCP'>"
            "<section class='tavi-side-card'>"
            "<p class='tavi-side-eyebrow'>Misma verdad en otro rol</p>"
            "<h2 class='tavi-side-title'>Vista Cocina en vivo</h2>"
            "<p class='tavi-side-note'>Proyección cerrada: cocina solo ve folio, producto y "
            "estado verificado (sin nombres de clientes, saldos ni CLABE).</p>"
            f"<ul id='tavi-kitchen-list' class='tavi-kitchen-list'>{''.join(kitchen_rows)}</ul>"
            "</section>"
            "<section class='tavi-side-card'>"
            "<p class='tavi-side-eyebrow'>Candado no custodial · MCP</p>"
            "<div class='tavi-guard-box'>El agente nunca autoaprueba cobros ni emite QRs por su "
            "cuenta: toda emisión pasa por aprobación humana con CSRF en /approve/{id}.</div>"
            "<div class='tavi-tools-list' aria-label='Herramientas MCP cerradas'>"
            "<span class='tavi-tool-tag'>create_order</span>"
            "<span class='tavi-tool-tag'>create_payment_request</span>"
            "<span class='tavi-tool-tag'>get_payment_status</span>"
            "<span class='tavi-tool-tag'>list_orders</span>"
            "</div>"
            "<p class='tavi-side-note'>TAVI · Capa no custodial compatible con CoDi® vía Pey "
            "(marca registrada de Banco de México).</p>"
            "</section>"
            f"{_mcp_forward_card_html(base)}"
            "</aside>"
            "</div>"
            "</main>"
            f"<script src='/static/tavi-chat.js?v={CHAT_JS_VERSION}' defer></script>"
            "</body></html>"
        )
        return HTMLResponse(content=body, status_code=200)

    @router.get("/simulador", response_class=HTMLResponse)
    def public_chat_simulator() -> HTMLResponse:
        body = (
            "<!doctype html><html lang='es'><head>"
            "<meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>TAVI · Simulador de las 6 verticales ganadoras</title>"
            "<meta name='description' content='Recorre conversaciones realistas en WhatsApp "
            "para las 6 verticales ganadoras en México con aprobación humana CoDi, sin cuenta "
            "ni dinero real.'>"
            f"<link rel='icon' type='image/svg+xml' href='/static/favicon.svg?v={FAVICON_VERSION}'>"
            f"<link rel='stylesheet' href='/static/tavi-chat.css?v={CHAT_CSS_VERSION}'>"
            "</head><body>"
            "<main id='tavi-chat-app' class='tavi-chat-page' "
            "data-api-url='' "
            "data-demo-fallback='true'>"
            "<header class='tavi-chat-topbar'>"
            f"<a class='tavi-chat-brand' href='/'>{TAVI_LOGO_SVG}</a>"
            "<nav class='tavi-chat-top-links' aria-label='Navegación principal'>"
            "<a class='tavi-top-pill tavi-top-pill-primary' href='/login'>"
            "Acceso de evaluación</a>"
            "<a class='tavi-top-pill' href='/demo?step=1'>Guía paso a paso (sin JS)</a>"
            "<a class='tavi-top-pill' href='/ficha'>Ficha MCP</a>"
            "</nav>"
            "</header>"
            "<div class='tavi-mobile-tabs' role='tablist' aria-label='Cambiar vista móvil'>"
            "<button id='tavi-tab-chat' class='tavi-mobile-tab is-active' type='button' "
            "role='tab' aria-selected='true'>Chat Dueña</button>"
            "<button id='tavi-tab-kitchen' class='tavi-mobile-tab' type='button' "
            "role='tab' aria-selected='false'>Vista Cocina</button>"
            "</div>"
            "<div class='tavi-workspace-grid'>"
            "<section id='tavi-pane-chat' class='tavi-pane tavi-chat-frame' "
            "aria-label='Simulador conversacional de TAVI'>"
            "<header class='tavi-chat-header'>"
            "<a class='tavi-icon-btn' href='/' aria-label='Volver al inicio'>←</a>"
            "<div class='tavi-chat-agent-meta'>"
            f"<img class='tavi-agent-avatar' src='/static/tavi-avatar.svg?v={AVATAR_VERSION}' "
            "alt='Avatar de TAVI'>"
            "<span class='tavi-agent-name'>TAVI · Simulador público</span>"
            "<span class='tavi-agent-status'>"
            "<span class='tavi-status-dot'></span>"
            "Datos sintéticos · Sin login ni dinero real"
            "</span>"
            "</div>"
            "<a class='tavi-icon-btn' href='/login' aria-label='Iniciar sesión'>⋮</a>"
            "</header>"
            "<div id='tavi-scenario-bar' class='tavi-scenario-bar' role='tablist' "
            "aria-label='Elegir vertical ganadora'>"
            "<button class='tavi-scenario-pill is-active' type='button' role='tab' "
            "aria-selected='true' data-scenario='reposteria'>Repostería · Sofía (26/30)</button>"
            "<button class='tavi-scenario-pill' type='button' role='tab' aria-selected='false' "
            "data-scenario='unas'>Uñas + ropa · Karla (26/30)</button>"
            "<button class='tavi-scenario-pill' type='button' role='tab' aria-selected='false' "
            "data-scenario='tecnico'>Técnico AC · Martín (26/30)</button>"
            "<button class='tavi-scenario-pill' type='button' role='tab' aria-selected='false' "
            "data-scenario='salud'>Fisioterapeuta · Diego (24/30)</button>"
            "<button class='tavi-scenario-pill' type='button' role='tab' aria-selected='false' "
            "data-scenario='floreria'>Florería · Valeria (26/30)</button>"
            "<button class='tavi-scenario-pill' type='button' role='tab' aria-selected='false' "
            "data-scenario='mascotas'>Estética canina · Luna (24/30)</button>"
            "</div>"
            "<div id='tavi-scenario-banner' class='tavi-scenario-banner'>"
            "Escenario ilustrativo (datos sintéticos) · Miércoles mediodía: llegan dos anticipos "
            "idénticos de MXN 350.00 y el ayudante en cocina espera luz verde sin acceso a tu "
            "cuenta bancaria."
            "</div>"
            "<div id='tavi-messages' class='tavi-chat-messages' aria-live='polite'>"
            "<div class='tavi-date-divider'>Simulador interactivo · datos sintéticos</div>"
            "<article class='tavi-msg tavi-msg-owner'>"
            "<div class='tavi-bubble'>¿Qué pasteles puedo empezar hoy?</div>"
            "</article>"
            "<article class='tavi-msg tavi-msg-agent'>"
            "<div class='tavi-bubble'>"
            "Ana y Luis deben el mismo anticipo de MXN 350.00. "
            "Prepara la solicitud de Ana para ver cómo cambia el pedido."
            "<div class='tavi-inbubble-card'>"
            "<div class='tavi-inbubble-row'>"
            "<span><strong>A17 · Ana (Pastel de chocolate)</strong> · "
            "<span class='tavi-amount'>MXN 350.00</span></span>"
            "<span class='tavi-pill tavi-pill-pending'>Esperando anticipo</span>"
            "</div>"
            "<div class='tavi-inbubble-row'>"
            "<span><strong>B18 · Luis (Pastel de vainilla)</strong> · "
            "<span class='tavi-amount'>MXN 350.00</span></span>"
            "<span class='tavi-pill tavi-pill-pending'>Esperando anticipo</span>"
            "</div>"
            "</div></div></article>"
            "</div>"
            "<div id='tavi-chips-rail' class='tavi-chips-rail' aria-label='Acciones rápidas'>"
            "<button class='tavi-chip' type='button' data-chip-action='prepare_primary' "
            "data-chip-message='Prepara el cobro CoDi de Ana'>Preparar cobro CoDi de Ana</button>"
            "<button class='tavi-chip' type='button' data-chip-action='list_orders' "
            "data-chip-message='¿Qué pedidos puedo empezar hoy?'>"
            "¿Qué pedidos puedo empezar hoy?</button>"
            "<button class='tavi-chip' type='button' data-chip-action='quincena' "
            "data-chip-message='¿Quién me debe esta quincena?'>"
            "¿Quién me debe esta quincena?</button>"
            "<button class='tavi-chip' type='button' data-chip-action='new_order_prompt' "
            "data-chip-message='Registrar nuevo pedido'>Registrar nuevo pedido</button>"
            "<button class='tavi-chip' type='button' data-chip-action='kitchen' "
            "data-chip-message='Ver qué ve el equipo'>Ver qué ve Cocina</button>"
            "</div>"
            "<form id='tavi-composer-form' class='tavi-composer' autocomplete='off'>"
            "<button id='tavi-plus-btn' class='tavi-icon-btn' type='button' "
            "aria-label='Insertar ejemplo de pedido'>+</button>"
            "<input id='tavi-composer-input' class='tavi-composer-input' type='text' "
            "maxlength='500' placeholder='Escribe un pedido o pregunta por tus cobros...' "
            "aria-label='Mensaje para el simulador de TAVI'>"
            "<button class='tavi-send-btn' type='submit' aria-label='Enviar mensaje'>↑</button>"
            "</form>"
            "</section>"
            "<aside id='tavi-pane-kitchen' class='tavi-pane tavi-side-column is-hidden-mobile' "
            "aria-label='Vista Cocina del ejemplo'>"
            "<section class='tavi-side-card'>"
            "<p id='tavi-role-eyebrow' class='tavi-side-eyebrow'>Misma verdad en otro rol</p>"
            "<h2 id='tavi-role-title' class='tavi-side-title'>Vista Cocina · Beto</h2>"
            "<p id='tavi-role-note' class='tavi-side-note'>Cocina ve solo folio, producto y "
            "estado verificado del pedido asignado (sin nombres ni datos bancarios).</p>"
            "<ul id='tavi-kitchen-list' class='tavi-kitchen-list'>"
            "<li class='tavi-kitchen-item is-pending'><div class='tavi-kitchen-head'>"
            "<span class='tavi-kitchen-code'>A17</span>"
            "<span class='tavi-pill tavi-pill-light-pending'>Esperando anticipo</span>"
            "</div><strong>Pastel de chocolate</strong></li>"
            "</ul>"
            "</section>"
            "<section class='tavi-side-card'>"
            "<p class='tavi-side-eyebrow'>Alcance de la demo</p>"
            "<div class='tavi-guard-box'>Los pedidos y la confirmación de Ana son ficticios "
            "y se quedan en este navegador."
            "</div>"
            "<div class='tavi-tools-list' aria-label='Herramientas MCP cerradas'>"
            "<span class='tavi-tool-tag'>create_order</span>"
            "<span class='tavi-tool-tag'>create_payment_request</span>"
            "<span class='tavi-tool-tag'>get_payment_status</span>"
            "<span class='tavi-tool-tag'>list_orders</span>"
            "</div>"
            "</section>"
            f"{_mcp_forward_card_html(base)}"
            "</aside>"
            "</div>"
            "</main>"
            f"<script src='/static/tavi-chat.js?v={CHAT_JS_VERSION}' defer></script>"
            "</body></html>"
        )
        return HTMLResponse(content=body, status_code=200)

    @router.post("/v1/chat/turn", response_class=JSONResponse)
    def conversational_chat_turn(
        request: Request,
        payload: ChatTurnPayload,
    ) -> JSONResponse:
        actor, _ = authenticate_bearer_or_web(
            request,
            identity,
            require_web_session=True,
            require_csrf=True,
        )
        if actor.role != "owner":
            raise ForbiddenError("Only owners can operate the conversational chat endpoint")

        history = [{"role": item.role, "content": item.content} for item in payload.history[-8:]]
        turn = active_chat_agent.handle_turn(
            actor=actor,
            message=payload.message,
            action=payload.action,
            history=history,
            turn_id=payload.turn_id.hex if payload.turn_id is not None else None,
        )
        return JSONResponse(status_code=200, content=turn)

    @router.get("/onboarding-codi", response_class=HTMLResponse, response_model=None)
    def codi_onboarding_page(
        request: Request,
        msg: str = Query(default=""),
        err: str = Query(default=""),
    ) -> HTMLResponse | RedirectResponse:
        """Fast mobile-first web onboarding for CoDi CLABE + legal Terms (never in chat/MCP)."""
        try:
            actor, csrf_token = authenticate_bearer_or_web(
                request,
                identity,
                require_web_session=True,
                require_csrf=False,
            )
        except UnauthorizedError:
            draft_ref = identity.save_pending_login_draft(
                order_id=None,
                shop_id=None,
                payload={"redirect_to": "/onboarding-codi"},
            )
            return RedirectResponse(url=f"/login?draft_ref={draft_ref}", status_code=303)

        if actor.role != "owner":
            raise ForbiddenError("Only shop owners can manage CoDi bank onboarding")

        status_info = identity.get_shop_onboarding_status(actor=actor)
        is_active = bool(status_info["bank_account_active"])
        masked_dest = html.escape(str(status_info["masked_destination"]))
        csrf_val = html.escape(csrf_token or "", quote=True)

        banner_html = ""
        if err.strip() in _ONBOARDING_ERRORS:
            banner_html = (
                f"<div class='tavi-alert-err'>{html.escape(_ONBOARDING_ERRORS[err.strip()])}</div>"
            )
        elif msg.strip() in _ONBOARDING_MESSAGES:
            banner_html = (
                f"<div class='tavi-alert-ok'>{html.escape(_ONBOARDING_MESSAGES[msg.strip()])}</div>"
            )

        status_pill = (
            "<span class='tavi-pill tavi-pill-verified'>Cuenta CoDi activa</span>"
            if is_active
            else "<span class='tavi-pill tavi-pill-pending'>"
            "Pendiente en Banxico · 1 a 5 días hábiles</span>"
        )
        status_copy = (
            "Tu cuenta ya puede emitir QRs CoDi, cobrar anticipos/saldos y conciliar "
            "automáticamente sin pedir capturas."
            if is_active
            else (
                "Pey tramita el alta CoDi de tu CLABE directamente ante Banxico (hasta 5 días "
                "hábiles). Cuando llegue el aviso firmado bank_account.updated (ACTIVE), "
                "los cobros CoDi se desbloquearán automáticamente en tu chat."
            )
        )
        content = (
            "<section class='tavi-card tavi-stack'>"
            "<div class='tavi-row-between'>"
            "<h1 class='tavi-title tavi-m0'>Alta rápida de cuenta CoDi</h1>"
            f"{status_pill}"
            "</div>"
            f"<p class='tavi-m0'><strong>Destino actual:</strong> "
            f"<span class='tavi-amount'>{masked_dest}</span></p>"
            f"<p class='tavi-note tavi-m0'>{status_copy}</p>"
            "<div class='tavi-alert-ok tavi-stack'>"
            "<strong>Valor desde el Día 1 · Puente Activo de 3 Fases (contra el abandono en la "
            "espera de Banxico):</strong>"
            "<ul class='tavi-list'>"
            "<li class='tavi-list-item'><strong>Fase 1 · Hoy (minuto 1):</strong> opera citas, "
            "pedidos, saldos fiados y Vista Cocina desde el chat, y ejecuta un cobro de prueba "
            "real de MXN 0.01 antes de esperar la activación.</li>"
            "<li class='tavi-list-item'><strong>Fase 2 · Horas 24 y 48:</strong> seguimiento "
            "proactivo del trámite ante Banxico para eliminar el silencio de espera.</li>"
            "<li class='tavi-list-item'><strong>Fase 3 · Días 3 a 5 hábiles:</strong> al llegar "
            "el webhook firmado <code>bank_account.updated (ACTIVE)</code>, se desbloquean "
            "automáticamente tus cobros CoDi (QR y Push).</li>"
            "</ul>"
            "</div>"
            "</section>"
            f"{banner_html}"
            "<section class='tavi-card tavi-stack'>"
            "<h2 class='tavi-h2 tavi-m0'>Registrar CLABE y aceptar términos (60 s)</h2>"
            "<p class='tavi-note tavi-m0'>Por seguridad, tu CLABE de 18 dígitos se valida con "
            "el algoritmo de Banxico solo en esta web protegida con CSRF: nunca se pide en "
            "WhatsApp/LLM ni se guarda en texto plano en PostgreSQL.</p>"
            "<form class='tavi-form-grid' method='post' action='/onboarding-codi'>"
            f"<input type='hidden' name='csrf_token' value='{csrf_val}'/>"
            "<label class='tavi-field tavi-field-full'>Nombre legal del titular"
            "<input class='tavi-input' name='legal_name' required maxlength='120' "
            "placeholder='Ana López o Obrador del Centro S.A. de C.V.'/></label>"
            "<label class='tavi-field'>CLABE interbancaria (18 dígitos)"
            "<input class='tavi-input tavi-amount' name='clabe' required maxlength='22' "
            "autocomplete='off' spellcheck='false' inputmode='numeric' "
            "placeholder='012180001234567899'/></label>"
            "<label class='tavi-field'>Tipo de entidad"
            "<select class='tavi-input' name='entity' required>"
            "<option value='PERSON'>Persona física</option>"
            "<option value='BUSINESS'>Negocio (Persona moral)</option>"
            "</select></label>"
            "<label class='tavi-field tavi-field-full'>RFC (opcional: 13 persona / 12 moral)"
            "<input class='tavi-input' name='tax_id' maxlength='13' "
            "autocomplete='off' spellcheck='false' placeholder='XAXX010101000'/></label>"
            "<label class='tavi-field tavi-field-full'>"
            "<span><input type='checkbox' name='terms_accepted' value='yes' required/> "
            "Acepto los términos del alta CoDi vía Pey (capa no custodial; TAVI nunca retiene "
            "fondos y el alta multi-comercio en producción opera bajo acuerdo de plataforma con "
            "Pey conforme a §§3.3, 3.8 y 5.4).</span>"
            "</label>"
            "<div class='tavi-field-full'>"
            "<button class='tavi-btn tavi-btn-primary' type='submit'>"
            "Validar CLABE y registrar solicitud</button>"
            "</div>"
            "</form>"
            "</section>"
            "<div class='tavi-btn-row'>"
            "<a class='tavi-btn tavi-btn-outline' href='/chat'>← Volver al chat de TAVI</a>"
            "<a class='tavi-btn tavi-btn-outline' href='/panel'>Ir al panel del negocio</a>"
            "</div>"
        )
        body = render_page(
            title="TAVI · Alta rápida CoDi",
            body_html=content,
            header_right_html="<a class='tavi-nav-link' href='/chat'>← Volver al chat</a>",
            footer_html=render_tagline_html(),
            og_image_path=og_image_url,
        )
        return HTMLResponse(content=body, status_code=200)

    @router.post("/onboarding-codi", response_class=RedirectResponse)
    def codi_onboarding_submit(
        request: Request,
        csrf_token: str = Form(default=""),
        legal_name: str = Form(default=""),
        clabe: str = Form(default=""),
        entity: str = Form(default="PERSON"),
        tax_id: str = Form(default=""),
        terms_accepted: str = Form(default=""),
    ) -> RedirectResponse:
        actor, _ = authenticate_bearer_or_web(
            request,
            identity,
            require_web_session=True,
            require_csrf=True,
            form_csrf_token=csrf_token,
        )
        if actor.role != "owner":
            raise ForbiddenError("Only shop owners can submit CoDi bank onboarding")

        if terms_accepted.strip().lower() != "yes":
            return RedirectResponse(url="/onboarding-codi?err=terms_required", status_code=303)
        clean_name = legal_name.strip()
        clean_entity = entity.strip().upper()
        if not clean_name or len(clean_name) > 120 or clean_entity not in {"PERSON", "BUSINESS"}:
            return RedirectResponse(url="/onboarding-codi?err=invalid_fields", status_code=303)

        try:
            validated_clabe = validate_mx_clabe(clabe)
            masked = mask_clabe(validated_clabe)
            del validated_clabe
        except ValidationError:
            return RedirectResponse(url="/onboarding-codi?err=invalid_clabe", status_code=303)

        try:
            validate_optional_rfc(tax_id, entity=clean_entity)
        except ValidationError:
            return RedirectResponse(url="/onboarding-codi?err=invalid_fields", status_code=303)

        identity.record_onboarding_submission(
            actor=actor,
            entity=clean_entity,
            masked_destination=masked,
            terms_accepted=True,
        )
        return RedirectResponse(url="/onboarding-codi?msg=submitted", status_code=303)

    return router
