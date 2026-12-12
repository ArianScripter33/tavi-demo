from __future__ import annotations

from tavi.db.migrations import apply_migrations
from tavi.identity.service import IdentityService
from tavi.mcp.server import TaviMcpServer
from tavi.orders.service import OrderService
from tavi.runtime.settings import RuntimeSettings
from tavi.web.mcp_runtime import build_mcp_protocol_server


def main() -> None:
    settings = RuntimeSettings.from_env()
    apply_migrations(settings.database_url)
    identity = IdentityService(settings.database_url)
    orders = OrderService(settings.database_url, identity)
    server = build_mcp_protocol_server(TaviMcpServer(identity, orders))
    server.run(transport="stdio")
