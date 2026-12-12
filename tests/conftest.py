from __future__ import annotations

import os
import socket
from collections.abc import Iterator
from typing import Any

import pytest

from tests.contracts._guardrails import (
    OutboundNetworkBlockedError,
    assert_no_live_provider_env,
    is_allowed_socket_target,
    is_loopback_host,
)


@pytest.fixture(scope="session", autouse=True)
def enforce_offline_and_no_live_secrets() -> Iterator[None]:
    """Block outbound network/DNS and forbid live Pey credentials for the entire test session."""
    assert_no_live_provider_env(os.environ)

    orig_getaddrinfo = socket.getaddrinfo
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex

    def guarded_getaddrinfo(
        host: bytes | str | None,
        port: bytes | str | int | None,
        family: int = 0,
        type: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> list[Any]:
        if not is_loopback_host(host):
            raise OutboundNetworkBlockedError(
                f"Outbound DNS lookup blocked in offline test suite: {host!r}"
            )
        return orig_getaddrinfo(host, port, family, type, proto, flags)

    def guarded_connect(self: socket.socket, address: Any) -> None:
        if not is_allowed_socket_target(self.family, address):
            raise OutboundNetworkBlockedError(
                f"Outbound network connection blocked in offline test suite: {address!r}"
            )
        orig_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        if not is_allowed_socket_target(self.family, address):
            raise OutboundNetworkBlockedError(
                f"Outbound network connection blocked in offline test suite: {address!r}"
            )
        return orig_connect_ex(self, address)

    socket.getaddrinfo = guarded_getaddrinfo
    socket.socket.connect = guarded_connect  # type: ignore[method-assign,assignment]
    socket.socket.connect_ex = guarded_connect_ex  # type: ignore[method-assign,assignment]
    try:
        yield
    finally:
        socket.getaddrinfo = orig_getaddrinfo
        socket.socket.connect = orig_connect  # type: ignore[method-assign]
        socket.socket.connect_ex = orig_connect_ex  # type: ignore[method-assign]
