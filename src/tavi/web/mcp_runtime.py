from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from tavi.domain.models import RequestPurpose
from tavi.mcp.server import TaviMcpServer


def build_mcp_protocol_server(gateway: TaviMcpServer) -> MCPServer:
    """Expose strictly the 4 CONTRACT.md tools over the official MCP 2.x MCPServer."""
    server = MCPServer("tavi")

    @server.tool()
    def create_order(
        client_token: str,
        idempotency_key: str,
        product: str,
        total_cents: int,
        deposit_cents: int,
        reference: str = "",
        customer_alias: str = "",
        delivery_date: str | None = None,
        order_id: str | None = None,
    ) -> dict[str, Any]:
        """Create an order with integer cent amounts, idempotency key, and optional auto folio."""
        return gateway.create_order(
            client_token=client_token,
            idempotency_key=idempotency_key,
            reference=reference,
            product=product,
            total_cents=total_cents,
            deposit_cents=deposit_cents,
            customer_alias=customer_alias,
            delivery_date=delivery_date,
            order_id=order_id,
        )

    @server.tool()
    def create_payment_request(
        client_token: str,
        order_id: str,
        order_revision: int,
        idempotency_key: str,
        purpose: RequestPurpose = "deposit",
        expiration_seconds: int = 1800,
    ) -> dict[str, Any]:
        """Prepare a draft payment request for human approval on the web."""
        return gateway.create_payment_request(
            client_token=client_token,
            order_id=order_id,
            order_revision=order_revision,
            idempotency_key=idempotency_key,
            purpose=purpose,
            expiration_seconds=expiration_seconds,
        )

    @server.tool()
    def get_payment_status(client_token: str, order_id: str) -> dict[str, Any]:
        """Read the audited payment and preparation status of one authorized order.

        Note: review_status represents payment reconciliation dispute status only
        ('none' means no duplicate or ambiguous payment dispute, not a service inspection).
        """
        return gateway.get_payment_status(client_token=client_token, order_id=order_id)

    @server.tool()
    def list_orders(
        client_token: str,
        delivery_date: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List authorized orders for the caller's shop, role, and assignments.

        Note: review_status represents payment reconciliation dispute status only
        ('none' means no duplicate or ambiguous payment dispute, not a service inspection).
        """
        return gateway.list_orders(
            client_token=client_token,
            delivery_date=delivery_date,
            limit=limit,
            offset=offset,
        )

    return server


def build_mcp_http_app(
    gateway: TaviMcpServer,
    *,
    public_base_url: str = "http://127.0.0.1:8000",
) -> tuple[MCPServer, Any]:
    """Build a stateless Streamable HTTP ASGI app for remote MCP clients over HTTPS."""
    server = build_mcp_protocol_server(gateway)
    allowed_hosts = ["127.0.0.1:*", "localhost:*", "testserver", "testserver:*"]
    parsed = urlparse(public_base_url)
    if parsed.hostname and parsed.hostname not in {"127.0.0.1", "localhost"}:
        allowed_hosts.append(parsed.hostname)
        allowed_hosts.append(f"{parsed.hostname}:*")

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
    )
    http_app = server.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        transport_security=security,
    )
    return server, http_app
