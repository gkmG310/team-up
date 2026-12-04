(function (root, factory) {
  "use strict";
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  root.SANYUAN_PUBLIC_PROJECTION = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const AGENT_NAMES = Object.assign(Object.create(null), { codex: "Codex", dsh: "DSH", kimi: "Kimi Code", all: "三端" });
  const bindingKeys = ["messageId", "senderAgentId", "senderHostRef", "senderSessionRef", "senderAttemptId", "senderAssignmentId", "recipientAgentId", "recipientHostRef", "recipientSessionRef", "recipientAttemptId", "assignmentId", "dispatchReceiptId", "messageDeliveryReceiptId", "id", "time"];
  const scopeKeys = ["hostRef", "sessionRef", "taskId", "attemptId"];
  const idKeys = new Set(["id", "attemptId", "currentAttemptId", "assignmentId", "taskId", "receiptId", "responseReceiptId", "acceptanceId", "messageId", "senderAttemptId", "senderAssignmentId", "recipientAttemptId", "dispatchReceiptId", "messageDeliveryReceiptId", "deliveryReceiptId", "receiverReceiptId", "codexSummaryReceiptId", "eventId"]);
  const agentKeys = new Set(["agentId", "targetAgentId", "senderAgentId", "recipientAgentId", "originator", "from", "to"]);
  const aliasKeys = new Map([["sessionRef", "SESSION"], ["hostRef", "HOST"], ["senderHostRef", "HOST"], ["recipientHostRef", "HOST"], ["senderSessionRef", "SESSION"], ["recipientSessionRef", "SESSION"], ["sourceRef", "SOURCE"], ["contentRef", "SOURCE"], ["snapshotId", "SNAPSHOT"]]);
  const booleanKeys = new Set(["synthetic", "testFixture", "connectedToNativeSessions", "sourceVerified", "contentVerified", "syntheticExtension"]);
  const timeKeys = new Set(["snapshotAt", "updatedAt", "time", "acceptedAt", "sentAt", "acknowledgedAt", "lastReceiptAt", "lastConfirmedAt", "stoppedAt", "checkedAt"]);
  const activityStates = ["pending-receipt", "executing", "waiting-context", "pending-approval", "blocked", "needs-verification"];
  const enumRules = {
    kind: [[/^source\.kind$/, ["native-bridge", "synthetic"]], [/\.receipts\[\d+\]\.kind$/, ["progress", "returned"]]],
    origin: [[/^source\.origin$/, ["trisession-state", "synthetic", "offline-fixture"]]],
    contractVersion: [[/^snapshot\.contractVersion$/, ["2.0.0", "2.2.0"]]],
    contractStatus: [[/^snapshot\.contractStatus$/, ["candidate-awaiting-dsh-confirmation", "frozen-awaiting-dsh-confirmation", "frozen-for-codex-review", "frozen-for-dsh-handoff"]]],
    type: [[/^userActions\[\d+\]\.type$/, ["cancel", "merge-approval", "notice"]], [/^exceptions\[\d+\]\.type$/, ["ack-timeout", "delivery-unknown", "message-undelivered", "receipt-hash-mismatch", "receipt-error", "projection-invalid"]]],
    status: [[/^userActions\[\d+\]\.status$/, ["blocked", "needs-verification", "pending", "pending-approval", "waiting-context"]]],
    state: [[/\.activity\.state$/, activityStates], [/^messages\[\d+\]\.state$/, ["delivered"]], [/\.receipts\[\d+\]\.state$/, ["completed"]], [/\.stop\.state$/, ["confirmed", "unknown"]], [/\.cancelEvidence\.request\.state$/, ["confirmed"]]],
    registeredStatus: [[/\.verification\.registeredStatus$/, ["verified", "missing", "unreadable", "unknown", "mismatch"]]],
    currentStatus: [[/\.verification\.currentStatus$/, ["verified", "missing", "unreadable", "unknown", "mismatch"]]],
    comparisonStatus: [[/\.verification\.comparisonStatus$/, ["match", "mismatch", "unknown"]]],
    verificationState: [[/\.acceptances\[\d+\]\.verificationState$/, ["verified", "pending", "needs-verification", "unknown"]]]
  };
  const I = String.raw`\[\d{1,4}\]`;
  const scopeFields = String.raw`(?:hostRef|sessionRef|taskId|attemptId)`;
  const branchBindingFields = String.raw`(?:agentId|hostRef|sessionRef|attemptId|assignmentId)`;
  const verificationFields = String.raw`(?:registeredStatus|currentStatus|comparisonStatus)`;
  const bindingFields = String.raw`(?:messageId|senderAgentId|senderHostRef|senderSessionRef|senderAttemptId|senderAssignmentId|recipientAgentId|recipientHostRef|recipientSessionRef|recipientAttemptId|assignmentId|dispatchReceiptId|messageDeliveryReceiptId|id|time)`;
  const issuePattern = (value) => new RegExp(`^${value}$`);
  const bindingIssue = (prefix) => issuePattern(`${prefix}(?:\\.${bindingFields})?`);
  function agentIssues(prefix) {
    const receiptFields = String.raw`(?:id|attemptId|kind|time|sequence|state|sourceRef|sourceVerified|responseReceiptId|acceptanceId)`;
    const acceptanceFields = String.raw`(?:id|attemptId|receiptId|acceptedAt|verificationState|sourceRef|sourceVerified|contentRef|contentVerified)`;
    const receipts = String.raw`receipts(?:${I}(?:\.(?:${receiptFields}|branchBinding(?:\.${branchBindingFields})?|verification(?:\.${verificationFields})?|messageBinding(?:\.${bindingFields})?|artifacts(?:${I}(?:\.(?:id|verification(?:\.${verificationFields})?))?)?))?)?`;
    const acceptances = String.raw`acceptances(?:${I}(?:\.(?:${acceptanceFields}|branchBinding(?:\.${branchBindingFields})?|artifactIds(?:${I})?))?)?`;
    return [
      issuePattern(`${prefix}${I}`),
      issuePattern(`${prefix}${I}\\.(?:id|sessionRef|hostRef|syntheticExtension|harness)`),
      issuePattern(`${prefix}${I}\\.activity(?:\\.state)?`),
      issuePattern(`${prefix}${I}\\.assignment(?:\\.(?:id|currentAttemptId))?`),
      issuePattern(`${prefix}${I}\\.${receipts}`),
      issuePattern(`${prefix}${I}\\.${acceptances}`)
    ];
  }
  function stopIssues(prefix) {
    return issuePattern(`${prefix}(?:\\.(?:state|stoppedAt|scope(?:\\.${scopeFields})?|host(?:\\.(?:eventId|stoppedAt|${scopeFields}))?|expectedSubtaskIds(?:${I})?|subtasks(?:${I}(?:\\.(?:id|eventId|stoppedAt|${scopeFields}))?)?|pendingWritesEvidence(?:\\.(?:eventId|checkedAt|pendingWrites|${scopeFields}))?))?`);
  }
  function evidenceLinkIssues(prefix) {
    return issuePattern(`${prefix}(?:\\.(?:receiptId|messageId|responseReceiptId|acceptanceId|sourceRef|sourceVerified|messageBinding(?:\\.${bindingFields})?))?`);
  }
  const issuePatterns = [
    issuePattern(String.raw`snapshot\.(?:contractVersion|contractStatus|synthetic|snapshotAt)`),
    issuePattern(String.raw`task(?:\.(?:id|round|originator|updatedAt))?`),
    issuePattern(String.raw`source(?:\.(?:kind|origin|snapshotId|testFixture|connectedToNativeSessions))?`),
    issuePattern("agents"), ...agentIssues("agents"),
    issuePattern("userActions"), issuePattern(`userActions${I}`), issuePattern(String.raw`userActions${I}\.(?:id|agentId|type|status)`),
    issuePattern(String.raw`userActions${I}\.branch(?:\.(?:agentId|receiptId))?`),
    issuePattern(String.raw`userActions${I}\.cancelEvidence(?:\.targetAgentId)?`),
    issuePattern(String.raw`userActions${I}\.cancelEvidence\.request(?:\.(?:eventId|time|state|sourceRef|sourceVerified|hostRef|sessionRef|taskId|attemptId))?`),
    stopIssues(`userActions${I}\\.cancelEvidence\\.stop`),
    issuePattern("messages"), issuePattern(`messages${I}`), issuePattern(String.raw`messages${I}\.(?:id|from|to|sentAt|acknowledgedAt|state|receiverReceiptId|codexSummaryReceiptId)`),
    bindingIssue(`messages${I}\\.binding`), bindingIssue(`messages${I}\\.dispatchReceipt`), bindingIssue(`messages${I}\\.deliveryReceipt`),
    evidenceLinkIssues(`messages${I}\\.receiverReceiptLink`), evidenceLinkIssues(`messages${I}\\.codexSummaryReceiptLink`),
    issuePattern(String.raw`messages${I}\.response(?:\.deliveryReceiptId)?`),
    issuePattern("exceptions"), issuePattern(`exceptions${I}`), issuePattern(String.raw`exceptions${I}\.(?:id|agentId|type|lastReceiptAt|lastConfirmedAt|timeoutAfterSeconds)`), stopIssues(`exceptions${I}\\.stop`),
    issuePattern("contractCases"), issuePattern(`contractCases${I}`), issuePattern(String.raw`contractCases${I}\.id`), ...agentIssues(`contractCases${I}\\.agent`),
    issuePattern(String.raw`extensionScenario(?:\.id)?`), issuePattern(`extensionScenario\\.participantRefs(?:${I})?`), issuePattern("extensionScenario\\.agents"), ...agentIssues("extensionScenario\\.agents")
  ];
  function validIssuePath(path, raw) {
    if (path === "projectionIssues") return true;
    if (typeof path !== "string" || path.length > 300 || /[0-9a-f]{64}/i.test(path) || !issuePatterns.some((pattern) => pattern.test(path))) return false;
    const tokens = path.replace(/\[(\d+)\]/g, ".$1").split(".");
    if (tokens[0] === "snapshot") tokens.shift();
    let node = raw;
    for (let index = 0; index < tokens.length; index += 1) {
      const token = tokens[index];
      if (/^\d+$/.test(token)) {
        const position = Number(token);
        if (!Array.isArray(node) || position >= node.length) return false;
        node = node[position];
      } else {
        if (!node || typeof node !== "object" || Array.isArray(node)) return false;
        if (index < tokens.length - 1) {
          if (!Object.prototype.hasOwnProperty.call(node, token)) return false;
          node = node[token];
        }
      }
    }
    return true;
  }
  const isObject = (value) => Boolean(value && typeof value === "object" && !Array.isArray(value));
  const normalizeId = (value) => typeof value === "string" ? value.normalize("NFKC").trim() : "";

  function canonicalEvidence(value, depth = 0) {
    if (depth > 32) return null;
    if (value === null || typeof value !== "object") return JSON.stringify(value);
    const keys = Array.isArray(value) ? value.map((_, index) => index) : Object.keys(value).sort();
    if (keys.length > 10000) return null;
    const parts = keys.map((key) => canonicalEvidence(value[key], depth + 1));
    if (parts.some((part) => part === null || part === undefined)) return null;
    return Array.isArray(value) ? `[${parts.join(",")}]` : `{${keys.map((key, index) => `${JSON.stringify(key)}:${parts[index]}`).join(",")}}`;
  }

  function validTime(value) {
    if (typeof value !== "string") return false;
    const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,3})?(Z|[+-](\d{2}):(\d{2}))$/.exec(value);
    if (!match) return false;
    const [, year, month, day, hour, minute, second, zone, zoneHour, zoneMinute] = match;
    const days = new Date(Date.UTC(Number(year), Number(month), 0)).getUTCDate();
    if (+month < 1 || +month > 12 || +day < 1 || +day > days || +hour > 23 || +minute > 59 || +second > 59 ||
        (zone !== "Z" && (+zoneHour > 14 || +zoneMinute > 59 || (+zoneHour === 14 && +zoneMinute !== 0)))) return false;
    return !Number.isNaN(new Date(value).getTime());
  }

  function validScalar(key, value, path) {
    if (booleanKeys.has(key)) return typeof value === "boolean";
    if (timeKeys.has(key)) return validTime(value);
    if (key === "round") return Number.isInteger(value) && value > 0;
    if (key === "sequence" || key === "pendingWrites") return Number.isInteger(value) && value >= 0;
    if (key === "timeoutAfterSeconds") return typeof value === "number" && Number.isFinite(value) && value >= 0;
    if (Object.prototype.hasOwnProperty.call(enumRules, key)) {
      const rule = enumRules[key].find(([pattern]) => pattern.test(path));
      return Boolean(rule && typeof value === "string" && rule[1].includes(value));
    }
    return false;
  }

  function projectPublicSnapshot(raw) {
    const issues = [];
    const aliases = new Map();
    const aliasCounts = new Map();
    const issue = (path) => { if (!issues.includes(path)) issues.push(path); };
    if (Array.isArray(raw && raw.projectionIssues)) {
      raw.projectionIssues.forEach((path) => {
        if (validIssuePath(path, raw)) issue(path);
        else issue("projectionIssues");
      });
    } else if (raw && Object.prototype.hasOwnProperty.call(raw, "projectionIssues")) issue("projectionIssues");

    const publicId = (value, path) => {
      const id = normalizeId(value);
      if (!id || id.length > 160 || /[\u0000-\u001f\u007f]/.test(id) || /[0-9a-f]{64}/i.test(id) || /[\\/]/.test(id) || /^[A-Za-z]:/.test(id)) {
        issue(path);
        return null;
      }
      return id;
    };
    const alias = (value, prefix, path) => {
      const id = publicId(value, path);
      if (!id) return null;
      const key = `${prefix}\u0000${id}`;
      if (!aliases.has(key)) {
        const next = (aliasCounts.get(prefix) || 0) + 1;
        aliasCounts.set(prefix, next);
        aliases.set(key, `${prefix}-${next}`);
      }
      return aliases.get(key);
    };
    const agentRef = (value, path) => {
      const id = publicId(value, path);
      if (!id) return null;
      return ["codex", "dsh", "kimi", "all"].includes(id) ? id : alias(id, "AGENT", path);
    };
    const pick = (source, keys, path = "value") => {
      const result = {};
      if (!isObject(source)) {
        if (source !== undefined) issue(path);
        return result;
      }
      for (const key of keys) {
        if (!Object.prototype.hasOwnProperty.call(source, key)) continue;
        const value = source[key];
        const fieldPath = `${path}.${key}`;
        if (aliasKeys.has(key)) result[key] = alias(value, aliasKeys.get(key), fieldPath);
        else if (agentKeys.has(key)) result[key] = agentRef(value, fieldPath);
        else if (idKeys.has(key)) result[key] = alias(value, "REF", fieldPath);
        else if (key === "state" && value === null && /\.receipts\[\d+\]$/.test(path)) result[key] = null;
        else if (validScalar(key, value, fieldPath)) result[key] = value;
        else {
          issue(fieldPath);
          if (key === "syntheticExtension") result[key] = true;
        }
      }
      return result;
    };
    const binding = (value, path = "binding") => pick(value, bindingKeys, path);
    const verification = (value, path) => pick(value, ["registeredStatus", "currentStatus", "comparisonStatus"], path);
    const boundedList = (value, path) => {
      if (!Array.isArray(value)) return null;
      if (value.length > 10000) issue(path);
      return value.slice(0, 10000);
    };
    const idList = (value, path) => {
      const list = boundedList(value, path);
      if (!list) { issue(path); return null; }
      return list.map((id, index) => alias(id, "REF", `${path}[${index}]`));
    };
    const nestedList = (value, path, mapper) => {
      const list = boundedList(value, path);
      if (!list) { issue(path); return null; }
      return list.map((item, index) => {
        if (!isObject(item)) { issue(`${path}[${index}]`); return null; }
        return mapper(item, index);
      });
    };
    const topList = (value, path, mapper) => {
      const list = boundedList(value, path);
      if (!list) { issue(path); return []; }
      return list.map((item, index) => {
        if (!isObject(item)) { issue(`${path}[${index}]`); return null; }
        return mapper(item, index);
      });
    };
    const stop = (value, path) => {
      const result = pick(value, ["state", "stoppedAt"], path);
      result.scope = pick(value && value.scope, scopeKeys, `${path}.scope`);
      result.host = pick(value && value.host, ["eventId", "stoppedAt", ...scopeKeys], `${path}.host`);
      if (Array.isArray(value && value.expectedSubtaskIds)) result.expectedSubtaskIds = idList(value.expectedSubtaskIds, `${path}.expectedSubtaskIds`);
      else if (value && Object.prototype.hasOwnProperty.call(value, "expectedSubtaskIds")) issue(`${path}.expectedSubtaskIds`);
      if (Array.isArray(value && value.subtasks)) result.subtasks = nestedList(value.subtasks, `${path}.subtasks`, (item, index) => pick(item, ["id", "eventId", "stoppedAt", ...scopeKeys], `${path}.subtasks[${index}]`));
      else if (value && Object.prototype.hasOwnProperty.call(value, "subtasks")) { issue(`${path}.subtasks`); result.subtasks = null; }
      result.pendingWritesEvidence = pick(value && value.pendingWritesEvidence, ["eventId", "checkedAt", "pendingWrites", ...scopeKeys], `${path}.pendingWritesEvidence`);
      return result;
    };
    const receipt = (value, path) => {
      const result = pick(value, ["id", "attemptId", "kind", "time", "sequence", "state", "sourceRef", "sourceVerified", "responseReceiptId", "acceptanceId"], path);
      if (!["progress", "returned"].includes(result.kind)) { issue(`${path}.kind`); result.kind = "invalid"; }
      if (result.kind === "returned" && value.state !== undefined && value.state !== null && value.state !== "completed") { issue(`${path}.state`); result.state = "needs-verification"; }
      result.summary = "回执状态已投影；原文不展示";
      result.verification = verification(value.verification, `${path}.verification`);
      result.branchBinding = pick(value.branchBinding, ["agentId", "hostRef", "sessionRef", "attemptId", "assignmentId"], `${path}.branchBinding`);
      result.messageBinding = binding(value.messageBinding, `${path}.messageBinding`);
      result.artifacts = result.kind === "progress"
        ? []
        : nestedList(value.artifacts, `${path}.artifacts`, (artifact, index) => ({
            id: alias(artifact.id, "REF", `${path}.artifacts[${index}].id`),
            name: "工件（名称不展示）",
            verification: verification(artifact.verification, `${path}.artifacts[${index}].verification`)
          }));
      return result;
    };
    const acceptance = (value, path) => {
      const result = pick(value, ["id", "attemptId", "receiptId", "acceptedAt", "verificationState", "sourceRef", "sourceVerified", "contentRef", "contentVerified"], path);
      if (isObject(value && value.verification)) result.verification = verification(value.verification, `${path}.verification`);
      result.branchBinding = pick(value.branchBinding, ["agentId", "hostRef", "sessionRef", "attemptId", "assignmentId"], `${path}.branchBinding`);
      result.artifactIds = idList(value.artifactIds, `${path}.artifactIds`);
      return result;
    };
    const evidenceLink = (value, path) => ({
      ...pick(value, ["receiptId", "messageId", "responseReceiptId", "acceptanceId", "sourceRef", "sourceVerified"], path),
      messageBinding: binding(value && value.messageBinding, `${path}.messageBinding`)
    });
    const projectAgent = (agent, index, path) => {
      const result = pick(agent, ["sessionRef", "hostRef", "syntheticExtension"], path);
      if (agent.executionMode === "cli" || agent.executionMode === "desktop") {
        result.executionMode = agent.executionMode;
      }
      result.id = agentRef(agent.id, `${path}.id`);
      result.sessionTitle = "原会话（标题不展示）";
      result.name = Object.prototype.hasOwnProperty.call(AGENT_NAMES, result.id) ? AGENT_NAMES[result.id] : "参与端";
      result.shortName = result.name.slice(0, 1);
      const validHarnesses = ["codex", "dsh", "kimi-code", "kimi", "synthetic-extension", "其他"];
      result.harness = validHarnesses.includes(agent.harness) ? agent.harness : "其他";
      if (Object.prototype.hasOwnProperty.call(agent, "harness") && !validHarnesses.includes(agent.harness)) issue(`${path}.harness`);
      result.role = "任务职责由投影提供";
      result.activity = pick(agent.activity, ["state"], `${path}.activity`);
      result.assignment = { ...pick(agent.assignment, ["id", "currentAttemptId"], `${path}.assignment`), title: "原会话分支", stage: {}, summary: "只读状态投影；原文不展示。", next: "回原应用核对" };
      // 历史坏回执保留为脱敏历史异常；当前尝试的坏字段仍由 issue 阻断。
      result.receipts = nestedList(agent.receipts, `${path}.receipts`, (item, itemIndex) => receipt(item, `${path}.receipts[${itemIndex}]`));
      if (Array.isArray(agent.acceptances)) {
        const seen = new Map();
        for (const item of agent.acceptances.slice(0, 10000)) {
          if (!isObject(item) || !normalizeId(item.id)) continue;
          const id = normalizeId(item.id);
          const content = canonicalEvidence(item);
          if (seen.has(id) && (!content || !seen.get(id) || seen.get(id) !== content)) issue(`${path}.acceptances`);
          else if (!seen.has(id)) seen.set(id, content);
        }
      }
      result.acceptances = nestedList(agent.acceptances, `${path}.acceptances`, (item, itemIndex) => acceptance(item, `${path}.acceptances[${itemIndex}]`));
      result.subagents = [];
      return result;
    };
    const agents = topList(raw && raw.agents, "agents", (agent, index) => projectAgent(agent, index, `agents[${index}]`), () => ({ id: null, name: "参与端", shortName: "?", harness: "其他", role: "身份待核", activity: { state: "needs-verification" }, assignment: {}, receipts: null, acceptances: null, subagents: [] }));
    const actions = topList(raw && raw.userActions, "userActions", (item, index) => {
      const path = `userActions[${index}]`;
      let cancelEvidence;
      if (Object.prototype.hasOwnProperty.call(item, "cancelEvidence")) {
        if (isObject(item.cancelEvidence)) cancelEvidence = {
          targetAgentId: Object.prototype.hasOwnProperty.call(item.cancelEvidence, "targetAgentId") ? agentRef(item.cancelEvidence.targetAgentId, `${path}.cancelEvidence.targetAgentId`) : undefined,
          request: pick(item.cancelEvidence.request, ["eventId", "time", "state", "sourceRef", "sourceVerified", ...scopeKeys], `${path}.cancelEvidence.request`),
          stop: stop(item.cancelEvidence.stop, `${path}.cancelEvidence.stop`)
        };
        else { issue(`${path}.cancelEvidence`); cancelEvidence = null; }
      }
      return {
        ...pick(item, ["id", "agentId", "type", "status"], path),
        type: item.type === "cancel" ? "cancel" : item.type === "merge-approval" ? "merge-approval" : "notice",
        branch: pick(item.branch, ["agentId", "receiptId"], `${path}.branch`),
        cancelEvidence,
        evidence: [],
        title: "原应用待处理",
        instruction: "到原应用核对；看板不执行写操作"
      };
    }, (index) => ({ id: `INVALID-ACTION-${index}`, agentId: null, type: "notice", status: "needs-verification", branch: null, evidence: [] }));
    const messages = topList(raw && raw.messages, "messages", (item, index) => {
      const path = `messages[${index}]`;
      let response = null;
      if (item.response !== null && item.response !== undefined) {
        if (isObject(item.response)) response = { ...pick(item.response, ["deliveryReceiptId"], `${path}.response`), answer: "回复正文不在看板展示。", evidence: [] };
        else issue(`${path}.response`);
      }
      return {
        ...pick(item, ["id", "from", "to", "sentAt", "acknowledgedAt", "state", "receiverReceiptId", "codexSummaryReceiptId"], path),
        title: "消息（正文不展示）",
        question: "消息正文不在看板展示。",
        contextSummary: "",
        binding: binding(item.binding, `${path}.binding`),
        dispatchReceipt: binding(item.dispatchReceipt, `${path}.dispatchReceipt`),
        deliveryReceipt: binding(item.deliveryReceipt, `${path}.deliveryReceipt`),
        receiverReceiptLink: evidenceLink(item.receiverReceiptLink, `${path}.receiverReceiptLink`),
        codexSummaryReceiptLink: evidenceLink(item.codexSummaryReceiptLink, `${path}.codexSummaryReceiptLink`),
        response
      };
    }, (index) => ({ id: `INVALID-MESSAGE-${index}`, from: null, to: null, sentAt: null, acknowledgedAt: null, response: null }));
    const exceptions = topList(raw && raw.exceptions, "exceptions", (item, index) => ({
      ...pick(item, ["id", "agentId", "type", "lastReceiptAt", "lastConfirmedAt", "timeoutAfterSeconds"], `exceptions[${index}]`),
      stop: stop(item.stop, `exceptions[${index}].stop`),
      summary: "异常详情在原应用核对。",
      nextAction: "回原应用核对；看板不执行写操作"
    }), (index) => ({ id: `INVALID-EXCEPTION-${index}`, agentId: null, type: "projection-invalid", stop: {}, nextAction: "回原应用核对" }));
    const SAFE_STAGE_LABELS = new Set([
      "未开始", "待接收", "进行中", "等待上下文", "待审批", "已交回",
      "阻塞待处理", "已暂停派工", "待核", "已验收", "已验收 · 当前待核", "已取消"
    ]);
    const SAFE_HISTORY_CURRENT = new Set(["accepted", "not_checked", "needs_verification", "pending"]);
    const SAFE_HISTORY_GAPS = new Set([
      "工件缺失或摘要不一致", "历史交回或验收关联待核", "证据文件不可读或校验失败", "历史汇总读取失败"
    ]);
    let task = null;
    if (raw && raw.task !== null) {
      if (isObject(raw.task)) {
        const rawStage = isObject(raw.task.stage) ? raw.task.stage : null;
        const projectedStage = {};
        if (rawStage) {
          if (Number.isInteger(rawStage.total) && rawStage.total > 0 && rawStage.total <= 20) projectedStage.total = rawStage.total;
          if (Number.isInteger(rawStage.current) && rawStage.current > 0 && rawStage.current <= 20) projectedStage.current = rawStage.current;
          if (typeof rawStage.label === "string" && SAFE_STAGE_LABELS.has(rawStage.label)) projectedStage.label = rawStage.label;
        }
        task = { ...pick(raw.task, ["id", "round", "originator", "updatedAt"], "task"), title: "原会话任务（标题不展示）", goal: "只读状态投影", stage: projectedStage };
        if (isObject(raw.task.historyVerification)) {
          const hv = raw.task.historyVerification;
          task.historyVerification = {
            historicalAccepted: hv.historicalAccepted === true,
            current: SAFE_HISTORY_CURRENT.has(hv.current) ? hv.current : "pending",
            gaps: Array.isArray(hv.gaps)
              ? hv.gaps.slice(0, 8).map((g) => (typeof g === "string" && SAFE_HISTORY_GAPS.has(g) ? g : "历史验收核验待核"))
              : [],
            receiptRequired: hv.receiptRequired === true,
            collectReady: hv.collectReady === true
          };
        }
      }
      else issue("task");
    }
    const source = pick(raw && raw.source, ["kind", "origin", "snapshotId", "testFixture", "connectedToNativeSessions"], "source");
    const result = {
      ...pick(raw, ["contractVersion", "contractStatus", "synthetic", "snapshotAt"], "snapshot"),
      source,
      task,
      agents,
      userActions: actions,
      messages,
      exceptions,
      contractCases: [],
      projectionIssues: issues,
      publicProjection: true
    };
    if (Array.isArray(raw && raw.contractCases)) {
      result.contractCases = boundedList(raw.contractCases, "contractCases").map((item, index) => {
        const path = `contractCases[${index}]`;
        if (!isObject(item) || !isObject(item.agent)) { issue(path); return null; }
        return { ...pick(item, ["id"], path), title: "契约边界样例", description: "边界说明不在公开投影展示。", agent: projectAgent(item.agent, 0, `${path}.agent`) };
      });
    } else if (raw && Object.prototype.hasOwnProperty.call(raw, "contractCases")) issue("contractCases");
    if (raw && Object.prototype.hasOwnProperty.call(raw, "extensionScenario") && raw.extensionScenario === null) result.extensionScenario = null;
    if (raw && raw.extensionScenario !== undefined && raw.extensionScenario !== null) {
      if (isObject(raw.extensionScenario)) {
        const extension = raw.extensionScenario;
        const validRefs = Array.isArray(extension.participantRefs);
        const validAgents = Array.isArray(extension.agents);
        const mainAgentIds = new Set(agents.map((agent) => agent && agent.id).filter(Boolean));
        const seenRefs = new Set();
        result.extensionScenario = {
          id: alias(extension.id, "REF", "extensionScenario.id"),
          title: "四卡布局样例",
          description: "独立合成场景，用于验证更多参与者；真实试点仍只有三端。",
          participantRefs: validRefs ? boundedList(extension.participantRefs, "extensionScenario.participantRefs").map((id, index) => {
            const path = `extensionScenario.participantRefs[${index}]`;
            const ref = agentRef(id, path);
            const identity = normalizeId(id);
            if (!ref || !mainAgentIds.has(ref) || seenRefs.has(identity)) issue(path);
            seenRefs.add(identity);
            return ref;
          }) : null,
          agents: validAgents ? boundedList(extension.agents, "extensionScenario.agents").map((agent, index) => {
            if (!isObject(agent)) { issue(`extensionScenario.agents[${index}]`); return null; }
            return projectAgent(agent, index, `extensionScenario.agents[${index}]`);
          }) : null
        };
        if (!validRefs) issue("extensionScenario.participantRefs");
        if (!validAgents) issue("extensionScenario.agents");
      } else { issue("extensionScenario"); result.extensionScenario = null; }
    }
    return result;
  }

  return { projectPublicSnapshot };
});
