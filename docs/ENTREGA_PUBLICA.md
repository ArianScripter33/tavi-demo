# TAVI · Guía de Entrega Pública y Despliegue (`pey.build`)

**Objetivo:** entregar una revisión limpia y reproducible en la categoría general del hackatón
(**cierre: 15 de diciembre de 2026, 23:59 CDMX**), separando el paquete público del repositorio
interno de investigación.

---

## 1. Lista positiva de archivos públicos vs excluidos

El empaquetador `scripts/build_public_bundle.py` genera `work/public_bundle/` a partir del
[manifiesto de archivos aprobados](../scripts/public_bundle_files.txt). Rechaza enlaces simbólicos
y rutas privadas en el manifiesto. La copia anterior se reemplaza al completar la siguiente.

| Incluido en el paquete público | Excluido estrictamente |
| --- | --- |
| Archivos aprobados de `src/tavi/`, `db/`, `tests/` y `specs/formal/pedidos/` | `research/`, `outputs/`, `.private/`, `.git/` (historial interno) |
| `scripts/build_public_bundle.py` y su manifiesto | Ensayos internos y archivos locales fuera del manifiesto |
| `pyproject.toml`, `.python-version`, `.importlinter`, `uv.lock`, `.env.example`, `.github/CODEOWNERS` | `.env`, `.env.*`, `secrets/`, credenciales reales o exportaciones bancarias |
| `docs/CONTRACT.md`, `docs/MVP.md`, `docs/SEGURIDAD_Y_DATOS.md`, `docs/ENTREGA_PUBLICA.md`, `docs/EVALUACION_SIMULA.md`, `docs/INVESTIGACION_Y_DECISIONES.md` + `README.md` público generado | `docs/SINTESIS_ESTRATEGICA.md`, `docs/ADOPCION_Y_FINANCIAMIENTO.md`, `docs/DIRECCION_CREATIVA.md`, `docs/CODEX_HANDOFF.md`, `docs/FEATURE_MAP.md` |

Generar el paquete limpio:

```sh
uv run --locked python scripts/build_public_bundle.py
```

---

## 2. Arranque local del entorno de evaluación

### Paso A · Crear una base de datos exclusiva para la evaluación

```sh
createdb -h 127.0.0.1 tavi_evaluation
export TAVI_DATABASE_URL="postgresql://127.0.0.1:5432/tavi_evaluation"
export TAVI_PUBLIC_BASE_URL="http://127.0.0.1:8012"
export TAVI_HOST="127.0.0.1"
export TAVI_PORT="8012"
export TAVI_ENABLE_DEMO_LOGIN=true
```

Usa una base nueva que sólo contenga datos sintéticos. El servidor rechaza
`TAVI_ENABLE_DEMO_LOGIN=true` o `TAVI_ENABLE_WHATSAPP_SELF_SERVE_BETA=true` si también se
configura cualquier credencial real de Pey (`TAVI_PEY_*`); en modo Early Beta sintético sin Pey,
puede habilitarse opcionalmente WhatsApp Cloud API y OpenRouter con comercios aislados `beta-*`.

### Paso B · Sembrar demo y arrancar el servidor

```sh
uv run tavi-demo-seed
uv run tavi-server
```

Superficies expuestas (también verificables en vivo con datos sintéticos en `https://tavi-demo.onrender.com`):
- `GET /healthz` y `GET /privacidad` — verificación de salud del servicio y aviso de privacidad público (requerido para Meta Live Mode).
- `GET /` — portada móvil con comparación de los anticipos de Ana y Luis y toggle cero-JS Vista Dueña / Vista Cocina.
- `GET /simulador` — recorrido conversacional interactivo con las 6 verticales ganadoras DR-14 (repostería, uñas, técnico AC, fisioterapeuta, florería y estética canina).
- `GET /demo` y `GET /ejemplo` — recorridos paso a paso en HTML puro (sin JavaScript ni permisos de cobro).
- `GET /evidencia` — evidencia formal TLA+/TLC (`2,448` estados) y `6/6` contratos `import-linter`.
- `GET /ficha` y `GET /.well-known/tavi-agent.json` — ficha inequívoca de descubrimiento para Muse, Codex o Claude.
- `GET /login`, `GET /beta/enter`, `GET /panel`, `POST /panel/helpers`, `GET /chat`, `GET /cocina`, `GET /onboarding-codi`, `GET/POST /approve/{id}` (QR PNG o Push CoDi con CSRF y teléfono efímero) y `POST /approve/{id}/simulate-paid` (solo en modo sintético; `403 Forbidden` si existe emisor Pey real).
- `POST /mcp` — servidor MCP remoto (Streamable HTTP JSON-RPC 2.0) con las 4 herramientas cerradas (`create_order`, `create_payment_request`, `get_payment_status`, `list_orders`).
- `GET` y `POST /callbacks/whatsapp` — adaptador opcional de WhatsApp Business Cloud API (`hub.challenge`, firma `X-Hub-Signature-256`, filtro `phone_number_id`, dedupe `wamid`, memoria multi-turno `db/010`, modo opcional Early Beta multi-tenant `beta-*`, entrega automática de QR PNG en 2 burbujas, flujo sin autoaprobación, alerta aislada a ayudantes y revocación inmediata).
- `POST /callbacks/pey/{binding}` — con el adaptador habilitado, guarda el aviso firmado (`codi.qr.payment_received`, `codi.pn.payment_received`, `bank_account.updated`). El servidor inicia un trabajador que recupera pendientes y verifica la transacción antes de aplicar el abono (anticipo y saldo en `db/009`).

