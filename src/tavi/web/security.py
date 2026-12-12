from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import Request

from tavi.domain.errors import UnauthorizedError
from tavi.domain.models import ActorContext
from tavi.identity.service import IdentityService

SESSION_COOKIE_NAME = "tavi_session"
CSRF_HEADER_NAME = "x-csrf-token"
_MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PATCH", "PUT", "DELETE"})


def http_origin(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return None
    if not host or parsed.username is not None or parsed.scheme not in {"http", "https"}:
        return None
    hostname = f"[{host}]" if ":" in host else host
    default_port = 443 if parsed.scheme == "https" else 80
    port_suffix = f":{port}" if port is not None and port != default_port else ""
    return f"{parsed.scheme}://{hostname}{port_suffix}"


def authenticate_bearer_or_web(
    request: Request,
    identity: IdentityService,
    *,
    require_web_session: bool = False,
    require_csrf: bool | None = None,
    form_csrf_token: str | None = None,
) -> tuple[ActorContext, str | None]:
    auth_header = request.headers.get("authorization", "")
    if not require_web_session and auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        return identity.authenticate_client_token(token), None

    session_cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if session_cookie:
        enforce_csrf = (
            request.method.upper() in _MUTATING_METHODS if require_csrf is None else require_csrf
        )
        csrf_value = form_csrf_token or request.headers.get(CSRF_HEADER_NAME)
        actor, expected_csrf = identity.authenticate_web_session(
            session_cookie,
            csrf_token=csrf_value,
            require_csrf=enforce_csrf,
        )
        return actor, expected_csrf

    if require_web_session:
        raise UnauthorizedError("Authenticated web session required")

    raise UnauthorizedError("Missing credentials")


def authenticate_person_for_redemption(
    request: Request,
    identity: IdentityService,
) -> str:
    """Resolve authenticated person_id from Bearer identity token or CSRF-verified web session."""
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        return identity.authenticate_person_identity_token(auth_header[7:].strip())

    session_cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if session_cookie:
        actor, _ = identity.authenticate_web_session(
            session_cookie,
            csrf_token=request.headers.get(CSRF_HEADER_NAME),
            require_csrf=True,
        )
        return actor.person_id

    raise UnauthorizedError("Verified identity token or authenticated web session required")
