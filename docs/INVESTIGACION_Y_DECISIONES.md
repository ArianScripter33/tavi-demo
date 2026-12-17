# TAVI · Evidencia empírica y decisiones de diseño (diciembre 2026)

Este documento resume las fuentes primarias y los criterios de falsación que guiaron cada decisión de producto, seguridad, arquitectura y experiencia de usuario de **TAVI**.

- **Cobertura metodológica:** 13 rondas documentales (707 páginas acumuladas) ejecutadas bajo regla de **falsación previa antes que validación** (cada hipótesis y cada vertical se evaluó primero construyendo el argumento más sólido en su contra).
- **Alcance público vs. reservado:** conforme a las bases del hackatón, los informes brutos completos (`research/`, 13 rondas / 707 páginas acumuladas), los prompts internos y los supuestos comerciales privados se conservan reservados fuera del paquete público. Aquí se expone íntegramente la evidencia primaria verificable que sustenta el diseño del software entregado; si el jurado o el equipo de Pey desea revisar matrices de falsación o fuentes primarias ampliadas, puede solicitarlas directamente al autor (vía los datos registrados en `pey.build`).

---

## 1. Matriz de decisiones trazables (Evidencia primaria → Decisión en TAVI)

| Evidencia primaria verificada (2025–2026) | Qué descartamos explícitamente | Qué construimos en TAVI |
| --- | --- | --- |
| **95.4%** de los establecimientos privados y paraestatales son microempresas (**87.6%** de 0 a 5 personas = 5,378,989 locales; DENUE 05/2026). El uso de sistemas contables en microempresas cayó a la mitad entre 2018 y 2023 (**51.5% → 26.1%**, dejando **73.9%** sin sistema contable) y solo **25.4%** usa computadora ([INEGI CE 2024](https://www.inegi.org.mx/contenidos/programas/ce/2024/doc/ro_infsc_ce24.pdf)). En contraste, **97.3%** de los 104.9M de internautas accede vía smartphone y **90.6%** usa mensajería instantánea ([INEGI ENDUTIH 2025](https://www.inegi.org.mx/app/saladeprensa/noticia/11366)). | Descartamos diseñar otro ERP web complejo o exigir descargas de app móvil como puerta de entrada. | **Interfaz conversacional WhatsApp-First + lenguaje natural** respaldada por PostgreSQL 17 multi-tenant (`shop_id`) y servidor **MCP** interoperable. |
| CoDi registra **23.2 millones** de cuentas validadas (jul 2026), pero solo **~2.6 millones** habían ejecutado al menos un pago al cierre de 2025 (**~11%** activas; [CNBV PAIF 2026](https://www.cnbv.gob.mx/Inclusi%C3%B3n/Documents/Panorama_2026_Version_Accesible.pdf)). El **14 de diciembre de 2026** entró en vigor el plazo obligatorio de la **[Circular 9/2026 de Banxico](https://www.banxico.org.mx/marco-normativo/normativa-emitida-por-el-banco-de-mexico/circular-14-2017/%7B7D40F0A1-70F8-74D8-8F82-D96401557147%7D.pdf)** (botón unificado SPEI/CoDi/DiMo de máximo 4 pasos, incluido Nu México), junto al tope de **6,000 UDIs** (Circular 2/2025) y la cuenta simplificada **Nivel 2 Bis sin RFC** (Circular 11/2026). | Descartamos afirmar que la Ley de Economía Digital prohíbe el efectivo en PyMEs (solo designa gasolineras y casetas) o asumir que un QR aislado basta para generar retención. | **Capa operativa post-QR sobre Pey:** generación con `externalMetadata.tavi_attempt_ref`, verificación criptográfica `Standard Webhooks` + `GET /transaction/{id}`, conciliación determinista por folio y notificación proactiva automática en WhatsApp. |
| Los links de pago remotos (ej. Mercado Pago Link `3.49% + MXN 4 + IVA`) descuentan **4.1% a 7.1%** en anticipos de MXN 150 a MXN 1,200 frente a **0%** en CoDi. Al mismo tiempo, el efectivo domina **85.2%** de compras ≤ MXN 500 ([ENIF 2024](https://www.inegi.org.mx/contenidos/saladeprensa/boletines/2025/enif/ENIF2024_RR.pdf)) y las tarifas vigentes de **Meta WhatsApp Business API** desde octubre 2026 (`MXN 0.1565` / `USD 0.0085` por mensaje tras los primeros 1,000 gratis) vuelven inviables micro-tickets `< MXN 100`. | Descartamos **4 verticales trampa**: (1) tienditas de abarrotes y comercio ambulante `< MXN 80`; (2) distribuidoras y casas de materiales de 6–50 empleados (donde **85.7%** ya tiene sistema contable y exige CFDI 4.0 / Carta Porte); (3) estudios creativos, mariachis y barberías de barrio; (4) venta por catálogo en abonos semanales en efectivo. | Enfoque estricto en la **Zona Dulce (`MXN 350 a MXN 6,000`)** y en el **Clúster Ganador de 6 Verticales Micro (1–5 personas)** descritos en la Sección 2. |
| **35,762** reclamos de posible fraude registrados por CONDUSEF entre enero y mayo de 2026 (`+19%` anual), con fraude de comprobantes editados explotando la brecha entre quien atiende el chat y quien revisa la banca. | Descartamos cualquier «agente autónomo que cobra o mueve dinero solo» y el acceso compartido a credenciales bancarias. | **Arquitectura no custodial:** aprobación humana obligatoria en 1 toque con CSRF (`/approve/{id}`), rol operativo aislado (`/cocina` sin alias ni datos bancarios), verificación formal **TLA+/TLC (2,448 estados, 0 errores)** y **6 contratos mecánicos `import-linter`**. |
| El alta bancaria CoDi ante Banxico toma de **1 a 5 días hábiles** (ventana crítica donde ocurre el mayor abandono por espera silenciosa) y **>70%** de las PyMEs en Latinoamérica opera en nivel básico de datos sin cultura de dashboards BI retrospectivos. | Descartamos dejar al usuario bloqueado 5 días sin utilidad y descartamos consultas de analítica artificial tipo «margen por SKU». | **Puente Activo Día 1 (`/onboarding-codi`):** validación de CLABE en memoria con dígito verificador 3-7-1 de Banxico (sin tocar chat ni PostgreSQL), operación inmediata de pedidos/citas + **Memoria Operativa Accionable de Cobranza** ligada a liquidez HOY (*«¿quién me debe esta quincena?»*, *«¿qué citas de mañana siguen sin anticipo?»*). |

---

## 2. Las 3 zonas de ticket y el Clúster Ganador de 6 Verticales

Al cruzar el costo real con IVA de links/terminales frente al costo de mensajería y la fricción de fila, el mercado se divide en tres zonas claras:

1. **Zona Muerta CoDi (`< MXN 150`):** el efectivo y la velocidad de fila dominan; la mensajería API excede el ahorro en comisión. **Fuera de alcance.**
2. **Zona Dulce TAVI (`MXN 350 – MXN 6,000` de valor total del servicio/pedido, aun con anticipos parciales desde `MXN 150–250`):** ahorro neto inmediato de `4%` a `7.1%` frente a links de pago remotos, cero hardware, fin de comprobantes editados y alta frecuencia semanal. **Foco Fase 1.**
3. **Zona B2B / MSI (`≥ MXN 8,000`):** dominan Meses Sin Intereses con tarjeta o SPEI corporativo con CFDI/ERP existente. **Relegada a Fase 2.**

### Clúster Ganador (Torneo ortogonal de 15 verticales bajo falsación previa, escala `/30`)

| Vertical (1–5 personas) | Puntaje | Problema operativo que TAVI resuelve hoy | Demostración interactiva |
| --- | --- | --- | --- |
| **1. Estudio de uñas/pestañas + venta social** | `26/30` | Blindar citas de 90–120 min contra *no-shows* con anticipo CoDi (`MXN 150–250`) y despersonalizar cobros fiados en quincena (296,918 locales en DENUE 05/2026; solo 1.3% con web). | `GET /simulador` → pestaña *Uñas + ropa* |
| **2. Repostería artesanal con ayudante** | `26/30` | Desambiguar dos anticipos idénticos (`A17` vs `B18`), frenar comprobantes editados y dar luz verde a cocina sin entregar banca al ayudante. | `GET /simulador` → pestaña *Repostería* y `GET /demo` |
| **3. Florería local por WhatsApp** | `26/30` | Comprador 100% remoto que debe confirmar abono antes de cortar flor perecedera y enviar repartidor (`#1` en lente de adopción Pey + Banxico). | `GET /simulador` → pestaña *Florería* |
| **4. Técnicos móviles (AC/plomería) y talleres** | `26/30` | Cuadrilla cobra `MXN 800–4,000` en domicilio directo a la cuenta del dueño sin efectivo en ruta ni terminales; perfil alineado a la cuenta Nivel 2 Bis sin RFC. | `GET /simulador` → pestaña *Técnico AC* |
| **5. Psicólogos y fisioterapeutas independientes (RESICO)** | `24/30` | Honorarios deducibles únicamente por medio electrónico, recordatorios de citas sin confirmar y resúmenes conciliados desde cualquier agente vía **MCP**. | `GET /simulador` → pestaña *Fisioterapeuta* |
| **6. Estética canina y veterinaria de barrio** | `24/30` | Proteger mesas de *grooming* de 2 h ante cancelaciones con clientela urbana bancarizada y recurrencia cada 3–4 semanas. | `GET /simulador` → pestaña *Estética canina* |

### 2.1 Por qué este targeting importa para CoDi y Pey (denominador oficial y sensibilidad de impacto)

**1. Denominador oficial masivo y desatendido (`[VERIFICADO]`):**
Dentro de los **5,378,989 establecimientos de 0 a 5 personas** (`87.6%` del país; [INEGI CE 2024](https://www.inegi.org.mx/contenidos/saladeprensa/boletines/2025/ce/CE2024_def.pdf) / DENUE 05/2026) y los **13.34 millones de trabajadores por cuenta propia** ([INEGI ENOE 3T 2026](https://www.inegi.org.mx/contenidos/saladeprensa/boletines/2026/enoe/enoe2026_11.pdf)), tan solo **4 giros directamente medibles del clúster ganador suman `660,751` locales** con adopción web inferior al `3%`:

| Giro directo en DENUE 05/2026 (denominador censal bruto) | Establecimientos (`[VERIFICADO]`) | Sitio web / rasgo operativo | Subconjunto objetivo de TAVI (excluye mostrador `< MXN 150`) |
| --- | ---: | --- | --- |
| Salones de uñas, belleza y estéticas | `296,918` | `1.3%` con web | Citas de 90–120 min (anticipo anti *no-show* desde MXN 150 + cobros en quincena). |
| Panaderías, reposterías y tortillerías *(rama SCIAN completa)* | `189,749` | `98.5%` micro | Únicamente reposterías y panaderías con encargos sobre pedido (excluye tortillerías/mostrador de ticket bajo). |
| Talleres mecánicos y servicios técnicos | `98,052` | `1.1%` con web | Tickets `MXN 800–4,000` en taller o domicilio; perfil alineado a Nivel 2 Bis. |
| Consultorios dentales *(DENUE)* y profesionistas independientes | `76,032` | `3.0%` con web | Honorarios por cita deducibles únicamente por medio electrónico (RESICO). |

> **Contrapunto empírico obligatorio (*SPEI manual como sustituto base*):** En México, SPEI ya opera a **0% comisión** para el usuario minorista (`7,302.4M` ops en 2025). Para un autoempleado que trabaja solo y cobra pocos pedidos al mes, pedir una transferencia SPEI y revisar su app bancaria en 10 segundos sigue siendo suficiente. La hipótesis de TAVI apunta estrictamente al punto donde SPEI manual se rompe: anticipos simultáneos del mismo importe (`A17` vs `B18`), ayudantes que necesitan luz verde sin acceso a la banca, y riesgo de comprobantes editados. Su superioridad frente al sustituto gratuito debe validarse en campo con retención real.

**2. Por qué ataca exactamente el cuello de botella estructural de CoDi (`[VERIFICADO]`):**
Según el [Informe Anual sobre las Infraestructuras de los Mercados Financieros 2025 de Banxico](https://www.banxico.org.mx/publicaciones-y-prensa/informe-anual-sobre-las-infraestructuras-de-los-me/%7BDF8FE964-F97C-1B2D-777B-B026EF74C9CF%7D.pdf) y [CNBV PAIF 2026](https://www.cnbv.gob.mx/Inclusi%C3%B3n/Documents/Panorama_2026_Version_Accesible.pdf), CoDi registró **`4.4 millones` de operaciones en todo 2025** (frente a `7,302.4M` de SPEI) y apenas `~2.6M` de sus `23.2M` cuentas validadas habían ejecutado al menos un pago. Al descartar deliberadamente micro-tickets `< MXN 150` (donde el efectivo domina `85.2%` según [ENIF 2024](https://www.inegi.org.mx/contenidos/saladeprensa/boletines/2025/enif/ENIF2024_RR.pdf) y las tarifas vigentes de [Meta WhatsApp Business API](https://developers.facebook.com/documentation/business-messaging/whatsapp/pricing?locale=es_LA) de `MXN 0.1565`/mensaje eliminan el margen) y empresas de `6–50` personas (donde `85.7%` ya cuenta con ERP/CFDI), TAVI concentra la activación de CoDi justo donde la ventana del **14 de diciembre de 2026** ([Circular 9/2026](https://www.banxico.org.mx/marco-normativo/normativa-emitida-por-el-banco-de-mexico/circular-14-2017/%7B7D40F0A1-70F8-74D8-8F82-D96401557147%7D.pdf) + tope `6,000 UDIs ≈ MXN 53,900` Circular 2/2025 + `Nivel 2 Bis` sin RFC Circular 11/2026) coincide con ahorro real de `4.1%–7.1%` frente a links de pago y necesidad semanal de conciliación.

**3. Sensibilidad aritmética sobre el riel CoDi (`[ESCENARIO ARITMÉTICO · NO PROYECCIÓN COMERCIAL]`):**
Suponiendo a modo puramente ilustrativo `20` cobros CoDi al mes por comercio activo con ticket medio de `MXN 800`:

| Comercios activos (`%` de los `660,751` locales de 4 giros DENUE) | Operaciones CoDi / año | Proporción vs. CoDi nacional 2025 (`4.4M` ops) | Volumen transaccional / año | Ahorro estimado para comercios vs. links (`4%–7%`) |
| --- | ---: | ---: | ---: | ---: |
| `1,000` comercios (`0.15%`) | `240,000` | `~5.5%` | `MXN 192M` | `MXN 7.7M – 13.4M` |
| `5,000` comercios (`0.76%`) | `1,200,000` | `~27.3%` | `MXN 960M` | `MXN 38.4M – 67.2M` |
| `10,000` comercios (`1.51%`) | `2,400,000` | `~54.5%` | `MXN 1,920M` | `MXN 76.8M – 134.4M` |

> **Límite epistémico (`[DESCONOCIDO]`):** esta tabla es aritmética de sensibilidad, no una proyección de ingresos ni captura garantizada. La tasa real de conversión, la retención tras los 1–5 días hábiles de alta bancaria ante Banxico y la disposición de pago de cada segmento requieren validación en campo con comercios reales.

---

## 3. Por qué WhatsApp-First + MCP (y no una PWA ni app descargable)

La investigación documental motivó probar WhatsApp como entrada. Falta medir la activación frente a la web, el retorno semanal y la disposición de pago.

El intervalo de MXN 350–6,000 es un supuesto de escenarios del estudio de verticales de diciembre de 2026. En repostería se exploraron anticipos de MXN 350–600. Registrar por separado el importe total, el anticipo y el saldo. Ningún rango acredita rentabilidad ni limita técnicamente el producto. El comprador candidato es quien pierde tiempo confirmando depósitos o coordinando a quien ejecuta el trabajo.

## Qué puede reproducir el jurado · 13 de diciembre de 2026

Desde la raíz con dependencias y PostgreSQL disponibles, ejecutar `uv run --locked --offline pytest -q -v tests/journeys/test_dr14_features.py -k film`. La base temporal se limpia entre casos. Las preguntas siguientes explican las verificaciones de dominio. El simulador presenta diálogos guionizados.

| Pregunta ilustrativa | Qué comprueba la prueba local | Pendiente de comprobar |
|---|---|---|
| Karla · ¿Cuánto era de la chamarra? | Dos registros de Fer. U21 exige 150 de anticipo sobre 450. J22 registra 380 por la prenda; desglose multi-pedido y saldo verificado en `TAVI-Simula` (`KARLA-01`). | Repetición y retención con comercios reales en campo. |
| Martín · ¿Qué servicio le toca a mi ayudante? | El ayudante ve T42 y queda excluido de T43. | Aviso real en ruta a un ayudante externo en campo. |
| Diego · ¿Qué citas de mañana esperan anticipo? | Con fecha fija y con reloj CDMX (`mañana` resuelto en `TAVI-Simula` v2), devuelve citas pendientes de mañana y excluye las de hoy. | Adopción real con consultorios independientes en campo. |
| Sofía · ¿Chocolate o vainilla? | En `tests/journeys/test_five_user_stories_e2e.py` se verifican anticipos iguales, duplicados y revocación con datos sintéticos; **el piloto real C6 (`MXN 0.01`) quedó verificado en producción con Pey el 13 dic 2026 (`00:48:44–00:48:46` CDMX)**: `POST /codi/qr (201)`, `GET /transaction/{id} (200)`, alerta automática en WhatsApp (`200`), liberación de `A17` en `/cocina` mientras `B18` siguió pendiente y webhook `POST /callbacks/pey/default (200)` deduplicado idempotentemente. | Validar adopción y retención semanal con comercios reales en campo (toma real incorporada en el video oficial de `02:54`). |

**Reenvío y confianza.** En `tests/whatsapp/test_whatsapp_cloud_api.py`, el caso `test_unlinked_onboarding_buttons_example_mcp_prompt_and_human_handoff` prueba la entrega de instrucciones. La ficha, el manifiesto y la URL permiten revisar TAVI. Cada cliente decide si admite el conector. Para acreditar interoperabilidad, registrar una lectura autorizada de un folio sintético, revocar ese cliente, comprobar la denegación y repetir la lectura desde un segundo cliente autorizado. Distinguir apertura de ficha, autorización y ejecución efectiva.

**Registro de ensayos.** Reportar versión, escenario, canal, modelo o agente determinista, contexto previo, resultado esperado y observado, latencia, reintentos, uso de respaldo y cambios persistidos. Contar por separado errores de interpretación, de permisos y de proveedor. Publicar solo casos ficticios y resultados agregados. Las conversaciones personales, credenciales, enlaces de sesión y datos bancarios quedan fuera.

## 4. Verificación reproducible del software

Recursos para reproducir el comportamiento técnico

- **Entrada directa a WhatsApp Early Beta (comercio aislado `beta-*`, listas interactivas y notas de voz efímeras `gemini-transcribe-1` bajo guardia PII pre-LLM):** `GET /whatsapp`
- **Simulador interactivo de las 6 verticales candidatas (sin registro ni dinero real):** `GET /simulador`
- **Evidencia formal TLA+/TLC (`2,448` estados, `0` violaciones) y `6/6` contratos `.importlinter`:** `GET /evidencia` y `specs/formal/pedidos/report.md`
- **Evaluación experimental reproducible (`TAVI-Simula`, basado en *Simula* `arXiv:2603.29791`):** `24/24` (`100%`) en `discovery_v2` y `12/12` (`100%`, `IC95 75.7%–100%`) en `holdout_v2` congelado sobre verticales DENUE inéditas (`docs/EVALUACION_SIMULA.md`)
- **Ficha e interfaz MCP cerrada (`4` herramientas con autoasignación opcional de folios):** `GET /ficha`, `GET /.well-known/tavi-agent.json` y `POST /mcp`
- **Suite automatizada sobre PostgreSQL 17 efímero:** `uv run pytest -q` (`165` pruebas, incluido rate-limiter por remitente para Meta Live Mode)

---

## 5. Límites conocidos de arquitectura del MVP y próximos retos de escala (Fase 2)

Con rigor de ingeniería, el MVP congela un núcleo simple y auditable (evitando sobreingeniería prematura) y declara explícitamente los 5 cuellos de botella conocidos que deben resolverse antes de escalar a miles de comercios concurrentes:

1. **Pool de conexiones PostgreSQL (`psycopg_pool` / `PgBouncer`):** `src/tavi/db/connection.py` abre y cierra una conexión por transacción (`5–9` por turno de WhatsApp). Es limpio y determinista en evaluación, pero a partir de `>25–30` solicitudes concurrentes exige pooling de conexiones y RLS por `shop_id`.
2. **Persistencia cifrada de destinatarios de alerta 24 h:** para no almacenar teléfonos crudos en PostgreSQL, `WhatsAppChannelService` mantiene el destino de alerta en RAM (`_recent_owner_wa_ids`). Si el contenedor se reinicia entre la emisión del QR y el pago, el pedido se concilia en BD pero se omite el aviso push en chat. Fase 2: persistir el destino cifrado con AEAD (clave en gestor de secretos y TTL 24 h).
3. **Desacople asíncrono del webhook de Meta:** `POST /callbacks/whatsapp` ejecuta transcripción + rondas LLM (`P95 ≈ 14.5–19.3 s`) antes de responder `200 OK`. En producción masiva debe validar firma y reclamar `wamid` en `<20 ms`, devolver `200 OK` inmediato y despachar a una cola de fondo.
4. **Autenticación MCP en cabecera HTTP `Authorization: Bearer`:** hoy `POST /mcp` recibe `client_token` como parámetro de herramienta (expuesto al contexto del cliente LLM). En Fase 2 se moverá a middleware ASGI `Authorization: Bearer` para aislar completamente el secreto del contexto del modelo.
5. **Ampliación estadística y operaciones de corrección:** `holdout_v2` (`12/12`, `IC95 Wilson: 75.7%–100.0%`) requiere escalar a `N >= 500` escenarios, añadir redacción selectiva de PII hablado/reenviado (`SIMULA-LLM-001`), exponer `update_order`/`cancel_order` en MCP y habilitar resolución manual de `needs_review` en `/panel`.
