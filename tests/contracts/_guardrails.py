from __future__ import annotations

import ipaddress
import socket
from collections.abc import Mapping


class OutboundNetworkBlockedError(RuntimeError):
    """Raised when a test attempts a non-loopback network or DNS operation."""


FORBIDDEN_PROVIDER_ENV_VARS: frozenset[str] = frozenset(
    {
        "PEY_API_KEY",
        "PEY_WEBHOOK_SECRET",
        "PEY_LIVE_API_KEY",
        "PEY_PROD_API_KEY",
        "PEY_ACCOUNT_SECRET",
        "PEY_PRODUCTION_URL",
        "META_APP_SECRET",
        "TAVI_WHATSAPP_ACCESS_TOKEN",
        "TAVI_WHATSAPP_APP_SECRET",
    }
)


def assert_no_live_provider_env(env: Mapping[str, str]) -> None:
    """Fail fast if any provider secret or Pey environment variable is populated during tests."""
    present: list[str] = []
    for key, value in env.items():
        if not value.strip():
            continue
        if key in FORBIDDEN_PROVIDER_ENV_VARS or key.startswith(("PEY_", "WHATSAPP_")):
            present.append(key)
    if present:
        joined = ", ".join(sorted(present))
        raise RuntimeError(
            f"Live or provider environment variables are forbidden in offline tests: {joined}"
        )


def is_loopback_host(host: object) -> bool:
    """Return True only for empty/None or explicit loopback addresses."""
    if host is None:
        return True
    if isinstance(host, bytes):
        try:
            host_str = host.decode("ascii")
        except UnicodeDecodeError:
            return False
    elif isinstance(host, str):
        host_str = host
    else:
        return False

    normalized = host_str.strip().lower()
    if normalized in {"", "localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def is_allowed_socket_target(family: int, address: object) -> bool:
    """Allow only AF_UNIX sockets and loopback INET/INET6 targets."""
    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is not None and family == af_unix:
        return True
    if isinstance(address, tuple) and len(address) >= 1:
        return is_loopback_host(address[0])
    return False
