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

PUBLIC_README = """# TAVI · Coordinación verificable de pedidos y anticipos CoDi

**Capa no custodial** para coordinar pedidos, emitir solicitudes CoDi vía Pey, verificar abonos
por Standard Webhooks y consulta API, y exponer estados auditados por rol desde web móvil, REST
y MCP privado.

## Arranque local rápido

```sh
uv sync --locked --group dev
uv run ruff check . && uv run mypy src tests && uv run lint-imports && uv run pytest -q
```

## Levantar el servidor REST + Web + MCP Streamable HTTP (`/mcp`)

Usa una base de evaluación nueva con datos ficticios. PostgreSQL 17 debe estar disponible.

```sh
createdb -h 127.0.0.1 tavi_evaluation
export TAVI_DATABASE_URL="postgresql://127.0.0.1:5432/tavi_evaluation"
export TAVI_PUBLIC_BASE_URL="http://127.0.0.1:8012"
export TAVI_PORT=8012
export TAVI_ENABLE_DEMO_LOGIN=true
uv run tavi-demo-seed
uv run tavi-server
```

- Ficha para agentes: `GET /ficha` y `GET /.well-known/tavi-agent.json`
- Demostración interactiva con datos ficticios: `GET /simulador`
- Acceso de evaluación con una base de prueba sin credenciales de Pey: `GET /login`
- Servidor MCP remoto (Streamable HTTP): `POST /mcp`
- Servidor MCP local (`stdio`): `uv run tavi-mcp`

Consultar `docs/ENTREGA_PUBLICA.md`, `docs/EVALUACION_SIMULA.md`,
`docs/INVESTIGACION_Y_DECISIONES.md` y `docs/CONTRACT.md` para instrucciones completas de
evaluación, evidencia empírica TAVI-Simula y trazabilidad de diseño.
"""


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
