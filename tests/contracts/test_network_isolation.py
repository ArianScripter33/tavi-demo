from __future__ import annotations

import socket

import pytest

from tests.contracts._guardrails import (
    OutboundNetworkBlockedError,
    assert_no_live_provider_env,
    is_allowed_socket_target,
)

pytestmark = pytest.mark.contract


def test_outbound_dns_and_ip_connections_are_blocked_in_pytest() -> None:
    with pytest.raises(OutboundNetworkBlockedError):
        socket.create_connection(("api.pey.mx", 443), timeout=1)

    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock,
        pytest.raises(OutboundNetworkBlockedError),
    ):
        sock.connect(("1.1.1.1", 443))


def test_loopback_and_unix_sockets_are_allowed_while_public_targets_are_denied() -> None:
    assert is_allowed_socket_target(socket.AF_INET, ("127.0.0.1", 5432)) is True
    assert is_allowed_socket_target(socket.AF_INET, ("localhost", 5432)) is True
    assert is_allowed_socket_target(socket.AF_INET6, ("::1", 5432, 0, 0)) is True
    assert is_allowed_socket_target(socket.AF_UNIX, "/tmp/pg.sock") is True  # noqa: S108

    assert is_allowed_socket_target(socket.AF_INET, ("1.1.1.1", 443)) is False
    assert is_allowed_socket_target(socket.AF_INET, ("api.pey.mx", 443)) is False


def test_live_provider_env_guardrail_rejects_pey_variables() -> None:
    assert_no_live_provider_env({"PATH": "/usr/bin", "TAVI_ENV": "synthetic_offline"})

    with pytest.raises(RuntimeError, match="PEY_API_KEY"):
        assert_no_live_provider_env({"PEY_API_KEY": "synthetic-guard-check"})

    with pytest.raises(RuntimeError, match="PEY_WEBHOOK_SECRET"):
        assert_no_live_provider_env({"PEY_WEBHOOK_SECRET": "synthetic-guard-check"})
