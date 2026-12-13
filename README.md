# TAVI · Coordinación verificable de pedidos y anticipos CoDi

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
