(() => {
  "use strict";

  const ROLES = {
    codex: "Codex", antigravity: "Antigravity", opencode: "OpenCode", dsh: "DSH",
    kimicode: "Kimi Code", kimiwork: "Kimi Work", zcode: "Z-Code",
  };
  const ROLE_ALIASES = { kimi: "kimicode", "kimi-code": "kimicode", "kimi-work": "kimiwork", "z-code": "zcode" };
  const COLUMNS = [
    { id: "pending", title: "待派工 / 计划待确认" },
    { id: "executing", title: "执行中" },
    { id: "needs", title: "需你介入 (Needs you)" },
    { id: "returned", title: "已交回 / 待终验" },
  ];
  const STATUS_LABELS = {
    pending: "待派工", "pending-receipt": "待接收", plan_unconfirmed: "计划待确认",
    executing: "执行中", claimed: "执行中", delivered: "执行中", running: "执行中",
    "waiting-context": "等待上下文", blocked: "待核", paused: "暂停待停写",
    "needs-verification": "待核", binding_unverified: "绑定待核", returned: "已交回",
    handed_back: "已交回", accepted: "已验收", "codex-accepted": "已验收",
    awaiting_codex_acceptance: "已评审待终验",
  };
  const VERIFICATION = {
    match: { label: "match", icon: "shield-check" },
    mismatch: { label: "mismatch", icon: "alert-triangle" },
    unknown: { label: "unknown", icon: "clock" },
  };
  const STORAGE_KEY = "teamup.v2.4.ui";
  const POLL_ACTIVE_MS = 3000;
  const POLL_HIDDEN_MS = 9000;
  const $ = (selector) => document.querySelector(selector);

  function icon(name, className = "") {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", `icon ${className}`.trim());
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `#icon-${name}`);
    svg.append(use);
    return svg;
  }

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function sanitizeText(value, maxLength = 180) {
    let text = value === undefined || value === null ? "" : String(value);
    const boardToken = typeof window.__TEAMUP_BOARD_TOKEN__ === "string" ? window.__TEAMUP_BOARD_TOKEN__.trim() : "";
    if (boardToken) text = text.split(boardToken).join("[令牌已隐藏]");
    text = text.replace(/\bBearer\s+[^\s<>"']+/gi, "Bearer [令牌已隐藏]");
    text = text.replace(/\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b/g, "MSK-XXXX");
    text = text.replace(/\b[0-9a-fA-F]{64}\b/g, "[摘要已隐藏]");
    const extension = "(?:txt|md|json|log|db|sqlite3|py|js|ts|tsx|jsx|css|html?|sh|bat|cmd|ps1|env|ini|cfg|conf|xml|lock|bin|dat|csv|png|jpe?g|pdf|zip|exe|dll|ya?ml|toml|pem|key|crt|docx?|xlsx?|gz|tar|tgz|mp4|mp3|wav)";
    text = text.replace(new RegExp(String.raw`[A-Za-z]:[\\/][^\n\r<>"']+?\.${extension}\b`, "gi"), "[路径已隐藏]");
    text = text.replace(new RegExp(String.raw`\\\\[^\n\r<>"']+?\.${extension}\b`, "gi"), "[路径已隐藏]");
    text = text.replace(new RegExp(String.raw`/(?:etc|Users|home|tmp|var|opt|mnt|media|root|srv|data|usr)(?:\/[^\n\r<>"']+?)?\.${extension}\b`, "gi"), "[路径已隐藏]");
    text = text.replace(new RegExp(String.raw`(?:^|[\s(（])((?:[\p{L}\p{N}_.-]+[\\/])+(?:\.env|[\p{L}\p{N}_. -]+?\.${extension}))\b`, "giu"), (match) => match.replace(match.trim(), "[路径已隐藏]"));
    const pathStop = String.raw`(?=\s+(?:以及|和|与|及|并|后|再|然后|请|检查|完成|汇报|token=|api_key=|secret=|password=|[A-Za-z]:[\\/]|\/(?:etc|Users|home|tmp|var|opt|mnt|media|root|srv|data|usr))|[\n\r<>"'，。；！？]|$)`;
    text = text.replace(new RegExp(String.raw`(?:[A-Za-z]:[\\/]|\\\\|\/(?:etc|Users|home|tmp|var|opt|mnt|media|root|srv|data|usr))[^\n\r<>"'，。；！？]+?${pathStop}`, "gi"), "[路径已隐藏]");
    text = text.replace(/\b(token|api[_-]?key|secret|password|client_secret|access_token)\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;，。；]+)/gi, "$1=[凭据已隐藏]");
    text = text.replace(/\bAuthorization:\s*Basic\s+[^\s,;，。；]+/gi, "Authorization: Basic [凭据已隐藏]");
    text = text.replace(/\b(?:sk-[A-Za-z0-9_-]{6,}|ghp_[A-Za-z0-9_-]{6,}|github_pat_[A-Za-z0-9_-]{6,})\b/g, "[凭据已隐藏]");
    text = text.replace(/\bsession_[A-Za-z0-9_-]+\b/g, "MSK-XXXX");
    text = text.replace(/\b(session[_-]?id|conversation[_-]?key)\s*[:=]\s*["']?[A-Za-z0-9_-]+/gi, "$1=MSK-XXXX");
    return text.slice(0, maxLength);
  }

  function normalizeRole(value) {
    const raw = sanitizeText(value, 48).trim();
    const normalized = ROLE_ALIASES[raw] || raw;
    return Object.prototype.hasOwnProperty.call(ROLES, normalized) ? normalized : "unknown";
  }

  function roleName(value) {
    const role = normalizeRole(value);
    return role === "unknown" ? "未知端" : ROLES[role];
  }

  function publicRef(value, prefix) {
    const ref = sanitizeText(value, 56).toUpperCase();
    return /^(ART|EVD|MSK|Q|R|CLM|T)-[A-Z0-9][A-Z0-9-]{0,47}$/.test(ref) ? ref : `${prefix}-XXXX`;
  }

  function taskRef(value) {
    const ref = sanitizeText(value, 64).toUpperCase();
    return /^T-[A-Z0-9][A-Z0-9-]{0,55}$/.test(ref) ? ref : "T-XXXX";
  }

  function verification(value) {
    const raw = typeof value === "object" && value !== null
      ? value.comparisonStatus || value.verificationState || value.status : value;
    if (["match", "verified", "verified-current"].includes(raw)) return "match";
    return raw === "mismatch" ? "mismatch" : "unknown";
  }

  function attemptLabel(agent) {
    const direct = agent.attempt ?? agent.attemptNo ?? agent.assignment?.currentAttemptNo;
    if (Number.isInteger(Number(direct)) && Number(direct) > 0) return `a${Number(direct)}`;
    const id = String(agent.assignment?.currentAttemptId || agent.currentAttemptId || "");
    const match = /(\d+)$/.exec(id);
    return match ? `a${Number(match[1])}` : "a?";
  }

  function columnFor(agent) {
    const state = agent.column || agent.activity?.state || agent.status || "needs-verification";
    if (["pending", "pending-receipt", "plan_unconfirmed", "awaiting_plan"].includes(state)) return "pending";
    if (["needs", "blocked", "paused", "needs-verification", "binding_unverified", "cancel_requested", "pending-approval"].includes(state)) return "needs";
    if (["returned", "handed_back", "accepted", "codex-accepted", "awaiting_codex_acceptance", "completed"].includes(state)) return "returned";
    if (["executing", "claimed", "delivered", "running", "waiting-context"].includes(state)) return "executing";
    return "needs";
  }

  function normalizeChange(item) {
    return {
      ref: publicRef(item?.publicRef || item?.id || item?.ref, "ART"),
      evidenceRef: publicRef(item?.evidenceRef || item?.evidence || item?.evidenceId, "EVD"),
      sessionRef: publicRef(item?.sessionRef || item?.maskedSessionRef, "MSK"),
      verification: verification(item?.verification || item?.verificationState || item?.comparisonStatus),
    };
  }

  function changesFor(agent) {
    if (Array.isArray(agent.changes)) return agent.changes.slice(0, 50).map(normalizeChange);
    const receipts = Array.isArray(agent.receipts) ? agent.receipts : [];
    const artifacts = receipts.flatMap((receipt) => Array.isArray(receipt?.artifacts) ? receipt.artifacts : []);
    const direct = Array.isArray(agent.artifacts) ? agent.artifacts : artifacts;
    return direct.slice(0, 50).map(normalizeChange);
  }

  function normalizeAgent(agent) {
    const role = normalizeRole(agent?.role || agent?.id);
    const changes = changesFor(agent || {});
    const summary = agent?.verification ? verification(agent.verification)
      : !changes.length ? "unknown"
      : changes.some((item) => item.verification === "mismatch") ? "mismatch"
      : changes.some((item) => item.verification === "unknown") ? "unknown" : "match";
    const state = agent?.activity?.state || agent?.status;
    return {
      role,
      column: columnFor(agent || {}),
      status: sanitizeText(agent?.status || STATUS_LABELS[state] || STATUS_LABELS[columnFor(agent || {})] || "待核", 32),
      attempt: attemptLabel(agent || {}),
      online: agent?.online === false || agent?.health?.online === false ? false : agent?.online === true || agent?.health?.online === true,
      verification: summary,
      artifactCount: Number.isInteger(agent?.artifactCount) ? agent.artifactCount : changes.length,
      deliveryNote: sanitizeText(agent?.deliveryNote || "", 160),
      changes,
    };
  }

  function normalizeMessage(message) {
    const state = message?.state || message?.status;
    return {
      id: publicRef(message?.publicRef || message?.id, "Q"),
      from: normalizeRole(message?.from || message?.from_role || message?.senderAgentId),
      to: normalizeRole(message?.to || message?.to_role || message?.recipientAgentId),
      state: sanitizeText(({ delivered: "已送达", returned: "已交回", handed_back: "已交回", accepted: "已验收", "codex-accepted": "已验收", executing: "执行中", "已交回": "已交回", "已送达": "已送达", "执行中": "执行中", "已验收": "已验收" })[state] || "待核", 16),
      time: sanitizeText(message?.time || message?.sentAt || message?.createdAt || message?.created_at, 32),
    };
  }

  const NEED_GUIDANCE = {
    confirm_plan: "由主控核对当前计划版本后确认",
    verify_and_resume: "核对该次尝试的停写证据后再恢复",
    verify_binding: "核对原会话身份和绑定有效期",
    inspect_branch: "查看该分支的受控证据",
    accept_task: "由 Codex 核对交付证据后终验",
  };

  function normalizeNeeds(payload) {
    if (!payload || !Array.isArray(payload.items)) return [];
    return payload.items.slice(0, 50).map((raw) => {
      const item = {
        kind: sanitizeText(raw?.kind, 40),
        severity: ["critical", "high", "medium"].includes(raw?.severity) ? raw.severity : "medium",
        taskId: taskRef(raw?.taskId),
        role: normalizeRole(raw?.role),
        summary: sanitizeText(raw?.summary, 120),
        action: sanitizeText(raw?.action, 80),
        reasonCategory: sanitizeText(raw?.reasonCategory, 60),
      };
      item.guidance = NEED_GUIDANCE[item.action] || "请核对任务详情";
      return item;
    });
  }

  function stableKeyRef(value, fallbackTaskId) {
    const raw = sanitizeText(value, 64).toUpperCase().trim();
    if (/^(TASK|T)-[A-Z0-9][A-Z0-9-]{0,55}$/.test(raw)) return raw;
    return taskRef(fallbackTaskId);
  }

  function normalizeScenario(raw, needsPayload = null) {
    const sourceKind = typeof raw?.source === "string" ? raw.source : raw?.source?.kind;
    const native = ["real", "native", "native-bridge"].includes(sourceKind);
    const sourceKey = native ? "real" : (raw?.task?.sourceKey === "synthetic" ? "synthetic" : (/^https?:$/.test(location.protocol) && !query.has("scenario") ? "synthetic" : "offline"));
    const connected = raw?.health?.online === false || raw?.source?.connectedToNativeSessions === false || raw?.online === false
      ? false
      : raw?.health?.online === true || raw?.source?.connectedToNativeSessions === true || raw?.online === true;
    const agents = (Array.isArray(raw?.agents) ? raw.agents : []).map(normalizeAgent);
    const feed = Array.isArray(raw?.controlFeed)
      ? raw.controlFeed.slice(0, 20).map((item) => ({
          from: item?.from === "user" ? "user" : "controller",
          text: sanitizeText(item?.text, 500),
        }))
      : agents.slice(0, 8).map((agent) => ({ from: "controller", text: `${roleName(agent.role)} · ${agent.status} · ${agent.attempt}` }));
    const resolvedTaskId = taskRef(raw?.task?.id || raw?.taskId);
    const stableTaskKey = stableKeyRef(raw?.task?.stableKey, resolvedTaskId);
    return {
      taskId: resolvedTaskId,
      stableTaskKey,
      sourceKey,
      source: native ? "原生" : "合成",
      controlRole: normalizeRole(raw?.pilot?.controlRole || raw?.controlRole || "codex"),
      finalAcceptor: normalizeRole(raw?.pilot?.finalAcceptor || raw?.finalAcceptor || "codex"),
      health: { online: connected === true },
      agents,
      messages: (Array.isArray(raw?.messages) ? raw.messages : []).slice(0, 100).map(normalizeMessage),
      controlFeed: feed,
      needs: normalizeNeeds(needsPayload),
    };
  }

  function syntheticScenario(id) {
    const scenario = window.TEAMUP_SCENARIOS?.[id] || window.TEAMUP_SCENARIOS?.execution;
    return normalizeScenario(scenario, { items: scenario.needs });
  }

  const query = new URLSearchParams(location.search);
  const PREFS_KEY = `${STORAGE_KEY}.prefs`;
  const initialSourceKey = (/^https?:$/.test(location.protocol) && !query.has("scenario")) ? "live" : "offline";
  let storageKey = `${STORAGE_KEY}.${initialSourceKey}.${taskRef(query.get("task") || "T-SYN-TEAMUP-01")}`;
  let state = {
    scenario: "execution", selectedRole: null, drawerOpen: false, tab: "changes",
    mobileTab: "board", controlCollapsed: false, controlWidth: 360,
    queue: [], nextSeq: 1, pollingPaused: false,
  };
  try {
    const prefs = JSON.parse(localStorage.getItem(PREFS_KEY) || "null");
    const saved = JSON.parse(localStorage.getItem(storageKey) || "null");
    const uiSrc = (prefs && typeof prefs === "object") ? prefs : saved;
    if (uiSrc && typeof uiSrc === "object") {
      if (window.TEAMUP_SCENARIOS?.[uiSrc.scenario]) state.scenario = uiSrc.scenario;
      if (ROLES[uiSrc.selectedRole]) state.selectedRole = uiSrc.selectedRole;
      state.drawerOpen = uiSrc.drawerOpen === true;
      state.tab = uiSrc.tab === "messages" ? "messages" : "changes";
      state.mobileTab = uiSrc.mobileTab === "control" ? "control" : "board";
      state.controlCollapsed = uiSrc.controlCollapsed === true;
      state.controlWidth = Math.max(280, Math.min(520, Number(uiSrc.controlWidth) || 360));
      state.pollingPaused = uiSrc.pollingPaused === true;
    }
    if (saved && typeof saved === "object" && Array.isArray(saved.queue)) {
      state.queue = saved.queue.slice(0, 50).map((item) => ({
        id: Math.max(1, Number(item.id) || 1), clientUid: item.clientUid || newClientUid(), target: normalizeRole(item.target),
        text: String(item.text || "").slice(0, 2000),
      })).filter((item) => item.text.trim());
      state.nextSeq = Math.max(1, Number(saved.nextSeq) || (Math.max(0, ...state.queue.map((item) => item.id)) + 1));
    }
  } catch { /* 存储不可用时保留默认状态 */ }
  if (window.TEAMUP_SCENARIOS?.[query.get("scenario")]) state.scenario = query.get("scenario");
  let currentData = syntheticScenario(state.scenario);
  let editingId = null;
  let queueDirty = false;
  const queueNewIds = new Set();
  const queueEditedIds = new Set();
  const queueDeletedIds = new Set();
  let pollTimer = null;
  let pollInFlight = false;
  let pollGeneration = 0;

  function newClientUid() {
    return globalThis.crypto?.randomUUID?.() || `client-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  }

  function loadQueueForCurrentTask() {
    state.queue = [];
    state.nextSeq = 1;
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey) || "null");
      if (!saved || !Array.isArray(saved.queue)) return;
      state.queue = saved.queue.slice(0, 50).map((item) => ({
        id: Math.max(1, Number(item.id) || 1), clientUid: item.clientUid || newClientUid(), target: normalizeRole(item.target),
        text: String(item.text || "").slice(0, 2000),
      })).filter((item) => item.text.trim());
      state.nextSeq = Math.max(1, Number(saved.nextSeq) || (Math.max(0, ...state.queue.map((item) => item.id)) + 1));
    } catch { /* 新任务无本地记录时从空队列开始 */ }
  }

  function syncTaskStorage() {
    const srcKey = currentData.sourceKey || "offline";
    const taskKey = currentData.stableTaskKey || taskRef(query.get("task") || currentData.taskId || "T-SYN-TEAMUP-01");
    const nextKey = `${STORAGE_KEY}.${srcKey}.${taskKey}`;
    if (nextKey === storageKey) return;
    storageKey = nextKey;
    editingId = null;
    queueDirty = false;
    queueNewIds.clear();
    queueEditedIds.clear();
    queueDeletedIds.clear();
    $("#composer-input").value = "";
    loadQueueForCurrentTask();
  }

  function saveState() {
    if (!queueDirty) {
      try {
        const latest = JSON.parse(localStorage.getItem(storageKey) || "null");
        if (latest && Array.isArray(latest.queue)) {
          state.queue = latest.queue;
          state.nextSeq = Math.max(Number(latest.nextSeq) || 1, ...state.queue.map((item) => Number(item.id) + 1 || 1));
        }
      } catch { /* 保留当前队列 */ }
    } else {
      try {
        const latest = JSON.parse(localStorage.getItem(storageKey) || "null");
        const latestQueue = latest && Array.isArray(latest.queue) ? latest.queue : [];
        const merged = new Map(latestQueue.map((item) => [Number(item.id), item]));
        let nextSeq = Math.max(Number(latest?.nextSeq) || 1, state.nextSeq);
        const touched = new Set([...queueNewIds, ...queueEditedIds]);
        state.queue.forEach((item) => {
          if (!touched.has(item.id)) return;
          if (queueNewIds.has(item.id) && merged.has(item.id) && merged.get(item.id).clientUid !== item.clientUid) item.id = nextSeq++;
          merged.set(item.id, item);
        });
        queueDeletedIds.forEach((id) => merged.delete(id));
        state.queue = [...merged.values()].sort((left, right) => left.id - right.id).slice(-50);
        state.nextSeq = Math.max(nextSeq, ...state.queue.map((item) => item.id + 1));
      } catch { /* 存储不可用时保留当前队列 */ }
    }
    try {
      localStorage.setItem(storageKey, JSON.stringify(state));
      localStorage.setItem(PREFS_KEY, JSON.stringify({
        scenario: state.scenario, selectedRole: state.selectedRole, drawerOpen: state.drawerOpen,
        tab: state.tab, mobileTab: state.mobileTab, controlCollapsed: state.controlCollapsed,
        controlWidth: state.controlWidth, pollingPaused: state.pollingPaused,
      }));
    } catch { /* 无持久化权限时不阻断 */ }
    queueDirty = false;
    queueNewIds.clear();
    queueEditedIds.clear();
    queueDeletedIds.clear();
  }

  window.addEventListener("storage", (event) => {
    if (event.key !== storageKey || queueDirty) return;
    try {
      const latest = JSON.parse(event.newValue || "null");
      if (!latest || !Array.isArray(latest.queue)) return;
      state.queue = latest.queue;
      state.nextSeq = Math.max(Number(latest.nextSeq) || 1, ...state.queue.map((item) => Number(item.id) + 1 || 1));
      renderControl();
    } catch { /* 其他标签写入非法时保留当前队列 */ }
  });

  function applyLayoutState() {
    const workspace = $("#workspace");
    workspace.style.setProperty("--control-width", `${state.controlWidth}px`);
    workspace.classList.toggle("is-control-collapsed", state.controlCollapsed);
    workspace.dataset.mobileTab = state.mobileTab;
    $("#split-handle").setAttribute("aria-valuenow", String(state.controlWidth));
    document.querySelectorAll("[data-mobile-tab]").forEach((button) => {
      if (button === workspace) return;
      button.setAttribute("aria-selected", String(button.dataset.mobileTab === state.mobileTab));
    });
    const mobile = matchMedia("(max-width: 800px)").matches;
    const toggle = $("#control-toggle");
    toggle.setAttribute("aria-label", mobile ? "切换主控与看板" : state.controlCollapsed ? "展开主控栏" : "折叠主控栏");
    toggle.replaceChildren(icon(state.controlCollapsed ? "panel-left-open" : "panel-left-close"));
  }

  function renderHeader() {
    $("#control-role").textContent = `主控: ${roleName(currentData.controlRole)}`;
    $("#final-acceptor").textContent = `终验: ${roleName(currentData.finalAcceptor)}`;
    $("#source-badge").textContent = currentData.source;
    const health = $("#health-badge");
    health.classList.toggle("is-offline", !currentData.health.online);
    health.setAttribute("aria-label", currentData.health.online ? "在线" : "离线");
    health.replaceChildren(icon(currentData.health.online ? "wifi" : "wifi-off"), element("span", "", currentData.health.online ? "在线" : "离线"));
    const count = currentData.needs.length;
    $("#needs-top").hidden = count === 0;
    $("#needs-top-count").textContent = String(count);
    $("#needs-top").setAttribute("aria-label", `Needs you，${count} 项，定位到待办区`);
  }

  function renderNeeds() {
    const section = $("#needs-section");
    const items = currentData.needs;
    section.hidden = items.length === 0;
    $("#needs-count").textContent = String(items.length);
    const list = $("#needs-list");
    list.replaceChildren();
    items.forEach((item) => {
      const row = element("div", "need-item");
      row.dataset.kind = item.kind;
      row.dataset.reasonCategory = item.reasonCategory;
      row.append(
        element("span", `severity-dot severity-${item.severity}`),
        element("span", "need-role", roleName(item.role)),
        element("span", "need-summary", item.summary),
        element("span", "need-action", `${item.taskId} · ${item.guidance}`),
      );
      list.append(row);
    });
  }

  function artifactLine(agent) {
    const proof = VERIFICATION[agent.verification] || VERIFICATION.unknown;
    const line = element("span", `artifact-line verification-${agent.verification}`);
    line.append(icon(proof.icon), element("span", "", `${agent.artifactCount} 项 · ${proof.label}`));
    return line;
  }

  function agentCard(agent) {
    const card = element("button", `agent-card${state.selectedRole === agent.role && state.drawerOpen ? " is-selected" : ""}`);
    card.type = "button";
    card.dataset.role = agent.role;
    card.setAttribute("aria-expanded", String(state.selectedRole === agent.role && state.drawerOpen));
    card.setAttribute("aria-controls", "drawer");
    const top = element("span", "card-top");
    const role = element("span", "role-line");
    role.append(element("span", `online-dot${currentData.health.online && agent.online ? " is-online" : ""}`), element("span", "", roleName(agent.role)));
    top.append(role, element("span", "attempt", agent.attempt));
    const bottom = element("span", "card-bottom");
    bottom.append(element("span", `status-badge status-${agent.column}`, agent.status), artifactLine(agent));
    card.append(top, bottom);
    card.addEventListener("click", () => {
      state.selectedRole = agent.role;
      state.drawerOpen = true;
      saveState();
      renderAll();
      $("#drawer-close").focus({ preventScroll: true });
    });
    return card;
  }

  function renderBoard() {
    const board = $("#board");
    board.replaceChildren();
    COLUMNS.forEach((column) => {
      const agents = currentData.agents.filter((agent) => agent.column === column.id);
      const section = element("section", `status-column column-${column.id}`);
      const heading = element("div", "column-heading");
      heading.append(element("h2", "", column.title), element("span", "column-count", agents.length));
      const list = element("div", "card-list");
      if (!agents.length) list.append(element("p", "empty-column", "—"));
      agents.forEach((agent) => list.append(agentCard(agent)));
      section.append(heading, list);
      board.append(section);
    });
  }

  function renderChanges(agent) {
    const list = element("div", "detail-list");
    if (agent.deliveryNote) {
      const note = element("article", "detail-item detail-summary");
      const proof = VERIFICATION[agent.verification] || VERIFICATION.unknown;
      const top = element("div", "detail-row");
      top.append(element("span", "public-ref", agent.status), element("span", `detail-meta verification-${agent.verification}`, proof.label));
      note.append(top, element("div", "detail-meta", agent.deliveryNote));
      list.append(note);
    }
    if (!agent.changes.length) {
      if (!agent.deliveryNote) return element("p", "empty-detail", "暂无工件");
      return list;
    }
    agent.changes.forEach((change) => {
      const item = element("article", "detail-item");
      const top = element("div", "detail-row");
      top.append(element("span", "public-ref", change.ref));
      const proof = VERIFICATION[change.verification] || VERIFICATION.unknown;
      const status = element("span", `detail-meta verification-${change.verification}`);
      status.append(icon(proof.icon), element("span", "", proof.label));
      const evidence = element("div", "detail-row");
      evidence.append(element("span", "detail-meta", change.evidenceRef), element("span", "detail-meta", change.sessionRef));
      item.append(top, status, evidence);
      list.append(item);
    });
    return list;
  }

  function renderMessages(agent) {
    const messages = currentData.messages.filter((message) => message.from === agent.role || message.to === agent.role);
    if (!messages.length) return element("p", "empty-detail", "暂无消息");
    const list = element("div", "detail-list");
    messages.forEach((message) => {
      const item = element("article", "detail-item");
      const top = element("div", "detail-row");
      top.append(element("span", "public-ref", message.id), element("span", "detail-meta", message.state));
      const meta = element("div", "detail-row");
      meta.append(element("span", "detail-meta", `${roleName(message.from)} → ${roleName(message.to)}`), element("span", "detail-meta", message.time));
      item.append(top, meta);
      list.append(item);
    });
    return list;
  }

  function renderDrawer() {
    const drawer = $("#drawer");
    const agent = currentData.agents.find((item) => item.role === state.selectedRole);
    drawer.hidden = !(state.drawerOpen && agent);
    if (drawer.hidden) return;
    $("#drawer-title").textContent = roleName(agent.role);
    $("#tab-changes").setAttribute("aria-selected", String(state.tab === "changes"));
    $("#tab-messages").setAttribute("aria-selected", String(state.tab === "messages"));
    $("#drawer-content").replaceChildren(state.tab === "messages" ? renderMessages(agent) : renderChanges(agent));
  }

  function setSubmitLabel() {
    const button = $("#queue-submit");
    button.replaceChildren(icon("send"), document.createTextNode(editingId === null ? "加入队列" : "保存编辑"));
  }

  function renderControl() {
    $("#control-title").textContent = `主控 · ${roleName(currentData.controlRole)}`;
    $("#composer-target").textContent = `发送至唯一主控: ${roleName(currentData.controlRole)}`;
    const feed = $("#control-feed");
    feed.replaceChildren();
    currentData.controlFeed.forEach((item) => {
      const row = element("article", `feed-item feed-${item.from}`);
      row.append(element("small", "", item.from === "user" ? "用户" : roleName(currentData.controlRole)), document.createTextNode(item.text));
      feed.append(row);
    });
    const list = $("#queue-list");
    list.replaceChildren();
    $("#queue-count").textContent = String(state.queue.length);
    if (!state.queue.length) list.append(element("p", "empty-queue", "—"));
    state.queue.forEach((item) => {
      const card = element("article", "queue-item");
      card.dataset.queueId = String(item.id);
      card.append(element("div", "queue-text", sanitizeText(item.text, 2000)));
      const meta = element("div", "queue-meta");
      meta.append(element("span", "", `#${item.id}`));
      const actions = element("div", "queue-actions");
      const edit = element("button", "text-button", "编辑");
      edit.type = "button";
      edit.addEventListener("click", () => {
        editingId = item.id;
        $("#composer-input").value = item.text;
        setSubmitLabel();
        $("#composer-input").focus();
      });
      const withdraw = element("button", "text-button", "撤回");
      withdraw.type = "button";
      withdraw.addEventListener("click", () => {
        state.queue = state.queue.filter((candidate) => candidate.id !== item.id);
        queueDeletedIds.add(item.id);
        if (editingId === item.id) {
          editingId = null;
          $("#composer-input").value = "";
          setSubmitLabel();
        }
        queueDirty = true;
        saveState();
        renderControl();
      });
      const copy = element("button", "text-button", "复制");
      copy.type = "button";
      copy.addEventListener("click", async () => {
        const prompt = `发送至唯一主控: ${roleName(item.target)}\n\n${item.text}\n\n计划与终验须使用显式命令。`;
        try {
          if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(prompt);
          else {
            const helper = element("textarea");
            helper.value = prompt;
            document.body.append(helper);
            helper.select();
            const copied = document.execCommand("copy");
            helper.remove();
            if (!copied) throw new Error("copy_failed");
          }
          copy.textContent = "已复制";
        } catch { copy.textContent = "复制失败"; }
      });
      actions.append(edit, withdraw, copy);
      meta.append(actions);
      card.append(meta);
      list.append(card);
    });
    setSubmitLabel();
  }

  function renderAll() {
    syncTaskStorage();
    const focusedRole = document.activeElement?.dataset?.role;
    applyLayoutState();
    renderHeader();
    renderNeeds();
    renderBoard();
    renderDrawer();
    renderControl();
    if (focusedRole) document.querySelector(`.agent-card[data-role="${focusedRole}"]`)?.focus({ preventScroll: true });
  }

  $("#composer").addEventListener("submit", (event) => {
    event.preventDefault();
    const input = $("#composer-input");
    const text = String(input.value || "").trim().slice(0, 2000);
    if (!text) return;
    if (editingId !== null) {
      const item = state.queue.find((candidate) => candidate.id === editingId);
      if (item) {
        item.text = text;
        item.target = currentData.controlRole;
        queueEditedIds.add(item.id);
      }
    } else {
      const id = state.nextSeq++;
      queueNewIds.add(id);
      state.queue.push({ id, clientUid: newClientUid(), target: currentData.controlRole, text });
      if (state.queue.length > 50) state.queue.shift();
    }
    editingId = null;
    input.value = "";
    queueDirty = true;
    saveState();
    renderControl();
  });
  $("#composer-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      $("#composer").requestSubmit();
    }
  });

  function toggleControl() {
    if (matchMedia("(max-width: 800px)").matches) {
      state.mobileTab = state.mobileTab === "board" ? "control" : "board";
    } else {
      state.controlCollapsed = !state.controlCollapsed;
    }
    saveState();
    applyLayoutState();
  }
  $("#control-toggle").addEventListener("click", toggleControl);
  document.addEventListener("keydown", (event) => {
    if (event.altKey && event.key.toLowerCase() === "b") {
      event.preventDefault();
      toggleControl();
    }
  });
  document.querySelectorAll("#mobile-tabs [data-mobile-tab]").forEach((button) => {
    button.addEventListener("click", () => {
      state.mobileTab = button.dataset.mobileTab;
      saveState();
      applyLayoutState();
    });
  });

  const split = $("#split-handle");
  let drag = null;
  split.addEventListener("pointerdown", (event) => {
    if (matchMedia("(max-width: 800px)").matches) return;
    drag = { pointerId: event.pointerId, startX: event.clientX, startWidth: state.controlWidth };
    split.setPointerCapture(event.pointerId);
    event.preventDefault();
  });
  split.addEventListener("pointermove", (event) => {
    if (!drag || drag.pointerId !== event.pointerId) return;
    state.controlWidth = Math.max(280, Math.min(520, drag.startWidth + event.clientX - drag.startX));
    applyLayoutState();
  });
  function finishDrag() {
    if (!drag) return;
    drag = null;
    saveState();
  }
  split.addEventListener("pointerup", finishDrag);
  split.addEventListener("pointercancel", finishDrag);
  split.addEventListener("keydown", (event) => {
    let width = state.controlWidth;
    if (event.key === "ArrowLeft") width -= 16;
    else if (event.key === "ArrowRight") width += 16;
    else if (event.key === "Home") width = 280;
    else if (event.key === "End") width = 520;
    else return;
    event.preventDefault();
    state.controlWidth = Math.max(280, Math.min(520, width));
    saveState();
    applyLayoutState();
  });

  $("#needs-top").addEventListener("click", () => {
    const section = $("#needs-section");
    if (section.hidden) return;
    if (matchMedia("(max-width: 800px)").matches) {
      state.mobileTab = "board";
      saveState();
      applyLayoutState();
    }
    section.scrollIntoView({ block: "start", behavior: "smooth" });
    section.focus({ preventScroll: true });
  });
  $("#drawer-close").addEventListener("click", () => {
    state.drawerOpen = false;
    saveState();
    renderAll();
    document.querySelector(`.agent-card[data-role="${state.selectedRole}"]`)?.focus({ preventScroll: true });
  });
  $("#tab-changes").addEventListener("click", () => { state.tab = "changes"; saveState(); renderDrawer(); });
  $("#tab-messages").addEventListener("click", () => { state.tab = "messages"; saveState(); renderDrawer(); });
  $("#scenario-select").addEventListener("change", (event) => {
    state.scenario = event.target.value;
    state.selectedRole = null;
    state.drawerOpen = false;
    currentData = syntheticScenario(state.scenario);
    saveState();
    renderAll();
  });

  async function getJson(path) {
    const token = typeof window.__TEAMUP_BOARD_TOKEN__ === "string" ? window.__TEAMUP_BOARD_TOKEN__.trim() : "";
    const headers = { Accept: "application/json" };
    if (token) headers["X-Board-Token"] = token;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 2500);
    try {
      const response = await fetch(path, { method: "GET", headers, credentials: "same-origin", signal: controller.signal });
      if (!response.ok) {
        const error = new Error(`http_${response.status}`);
        error.status = response.status;
        throw error;
      }
      return await response.json();
    } finally {
      clearTimeout(timer);
    }
  }

  function unwrapSnapshot(raw) {
    const outerSource = raw?.source;
    const inner = raw?.snapshot && typeof raw.snapshot === "object" ? raw.snapshot : raw;
    if (outerSource !== undefined && inner.source === undefined) return { ...inner, source: outerSource };
    return inner;
  }

  function validSnapshot(raw) {
    if (!raw || typeof raw !== "object" || raw.ok === false) return false;
    const inner = unwrapSnapshot(raw);
    return Boolean(inner && typeof inner === "object" && Array.isArray(inner.agents));
  }

  function validNeeds(raw) {
    return Boolean(raw && typeof raw === "object" && raw.ok !== false && Array.isArray(raw.items));
  }

  function needsMatchesSnapshot(needs, snapshot) {
    const raw = unwrapSnapshot(snapshot);
    const taskId = taskRef(raw?.task?.id || raw?.taskId);
    return taskId !== "T-XXXX" && needs.items.every((item) => taskRef(item?.taskId) === taskId);
  }

  async function refreshLive() {
    if (pollInFlight || state.pollingPaused || !/^https?:$/.test(location.protocol) || query.has("scenario")) return;
    const generation = pollGeneration;
    pollInFlight = true;
    const task = query.get("task");
    const suffix = task ? `?task=${encodeURIComponent(task)}` : "";
    try {
      const [snapshotResult, needsResult] = await Promise.allSettled([
        getJson(`/api/board/snapshot${suffix}`),
        getJson(`/api/needs-you${suffix}`),
      ]);
      if (generation !== pollGeneration || state.pollingPaused) return;
      const snapshotOk = snapshotResult.status === "fulfilled" && validSnapshot(snapshotResult.value);
      const needsNotFound = needsResult.status === "rejected" && needsResult.reason?.status === 404;
      const needsOk = ((needsResult.status === "fulfilled" && validNeeds(needsResult.value)) || needsNotFound)
        && (needsNotFound || needsMatchesSnapshot(needsResult.value, snapshotResult.value));
      if (snapshotOk && needsOk) {
        const snapshot = unwrapSnapshot(snapshotResult.value);
        currentData = normalizeScenario(snapshot, needsNotFound ? { items: [] } : needsResult.value);
      } else {
        currentData = { ...currentData, health: { online: false } };
      }
      renderAll();
    } finally {
      pollInFlight = false;
    }
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    if (state.pollingPaused || !/^https?:$/.test(location.protocol) || query.has("scenario")) return;
    pollTimer = setTimeout(async () => {
      await refreshLive();
      schedulePoll();
    }, document.hidden ? POLL_HIDDEN_MS : POLL_ACTIVE_MS);
  }

  function updatePollButton() {
    const button = $("#poll-toggle");
    button.setAttribute("aria-label", state.pollingPaused ? "恢复轮询" : "暂停轮询");
    button.replaceChildren(icon(state.pollingPaused ? "play" : "pause"));
  }
  $("#poll-toggle").addEventListener("click", async () => {
    pollGeneration += 1;
    state.pollingPaused = !state.pollingPaused;
    saveState();
    updatePollButton();
    if (!state.pollingPaused) await refreshLive();
    schedulePoll();
  });
  document.addEventListener("visibilitychange", async () => {
    if (!document.hidden && !state.pollingPaused) await refreshLive();
    schedulePoll();
  });

  if (/^https?:$/.test(location.protocol) && !query.has("scenario")) {
    $("#scenario-select").hidden = true;
    currentData = normalizeScenario({ taskId: query.get("task") || "T-LIVE-LOADING", source: "real", health: { online: false }, agents: [], messages: [], controlFeed: [] }, { items: [] });
  }
  renderAll();
  $("#scenario-select").value = state.scenario;
  if (/^https?:$/.test(location.protocol) && !query.has("scenario")) {
    $("#poll-toggle").hidden = false;
    updatePollButton();
    refreshLive().finally(schedulePoll);
  }
})();
