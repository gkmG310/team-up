(() => {
  const roleCode = { codex: "CDX", antigravity: "AG", opencode: "OPC", dsh: "DSH", kimicode: "KC", kimiwork: "KW", zcode: "ZC" };
  const agent = (role, column, status, attempt, verification, artifactCount, online = true) => ({
    role, column, status, attempt, online, verification, artifactCount,
    changes: Array.from({ length: artifactCount }, (_, index) => ({
      ref: `ART-${roleCode[role]}-${String(index + 1).padStart(2, "0")}`,
      evidenceRef: `EVD-${roleCode[role]}-${String(index + 1).padStart(2, "0")}`,
      sessionRef: `MSK-${roleCode[role]}-A${attempt}`,
      verification: index === 0 ? verification : "match",
    })),
  });
  const message = (id, from, to, state, time) => ({ id, from, to, state, time });
  const baseAgents = [
    agent("codex", "executing", "执行中", 3, "match", 2),
    agent("antigravity", "executing", "执行中", 2, "unknown", 1),
    agent("opencode", "executing", "执行中", 1, "match", 3),
    agent("dsh", "needs", "已暂停", 2, "unknown", 2, false),
    agent("kimicode", "returned", "已交回", 4, "match", 2),
    agent("kimiwork", "executing", "执行中", 1, "match", 1),
    agent("zcode", "pending", "计划待确认", 1, "unknown", 1),
  ];
  const baseMessages = [
    message("Q-014", "dsh", "kimicode", "returned", "14:32"),
    message("Q-015", "kimicode", "dsh", "delivered", "14:33"),
    message("Q-016", "codex", "antigravity", "delivered", "14:34"),
    message("Q-017", "opencode", "kimiwork", "executing", "14:35"),
  ];
  const clone = (value) => JSON.parse(JSON.stringify(value));
  const base = {
    taskId: "T-SYN-TEAMUP-01",
    source: "synthetic",
    controlRole: "codex",
    finalAcceptor: "codex",
    health: { online: true },
    agents: baseAgents,
    messages: baseMessages,
    controlFeed: [
      { from: "user", text: "收拢当前 Worker 交付状态。" },
      { from: "controller", text: "Kimi Code 已交回；Z-Code 计划待确认；DSH 暂停。" },
    ],
    needs: [
      { kind: "plan_unconfirmed", severity: "critical", taskId: "T-SYN-TEAMUP-01", reasonCategory: "synthetic-plan", role: "zcode", summary: "计划尚未确认", action: "confirm_plan" },
      { kind: "paused", severity: "high", taskId: "T-SYN-TEAMUP-01", reasonCategory: "synthetic-pause", role: "dsh", summary: "停写已确认，等待恢复核对", action: "verify_and_resume" },
    ],
  };

  window.TEAMUP_SCENARIOS = {
    execution: clone(base),
    rotation: {
      ...clone(base),
      controlRole: "antigravity",
      agents: baseAgents.map((item) => item.role === "codex" ? { ...item, column: "returned", status: "待终验" } : clone(item)),
      needs: [{ kind: "awaiting_codex_acceptance", severity: "high", taskId: "T-SYN-TEAMUP-01", reasonCategory: "synthetic-acceptance", role: "kimicode", summary: "交回已齐，等待 Codex 终验", action: "accept_task" }],
    },
    paused: {
      ...clone(base),
      health: { online: false },
      needs: [{ kind: "paused", severity: "high", taskId: "T-SYN-TEAMUP-01", reasonCategory: "synthetic-pause", role: "dsh", summary: "停写已确认，等待恢复核对", action: "verify_and_resume" }],
    },
    clear: {
      ...clone(base),
      agents: baseAgents.map((item) => item.role === "dsh" ? { ...item, column: "executing", status: "执行中", online: true } : item.role === "zcode" ? { ...item, column: "executing", status: "执行中" } : clone(item)),
      needs: [],
    },
  };
})();
