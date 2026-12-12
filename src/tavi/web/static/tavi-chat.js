/* TAVI · Controlador conversacional vanilla JS (/static/tavi-chat.js)
 * Reglas de seguridad: cero innerHTML, cero eval, 100% createElement + textContent.
 * Capa de transporte desacoplada: usa data-api-url / window.TAVI_CHAT_API con fallback local.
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

  var apiUrl = app.getAttribute("data-api-url") || "";
  var allowFallback = app.getAttribute("data-demo-fallback") !== "false";
  var csrfToken = app.getAttribute("data-csrf-token") || "";
  var awaitingNewOrder = false;
  var turnInFlight = false;
  var chatHistory = [];
  var safeApproveUrlRe = /^(\/approve\/[A-Za-z0-9_-]{1,64}|\/login)$/;

  var demoState = {
    anaStage: "pending",
    seq: 19,
    orders: [
      {
        reference: "A17",
        customer_alias: "Ana",
        product: "Pastel de chocolate",
        total_mxn: "MXN 700.00",
        deposit_mxn: "MXN 350.00",
        remaining_mxn: "MXN 700.00",
        ready_to_prepare: false,
        status_label: "Esperando anticipo"
      },
      {
        reference: "B18",
        customer_alias: "Luis",
        product: "Pastel de vainilla",
        total_mxn: "MXN 700.00",
        deposit_mxn: "MXN 350.00",
        remaining_mxn: "MXN 700.00",
        ready_to_prepare: false,
        status_label: "Esperando anticipo"
      }
    ]
  };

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
    var assigned = allowFallback ? orders.filter(function (item) {
      return item.reference === "A17";
    }) : orders;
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
          item.ready_to_prepare ? "Listo para preparar" : "Esperando anticipo"
        )
      );
      li.appendChild(head);
      // Proyección cerrada de Cocina: solo folio, producto y estado (cero nombres/montos)
      li.appendChild(el("strong", "", item.product));
      kitchenListEl.appendChild(li);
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
        left.appendChild(el("span", "tavi-amount", "Anticipo " + o.deposit_mxn));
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
    if (/fresa/i.test(msg)) prod = "Pastel de fresa";
    else if (/tres leches/i.test(msg)) prod = "Pastel de tres leches";
    else if (/chocolate/i.test(msg)) prod = "Pastel de chocolate";
    else if (/pastel/i.test(msg)) prod = "Pastel sobre pedido";
    return {
      alias: alias,
      product: prod,
      total: "MXN " + total.toFixed(2),
      deposit: "MXN " + deposit.toFixed(2)
    };
  }

  function runLocalFallback(message, action) {
    var lower = (message || "").toLowerCase();

    if (action === "kitchen" || /cocina/.test(lower)) {
      switchMobileTab("kitchen");
      return {
        text: "Cocina ve el folio, el producto y el estado del pedido asignado.",
        kitchen_orders: demoState.orders
      };
    }

    if (action === "future_pizza" || /pizza/.test(lower)) {
      return {
        future_badge: "Visión futura · ejemplo conceptual",
        text: "En una fase futura, el mismo flujo de aprobación humana servirá para compras cotidianas del equipo sin salir del chat.",
        future_detail: "Ejemplo del comercial: «Pedir pizza para el equipo» — siempre con confirmación humana del monto antes de autorizar en el banco. Esta función no forma parte del MVP productivo de hoy."
      };
    }

    if (action === "prepare_a17" && demoState.anaStage === "pending") {
      demoState.anaStage = "draft";
    }
    if (action === "demo_approve_a17" && demoState.anaStage === "draft") {
      demoState.anaStage = "requested";
    }
    if (action === "demo_confirm_ana" && demoState.anaStage === "requested") {
      demoState.anaStage = "confirmed";
      var ana = demoState.orders[0];
      ana.ready_to_prepare = true;
      ana.status_label = "Anticipo confirmado";
      ana.remaining_mxn = "MXN 350.00";
    }

    if (action === "new_order_prompt") {
      awaitingNewOrder = true;
      return {
        text: "Claro. Escríbeme producto, total, anticipo y nombre del cliente en un solo mensaje. Ejemplo: «Anota un pastel de fresa de 800 con 400 de anticipo para Sofía»."
      };
    }

    if (awaitingNewOrder || /anota|registra|nuevo pedido/.test(lower)) {
      awaitingNewOrder = false;
      var parsed = parseOrderFromMessage(message);
      var ref = "C" + demoState.seq;
      demoState.seq += 1;
      var created = {
        reference: ref,
        customer_alias: parsed.alias,
        product: parsed.product,
        total_mxn: parsed.total,
        deposit_mxn: parsed.deposit,
        remaining_mxn: parsed.total,
        ready_to_prepare: false,
        status_label: "Esperando anticipo"
      };
      demoState.orders.push(created);
      return {
        text: "El pedido ficticio " + ref + " quedó en esta conversación de ejemplo.",
        orders: [created],
        kitchen_orders: demoState.orders
      };
    }

    var steps = {
      pending: ["Ana y Luis deben el mismo anticipo de MXN 350.00.", "Preparar solicitud de Ana", "prepare_a17"],
      draft: ["Revisa A17, el anticipo de MXN 350.00 y el destino ficticio ****1234.", "Aprobar solicitud ficticia", "demo_approve_a17"],
      requested: ["La solicitud de ejemplo quedó aprobada. En un cobro real, Ana autorizaría el pago en su banco.", "Simular confirmación de Ana", "demo_confirm_ana"],
      confirmed: ["En este ejemplo, A17 · Ana queda listo para preparar. El anticipo de Luis sigue pendiente.", "Ver qué ve Cocina", "kitchen"]
    };
    var step = steps[demoState.anaStage];
    return {
      text: step[0],
      orders: demoState.orders,
      kitchen_orders: demoState.orders,
      actions: [{ label: step[1], message: step[1], action: step[2], primary: true }]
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
      inputEl.value = "Anota un pastel de fresa de 800 con 400 de anticipo para Sofía";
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