### Paso C · Conectar cliente MCP local (`stdio`)

```sh
uv run tavi-mcp
```

---

## 3. Borrador de descripción para `pey.build` (≤ 500 palabras)

**TAVI** es una capa no custodial de coordinación de pedidos y verificación de anticipos CoDi
construida sobre la API de Pey, PostgreSQL y el Model Context Protocol (MCP).

**Problema.** En negocios que venden por chat (como pastelerías, estudios o comercios por encargo),
es común tener dos pedidos abiertos con el mismo importe de anticipo (por ejemplo, dos pasteles de
MXN 350). Aunque el abono llegue al banco, el equipo de producción o cocina no sabe cuál de los dos
pedidos quedó cubierto sin interrumpir a quien controla la cuenta bancaria o arriesgarse a preparar
el pedido equivocado.

**Solución.** TAVI separa claramente la conversación del control financiero:
1. La dueña registra pedidos y prepara solicitudes de anticipo desde su agente autorizado vía MCP
   privado o REST.
2. La aprobación de emisión ocurre exclusivamente en una pantalla web autenticada con protección
   CSRF y vínculo exacto al comercio, cuenta destino, importe, moneda y versión del pedido.
3. Un adaptador aislado emite el QR CoDi (`POST /codi/qr`) o notificación Push CoDi (`POST /codi/pn`,
   con celular efímero jamás persistido) en Pey con reserva atómica previa (`reserved -> in_flight`)
   para evitar duplicados o reemisiones a ciegas ante timeouts (`outcome_unknown`).
4. El comprador autoriza el pago en su banco. TAVI nunca custodia fondos ni ejecuta débitos
   automáticos.
5. Un trabajador de conciliación verifica la firma Standard Webhooks en bytes crudos, descarta datos
   bancarios del pagador, coteja la transacción mediante `GET /transaction/{id}` (y recuperación
   paginada por `GET /transaction/codi/qr/{id}`), soporta anticipo y saldo (`db/009`) y libera
   únicamente el pedido correspondiente.
6. La dueña consulta en su mismo chat qué pedido puede empezar y liquidez pendiente; cocina y la
   alerta proactiva del ayudante muestran únicamente folio, producto y estado verificado sin alias
   del cliente ni datos bancarios.

**Rigor técnico.** La edición concurrente cuenta con modelo formal TLA+/TLC verificado (2,448
estados distintos, 0 errores), pruebas reales con dos conexiones PostgreSQL 17, fuzzing por
propiedades con Hypothesis y fronteras de importación mecánicas (`import-linter`) que impiden que
MCP o la vista de cocina accedan a credenciales de Pey o al estado financiero.

---

## 4. Borrador de instrucciones de evaluación para el jurado (≤ 1,000 palabras)

