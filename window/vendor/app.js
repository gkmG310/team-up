(() => {
  "use strict";

  const STATUS = {
    "pending-receipt": { label: "待接收", icon: "circle-dot", description: "派工已登记，主会话尚未确认接收。" },
    "executing": { label: "执行中", icon: "play", description: "主会话或原生子 Agent 正在推进。" },
    "waiting-context": { label: "等待上下文", icon: "clock", description: "等待回复、证据或重新验收。" },
    "pending-approval": { label: "待审批", icon: "shield-alert", description: "需要用户回原应用审批，看板不代批。" },
    "returned": { label: "已交回", icon: "send", description: "Agent 已交回；不等于 Codex 已验收。" },
    "codex-accepted": { label: "已验收", icon: "badge-check", description: "当前尝试的最新有效交回与 Codex 验收证据完全匹配。" },
    "blocked": { label: "阻塞", icon: "octagon-pause", description: "无法安全推进；停写未知与确认停写分别表达。" },
    "needs-verification": { label: "待核", icon: "scan-search", description: "字段缺失、哈希异常或证据冲突，不能验收或合并。" }
  };
  const AGENT_NAMES = { codex: "Codex", dsh: "DSH", kimi: "Kimi Code", all: "三端" };
  const timeFormatter = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  const dateTimeFormatter = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "long", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  const SHA256 = /^[0-9a-f]{64}$/i;
  const validHash = (value) => typeof value === "string" && SHA256.test(value);
  const normalizeId = (value) => typeof value === "string" ? value.normalize("NFKC").trim() : "";
  const validId = (value) => Boolean(normalizeId(value));

  function uniqueAgent(data, id) {
    const key = normalizeId(id);
    if (!key || !Array.isArray(data.agents)) return null;
    const matches = data.agents.filter((agent) => agent && normalizeId(agent.id) === key);
    return matches.length === 1 ? matches[0] : null;
  }

  function canonicalJson(value) {
    if (value === null || typeof value !== "object") return JSON.stringify(value);
    if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
    return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(",")}}`;
  }

  function inspectAcceptances(values) {
    if (!Array.isArray(values)) return { entries: [], issue: true };
    const groups = new Map();
    for (const value of values) {
      const id = normalizeId(value && value.id);
      if (!id) return { entries: [], issue: true };
      if (!groups.has(id)) groups.set(id, []);
      groups.get(id).push(value);
    }
    const entries = [];
    for (const group of groups.values()) {
      if (group.length > 1 && (!validId(group[0].sourceRef) || group[0].sourceVerified !== true || group.some((value) => value.sourceVerified !== true || normalizeId(value.sourceRef) !== normalizeId(group[0].sourceRef) || canonicalJson(value) !== canonicalJson(group[0])))) return { entries: [], issue: true };
      entries.push(group[0]);
    }
    return { entries, issue: false };
  }

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function icon(name, extraClass = "") {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", `icon ${extraClass}`.trim());
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `#icon-${name}`);
    svg.append(use);
    return svg;
  }

  function parseTime(value) {
    if (typeof value !== "string") return null;
    const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,3})?(Z|[+-](\d{2}):(\d{2}))$/.exec(value);
    if (!match) return null;
    const [, year, month, day, hour, minute, second, zone, zoneHour, zoneMinute] = match;
    const days = new Date(Date.UTC(Number(year), Number(month), 0)).getUTCDate();
    if (+month < 1 || +month > 12 || +day < 1 || +day > days || +hour > 23 || +minute > 59 || +second > 59 ||
        (zone !== "Z" && (+zoneHour > 14 || +zoneMinute > 59 || (+zoneHour === 14 && +zoneMinute !== 0)))) return null;
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? null : date;
  }

  function formatTime(value) {
    const date = parseTime(value);
    return date ? timeFormatter.format(date) : "未记录";
  }

  function formatDateTime(value) {
    const date = parseTime(value);
    return date ? dateTimeFormatter.format(date) : "时间未记录";
  }

  function agentName(id) {
    return AGENT_NAMES[id] || "未知端";
  }

  function statusBadge(status, labelOverride) {
    const known = Boolean(STATUS[status]);
    const definition = known ? STATUS[status] : { label: "待核 · 状态未知", icon: "alert-triangle" };
    const badge = element("span", `status-badge status-${known ? status : "needs-verification"}`);
    badge.append(icon(definition.icon), element("span", "", labelOverride || definition.label));
    return badge;
  }

  function transportBadge() {
    const badge = element("span", "status-badge status-delivered");
    badge.append(icon("check"), element("span", "", "已送达"));
    return badge;
  }

  function evaluateHash(hash) {
    if (!hash) return "missing";
    if (hash.registeredStatus !== undefined) {
      if (hash.registeredStatus === "missing") return "missing";
      if (hash.comparisonStatus === "mismatch") return "mismatch";
      if (hash.registeredStatus === "verified" && hash.currentStatus === "verified" && hash.comparisonStatus === "match") return "verified";
      return "unknown";
    }
    if (hash.registeredSha256 == null || hash.actualSha256 == null || hash.registeredSha256 === "" || hash.actualSha256 === "") return "missing";
    if (!validHash(hash.registeredSha256) || !validHash(hash.actualSha256)) return "unknown";
    return hash.registeredSha256.toLowerCase() === hash.actualSha256.toLowerCase() ? "verified" : "mismatch";
  }

  function fileVerificationValid(item) {
    const v = item && item.verification;
    return Boolean(v && v.registeredStatus === "verified" && v.currentStatus === "verified"
      && v.comparisonStatus === "match");
  }

  function hashLabel(state) {
    return { verified: "哈希已核", missing: "哈希缺失 · 待核", unknown: "哈希无法核对 · 待核", mismatch: "哈希不匹配 · 待核" }[state] || "哈希待核";
  }

  function artifactEvidenceValid(delivery) {
    const artifacts = delivery.artifacts;
    const evidence = delivery.evidence;
    if (!Array.isArray(artifacts) || artifacts.length === 0) {
      return Array.isArray(evidence) && evidence.length > 0 && evidence.every(fileVerificationValid);
    }
    const ids = artifacts.map((artifact) => normalizeId(artifact && artifact.id));
    return ids.every(Boolean) && new Set(ids).size === ids.length
      && artifacts.every((artifact) => artifact && (fileVerificationValid(artifact)
        || (!artifact.verification && validHash(artifact.sha256))));
  }

  function acceptanceArtifactMatch(acceptance, delivery) {
    if (!artifactEvidenceValid(delivery)) return false;
    const artifacts = Array.isArray(delivery.artifacts) ? delivery.artifacts : [];
    if (acceptance.artifactVerifications && typeof acceptance.artifactVerifications === "object") {
      const recorded = acceptance.artifactVerifications;
      if (Object.keys(recorded).length !== artifacts.length) return false;
      return artifacts.every((artifact) => {
        const item = recorded[artifact.id];
        return item && item.registeredStatus === "verified" && item.currentStatus === "verified"
          && item.comparisonStatus === "match";
      });
    }
    if (!acceptance.artifactHashes || typeof acceptance.artifactHashes !== "object" || Array.isArray(acceptance.artifactHashes)) return false;
    const recorded = acceptance.artifactHashes;
    if (Object.keys(recorded).length !== artifacts.length) return false;
    return artifacts.every((artifact) => validHash(recorded[artifact.id]) && validHash(artifact.sha256) && recorded[artifact.id].toLowerCase() === artifact.sha256.toLowerCase());
  }

  function acceptanceValid(acceptance, delivery, attemptId, snapshotAt) {
    const acceptedAt = parseTime(acceptance && acceptance.acceptedAt);
    const deliveredAt = parseTime(delivery && delivery.time);
    const snapshot = parseTime(snapshotAt);
    return Boolean(
      validId(attemptId) && acceptance && validId(acceptance.id) && delivery && validId(delivery.id) &&
      validId(acceptance.receiptId) && normalizeId(acceptance.receiptId) === normalizeId(delivery.id) &&
      acceptance.attemptId === attemptId && delivery.attemptId === attemptId && acceptedAt && deliveredAt && snapshot &&
      deliveredAt <= snapshot && acceptedAt >= deliveredAt && acceptedAt <= snapshot && acceptanceArtifactMatch(acceptance, delivery)
    );
  }

  function evaluateBranch(agent, snapshotAt, participantValid = true) {
    const attemptId = agent.assignment && agent.assignment.currentAttemptId;
    const receipts = Array.isArray(agent.receipts) ? agent.receipts : [];
    const invalidReceiptList = !Array.isArray(agent.receipts) || receipts.some((receipt) => !receipt || typeof receipt !== "object");
    const allReturned = receipts.filter((receipt) => receipt && receipt.kind === "returned");
    const receiptIds = allReturned.map((receipt) => normalizeId(receipt.id)).filter(Boolean);
    const identityIssue = !participantValid || invalidReceiptList || Boolean(!validId(attemptId) && allReturned.length) || allReturned.some((receipt) => !validId(receipt.id) || !validId(receipt.attemptId)) || new Set(receiptIds).size !== receiptIds.length;
    const currentReturned = validId(attemptId) ? allReturned.filter((receipt) => validId(receipt.id) && normalizeId(receipt.attemptId) === normalizeId(attemptId)) : [];
    const snapshot = parseTime(snapshotAt);
    const invalidDeliveryTime = currentReturned.some((receipt) => !parseTime(receipt.time) || !snapshot || parseTime(receipt.time) > snapshot);
    const hasSequence = currentReturned.some((receipt) => receipt.sequence !== undefined);
    const sequences = currentReturned.map((receipt) => receipt.sequence);
    const sequenceIssue = hasSequence && (currentReturned.some((receipt) => !Number.isInteger(receipt.sequence)) || new Set(sequences).size !== sequences.length);
    const validDeliveries = currentReturned.filter((receipt) => parseTime(receipt.time) && (!snapshot || parseTime(receipt.time) <= snapshot));
    validDeliveries.sort((a, b) => hasSequence ? b.sequence - a.sequence : parseTime(b.time) - parseTime(a.time));
    const latest = validDeliveries[0] || null;
    const ambiguousLatest = !hasSequence && validDeliveries.length > 1 && parseTime(validDeliveries[0].time).getTime() === parseTime(validDeliveries[1].time).getTime();
    const inspected = inspectAcceptances(agent.acceptances);
    const acceptances = inspected.entries;
    const receiptHashState = latest ? evaluateHash(latest.receiptHash) : "missing";
    const artifacts = latest && Array.isArray(latest.artifacts) ? latest.artifacts : [];
    const artifactEvidenceIssue = Boolean(latest && !artifactEvidenceValid(latest));
    const malformedAcceptance = inspected.issue || acceptances.some((acceptance) => !acceptance || !validId(acceptance.id) || !validId(acceptance.receiptId) || !validId(acceptance.attemptId) || !parseTime(acceptance.acceptedAt) || !snapshot || parseTime(acceptance.acceptedAt) > snapshot);
    const validAcceptance = latest ? acceptances.filter((acceptance) => acceptanceValid(acceptance, latest, attemptId, snapshotAt)).sort((a, b) => parseTime(b.acceptedAt) - parseTime(a.acceptedAt))[0] || null : null;
    const currentCandidates = latest ? acceptances.filter((acceptance) => acceptance && normalizeId(acceptance.receiptId) === normalizeId(latest.id)) : [];
    const currentAcceptanceIssue = currentCandidates.some((acceptance) => acceptance.attemptId !== attemptId || !parseTime(acceptance.acceptedAt) || parseTime(acceptance.acceptedAt) < parseTime(latest.time) || parseTime(acceptance.acceptedAt) > snapshot || !acceptanceArtifactMatch(acceptance, latest));
    const evidenceIssue = identityIssue || invalidDeliveryTime || sequenceIssue || ambiguousLatest || malformedAcceptance || currentAcceptanceIssue;
    let acceptanceState = "none";
    if (latest) {
      if (validAcceptance && !evidenceIssue && receiptHashState === "verified" && !artifactEvidenceIssue) acceptanceState = "accepted";
      else if (evidenceIssue || receiptHashState !== "verified" || artifactEvidenceIssue) acceptanceState = "verification";
      else if (acceptances.length) acceptanceState = "reaccept";
      else acceptanceState = "pending";
    } else if (identityIssue || invalidDeliveryTime || sequenceIssue || (currentReturned.length && !snapshot) || acceptances.length || inspected.issue) acceptanceState = "verification";
    const activityStates = ["pending-receipt", "executing", "waiting-context", "pending-approval", "blocked", "needs-verification"];
    const activity = agent.activity && activityStates.includes(agent.activity.state) ? agent.activity.state : "needs-verification";
    const status = activity === "blocked" ? "blocked" : activity === "needs-verification" || acceptanceState === "verification" ? "needs-verification" : latest ? acceptanceState === "accepted" ? "codex-accepted" : "returned" : activity;
    const acceptanceLabel = { accepted: "已验收", pending: "待验收", reaccept: "待重新验收", verification: "待核", none: "未验收" }[acceptanceState];
    let reason = acceptanceState === "verification" && !latest ? "当前尝试、回执 ID 或尝试绑定缺失，无法确认交回" : "当前尝试尚无有效交回";
    if (latest && acceptanceState === "accepted") reason = `${validAcceptance.id} 对应当前尝试、最新交回与全部工件哈希`;
    if (latest && acceptanceState === "pending") reason = "尚无对应当前最新交回的 Codex 验收";
    if (latest && acceptanceState === "reaccept") reason = "原验收属于旧尝试或旧交回；最新交回必须重新验收";
    if (latest && acceptanceState === "verification") {
      if (identityIssue) reason = "回执 ID、尝试绑定或唯一性无效";
      else if (receiptHashState === "mismatch") reason = "回执登记哈希与实算哈希不同";
      else if (receiptHashState === "missing") reason = "回执哈希缺失，无法核对";
      else if (receiptHashState === "unknown") reason = "回执哈希格式无效，无法核对";
      else if (artifactEvidenceIssue) reason = "工件集合、工件 ID 或工件哈希无效";
      else if (currentAcceptanceIssue) reason = "验收尝试、时间或工件哈希与当前交回冲突";
      else if (malformedAcceptance) reason = "验收字段缺失、时间无效或晚于快照";
      else if (invalidDeliveryTime) reason = "交回时间无效或晚于快照，无法确认最新有效记录";
      else if (sequenceIssue) reason = "交回顺序号缺失、重复或无效";
      else if (ambiguousLatest) reason = "交回时间并列且缺少顺序号，无法确认最新记录";
      else reason = "验收或工件证据字段不完整";
    }
    const artifactState = acceptanceState === "accepted" ? "已验收" : acceptanceState === "verification" ? "待核" : acceptanceState === "reaccept" ? "待重新验收" : latest ? "已交回" : "未交回";
    const deliveryState = identityIssue || invalidDeliveryTime || sequenceIssue || ambiguousLatest ? "needs-verification" : latest ? "returned" : acceptanceState === "verification" ? "needs-verification" : "none";
    if (!participantValid) return { attemptId, latest, returned: false, deliveryState: "needs-verification", validAcceptance: null, acceptanceState: "verification", acceptanceLabel: "身份待核", status: "needs-verification", reason: "参与者 ID 缺失或规范化后重复，身份待核", receiptHashState, artifacts, artifactState: "身份待核" };
    return { attemptId, latest, returned: Boolean(latest), deliveryState, validAcceptance: acceptanceState === "accepted" ? validAcceptance : null, acceptanceState, acceptanceLabel, status, reason, receiptHashState, artifacts, artifactState };
  }

  function acceptanceBadge(branch) {
    if (branch.acceptanceState === "accepted") return statusBadge("codex-accepted");
    if (branch.acceptanceState === "verification") return statusBadge("needs-verification", branch.acceptanceLabel === "身份待核" ? "身份待核" : undefined);
    if (branch.acceptanceState === "reaccept") return statusBadge("waiting-context", "待重新验收");
    if (branch.acceptanceState === "pending") return statusBadge("waiting-context", "待验收");
    return element("strong", "", "未验收");
  }

  function stageLine(stage = {}) {
    const wrapper = element("div", "stage-line");
    const hasTotal = Number.isInteger(stage.total) && stage.total > 0 && stage.total <= 20 && Number.isInteger(stage.current) && stage.current > 0 && stage.current <= stage.total;
    const label = stage.label || "阶段未记录";
    if (hasTotal) {
      const steps = element("ol", "stage-steps");
      steps.setAttribute("aria-hidden", "true");
      for (let index = 1; index <= stage.total; index += 1) steps.append(element("li", `stage-step${index < stage.current ? " is-done" : index === stage.current ? " is-current" : ""}`));
      wrapper.append(steps);
    }
    wrapper.append(element("span", "stage-label", hasTotal ? `阶段 ${stage.current}/${stage.total} · ${label}` : label));
    return wrapper;
  }

  function disclosure(summaryText, contentNodes, className = "", iconName = "receipt-text") {
    const details = element("details", `detail-disclosure ${className}`.trim());
    const summary = element("summary");
    summary.append(icon(iconName), element("span", "", summaryText), icon("chevron-down", "chevron"));
    const content = element("div", "detail-content");
    contentNodes.forEach((node) => content.append(node));
    details.append(summary, content);
    return details;
  }

  function sectionHeading(title, iconName, note, count) {
    const heading = element("div", "section-heading");
    const main = element("div", "section-heading-main");
    main.append(icon(iconName), element("h2", "", title));
    if (count !== undefined) main.append(element("span", "count-badge", count));
    heading.append(main);
    if (note) heading.append(element("span", "section-note", note));
    return heading;
  }

  function evidenceList(items) {
    const list = element("ul", "evidence-list");
    (items || []).forEach((item) => list.append(element("li", "", item)));
    return list;
  }

  function latestReceiptTime(agent) {
    const times = (agent.receipts || []).filter((receipt) => receipt && parseTime(receipt.time)).sort((a, b) => parseTime(b.time) - parseTime(a.time));
    return times.length ? times[0].time : null;
  }

  function renderSnapshot(data) {
    const bar = document.getElementById("snapshot-bar");
    const left = element("span");
    left.append(icon("circle-dot"), element("span", "", `合成快照 ${data.source && data.source.snapshotId ? data.source.snapshotId : "未编号"} · ${formatDateTime(data.snapshotAt)}`));
    bar.append(left, element("span", "", `契约 ${data.contractVersion || "未知"} · ${data.contractStatus === "frozen-for-codex-review" ? "冻结待复审" : "未冻结"}`));
  }

  function renderCurrentTask(data) {
    const root = document.getElementById("current-task");
    const section = element("section", "card current-card");
    section.setAttribute("aria-labelledby", "current-task-title");
    const top = element("div", "current-topline");
    top.append(element("span", "", "当前任务"), element("span", "task-id", data.task.id), element("span", "round-badge", `第 ${data.task.round} 轮`));
    const title = element("h1", "", data.task.title);
    title.id = "current-task-title";
    const goal = element("p", "current-goal", data.task.goal);
    const meta = element("div", "current-meta");
    const origin = element("span");
    origin.append(icon("send"), element("span", "", `${agentName(data.task.originator)} 发起 · 仅 Codex 派工、调整范围与最终合并`));
    const stage = element("div");
    stage.append(stageLine(data.task.stage));
    const history = data.task.historyVerification;
    if (history && history.current === "needs_verification" && Array.isArray(history.gaps)) {
      const reasons = history.gaps.filter((item) => typeof item === "string" && item.length > 0);
      if (reasons.length) stage.append(element("p", "history-verification", reasons.join(" · ")));
    }
    const updated = element("span");
    updated.append(icon("clock"), element("span", "", `更新 ${formatTime(data.task.updatedAt)}`));
    const nativeContext = element("span");
    nativeContext.append(icon("lock-keyhole"), element("span", "", "设计目标：各端沿用原会话、记忆、规则与原生审批"));
    meta.append(origin, stage, updated, nativeContext);
    section.append(top, title, goal, meta);
    root.append(section);
  }

  function evaluateAction(action, data) {
    if (action && (action.type === "cancel" || action.type === "blocked") && validId(action.agentId)
        && Array.isArray(action.evidence) && action.evidence.every(validId)) {
      return { status: action.type === "cancel" ? "blocked" : "needs-verification",
        statusLabel: action.type === "cancel" ? "待 Codex 确认取消" : "待核",
        title: action.title || (action.type === "cancel" ? "取消收尾" : "需回原会话处理"),
        instruction: action.instruction || "到 Codex 原会话处理；窗口不审批、不合并。",
        branch: null };
    }
    const link = action && action.branch;
    if (!link || typeof link !== "object" || !validId(link.agentId) || !validId(link.receiptId) || !Array.isArray(action.evidence) || !action.evidence.every(validId)) return { status: "needs-verification", title: "暂不合并 · 待办证据缺失", instruction: "到 Codex 原会话核对，合并保持锁定", branch: null };
    const targetAgent = uniqueAgent(data, link.agentId);
    if (!targetAgent || !uniqueAgent(data, action.agentId)) return { status: "needs-verification", statusLabel: "身份待核", title: "暂不合并 · 参与者身份待核", instruction: "到 Codex 原会话核对目标分支，合并保持锁定", branch: null };
    const branch = evaluateBranch(targetAgent, data.snapshotAt);
    const current = branch.latest && normalizeId(branch.latest.id) === normalizeId(link.receiptId);
    if (branch.status === "blocked") return { status: "blocked", title: "暂不合并 · 分支阻塞", instruction: "到 Codex 原会话核对阻塞状态，暂不合并", branch };
    if (branch.status === "needs-verification" || branch.acceptanceState === "verification") return { status: "needs-verification", title: "暂不合并 · 先核对证据", instruction: "到 Codex 原会话核对哈希与验收记录，暂不合并", branch };
    if (current && branch.acceptanceState === "accepted") return { status: "pending-approval", title: `批准合并 ${agentName(targetAgent.id)} 已验收工件`, instruction: action.instruction, branch };
    if (current && branch.acceptanceState === "pending") return { status: "waiting-context", statusLabel: "待验收", title: "暂不合并 · 等待当前交回验收", instruction: "等待 Codex 验收当前交回", branch };
    if (branch.acceptanceState === "reaccept" || !current) return { status: "waiting-context", statusLabel: "待重新验收", title: "暂不合并 · 等待当前交回验收", instruction: "原审批不能沿用；等待 Codex 验收最新有效交回", branch };
    return { status: "needs-verification", title: "暂不合并 · 先核对证据", instruction: "到 Codex 原会话核对哈希与验收记录，暂不合并", branch };
  }

  function renderUserActions(data) {
    const root = document.getElementById("user-actions");
    const section = element("section", "section-block action-panel");
    section.setAttribute("aria-labelledby", "actions-title");
    const actions = data.userActions || [];
    const heading = sectionHeading("需要你处理", "shield-alert", "审批与恢复请回到原应用", actions.length);
    heading.querySelector("h2").id = "actions-title";
    section.append(heading);
    if (!actions.length) {
      section.append(element("p", "empty-state", "暂无需要处理的事项"));
      root.append(section);
      return;
    }
    const list = element("div", "action-list");
    actions.forEach((action, index) => {
      const evaluated = evaluateAction(action, data);
      const card = element("article", "action-card");
      const top = element("div", "action-card-top");
      top.append(element("span", "action-number", String(index + 1).padStart(2, "0")), statusBadge(evaluated.status, evaluated.statusLabel));
      const instruction = element("p", "action-instruction");
      instruction.append(icon("arrow-right"), element("span", "", evaluated.instruction));
      const derivedEvidence = evaluated.status === "pending-approval" ? [...action.evidence] : ["当前合并已锁定；原始合并提示不作为操作指引"];
      if (evaluated.branch) derivedEvidence.push(`当前尝试 ${evaluated.branch.attemptId || "未记录"}`, `最新交回 ${evaluated.branch.latest ? evaluated.branch.latest.id : "未记录"}`, `Codex 验收 ${evaluated.branch.acceptanceLabel}`);
      const details = disclosure("查看依据", [evidenceList(derivedEvidence)]);
      details.dataset.detailKey = `action:${action.id}:evidence`;
      card.append(top, element("h3", "", `${agentName(action.agentId)} · ${evaluated.title}`), instruction, details);
      list.append(card);
    });
    section.append(list);
    root.append(section);
  }

  function receiptDetails(agent) {
    const list = element("div", "receipt-list");
    agent.receipts.forEach((receipt) => {
      if (!receipt) { list.append(element("p", "receipt-item", "回执内容缺失 · 待核")); return; }
      const item = element("article", "receipt-item");
      const meta = element("div", "receipt-meta");
      const time = element("time", "", `${receipt.id || "回执未编号"} · ${formatTime(receipt.time)}`);
      if (parseTime(receipt.time)) time.dateTime = receipt.time;
      meta.append(time);
      if (receipt.kind === "returned") {
        const hashState = evaluateHash(receipt.receiptHash);
        const hash = element("span", `hash-state${hashState === "verified" ? "" : " is-unverified"}`);
        hash.append(icon(hashState === "verified" ? "check" : "scan-search"), element("span", "", hashLabel(hashState)));
        meta.append(hash);
      } else meta.append(element("span", "hash-state", "进度回执"));
      item.append(meta, element("p", "", `${receipt.summary || "摘要未记录"} · 尝试 ${receipt.attemptId || "未记录"}`));
      list.append(item);
    });
    return disclosure(`详细回执 ${agent.receipts.length}`, [list]);
  }

  function artifactDetails(branch) {
    const list = element("div", "artifact-list");
    branch.artifacts.forEach((artifact) => {
      if (!artifact) { list.append(element("p", "artifact-item", "工件内容缺失 · 待核")); return; }
      const item = element("div", "artifact-item");
      const row = element("div", "artifact-row");
      row.append(icon("file-text"), element("span", "artifact-name mono", artifact.name || "文件名未记录"), element("span", "artifact-state", branch.artifactState));
      item.append(row, element("code", "artifact-hash", `SHA-256 ${artifact.sha256 || "未记录"}`));
      list.append(item);
    });
    return disclosure(`工件 ${branch.artifacts.length}`, [list]);
  }

  function acceptanceBlock(agent, branch) {
    const box = element("div", `acceptance-box${branch.acceptanceState === "accepted" ? " is-accepted" : branch.returned ? " is-returned" : ""}`);
    const returnedRow = element("div", "acceptance-row");
    returnedRow.append(element("span", "acceptance-caption", branch.latest ? `Agent 回执 · ${branch.latest.id}` : "Agent 回执"), branch.deliveryState === "returned" ? statusBadge("returned") : branch.deliveryState === "needs-verification" ? statusBadge("needs-verification") : element("strong", "", "尚未交回"));
    const acceptanceRow = element("div", "acceptance-row");
    acceptanceRow.append(element("span", "acceptance-caption", "Codex 验收"), agent.syntheticExtension ? element("strong", "", "不适用 · 布局样例") : acceptanceBadge(branch));
    const deliveryTime = branch.deliveryState === "returned" ? `交回 ${formatTime(branch.latest.time)} · 尝试 ${branch.attemptId || "未记录"}` : branch.deliveryState === "needs-verification" ? "交回证据待核，无法确认最新记录" : "当前尝试尚未产生有效交回";
    const acceptanceEvidence = agent.syntheticExtension ? "独立布局样例，不进入试点验收或合并" : branch.validAcceptance ? `${branch.validAcceptance.id} · ${formatTime(branch.validAcceptance.acceptedAt)}` : branch.reason;
    box.append(returnedRow, element("p", "acceptance-detail", deliveryTime), element("hr", "acceptance-separator"), acceptanceRow, element("p", "acceptance-detail", acceptanceEvidence));
    return box;
  }

  function renderAgentCard(agent, scope, snapshotAt, participantValid = true, position = 0) {
    const branch = evaluateBranch(agent, snapshotAt, participantValid);
    const identityKey = participantValid ? encodeURIComponent(normalizeId(agent.id)) : `@identity-pending-${position}`;
    const card = element("article", `card agent-card status-${branch.status}${agent.syntheticExtension ? " is-extension" : ""}`);
    card.dataset.agent = agent.id;
    card.dataset.scenario = scope;
    const header = element("div", "agent-header");
    const identity = element("div", "agent-identity");
    const mark = element("span", "agent-mark", agent.shortName || "?");
    mark.setAttribute("aria-hidden", "true");
    const nameBlock = element("div", "agent-name-block");
    const name = element("h3", "agent-name", agent.name || "未知端");
    name.id = `agent-name-${scope}-${identityKey}`;
    card.setAttribute("aria-labelledby", name.id);
    nameBlock.append(name, element("div", "agent-harness", `Harness · ${agent.harness || "未记录"}`), element("div", "agent-role", `${agent.role || "职责未记录"} · 权限沿用设计`), element("div", "session-title", `目标会话 · ${agent.sessionTitle || "未记录"}`));
    if (agent.syntheticExtension) nameBlock.append(element("div", "extension-label", "合成扩展端 · 非试点"));
    identity.append(mark, nameBlock);
    header.append(identity, statusBadge(branch.status, !participantValid ? "身份待核" : undefined));
    const assignmentData = agent.assignment || {};
    const assignment = element("div", "agent-assignment");
    assignment.append(element("h4", "assignment-title", assignmentData.title || "工作项未记录"), element("p", "assignment-summary", assignmentData.summary || "摘要未记录"), stageLine(assignmentData.stage));
    const receiptTime = element("p", "receipt-time");
    receiptTime.append(icon("receipt-text"), element("span", "", `最近回执 ${formatTime(latestReceiptTime(agent))}`));
    assignment.append(receiptTime, element("p", "next-step", assignmentData.next || "下一步未记录"));
    const subagents = agent.subagents || [];
    const subagent = element("p", "subagent-line");
    subagent.append(icon("users-round"), element("span", "", `原生子 Agent · ${subagents.map((item) => `${item.name}（${STATUS[item.state] ? STATUS[item.state].label : "状态未知"}）`).join("、") || "无"}`));
    const details = element("div", "agent-details");
    if ((agent.receipts || []).length) {
      const receipts = receiptDetails(agent);
      receipts.dataset.detailKey = `${scope}:agent:${identityKey}:receipts`;
      details.append(receipts);
    }
    if (branch.artifacts.length) {
      const artifacts = artifactDetails(branch);
      artifacts.dataset.detailKey = `${scope}:agent:${identityKey}:artifacts`;
      details.append(artifacts);
    }
    card.append(header, assignment, acceptanceBlock(agent, branch), subagent, details);
    return card;
  }

  function renderAgents(data) {
    const root = document.getElementById("agent-progress");
    const section = element("section", "section-block");
    section.setAttribute("aria-labelledby", "agents-title");
    const heading = sectionHeading("参与 Agent", "users-round", "", data.agents.length);
    heading.querySelector("h2").id = "agents-title";
    section.append(heading);
    if ((data.agents || []).length) {
      const grid = element("div", "agent-grid");
      data.agents.forEach((agent, index) => grid.append(renderAgentCard(agent, "main", data.snapshotAt, uniqueAgent(data, agent.id) === agent, index)));
      section.append(grid);
    } else section.append(element("p", "empty-state", "暂无参与 Agent"));
    root.append(section);
  }

  function renderExtensionScenario(data) {
    const root = document.getElementById("extension-scenario");
    const scenario = data.extensionScenario;
    if (!scenario) return;
    const section = element("section", "section-block extension-scenario");
    section.setAttribute("aria-labelledby", "extension-title");
    const participants = [...scenario.participantRefs.map((id) => uniqueAgent(data, id)).filter(Boolean), ...scenario.agents];
    const heading = sectionHeading(scenario.title, "users-round", "独立合成场景 · 非真实试点", participants.length);
    heading.querySelector("h2").id = "extension-title";
    const grid = element("div", "agent-grid extension-grid");
    participants.forEach((agent, index) => {
      const id = normalizeId(agent.id);
      const unique = Boolean(id) && participants.filter((item) => normalizeId(item.id) === id).length === 1 && (agent.syntheticExtension || uniqueAgent(data, id) === agent);
      grid.append(renderAgentCard(agent, "layout-04", data.snapshotAt, unique, index));
    });
    section.append(heading, element("p", "section-description", scenario.description), grid);
    root.append(section);
  }

  function findReceipt(data, agentId, receiptId) {
    const agent = uniqueAgent(data, agentId);
    const matches = (agent && agent.receipts || []).filter((receipt) => receipt && validId(receiptId) && normalizeId(receipt.id) === normalizeId(receiptId));
    const receipt = matches.length === 1 ? matches[0] : null;
    return receipt && agent.assignment && receipt.attemptId === agent.assignment.currentAttemptId && parseTime(receipt.time) && parseTime(data.snapshotAt) && parseTime(receipt.time) <= parseTime(data.snapshotAt) ? receipt : null;
  }

  function matchesMessageBinding(message, agent, delivery) {
    const binding = message.binding;
    const dispatch = message.dispatchReceipt;
    const received = message.deliveryReceipt;
    const reply = delivery && delivery.messageBinding;
    if (!binding || !dispatch || !received || !reply || !agent || !agent.assignment) return false;
    const keys = ["messageId", "recipientAgentId", "recipientSessionRef", "recipientAttemptId", "assignmentId", "dispatchReceiptId", "messageDeliveryReceiptId"];
    if (!keys.every((key) => validId(binding[key]) && normalizeId(binding[key]) === normalizeId(reply[key]))) return false;
    const eventKeys = ["messageId", "recipientAgentId", "recipientSessionRef", "recipientAttemptId", "assignmentId"];
    if (!eventKeys.every((key) => validId(binding[key]) && normalizeId(dispatch[key]) === normalizeId(binding[key]) && normalizeId(received[key]) === normalizeId(binding[key]))) return false;
    return Boolean(
      normalizeId(binding.messageId) === normalizeId(message.id) && normalizeId(binding.recipientAgentId) === normalizeId(message.to) &&
      normalizeId(binding.recipientAgentId) === normalizeId(agent.id) && validId(agent.sessionRef) && normalizeId(binding.recipientSessionRef) === normalizeId(agent.sessionRef) &&
      normalizeId(binding.recipientAttemptId) === normalizeId(agent.assignment.currentAttemptId) && normalizeId(binding.assignmentId) === normalizeId(agent.assignment.id) &&
      validId(dispatch.id) && normalizeId(dispatch.id) === normalizeId(binding.dispatchReceiptId) && validId(received.id) && normalizeId(received.id) === normalizeId(binding.messageDeliveryReceiptId) &&
      validId(received.dispatchReceiptId) && normalizeId(received.dispatchReceiptId) === normalizeId(dispatch.id) &&
      parseTime(dispatch.time) && parseTime(received.time) && parseTime(dispatch.time).getTime() === parseTime(message.sentAt).getTime() && parseTime(received.time).getTime() === parseTime(message.acknowledgedAt).getTime() &&
      parseTime(delivery.time) && parseTime(delivery.time) >= parseTime(message.acknowledgedAt)
    );
  }

  function evaluateMessage(message, data) {
    const sent = parseTime(message.sentAt);
    const received = parseTime(message.acknowledgedAt);
    const snapshot = parseTime(data.snapshotAt);
    const delivered = Boolean(sent && received && snapshot && sent <= received && received <= snapshot);
    if (!message.response) return { status: delivered ? "delivered" : "needs-verification", delivered, delivery: null, branch: null };
    const agent = uniqueAgent(data, message.to);
    if (!agent) return { status: "needs-verification", label: "身份待核", delivered, delivery: null, branch: null };
    const matches = (agent.receipts || []).filter((receipt) => receipt && validId(message.response.deliveryReceiptId) && normalizeId(receipt.id) === normalizeId(message.response.deliveryReceiptId) && receipt.kind === "returned");
    const delivery = matches.length === 1 ? matches[0] : null;
    const branch = evaluateBranch(agent, data.snapshotAt);
    if (!delivered || !delivery || branch.deliveryState === "needs-verification" || !matchesMessageBinding(message, agent, delivery) || !snapshot || parseTime(delivery.time) > snapshot) return { status: "needs-verification", delivered, delivery: null, branch };
    if (branch.acceptanceState === "verification") return { status: "needs-verification", delivered, delivery, branch };
    if (branch.latest !== delivery) return { status: "waiting-context", label: "待重新验收", delivered, delivery, branch };
    if (branch.acceptanceState === "accepted") return { status: "codex-accepted", delivered, delivery, branch };
    if (branch.acceptanceState === "reaccept") return { status: "waiting-context", label: "待重新验收", delivered, delivery, branch };
    return { status: "returned", delivered, delivery, branch };
  }

  function renderMessage(message, data) {
    const evaluated = evaluateMessage(message, data);
    const content = [element("p", "message-question", message.question), element("p", "context-summary", message.contextSummary)];
    if (message.permissionNote) content.push(element("p", "permission-note", message.permissionNote));
    const evidenceStates = element("div", "message-evidence-states");
    const transport = element("span", "message-evidence-state");
    transport.append(element("span", "", "传输"), evaluated.delivered ? transportBadge() : statusBadge("needs-verification"));
    evidenceStates.append(transport);
    if (message.response) {
      const returned = element("span", "message-evidence-state");
      returned.append(element("span", "", "Agent 回执"), evaluated.delivery ? statusBadge("returned") : statusBadge("needs-verification"));
      const accepted = element("span", "message-evidence-state");
      const messageAcceptance = evaluated.status === "codex-accepted" ? statusBadge("codex-accepted") : evaluated.status === "waiting-context" ? statusBadge("waiting-context", "待重新验收") : evaluated.status === "returned" ? statusBadge("waiting-context", "待验收") : statusBadge("needs-verification");
      accepted.append(element("span", "", "Codex 验收"), messageAcceptance);
      evidenceStates.append(returned, accepted);
      const response = element("section", "response-panel");
      const responseHeading = element("div", "response-heading");
      responseHeading.append(icon("send"), element("strong", "", evaluated.delivery ? `${agentName(message.to)} 已交回 · ${formatTime(evaluated.delivery.time)}` : "回复回执待核"));
      response.append(responseHeading, element("p", "response-answer", message.response.answer));
      (message.response.evidence || []).forEach((evidence) => {
        const item = element("article", "response-evidence");
        const acceptanceEvidence = evaluated.status === "codex-accepted" ? evaluated.branch.validAcceptance.id : evaluated.status === "waiting-context" ? "Codex 待重新验收" : evaluated.status === "returned" ? "Codex 待验收" : "Codex 待核";
        item.append(element("strong", "mono", evidence.id), element("p", "", evidence.summary), element("span", "mono", `${message.response.deliveryReceiptId || "回执未记录"} · ${acceptanceEvidence}`));
        response.append(item);
      });
      content.push(response);
    }
    content.unshift(evidenceStates);
    const refs = [...new Set([message.receiverReceiptId, message.response && message.response.deliveryReceiptId, ...(message.response ? (message.response.evidence || []).map((item) => item.id) : []), message.codexSummaryReceiptId].filter(Boolean))];
    const refList = element("div", "evidence-refs");
    refs.forEach((ref) => refList.append(element("span", "evidence-ref mono", ref)));
    content.push(refList);
    const steps = element("ol", "handoff-steps");
    const addStep = (label, time, state = "done") => { if (time) steps.append(element("li", `handoff-step is-${state}`, `${label} · ${formatTime(time)}`)); };
    if (evaluated.delivered) {
      addStep(`${agentName(message.from)} 已发出`, message.sentAt);
      addStep(`${agentName(message.to)} 已接收`, message.acknowledgedAt);
    }
    if (evaluated.delivery) addStep(`${agentName(message.to)} 已交回`, evaluated.delivery.time);
    const receiverReceipt = findReceipt(data, message.from, message.receiverReceiptId);
    if (receiverReceipt) addStep(`${agentName(message.from)} 已收到证据`, receiverReceipt.time);
    if (evaluated.status === "codex-accepted") addStep("Codex 已验收", evaluated.branch.validAcceptance.acceptedAt);
    const summaryReceipt = findReceipt(data, "codex", message.codexSummaryReceiptId);
    if (summaryReceipt && evaluated.status === "codex-accepted") addStep("Codex 登记汇总，主任务执行中", summaryReceipt.time, "current");
    content.push(steps);
    const details = disclosure("", content, "card message-card", "message-square-text");
    details.dataset.detailKey = `message:${message.id || "unknown"}`;
    const summary = details.querySelector("summary");
    summary.replaceChildren();
    const route = element("span", "message-route");
    route.append(element("span", "", agentName(message.from)), icon("arrow-right"), element("span", "", agentName(message.to)));
    const copy = element("span", "message-summary-copy");
    copy.append(route, element("span", "message-title", `${message.id || "消息未编号"} · ${message.title || "标题未记录"}`));
    summary.append(icon("message-square-text"), copy, evaluated.status === "delivered" ? transportBadge() : statusBadge(evaluated.status, evaluated.label), icon("chevron-down", "chevron"));
    return details;
  }

  function renderMessages(data) {
    const root = document.getElementById("handoffs");
    const section = element("section", "section-block");
    section.setAttribute("aria-labelledby", "messages-title");
    const messages = data.messages || [];
    const heading = sectionHeading("跨端消息", "message-square-text", "摘要按需展开", messages.length);
    heading.querySelector("h2").id = "messages-title";
    section.append(heading);
    if (messages.length) {
      const list = element("div", "message-list");
      messages.forEach((message) => list.append(renderMessage(message, data)));
      section.append(list);
    } else section.append(element("p", "empty-state", "暂无跨端消息"));
    root.append(section);
  }

  function renderContractCase(testCase, snapshotAt) {
    const branch = evaluateBranch(testCase.agent, snapshotAt);
    const card = element("article", "card case-card");
    const top = element("div", "case-topline");
    top.append(element("span", "exception-id", testCase.id), statusBadge(branch.status));
    card.append(top, element("h3", "", testCase.title), element("p", "exception-summary", testCase.description));
    const evidence = element("div", "case-evidence");
    const returned = element("div", "acceptance-row");
    returned.append(element("span", "acceptance-caption", branch.latest ? `Agent 回执 · ${branch.latest.id}` : "Agent 回执"), branch.deliveryState === "returned" ? statusBadge("returned") : branch.deliveryState === "needs-verification" ? statusBadge("needs-verification") : element("strong", "", "尚未交回"));
    const accepted = element("div", "acceptance-row");
    accepted.append(element("span", "acceptance-caption", "Codex 验收"), acceptanceBadge(branch));
    evidence.append(returned, accepted, element("p", "acceptance-detail", `当前尝试 ${branch.attemptId || "未记录"} · ${branch.reason}`));
    card.append(evidence);
    if (branch.artifacts.length) {
      const details = artifactDetails(branch);
      details.dataset.detailKey = `case:${testCase.id}:artifacts`;
      card.append(details);
    }
    return card;
  }

  function renderContractCases(data) {
    const root = document.getElementById("contract-cases");
    const section = element("section", "section-block");
    section.setAttribute("aria-labelledby", "cases-title");
    const cases = data.contractCases || [];
    const heading = sectionHeading("契约边界样例", "scan-search", "同一证据判定 · 不属于主任务", cases.length);
    heading.querySelector("h2").id = "cases-title";
    section.append(heading);
    if (cases.length) {
      const grid = element("div", "case-grid");
      cases.forEach((testCase) => grid.append(renderContractCase(testCase, data.snapshotAt)));
      section.append(grid);
    } else section.append(element("p", "empty-state", "暂无契约边界样例"));
    root.append(section);
  }

  function elapsedLabel(from, to) {
    const start = parseTime(from);
    const end = parseTime(to);
    if (!start || !end) return "未记录";
    const seconds = Math.max(0, Math.floor((end - start) / 1000));
    return `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`;
  }

  function evaluateStop(exception, snapshotAt) {
    if (exception && typeof exception.type === "string" && exception.type.indexOf("message-") === 0) {
      return { timedOut: false, confirmed: false, valid: false, status: "needs-verification",
        title: exception.title || "消息待核", stop: exception.stop || {}, stoppedAt: null,
        messageIssue: true };
    }
    if (!exception || exception.type !== "ack-timeout") return { timedOut: false, confirmed: false, valid: false, status: "needs-verification", title: "异常类型待核", stop: exception && exception.stop || {}, stoppedAt: null };
    const lastConfirmed = parseTime(exception.lastConfirmedAt);
    const snapshot = parseTime(snapshotAt);
    const threshold = Number.isFinite(exception.timeoutAfterSeconds) && exception.timeoutAfterSeconds >= 0 ? exception.timeoutAfterSeconds : null;
    const timedOut = Boolean(lastConfirmed && snapshot && threshold !== null && snapshot - lastConfirmed >= threshold * 1000);
    const stop = exception.stop || {};
    if (stop.state !== "confirmed") return { timedOut, confirmed: false, valid: timedOut, status: timedOut ? "blocked" : "needs-verification", title: timedOut ? "超时，停写待确认" : "超时证据待核", stop, stoppedAt: null };
    const subtasks = Array.isArray(stop.subtasks) ? stop.subtasks : [];
    const expected = Array.isArray(stop.expectedSubtaskIds) ? stop.expectedSubtaskIds : null;
    const events = [stop.host, ...subtasks].filter(Boolean);
    const eventIds = events.map((item) => normalizeId(item.eventId));
    const taskIds = subtasks.map((item) => normalizeId(item && item.id));
    const expectedIds = expected && expected.map(normalizeId);
    const scope = stop.scope;
    const readback = stop.pendingWritesEvidence;
    const readbackTime = parseTime(readback && readback.checkedAt);
    const stopTime = parseTime(stop.stoppedAt);
    const scopeKeys = ["hostRef", "taskId", "attemptId"];
    const scopeMatches = (item) => item && scope && scopeKeys.every((key) => validId(scope[key]) && normalizeId(item[key]) === normalizeId(scope[key]));
    const allValid = Boolean(stop.host && validId(stop.host.eventId) && scopeMatches(stop.host) && parseTime(stop.host.stoppedAt) && Array.isArray(stop.subtasks) && expected &&
      expectedIds.every(Boolean) && new Set(expectedIds).size === expectedIds.length &&
      subtasks.every((item) => item && validId(item.id) && validId(item.eventId) && scopeMatches(item) && parseTime(item.stoppedAt)) && new Set(taskIds).size === taskIds.length &&
      expectedIds.length === taskIds.length && expectedIds.every((id) => taskIds.includes(id)) &&
      new Set(eventIds).size === eventIds.length && events.every((item) => parseTime(item.stoppedAt) >= lastConfirmed && parseTime(item.stoppedAt) <= snapshot) &&
      stopTime && readback && validId(readback.eventId) && scopeMatches(readback) && !eventIds.includes(normalizeId(readback.eventId)) && readback.pendingWrites === 0 && readbackTime && readbackTime >= stopTime && readbackTime <= snapshot);
    const latestEvidence = events.map((item) => parseTime(item.stoppedAt)).filter(Boolean).sort((a, b) => b - a)[0] || null;
    const valid = Boolean(allValid && latestEvidence && stopTime.getTime() === latestEvidence.getTime());
    return { timedOut, confirmed: true, valid, status: valid ? "blocked" : "needs-verification", title: valid ? "宿主及子任务已确认停写" : "停写证据待核", stop, stoppedAt: valid ? stop.stoppedAt : null };
  }

  function renderException(exception, snapshotAt) {
    const evaluated = evaluateStop(exception, snapshotAt);
    const card = element("article", "exception-card");
    const heading = element("div", "exception-heading");
    heading.append(element("span", "exception-id", `${exception.id || "异常未编号"} · ${agentName(exception.agentId)}`), statusBadge(evaluated.status));
    if (evaluated.messageIssue) {
      const messageDetails = disclosure("查看消息证据", [evidenceList(evaluated.stop.missingEvidence || ["逐消息送达回执"])]);
      messageDetails.dataset.detailKey = `exception:${exception.id}:message`;
      card.append(heading, element("h3", "", evaluated.title), element("p", "exception-summary", exception.summary || "消息待核，不得视为已送达。"), element("p", "exception-next", exception.nextAction || "回原会话核对"), messageDetails);
      return card;
    }
    const summary = !evaluated.timedOut ? "快照、最后确认时间或超时阈值无效，无法确认超时。" : evaluated.confirmed && !evaluated.valid ? "确认停写证据不完整或时间无效，不能显示已停写。" : exception.summary || "异常摘要未记录";
    card.append(heading, element("h3", "", evaluated.title), element("p", "exception-summary", summary));
    const facts = element("div", "exception-facts");
    const receiptFact = element("div", "exception-fact");
    receiptFact.append(element("span", "", "最近回执"), element("strong", "", formatTime(exception.lastReceiptAt)));
    const elapsed = element("div", "exception-fact");
    elapsed.append(element("span", "", "未确认时长"), element("strong", "", elapsedLabel(exception.lastConfirmedAt, snapshotAt)));
    const stopped = element("div", "exception-fact");
    stopped.append(element("span", "", "停写状态"), element("strong", evaluated.valid && evaluated.confirmed ? "write-stopped" : "", evaluated.valid && evaluated.confirmed ? `宿主及子任务已确认 · ${formatTime(evaluated.stoppedAt)}` : evaluated.confirmed ? "待核 · 证据不完整" : "待确认"));
    facts.append(receiptFact, elapsed, stopped);
    const evidence = evaluated.confirmed && evaluated.valid ? [
      `宿主 ${evaluated.stop.host.eventId} · ${formatTime(evaluated.stop.host.stoppedAt)}`,
      ...evaluated.stop.subtasks.map((item) => `子任务 ${item.id} · ${item.eventId} · ${formatTime(item.stoppedAt)}`),
      `回读 ${evaluated.stop.pendingWritesEvidence.eventId} · ${formatTime(evaluated.stop.pendingWritesEvidence.checkedAt)} · pendingWrites=${evaluated.stop.pendingWritesEvidence.pendingWrites}`
    ] : evaluated.confirmed ? ["确认停写证据不完整或时间无效"] : evaluated.stop.missingEvidence || ["宿主与子任务停写证据未提供"];
    const details = disclosure(evaluated.confirmed ? "核对停写证据" : "查看缺失证据", [evidenceList(evidence)]);
    details.dataset.detailKey = `exception:${exception.id}:evidence`;
    card.append(facts, element("p", "exception-next", exception.nextAction || "回原应用核对"), details);
    return card;
  }

  function renderExceptions(data) {
    const root = document.getElementById("exceptions");
    const section = element("section", "section-block exception-panel");
    section.setAttribute("aria-labelledby", "exceptions-title");
    const exceptions = data.exceptions || [];
    const heading = sectionHeading("异常演示", "alert-triangle", "独立样例，不属于主任务", exceptions.length);
    heading.querySelector("h2").id = "exceptions-title";
    section.append(heading);
    if (exceptions.length) {
      const grid = element("div", "exception-grid");
      exceptions.forEach((exception) => grid.append(renderException(exception, data.snapshotAt)));
      section.append(grid);
    } else section.append(element("p", "empty-state", "暂无异常样例"));
    root.append(section);
  }

  function renderLegend() {
    const root = document.getElementById("status-legend");
    const section = element("section", "section-block");
    const grid = element("div", "legend-grid");
    Object.entries(STATUS).forEach(([status, definition]) => {
      const item = element("div", "legend-item");
      item.append(statusBadge(status), element("p", "", definition.description));
      grid.append(item);
    });
    const legend = disclosure("状态图例 · 8 种", [grid], "card legend-card");
    legend.dataset.detailKey = "status-legend";
    section.append(legend);
    root.append(section);
  }

  function setupDetailsToggle() {
    const button = document.getElementById("toggle-details");
    const announcer = document.getElementById("announcer");
    const sync = () => {
      const details = [...document.querySelectorAll("details")];
      const allOpen = details.length > 0 && details.every((item) => item.open);
      button.dataset.allOpen = String(allOpen);
      button.querySelector("span").textContent = allOpen ? "收起详情" : "展开详情";
    };
    document.addEventListener("toggle", sync, true);
    button.addEventListener("click", () => {
      const details = [...document.querySelectorAll("details")];
      const shouldOpen = details.some((item) => !item.open);
      details.forEach((item) => { item.open = shouldOpen; });
      sync();
      announcer.textContent = shouldOpen ? "已展开全部详情" : "已收起全部详情";
    });
    sync();
  }

  function render(data) {
    renderSnapshot(data);
    renderCurrentTask(data);
    renderUserActions(data);
    renderAgents(data);
    renderExtensionScenario(data);
    renderMessages(data);
    renderContractCases(data);
    renderExceptions(data);
    renderLegend();
    setupDetailsToggle();
  }

  const sample = window.SANYUAN_SAMPLE;
  if (!sample || sample.contractVersion !== "2.1.0" || sample.contractStatus !== "frozen-for-codex-review" || sample.synthetic !== true || !sample.source || sample.source.kind !== "synthetic" || sample.source.connectedToNativeSessions !== false) {
    document.getElementById("main").replaceChildren(element("p", "fatal-message", "合成快照缺失或契约不兼容，无法展示；请核对本地数据版本与来源。"));
    return;
  }
  render(sample);
})();
