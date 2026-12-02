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
  const AGENT_NAMES = Object.assign(Object.create(null), { codex: "Codex", dsh: "DSH", kimi: "Kimi Code", all: "三端" });
  const timeFormatter = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  const dateTimeFormatter = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "long", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  const SHA256 = /^[0-9a-f]{64}$/i;
  const validHash = (value) => typeof value === "string" && SHA256.test(value);
  const normalizeId = (value) => typeof value === "string" ? value.normalize("NFKC").trim() : "";
  const validId = (value) => Boolean(normalizeId(value));

  function uniqueLayoutAgent(data, id) {
    const key = normalizeId(id);
    if (!key || !Array.isArray(data.agents)) return null;
    const matches = data.agents.filter((agent) => agent && normalizeId(agent.id) === key);
    return matches.length === 1 ? matches[0] : null;
  }

  function nativeIdentityKey(agent) {
    const host = normalizeId(agent && agent.hostRef);
    const session = normalizeId(agent && agent.sessionRef);
    return host && session ? `${host}\u0000${session}` : "";
  }

  function participantValid(data, agent) {
    if (!agent || uniqueLayoutAgent(data, agent.id) !== agent) return false;
    const identity = nativeIdentityKey(agent);
    return Boolean(identity && data.agents.filter((item) => item && nativeIdentityKey(item) === identity).length === 1);
  }

  function uniqueAgent(data, id) {
    const agent = uniqueLayoutAgent(data, id);
    return agent && participantValid(data, agent) ? agent : null;
  }

  function isExtensionAgent(agent) {
    return Boolean(agent && (agent.syntheticExtension || agent.harness === "synthetic-extension"));
  }

  function branchProjectionComplete(data, agent) {
    if (!data || !data.publicProjection) return true;
    if (!Array.isArray(data.projectionIssues) || !Array.isArray(data.agents) || data.projectionIssues.includes("agents")) return false;
    const index = data.agents.indexOf(agent);
    if (index < 0) return Boolean(agent && isExtensionAgent(agent));
    const prefix = `agents[${index}]`;
    return !data.projectionIssues.some((path) => {
      if (typeof path !== "string" || (path !== prefix && !path.startsWith(prefix + "."))) return false;
      const historical = new RegExp(`^agents\\[${index}\\]\\.receipts\\[(\\d+)\\]\\.(?:id|state|kind|time)$`).exec(path);
      if (historical && Array.isArray(agent.receipts)) {
        const receipt = agent.receipts[Number(historical[1])];
        const current = agent.assignment && agent.assignment.currentAttemptId;
        if (receipt && validId(receipt.attemptId) && validId(current) && normalizeId(receipt.attemptId) !== normalizeId(current)) return false;
      }
      return true;
    });
  }

  function canonicalJson(value) {
    if (value === null || typeof value !== "object") return JSON.stringify(value);
    if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
    return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(",")}}`;
  }

  function inspectAcceptances(values, publicMode = false) {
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
      if (group.length > 1 && (!validId(group[0].sourceRef) || group[0].sourceVerified !== true || (publicMode && (!validId(group[0].contentRef) || group[0].contentVerified !== true)) || group.some((value) => value.sourceVerified !== true || normalizeId(value.sourceRef) !== normalizeId(group[0].sourceRef) || (publicMode && (value.contentVerified !== true || normalizeId(value.contentRef) !== normalizeId(group[0].contentRef))) || canonicalJson(value) !== canonicalJson(group[0])))) return { entries: [], issue: true };
      entries.push(group[0]);
    }
    return { entries, issue: false };
  }

  let publicProjectionActive = false;
  let sourceBadgeObserver = null;

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) {
      const content = String(text);
      node.textContent = publicProjectionActive ? content.replace(/[a-fA-F0-9]{64}/g, "[摘要已隐藏]").replace(/\b[A-Za-z]:[\\/][^\s]*/g, "[路径已隐藏]") : content;
    }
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
    return Object.prototype.hasOwnProperty.call(AGENT_NAMES, id) ? AGENT_NAMES[id] : "未知端";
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
    if (!hash || hash.registeredSha256 == null || hash.actualSha256 == null || hash.registeredSha256 === "" || hash.actualSha256 === "") return "missing";
    if (!validHash(hash.registeredSha256) || !validHash(hash.actualSha256)) return "unknown";
    return hash.registeredSha256.toLowerCase() === hash.actualSha256.toLowerCase() ? "verified" : "mismatch";
  }

  function hashLabel(state) {
    return { verified: "哈希已核", missing: "哈希缺失 · 待核", unknown: "哈希无法核对 · 待核", mismatch: "哈希不匹配 · 待核" }[state] || "哈希待核";
  }

  function projectedVerificationState(value) {
    if (!value || value.registeredStatus !== "verified" || value.currentStatus !== "verified") return "unknown";
    if (value.comparisonStatus === "match") return "verified";
    if (value.comparisonStatus === "mismatch") return "mismatch";
    return "unknown";
  }

  function isHistoricalUnchecked(data) {
    const hv = data && data.task && data.task.historyVerification;
    return Boolean(hv && hv.historicalAccepted === true && hv.current === "not_checked"
      && (!Array.isArray(hv.gaps) || hv.gaps.length === 0));
  }

  function isUncheckedVerification(value) {
    return Boolean(value && value.registeredStatus === "verified"
      && value.currentStatus === "unknown" && value.comparisonStatus === "unknown");
  }

  function returnedStateInvalid(receipt) {
    return Boolean(receipt && receipt.state !== undefined && receipt.state !== null && receipt.state !== "completed");
  }

  function artifactEvidenceValid(delivery, publicMode = false, allowUnchecked = false) {
    const artifacts = delivery.artifacts;
    if (!Array.isArray(artifacts) || artifacts.length === 0) return false;
    const ids = artifacts.map((artifact) => normalizeId(artifact && artifact.id));
    return ids.every(Boolean) && new Set(ids).size === ids.length && artifacts.every((artifact) => artifact && (publicMode ? (projectedVerificationState(artifact.verification) === "verified" || (allowUnchecked && isUncheckedVerification(artifact.verification))) : validHash(artifact.sha256)));
  }

  function acceptanceArtifactMatch(acceptance, delivery, publicMode = false, allowUnchecked = false) {
    if (!artifactEvidenceValid(delivery, publicMode, allowUnchecked)) return false;
    const artifacts = delivery.artifacts;
    if (publicMode) {
      const ids = acceptance.artifactIds;
      const acceptanceVerOk = !acceptance.verification
        || (allowUnchecked
          ? (projectedVerificationState(acceptance.verification) === "verified" || isUncheckedVerification(acceptance.verification))
          : projectedVerificationState(acceptance.verification) === "verified");
      const stateValid = acceptance.verificationState === "verified"
        || (allowUnchecked && acceptance.verificationState === "unknown" && (!acceptance.verification || isUncheckedVerification(acceptance.verification)));
      return acceptanceVerOk && stateValid && Array.isArray(ids) && ids.length === artifacts.length && ids.every(validId) && new Set(ids.map(normalizeId)).size === ids.length && artifacts.every((artifact) => ids.map(normalizeId).includes(normalizeId(artifact.id)));
    }
    if (!acceptance.artifactHashes || typeof acceptance.artifactHashes !== "object" || Array.isArray(acceptance.artifactHashes)) return false;
    const recorded = acceptance.artifactHashes;
    if (Object.keys(recorded).length !== artifacts.length) return false;
    return artifacts.every((artifact) => validHash(recorded[artifact.id]) && validHash(artifact.sha256) && recorded[artifact.id].toLowerCase() === artifact.sha256.toLowerCase());
  }

  function matchesRecordBranch(agent, record) {
    const binding = record && record.branchBinding;
    const assignment = agent && agent.assignment;
    const expected = { agentId: agent && agent.id, hostRef: agent && agent.hostRef, sessionRef: agent && agent.sessionRef, attemptId: assignment && assignment.currentAttemptId, assignmentId: assignment && assignment.id };
    return Boolean(binding && Object.keys(expected).every((key) => validId(expected[key]) && validId(binding[key]) && normalizeId(expected[key]) === normalizeId(binding[key])) && validId(record.attemptId) && normalizeId(record.attemptId) === normalizeId(expected.attemptId));
  }

  function acceptanceValid(acceptance, delivery, attemptId, snapshotAt, publicMode = false, agent = null, allowUnchecked = false) {
    const acceptedAt = parseTime(acceptance && acceptance.acceptedAt);
    const deliveredAt = parseTime(delivery && delivery.time);
    const snapshot = parseTime(snapshotAt);
    return Boolean(
      validId(attemptId) && acceptance && validId(acceptance.id) && delivery && validId(delivery.id) &&
      validId(acceptance.receiptId) && normalizeId(acceptance.receiptId) === normalizeId(delivery.id) &&
      acceptance.attemptId === attemptId && delivery.attemptId === attemptId && matchesRecordBranch(agent, acceptance) && matchesRecordBranch(agent, delivery) && acceptedAt && deliveredAt && snapshot &&
      deliveredAt <= snapshot && acceptedAt >= deliveredAt && acceptedAt <= snapshot && acceptanceArtifactMatch(acceptance, delivery, publicMode, allowUnchecked)
    );
  }

  function evaluateBranch(agent, snapshotAt, participantValid = true, publicMode = false, data = null) {
    const attemptId = agent.assignment && agent.assignment.currentAttemptId;
    const sourceReceipts = Array.isArray(agent.receipts) ? agent.receipts : [];
    const receipts = sourceReceipts.filter((receipt) => {
      if (!receipt || typeof receipt !== "object") return true;
      const historical = validId(attemptId) && validId(receipt.attemptId) && normalizeId(receipt.attemptId) !== normalizeId(attemptId);
      if (!historical) return true;
      return ["progress", "returned"].includes(receipt.kind) && Boolean(parseTime(receipt.time));
    });
    const invalidReceiptList = !Array.isArray(agent.receipts) || receipts.some((receipt) => !receipt || typeof receipt !== "object" || !["progress", "returned"].includes(receipt.kind));
    const allReturned = receipts.filter((receipt) => receipt && receipt.kind === "returned");
    const receiptIds = allReturned.map((receipt) => normalizeId(receipt.id)).filter(Boolean);
    const confirmedHistorical = (receipt) => validId(attemptId) && validId(receipt && receipt.attemptId) && normalizeId(receipt.attemptId) !== normalizeId(attemptId);
    const identityIssue = !participantValid || invalidReceiptList || Boolean(!validId(attemptId) && allReturned.length) || allReturned.some((receipt) => !validId(receipt.attemptId) || (!validId(receipt.id) && !confirmedHistorical(receipt))) || new Set(receiptIds).size !== receiptIds.length;
    const currentReturned = validId(attemptId) ? allReturned.filter((receipt) => validId(receipt.id) && normalizeId(receipt.attemptId) === normalizeId(attemptId)) : [];
    const invalidReturnedState = currentReturned.some(returnedStateInvalid);
    const snapshot = parseTime(snapshotAt);
    const invalidDeliveryTime = currentReturned.some((receipt) => !parseTime(receipt.time) || !snapshot || parseTime(receipt.time) > snapshot);
    const hasSequence = currentReturned.some((receipt) => receipt.sequence !== undefined);
    const sequences = currentReturned.map((receipt) => receipt.sequence);
    const sequenceIssue = hasSequence && (currentReturned.some((receipt) => !Number.isInteger(receipt.sequence)) || new Set(sequences).size !== sequences.length);
    const validDeliveries = currentReturned.filter((receipt) => parseTime(receipt.time) && (!snapshot || parseTime(receipt.time) <= snapshot));
    validDeliveries.sort((a, b) => hasSequence ? b.sequence - a.sequence : parseTime(b.time) - parseTime(a.time));
    const latest = validDeliveries[0] || null;
    const ambiguousLatest = !hasSequence && validDeliveries.length > 1 && parseTime(validDeliveries[0].time).getTime() === parseTime(validDeliveries[1].time).getTime();
    const inspected = inspectAcceptances(agent.acceptances, publicMode);
    const acceptances = inspected.entries;
    const allowUnchecked = Boolean(publicMode && isHistoricalUnchecked(data));
    const receiptHashState = latest ? (publicMode ? projectedVerificationState(latest.verification) : evaluateHash(latest.receiptHash)) : "missing";
    const receiptUnchecked = Boolean(allowUnchecked && latest && isUncheckedVerification(latest.verification));
    const artifacts = latest && Array.isArray(latest.artifacts) ? latest.artifacts : [];
    const artifactEvidenceIssue = Boolean(latest && !artifactEvidenceValid(latest, publicMode, allowUnchecked));
    const malformedAcceptance = inspected.issue || acceptances.some((acceptance) => !acceptance || !validId(acceptance.id) || !validId(acceptance.receiptId) || !validId(acceptance.attemptId) || !parseTime(acceptance.acceptedAt) || !snapshot || parseTime(acceptance.acceptedAt) > snapshot);
    const branchBindingIssue = Boolean(latest && !matchesRecordBranch(agent, latest));
    const validAcceptance = latest ? acceptances.filter((acceptance) => acceptanceValid(acceptance, latest, attemptId, snapshotAt, publicMode, agent, allowUnchecked)).sort((a, b) => parseTime(b.acceptedAt) - parseTime(a.acceptedAt))[0] || null : null;
    const currentCandidates = latest ? acceptances.filter((acceptance) => acceptance && normalizeId(acceptance.receiptId) === normalizeId(latest.id)) : [];
    const currentAcceptanceIssue = currentCandidates.some((acceptance) => acceptance.attemptId !== attemptId || !matchesRecordBranch(agent, acceptance) || !parseTime(acceptance.acceptedAt) || parseTime(acceptance.acceptedAt) < parseTime(latest.time) || parseTime(acceptance.acceptedAt) > snapshot || !acceptanceArtifactMatch(acceptance, latest, publicMode, allowUnchecked));
    const projectionIssue = publicMode && !branchProjectionComplete(data, agent);
    const evidenceIssue = projectionIssue || identityIssue || branchBindingIssue || invalidReturnedState || invalidDeliveryTime || sequenceIssue || ambiguousLatest || malformedAcceptance || currentAcceptanceIssue;
    let acceptanceState = "none";
    if (latest) {
      const strictArtifactOk = artifactEvidenceValid(latest, publicMode, false);
      const strictAcceptanceOk = Boolean(validAcceptance && strictArtifactOk && acceptanceArtifactMatch(validAcceptance, latest, publicMode, false));
      const allCurrentVerified = strictAcceptanceOk && receiptHashState === "verified";
      const allHistoricalOrVerified = Boolean(
        allowUnchecked && validAcceptance && !artifactEvidenceIssue
        && (receiptHashState === "verified" || receiptUnchecked)
      );
      if (allCurrentVerified && !evidenceIssue) acceptanceState = "accepted";
      else if (allHistoricalOrVerified && !evidenceIssue) acceptanceState = "historical-accepted";
      else if (evidenceIssue || receiptHashState !== "verified" || artifactEvidenceIssue) acceptanceState = "verification";
      else if (acceptances.length) acceptanceState = "reaccept";
      else acceptanceState = "pending";
    } else if (projectionIssue || identityIssue || invalidReturnedState || invalidDeliveryTime || sequenceIssue || (currentReturned.length && !snapshot) || acceptances.length || inspected.issue) acceptanceState = "verification";
    const activityStates = ["pending-receipt", "executing", "waiting-context", "pending-approval", "blocked", "needs-verification"];
    const activity = agent.activity && activityStates.includes(agent.activity.state) ? agent.activity.state : "needs-verification";
    const status = activity === "blocked" ? "blocked" : activity === "needs-verification" || acceptanceState === "verification" ? "needs-verification" : latest ? (acceptanceState === "accepted" || acceptanceState === "historical-accepted") ? "codex-accepted" : "returned" : activity;
    const acceptanceLabel = { accepted: "已验收", "historical-accepted": "历史已验收", pending: "待验收", reaccept: "待重新验收", verification: "待核", none: "未验收" }[acceptanceState];
    let reason = acceptanceState === "verification" && !latest ? "当前尝试、回执 ID 或尝试绑定缺失，无法确认交回" : "当前尝试尚无有效交回";
    if (latest && acceptanceState === "accepted") reason = `${validAcceptance.id} 对应当前尝试、最新交回与全部工件哈希`;
    if (latest && acceptanceState === "historical-accepted") reason = `${validAcceptance.id} 已完成历史终验（共享看板未重读原文件）`;
    if (latest && acceptanceState === "pending") reason = "尚无对应当前最新交回的 Codex 验收";
    if (latest && acceptanceState === "reaccept") reason = "原验收属于旧尝试或旧交回；最新交回必须重新验收";
    if (latest && acceptanceState === "verification") {
      if (projectionIssue) reason = "当前分支投影字段缺失、冲突或截断，不能沿用验收";
      else if (invalidReturnedState) reason = "当前交回回执标记为失败、错误或未知，不能沿用验收";
      else if (identityIssue || branchBindingIssue) reason = "回执 ID、类型、宿主、会话或尝试绑定无效";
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
    const artifactState = acceptanceState === "accepted" ? "已验收" : acceptanceState === "historical-accepted" ? "历史已验收" : acceptanceState === "verification" ? "待核" : acceptanceState === "reaccept" ? "待重新验收" : latest ? "已交回" : "未交回";
    const deliveryState = projectionIssue || identityIssue || branchBindingIssue || invalidReturnedState || invalidDeliveryTime || sequenceIssue || ambiguousLatest ? "needs-verification" : latest ? "returned" : acceptanceState === "verification" ? "needs-verification" : "none";
    if (!participantValid) return { attemptId, latest, returned: false, deliveryState: "needs-verification", validAcceptance: null, acceptanceState: "verification", acceptanceLabel: "身份待核", status: "needs-verification", reason: "参与者 ID 缺失或规范化后重复，身份待核", receiptHashState, artifacts, artifactState: "身份待核" };
    return { attemptId, latest, returned: Boolean(latest), deliveryState, validAcceptance: (acceptanceState === "accepted" || acceptanceState === "historical-accepted") ? validAcceptance : null, acceptanceState, acceptanceLabel, status, reason, receiptHashState, artifacts, artifactState };
  }

  function acceptanceBadge(branch) {
    if (branch.acceptanceState === "accepted") return statusBadge("codex-accepted");
    if (branch.acceptanceState === "historical-accepted") return statusBadge("codex-accepted", "历史已验收");
    if (branch.acceptanceState === "verification") return statusBadge("needs-verification", branch.acceptanceLabel === "身份待核" ? "身份待核" : undefined);
    if (branch.acceptanceState === "reaccept") return statusBadge("waiting-context", "待重新验收");
    if (branch.acceptanceState === "pending") return statusBadge("waiting-context", "待验收");
    return element("strong", "", "未验收");
  }

  function stageLine(stage = {}) {
    if (!stage || typeof stage !== "object" || Array.isArray(stage)) stage = {};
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
    const values = Array.isArray(items) ? items : items ? [items] : [];
    values.forEach((item) => list.append(element("li", "", item)));
    return list;
  }

  function latestReceiptTime(agent) {
    const receipts = Array.isArray(agent.receipts) ? agent.receipts : [];
    const times = receipts.filter((receipt) => receipt && parseTime(receipt.time)).sort((a, b) => parseTime(b.time) - parseTime(a.time));
    return times.length ? times[0].time : null;
  }

  function sourceLabel(data) {
    const native = data.source.kind === "native-bridge";
    if (data.source.testFixture === true) return "测试夹具 · 模拟真实来源 · 未连接";
    if (native) return data.source.connectedToNativeSessions === true ? "真实来源 · 连接由适配器报告" : "真实来源 · 桥接未连接";
    return "合成演示 · 未连接原会话";
  }

  function guardSourceBadge(data) {
    const badge = document.querySelector(".synthetic-badge");
    const expected = sourceLabel(data);
    badge.hidden = data.source.kind === "native-bridge" && data.source.testFixture !== true &&
      data.source.connectedToNativeSessions !== true && window.SANYUAN_WINDOW_META?.online === true;
    const restore = () => { if (badge.textContent !== expected) badge.textContent = expected; };
    restore();
    if (sourceBadgeObserver) sourceBadgeObserver.disconnect();
    sourceBadgeObserver = new MutationObserver(restore);
    sourceBadgeObserver.observe(badge, { childList: true, characterData: true, subtree: true });
  }

  function renderSnapshot(data) {
    const bar = document.getElementById("snapshot-bar");
    const badge = document.querySelector(".synthetic-badge");
    const fixture = data.source.testFixture === true;
    const native = data.source.kind === "native-bridge";
    badge.textContent = sourceLabel(data);
    const left = element("span");
    left.append(icon("circle-dot"), element("span", "", `${fixture ? "测试快照" : native ? "真实来源快照" : "合成快照"} ${data.source.snapshotId || "未编号"} · ${formatDateTime(data.snapshotAt)}`));
    const statusLabels = { "candidate-awaiting-dsh-confirmation": "候选待 DSH 确认", "frozen-awaiting-dsh-confirmation": "候选待 DSH 确认", "frozen-for-codex-review": "待 Codex 复审", "frozen-for-dsh-handoff": "旧版兼容 · 证据降级" };
    bar.replaceChildren(left, element("span", "", `契约 ${data.contractVersion || "未知"} · ${statusLabels[data.contractStatus] || "状态待核"}`));
  }

  function renderCurrentTask(data) {
    const root = document.getElementById("current-task");
    if (!data.task || typeof data.task !== "object") {
      const empty = element("section", "card current-card");
      empty.append(element("h1", "", "暂无任务"), element("p", "current-goal", "当前快照没有任务；看板只读，不会创建或派工。"));
      root.append(empty);
      return;
    }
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
    } else if (history && history.historicalAccepted === true && history.current === "not_checked" && (!Array.isArray(history.gaps) || history.gaps.length === 0)) {
      stage.append(element("p", "history-verification", "历史已验收 · 共享看板未重读原文件"));
    } else if (history && history.historicalAccepted === true && history.current === "accepted" && (!Array.isArray(history.gaps) || history.gaps.length === 0)) {
      stage.append(element("p", "history-verification", "历史已验收 · 当前工件已核验"));
    } else if (history && history.historicalAccepted === true) {
      stage.append(element("p", "history-verification", "历史已验收 · 当前未核"));
    }
    const updated = element("span");
    updated.append(icon("clock"), element("span", "", `更新 ${formatTime(data.task.updatedAt)}`));
    const nativeContext = element("span");
    nativeContext.append(icon("lock-keyhole"), element("span", "", "设计目标：各端沿用原会话、记忆、规则与原生审批"));
    meta.append(origin, stage, updated, nativeContext);
    section.append(top, title, goal, meta);
    const pause = data.task.pause;
    if (pause && pause.pauseActive === true) {
      const banner = element("div", "pause-banner");
      const heading = element("div", "pause-heading");
      heading.append(icon("alert-triangle"), element("strong", "", `已暂停派工 · ${pause.pauseRoleName || "执行端"} 可能仍在写`));
      banner.append(heading,
        element("p", "pause-reason", pause.pauseReason || "缺少原生停写证据，试点保持写锁。"),
        element("p", "pause-next", pause.pauseNextStep || "请到原窗口查看；看板只读，不自动接管或继续派工。"));
      section.append(banner);
    }
    root.append(section);
  }

  function evaluateAction(action, data, identityValid = true, identityIssue = "action") {
    const isCancel = Boolean(action && action.type === "cancel");
    if (!identityValid) return { status: "needs-verification", statusLabel: "身份待核", title: isCancel ? "取消待办身份待核" : "待办身份待核", instruction: identityIssue === "list" ? "待办列表不完整；合并与恢复保持锁定" : identityIssue === "request" ? "取消请求事件被多个待办复用；不得重复确认停写，合并与恢复保持锁定" : isCancel ? "取消待办 ID 缺失或重复；不得重复确认停写，合并与恢复保持锁定" : "待办 ID 缺失或重复；合并保持锁定", branch: null, facts: [identityIssue === "request" ? "取消请求事件唯一性：待核" : "待办身份或列表完整性：待核", "不得沿用重复或不完整待办的批准或停写确认"] };
    if (isCancel) {
      const cancel = action.cancelEvidence || {};
      const request = cancel.request;
      const stop = cancel.stop || {};
      const scope = stop.scope || {};
      const target = uniqueAgent(data, cancel.targetAgentId);
      const currentScope = Boolean(target && target.hostRef && target.sessionRef && target.assignment && data.task &&
        normalizeId(scope.hostRef) === normalizeId(target.hostRef) &&
        normalizeId(scope.sessionRef) === normalizeId(target.sessionRef) &&
        normalizeId(scope.attemptId) === normalizeId(target.assignment.currentAttemptId) &&
        normalizeId(scope.taskId) === normalizeId(data.task.id));
      const stopEventIds = [stop.host, ...(Array.isArray(stop.subtasks) ? stop.subtasks : []), stop.pendingWritesEvidence].filter(Boolean).map((item) => normalizeId(item.eventId)).filter(Boolean);
      const requestEventUnique = request && validId(request.eventId) && !stopEventIds.includes(normalizeId(request.eventId));
      const requested = Boolean(currentScope && requestEventUnique && request.state === "confirmed" && request.sourceVerified === true && validId(request.sourceRef) && parseTime(request.time) && parseTime(data.snapshotAt) && parseTime(request.time) <= parseTime(data.snapshotAt) && ["hostRef", "sessionRef", "taskId", "attemptId"].every((key) => validId(scope[key]) && normalizeId(request[key]) === normalizeId(scope[key])));
      const checked = requested ? evaluateStop({ type: "cancel-stop", lastConfirmedAt: request.time, stop }, data.snapshotAt, "cancel") : null;
      const stopped = Boolean(checked && checked.confirmed && checked.valid);
      return { status: stopped ? "pending-approval" : "needs-verification", title: stopped ? "停写证据已核 · 待 Codex 确认取消" : requested ? "取消请求已登记 · 停写待核" : "取消请求与停写待核", instruction: "到 Codex 原应用核对宿主、子任务和独立回读；看板不确认取消", branch: null, facts: [`取消请求：${requested ? "已登记" : "待核"}`, `当前任务/宿主/会话/尝试：${currentScope ? "匹配" : "待核"}`, `宿主停写：${stopped ? "已确认" : "待核"}`, `子任务停写：${stopped ? "已确认" : "待核"}`, `独立回读：${stopped ? "已确认" : "待核"}`] };
    }
    if (action && action.type === "notice") return { status: action.status === "blocked" ? "blocked" : "needs-verification", title: "原应用事项待核", instruction: "到原应用核对；看板不执行写操作", branch: null };
    if (action && ["blocked", "needs-verification"].includes(action.status)) return { status: action.status, title: "待办阻塞或证据待核 · 暂不合并", instruction: "到 Codex 原会话核对；合并保持锁定", branch: null };
    const link = action && action.branch;
    if (!link || typeof link !== "object" || !validId(link.agentId) || !validId(link.receiptId) || !Array.isArray(action.evidence) || !action.evidence.every(validId)) return { status: "needs-verification", title: "暂不合并 · 待办证据缺失", instruction: "到 Codex 原会话核对，合并保持锁定", branch: null };
    const targetAgent = uniqueAgent(data, link.agentId);
    const extensionTarget = uniqueLayoutAgent(data, link.agentId);
    if (!uniqueAgent(data, action.agentId)) return { status: "needs-verification", statusLabel: "身份待核", title: "暂不合并 · 参与者身份待核", instruction: "到 Codex 原会话核对目标分支，合并保持锁定", branch: null };
    if (isExtensionAgent(extensionTarget)) return { status: "needs-verification", title: "非试点布局端 · 不可合并", instruction: "合成扩展端只用于布局测试，不进入 Codex 验收或合并", branch: null, facts: ["合成扩展端不具备试点验收或合并资格"] };
    if (!targetAgent) return { status: "needs-verification", statusLabel: "身份待核", title: "暂不合并 · 参与者身份待核", instruction: "到 Codex 原会话核对目标分支，合并保持锁定", branch: null };
    const branch = evaluateBranch(targetAgent, data.snapshotAt, true, data.publicProjection === true, data);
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
    const validList = Array.isArray(data.userActions);
    const actions = validList ? data.userActions : [];
    const heading = sectionHeading("需要你处理", "shield-alert", "审批请到 Team up 人工确认窗", validList ? actions.length : "待核");
    heading.querySelector("h2").id = "actions-title";
    section.append(heading);
    if (!validList) {
      section.append(element("p", "empty-state", "事项列表结构待核；不能按空列表处理"));
      root.append(section);
      return;
    }
    if (!actions.length) {
      section.append(element("p", "empty-state", "暂无需要处理的事项"));
      root.append(section);
      return;
    }
    const list = element("div", "action-list");
    actions.forEach((action, index) => {
      action = action && typeof action === "object" && !Array.isArray(action) ? action : { id: null, agentId: null, type: "notice" };
      const identity = normalizeId(action.id);
      const unique = Boolean(identity && actions.filter((item) => item && normalizeId(item.id) === identity).length === 1);
      const cancelAction = action && action.type === "cancel";
      const requestEvent = cancelAction && normalizeId(action.cancelEvidence && action.cancelEvidence.request && action.cancelEvidence.request.eventId);
      const requestUnique = !cancelAction || !requestEvent || actions.filter((item) => item && item.type === "cancel" && normalizeId(item.cancelEvidence && item.cancelEvidence.request && item.cancelEvidence.request.eventId) === requestEvent).length === 1;
      const listComplete = !data.publicProjection || (Array.isArray(data.projectionIssues) && !data.projectionIssues.some((path) => path === "userActions" || path === `userActions[${index}]` || (typeof path === "string" && path.startsWith(`userActions[${index}].`))));
      const evaluated = evaluateAction(action, data, listComplete && unique && requestUnique, !listComplete ? "list" : !unique ? "action" : !requestUnique ? "request" : "none");
      const card = element("article", "action-card");
      const top = element("div", "action-card-top");
      top.append(element("span", "action-number", String(index + 1).padStart(2, "0")), statusBadge(evaluated.status, evaluated.statusLabel));
      const instruction = element("p", "action-instruction");
      instruction.append(icon("arrow-right"), element("span", "", evaluated.instruction));
      const derivedEvidence = evaluated.facts || (evaluated.status === "pending-approval" ? [...action.evidence] : ["当前合并已锁定；原始合并提示不作为操作指引"]);
      if (evaluated.branch) derivedEvidence.push(`当前尝试 ${evaluated.branch.attemptId || "未记录"}`, `最新交回 ${evaluated.branch.latest ? evaluated.branch.latest.id : "未记录"}`, `Codex 验收 ${evaluated.branch.acceptanceLabel}`);
      const details = disclosure("查看依据", [evidenceList(derivedEvidence)]);
      details.dataset.detailKey = `action:${unique ? identity : `@identity-pending-${index}`}:evidence`;
      card.append(top, element("h3", "", `${agentName(action.agentId)} · ${evaluated.title}`), instruction, details);
      list.append(card);
    });
    section.append(list);
    root.append(section);
  }

  function receiptDetails(agent, publicMode = false) {
    const list = element("div", "receipt-list");
    const receipts = Array.isArray(agent.receipts) ? agent.receipts : [];
    receipts.forEach((receipt) => {
      if (!receipt) { list.append(element("p", "receipt-item", "回执内容缺失 · 待核")); return; }
      const item = element("article", "receipt-item");
      const meta = element("div", "receipt-meta");
      const time = element("time", "", `${receipt.id || "回执未编号"} · ${formatTime(receipt.time)}`);
      if (parseTime(receipt.time)) time.dateTime = receipt.time;
      meta.append(time);
      if (receipt.kind === "returned") {
        const hashState = publicMode ? projectedVerificationState(receipt.verification) : evaluateHash(receipt.receiptHash);
        const hash = element("span", `hash-state${hashState === "verified" ? "" : " is-unverified"}`);
        hash.append(icon(hashState === "verified" ? "check" : "scan-search"), element("span", "", hashLabel(hashState)));
        meta.append(hash);
      } else if (receipt.kind === "progress") meta.append(element("span", "hash-state", "进度回执"));
      else meta.append(element("span", "hash-state is-unverified", "回执类型待核"));
      item.append(meta, element("p", "", `${receipt.summary || "摘要未记录"} · 尝试 ${receipt.attemptId || "未记录"}`));
      list.append(item);
    });
    return disclosure(`详细回执 ${receipts.length}`, [list]);
  }

  function artifactDetails(branch, publicMode = false, allowUnchecked = false) {
    const list = element("div", "artifact-list");
    branch.artifacts.forEach((artifact) => {
      if (!artifact) { list.append(element("p", "artifact-item", "工件内容缺失 · 待核")); return; }
      const item = element("div", "artifact-item");
      const row = element("div", "artifact-row");
      row.append(icon("file-text"), element("span", "artifact-name mono", artifact.name || "文件名未记录"), element("span", "artifact-state", branch.artifactState));
      const proof = artifact.verification || {};
      let registered = validHash(artifact.sha256) ? "合成值已记录" : "待核";
      let current = registered;
      let comparison = "非公开合成样例";
      if (publicMode) {
        if (allowUnchecked && isUncheckedVerification(proof)) {
          registered = "已核";
          current = "未重读";
          comparison = "未重读";
        } else {
          registered = proof.registeredStatus === "verified" ? "已核" : proof.registeredStatus === "missing" ? "缺失 · 待核" : "待核";
          current = proof.currentStatus === "verified" ? "已核" : proof.currentStatus === "unreadable" ? "不可读 · 待核" : proof.currentStatus === "missing" ? "缺失 · 待核" : "待核";
          comparison = proof.comparisonStatus === "match" ? "一致" : proof.comparisonStatus === "mismatch" ? "不一致" : "待核";
        }
      }
      item.append(row, element("span", "artifact-hash", `登记摘要：${registered} · 当前实算：${current} · 比较：${comparison}`));
      list.append(item);
    });
    return disclosure(`工件 ${branch.artifacts.length}`, [list]);
  }

  function acceptanceBlock(agent, branch) {
    const box = element("div", `acceptance-box${!isExtensionAgent(agent) && (branch.acceptanceState === "accepted" || branch.acceptanceState === "historical-accepted") ? " is-accepted" : branch.returned ? " is-returned" : ""}`);
    const returnedRow = element("div", "acceptance-row");
    returnedRow.append(element("span", "acceptance-caption", branch.latest ? `Agent 回执 · ${branch.latest.id}` : "Agent 回执"), branch.deliveryState === "returned" ? statusBadge("returned") : branch.deliveryState === "needs-verification" ? statusBadge("needs-verification") : element("strong", "", "尚未交回"));
    const acceptanceRow = element("div", "acceptance-row");
    acceptanceRow.append(element("span", "acceptance-caption", "Codex 验收"), isExtensionAgent(agent) ? element("strong", "", "不适用 · 布局样例") : acceptanceBadge(branch));
    const deliveryTime = branch.deliveryState === "returned" ? `交回 ${formatTime(branch.latest.time)} · 尝试 ${branch.attemptId || "未记录"}` : branch.deliveryState === "needs-verification" ? "交回证据待核，无法确认最新记录" : "当前尝试尚未产生有效交回";
    const acceptanceEvidence = isExtensionAgent(agent) ? "独立布局样例，不进入试点验收或合并" : branch.validAcceptance ? `${branch.validAcceptance.id} · ${formatTime(branch.validAcceptance.acceptedAt)}` : branch.reason;
    box.append(returnedRow, element("p", "acceptance-detail", deliveryTime), element("hr", "acceptance-separator"), acceptanceRow, element("p", "acceptance-detail", acceptanceEvidence));
    return box;
  }

  function renderAgentCard(agent, scope, snapshotAt, participantValid = true, position = 0, publicMode = false, data = null) {
    const evaluatedBranch = evaluateBranch(agent, snapshotAt, participantValid, publicMode, data);
    const branch = isExtensionAgent(agent) && participantValid ? { ...evaluatedBranch, status: evaluatedBranch.status === "blocked" ? "blocked" : "waiting-context", acceptanceState: "not-applicable", acceptanceLabel: "不适用", artifactState: "验收不适用" } : evaluatedBranch;
    const identityKey = participantValid ? encodeURIComponent(normalizeId(agent.id)) : `@identity-pending-${position}`;
    const card = element("article", `card agent-card status-${branch.status}${isExtensionAgent(agent) ? " is-extension" : ""}`);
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
    if (isExtensionAgent(agent)) nameBlock.append(element("div", "extension-label", "合成扩展端 · 非试点"));
    identity.append(mark, nameBlock);
    const headerBadge = isExtensionAgent(agent) && participantValid
      ? statusBadge(branch.status, branch.status === "blocked" ? "阻塞 · 验收不适用" : "验收不适用")
      : statusBadge(branch.status, !participantValid ? "身份待核" : branch.acceptanceState === "historical-accepted" && branch.status === "codex-accepted" ? "历史已验收" : undefined);
    header.append(identity, headerBadge);
    const assignmentData = agent.assignment || {};
    const assignment = element("div", "agent-assignment");
    assignment.append(element("h4", "assignment-title", assignmentData.title || "工作项未记录"), element("p", "assignment-summary", assignmentData.summary || "摘要未记录"), stageLine(assignmentData.stage));
    const receiptTime = element("p", "receipt-time");
    receiptTime.append(icon("receipt-text"), element("span", "", `最近回执 ${formatTime(latestReceiptTime(agent))}`));
    assignment.append(receiptTime, element("p", "next-step", assignmentData.next || "下一步未记录"));
    const subagents = Array.isArray(agent.subagents) ? agent.subagents : [];
    const subagent = element("p", "subagent-line");
    subagent.append(icon("users-round"), element("span", "", `原生子 Agent · ${subagents.map((item) => `${item && item.name ? item.name : "未命名"}（${item && STATUS[item.state] ? STATUS[item.state].label : "状态未知"}）`).join("、") || "无"}`));
    const details = element("div", "agent-details");
    if (Array.isArray(agent.receipts) && agent.receipts.length) {
      const receipts = receiptDetails(agent, publicMode);
      receipts.dataset.detailKey = `${scope}:agent:${identityKey}:receipts`;
      details.append(receipts);
    }
    if (branch.artifacts.length) {
      const artifacts = artifactDetails(branch, publicMode, Boolean(publicMode && isHistoricalUnchecked(data)));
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
    const validList = Array.isArray(data.agents);
    const agents = validList ? data.agents : [];
    const heading = sectionHeading("参与 Agent", "users-round", "", validList ? agents.length : "待核");
    heading.querySelector("h2").id = "agents-title";
    section.append(heading);
    if (!validList) section.append(element("p", "empty-state", "参与者列表结构待核；不能按空库处理"));
    else if (agents.length) {
      const grid = element("div", "agent-grid");
      agents.forEach((agent, index) => {
        const record = agent && typeof agent === "object" && !Array.isArray(agent) ? agent : { id: null, activity: { state: "needs-verification" }, assignment: {}, receipts: [], acceptances: [] };
        const validParticipant = agent === record && (isExtensionAgent(record) ? uniqueLayoutAgent(data, record.id) === record : participantValid(data, record));
        grid.append(renderAgentCard(record, "main", data.snapshotAt, validParticipant, index, data.publicProjection === true, data));
      });
      section.append(grid);
    } else section.append(element("p", "empty-state", "暂无参与 Agent"));
    root.append(section);
  }

  function renderExtensionScenario(data) {
    const root = document.getElementById("extension-scenario");
    const scenario = data.extensionScenario;
    if (!scenario) {
      if (Array.isArray(data.projectionIssues) && data.projectionIssues.includes("extensionScenario")) {
        const section = element("section", "section-block extension-scenario");
        section.append(sectionHeading("扩展场景", "users-round", "独立合成场景"), element("p", "empty-state", "扩展场景结构待核；不能按空场景处理"));
        root.append(section);
      }
      return;
    }
    const section = element("section", "section-block extension-scenario");
    section.setAttribute("aria-labelledby", "extension-title");
    const validRefs = Array.isArray(scenario.participantRefs);
    const validAgents = Array.isArray(scenario.agents);
    const placeholder = () => ({ id: null, name: "参与端", shortName: "?", harness: "其他", role: "结构待核", syntheticExtension: true, activity: { state: "needs-verification" }, assignment: {}, receipts: [], acceptances: [] });
    const participantRefs = validRefs ? scenario.participantRefs : [];
    const normalizedRefs = participantRefs.map(normalizeId);
    const referencedAgents = participantRefs.map((id) => uniqueAgent(data, id));
    const invalidRefs = validRefs && (referencedAgents.some((agent) => !agent) || normalizedRefs.some((id) => !id) || new Set(normalizedRefs).size !== normalizedRefs.length);
    const invalidAgents = validAgents && scenario.agents.some((agent) => !agent || typeof agent !== "object" || Array.isArray(agent));
    const extensionAgents = validAgents ? scenario.agents.map((agent) => agent && typeof agent === "object" && !Array.isArray(agent) ? agent : placeholder()) : [];
    const participants = [...referencedAgents.map((agent) => agent || placeholder()), ...extensionAgents];
    const heading = sectionHeading(scenario.title, "users-round", "独立合成场景 · 非真实试点", participants.length);
    heading.querySelector("h2").id = "extension-title";
    const grid = element("div", "agent-grid extension-grid");
    participants.forEach((agent, index) => {
      const id = normalizeId(agent.id);
      const unique = Boolean(id) && participants.filter((item) => normalizeId(item.id) === id).length === 1 && (isExtensionAgent(agent) || uniqueAgent(data, id) === agent);
      grid.append(renderAgentCard(agent, "layout-04", data.snapshotAt, unique, index, data.publicProjection === true, data));
    });
    section.append(heading, element("p", "section-description", scenario.description));
    if (!validRefs || !validAgents || invalidRefs || invalidAgents) section.append(element("p", "empty-state", "扩展场景列表结构待核；非法成员保留局部提示，不得按合法子集展示"));
    section.append(grid);
    root.append(section);
  }

  function findReceipt(data, agentId, receiptId) {
    const agent = uniqueAgent(data, agentId);
    const receipts = agent && Array.isArray(agent.receipts) ? agent.receipts : [];
    const matches = receipts.filter((receipt) => receipt && validId(receiptId) && normalizeId(receipt.id) === normalizeId(receiptId));
    const receipt = matches.length === 1 ? matches[0] : null;
    return receipt && agent.assignment && branchProjectionComplete(data, agent) && ["progress", "returned"].includes(receipt.kind) && !returnedStateInvalid(receipt) && matchesRecordBranch(agent, receipt) && normalizeId(receipt.attemptId) === normalizeId(agent.assignment.currentAttemptId) && validId(receipt.attemptId) && parseTime(receipt.time) && parseTime(data.snapshotAt) && parseTime(receipt.time) <= parseTime(data.snapshotAt) ? receipt : null;
  }

  function sameMessageBinding(left, right) {
    const keys = ["messageId", "senderAgentId", "senderHostRef", "senderSessionRef", "senderAttemptId", "senderAssignmentId", "recipientAgentId", "recipientHostRef", "recipientSessionRef", "recipientAttemptId", "assignmentId", "dispatchReceiptId", "messageDeliveryReceiptId"];
    return Boolean(left && right && keys.every((key) => validId(left[key]) && normalizeId(left[key]) === normalizeId(right[key])));
  }

  function matchesTransportBinding(message, agent, sender) {
    const binding = message.binding;
    const dispatch = message.dispatchReceipt;
    const received = message.deliveryReceipt;
    if (!binding || !dispatch || !received || !agent || !agent.assignment || !sender || !sender.assignment) return false;
    const eventKeys = ["messageId", "senderAgentId", "senderHostRef", "senderSessionRef", "senderAttemptId", "senderAssignmentId", "recipientAgentId", "recipientHostRef", "recipientSessionRef", "recipientAttemptId", "assignmentId"];
    if (!eventKeys.every((key) => validId(binding[key]) && normalizeId(dispatch[key]) === normalizeId(binding[key]) && normalizeId(received[key]) === normalizeId(binding[key]))) return false;
    return Boolean(
      normalizeId(binding.messageId) === normalizeId(message.id) && normalizeId(binding.senderAgentId) === normalizeId(message.from) &&
      normalizeId(binding.senderAgentId) === normalizeId(sender.id) && validId(sender.hostRef) && normalizeId(binding.senderHostRef) === normalizeId(sender.hostRef) && validId(sender.sessionRef) && normalizeId(binding.senderSessionRef) === normalizeId(sender.sessionRef) &&
      validId(sender.assignment.currentAttemptId) && normalizeId(binding.senderAttemptId) === normalizeId(sender.assignment.currentAttemptId) && validId(sender.assignment.id) && normalizeId(binding.senderAssignmentId) === normalizeId(sender.assignment.id) &&
      normalizeId(binding.recipientAgentId) === normalizeId(message.to) && normalizeId(binding.recipientAgentId) === normalizeId(agent.id) && validId(agent.hostRef) && normalizeId(binding.recipientHostRef) === normalizeId(agent.hostRef) && validId(agent.sessionRef) && normalizeId(binding.recipientSessionRef) === normalizeId(agent.sessionRef) &&
      normalizeId(binding.recipientAttemptId) === normalizeId(agent.assignment.currentAttemptId) && normalizeId(binding.assignmentId) === normalizeId(agent.assignment.id) &&
      validId(dispatch.id) && normalizeId(dispatch.id) === normalizeId(binding.dispatchReceiptId) && validId(received.id) && normalizeId(received.id) === normalizeId(binding.messageDeliveryReceiptId) &&
      normalizeId(dispatch.id) !== normalizeId(received.id) && normalizeId(binding.dispatchReceiptId) !== normalizeId(binding.messageDeliveryReceiptId) &&
      validId(received.dispatchReceiptId) && normalizeId(received.dispatchReceiptId) === normalizeId(dispatch.id) &&
      parseTime(dispatch.time) && parseTime(received.time) && parseTime(message.sentAt) && parseTime(message.acknowledgedAt) && parseTime(dispatch.time).getTime() === parseTime(message.sentAt).getTime() && parseTime(received.time).getTime() === parseTime(message.acknowledgedAt).getTime()
    );
  }

  function matchesMessageBinding(message, agent, sender, delivery) {
    return Boolean(delivery && matchesTransportBinding(message, agent, sender) && sameMessageBinding(message.binding, delivery.messageBinding) && parseTime(delivery.time) && parseTime(delivery.time) >= parseTime(message.acknowledgedAt));
  }

  function uniqueMessage(data, message) {
    const id = normalizeId(message && message.id);
    return Boolean(id && Array.isArray(data.messages) && data.messages.filter((item) => item && normalizeId(item.id) === id).length === 1);
  }

  function transportEventsUnique(data, message) {
    if (!message.dispatchReceipt && !message.deliveryReceipt) return true;
    if (!Array.isArray(data.messages)) return false;
    const ownIds = [message.dispatchReceipt && message.dispatchReceipt.id, message.deliveryReceipt && message.deliveryReceipt.id].map(normalizeId);
    if (ownIds.some((id) => !id) || new Set(ownIds).size !== ownIds.length) return false;
    if (!Array.isArray(data.agents) || !Array.isArray(data.userActions) || !Array.isArray(data.exceptions)) return false;
    if (data.publicProjection && (!Array.isArray(data.projectionIssues) || data.projectionIssues.some((path) => typeof path === "string" && (["agents", "messages", "userActions", "exceptions"].includes(path) || /^agents\[\d+\]\.(?:receipts|acceptances)$/.test(path) || /\.stop\.subtasks$/.test(path))))) return false;
    const stopIds = (stop) => stop && typeof stop === "object" ? [stop.host && stop.host.eventId, ...(Array.isArray(stop.subtasks) ? stop.subtasks.map((item) => item && item.eventId) : []), stop.pendingWritesEvidence && stop.pendingWritesEvidence.eventId] : [];
    const allIds = [
      ...data.messages.flatMap((item) => item && typeof item === "object" ? [item.dispatchReceipt && item.dispatchReceipt.id, item.deliveryReceipt && item.deliveryReceipt.id] : []),
      ...data.agents.flatMap((agent) => agent && typeof agent === "object" ? [...(Array.isArray(agent.receipts) ? agent.receipts.map((item) => item && item.id) : []), ...(Array.isArray(agent.acceptances) ? agent.acceptances.map((item) => item && item.id) : [])] : []),
      ...data.userActions.flatMap((item) => item && item.cancelEvidence ? [item.cancelEvidence.request && item.cancelEvidence.request.eventId, ...stopIds(item.cancelEvidence.stop)] : []),
      ...data.exceptions.flatMap((item) => item ? stopIds(item.stop) : [])
    ].map(normalizeId).filter(Boolean);
    return ownIds.every((id) => allIds.filter((candidate) => candidate === id).length === 1);
  }

  function evaluateMessage(message, data) {
    message = message && typeof message === "object" && !Array.isArray(message) ? message : {};
    const sender = uniqueAgent(data, message.from);
    const identityValid = uniqueMessage(data, message) && transportEventsUnique(data, message) && Boolean(sender) && !isExtensionAgent(sender);
    const sent = parseTime(message.sentAt);
    const received = parseTime(message.acknowledgedAt);
    const snapshot = parseTime(data.snapshotAt);
    const agent = uniqueAgent(data, message.to);
    const delivered = Boolean(identityValid && sent && received && snapshot && sent <= received && received <= snapshot && agent && matchesTransportBinding(message, agent, sender) && (!data.publicProjection || message.state === "delivered"));
    if (!identityValid) return { status: "needs-verification", label: "身份待核", delivered: false, delivery: null, branch: null };
    if (!message.response) return { status: delivered ? "delivered" : "needs-verification", delivered, delivery: null, branch: null };
    if (!agent) return { status: "needs-verification", label: "身份待核", delivered, delivery: null, branch: null };
    const receipts = Array.isArray(agent.receipts) ? agent.receipts : [];
    const matches = receipts.filter((receipt) => receipt && validId(message.response.deliveryReceiptId) && normalizeId(receipt.id) === normalizeId(message.response.deliveryReceiptId) && receipt.kind === "returned");
    const delivery = matches.length === 1 ? matches[0] : null;
    const branch = evaluateBranch(agent, data.snapshotAt, true, data.publicProjection === true, data);
    if (!delivered || !delivery || branch.deliveryState === "needs-verification" || !matchesMessageBinding(message, agent, sender, delivery) || !snapshot || parseTime(delivery.time) > snapshot) return { status: "needs-verification", delivered, delivery: null, branch };
    if (branch.acceptanceState === "verification") return { status: "needs-verification", delivered, delivery, branch };
    if (branch.latest !== delivery) return { status: "waiting-context", label: "待重新验收", delivered, delivery, branch };
    if (isExtensionAgent(agent)) return { status: "waiting-context", label: "验收不适用", delivered, delivery, branch };
    if (branch.acceptanceState === "accepted") return { status: "codex-accepted", delivered, delivery, branch };
    if (branch.acceptanceState === "reaccept") return { status: "waiting-context", label: "待重新验收", delivered, delivery, branch };
    return { status: "returned", delivered, delivery, branch };
  }

  function linkedMessageReceipt(message, data, evaluated, kind) {
    if (!evaluated.delivery) return null;
    const summary = kind === "summary";
    if (summary && evaluated.status !== "codex-accepted") return null;
    const link = summary ? message.codexSummaryReceiptLink : message.receiverReceiptLink;
    const legacyId = summary ? message.codexSummaryReceiptId : message.receiverReceiptId;
    if (!link || !validId(link.receiptId) || (legacyId !== undefined && (!validId(legacyId) || normalizeId(legacyId) !== normalizeId(link.receiptId))) ||
        normalizeId(link.messageId) !== normalizeId(message.id) || normalizeId(link.responseReceiptId) !== normalizeId(evaluated.delivery.id) ||
        !validId(link.sourceRef) || link.sourceVerified !== true || !sameMessageBinding(message.binding, link.messageBinding)) return null;
    const receipt = findReceipt(data, summary ? "codex" : message.from, link.receiptId);
    if (!receipt || receipt.kind !== (summary ? "progress" : "returned") || receipt.sourceVerified !== true || normalizeId(receipt.sourceRef) !== normalizeId(link.sourceRef) || !sameMessageBinding(message.binding, receipt.messageBinding) || !validId(receipt.responseReceiptId) || normalizeId(receipt.responseReceiptId) !== normalizeId(evaluated.delivery.id) || parseTime(receipt.time) < parseTime(evaluated.delivery.time)) return null;
    if (summary) {
      const acceptance = evaluated.branch.validAcceptance;
      if (!acceptance || !validId(receipt.acceptanceId) || normalizeId(receipt.acceptanceId) !== normalizeId(acceptance.id) || normalizeId(link.acceptanceId) !== normalizeId(acceptance.id) || parseTime(receipt.time) < parseTime(acceptance.acceptedAt)) return null;
    }
    return receipt;
  }

  function renderMessage(message, data, position = 0) {
    message = message && typeof message === "object" && !Array.isArray(message) ? message : { id: null, response: null };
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
      const messageAcceptance = evaluated.status === "codex-accepted" ? statusBadge("codex-accepted") : evaluated.status === "waiting-context" ? statusBadge("waiting-context", evaluated.label || "待重新验收") : evaluated.status === "returned" ? statusBadge("waiting-context", "待验收") : statusBadge("needs-verification");
      accepted.append(element("span", "", "Codex 验收"), messageAcceptance);
      evidenceStates.append(returned, accepted);
      const response = element("section", "response-panel");
      const responseHeading = element("div", "response-heading");
      responseHeading.append(icon("send"), element("strong", "", evaluated.delivery ? `${agentName(message.to)} 已交回 · ${formatTime(evaluated.delivery.time)}` : "回复回执待核"));
      response.append(responseHeading, element("p", "response-answer", message.response.answer));
      const responseEvidence = Array.isArray(message.response.evidence) ? message.response.evidence : [];
      responseEvidence.forEach((evidence) => {
        const item = element("article", "response-evidence");
        const acceptanceEvidence = evaluated.status === "codex-accepted" ? evaluated.branch.validAcceptance.id : evaluated.label === "验收不适用" ? "Codex 验收不适用" : evaluated.status === "waiting-context" ? "Codex 待重新验收" : evaluated.status === "returned" ? "Codex 待验收" : "Codex 待核";
        item.append(element("strong", "mono", evidence && evidence.id), element("p", "", evidence && evidence.summary), element("span", "mono", `${message.response.deliveryReceiptId || "回执未记录"} · ${acceptanceEvidence}`));
        response.append(item);
      });
      content.push(response);
    }
    content.unshift(evidenceStates);
    const responseRefs = message.response && Array.isArray(message.response.evidence) ? message.response.evidence.map((item) => item && item.id) : [];
    const refs = [...new Set([message.receiverReceiptId, message.response && message.response.deliveryReceiptId, ...responseRefs, message.codexSummaryReceiptId].filter(Boolean))];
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
    const receiverReceipt = linkedMessageReceipt(message, data, evaluated, "receiver");
    if (receiverReceipt) addStep(`${agentName(message.from)} 已收到证据`, receiverReceipt.time);
    if (evaluated.status === "codex-accepted") addStep("Codex 已验收", evaluated.branch.validAcceptance.acceptedAt);
    const summaryReceipt = receiverReceipt ? linkedMessageReceipt(message, data, evaluated, "summary") : null;
    if (summaryReceipt) addStep("Codex 登记汇总，主任务执行中", summaryReceipt.time, "current");
    content.push(steps);
    const details = disclosure("", content, "card message-card", "message-square-text");
    details.dataset.detailKey = `message:${uniqueMessage(data, message) ? normalizeId(message.id) : `@identity-pending-${position}`}`;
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
    const validList = Array.isArray(data.messages);
    const messages = validList ? data.messages : [];
    const heading = sectionHeading("跨端消息", "message-square-text", "摘要按需展开", validList ? messages.length : "待核");
    heading.querySelector("h2").id = "messages-title";
    section.append(heading);
    if (!validList) section.append(element("p", "empty-state", "消息列表结构待核；不能按空列表处理"));
    else if (messages.length) {
      const list = element("div", "message-list");
      messages.forEach((message, index) => list.append(renderMessage(message, data, index)));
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
    const validList = Array.isArray(data.contractCases);
    const cases = validList ? data.contractCases : [];
    const heading = sectionHeading("契约边界样例", "scan-search", "同一证据判定 · 不属于主任务", validList ? cases.length : "待核");
    heading.querySelector("h2").id = "cases-title";
    section.append(heading);
    if (!validList) section.append(element("p", "empty-state", "边界样例列表结构待核"));
    else if (cases.length) {
      const grid = element("div", "case-grid");
      cases.forEach((testCase, index) => {
        let record = testCase && typeof testCase === "object" && !Array.isArray(testCase) ? testCase : { id: null, title: "边界样例待核" };
        if (!record.agent || typeof record.agent !== "object" || Array.isArray(record.agent)) record = { ...record, agent: { activity: { state: "needs-verification" }, assignment: {}, receipts: [], acceptances: [] } };
        const card = renderContractCase(record, data.snapshotAt);
        const identity = normalizeId(record.id);
        const unique = identity && cases.filter((item) => item && normalizeId(item.id) === identity).length === 1;
        card.querySelectorAll("details").forEach((details) => { details.dataset.detailKey = `case:${unique ? identity : `@identity-pending-${index}`}:artifacts`; });
        grid.append(card);
      });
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

  function evaluateStop(exception, snapshotAt, mode = "timeout", expectedScope = null) {
    const cancelMode = mode === "cancel";
    if (!exception || (cancelMode ? exception.type !== "cancel-stop" : exception.type !== "ack-timeout")) {
      const labels = { "delivery-unknown": "投递结果待核", "message-undelivered": "消息未确认送达", "receipt-hash-mismatch": "回执证据待核", "receipt-error": "异常回执待核", "projection-invalid": "投影结构待核" };
      return { timedOut: false, confirmed: false, valid: false, status: "needs-verification", title: labels[exception && exception.type] || "异常类型待核", stop: exception && exception.stop || {}, stoppedAt: null, isTimeout: false };
    }
    const lastConfirmed = parseTime(exception.lastConfirmedAt);
    const snapshot = parseTime(snapshotAt);
    const threshold = cancelMode ? 0 : Number.isFinite(exception.timeoutAfterSeconds) && exception.timeoutAfterSeconds >= 0 ? exception.timeoutAfterSeconds : null;
    const timedOut = Boolean(lastConfirmed && snapshot && threshold !== null && snapshot - lastConfirmed >= threshold * 1000);
    const stop = exception.stop || {};
    if (stop.state !== "confirmed") return { timedOut, confirmed: false, valid: false, status: timedOut ? "blocked" : "needs-verification", title: timedOut ? "超时，停写待确认" : "超时证据待核", stop, stoppedAt: null };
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
    const scopeKeys = ["hostRef", "sessionRef", "taskId", "attemptId"];
    const scopeMatches = (item) => item && scope && scopeKeys.every((key) => validId(scope[key]) && normalizeId(item[key]) === normalizeId(scope[key]));
    const expectedScopeMatches = cancelMode || Boolean(expectedScope && scope && scopeKeys.every((key) => validId(expectedScope[key]) && normalizeId(scope[key]) === normalizeId(expectedScope[key])));
    const allValid = Boolean(expectedScopeMatches && stop.host && validId(stop.host.eventId) && scopeMatches(stop.host) && parseTime(stop.host.stoppedAt) && Array.isArray(stop.subtasks) && expected &&
      expectedIds.every(Boolean) && new Set(expectedIds).size === expectedIds.length &&
      subtasks.every((item) => item && validId(item.id) && validId(item.eventId) && scopeMatches(item) && parseTime(item.stoppedAt)) && new Set(taskIds).size === taskIds.length &&
      expectedIds.length === taskIds.length && expectedIds.every((id) => taskIds.includes(id)) &&
      new Set(eventIds).size === eventIds.length && events.every((item) => parseTime(item.stoppedAt) >= lastConfirmed && parseTime(item.stoppedAt) <= snapshot) &&
      stopTime && readback && validId(readback.eventId) && scopeMatches(readback) && !eventIds.includes(normalizeId(readback.eventId)) && readback.pendingWrites === 0 && readbackTime && readbackTime >= stopTime && readbackTime <= snapshot);
    const latestEvidence = events.map((item) => parseTime(item.stoppedAt)).filter(Boolean).sort((a, b) => b - a)[0] || null;
    const valid = Boolean(timedOut && allValid && latestEvidence && stopTime.getTime() === latestEvidence.getTime() && stopTime - lastConfirmed >= threshold * 1000);
    return { timedOut, confirmed: true, valid, status: valid ? "blocked" : "needs-verification", title: valid ? "宿主及子任务已确认停写" : "停写证据待核", stop, stoppedAt: valid ? stop.stoppedAt : null, isTimeout: !cancelMode };
  }

  function renderException(exception, data) {
    const snapshotAt = data.snapshotAt;
    const target = uniqueAgent(data, exception.agentId);
    const expectedScope = target && target.assignment && data.task ? { hostRef: target.hostRef, sessionRef: target.sessionRef, taskId: data.task.id, attemptId: target.assignment.currentAttemptId } : null;
    const evaluated = evaluateStop(exception, snapshotAt, "timeout", expectedScope);
    if (exception.historical) evaluated.title = "历史回执待核 · 不影响当前尝试";
    const card = element("article", "exception-card");
    const heading = element("div", "exception-heading");
    heading.append(element("span", "exception-id", `${exception.id || "异常未编号"} · ${agentName(exception.agentId)}`), statusBadge(evaluated.status));
    const summary = exception.historical ? "旧尝试回执状态需在原应用核对；当前尝试的交回与验收独立判定。" : evaluated.isTimeout === false ? "异常归属或回执证据待核；不能推定送达、验收或停写。" : !evaluated.timedOut ? "快照、最后确认时间或超时阈值无效，无法确认超时。" : evaluated.confirmed && !evaluated.valid ? "确认停写证据不完整或时间无效，不能显示已停写。" : exception.summary || "异常摘要未记录";
    card.append(heading, element("h3", "", evaluated.title), element("p", "exception-summary", summary));
    const facts = element("div", "exception-facts");
    const receiptFact = element("div", "exception-fact");
    receiptFact.append(element("span", "", "最近回执"), element("strong", "", formatTime(exception.lastReceiptAt)));
    const elapsed = element("div", "exception-fact");
    elapsed.append(element("span", "", "未确认时长"), element("strong", "", elapsedLabel(exception.lastConfirmedAt, snapshotAt)));
    const stopped = element("div", "exception-fact");
    stopped.append(element("span", "", "停写状态"), element("strong", evaluated.valid && evaluated.confirmed ? "write-stopped" : "", evaluated.valid && evaluated.confirmed ? `宿主及子任务已确认 · ${formatTime(evaluated.stoppedAt)}` : evaluated.confirmed ? "待核 · 证据不完整" : "待确认"));
    facts.append(receiptFact);
    if (evaluated.isTimeout !== false) facts.append(elapsed, stopped);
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
    const validList = Array.isArray(data.exceptions);
    const exceptions = validList ? [...data.exceptions] : [];
    if (!validList) exceptions.push({ id: "EX-AUTO-PROJECTION-LIST", agentId: null, type: "projection-invalid", stop: {}, nextAction: "异常列表缺失或非法；回原应用核对" });
    const historicalReceipt = (agent, receipt) => Boolean(agent && receipt && agent.assignment && normalizeId(receipt.attemptId) && normalizeId(receipt.attemptId) !== normalizeId(agent.assignment.currentAttemptId));
    const historicalKeys = new Set();
    const historicalProjectionKey = (path) => {
      const match = /^agents\[(\d+)\]\.receipts\[(\d+)\]\.(?:state|id|kind|time)$/.exec(path);
      if (!match || !Array.isArray(data.agents)) return "";
      const key = `${match[1]}:${match[2]}`;
      const agent = data.agents[Number(match[1])];
      const receipt = agent && Array.isArray(agent.receipts) ? agent.receipts[Number(match[2])] : null;
      return historicalReceipt(agent, receipt) ? key : "";
    };
    if (data.publicProjection) {
      (data.projectionIssues || []).forEach((path, index) => {
        const historicalKey = historicalProjectionKey(path);
        if (historicalKey && historicalKeys.has(historicalKey)) return;
        if (historicalKey) historicalKeys.add(historicalKey);
        exceptions.push({ id: `EX-AUTO-PROJECTION-${index}`, agentId: null, type: "projection-invalid", stop: {}, historical: Boolean(historicalKey), nextAction: `投影字段 ${path} 缺失或非法；回原应用核对` });
      });
      (Array.isArray(data.messages) ? data.messages : []).forEach((message, index) => {
        const evaluated = evaluateMessage(message, data);
        if (evaluated.status === "needs-verification") exceptions.push({ id: `EX-AUTO-MESSAGE-${index}`, agentId: message && message.to, type: evaluated.delivered ? "receipt-error" : "message-undelivered", summary: "消息、回复回执或验收归属待核。", nextAction: "回原应用核对" });
      });
      const allowUnchecked = isHistoricalUnchecked(data);
      (Array.isArray(data.agents) ? data.agents : []).forEach((agent, agentIndex) => {
        if (!agent || typeof agent !== "object") return;
        const receipts = Array.isArray(agent.receipts) ? agent.receipts : [];
        receipts.forEach((receipt, receiptIndex) => {
          if (historicalReceipt(agent, receipt)) return;
          const uncheckedOk = allowUnchecked && receipt && receipt.kind === "returned" && isUncheckedVerification(receipt.verification) && !returnedStateInvalid(receipt);
          if (!receipt || (receipt.kind === "returned" && (!uncheckedOk && projectedVerificationState(receipt.verification) !== "verified" || returnedStateInvalid(receipt))) || returnedStateInvalid(receipt)) exceptions.push({ id: `EX-AUTO-RECEIPT-${agentIndex}-${receiptIndex}`, agentId: agent.id, type: "receipt-error", nextAction: "回原应用核对" });
        });
      });
    }
    (Array.isArray(data.agents) ? data.agents : []).forEach((agent, agentIndex) => {
      if (!agent || typeof agent !== "object") return;
      (Array.isArray(agent.receipts) ? agent.receipts : []).forEach((receipt, receiptIndex) => {
        if (!historicalReceipt(agent, receipt)) return;
        const kindBad = !["progress", "returned"].includes(receipt.kind);
        const timeBad = !parseTime(receipt.time);
        const key = `${agentIndex}:${receiptIndex}`;
        if ((kindBad || timeBad) && !historicalKeys.has(key)) {
          historicalKeys.add(key);
          exceptions.push({ id: `EX-AUTO-HISTORY-${agentIndex}-${receiptIndex}`, agentId: agent.id, type: "receipt-error", stop: {}, historical: true, summary: "旧尝试回执类型或时间异常；不影响当前尝试。", nextAction: "到原应用核对历史回执；当前验收独立判定" });
        }
      });
    });
    const heading = sectionHeading(data.publicProjection ? "异常提醒" : "异常演示", "alert-triangle", data.publicProjection ? "查看本轮异常与核对进度" : "独立样例，不属于主任务", exceptions.length);
    heading.querySelector("h2").id = "exceptions-title";
    section.append(heading);
    if (exceptions.length) {
      const grid = element("div", "exception-grid");
      exceptions.forEach((exception, index) => {
        const record = exception && typeof exception === "object" && !Array.isArray(exception) ? exception : { id: null, agentId: null, type: "projection-invalid", stop: {} };
        const card = renderException(record, data);
        const identity = normalizeId(record.id);
        const unique = identity && exceptions.filter((item) => item && normalizeId(item.id) === identity).length === 1;
        const details = card.querySelector("details");
        if (details) details.dataset.detailKey = `exception:${unique ? identity : `@identity-pending-${index}`}:evidence`;
        grid.append(card);
      });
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
      const details = [...document.querySelectorAll("#teamup-task-view details")];
      const allOpen = details.length > 0 && details.every((item) => item.open);
      button.dataset.allOpen = String(allOpen);
      button.querySelector("span").textContent = allOpen ? "收起详情" : "展开详情";
    };
    document.addEventListener("toggle", sync, true);
    button.addEventListener("click", () => {
      const details = [...document.querySelectorAll("#teamup-task-view details")];
      const shouldOpen = details.some((item) => !item.open);
      details.forEach((item) => { item.open = shouldOpen; });
      sync();
      announcer.textContent = shouldOpen ? "已展开全部详情" : "已收起全部详情";
    });
    sync();
    return sync;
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
  }

  const view = document.getElementById("teamup-task-view");
  const syncDetails = setupDetailsToggle();

  function showSnapshotError(message) {
    document.querySelector(".synthetic-badge").hidden = false;
    view.querySelector(".fatal-message")?.remove();
    [...view.children].forEach((node) => node.replaceChildren());
    view.prepend(element("p", "fatal-message", message));
    syncDetails();
  }

  function refreshSnapshot() {
    const sample = window.SANYUAN_SAMPLE;
    const versionAllowed = sample && ((sample.contractVersion === "2.2.0" && ["candidate-awaiting-dsh-confirmation", "frozen-awaiting-dsh-confirmation"].includes(sample.contractStatus)) || (sample.contractVersion === "2.0.0" && sample.contractStatus === "frozen-for-dsh-handoff"));
    const nativeSource = sample && sample.source && sample.source.kind === "native-bridge" && sample.synthetic === false && typeof sample.source.connectedToNativeSessions === "boolean" && (sample.source.testFixture !== true || sample.source.connectedToNativeSessions === false);
    const syntheticSource = sample && sample.source && sample.source.kind === "synthetic" && sample.synthetic === true && sample.source.connectedToNativeSessions === false;
    const sourceAllowed = Boolean(nativeSource || syntheticSource) && (sample.source.testFixture === undefined || typeof sample.source.testFixture === "boolean");
    if (!versionAllowed || !sourceAllowed) {
      showSnapshotError("只读快照缺失或契约不兼容，无法展示；请核对版本与来源。");
      return;
    }
    const publicMode = sample.publicProjection === true || sample.source.kind === "native-bridge" || sample.source.origin === "trisession-state";
    const projector = window.SANYUAN_PUBLIC_PROJECTION;
    if (publicMode && (!projector || typeof projector.projectPublicSnapshot !== "function")) {
      showSnapshotError("公开投影组件缺失，无法安全展示快照。");
      return;
    }
    view.querySelectorAll(".fatal-message").forEach((node) => node.remove());
    const open = new Map([...view.querySelectorAll("details[data-detail-key]")]
      .map((details) => [details.dataset.detailKey, details.open]));
    const focus = document.activeElement;
    const focusedDetail = focus?.tagName === "SUMMARY" && view.contains(focus)
      ? focus.closest("details[data-detail-key]")?.dataset.detailKey : null;
    [...view.children].forEach((node) => node.replaceChildren());
    publicProjectionActive = publicMode;
    render(publicMode ? projector.projectPublicSnapshot(sample) : sample);
    view.querySelectorAll("details[data-detail-key]").forEach((details) => {
      if (open.has(details.dataset.detailKey)) details.open = open.get(details.dataset.detailKey);
      if (details.dataset.detailKey === focusedDetail) details.querySelector("summary")?.focus({ preventScroll: true });
    });
    syncDetails();
    guardSourceBadge(sample);
  }

  refreshSnapshot();
  window.addEventListener("teamup:snapshot", refreshSnapshot);
})();
