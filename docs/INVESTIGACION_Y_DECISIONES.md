# TAVI · Evidencia empírica y decisiones de diseño (diciembre 2026)

Este documento resume las fuentes primarias y los criterios de falsación que guiaron cada decisión de producto, seguridad, arquitectura y experiencia de usuario de **TAVI**.

- **Cobertura metodológica:** 13 rondas documentales (707 páginas acumuladas) ejecutadas bajo regla de **falsación previa antes que validación** (cada hipótesis y cada vertical se evaluó primero construyendo el argumento más sólido en su contra).
- **Alcance público vs. reservado:** conforme a las bases del hackatón, los informes brutos completos (`research/`), los prompts internos y los supuestos comerciales privados se conservan reservados fuera del paquete público. Aquí se expone íntegramente la evidencia primaria verificable que sustenta el diseño del software entregado.

---

## 1. Matriz de decisiones trazables (Evidencia primaria → Decisión en TAVI)

| Evidencia primaria verificada (2025–2026) | Qué descartamos explícitamente | Qué construimos en TAVI |
| --- | --- | --- |
| **95.4%** de los establecimientos privados y paraestatales son microempresas (**87.6%** de 0 a 5 personas = 5,378,989 locales; DENUE 05/2026). El uso de sistemas contables en microempresas cayó a la mitad entre 2018 y 2023 (**51.5% → 26.1%**, dejando **73.9%** sin sistema contable) y solo **25.4%** usa computadora ([INEGI CE 2024](https://www.inegi.org.mx/contenidos/programas/ce/2024/doc/ro_infsc_ce24.pdf)). En contraste, **97.3%** de los 104.9M de internautas accede vía smartphone y **90.6%** usa mensajería instantánea ([INEGI ENDUTIH 2025](https://www.inegi.org.mx/app/saladeprensa/noticia/11366)). | Descartamos diseñar otro ERP web complejo o exigir descargas de app móvil como puerta de entrada. | **Interfaz conversacional WhatsApp-First + lenguaje natural** respaldada por PostgreSQL 17 multi-tenant (`shop_id`) y servidor **MCP** interoperable. |
| CoDi registra **23.2 millones** de cuentas validadas (jul 2026), pero solo **~2.6 millones** habían ejecutado al menos un pago al cierre de 2025 (**~11%** activas; [CNBV PAIF 2026](https://www.cnbv.gob.mx/Inclusi%C3%B3n/Documents/Panorama_2026_Version_Accesible.pdf)). El **14 de diciembre de 2026** vence el plazo obligatorio de la **[Circular 9/2026 de Banxico](https://www.banxico.org.mx/marco-normativo/normativa-emitida-por-el-banco-de-mexico/circular-14-2017/%7B7D40F0A1-70F8-74D8-8F82-D96401557147%7D.pdf)** (botón unificado SPEI/CoDi/DiMo de máximo 4 pasos, incluido Nu México), junto al tope de **6,000 UDIs** (Circular 2/2025) y la cuenta simplificada **Nivel 2 Bis sin RFC** (Circular 11/2026). | Descartamos afirmar que la Ley de Economía Digital prohíbe el efectivo en PyMEs (solo designa gasolineras y casetas) o asumir que un QR aislado basta para generar retención. | **Capa operativa post-QR sobre Pey:** generación con `externalMetadata.tavi_attempt_ref`, verificación criptográfica `Standard Webhooks` + `GET /transaction/{id}`, conciliación determinista por folio y notificación proactiva automática en WhatsApp. |
| Los links de pago remotos (ej. Mercado Pago Link `3.49% + MXN 4 + IVA`) descuentan **4.1% a 7.1%** en anticipos de MXN 150 a MXN 1,200 frente a **0%** en CoDi. Al mismo tiempo, el efectivo domina **85.2%** de compras ≤ MXN 500 ([ENIF 2024](https://www.inegi.org.mx/contenidos/saladeprensa/boletines/2025/enif/ENIF2024_RR.pdf)) y las tarifas vigentes de **Meta WhatsApp Business API** desde octubre 2026 (`MXN 0.1565` / `USD 0.0085` por mensaje tras los primeros 1,000 gratis) vuelven inviables micro-tickets `< MXN 100`. | Descartamos **4 verticales trampa**: (1) tienditas de abarrotes y comercio ambulante `< MXN 80`; (2) distribuidoras y casas de materiales de 6–50 empleados (donde **85.7%** ya tiene sistema contable y exige CFDI 4.0 / Carta Porte); (3) estudios creativos, mariachis y barberías de barrio; (4) venta por catálogo en abonos semanales en efectivo. | Enfoque estricto en la **Zona Dulce (`MXN 350 a MXN 6,000`)** y en el **Clúster Ganador de 6 Verticales Micro (1–5 personas)** descritos en la Sección 2. |
| **35,762** reclamos de posible fraude registrados por CONDUSEF entre enero y mayo de 2026 (`+19%` anual), con fraude de comprobantes editados explotando la brecha entre quien atiende el chat y quien revisa la banca. | Descartamos cualquier «agente autónomo que cobra o mueve dinero solo» y el acceso compartido a credenciales bancarias. | **Arquitectura no custodial:** aprobación humana obligatoria en 1 toque con CSRF (`/approve/{id}`), rol operativo aislado (`/cocina` sin alias ni datos bancarios), verificación formal **TLA+/TLC (2,448 estados, 0 errores)** y **6 contratos mecánicos `import-linter`**. |
| El alta bancaria CoDi ante Banxico toma de **1 a 5 días hábiles** (ventana crítica donde ocurre el mayor abandono por espera silenciosa) y **>70%** de las PyMEs en Latinoamérica opera en nivel básico de datos sin cultura de dashboards BI retrospectivos. | Descartamos dejar al usuario bloqueado 5 días sin utilidad y descartamos consultas de analítica artificial tipo «margen por SKU». | **Puente Activo Día 1 (`/onboarding-codi`):** validación de CLABE en memoria con dígito verificador 3-7-1 de Banxico (sin tocar chat ni PostgreSQL), operación inmediata de pedidos/citas + **Memoria Operativa Accionable de Cobranza** ligada a liquidez HOY (*«¿quién me debe esta quincena?»*, *«¿qué citas de mañana siguen sin anticipo?»*). |

---

## 2. Las 3 zonas de ticket y el Clúster Ganador de 6 Verticales

Al cruzar el costo real con IVA de links/terminales frente al costo de mensajería y la fricción de fila, el mercado se divide en tres zonas claras:

1. **Zona Muerta CoDi (`< MXN 150`):** el efectivo y la velocidad de fila dominan; la mensajería API excede el ahorro en comisión. **Fuera de alcance.**
2. **Zona Dulce TAVI (`MXN 350 – MXN 6,000`):** ahorro neto inmediato de `4%` a `7.1%` por operación, cero hardware, fin de comprobantes editados y alta frecuencia semanal. **Foco Fase 1.**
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

---

## 3. Por qué WhatsApp-First + MCP (y no una PWA ni app descargable)

La investigación empírica de 2025–2026 confirma que WhatsApp es el canal de entrada definitivo para la base micropyme mexicana, con dos matices arquitectónicos decisivos:

1. **Por qué una PWA o app descargable pierde en adquisición:** el **97.3%** de los 104.9M de internautas en México usa smartphone y **90.6%** utiliza mensajería instantánea como actividad principal (INEGI ENDUTIH 2025), mientras solo **25.4%** de los negocios usa computadora (CE 2024), apenas **1.3%** de los 296,918 salones tiene sitio web (DENUE 05/2026) y la retención Día 1 global en apps financieras cayó a **12.5%** (Adjust 2025). Abrir un chat (`wa.link`) y operar citas, pedidos y saldos hablando normal elimina la barrera de descarga y configuración.
2. **Web móvil instantánea reservada a 2 tarjetas de seguridad (3 segundos, sin instalar nada):** la web móvil se limita a `/approve/{id}` (aprobación humana en 1 toque con CSRF para emitir QR o Push CoDi, evitando que un agente mueva dinero solo) y `/onboarding-codi` (captura segura de CLABE sin pasar por el chat).
3. **WhatsApp como embudo + MCP como foso interoperable:** bajo las tarifas de Meta vigentes desde octubre 2026 (`MXN 0.1565` por mensaje tras 1,000 gratis), el canal WhatsApp es altamente rentable en la **Zona Dulce (`MXN 350–6,000`, relación ahorro/costo modelada `10x–31x`)**, mientras el servidor **MCP** garantiza que el negocio del usuario viaja con él hacia Claude, ChatGPT, Muse o el asistente que domine en 2027, sin exigir hoy una suscripción externa pagada (a diferencia de implementaciones contables como Alegra MCP).

---

## 4. Verificación reproducible del software

Toda decisión anterior se comprueba directamente en este repositorio y en la demo pública:

- **Simulador interactivo de las 6 verticales ganadoras (sin registro ni dinero real):** `GET /simulador`
- **Evidencia formal TLA+/TLC (`2,448` estados) y `6/6` contratos de arquitectura:** `GET /evidencia` y `specs/formal/pedidos/report.md`
- **Ficha e interfaz MCP cerrada (`4` herramientas):** `GET /ficha`, `GET /.well-known/tavi-agent.json` y `POST /mcp`
- **Suite automatizada sobre PostgreSQL 17 efímero:** `uv run pytest -q` (137 pruebas)
