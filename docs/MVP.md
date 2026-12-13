# MVP de TAVI · Del agente al anticipo confirmado

**Equipo y canales.** La landing se dirige a quien vende por chat. Un enlace público facilita probar la web o abrir un canal habilitado. La dueña invita al empleado con un rol individual. Cada cliente trabaja sobre la misma versión del pedido. [Recorrido de alta](ALTA_Y_OPERACION_POR_CHAT.md#entrada-desde-la-landing) · [Contrato para ediciones simultáneas](CONTRACT.md#edición-compartida-e-invitaciones)

**Alcance vigente al 12 de diciembre de 2026.** Implementar el contrato C1–C6 sobre QR (`POST /codi/qr`, con entrega automática de QR PNG RGB 8-bit por WhatsApp) y la modalidad aditiva Push CoDi (`POST /codi/pn`, teléfono efímero no persistido) bajo la misma aprobación humana web con CSRF, conciliación de anticipo + saldo (`db/009`), memoria multi-turno y Early Beta sintético multi-tenant (`db/010`, `/privacidad`), y consulta privada por MCP (`4` herramientas cerradas). La programación de cobros, los enlaces alojados, los cargos recurrentes y las plataformas de terceros son ampliaciones posteriores. [Contrato de aceptación](CONTRACT.md)

La demo representa a quien vende por encargo y empieza a delegar. Su resultado técnico abre preguntas sobre uso recurrente y compra. El CRM progresivo y el cierre entre equipos o turnos son hipótesis posteriores. El primer circuito compara las vistas autorizadas de la dueña y de cocina.

## Propósito

Probar si una persona puede emitir un QR desde un agente, ver qué pedido cubre un anticipo y recuperar el mismo estado desde otro cliente autorizado. El objetivo del 8 de diciembre es construir el circuito completo para un comercio con Pey en producción. El contrato detalla permisos, campos de la API, evidencia y fallos. La prueba bancaria sigue pendiente. [Contrato vigente](CONTRACT.md) · [Plan de implementación y piloto](PLAN_IMPLEMENTACION.md) · [Flujo de producto](PRODUCTO.md)

Este alcance comprueba la primera pieza de los [objetivos del sistema](PRODUCTO.md#objetivos-del-sistema-y-propuesta-de-valor), que son reutilizar conexiones, llevar una operación hasta un resultado verificable y dar a plataformas una interfaz común. Se evalúan por separado el permiso del cliente, la autorización de una acción y la evidencia de su resultado. La capacidad de ejecutar una compra y las credenciales o mandatos de AP2 quedan como extensiones que requieren comprobar aceptación del proveedor y del canal.

## Límite de producto

| Dentro del MVP | Fuera del MVP |
| --- | --- |
| Preparar una solicitud de pago con monto, referencia y vencimiento. | Débitos automáticos, pagos salientes autónomos o transferencia de fondos. |
| Mostrar el QR emitido por el adaptador de Pey. Reservar el doble HTTP a las pruebas automáticas. | Capturar contraseñas, cookies, OTP, NIP, biometría o sesiones bancarias. |
| Aprobar la emisión puntual (QR o Push CoDi con teléfono efímero) para un pedido y su versión. | Programación de solicitudes, enlace alojado y cargos recurrentes. |
| Recibir/validar un evento firmado, registrar y conciliar una vez. | Concluir “pagado” desde texto de un LLM, screenshot o email no verificado. |
| Activar un workflow reversible y previamente autorizado. | Ejecutar acciones irreversibles, dispensar dinero o entregar algo de alto riesgo sin controles. |
| REST y MCP privado sobre el mismo núcleo de políticas. | Publicar un MCP universal o revender capacidades de un proveedor sin permiso contractual. |

## Caso de aceptación y aplicaciones posteriores

La [demostración de hackatón](DEMO_HACKATON.md) abre con dos pedidos de pastelería del mismo anticipo y una sola confirmación de pago. El caso de un profesional se resuelve con el mismo contrato. El abono de un distribuidor permite estudiar una ampliación a facturas y entregas.

Variantes posteriores al caso de aceptación de la pastelería:

1. **Servicio profesional:** generar solicitud para una sesión, detectar pago confirmado, confirmar cita y emitir comprobante.
2. **Servicio digital:** generar solicitud para un procesamiento, verificar evento y desbloquear una tarea/entrega previamente definida.
3. **Cobro recurrente no automático:** programar una solicitud mensual y conciliarla al recibir confirmación.

La pastelería se eligió para demostrar el funcionamiento. Elegir el primer segmento comercial requiere observar frecuencia, sustitutos y compra. [Mapa de casos de uso](FEATURE_MAP.md#historias-de-usuario-y-casos-de-uso)

## Arquitectura prevista para los casos de uso

1. **Cliente y confirmación.** La web móvil y un cliente MCP privado consultan la misma API. La web muestra cotización, importe y comercio, recoge la aprobación de emisión y presenta el estado de TAVI. WhatsApp, Muse y Alter conservan las condiciones de acceso evaluadas en DR-08.
2. **Pedido y solicitud.** Un cobro independiente puede existir por sí mismo. Cuando hay un pedido o reserva, la solicitud conserva su referencia interna y la correlación con el identificador del proveedor. Dos pedidos por MXN 350 se distinguen por referencia, titular y transacción. Si la confirmación carece de correlación suficiente, el motor abre una revisión antes de asociarla o activar un efecto comercial.
3. **Autoridad sobre el resultado.** El adaptador de Pey recibe el aviso firmado y consulta la transacción. El núcleo verifica cuenta, QR, importe, moneda, estado y correspondencia con el pedido. Deduplica los reintentos y ofrece dos vistas según permisos. Una orden aceptada y un abono confirmado se representan por separado.
4. **Catálogo y checkout como extensión.** Un estudio de experiencia posterior podría usar un catálogo ficticio. Los adaptadores futuros declararían búsqueda, fotos, precio total, vigencia, disponibilidad y checkout según la capacidad y los permisos de cada servicio. Las tarjetas son una decisión de presentación del cliente. El SDK facilitará integrar el contrato después de comprobar su reutilización con un segundo proveedor o cliente independiente. Crédito y facturación conservan su evaluación propia.

## Modelo de estados

```mermaid
stateDiagram-v2
  [*] --> draft
  draft --> awaiting_confirmation: usuario revisa monto/destinatario
  awaiting_confirmation --> requested: solicitud enviada al conector autorizado
  awaiting_confirmation --> cancelled
  awaiting_confirmation --> outcome_unknown: respuesta de emisión perdida
  outcome_unknown --> requested: identidad del QR recuperada
  outcome_unknown --> exception: requiere revisión
  requested --> awaiting_payment
  awaiting_payment --> expired
  awaiting_payment --> payment_observed: evidencia consultada o webhook verificado
  payment_observed --> reconciled: referencia/monto/idempotencia validados
  reconciled --> fulfilled: workflow autorizado ejecutado una vez
  payment_observed --> exception: referencia ambigua o monto discrepante
  exception --> reconciled: asignación revisada y aprobada con evidencia
  requested --> cancelled
  fulfilled --> [*]
  expired --> exception: abono tardío verificable
  cancelled --> exception: abono posterior verificable
```

Ningún estado puede saltar a `reconciled` o `fulfilled` por una instrucción de lenguaje natural. El agente puede proponer; el motor de reglas decide.

## Contrato lógico mínimo

```text
PaymentRequest
  id, merchant_id, amount_mxn, concept, external_reference,
  order_reference?, expires_at, channel_preference, state, idempotency_key,
  provider_request_id?, created_at

PaymentEvent
  id, provider, provider_event_id, request_id?, received_at,
  raw_payload_hash, signature_verdict, amount_mxn?, reference?,
  processing_outcome

AuthorizationPolicy
  id, principal, permitted_actions, account_scope?, amount_limit?,
  expires_at, approval_mode, revocation_state

PaymentWorkflow
  id, request_id, trigger='reconciled', permitted_effect,
  status, execution_id?, audit_log
```

### Invariantes

- `idempotency_key` identifica una intención de crear solicitud; repetirla no crea un segundo cobro.
- El receptor valida origen y autenticidad antes de admitir el evento. Deduplica por comercio, proveedor, cuenta y `provider_event_id`. Una duplicación con contenido incompatible abre una incidencia de integridad.
- Un webhook inválido nunca cambia el estado financiero.
- El workflow se ejecuta sólo desde `reconciled`, una sola vez y con un efecto predefinido.
- El monto, referencia y destinatario se fijan antes de pedir confirmación; cualquier cambio crea una nueva versión que requiere nueva aprobación.
- El adapter no comparte secretos con el servidor MCP ni con el modelo.

## Superficie REST y MCP propuesta

### Qué puede significar una confirmación para dos sistemas

El SDK propuesto ofrecería el mismo contrato para una solicitud creada desde un chat y para la que llega desde un ERP. Cada adaptador declara qué evidencia puede producir. La primera prueba de interoperabilidad usa dos clientes autorizados y el estado persistido del mismo cobro. La denominación de «estándar» requeriría interoperabilidad y adopción verificadas por terceros.

| Hecho comunicado | Emisor o evidencia admisible | Lo que puede hacer el consumidor |
| --- | --- | --- |
| Solicitud creada o enviada | Sistema del comercio y acuse del adaptador, identificador del pedido y vencimiento | Mostrar el QR, enlace o estado de la solicitud al usuario autorizado. |
| Abono acreditado | Banco o proveedor autorizado según la semántica explícita de su evento. Para un SPEI aplicable, un CEP procedente de la confirmación de abono. | Registrar evidencia y buscar coincidencia por comercio, cuenta destinataria, importe, moneda y referencia. Ausencia de evidencia conserva estado pendiente. |
| Abono aplicado | Conciliador del comercio, con asignaciones por factura, parcialidad y revisión cuando exista ambigüedad | Registrar cuánto se ha cubierto y qué saldo queda. Un solo depósito puede asignarse a varias facturas. |
| Entrega autorizada y ejecutada | Política vigente del comercio y acuse idempotente del sistema que presta el servicio | Liberar únicamente el pedido permitido y registrar quién autorizó, qué efecto ocurrió y su identificador. |

El evento incluye versión, identificador único del emisor, comercio y cuenta con identificadores internos, pedido o solicitud correlacionada, importe en unidades monetarias menores, moneda, fecha de ocurrencia, fecha de recepción y referencia protegida a la evidencia. Un duplicado, evento fuera de orden, pago parcial, movimiento interno sin CEP, entrega ya ejecutada o abono tardío tras vencer la solicitud tiene un caso explícito de revisión o deduplicación. Ante un fallo entre registrar y entregar, el reintento conserva la misma clave de efecto en el sistema receptor. Si éste carece de idempotencia, se comprueba el resultado antes de repetir una acción incierta.

Pey documenta que un QR vigente puede recibir más de un pago, con un `transactionId` distinto por pago. Validar origen y deduplicar la entrega del evento por su ID. Mantener la identidad de la transacción y la de la solicitud separadas para registrar dos abonos reales y enviarlos a revisión si exceden el saldo esperado. Marcar cerrado un QR en TAVI sólo cambia su estado interno hasta que el adaptador confirme qué puede cancelar en el proveedor. [Pey, evento de QR](https://docs.pey.mx/docs/webhooks/codi/qr/)

**MCP** permite exponer las herramientas autorizadas al agente. **A2A** intercambia tareas, mensajes, estados y artefactos entre agentes. El estado completado de una tarea puede significar «solicitud creada». **AP2** define mandatos de compra/pago y recibos firmados relativos a la aceptación o rechazo del mandato por el procesador. Vincular cualquiera de esos mensajes con un abono CoDi y una factura requiere una fuente autorizada, concordancia semántica y pruebas. Un negocio podría consumir la misma confirmación por REST o SDK sin adoptar ningún protocolo agéntico. [MCP](https://modelcontextprotocol.io/specification/) · [A2A](https://a2a-protocol.org/latest/specification/) · [AP2](https://ap2-protocol.org/ap2/specification/) · [Banxico, alcance del CEP](https://www.banxico.org.mx/servicios/mi-spei_-transferencias-ban.html)

La tabla es el catálogo de capacidades propuestas. En el primer corte la superficie de herramientas se limita a las cuatro del contrato. La confirmación de emisión pertenece exclusivamente a la web autenticada y la aplicación del abono al trabajador interno. El catálogo siguiente conserva propuestas para otras fases. El diseño incluye la preparación y consulta por agente, la aprobación humana por web y la conciliación interna con Pey. Los restantes permisos y herramientas se habilitarían por caso. [Contrato del primer corte](CONTRACT.md)

| Herramienta | Intención | Confirmación requerida |
| --- | --- | --- |
| `create_payment_request` | Crear borrador de una solicitud. | No crea acción externa todavía. |
| `confirm_payment_request` | Autorizar emisión por el canal elegido. | Siempre: monto, destinatario, referencia y vencimiento visibles. |
| `schedule_payment_request` | Programar futura solicitud/recordatorio. | Siempre: calendario, recurrencia y cancelación. |
| `create_split_requests` | Crear borradores individuales por participante. | Siempre: lista, monto y suma total. |
| `get_payment_status` | Leer estado auditado de una solicitud. | Lectura acotada a principal autorizado. |
| `reconcile_provider_event` | Procesar evento firmado desde adapter. | Proceso de backend; nunca invocable libremente por LLM. |
| `create_payment_gated_workflow` | Configurar acción posterior al estado reconciliado. | Siempre: efecto, reversibilidad y dueño. |
| `get_cashflow_summary` | Resumir datos autorizados. | Lectura; cobertura y periodo explícitos. |
| `create_authorization_policy` | Definir alcances y límites de una delegación. | Confirmación fuerte y revocación disponible. |

## Identidad, autorización y secretos

1. **Identidad de persona y comercio.** TAVI asigna un identificador interno a la persona y otro al comercio. La pertenencia al comercio y el rol se comprueban por operación. El inicio de sesión web puede usar Google mediante OpenID Connect. El vínculo externo usa el emisor y el identificador de sujeto verificado (`iss`, `sub`). Correo y teléfono se tratan como canales y atributos que pueden cambiar. [Google, OpenID Connect](https://developers.google.com/identity/openid-connect/openid-connect)
2. **Acceso del agente.** MCP remoto autoriza a un cliente sobre TAVI con OAuth y permisos acotados, por ejemplo leer el estado o preparar un borrador. El backend valida emisor, audiencia, vigencia, cliente, rol y recurso. Conserva por separado la identidad de la persona, la sesión del cliente y la autorización vigente. La vinculación en Muse partiría de su flujo de conector OAuth si el caso pasa revisión. Para un canal habilitado como WhatsApp, se propone que el usuario demuestre control del canal y confirme la vinculación desde su cuenta TAVI. Cada conexión tendrá revocación propia. [Autorización en MCP](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization) · [Guía de conectores de Muse](https://platform.muse.ai/docs)
3. **Permiso para actuar.** Autenticar una cuenta habilita los alcances concedidos. Una acción sensible además queda vinculada a comercio, destinatario, concepto, importe, moneda y vigencia concretos. Un cambio material requiere una nueva aprobación. El pagador autoriza en el canal del proveedor o banco. El backend registra el resultado a partir de evidencia autorizada y presenta al agente el mínimo necesario para su tarea.
4. **Datos del cliente.** El backend de TAVI conserva por comercio las referencias, reglas acordadas, asignaciones, eventos y permisos necesarios. Prever exportación legible y revocación por conexión. Definir retención por tipo de dato y obligación aplicable. El historial de cada comercio se mantiene separado.

### Criptografía de la primera implementación

El requisito de evitar curvas y RSA exige verificar cada enlace y la autenticación del certificado. X25519MLKEM768 incluye curva elíptica. Una firma SLH-DSA y un cifrado AES cumplen funciones diferentes. Para la decisión por tramo, los casos de incompatibilidad externa y el tratamiento de anuncios, consultar el [diseño de seguridad y datos](SEGURIDAD_Y_DATOS.md).

Usar cifrado autenticado simétrico AES-256 con claves administradas y separadas de las filas o archivos que protegen. Evitar meter secretos o datos de cuenta en mensajes del modelo, URLs y registros de aplicación. Usar hashes para comprobaciones de integridad y MAC o firmas donde haga falta autenticar el origen. Aplicar minimización de datos y aislar la credencial del proveedor en un gestor de secretos del backend.

Mantener inventario de algoritmos y puntos de intercambio, rotación de claves y formato de eventos versionado. Evaluar TLS híbrido con ML-KEM en conexiones con soporte verificable en ambos extremos. Si una integración futura requiere firma o verificación de recibos, elegir un perfil que la contraparte y sus bibliotecas soporten. NIST define ML-KEM para establecer un secreto y ML-DSA y SLH-DSA para firma. El último se basa en hashes. El soporte híbrido hacia un servicio administrado sólo cubre ese tramo. [NIST](https://csrc.nist.gov/Projects/Post-Quantum-Cryptography/Post_Quantum_Cryptography-Standardization) · [AWS KMS, alcance de TLS híbrido](https://docs.aws.amazon.com/kms/latest/developerguide/pqtls.html)

Para decidir dónde invertir, documentar por tramo qué datos viajan, durante cuánto tiempo deben seguir siendo confidenciales, quién termina TLS y qué intercambio de claves se negoció realmente. La autenticación del evento del proveedor, su asociación con el pedido correcto y el control para que se ejecute una sola vez son requisitos distintos de la protección del canal. [IETF, RFC 10024](https://datatracker.ietf.org/doc/html/rfc10024)

## Adaptadores

```text
PaymentProviderAdapter
  create_request(input) -> ExternalRequest
  cancel_request(external_id) -> Result
  verify_webhook(headers, body) -> VerifiedProviderEvent | Rejection
  normalize_event(verified_event) -> PaymentEvent
```

1. El adaptador de Pey usa el contrato publicado para emisión, validación de eventos y consulta. Las operaciones con credenciales productivas se reservan a un comercio habilitado y al ensayo autorizado.
2. Un doble HTTP aislado de producción reproduce respuestas, latencia y reentregas en la batería de pruebas. Cancelar localmente un pedido no invalida un QR ya emitido por Pey.
3. No existe un `BrowserAutomationAdapter` para bancos o plataformas de consumo.

## Criterios de aceptación de la demo segura

- Puede retomar el estado del mismo cobro en dos clientes con permisos propios. Revocar uno conserva la cuenta y deshabilita las nuevas llamadas de esa conexión.
- Puede distinguir un evento repetido de dos abonos válidos sobre el mismo QR y mostrar el caso que requiere revisión.

- El criterio de integración productiva requiere ver una solicitud emitida por Pey y su reacción verificable al abono. Los casos locales identifican el entorno de prueba.
- Puede manejar reintentos de webhook sin duplicar conciliación ni delivery.
- Puede evidenciar el audit trail de decisión y el motivo de cualquier excepción.
- Puede cancelar/expirar una solicitud sin dejar un workflow pendiente invisible.
- Puede demostrar que un prompt malicioso no altera monto, destinatario o estado.
- No presenta una maqueta como si fuera integración bancaria real.

## Extensiones condicionadas, no roadmap comprometido

- Un segundo proveedor además de Pey, cuando exista un caso de uso y acceso autorizado.
- Canal WhatsApp Business si policy y caso de uso lo permiten.
- Integración con clientes MCP, Muse, Alter o myalter sólo con documentación y aprobación correspondientes.
- Adaptador AP2/A2A sólo tras verificar especificación, compatibilidad y modelo de autorización.
- La ampliación a otros titulares requiere comprobar las facultades aplicables por comercio además de los controles del primer piloto productivo.

