# TAVI · Contrato de implementación del primer cobro

**Decisión de diseño del 8 de diciembre de 2026 · Frontier Tier C.** Una pastelería tiene dos pedidos con el mismo anticipo. La dueña emite una solicitud CoDi por pedido. Un abono que Pey acredita para el primero permite a cocina empezar ese pastel. El segundo sigue pendiente. La dueña consulta el resultado en la misma conversación con su agente autorizado. Cuando otra persona trabaja en cocina, puede consultar los pedidos asignados desde su propio cliente con permiso limitado.

La entrega objetivo incluye QR de Pey en producción, autorización del pagador en su banco, recepción de evidencia, conciliación y cambio de estado de cocina. Un solo comercio titular, pesos mexicanos y un efecto interno reversible bastan para esta prueba. El precio de la suscripción, el canal de distribución y la demanda de otros comercios siguen abiertos. [Bases del evento, §§6 y 10](https://hackatonmexico.com/reglas) · [Revisión de DR-09](../research/packets/2026-12-08_m-09_tecnico.md)

**Ratificación tras DR-13, 9 de diciembre.** C1–C6 siguen siendo los criterios del producto. El acceso desde la landing se verifica como recorrido de la web en el corte 4. El enlace compartido abre únicamente información pública. Cada lectura privada comprueba identidad, comercio, rol, recurso y revocación. La inclusión en un catálogo de agentes y la autorización para cuentas de terceros requieren decisiones posteriores. [Alta y pruebas por superficie](../docs/ALTA_Y_OPERACION_POR_CHAT.md#entrada-desde-la-landing)

## De la solicitud al pastel

| Paso | Contrato observable |
| --- | --- |
| 1. Preparar | Web o MCP privado presenta pedido, comercio, anticipo en MXN, destino enmascarado y vigencia. Una persona con permiso de escritura confirma la versión visible en la web de TAVI. Cambiar alguno de esos datos exige revisar una nueva versión. |
| 2. Emitir | El servidor guarda la intención antes de solicitar el QR. Sólo el adaptador usa la credencial del comercio y la cuenta activa configurada en el servidor. Una respuesta satisfactoria de Pey permite mostrar el QR y «Esperando anticipo». |
| 3. Pagar | El pagador comprueba el beneficiario y el importe y autoriza en su banco. Volver al chat, escanear el QR o decir «ya pagué» deja la solicitud a la espera de evidencia. |
| 4. Conciliar | TAVI verifica la notificación de Pey y coteja el abono con la transacción consultada por API. El proceso de recuperación también puede descubrir un abono por la consulta autorizada del QR. Ambos caminos usan la misma regla de aplicación. |
| 5. Decidir qué preparar | Al cubrir el anticipo exacto, una transacción de base de datos registra la aplicación y cambia una sola orden a «Listo para preparar». Cocina sólo ve referencia, producto y estado del pedido permitido. El pago del anticipo y el saldo total se muestran por separado. |

**Importes.** MXN 350 por pedido es el ejemplo de negocio. Para la comprobación productiva se fijarán dos anticipos iguales por el importe pequeño autorizado y se mostrará su valor real en todas las pantallas. Una aprobación del comercio para emitir una solicitud y una autorización del pagador en su banco son dos actos diferentes.

## Superficies y permisos

| Interfaz prevista | Permiso y resultado |
| --- | --- |
| `POST /v1/orders` · MCP `create_order` | Con permiso de escritura, el servicio asigna un ID estable al pedido y guarda su versión, producto, alias opcional, fecha acordada si se conoce, total y anticipo en centavos. El comercio procede de la sesión. Un reintento con la misma clave y contenido devuelve el pedido original. |
| `POST /v1/requests` · MCP `create_payment_request` | Permiso de preparar. Recibe pedido, versión y clave de idempotencia. Devuelve borrador y enlace de revisión sin secretos. |
| `POST /v1/requests/{id}/approve` | Sólo la web con sesión humana, protección CSRF y permiso de emisión. Vincula la aprobación de un solo uso a comercio, cuenta, importe, moneda, vigencia, pedido y versión. Persiste intención y encola la emisión. Repetir devuelve el mismo intento. |
| `GET /v1/orders/{id}` · MCP `get_payment_status` | Alcance de lectura y asignación al pedido. Devuelve estado, referencia y hora del último cambio. El detalle de revisión se reserva a la dueña. La revocación de cocina afecta a su siguiente consulta. |
| `GET /v1/orders` · MCP `list_orders` | Lectura paginada por comercio de la sesión, rol, pedidos asignados y fecha de entrega opcional. Devuelve por pedido referencia, producto, estado del anticipo y de preparación según el rol. La dueña puede ver el alias de su pedido. Cocina recibe la proyección limitada. La lista responde a «¿Qué puedo preparar?» en el chat autorizado. |
| `POST /callbacks/pey/{binding}` | Entrada privada en cuanto a permisos, accesible por HTTPS a Pey. La asociación del servidor selecciona el secreto correcto. Verificar firma y fecha sobre los bytes recibidos antes de confiar en IDs. Confirmar recepción después de persistir el evento o reconocer una entrega idéntica ya persistida. |

REST y MCP invocan el mismo servicio y las mismas reglas. Cada sesión de agente carga su identidad, permisos y comercio. El módulo de herramientas carece de funciones para acreditar dinero, cambiar el destino o aprobar por el pagador. Para el cliente MCP remoto se comprobarán autorización del recurso, audiencia, vencimiento y revocación. [Autorización MCP](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)

## Adaptación a Pey

| Operación | Correspondencia que debe comprobar la implementación |
| --- | --- |
| Crear el QR | `POST /codi/qr` con `amount` fijo expresado en pesos, `concept` sin datos personales, `expiration` en segundos, `bankAccountId` explícito y activo, y un identificador opaco en `metadata`. TAVI conserva enteros en centavos y hace la conversión decimal en el borde. Validar la respuesta `id` y `qrString`. El identificador del QR es distinto de cualquier transacción posterior. |
| Recibir | `codi.qr.payment_received` aporta `codiQrId`, `transactionId`, `apiKeyId`, monto y, al especificar el destino al emitir, `bankAccountId`. Standard Webhooks autentica la entrega con el secreto de esa integración. El ID de entrega es `webhook-id`. Filtrar el cuerpo antes de persistir o exponer datos. |
| Verificar | `GET /transaction/{id}` en el contexto de la clave correspondiente. Exigir `id` correcto, `status=PAID`, `paymentMethod=CODI`, `payableType=API_CODI_QR`, `payableId` coincidente, MXN y monto exacto. El `bankAccountId` de la consulta o del aviso firmado, correlacionado por transacción y QR, debe coincidir con el destino del intento. Si ambos aportan el campo, deben coincidir entre sí. Una discrepancia deja el pedido en revisión. |
| Recuperar una notificación faltante | Para un QR conocido, paginar `GET /transaction/codi/qr/{id}` y consultar el detalle por ID. Si el detalle omite el destino, esperar el aviso firmado. La consulta incompleta deja la orden abierta y permite aplicar después la misma transacción con evidencia completa. |

La respuesta pública de consulta de transacción omite `bankAccountId`. El aviso firmado lo documenta cuando TAVI incluye el destino al crear el QR. Si ambas fuentes lo omiten o traen un campo nulo, conservar el aviso incompleto en la bandeja y dejar el pedido abierto a evidencia posterior. Un detalle cuyo identificador difiere del solicitado se rechaza en el adaptador. La referencia numérica de hasta siete dígitos ayuda a buscar. La identidad de la solicitud, la cuenta y el intento resuelve colisiones. [OpenAPI de Pey](https://docs.pey.mx/openapi.json) · [Evento QR](https://docs.pey.mx/docs/webhooks/codi/qr/) · [Verificación de entregas](https://docs.pey.mx/docs/webhooks/introduction/) · [Consulta por QR](https://docs.pey.mx/docs/api/get-co-di-qr-transactions/)

## Persistencia, fallos e invariantes

| Objeto | Regla que debe sobrevivir a reintentos y reinicios |
| --- | --- |
| Pedido, versión, aprobación e intento | Clave única por comercio, operación y clave de idempotencia. La misma clave con otro contenido devuelve conflicto. Consumir la aprobación y crear el intento en una sola transacción. Si el envío pudo llegar a Pey y se perdió la respuesta, marcar «Emisión incierta». No repetir el POST a ciegas. La especificación pública consultada no declara una garantía de idempotencia para esa llamada. Recuperar la referencia si hay evidencia suficiente o escalar a revisión. |
| Bandeja de eventos | Clave única por entorno, integración e ID de entrega, con huella para detectar contenido contradictorio. Un fallo al guardar devuelve error reintentable. Un trabajador recupera las filas pendientes tras reiniciar. Firma inválida, reloj fuera de tolerancia o cuenta discordante impiden efectos. |
| Abono y aplicación | Clave única por entorno, integración y `transactionId`. Un QR puede cobrar dos veces. Conservar ambos abonos. Sólo se aplica al anticipo la cantidad admisible. Una segunda transferencia, un importe distinto o una señal ambigua se envían a revisión. Un pago tardío tras vencimiento, cambio o cancelación sigue siendo dinero observado. |
| Efecto y auditoría | Restricción única sobre comercio, pedido, versión y efecto de preparación. Bloqueo transaccional del pedido. Registrar abono, aplicación, marca de cocina y auditoría coherentemente. Si se incorpora un sistema de cocina externo, usar bandeja de salida persistente y clave de efecto que el receptor sepa deduplicar. Una entrega de red puede repetirse. |

## Edición compartida e invitaciones

**Unidad de coordinación.** Una cuenta de negocio tiene un espacio compartido. En él cada pedido tiene identificador y versión propios. Separar persona, pertenencia y rol en el negocio, aplicación autorizada y comprador. El núcleo es la autoridad común. Reenviar la ficha pública a tres agentes sólo abre la misma presentación. Autorizar por separado dos agentes da a su titular dos accesos al mismo registro. El permiso efectivo es la intersección de pertenencia, rol, alcance del cliente y asignación del pedido.

| Acción | Contrato observable y prueba |
| --- | --- |
| Invitar y aceptar | La dueña elige rol y destinatario. La invitación tiene caducidad (24 h propuestas), secreto aleatorio almacenado como huella y un solo uso. Para canjearla, autenticar a la identidad destinataria verificada, comprobar que la dueña aún puede invitar y consumirla en la misma transacción que crea una pertenencia única por comercio y persona. Dos canjes simultáneos crean como máximo una pertenencia. Cuenta equivocada, invitación vencida, reusada o revocada quedan sin acceso nuevo. El enlace público de descubrimiento siempre carece de esa facultad. |
| Dos personas o clientes editan el mismo borrador | El servicio que guarda exige la versión leída y actualiza sólo si coincide. En REST, edición del borrador mediante `PATCH /v1/orders/{id}` con `If-Match` y sesión de escritura. Un cliente ya autorizado recibe 412 si la versión cambió. Mostrar qué cambió dentro de su permiso, conservar su propuesta y pedirle que la revise antes de guardar otra versión. La primera interfaz de edición es la web. Los agentes pueden preparar solicitudes con la versión leída; invocan las mismas reglas de concurrencia. Una herramienta MCP de edición queda para cuando se añada ese alcance. |
| Dos agentes preparan el mismo anticipo | Repetir una clave con el mismo contenido devuelve el resultado previo sólo si quien llama sigue autorizado. Contenido distinto para la misma clave devuelve 409. Con claves distintas, una restricción única sobre comercio, pedido, versión y finalidad del anticipo lleva al mismo borrador o intento activo. Dos pedidos diferentes por MXN 350 conservan sus dos referencias. |
| Cambio durante la emisión | Cambiar condiciones invalida la aprobación pendiente. Consumir aprobación, reservar un intento por versión y registrar el trabajo en una sola transacción. Si ya se reservó o emitió un QR, conservar su vínculo original. Una emisión incierta requiere resolverla antes de iniciar otra para el mismo anticipo. Un abono en una versión sustituida se registra para revisión. El pagador autoriza en su banco. |
| Baja, cambio de rol o autorización concurrente | En cada acceso verificar contra el servidor la pertenencia y el permiso de ese cliente. Para editar, serializar cambios de membresía y concesión con la escritura del pedido en una misma transacción y orden estable de bloqueos. Si primero se confirma la baja, la escritura pierde acceso. Si la escritura se confirmó primero, queda en auditoría y la baja corta las siguientes. Revisar permisos también al servir listas, cachés o resultados idempotentes. Revocar una aplicación conserva las otras; la baja del empleado alcanza todas sus aplicaciones en ese negocio. |

La sesión de cocina sólo recibe los campos de sus pedidos asignados. En el primer corte hay un comercio receptor, dos pedidos y permisos mínimos. CRM general, múltiples sedes y edición por lotes quedan para otra versión. El [modelo ejecutable](../specs/formal/pedidos/report.md) cubre la edición, revocación del cliente y reserva de una intención. Los escenarios de invitación, aislamiento y dinero se comprobarán contra la aplicación y PostgreSQL. [Plan y ensayos sintéticos](../docs/PLAN_IMPLEMENTACION.md#ensayos-con-datos-sintéticos)

## Aceptación

| ID | Comprobación reproducible esperada |
| --- | --- |
| C1 | Dos anticipos iguales, A y B. La transacción de A actualiza A una vez. B conserva el estado inicial. Cocina y agente concuerdan después del reinicio. |
| C2 | Mismo evento entregado dos veces o el mismo abono descubierto por webhook y consulta concurrente. Una aplicación y un efecto. Otro `transactionId` para el mismo QR genera un segundo registro financiero y revisión. |
| C3 | Datos de cuenta o de importe discordantes, firma inválida o retorno del navegador. Cero liberaciones. Un cambio de importe invalida la aprobación anterior. Pago tardío registrado sin liberar la versión nueva. |
| C4 | Timeout tras enviar el POST, consulta temporalmente indisponible o caída del trabajador después de guardar. Recuperación desde estado persistente, sin segunda emisión a ciegas. |
| C5 | Cocina con permiso de lectura, otro comercio y cliente revocado. La lista y el detalle respetan el mismo alcance. La dueña puede consultar A y B en su conversación, cocina sólo sus pedidos asignados y un cliente revocado pierde acceso. Consultar el estado jamás envía un mensaje a otro destinatario. |
| C6 | Piloto autorizado con la API productiva. Registrar importe real, referencia enmascarada, evidencia de proveedor, transacción cotejada y las dos vistas del pedido. La prueba local por sí sola deja este criterio pendiente. |

### Cierre local de la auditoría

| Corte | Aceptación observable |
| --- | --- |
| Conciliación automática | Con el servidor arrancado, un aviso firmado se guarda y se procesa sin invocar el conciliador manualmente. Al arrancar se recuperan las filas pendientes. Un fallo temporal aplaza su propio reintento y permite procesar otras entregas. Sólo la reclamación vigente puede aplicar el abono. |
| Reintento del chat | Si un turno guarda un pedido y luego falla el modelo, la respuesta recupera el pedido guardado. Reenviar el mismo turno conserva el mismo pedido. Dos turnos nuevos pueden registrar encargos con datos idénticos. |
| Entrega y demo | El paquete exportado permite ejecutar las pruebas desde una copia aislada. La portada presenta un ejemplo identificado como ficticio. El ensayo con datos sintéticos comprueba que sólo el pedido cuyo abono se cotejó queda listo. |

### Extensiones aditivas implementadas (12 de diciembre de 2026)

Sin debilitar ninguna invariante C1–C6 ni ampliar las 4 herramientas cerradas del servidor MCP:

1. **CoDi Push (`POST /codi/pn` + `codi.pn.payment_received`):** reutiliza la misma pantalla `/approve/{id}` con sesión humana, CSRF y reserva atómica `reserved -> in_flight -> outcome_unknown`. El celular del pagador (10 dígitos ASCII MX) se valida antes de mutar la base de datos y **jamás** se persiste en PostgreSQL, `audit_log` ni logs. El adaptador cumple el esquema OpenAPI vigente de Pey (`expiration >= 360`, respuesta `{"transactionId", "codiId"}`), soporta recuperación por `GET /transaction/{id}` (`poll_push_for_missing_event`, `API_CODI_PN`), y revierte `failed_pre_send` a `awaiting_confirmation` (HTTP `422`) para permitir respaldo inmediato por QR CoDi.
2. **Conciliación de anticipo y saldo (`db/009_balance_payment_applications.sql`):** `payment_applications` impone `UNIQUE (shop_id, payment_request_id)` para permitir liquidar primero `purpose='deposit'` y después `purpose='balance'` en la misma revisión sin colisiones, manteniendo en `in_review` cualquier duplicado del mismo cobro o sobrepago (`deposit_applied_cents + amount_cents > total_cents`) y garantizando en `release_effects` una sola emisión de `ready_to_prepare`.
3. **Alta Día 1 (`/onboarding-codi`) y activación `bank_account.updated`:** la CLABE de 18 dígitos se valida en memoria (algoritmo 3-7-1 de Banxico) y sólo se persiste `CLABE ****XXXX`. El webhook firmado `bank_account.updated` actualiza `shops.bank_account_active` tras validar el lease vigente del inbox (`locked_until > clock_timestamp()`).
4. **Alta/baja de ayudantes y alertas proactivas aisladas en WhatsApp:** `POST /panel/helpers` crea membresía, asignación y código único `tavi_pilot_` (hash SHA-256, `Cache-Control: no-store`) en una sola transacción; `offboard_member` revoca atómicamente membresías, `client_grants`, `web_sessions` y `whatsapp_channel_links`. Cada alerta proactiva revalida enlace, membresía y grant en PostgreSQL; la alerta al ayudante emite únicamente folio, producto y estado `Listo para preparar` (cero alias, cero montos, cero datos bancarios).
5. **Correlación explícita para cuenta de pruebas autorizada por Pey (`TAVI_PEY_ALLOW_TEST_ACCOUNT_NULL_ID`):** apagada por defecto; cuando se habilita explícitamente para la cuenta de pruebas donde Pey devuelve `bankAccountId: null`, exige coincidencia exacta de `externalMetadata.tavi_attempt_ref`, `payableId`, `status=PAID`, `currency=MXN` e importe exacto en centavos.
6. **Early Beta sintético multi-tenant en WhatsApp y `/privacidad` (`TAVI_ENABLE_WHATSAPP_SELF_SERVE_BETA`):** apagado por defecto y rechazado en arranque (`ValidationError`) si existe cualquier credencial real de Pey (`TAVI_PEY_*`). Aprovisiona un comercio `beta-*` aislado por número telefónico entrante, entrega enlace de un solo uso `/beta/enter` y habilita la tarjeta sintética `POST /approve/{id}/simulate-paid` (protegida por CSRF y bloqueada con `403 Forbidden` en cualquier servidor con emisor Pey activo). La ruta pública `GET /privacidad` documenta el tratamiento mínimo de datos exigido por Meta Live Mode.

Enlace alojado y programación de solicitudes reutilizarán la política de aprobación con contratos específicos para cada modalidad. La emisión programada requiere calendario y vigencia autorizados, cancelación y una clave por ocurrencia. Un nuevo intento de cobro sigue requiriendo al pagador en su banco. SDK público, canales de terceros, pagos salientes, mandatos AP2 y publicidad quedan fuera del primer circuito. [Plan de ejecución y piloto](../docs/PLAN_IMPLEMENTACION.md) · [Seguridad y usos de datos](../docs/SEGURIDAD_Y_DATOS.md)
