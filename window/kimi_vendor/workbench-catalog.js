/* Static role catalog and UI display label tables for the Team Up workbench (zero-build, CSP-compliant). */
(function attachWorkbenchCatalog(root) {
  "use strict";

  const freezeTupleList = (items) => Object.freeze(items.map((row) => Object.freeze(row.slice())));
  const freezeTupleMap = (obj) => {
    const out = {};
    for (const [k, v] of Object.entries(obj)) {
      out[k] = Array.isArray(v) ? Object.freeze(v.slice()) : v;
    }
    return Object.freeze(out);
  };

  const roles = freezeTupleList([
    ["codex", "Codex", "C"],
    ["dsh", "DSH", "D"],
    ["opencode", "OpenCode", "O"],
    ["kimiwork", "Kimi Work", "W"],
    ["geminiweb", "Gemini Web", "G"],
    ["kimicode", "Kimi Code", "K"],
    ["antigravity", "Antigravity", "A"],
  ]);

  const optInRoles = freezeTupleMap({
    zcode: ["Z-Code", "Z"],
    codebuddy: ["CodeBuddy", "CB"],
  });

  const pullWorkerRoles = Object.freeze(["kimiwork", "geminiweb"]);
  const pullWorkerRoleSet = new Set(pullWorkerRoles);

  function isPullWorkerRole(r) {
    return pullWorkerRoleSet.has(String(r || "").trim().toLowerCase());
  }

  const modeRoles = Object.freeze([
    "codex",
    "dsh",
    "opencode",
    "kimicode",
    "antigravity",
    "zcode",
    "codebuddy",
  ]);

  const tierLabels = Object.freeze({
    auto: "常规自动 · 关键确认",
    strict: "每步都问我",
    turbo: "尽量自动",
  });

  const bindingStates = Object.freeze({
    verified: "已连接",
    expired: "需重新连接",
    unverified: "待连接",
    unbound: "未连接",
  });

  const sleepStates = freezeTupleMap({
    sleeping: ["待命中", "waiting-context"],
    ready: ["就绪", "pending-receipt"],
    working: ["处理中", "executing"],
  });

  const notificationStates = freezeTupleMap({
    pending_approval: ["等待你确认", "pending-approval"],
    blocked: ["需要你协助", "blocked"],
    completed: ["已全部完成", "codex-accepted"],
  });

  const activityLabels = freezeTupleMap({
    executing: ["正在处理", "executing"],
    working: ["正在处理", "executing"],
    returned: ["已完成改动", "returned"],
    "needs-verification": ["待核验", "needs-verification"],
    blocked: ["需要协助", "blocked"],
    accepted: ["已完成", "accepted"],
    pending: ["待开始", "pending"],
    waiting: ["排队中", "pending"],
    sleeping: ["待命中", "pending"],
    idle: ["空闲", "pending"],
  });

  const reviewVerdictLabels = freezeTupleMap({
    pass: ["审查通过", "is-pass"],
    concern: ["存在关注项", "is-concern"],
    blocker: ["阻断放行", "is-blocker"],
  });

  const opsOverallLabels = freezeTupleMap({
    healthy: ["运行正常", "is-healthy"],
    action_required: ["需处理", "is-action_required"],
    unverified: ["部分待核验", "is-action_required"],
    locked: ["存在占用锁", "is-locked"],
    degraded: ["服务异常", "is-degraded"],
  });

  const opsHostLabels = freezeTupleMap({
    ready: ["就绪", "ok"],
    needs_attention: ["待处理", "warn"],
    missing: ["未配置", "danger"],
    unverified: ["待核验", "muted"],
  });

  const sseEventKinds = Object.freeze([
    "lead_thinking",
    "lead_plan",
    "worker_claimed",
    "worker_progress",
    "worker_blocked",
    "worker_handback",
    "advisor_consult",
    "review_committee",
    "review_blocked",
    "user_followup",
    "mention_delivered",
    "mention_undelivered",
    "decision_confirmed",
    "artifact_accepted",
    "artifact_acceptance_blocked",
    "readback_recorded",
    "controlled_op_readback",
    "lead_summary",
    "workbench_sync",
    "approval_decided",
  ]);

  const catalog = Object.freeze({
    roles,
    optInRoles,
    pullWorkerRoles,
    modeRoles,
    tierLabels,
    bindingStates,
    sleepStates,
    notificationStates,
    activityLabels,
    reviewVerdictLabels,
    opsOverallLabels,
    opsHostLabels,
    sseEventKinds,
    isPullWorkerRole,
  });

  if (root && typeof root === "object") {
    root.TeamUpWorkbenchCatalog = catalog;
  }
  if (typeof module === "object" && module && module.exports) {
    module.exports = catalog;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this));
