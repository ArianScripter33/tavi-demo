/* TAVI · Controlador conversacional vanilla JS (/static/tavi-chat.js)
 * Reglas de seguridad: cero innerHTML, cero eval, 100% createElement + textContent.
 * Capa de transporte desacoplada: usa data-api-url / window.TAVI_CHAT_API con fallback local.
 * En /simulador (allowFallback=true) emula las 6 verticales ganadoras de DR-14.
 */
(function () {
  "use strict";

  var app = document.getElementById("tavi-chat-app");
  if (!app) return;

  var listEl = document.getElementById("tavi-messages");
  var formEl = document.getElementById("tavi-composer-form");
  var inputEl = document.getElementById("tavi-composer-input");
  var kitchenListEl = document.getElementById("tavi-kitchen-list");
  var chipRailEl = document.getElementById("tavi-chips-rail");
  var plusBtn = document.getElementById("tavi-plus-btn");
  var tabChatBtn = document.getElementById("tavi-tab-chat");
  var tabKitchenBtn = document.getElementById("tavi-tab-kitchen");
  var chatPane = document.getElementById("tavi-pane-chat");
  var kitchenPane = document.getElementById("tavi-pane-kitchen");
  var scenarioBarEl = document.getElementById("tavi-scenario-bar");
  var scenarioBannerEl = document.getElementById("tavi-scenario-banner");
  var roleEyebrowEl = document.getElementById("tavi-role-eyebrow");
  var roleTitleEl = document.getElementById("tavi-role-title");
  var roleNoteEl = document.getElementById("tavi-role-note");

  var apiUrl = app.getAttribute("data-api-url") || "";
  var allowFallback = app.getAttribute("data-demo-fallback") !== "false";
  var csrfToken = app.getAttribute("data-csrf-token") || "";
  var awaitingNewOrder = false;
  var turnInFlight = false;
  var chatHistory = [];
  var safeApproveUrlRe = /^(\/approve\/[A-Za-z0-9_-]{1,64}|\/login)$/;

  function buildScenarios() {
    return {
      reposteria: {
        id: "reposteria",
        divider: "Repostería artesanal · Sofía y su ayudante Beto (26/30)",
        banner: "Escenario ilustrativo (datos sintéticos) · Miércoles mediodía: llegan dos anticipos idénticos de MXN 350.00 y el ayudante en cocina espera luz verde sin acceso a tu cuenta bancaria.",
        roleEyebrow: "Misma verdad en otro rol",
        roleTitle: "Vista Cocina · Beto",
        roleNote: "Cocina ve solo folio, producto y estado verificado del pedido asignado (sin nombres ni datos bancarios).",
        plusExample: "Anota un pastel de dinosaurio de 900 con 450 de anticipo para Lupita",
        openingUser: "TAVI, checa si ya cayó el anticipo de MXN 350 del pastel de Ana; si ya entró, avísale a Beto que ya puede hornear",
        openingTrace: "MCP · list_orders → 2 anticipos idénticos pendientes",
        openingReply: "Ana (A17) y Luis (B18) tienen abierto el mismo anticipo de MXN 350.00. Todavía no entra ningún abono verificado en Pey; Beto sigue en espera para evitar desperdicio o comprobantes editados.",
        stage: "pending",
        primaryRef: "A17",
        primaryLabel: "Preparar cobro CoDi de Ana",
        draftTrace: "MCP · create_payment_request → req_a17 (borrador)",
        draftReply: "Preparé la solicitud CoDi para A17 (Ana · Pastel de chocolate) por MXN 350.00 hacia tu cuenta ****1234. El agente nunca cobra solo: confirma en 1 toque para emitir el QR.",
        approveLabel: "Aprobar solicitud CoDi (1 toque humano)",
        requestedTrace: "Pey · POST /codi/qr → QR verificado (0% comisión)",
        requestedReply: "QR CoDi emitido y listo para compartir con Ana (ahorras MXN 19 frente a un link de pago remoto). En un cobro real, Ana autoriza desde su app bancaria.",
        confirmLabel: "Simular abono verificado por Pey",
        confirmedTrace: "Standard Webhooks · codi.qr.payment_received → A17",
        confirmedReply: "Abono CoDi verificado por Pey: Ana pagó MXN 350.00 (folio verificado, 0% comisión). A17 ya pasó a «Listo para preparar» en la Vista Cocina de Beto. El pedido de Luis (B18) sigue pendiente.",
        confirmedReadyLabel: "Listo para preparar",
        bonusLabel: "Ver qué ve Cocina (Beto)",
        bonusAction: "kitchen",
        quincenaReply: "Hoy siguen pendientes MXN 350.00 de anticipo de Luis (B18 · Pastel de vainilla) y MXN 350.00 de saldo contra entrega de Ana (A17).",
        chips: [
          { label: "Preparar cobro CoDi de Ana", action: "prepare_primary", message: "Prepara el cobro CoDi de Ana" },
          { label: "¿Quién me debe esta quincena?", action: "quincena", message: "¿Quién me debe esta quincena?" },
          { label: "Registrar nuevo pedido", action: "new_order_prompt", message: "Registrar nuevo pedido" },
          { label: "Ver qué ve Cocina", action: "kitchen", message: "Ver qué ve Cocina" }
        ],
        orders: [
          { reference: "A17", customer_alias: "Ana", product: "Pastel de chocolate", total_mxn: "MXN 700.00", deposit_mxn: "MXN 350.00", remaining_mxn: "MXN 700.00", ready_to_prepare: false, status_label: "Esperando anticipo", side_visible: true },
          { reference: "B18", customer_alias: "Luis", product: "Pastel de vainilla", total_mxn: "MXN 700.00", deposit_mxn: "MXN 350.00", remaining_mxn: "MXN 700.00", ready_to_prepare: false, status_label: "Esperando anticipo", side_visible: false }
        ]
      },
      unas: {
        id: "unas",
        divider: "Estudio de uñas + venta social · Karla (26/30 · Protagonista)",
        banner: "Escenario ilustrativo (datos sintéticos) · Viernes 4:45 p.m.: cancelación de último minuto (no-show de 2 h) + chamarra fiada («en la quincena te deposito»).",
        roleEyebrow: "Memoria operativa de citas y saldos",
        roleTitle: "Agenda y saldos · Karla",
        roleNote: "Blinda bloques de 90–120 min contra no-shows con anticipo CoDi y despersonaliza el cobro de ropa fiada en quincena.",
        plusExample: "Anota cita de gelish de 350 con 150 de anticipo para Camila mañana",
        openingUser: "TAVI, anótame a Fer mañana a las 11 para acrílicas de MXN 450, pídele MXN 150 de anticipo y dime cuánto me debe todavía de la chamarra beige",
        openingTrace: "MCP · create_order (U21) + list_orders (saldos de Fer)",
        openingReply: "Anoté la cita U21 de Fer (mañana sábado 11:00 a.m. · Uñas acrílicas MXN 450.00, anticipo MXN 150.00). Además, Fer aún debe MXN 380.00 de la chamarra beige entregada el 4 dic. ¿Preparo el cobro CoDi de MXN 150.00 para blindar su horario?",
        stage: "pending",
        primaryRef: "U21",
        primaryLabel: "Preparar anticipo CoDi MXN 150",
        draftTrace: "MCP · create_payment_request → req_u21 (borrador)",
        draftReply: "Vista previa lista: anticipo CoDi de MXN 150.00 para Fer (ahorras 7.14% frente a un link de pago remoto). Confirma en 1 toque humano para enviar la solicitud.",
        approveLabel: "Aprobar anticipo MXN 150 (1 toque)",
        requestedTrace: "Pey · Solicitud CoDi lista (0% comisión)",
        requestedReply: "Solicitud CoDi emitida por MXN 150.00 directo a tu banco (0% comisión). Fer autoriza en su app bancaria sin compartir capturas.",
        confirmLabel: "Simular pago CoDi de Fer",
        confirmedTrace: "Standard Webhooks · codi.qr.payment_received → U21",
        confirmedReply: "Anticipo confirmado: Fer pagó MXN 150.00 por CoDi. Tu cita del sábado 11:00 a.m. ya está blindada y su saldo pendiente quedó registrado al centavo (MXN 300.00 en cita + MXN 380.00 de la chamarra).",
        confirmedReadyLabel: "Cita blindada",
        bonusLabel: "Preparar recordatorio de quincena",
        bonusAction: "quincena",
        quincenaReply: "Borrador listo para el lunes 15 de quincena (tú decides si lo envías): «Hola Fer, te paso tu resumen automático de TAVI: queda pendiente MXN 380.00 de la chamarra beige. Te envío tu cobro CoDi sin comisión cuando me indiques». Así cobras sin pena personal.",
        chips: [
          { label: "Preparar anticipo MXN 150", action: "prepare_primary", message: "Prepara el anticipo CoDi de MXN 150 para Fer" },
          { label: "Preparar recordatorio de quincena", action: "quincena", message: "Prepara el recordatorio de quincena para la chamarra beige" },
          { label: "Registrar nueva cita", action: "new_order_prompt", message: "Registrar nueva cita" },
          { label: "Ver agenda y saldos", action: "kitchen", message: "Ver agenda y saldos" }
        ],
        orders: [
          { reference: "U21", customer_alias: "Fer", product: "Uñas acrílicas · Sáb 11:00 a.m.", total_mxn: "MXN 450.00", deposit_mxn: "MXN 150.00", remaining_mxn: "MXN 450.00", ready_to_prepare: false, status_label: "Esperando anticipo", side_visible: true },
          { reference: "R04", customer_alias: "Fer", product: "Chamarra beige (saldo fiado 4 dic)", total_mxn: "MXN 380.00", deposit_mxn: "MXN 380.00", remaining_mxn: "MXN 380.00", ready_to_prepare: false, status_label: "Saldo quincena", side_visible: true }
        ]
      },
      tecnico: {
        id: "tecnico",
        divider: "Técnico móvil AC y plomería · Martín y su ayudante (26/30)",
        banner: "Escenario ilustrativo (datos sintéticos) · Ayudante termina instalación de minisplit (MXN 2,400) en Cumbres; clienta sin efectivo y prefiere no depositar al ayudante.",
        roleEyebrow: "Cobro en domicilio sin hardware",
        roleTitle: "Vista Cuadrilla · Ayudante",
        roleNote: "El ayudante solo ve si el servicio quedó cobrado en la cuenta del dueño; cero efectivo en ruta y cero acceso bancario.",
        plusExample: "Anota reparación de fuga de 1100 con 1100 de cobro para Sr. Méndez",
        openingUser: "TAVI, manda cobro CoDi de MXN 2,400 por el minisplit de la Sra. Torres en Cumbres y avísame cuando caiga para que salga el chavo",
        openingTrace: "MCP · create_order (T42) → MXN 2,400.00",
        openingReply: "Registré T42 (Instalación minisplit · Sra. Torres, Cumbres · MXN 2,400.00). Cobrar por CoDi ahorra MXN 102 frente a link de tarjeta y evita efectivo en camioneta. ¿Preparo el cobro para tu aprobación?",
        stage: "pending",
        primaryRef: "T42",
        primaryLabel: "Preparar cobro CoDi MXN 2,400",
        draftTrace: "MCP · create_payment_request → req_t42 (borrador)",
        draftReply: "Solicitud lista por MXN 2,400.00 directo a tu cuenta de negocio ****1234 (0% comisión). Confirma en 1 toque humano para emitir el cobro oficial.",
        approveLabel: "Aprobar cobro MXN 2,400 (1 toque)",
        requestedTrace: "Pey · POST /codi/qr → QR oficial a nombre del negocio",
        requestedReply: "Cobro oficial CoDi emitido por MXN 2,400.00. La Sra. Torres ve el nombre de tu negocio en su app bancaria (botón unificado Circular 9/2026) y paga en segundos sin efectivo.",
        confirmLabel: "Simular abono recibido en banco",
        confirmedTrace: "Standard Webhooks · codi.qr.payment_received → T42",
        confirmedReply: "Pago de MXN 2,400.00 recibido directo en tu banco · MXN 0 de comisión (ahorraste MXN 102 vs. link). Ya notifiqué en Vista Cuadrilla al ayudante: «T42 autorizado para salir».",
        confirmedReadyLabel: "Autorizado para salir",
        bonusLabel: "Ver qué ve el ayudante",
        bonusAction: "kitchen",
        quincenaReply: "Esta semana llevas 1 servicio en ruta pendiente (T42 · MXN 2,400.00) y 1 mantenimiento programado sin anticipo (T43 · MXN 800.00).",
        chips: [
          { label: "Preparar cobro MXN 2,400", action: "prepare_primary", message: "Prepara el cobro CoDi de MXN 2,400 para la Sra. Torres" },
          { label: "¿Qué servicios faltan por cobrar?", action: "quincena", message: "¿Qué servicios faltan por cobrar esta semana?" },
          { label: "Registrar nuevo servicio", action: "new_order_prompt", message: "Registrar nuevo servicio" },
          { label: "Ver Vista Cuadrilla", action: "kitchen", message: "Ver Vista Cuadrilla" }
        ],
        orders: [
          { reference: "T42", customer_alias: "Sra. Torres", product: "Instalación minisplit · Cumbres", total_mxn: "MXN 2,400.00", deposit_mxn: "MXN 2,400.00", remaining_mxn: "MXN 2,400.00", ready_to_prepare: false, status_label: "Esperando pago", side_visible: true }
        ]
      },
      salud: {
        id: "salud",
        divider: "Fisioterapeuta / Psicólogo RESICO · Diego (24/30)",
        banner: "Escenario ilustrativo (datos sintéticos) · Paciente exige pago electrónico para deducir la consulta anual + 2 citas de mañana sin confirmar con pago.",
        roleEyebrow: "Agenda clínica + interoperabilidad MCP",
        roleTitle: "Citas y resumen MCP · Diego",
        roleNote: "Cobros electrónicos deducibles (0% comisión vs. terminal) y resúmenes semanales consultables desde Claude o ChatGPT vía MCP.",
        plusExample: "Anota sesión de fisioterapia de 850 con 850 de cobro para Andrea",
        openingUser: "TAVI, cóbrale a Rodrigo su sesión de hoy de MXN 850 y dime quién de mañana todavía no confirma con pago su cita",
        openingTrace: "MCP · create_order (S09) + list_orders (agenda mañana)",
        openingReply: "Registré la sesión S09 de Rodrigo por MXN 850.00 (medio electrónico deducible vía CoDi, ahorras ~MXN 35 por sesión vs. terminal). Para mañana tienes 2 citas sin pago confirmado: Laura (10:00 a.m.) y Carlos (6:00 p.m.).",
        stage: "pending",
        primaryRef: "S09",
        primaryLabel: "Preparar cobro CoDi MXN 850",
        draftTrace: "MCP · create_payment_request → req_s09 (borrador)",
        draftReply: "Solicitud CoDi lista para Rodrigo (S09 · Sesión de fisioterapia) por MXN 850.00 directo a tu cuenta RESICO ****1234. Confirma en 1 toque humano.",
        approveLabel: "Aprobar cobro MXN 850 (1 toque)",
        requestedTrace: "Pey · POST /codi/qr → QR CoDi deducible",
        requestedReply: "QR CoDi emitido por MXN 850.00. Al pagar desde su app bancaria, Rodrigo cumple el requisito de medio electrónico para su deducción anual.",
        confirmLabel: "Simular pago de Rodrigo",
        confirmedTrace: "Standard Webhooks · codi.qr.payment_received → S09",
        confirmedReply: "Cobro de MXN 850.00 a Rodrigo confirmado en tu banco (0% comisión). S09 quedó conciliada automáticamente en tu historial semanal.",
        confirmedReadyLabel: "Sesión conciliada",
        bonusLabel: "Ver resumen semanal vía MCP",
        bonusAction: "quincena",
        quincenaReply: "Consulta vía servidor MCP desde Claude o ChatGPT (herramienta list_orders): 18 sesiones conciliadas esta semana por MXN 15,300.00 (MXN 0 de comisión, ahorro aritmético ilustrativo ~MXN 2,000/mes vs. terminal). Pendientes de mañana: Laura (10:00 a.m.) y Carlos (6:00 p.m.).",
        chips: [
          { label: "Preparar cobro MXN 850", action: "prepare_primary", message: "Prepara el cobro CoDi de MXN 850 para Rodrigo" },
          { label: "Resumen semanal vía MCP", action: "quincena", message: "Muéstrame el resumen semanal conciliado vía MCP para mi contador" },
          { label: "Ver agenda de mañana", action: "kitchen", message: "Ver agenda y estado de sesiones" }
        ],
        orders: [
          { reference: "S09", customer_alias: "Rodrigo", product: "Sesión fisioterapia · Hoy (deducible)", total_mxn: "MXN 850.00", deposit_mxn: "MXN 850.00", remaining_mxn: "MXN 850.00", ready_to_prepare: false, status_label: "Esperando pago", side_visible: true },
          { reference: "S10", customer_alias: "Laura", product: "Cita mañana · 10:00 a.m.", total_mxn: "MXN 850.00", deposit_mxn: "MXN 300.00", remaining_mxn: "MXN 850.00", ready_to_prepare: false, status_label: "Sin confirmar", side_visible: true },
          { reference: "S11", customer_alias: "Carlos", product: "Cita mañana · 6:00 p.m.", total_mxn: "MXN 850.00", deposit_mxn: "MXN 300.00", remaining_mxn: "MXN 850.00", ready_to_prepare: false, status_label: "Sin confirmar", side_visible: true }
        ]
      },
      floreria: {
        id: "floreria",
        divider: "Florería local por WhatsApp · Valeria (26/30 · #1 lente Pey+Banxico)",
        banner: "Escenario ilustrativo (datos sintéticos) · Comprador 100% remoto por WhatsApp; debes confirmar el pago antes de cortar flor perecedera y mandar repartidor.",
        roleEyebrow: "Operación remota sin mermas",
        roleTitle: "Vista Repartidor · Entregas",
        roleNote: "El taller y el repartidor solo ven qué arreglo ya tiene pago verificado antes de cortar flor o salir a ruta.",
        plusExample: "Anota arreglo de girasoles de 650 con 650 de cobro para Jorge",
        openingUser: "TAVI, anota ramo de 24 rosas para entrega hoy 5 pm en Roma Norte por MXN 950, cobra completo por CoDi y avisa al repartidor en cuanto caiga",
        openingTrace: "MCP · create_order (F31) → MXN 950.00",
        openingReply: "Pedido F31 registrado (Ramo 24 rosas · Roma Norte 5:00 p.m. · MXN 950.00). El repartidor sigue en espera hasta confirmar abono real (ahorras MXN 43 frente a link remoto). ¿Preparo el cobro CoDi?",
        stage: "pending",
        primaryRef: "F31",
        primaryLabel: "Preparar cobro CoDi MXN 950",
        draftTrace: "MCP · create_payment_request → req_f31 (borrador)",
        draftReply: "Vista previa lista para F31 por MXN 950.00 directo a tu cuenta ****1234. Confirma en 1 toque humano para emitir el cobro.",
        approveLabel: "Aprobar cobro MXN 950 (1 toque)",
        requestedTrace: "Pey · POST /codi/qr → QR remoto listo",
        requestedReply: "Cobro CoDi emitido por MXN 950.00 (0% comisión). En cuanto el comprador confirme en su banco, el taller recibe luz verde automática.",
        confirmLabel: "Simular pago verificado en Pey",
        confirmedTrace: "Standard Webhooks · codi.qr.payment_received → F31",
        confirmedReply: "Pago confirmado por Pey: MXN 950.00 recibidos sin comisión. F31 cambió automáticamente a «Listo para cortar y enviar» en Vista Repartidor.",
        confirmedReadyLabel: "Listo para cortar y enviar",
        bonusLabel: "Ver qué ve el repartidor",
        bonusAction: "kitchen",
        quincenaReply: "Hoy solo falta confirmar el pedido F31 (MXN 950.00) para liberar el corte de flor antes de las 4:00 p.m.",
        chips: [
          { label: "Preparar cobro MXN 950", action: "prepare_primary", message: "Prepara el cobro CoDi de MXN 950 para F31" },
          { label: "Ver entregas pendientes", action: "quincena", message: "¿Qué entregas siguen sin pago hoy?" },
          { label: "Ver Vista Repartidor", action: "kitchen", message: "Ver Vista Repartidor" }
        ],
        orders: [
          { reference: "F31", customer_alias: "Cliente remoto", product: "Ramo 24 rosas · Roma Norte 5:00 p.m.", total_mxn: "MXN 950.00", deposit_mxn: "MXN 950.00", remaining_mxn: "MXN 950.00", ready_to_prepare: false, status_label: "Esperando pago", side_visible: true }
        ]
      },
      mascotas: {
        id: "mascotas",
        divider: "Estética canina de barrio · Luna Pet (24/30)",
        banner: "Escenario ilustrativo (datos sintéticos) · Mesa de grooming de 2 horas vacía si el dueño cancela sin aviso; clientela urbana bancarizada cada 3–4 semanas.",
        roleEyebrow: "Agenda de mesas de grooming",
        roleTitle: "Vista Mesa Grooming · Luna",
        roleNote: "Protege cada mesa de 2 horas con anticipo CoDi de MXN 200 sin comisiones de link ni capturas perdidas.",
        plusExample: "Anota baño y corte para Toby de 450 con 200 de anticipo para Mariana",
        openingUser: "TAVI, aparta baño y corte para Max (Golden) mañana a las 10 am por MXN 550 con MXN 200 de anticipo CoDi",
        openingTrace: "MCP · create_order (M14) → anticipo MXN 200.00",
        openingReply: "Aparté la mesa M14 para Max (Golden Retriever · mañana 10:00 a.m. · Total MXN 550.00, anticipo MXN 200.00). La cita queda marcada como pendiente hasta recibir el anticipo CoDi.",
        stage: "pending",
        primaryRef: "M14",
        primaryLabel: "Preparar anticipo CoDi MXN 200",
        draftTrace: "MCP · create_payment_request → req_m14 (borrador)",
        draftReply: "Vista previa lista para M14 (Baño y corte Max) por MXN 200.00 de anticipo directo a tu cuenta ****1234 (0% comisión). Confirma en 1 toque humano.",
        approveLabel: "Aprobar anticipo MXN 200 (1 toque)",
        requestedTrace: "Pey · POST /codi/qr → QR anticipo listo",
        requestedReply: "Solicitud CoDi emitida por MXN 200.00. Al autorizar el dueño de Max en su app bancaria, la mesa queda blindada automáticamente.",
        confirmLabel: "Simular pago de anticipo",
        confirmedTrace: "Standard Webhooks · codi.qr.payment_received → M14",
        confirmedReply: "Anticipo confirmado por Pey: MXN 200.00 recibidos sin comisión. M14 cambió a «Cita blindada» en Vista Mesa Grooming; restan MXN 350.00 al recoger a Max.",
        confirmedReadyLabel: "Cita blindada",
        bonusLabel: "Ver Vista Mesa Grooming",
        bonusAction: "kitchen",
        quincenaReply: "Para mañana tienes la cita M14 (Max · saldo restante MXN 350.00 tras confirmar el anticipo de MXN 200.00).",
        chips: [
          { label: "Preparar anticipo MXN 200", action: "prepare_primary", message: "Prepara el anticipo CoDi de MXN 200 para Max" },
          { label: "Ver saldos de mañana", action: "quincena", message: "¿Qué citas de mañana siguen sin anticipo?" },
          { label: "Ver Vista Mesa", action: "kitchen", message: "Ver Vista Mesa Grooming" }
        ],
        orders: [
          { reference: "M14", customer_alias: "Dueño de Max", product: "Baño y corte Golden · Mañana 10:00 a.m.", total_mxn: "MXN 550.00", deposit_mxn: "MXN 200.00", remaining_mxn: "MXN 550.00", ready_to_prepare: false, status_label: "Esperando anticipo", side_visible: true }
        ]
      }
    };
  }

  var scenarios = buildScenarios();
  var activeScenarioId = "reposteria";
  var seqCounter = 25;

  function activeScenario() {
    return scenarios[activeScenarioId] || scenarios.reposteria;
  }

  function nowTime() {
    var d = new Date();
    var hh = String(d.getHours()).padStart(2, "0");
    var mm = String(d.getMinutes()).padStart(2, "0");
    return hh + ":" + mm;
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function scrollBottom() {
    if (listEl) listEl.scrollTop = listEl.scrollHeight;
  }

  function switchMobileTab(target) {
    if (!tabChatBtn || !tabKitchenBtn || !chatPane || !kitchenPane) return;
    var showKitchen = target === "kitchen";
    tabChatBtn.classList.toggle("is-active", !showKitchen);
    tabKitchenBtn.classList.toggle("is-active", showKitchen);
    tabChatBtn.setAttribute("aria-selected", String(!showKitchen));
    tabKitchenBtn.setAttribute("aria-selected", String(showKitchen));
    chatPane.classList.toggle("is-hidden-mobile", showKitchen);
    kitchenPane.classList.toggle("is-hidden-mobile", !showKitchen);
  }

  function renderKitchenProjection(orders) {
    if (!kitchenListEl || !Array.isArray(orders)) return;
    while (kitchenListEl.firstChild) {
      kitchenListEl.removeChild(kitchenListEl.firstChild);
    }
    var sc = allowFallback ? activeScenario() : null;
    var assigned = allowFallback ? orders.filter(function (item) {
      return item.side_visible !== false;
    }) : orders;
    var readyText = sc ? sc.confirmedReadyLabel : "Listo para preparar";
    assigned.forEach(function (item) {
      var li = el(
        "li",
        "tavi-kitchen-item" + (item.ready_to_prepare ? "" : " is-pending")
      );
      var head = el("div", "tavi-kitchen-head");
      head.appendChild(el("span", "tavi-kitchen-code", item.reference));
      var pillCls = item.ready_to_prepare
        ? "tavi-pill tavi-pill-light-verified"
        : "tavi-pill tavi-pill-light-pending";
      head.appendChild(
        el(
          "span",
          pillCls,
          item.ready_to_prepare ? readyText : (item.status_label || "Esperando anticipo")
        )
      );
      li.appendChild(head);
      // Proyección cerrada de rol operativo: solo folio, producto y estado (cero nombres/montos)
      li.appendChild(el("strong", "", item.product));
      kitchenListEl.appendChild(li);
    });
  }

  function renderChipsForScenario(sc) {
    if (!chipRailEl || !sc || !Array.isArray(sc.chips)) return;
    while (chipRailEl.firstChild) {
      chipRailEl.removeChild(chipRailEl.firstChild);
    }
    sc.chips.forEach(function (chip) {
      var btn = el("button", "tavi-chip", chip.label);
      btn.setAttribute("type", "button");
      btn.setAttribute("data-chip-action", chip.action);
      btn.setAttribute("data-chip-message", chip.message);
      chipRailEl.appendChild(btn);
    });
  }

  function appendOwnerMessage(text) {
    var wrap = el("article", "tavi-msg tavi-msg-owner");
    wrap.appendChild(el("div", "tavi-bubble", text));
    wrap.appendChild(el("span", "tavi-bubble-time", nowTime()));
    listEl.appendChild(wrap);
    scrollBottom();
  }

  function appendAgentTurn(turn, retryTurn) {
    var wrap = el("article", "tavi-msg tavi-msg-agent");

    if (turn.mcp_trace) {
      var trace = el("div", "tavi-mcp-trace");
      trace.appendChild(el("span", "tavi-mcp-dot"));
      trace.appendChild(el("span", "", turn.mcp_trace));
      wrap.appendChild(trace);
    }

    var bubble = el("div", "tavi-bubble");
    if (turn.text) {
      bubble.appendChild(el("div", "", turn.text));
    }

    if (turn.future_badge) {
      var futureCard = el("div", "tavi-inbubble-card");
      futureCard.appendChild(el("span", "tavi-pill tavi-pill-future", turn.future_badge));
      if (turn.future_detail) {
        futureCard.appendChild(el("div", "", turn.future_detail));
      }
      bubble.appendChild(futureCard);
    }

    if (Array.isArray(turn.orders) && turn.orders.length > 0) {
      var card = el("div", "tavi-inbubble-card");
      turn.orders.forEach(function (o) {
        var row = el("div", "tavi-inbubble-row");
        var left = el("span", "");
        var title = o.reference + " · " + o.customer_alias + " (" + o.product + ")";
        left.appendChild(el("strong", "", title));
        left.appendChild(document.createTextNode(" · "));
        left.appendChild(el("span", "tavi-amount", "Cobro " + o.deposit_mxn));
        row.appendChild(left);

        var pCls = o.ready_to_prepare
          ? "tavi-pill tavi-pill-verified"
          : "tavi-pill tavi-pill-pending";
        row.appendChild(el("span", pCls, o.status_label));
        card.appendChild(row);
      });
      bubble.appendChild(card);
    }

    if (turn.approval_card) {
      var ac = turn.approval_card;
      var aCard = el("div", "tavi-inbubble-card");
      var r1 = el("div", "tavi-inbubble-row");
      r1.appendChild(el("strong", "", "Solicitud " + ac.reference + " · " + ac.product));
      r1.appendChild(el("span", "tavi-amount", ac.amount_mxn));
      aCard.appendChild(r1);

      var r2 = el("div", "tavi-inbubble-row");
      r2.appendChild(el("span", "", "Destino: " + ac.masked_destination));
      r2.appendChild(el("span", "tavi-pill tavi-pill-pending", "Requiere aprobación humana"));
      aCard.appendChild(r2);

      var linkLabel = ac.approve_url === "/login"
        ? "Probar aprobación real con CoDi (iniciar sesión) →"
        : "Revisar y aprobar QR en tu teléfono →";
      var link = el("a", "tavi-approve-cta", linkLabel);
      var safeUrl = typeof ac.approve_url === "string" && safeApproveUrlRe.test(ac.approve_url)
        ? ac.approve_url
        : "#";
      link.setAttribute("href", safeUrl);
      aCard.appendChild(link);
      bubble.appendChild(aCard);
    }

    if (Array.isArray(turn.actions) && turn.actions.length > 0) {
      var bar = el("div", "tavi-inline-actions");
      turn.actions.forEach(function (act) {
        var cls = act.primary ? "tavi-inline-btn tavi-inline-btn-primary" : "tavi-inline-btn";
        var btn = el("button", cls, act.label);
        btn.setAttribute("type", "button");
        btn.addEventListener("click", function () {
          handleUserTurn(act.message || act.label, act.action || "");
        });
        bar.appendChild(btn);
      });
      bubble.appendChild(bar);
    }

    if (retryTurn) {
      var retryBar = el("div", "tavi-inline-actions");
      var retryBtn = el("button", "tavi-inline-btn", "Reintentar el mismo mensaje");
      retryBtn.type = "button";
      retryBtn.addEventListener("click", function () {
        if (turnInFlight) return;
        retryBar.remove();
        submitTurn(retryTurn);
      });
      retryBar.appendChild(retryBtn);
      bubble.appendChild(retryBar);
    }

    wrap.appendChild(bubble);
    wrap.appendChild(el("span", "tavi-bubble-time", nowTime()));
    listEl.appendChild(wrap);
    scrollBottom();

    if (Array.isArray(turn.kitchen_orders)) {
      renderKitchenProjection(turn.kitchen_orders);
    }
  }

  function parseOrderFromMessage(msg) {
    var nums = msg.match(/\d+(?:[.,]\d{1,2})?/g) || [];
    var total = nums.length >= 1 ? Number(nums[0].replace(",", ".")) : 800;
    var deposit = nums.length >= 2 ? Number(nums[1].replace(",", ".")) : Math.round(total / 2);
    var aliasMatch = msg.match(/para\s+([A-Za-zÁÉÍÓÚÑáéíóúñ]+)/i);
    var alias = aliasMatch ? aliasMatch[1] : "Cliente";
    var prod = "Pedido personalizado";
    if (/uñas|gelish|acrílic/i.test(msg)) prod = "Cita de uñas";
    else if (/minisplit|fuga|clima|plomer/i.test(msg)) prod = "Servicio técnico en domicilio";
    else if (/sesión|fisio|terapia|consulta/i.test(msg)) prod = "Sesión clínica deducible";
    else if (/ramo|rosas|girasol|flor/i.test(msg)) prod = "Arreglo floral a domicilio";
    else if (/baño|corte|grooming|perro/i.test(msg)) prod = "Baño y corte estético";
    else if (/fresa/i.test(msg)) prod = "Pastel de fresa";
    else if (/dinosaurio/i.test(msg)) prod = "Pastel de dinosaurio";
    else if (/chocolate/i.test(msg)) prod = "Pastel de chocolate";
    else if (/pastel/i.test(msg)) prod = "Pastel sobre pedido";
    return {
      alias: alias,
      product: prod,
      total: "MXN " + total.toFixed(2),
      deposit: "MXN " + deposit.toFixed(2)
    };
  }

  function activateScenario(scenarioId) {
    if (!allowFallback || !scenarios[scenarioId]) return;
    scenarios = buildScenarios();
    activeScenarioId = scenarioId;
    awaitingNewOrder = false;
    var sc = activeScenario();

    if (scenarioBarEl) {
      var pills = scenarioBarEl.querySelectorAll("button[data-scenario]");
      pills.forEach(function (pill) {
        var isCurrent = pill.getAttribute("data-scenario") === scenarioId;
        pill.classList.toggle("is-active", isCurrent);
        pill.setAttribute("aria-selected", String(isCurrent));
      });
    }
    if (scenarioBannerEl) scenarioBannerEl.textContent = sc.banner;
    if (roleEyebrowEl) roleEyebrowEl.textContent = sc.roleEyebrow;
    if (roleTitleEl) roleTitleEl.textContent = sc.roleTitle;
    if (roleNoteEl) roleNoteEl.textContent = sc.roleNote;
    if (tabKitchenBtn) tabKitchenBtn.textContent = sc.roleTitle;

    renderChipsForScenario(sc);
    renderKitchenProjection(sc.orders);

    if (listEl) {
      while (listEl.firstChild) {
        listEl.removeChild(listEl.firstChild);
      }
      listEl.appendChild(el("div", "tavi-date-divider", sc.divider));
      appendOwnerMessage(sc.openingUser);
      appendAgentTurn({
        mcp_trace: sc.openingTrace,
        text: sc.openingReply,
        orders: sc.orders,
        kitchen_orders: sc.orders,
        actions: [
          { label: sc.primaryLabel, message: sc.primaryLabel, action: "prepare_primary", primary: true },
          { label: sc.bonusLabel, message: sc.bonusLabel, action: sc.bonusAction, primary: false }
        ]
      });
    }
    switchMobileTab("chat");
  }

  function runLocalFallback(message, action) {
    var sc = activeScenario();
    var lower = (message || "").toLowerCase();

    if (action === "kitchen" || /cocina|cuadrilla|repartidor|mesa|agenda/.test(lower)) {
      switchMobileTab("kitchen");
      return {
        mcp_trace: "MCP · list_orders (proyección cerrada por rol)",
        text: sc.roleTitle + " muestra únicamente folio, servicio y estado verificado (cero contraseñas ni datos bancarios).",
        kitchen_orders: sc.orders
      };
    }

    if (action === "quincena" || /quincena|debe|recordatorio|resumen|contador|entregas|servicios faltan/.test(lower)) {
      return {
        mcp_trace: "MCP · list_orders → Memoria operativa accionable",
        text: sc.quincenaReply,
        orders: sc.orders,
        kitchen_orders: sc.orders
      };
    }

    if (action === "new_order_prompt") {
      awaitingNewOrder = true;
      return {
        text: "Claro. Escríbeme servicio o producto, total, anticipo y nombre del cliente en un solo mensaje. Ejemplo: «" + sc.plusExample + "»."
      };
    }

    if (awaitingNewOrder || /anota|registra|nuevo pedido|nueva cita|nuevo servicio/.test(lower)) {
      awaitingNewOrder = false;
      var parsed = parseOrderFromMessage(message);
      var ref = "N" + seqCounter;
      seqCounter += 1;
      var created = {
        reference: ref,
        customer_alias: parsed.alias,
        product: parsed.product,
        total_mxn: parsed.total,
        deposit_mxn: parsed.deposit,
        remaining_mxn: parsed.total,
        ready_to_prepare: false,
        status_label: "Esperando anticipo",
        side_visible: true
      };
      sc.orders.push(created);
      return {
        mcp_trace: "MCP · create_order → " + ref,
        text: "El registro ficticio " + ref + " quedó guardado en este escenario de demostración.",
        orders: [created],
        kitchen_orders: sc.orders
      };
    }

    if ((action === "prepare_primary" || action === "prepare_a17" || /prepara|cobra|anticipo|codi/.test(lower)) && sc.stage === "pending") {
      sc.stage = "draft";
    } else if (action === "demo_approve_primary" && sc.stage === "draft") {
      sc.stage = "requested";
    } else if (action === "demo_confirm_primary" && sc.stage === "requested") {
      sc.stage = "confirmed";
      var primaryOrder = sc.orders[0];
      primaryOrder.ready_to_prepare = true;
      primaryOrder.status_label = sc.confirmedReadyLabel;
    }

    if (sc.stage === "pending") {
      return {
        mcp_trace: sc.openingTrace,
        text: sc.openingReply,
        orders: sc.orders,
        kitchen_orders: sc.orders,
        actions: [{ label: sc.primaryLabel, message: sc.primaryLabel, action: "prepare_primary", primary: true }]
      };
    }
    if (sc.stage === "draft") {
      return {
        mcp_trace: sc.draftTrace,
        text: sc.draftReply,
        orders: sc.orders,
        kitchen_orders: sc.orders,
        actions: [{ label: sc.approveLabel, message: sc.approveLabel, action: "demo_approve_primary", primary: true }]
      };
    }
    if (sc.stage === "requested") {
      return {
        mcp_trace: sc.requestedTrace,
        text: sc.requestedReply,
        orders: sc.orders,
        kitchen_orders: sc.orders,
        actions: [{ label: sc.confirmLabel, message: sc.confirmLabel, action: "demo_confirm_primary", primary: true }]
      };
    }
    return {
      mcp_trace: sc.confirmedTrace,
      text: sc.confirmedReply,
      orders: sc.orders,
      kitchen_orders: sc.orders,
      actions: [{ label: sc.bonusLabel, message: sc.bonusLabel, action: sc.bonusAction, primary: true }]
    };
  }

  function sendToTransport(message, action, turnId, history) {
    if (window.TAVI_CHAT_API && typeof window.TAVI_CHAT_API.sendTurn === "function") {
      return Promise.resolve(window.TAVI_CHAT_API.sendTurn({
        message: message, action: action, turn_id: turnId, history: history || []
      }));
    }
    if (apiUrl) {
      var headers = { "Content-Type": "application/json", Accept: "application/json" };
      if (csrfToken) {
        headers["X-CSRF-Token"] = csrfToken;
      }
      return fetch(apiUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: headers,
        body: JSON.stringify({
          message: message,
          action: action,
          history: history || [],
          turn_id: turnId
        })
      }).then(function (resp) {
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        return resp.json();
      });
    }
    if (allowFallback) {
      return Promise.resolve(runLocalFallback(message, action));
    }
    return Promise.resolve({ text: "No hay endpoint de chat configurado." });
  }

  function handleUserTurn(message, action) {
    var trimmed = (message || "").trim();
    if (!trimmed || turnInFlight) return;
    appendOwnerMessage(trimmed);
    var turnId = Array.from(window.crypto.getRandomValues(new Uint8Array(16)), function (byte) {
      return byte.toString(16).padStart(2, "0");
    }).join("");
    submitTurn({
      id: turnId,
      message: trimmed,
      action: action || "",
      history: chatHistory.slice(-8)
    });
  }

  function submitTurn(request) {
    turnInFlight = true;
    sendToTransport(request.message, request.action, request.id, request.history)
      .then(function (turn) {
        chatHistory.push({ role: "user", content: request.message.slice(0, 400) });
        if (turn && typeof turn.text === "string" && turn.text.trim()) {
          chatHistory.push({ role: "assistant", content: turn.text.trim().slice(0, 400) });
        }
        chatHistory = chatHistory.slice(-8);
        appendAgentTurn(turn);
      })
      .catch(function () {
        if (allowFallback) {
          appendAgentTurn(runLocalFallback(request.message, request.action));
        } else {
          appendAgentTurn({
            text: "No pude recibir la respuesta. Reintenta el mismo mensaje para recuperar el resultado."
          }, request);
        }
      })
      .finally(function () {
        turnInFlight = false;
      });
  }

  if (allowFallback && scenarioBarEl) {
    scenarioBarEl.addEventListener("click", function (ev) {
      var pill = ev.target.closest("button[data-scenario]");
      if (!pill) return;
      var targetId = pill.getAttribute("data-scenario");
      if (targetId) activateScenario(targetId);
    });
  }

  if (formEl && inputEl) {
    formEl.addEventListener("submit", function (ev) {
      ev.preventDefault();
      if (turnInFlight) return;
      var val = inputEl.value;
      inputEl.value = "";
      handleUserTurn(val, "");
    });
  }

  if (chipRailEl) {
    chipRailEl.addEventListener("click", function (ev) {
      var btn = ev.target.closest("button[data-chip-message]");
      if (!btn) return;
      handleUserTurn(
        btn.getAttribute("data-chip-message") || btn.textContent,
        btn.getAttribute("data-chip-action") || ""
      );
    });
  }

  if (plusBtn && inputEl) {
    plusBtn.addEventListener("click", function () {
      inputEl.value = allowFallback
        ? activeScenario().plusExample
        : "Anota una cita de uñas de 450 con 150 de anticipo para Fer";
      inputEl.focus();
    });
  }

  if (tabChatBtn) {
    tabChatBtn.addEventListener("click", function () {
      switchMobileTab("chat");
    });
  }

  if (tabKitchenBtn) {
    tabKitchenBtn.addEventListener("click", function () {
      switchMobileTab("kitchen");
    });
  }

  var copyMcpBtn = document.getElementById("tavi-copy-mcp-btn");
  var mcpPromptEl = document.getElementById("tavi-mcp-prompt");
  if (copyMcpBtn && mcpPromptEl) {
    copyMcpBtn.addEventListener("click", function () {
      var textToCopy = (mcpPromptEl.textContent || "").trim();
      if (!textToCopy || !navigator.clipboard || !navigator.clipboard.writeText) return;
      navigator.clipboard.writeText(textToCopy).then(function () {
        var orig = copyMcpBtn.textContent;
        copyMcpBtn.textContent = "¡Mensaje copiado para reenviar!";
        window.setTimeout(function () {
          copyMcpBtn.textContent = orig;
        }, 2200);
      });
    });
  }
})();