1. **Verificación automatizada offline (sin credenciales reales ni salida a internet):**
   ```sh
   uv sync --locked --group dev
   uv run ruff check .
   uv run ruff format --check .
   uv run mypy src tests scripts
   uv run lint-imports
   uv run pytest -q
   ```
   El arnés levanta un clúster temporal de PostgreSQL 17 en loopback, bloquea cualquier conexión
   saliente no-loopback (`tests/conftest.py`) y ejecuta `163` pruebas de contrato, concurrencia,
   emisión QR/Push, conciliación (anticipo y saldo), Early Beta multi-tenant (rate-limiter y notas
   de voz `gemini-transcribe-1`), journeys E2E, recuperación, propiedades Hypothesis y seguridad negativa.
   La prueba de arranque e integración se puede repetir con
   `uv run pytest -q tests/journeys/test_runtime_and_bundle.py -k automatically`.
   Comprueba dos solicitudes de MXN 350, un aviso firmado de prueba, una sola aplicación y dos
   vistas con permisos distintos. El proveedor HTTP de esta prueba es sintético.

2. **Verificación de descubrimiento e interfaz pública:**
   - Abrir `/` y seguir «Ver cómo funciona» a `/simulador`. Tras simular la confirmación de Ana,
     A17 queda listo para preparar y B18 sigue esperando anticipo. `/demo` muestra el recorrido
     por pasos con un QR de ejemplo. `/ficha` y `/.well-known/tavi-agent.json` sirven para revisión.
   - En entorno de evaluación con `TAVI_ENABLE_DEMO_LOGIN=true`, abrir `/login` para entrar como
     Dueña (`/chat`) o Cocina (`/cocina`) sin datos reales ni salida bancaria.

3. **Prueba del servidor MCP privado (`POST /mcp` o `tavi-mcp`):**
   - Listar herramientas (`tools/list`) y comprobar que solo existen 4 herramientas:
     `create_order`, `create_payment_request`, `get_payment_status` y `list_orders`.
   - Consultar `list_orders` con el token de prueba de dueña (`A17` y `B18`) y con el token de cocina
     (solo `A17`, sin `customer_alias` ni campos bancarios).
   - Revocar un token de cliente y confirmar que pierde acceso inmediatamente mientras otro cliente
     del mismo usuario conserva continuidad.

4. **Operación productiva con Pey (`C6`):**
   - El ensayo del 9 de diciembre registró un abono real de MXN 0.01 y lo dejó en revisión porque el
     aviso de la cuenta de prueba llegó con `bankAccountId: null`. El 11 de diciembre el soporte de
     Pey autorizó por escrito usar la cuenta de pruebas para la entrega; TAVI implementó la
     correlación estricta por `externalMetadata.tavi_attempt_ref` bajo
     `TAVI_PEY_ALLOW_TEST_ACCOUNT_NULL_ID=true`. El video oficial acredita el cobro real en
     producción y la transición verificada de A17.

---

## 5. Declaración de componentes previos y de terceros

### Código original desarrollado para el hackatón
- Todo el núcleo de dominio, migraciones PostgreSQL (`db/001`–`db/010`), servicios de identidad,
  pedidos concurrentes, adaptador de Pey (QR + Push + onboarding), trabajador de conciliación, rutas
  web/REST, servidor MCP privado, empaquetador público, especificación formal
  `specs/formal/pedidos/OrderEdits.tla` y suite de pruebas (`tests/`, `163` pruebas) fueron escritos
  originalmente por el autor (participante único: Arian Pedroza) para este proyecto.

### Dependencias de código abierto y herramientas de terceros
- **Runtime:** Python 3.12, FastAPI, Uvicorn, PostgreSQL 17, `psycopg` (psycopg 3), Pydantic v2,
  `httpx`, `standardwebhooks` (verificación HMAC Standard Webhooks), `mcp` (Model Context Protocol
  Python SDK 2.x), `python-multipart` y `segno` (generación local SVG y PNG RGB 8-bit de códigos QR CoDi).
- **Verificación y calidad:** `pytest`, `hypothesis`, `ruff`, `mypy`, `import-linter` y `tla2tools`
  (TLC 2.19) para verificación formal local del modelo de edición concurrente.
- **API externa:** API CoDi y webhooks de **Pey** (`docs.pey.mx`). No se reutiliza ni copia código
  de terceros competidores.
- **Adaptadores opcionales:** WhatsApp Business Cloud API, OpenRouter y Google Gemini API
  (`gemini-transcribe-1` para transcripción efímera en memoria de notas de voz). La evaluación local
  desactiva esos adaptadores y usa el enrutador conversacional local.
- **Herramientas de asistencia en investigación y desarrollo:** Se utilizaron herramientas de
  investigación asistida (Gemini Deep Research) y asistentes de codificación y auditoría bajo
  arquitectura, decisiones de producto, revisión de código, modelado formal TLA+/TLC y verificación
  determinista dirigidas íntegramente por el autor.
