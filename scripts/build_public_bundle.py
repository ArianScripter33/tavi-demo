from __future__ import annotations

import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

PUBLIC_MANIFEST = Path("scripts/public_bundle_files.txt")
PUBLIC_INCLUDE_PATHS: tuple[str, ...] = (
    "Dockerfile",
    "render.yaml",
    "pyproject.toml",
    ".python-version",
    ".importlinter",
    "uv.lock",
    ".env.example",
    ".github/CODEOWNERS",
    "db",
    "src/tavi",
    "scripts/build_public_bundle.py",
    PUBLIC_MANIFEST.as_posix(),
    "tests",
    "specs/formal/pedidos",
    "docs/CONTRACT.md",
    "docs/MVP.md",
    "docs/SEGURIDAD_Y_DATOS.md",
    "docs/ENTREGA_PUBLICA.md",
    "docs/EVALUACION_SIMULA.md",
    "docs/INVESTIGACION_Y_DECISIONES.md",
)

PRIVATE_PATH_NAMES = frozenset({"research", "outputs", ".private", ".git", "secrets", "work"})
PRIVATE_SUFFIXES = frozenset({".key", ".pem", ".p12", ".pfx"})

PUBLIC_README = (
    "# TAVI · Coordinación verificable de pedidos, anticipos CoDi y permisos por rol\n\n"
    "> **TAVI no busca ser otro bot, sino la herramienta que usan.**\n"
    "> **Capa no custodial** sobre CoDi (vía Pey) y PostgreSQL 17 para microempresas que venden\n"
    "> por WhatsApp, cobran anticipos y coordinan equipo — con entrada cero fricción por chat o\n"
    "> web y servidor **MCP privado (`POST /mcp`, 4 herramientas cerradas)** para conectar\n"
    "> cualquier agente compatible buscando desacoplarnos de costos de inferencia desde el\n"
    "> inicio.\n\n"
    "---\n\n"
    "## 1. Enlaces rápidos para el jurado\n\n"
    "| Recurso | URL / Ruta | Qué permite comprobar |\n"
    "| --- | --- | --- |\n"
    "| **Demo web pública (sin registro)** | https://tavi-demo.onrender.com | "
    "Portada interactiva, flujo de pedidos ficticios `A17` / `B18` y separación Dueña vs. "
    "Cocina. |\n"
    "| **Recorrido guiado (0 clics de login)** | https://tavi-demo.onrender.com/demo | "
    "Explicación paso a paso del conflicto *«¿Chocolate o vainilla?»* y el flujo no custodial. |\n"
    "| **Acceso por roles y código de ayudante** | https://tavi-demo.onrender.com/login | "
    "Entrar como **Dueña**, **Cocina**, o canjear un código `tavi_pilot_...` de 1 solo uso "
    "(`POST /login/helper-code`). |\n"
    "| **Ficha auditable para agentes (MCP)** | https://tavi-demo.onrender.com/ficha | "
    "Contrato cerrado de 4 herramientas MCP, manifiesto `/.well-known/tavi-agent.json` y "
    "revocación individual. |\n"
    "| **Evidencia y verificación** | https://tavi-demo.onrender.com/evidencia | "
    "Resumen de pruebas, TLA+/TLC, TAVI-Simula y prueba real con Pey (`MXN 0.01`). |\n"
    "| **Privacidad y postura LFPDPPP** | https://tavi-demo.onrender.com/privacidad | "
    "Política de minimización Día 0: cero almacenamiento de teléfonos crudos, CLABEs ni "
    "tarjetas. |\n\n"
    "### Videos del proyecto\n\n"
    "- **Demo técnica oficial (`02:54`):** "
    "[Ver en Google Drive]"
    "(https://drive.google.com/file/d/1TGySzcymUmJy6N_e15gOyAx-XtpKVXGv/view?usp=sharing) "
    "- prueba real `MXN 0.01` con Pey, roles, núcleo MCP desacoplado, TAVI-Simula e impacto "
    "CoDi.\n"
    "- **Pieza comercial conceptual (`60 s`, material complementario):** "
    "[Ver en Google Drive]"
    "(https://drive.google.com/file/d/1lzRFJ7fAEQr2q2lXIspS-bnu_E342gRD/view?usp=sharing) "
    "*(dramatización comercial; no sustituye la demo técnica verificada).*\n\n"
    "---\n\n"
    "## 2. Qué está comprobado en producción vs. demo sintética\n\n"
    "TAVI separa explícitamente la evidencia en vivo del entorno público de evaluación:\n\n"
    "| Superficie | Estado verificado | Alcance y límites |\n"
    "| --- | --- | --- |\n"
    "| **CoDi QR vía Pey (`POST /codi/qr`)** | **Liquidado E2E en producción** (`13 dic 2026`) | "
    "Prueba real por **`MXN 0.01`** (folio `A17`, cuenta de pruebas autorizada por escrito por "
    "soporte Pey el `11 dic`): aprobación humana → emisión QR → pago bancario → conciliación "
    "automática → aviso en WhatsApp y saldo pendiente `MXN 0.01`. |\n"
    "| **CoDi Push vía Pey (`POST /codi/pn`)** | **Integración de endpoint verificada** "
    "(`12 dic 2026`) | Solicitud entregada a la app bancaria para `B18`; el banco no completó la "
    "operación y TAVI mantuvo `B18` en estado **pendiente** (demostrando que emitir una "
    "solicitud nunca equivale a acreditar un pago). |\n"
    "| **Demo pública (`tavi-demo.onrender.com`) y WhatsApp Early Beta** | "
    "**Datos 100% sintéticos** | Entorno aislado (`obrador-A` y comercios efímeros `beta-*`) "
    "sin credenciales productivas de Pey y **cero dinero real**. |\n\n"
    "---\n\n"
    "## 3. Arquitectura no custodial y núcleo MCP desacoplado\n\n"
    "1. **Sin custodia ni débitos automáticos:** TAVI nunca toca saldos, nunca almacena "
    "contraseñas bancarias, OTPs, NIPs ni tarjetas, y un LLM **jamás** tiene autoridad para "
    "emitir cobros o cambiar estados de pago. Cada cobro exige confirmación humana explícita en "
    "`/approve/{request_id}` (con firma CSRF + revisión optimista `If-Match`) y autorización "
    "bancaria final del cliente.\n"
    "2. **Aislamiento estricto por rol (`owner` vs. `kitchen`) y por comercio (`shop_id`):**\n"
    "   - **Dueña (`owner`):** registra pedidos, revisa saldos y liquidez, prepara solicitudes "
    "de cobro CoDi, administra agentes MCP y da de alta/baja ayudantes (desde `/panel` o con "
    "**`/ayudante Nombre [Folio]`** en WhatsApp).\n"
    "   - **Ayudante / Cocina (`kitchen`):** accede únicamente a sus folios asignados (folio, "
    "producto y estado verificado `ready_to_prepare`), sin ver nombres de clientes, montos, "
    "saldos ni cuenta bancaria, y recibe rechazo `403` ante cualquier intento de cobro. Puede "
    "vincularse canjeando su código único `tavi_pilot_...` (TTL `1 h`, un solo uso) en `/login` "
    "o reenviándolo directamente al WhatsApp de TAVI.\n"
    "3. **Dos carriles sobre el mismo núcleo PostgreSQL 17:**\n"
    "   - **Entrada cero fricción (microPYME):** operación por texto o notas de voz en WhatsApp "
    "(`/menu`, `/pedido`, `/ayudante`, transcripción efímera en RAM con `gemini-transcribe-1`) "
    "y web móvil.\n"
    "   - **Interoperabilidad abierta (`POST /mcp` y `tavi-mcp` stdio):** 4 herramientas "
    "cerradas (`create_order`, `create_payment_request`, `get_payment_status`, `list_orders`) "
    "con `client_token` revocable individualmente por asistente, permitiendo conectar clientes "
    "externos (Claude Code, Codex u otros agentes compatibles) buscando desacoplarnos de costos "
    "de inferencia desde el inicio.\n\n"
    "---\n\n"
    "## 4. Mercado objetivo, sensibilidad de impacto en CoDi y tesis de escala\n\n"
    "La pastelería de la demostración es únicamente un ejemplo narrativo del dolor operativo "
    "(anticipo previo, comprobantes ambiguos y coordinación entre quien cobra y quien ejecuta). "
    "La tesis de TAVI es multisectorial para microempresas en México (`5.38M` de locales de `0-5` "
    "personas, `73.9%` sin sistema contable; INEGI CE 2024):\n\n"
    "- **Nichos de alta densidad (`> 660,000` locales brutos DENUE `05/2026`, `< 3%` con web):** "
    "salones de uñas y belleza (`296,918`), reposterías y panaderías sobre pedido (subconjunto "
    "de `189,749`), talleres mecánicos y técnicos (`98,052`) y consultorios dentales e "
    "independientes (`76,032`), además de florerías y estéticas caninas (subconjunto objetivo "
    "de citas y encargos con anticipo; excluye mostrador `< MXN 150`).\n"
    "- **Escenario aritmético de impacto sobre CoDi *(ilustrativo, no proyección comercial)*:** "
    "frente a las `4.4M` de operaciones nacionales de CoDi en 2025 (Banxico), activar **`10,000` "
    "comercios** (**`~1.5%`** del censo bruto de esos 4 giros, realizando `20` cobros CoDi/mes "
    "con ticket medio supuesto de `MXN 800`) equivaldría a **`2.4 millones` de operaciones CoDi "
    "(**`~54.5%`** de todo el volumen nacional de CoDi 2025) y un ahorro estimado de "
    "**`MXN 76.8M-134.4M/año`** frente a links de pago de `4%-7%`. El sustituto rival base "
    "(`SPEI` manual `0%`) y los límites empíricos están documentados en "
    "[`docs/INVESTIGACION_Y_DECISIONES.md`](docs/INVESTIGACION_Y_DECISIONES.md).\n"
    "- **Hipótesis de descubrimiento, escala y financiamiento (por validar en campo):**\n"
    "  1. **Descubrir:** trabajo de campo, Reels/TikToks y pauta segmentada por giro sobre "
    "WhatsApp para medir con datos en qué workflows se repite el uso sin ayuda.\n"
    "  2. **Acelerar:** programa de referidos verificados (incentivo activado únicamente tras "
    "cobro CoDi real liquidado de terceros, anti-fraude por diseño) aplicado solo en los perfiles "
    "que demuestren retención real.\n"
    "  3. **Financiar:** validar con datos si el modelo óptimo es suscripción por equipo/permisos "
    "o distribución cofinanciada con neobancos, fintechs y plataformas interesadas en activar "
    "volumen CoDi.\n\n"
    "---\n\n"
    "## 5. Verificación formal, pruebas y seguridad Día 0\n\n"
    "| Dimensión | Evidencia reproducible en este repositorio |\n"
    "| --- | --- |\n"
    "| **Suite automatizada (PostgreSQL 17 real)** | **`165` pruebas** (`uv run pytest -q`): "
    "contratos, concurrencia optimista, idempotencia de webhooks, recuperación ante caídas, "
    "aislamiento cross-tenant/rol, WhatsApp Cloud API y MCP Streamable HTTP. |\n"
    "| **Verificación formal TLA+/TLC** | **`2,448` estados verificados, `0` deadlocks y `0` "
    "errores** sobre invariantes de edición concurrente y pagos "
    "([`specs/formal/pedidos/report.md`](specs/formal/pedidos/report.md)). |\n"
    "| **Fronteras de importación mecánicas** | **`6/6` contratos `import-linter`** "
    "(`.importlinter`): impide que `tavi.mcp`, `tavi.web.kitchen`, `tavi.whatsapp` o "
    "`tavi.domain` importen credenciales Pey, emisión o conciliación. |\n"
    "| **Evaluación adversarial `TAVI-Simula` v2** | **`12/12` (`100%` puntual; IC 95% Wilson "
    "`75.7%-100.0%`, muestra sintética)** en verticales inéditas con `100%` seguridad no "
    "custodial y `0` fugas cross-tenant "
    "([`docs/EVALUACION_SIMULA.md`](docs/EVALUACION_SIMULA.md)). |\n"
    "| **Privacidad Día 0 (LFPDPPP)** | Cero persistencia de teléfonos crudos (solo `SHA-256`), "
    "cero CLABEs/tarjetas en chat o BD, bloqueo preventivo de PII sensible, limitador de tasa "
    "por hash en WhatsApp y redacción estricta en logs "
    "([`docs/SEGURIDAD_Y_DATOS.md`](docs/SEGURIDAD_Y_DATOS.md)). |\n\n"
    "---\n\n"
    "## 6. Arranque local y verificación reproducible\n\n"
    "Requisitos: **Python 3.12+**, [`uv`](https://docs.astral.sh/uv/) y **PostgreSQL 17** "
    "(`initdb` / `pg_ctl` en `PATH` para la suite efímera).\n\n"
    "```sh\n"
    "# 1. Instalar dependencias exactas del lockfile\n"
    "uv sync --locked --group dev\n\n"
    "# 2. Correr todas las puertas de calidad (lint, tipos estrictos, fronteras y 165 pruebas)\n"
    "uv run ruff check .\n"
    "uv run mypy src tests scripts\n"
    "uv run lint-imports\n"
    "uv run pytest -q\n"
    "```\n\n"
    "### Levantar servidor local (REST + Web + WhatsApp + MCP `/mcp`)\n\n"
    "Usa una base de evaluación nueva con datos ficticios (sin credenciales de Pey ni dinero "
    "real):\n\n"
    "```sh\n"
    "createdb -h 127.0.0.1 tavi_evaluation\n"
    'export TAVI_DATABASE_URL="postgresql://127.0.0.1:5432/tavi_evaluation"\n'
    'export TAVI_PUBLIC_BASE_URL="http://127.0.0.1:8012"\n'
    "export TAVI_PORT=8012\n"
    "export TAVI_ENABLE_DEMO_LOGIN=true\n"
    "uv run tavi-demo-seed\n"
    "uv run tavi-server\n"
    "```\n\n"
    "- Portada y simulador interactivo: `GET /` y `GET /simulador`\n"
    "- Login de evaluación y canje de código de ayudante: `GET /login` (`POST /login/demo`, "
    "`POST /login/helper-code`)\n"
    "- Descubrimiento MCP: `GET /ficha` y `GET /.well-known/tavi-agent.json`\n"
    "- Servidor MCP remoto (Streamable HTTP): `POST /mcp` · Servidor MCP local (`stdio`): "
    "`uv run tavi-mcp`\n\n"
    "---\n\n"
    "## 7. Documentación pública incluida\n\n"
    "| Documento | Contenido |\n"
    "| --- | --- |\n"
    "| [`docs/ENTREGA_PUBLICA.md`](docs/ENTREGA_PUBLICA.md) | Guía paso a paso de evaluación "
    "para el jurado (web, MCP, WhatsApp y verificación). |\n"
    "| [`docs/CONTRACT.md`](docs/CONTRACT.md) | Contrato de estados, invariantes financieros, "
    "idempotencia y escenarios C1-C6. |\n"
    "| [`docs/MVP.md`](docs/MVP.md) | Alcance técnico seguro del MVP y separación entre "
    "solicitud de cobro y liquidación. |\n"
    "| [`docs/SEGURIDAD_Y_DATOS.md`](docs/SEGURIDAD_Y_DATOS.md) | Modelo de amenazas, postura "
    "zero-storage (LFPDPPP), criptografía y revocación. |\n"
    "| [`docs/EVALUACION_SIMULA.md`](docs/EVALUACION_SIMULA.md) | Metodología y resultados "
    "empíricos de `TAVI-Simula` (descubrimiento de edge cases y holdout). |\n"
    "| [`docs/INVESTIGACION_Y_DECISIONES.md`](docs/INVESTIGACION_Y_DECISIONES.md) | Evidencia "
    "documental de mercado (Banxico, INEGI, DENUE), sustitutos y criterios de falsación. |\n"
    "| [`specs/formal/pedidos/report.md`](specs/formal/pedidos/report.md) | Especificación TLA+ "
    "y reporte completo de model checking en TLC. |\n\n"
    "---\n\n"
    "## 8. Autoría y transparencia sobre uso de IA\n\n"
    "- **Participante individual:** Arian Pedroza Celis (arquitectura de producto, diseño de "
    "seguridad, integración Pey/WhatsApp/MCP, pruebas productivas y validación integral).\n"
    "- **Uso de IA en desarrollo:** se emplearon herramientas de investigación profunda y "
    "asistencia de ingeniería con IA (Gemini Deep Research, agentes de código y síntesis de voz "
    "para la demo) bajo dirección, revisión línea a línea, verificación formal TLA+ y pruebas "
    "automatizadas del autor. Matrices de falsación y fuentes primarias verificables disponibles "
    "bajo solicitud al jurado.\n"
)


