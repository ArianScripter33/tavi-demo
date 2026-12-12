from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from pathlib import Path

from psycopg import Error
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from tavi.db.connection import transaction
from tavi.domain.errors import NotFoundError, ValidationError
from tavi.domain.models import Role
from tavi.domain.money import require_positive_cents
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService

PILOT_SHOP = "c6-obrador"
PILOT_OWNER = "c6-duena"
PILOT_COOK = "c6-cocina"
_ACCESS_DIR = Path(__file__).resolve().parents[3] / ".private" / "c6"
_PEY_ACCOUNT_ID = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")
_PILOT_ROLES: tuple[tuple[str, Role, str], ...] = (
    (PILOT_OWNER, "owner", "Dueña del piloto"),
    (PILOT_COOK, "kitchen", "Cocina del piloto"),
)


def _local_pilot_dsn(dsn: str) -> str:
    try:
        settings = conninfo_to_dict(dsn)
    except Error:
        raise ValidationError("La conexión del piloto no tiene un formato válido") from None
    host = settings.get("host", "")
    loopback = "127.0.0.1" if host == "localhost" else host
    if (
        loopback not in {"127.0.0.1", "::1"}
        or settings.get("hostaddr", loopback) != loopback
        or not settings.get("dbname")
        or "service" in settings
    ):
        raise ValidationError("Indica un host local y una base de datos dedicada al piloto")
    return make_conninfo(dsn, hostaddr=loopback)


def prepare_pilot(dsn: str, *, deposit_cents: int) -> None:
    require_positive_cents(deposit_cents, field_name="deposit_cents")
    total_cents = require_positive_cents(deposit_cents * 2, field_name="total_cents")
    dsn = _local_pilot_dsn(dsn)
    with transaction(dsn) as conn:
        if conn.execute("SELECT id FROM shops LIMIT 1").fetchone() is not None:
            raise ValidationError("El piloto necesita una base dedicada sin comercios existentes")

    identity = IdentityService(dsn)
    identity.create_shop(shop_id=PILOT_SHOP, name="Obrador C6")
    for person_id, role, name in _PILOT_ROLES:
        identity.create_person(
            person_id=person_id,
            external_issuer="urn:tavi:pilot:operator",
            external_sub=person_id,
            display_name=name,
        )
        identity.add_membership(shop_id=PILOT_SHOP, person_id=person_id, role=role)

    _, setup_token, _ = identity.create_web_session(
        shop_id=PILOT_SHOP, person_id=PILOT_OWNER, ttl_hours=1
    )
    owner, _ = identity.authenticate_web_session(setup_token)
    orders = OrderService(dsn, identity)
    try:
        for order_id, alias, product in (
            ("A17", "Ana", "Pastel de chocolate"),
            ("B18", "Luis", "Pastel de vainilla"),
        ):
            orders.create_order(
                actor=owner,
                idempotency_key=f"c6-order-{order_id}",
                order_id=order_id,
                reference=order_id,
                customer_alias=alias,
                product=product,
                total_cents=total_cents,
                deposit_cents=deposit_cents,
            )
        identity.assign_order_to_person(shop_id=PILOT_SHOP, order_id="A17", person_id=PILOT_COOK)
    finally:
        identity.revoke_web_session(actor=owner)


def write_pilot_access(dsn: str, directory: Path) -> Path:
    identity = IdentityService(_local_pilot_dsn(dsn))
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix="accesos-", suffix=".txt", dir=directory, delete=False
    ) as access:
        path = Path(access.name)
        try:
            owner_code = identity.issue_pilot_access_code(shop_id=PILOT_SHOP, person_id=PILOT_OWNER)
            cook_code = identity.issue_pilot_access_code(shop_id=PILOT_SHOP, person_id=PILOT_COOK)
            access.write(f"duena={owner_code}\ncocina={cook_code}\n")
        except Exception:
            path.unlink(missing_ok=True)
            raise
    return path


def bind_pilot_destination(dsn: str, *, bank_account_id: str) -> None:
    account_id = bank_account_id.strip()
    if not _PEY_ACCOUNT_ID.fullmatch(account_id):
        raise ValidationError("Indica el bankAccountId (ULID) de la cuenta activa en Pey.")
    IdentityService(_local_pilot_dsn(dsn)).set_shop_bank_account_status(
        shop_id=PILOT_SHOP,
        active_bank_account_id=account_id,
        bank_account_active=True,
        masked_destination=f"Destino CoDi ****{account_id[-4:]}",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Preparar los accesos privados del piloto C6.")
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", help="Crear el caso en una base nueva y dedicada.")
    prepare.add_argument("--deposit-cents", type=int, required=True)
    commands.add_parser("access", help="Emitir códigos nuevos para el piloto existente.")
    commands.add_parser(
        "bind-destination", help="Guardar en la base local el destino ya verificado en Pey."
    )
    args = parser.parse_args()
    dsn = os.environ.get("TAVI_C6_DATABASE_URL")
    if not dsn:
        parser.error("Configura TAVI_C6_DATABASE_URL con la base dedicada al piloto.")

    try:
        if args.command == "bind-destination":
            bind_pilot_destination(
                dsn, bank_account_id=os.environ.get("TAVI_C6_BANK_ACCOUNT_ID", "")
            )
            sys.stdout.write("Destino CoDi configurado en la base local.\n")
            return
        if args.command == "prepare":
            prepare_pilot(dsn, deposit_cents=args.deposit_cents)
        access_path = write_pilot_access(dsn, _ACCESS_DIR)
    except (ValidationError, NotFoundError) as exc:
        parser.error(str(exc))
    except Error:
        parser.error("Revisa que la base local exista y esté migrada para el piloto.")

    sys.stdout.write(f"Accesos privados de un solo uso guardados en {access_path}\n")


if __name__ == "__main__":
    main()
