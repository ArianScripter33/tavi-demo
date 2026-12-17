from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from tavi.domain.errors import TaviError, ValidationError
from tavi.domain.models import PaymentAppliedNotice
from tavi.domain.ports import ChatAgentPort
from tavi.identity.service import IdentityService
from tavi.mcp.server import TaviMcpServer
from tavi.orders.service import OrderService
from tavi.reconciliation.runner import run_inbox
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.requests.service import IssuanceService
from tavi.web.api.routes import build_api_router
from tavi.web.approve.routes import build_approve_router
from tavi.web.kitchen.routes import build_kitchen_and_landing_router
from tavi.web.mcp_runtime import build_mcp_http_app
from tavi.web.security import http_origin
from tavi.web.ui import build_static_assets_router
from tavi.web.whatsapp.routes import build_whatsapp_router
from tavi.whatsapp.runner import run_whatsapp_inbox
from tavi.whatsapp.service import WhatsAppChannelService


class _McpAsgiBridge:
    """Serve Streamable HTTP MCP directly at /mcp and /mcp/ without 307 redirects."""

    def __init__(self, target_app: ASGIApp) -> None:
        self._target_app = target_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        forwarded_scope: Scope = {**scope, "path": "/", "raw_path": b"/"}
        await self._target_app(forwarded_scope, receive, send)


def create_app(
    dsn: str,
    *,
    issuance: IssuanceService | None = None,
    workers_by_binding: dict[str, ReconciliationWorker] | None = None,
    public_base_url: str = "http://127.0.0.1:8000",
    whatsapp_wa_me_url: str | None = None,
    whatsapp_service: WhatsAppChannelService | None = None,
    chat_agent: ChatAgentPort | None = None,
    enable_demo_login: bool = False,
    enable_pilot_login: bool = False,
    enable_beta_sandbox_approval: bool = False,
    on_beta_payment_simulated: Callable[[PaymentAppliedNotice], bool] | None = None,
    mount_mcp: bool = True,
) -> FastAPI:
    if enable_beta_sandbox_approval and issuance is not None:
        raise ValidationError(
            "Beta sandbox approval cannot be enabled when live Pey issuance is configured"
        )
    pilot_origin: str | None = None
    if enable_pilot_login:
        if enable_demo_login:
            raise ValidationError("Pilot login cannot be combined with TAVI_ENABLE_DEMO_LOGIN")
        pilot_origin = http_origin(public_base_url)
        if pilot_origin is None:
            raise ValidationError("Pilot login needs an HTTPS origin or a local HTTP address")
        origin = urlsplit(public_base_url)
        if (
            origin.path not in ("", "/")
            or origin.query
            or origin.fragment
            or (
                origin.scheme != "https"
                and origin.hostname not in {"localhost", "127.0.0.1", "::1"}
            )
        ):
            raise ValidationError("Pilot login needs an HTTPS origin or a local HTTP address")

    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)

    mcp_server: Any = None
    mcp_http_app: Any = None
    if mount_mcp:
        mcp_server, mcp_http_app = build_mcp_http_app(
            TaviMcpServer(identity, orders),
            public_base_url=public_base_url,
        )

    whatsapp_wakeup: asyncio.Event | None = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        nonlocal whatsapp_wakeup
        async with AsyncExitStack() as stack:
            if mcp_server is not None:
                await stack.enter_async_context(mcp_server.session_manager.run())
            stopping = asyncio.Event()
            if whatsapp_service is not None:
                whatsapp_wakeup = asyncio.Event()
            tasks = await stack.enter_async_context(asyncio.TaskGroup())
            for worker in (workers_by_binding or {}).values():
                tasks.create_task(run_inbox(worker, stopping))
            if whatsapp_service is not None:
                tasks.create_task(
                    run_whatsapp_inbox(
                        whatsapp_service,
                        stopping,
                        wakeup=whatsapp_wakeup,
                    )
                )
            try:
                yield
            finally:
                stopping.set()
                whatsapp_wakeup = None

    app = FastAPI(title="TAVI", version="0.1.0", lifespan=lifespan)

    is_https = public_base_url.lower().startswith("https://")

    @app.middleware("http")
    async def security_headers_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'self'; img-src 'self' data:; style-src 'self'; "
            "script-src 'self'; connect-src 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        if is_https:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if not request.url.path.startswith(
            (
                "/ejemplo",
                "/demo",
                "/simulador",
                "/ficha",
                "/evidencia",
                "/privacidad",
                "/.well-known",
                "/static",
            )
        ):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(TaviError)
    def handle_tavi_error(_request: Any, exc: TaviError) -> JSONResponse:
        content: dict[str, Any] = {
            "error": exc.error_code,
            "message": str(exc),
        }
        if exc.details:
            content["details"] = exc.details
        return JSONResponse(status_code=exc.status_code, content=content)

    app.include_router(
        build_api_router(
            identity=identity,
            orders=orders,
            issuance=issuance,
            workers_by_binding=workers_by_binding,
        )
    )
    app.include_router(
        build_approve_router(
            identity,
            orders,
            issuance=issuance,
            on_issuance_completed=(
                whatsapp_service.notify_issuance_completed if whatsapp_service is not None else None
            ),
            enable_demo_login=enable_demo_login,
            pilot_origin=pilot_origin,
            enable_beta_sandbox_approval=enable_beta_sandbox_approval,
            on_beta_payment_simulated=on_beta_payment_simulated,
            secure_cookies=is_https,
        )
    )
    app.include_router(
        build_kitchen_and_landing_router(
            identity,
            orders,
            public_base_url=public_base_url,
            whatsapp_wa_me_url=whatsapp_wa_me_url,
            whatsapp_webhook_configured=whatsapp_service is not None,
            chat_agent=chat_agent,
            secure_cookies=is_https,
        )
    )
    app.include_router(build_static_assets_router())
    def _notify_whatsapp_enqueued() -> None:
        if whatsapp_wakeup is not None:
            whatsapp_wakeup.set()

    app.include_router(
        build_whatsapp_router(
            identity,
            whatsapp_service=whatsapp_service,
            on_enqueued=_notify_whatsapp_enqueued if whatsapp_service is not None else None,
        )
    )
    if mcp_http_app is not None:
        mcp_bridge = _McpAsgiBridge(mcp_http_app)
        app.router.routes.append(
            Route("/mcp", endpoint=mcp_bridge, methods=None, include_in_schema=False)
        )
        app.router.routes.append(
            Route("/mcp/", endpoint=mcp_bridge, methods=None, include_in_schema=False)
        )
    return app
