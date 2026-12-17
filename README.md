# TAVI · Coordinación verificable de pedidos, anticipos CoDi y permisos por rol

> **TAVI no busca ser otro bot, sino la herramienta que usan.**
> **Capa no custodial** sobre CoDi (vía Pey) y PostgreSQL 17 para microempresas que venden
> por WhatsApp, cobran anticipos y coordinan equipo — con entrada cero fricción por chat o
> web y servidor **MCP privado (`POST /mcp`, 4 herramientas cerradas)** para conectar
> cualquier agente compatible buscando desacoplarnos de costos de inferencia desde el
> inicio.

---

## 1. Enlaces rápidos para el jurado

| Recurso | URL / Ruta | Qué permite comprobar |
| --- | --- | --- |
| **Demo web pública (sin registro)** | https://tavi-demo.onrender.com | Portada interactiva, flujo de pedidos ficticios `A17` / `B18` y separación Dueña vs. Cocina. |
| **Recorrido guiado (0 clics de login)** | https://tavi-demo.onrender.com/demo | Explicación paso a paso del conflicto *«¿Chocolate o vainilla?»* y el flujo no custodial. |
| **Acceso por roles y código de ayudante** | https://tavi-demo.onrender.com/login | Entrar como **Dueña**, **Cocina**, o canjear un código `tavi_pilot_...` de 1 solo uso (`POST /login/helper-code`). |
| **Ficha auditable para agentes (MCP)** | https://tavi-demo.onrender.com/ficha | Contrato cerrado de 4 herramientas MCP, manifiesto `/.well-known/tavi-agent.json` y revocación individual. |
| **Evidencia y verificación** | https://tavi-demo.onrender.com/evidencia | Resumen de pruebas, TLA+/TLC, TAVI-Simula y prueba real con Pey (`MXN 0.01`). |
| **Privacidad y postura LFPDPPP** | https://tavi-demo.onrender.com/privacidad | Política de minimización Día 0: cero almacenamiento de teléfonos crudos, CLABEs ni tarjetas. |

### Videos del proyecto