def _manifest_sources(repo_root: Path) -> list[Path]:
    if any((repo_root / part).is_symlink() for part in (PUBLIC_MANIFEST, PUBLIC_MANIFEST.parent)):
        raise RuntimeError("Symlink in public manifest path")
    files = []
    for line in (repo_root / PUBLIC_MANIFEST).read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        path = Path(entry)
        if (
            path.is_absolute()
            or ".." in path.parts
            or any(part in PRIVATE_PATH_NAMES for part in path.parts)
            or (path.name.startswith(".env") and path != Path(".env.example"))
            or path.suffix.lower() in PRIVATE_SUFFIXES
            or not any(path.is_relative_to(root) for root in PUBLIC_INCLUDE_PATHS)
        ):
            raise RuntimeError(f"Private or unapproved path in public manifest: {entry}")
        if any((repo_root / part).is_symlink() for part in (path, *path.parents)):
            raise RuntimeError(f"Symlink in public source path: {entry}")
        if not (repo_root / path).is_file():
            raise FileNotFoundError(f"Missing public manifest file: {entry}")
        files.append(path)
    return files


def build_public_bundle(repo_root: Path, output_dir: Path) -> list[str]:
    """Export strictly positive-listed public deliverable files without internal history."""
    repo_root = repo_root.resolve()
    if output_dir.is_symlink() or (output_dir.exists() and not output_dir.is_dir()):
        raise ValueError("Public bundle output must be a directory")
    output_dir = output_dir.resolve()
    allowed_paths = [repo_root / rel for rel in PUBLIC_INCLUDE_PATHS]
    if any(
        output_dir.is_relative_to(path) or path.is_relative_to(output_dir) for path in allowed_paths
    ):
        raise ValueError("Public bundle output overlaps a source path")
    sources = _manifest_sources(repo_root)

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".tavi-bundle-", dir=output_dir.parent) as temp:
        staged = Path(temp) / "bundle"
        for rel in sources:
            dest = staged / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(repo_root / rel, dest, follow_symlinks=False)
            if dest.is_symlink():
                raise RuntimeError(f"Symlink in staged public bundle: {rel}")

        (staged / "README.md").write_text(PUBLIC_README, encoding="utf-8")

        previous = Path(temp) / "previous"
        if output_dir.exists():
            output_dir.rename(previous)
        try:
            staged.rename(output_dir)
        except OSError:
            if previous.exists():
                previous.rename(output_dir)
            raise
    return sorted({"README.md", *(path.as_posix() for path in sources)})


def main() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    output_dir = repo_root / "work" / "public_bundle"
    exported = build_public_bundle(repo_root, output_dir)
    sys.stdout.write(
        f"Public bundle created at {output_dir} with {len(exported)} allowlisted files.\n"
    )


if __name__ == "__main__":
    main()