- **Demo técnica oficial (`02:54`):** [Ver en Google Drive](https://drive.google.com/file/d/1TGySzcymUmJy6N_e15gOyAx-XtpKVXGv/view?usp=sharing) - prueba real `MXN 0.01` con Pey, roles, núcleo MCP desacoplado, TAVI-Simula e impacto CoDi.
- **Pieza comercial conceptual (`60 s`, material complementario):** [Ver en Google Drive](https://drive.google.com/file/d/1lzRFJ7fAEQr2q2lXIspS-bnu_E342gRD/view?usp=sharing) *(dramatización comercial; no sustituye la demo técnica verificada).*

---

## 2. Qué está comprobado en producción vs. demo sintética

TAVI separa explícitamente la evidencia en vivo del entorno público de evaluación:

| Superficie | Estado verificado | Alcance y límites |
| --- | --- | --- |
| **CoDi QR vía Pey (`POST /codi/qr`)** | **Liquidado E2E en producción** (`13 dic 2026`) | Prueba real por **`MXN 0.01`** (folio `A17`, cuenta de pruebas autorizada por escrito por soporte Pey el `11 dic`): aprobación humana → emisión QR → pago bancario → conciliación automática → aviso en WhatsApp y saldo pendiente `MXN 0.01`. |
| **CoDi Push vía Pey (`POST /codi/pn`)** | **Integración de endpoint verificada** (`12 dic 2026`) | Solicitud entregada a la app bancaria para `B18`; el banco no completó la operación y TAVI mantuvo `B18` en estado **pendiente** (demostrando que emitir una solicitud nunca equivale a acreditar un pago). |
| **Demo pública (`tavi-demo.onrender.com`) y WhatsApp Early Beta** | **Datos 100% sintéticos** | Entorno aislado (`obrador-A` y comercios efímeros `beta-*`) sin credenciales productivas de Pey y **cero dinero real**. |

---

## 3. Arquitectura no custodial y núcleo MCP desacoplado

1. **Sin custodia ni débitos automáticos:** TAVI nunca toca saldos, nunca almacena contraseñas bancarias, OTPs, NIPs ni tarjetas, y un LLM **jamás** tiene autoridad para emitir cobros o cambiar estados de pago. Cada cobro exige confirmación humana explícita en `/approve/{request_id}` (con firma CSRF + revisión optimista `If-Match`) y autorización bancaria final del cliente.
2. **Aislamiento estricto por rol (`owner` vs. `kitchen`) y por comercio (`shop_id`):**
   - **Dueña (`owner`):** registra pedidos, revisa saldos y liquidez, prepara solicitudes de cobro CoDi, administra agentes MCP y da de alta/baja ayudantes (desde `/panel` o con **`/ayudante Nombre [Folio]`** en WhatsApp).
   - **Ayudante / Cocina (`kitchen`):** accede únicamente a sus folios asignados (folio, producto y estado verificado `ready_to_prepare`), sin ver nombres de clientes, montos, saldos ni cuenta bancaria, y recibe rechazo `403` ante cualquier intento de cobro. Puede vincularse canjeando su código único `tavi_pilot_...` (TTL `1 h`, un solo uso) en `/login` o reenviándolo directamente al WhatsApp de TAVI.
3. **Dos carriles sobre el mismo núcleo PostgreSQL 17:**
   - **Entrada cero fricción (microPYME):** operación por texto o notas de voz en WhatsApp (`/menu`, `/pedido`, `/ayudante`, transcripción efímera en RAM con `gemini-transcribe-1`) y web móvil.
   - **Interoperabilidad abierta (`POST /mcp` y `tavi-mcp` stdio):** 4 herramientas cerradas (`create_order`, `create_payment_request`, `get_payment_status`, `list_orders`) con `client_token` revocable individualmente por asistente, permitiendo conectar clientes externos (Claude Code, Codex u otros agentes compatibles) buscando desacoplarnos de costos de inferencia desde el inicio.

---

## 4. Mercado objetivo, sensibilidad de impacto en CoDi y tesis de escala

La pastelería de la demostración es únicamente un ejemplo narrativo del dolor operativo (anticipo previo, comprobantes ambiguos y coordinación entre quien cobra y quien ejecuta). La tesis de TAVI es multisectorial para microempresas en México (`5.38M` de locales de `0-5` personas, `73.9%` sin sistema contable; INEGI CE 2024):

- **Nichos de alta densidad (`> 660,000` locales brutos DENUE `05/2026`, `< 3%` con web):** salones de uñas y belleza (`296,918`), reposterías y panaderías sobre pedido (subconjunto de `189,749`), talleres mecánicos y técnicos (`98,052`) y consultorios dentales e independientes (`76,032`), además de florerías y estéticas caninas (subconjunto objetivo de citas y encargos con anticipo; excluye mostrador `< MXN 150`).
- **Escenario aritmético de impacto sobre CoDi *(ilustrativo, no proyección comercial)*:** frente a las `4.4M` de operaciones nacionales de CoDi en 2025 (Banxico), activar **`10,000` comercios** (**`~1.5%`** del censo bruto de esos 4 giros, realizando `20` cobros CoDi/mes con ticket medio supuesto de `MXN 800`) equivaldría a **`2.4 millones` de operaciones CoDi (**`~54.5%`** de todo el volumen nacional de CoDi 2025) y un ahorro estimado de **`MXN 76.8M-134.4M/año`** frente a links de pago de `4%-7%`. El sustituto rival base (`SPEI` manual `0%`) y los límites empíricos están documentados en [`docs/INVESTIGACION_Y_DECISIONES.md`](docs/INVESTIGACION_Y_DECISIONES.md).
- **Hipótesis de descubrimiento, escala y financiamiento (por validar en campo):**
  1. **Descubrir:** trabajo de campo, Reels/TikToks y pauta segmentada por giro sobre WhatsApp para medir con datos en qué workflows se repite el uso sin ayuda.
  2. **Acelerar:** programa de referidos verificados (incentivo activado únicamente tras cobro CoDi real liquidado de terceros, anti-fraude por diseño) aplicado solo en los perfiles que demuestren retención real.
  3. **Financiar:** validar con datos si el modelo óptimo es suscripción por equipo/permisos o distribución cofinanciada con neobancos, fintechs y plataformas interesadas en activar volumen CoDi.

---

## 5. Verificación formal, pruebas y seguridad Día 0

| Dimensión | Evidencia reproducible en este repositorio |
| --- | --- |
| **Suite automatizada (PostgreSQL 17 real)** | **`165` pruebas** (`uv run pytest -q`): contratos, concurrencia optimista, idempotencia de webhooks, recuperación ante caídas, aislamiento cross-tenant/rol, WhatsApp Cloud API y MCP Streamable HTTP. |
| **Verificación formal TLA+/TLC** | **`2,448` estados verificados, `0` deadlocks y `0` errores** sobre invariantes de edición concurrente y pagos ([`specs/formal/pedidos/report.md`](specs/formal/pedidos/report.md)). |
| **Fronteras de importación mecánicas** | **`6/6` contratos `import-linter`** (`.importlinter`): impide que `tavi.mcp`, `tavi.web.kitchen`, `tavi.whatsapp` o `tavi.domain` importen credenciales Pey, emisión o conciliación. |
| **Evaluación adversarial `TAVI-Simula` v2** | **`12/12` (`100%` puntual; IC 95% Wilson `75.7%-100.0%`, muestra sintética)** en verticales inéditas con `100%` seguridad no custodial y `0` fugas cross-tenant ([`docs/EVALUACION_SIMULA.md`](docs/EVALUACION_SIMULA.md)). |
| **Privacidad Día 0 (LFPDPPP)** | Cero persistencia de teléfonos crudos (solo `SHA-256`), cero CLABEs/tarjetas en chat o BD, bloqueo preventivo de PII sensible, limitador de tasa por hash en WhatsApp y redacción estricta en logs ([`docs/SEGURIDAD_Y_DATOS.md`](docs/SEGURIDAD_Y_DATOS.md)). |

---

## 6. Arranque local y verificación reproducible

Requisitos: **Python 3.12+**, [`uv`](https://docs.astral.sh/uv/) y **PostgreSQL 17** (`initdb` / `pg_ctl` en `PATH` para la suite efímera).

```sh
# 1. Instalar dependencias exactas del lockfile
uv sync --locked --group dev

# 2. Correr todas las puertas de calidad (lint, tipos estrictos, fronteras y 165 pruebas)
uv run ruff check .
uv run mypy src tests scripts
uv run lint-imports
uv run pytest -q
```

### Levantar servidor local (REST + Web + WhatsApp + MCP `/mcp`)

Usa una base de evaluación nueva con datos ficticios (sin credenciales de Pey ni dinero real):

```sh
createdb -h 127.0.0.1 tavi_evaluation
export TAVI_DATABASE_URL="postgresql://127.0.0.1:5432/tavi_evaluation"
export TAVI_PUBLIC_BASE_URL="http://127.0.0.1:8012"
export TAVI_PORT=8012
export TAVI_ENABLE_DEMO_LOGIN=true
uv run tavi-demo-seed
uv run tavi-server
```

- Portada y simulador interactivo: `GET /` y `GET /simulador`
- Login de evaluación y canje de código de ayudante: `GET /login` (`POST /login/demo`, `POST /login/helper-code`)
- Descubrimiento MCP: `GET /ficha` y `GET /.well-known/tavi-agent.json`
- Servidor MCP remoto (Streamable HTTP): `POST /mcp` · Servidor MCP local (`stdio`): `uv run tavi-mcp`

---

## 7. Documentación pública incluida

| Documento | Contenido |
| --- | --- |
| [`docs/ENTREGA_PUBLICA.md`](docs/ENTREGA_PUBLICA.md) | Guía paso a paso de evaluación para el jurado (web, MCP, WhatsApp y verificación). |
| [`docs/CONTRACT.md`](docs/CONTRACT.md) | Contrato de estados, invariantes financieros, idempotencia y escenarios C1-C6. |
| [`docs/MVP.md`](docs/MVP.md) | Alcance técnico seguro del MVP y separación entre solicitud de cobro y liquidación. |
| [`docs/SEGURIDAD_Y_DATOS.md`](docs/SEGURIDAD_Y_DATOS.md) | Modelo de amenazas, postura zero-storage (LFPDPPP), criptografía y revocación. |
| [`docs/EVALUACION_SIMULA.md`](docs/EVALUACION_SIMULA.md) | Metodología y resultados empíricos de `TAVI-Simula` (descubrimiento de edge cases y holdout). |
| [`docs/INVESTIGACION_Y_DECISIONES.md`](docs/INVESTIGACION_Y_DECISIONES.md) | Evidencia documental de mercado (Banxico, INEGI, DENUE), sustitutos y criterios de falsación. |
| [`specs/formal/pedidos/report.md`](specs/formal/pedidos/report.md) | Especificación TLA+ y reporte completo de model checking en TLC. |

---

## 8. Autoría y transparencia sobre uso de IA

- **Participante individual:** Arian Pedroza Celis (arquitectura de producto, diseño de seguridad, integración Pey/WhatsApp/MCP, pruebas productivas y validación integral).
- **Uso de IA en desarrollo:** se emplearon herramientas de investigación profunda y asistencia de ingeniería con IA (Gemini Deep Research, agentes de código y síntesis de voz para la demo) bajo dirección, revisión línea a línea, verificación formal TLA+ y pruebas automatizadas del autor. Matrices de falsación y fuentes primarias verificables disponibles bajo solicitud al jurado.
