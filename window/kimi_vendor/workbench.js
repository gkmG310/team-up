(() => {
  "use strict";
  const roles = [
    ["codex", "Codex"], ["dsh", "DSH"], ["opencode", "OpenCode"], ["kimiwork", "Kimi Work"],
    ["kimicode", "Kimi Code"], ["antigravity", "Antigravity"],
  ];
  const modes = { strict: "严格审查", default: "默认", auto: "Auto", turbo: "Turbo 极速" };
  const bindingStates = { verified: "已验证", expired: "验证过期", unverified: "待验证", unbound: "未绑定" };
  const sleepStates = {
    sleeping: ["休眠中", "waiting-context"],
    ready: ["待唤醒", "pending-receipt"],
    working: ["运行中", "executing"],
  };
  const hookStates = {
    pending: ["钩子待验证", "needs-verification"],
    passed: ["钩子通过", "codex-accepted"],
    failed: ["钩子失败", "blocked"],
    skipped: ["钩子已跳过", "pending-receipt"],
  };
  const notificationStates = {
    pending_approval: ["待人工审批", "pending-approval"],
    blocked: ["任务受阻", "blocked"],
    completed: ["任务完成", "codex-accepted"],
  };
  const board = document.getElementById("teamup-workbench");
  if (!board) return;
  board.hidden = false;
  const form = document.getElementById("teamup-draft");
  const action = form.querySelector("button[type=submit]");
  const status = document.getElementById("draft-status");
  const title = document.getElementById("draft-title");
  const scope = document.getElementById("draft-scope");
  const preview = document.getElementById("draft-preview");
  const message = document.getElementById("draft-message");
  const suggest = document.getElementById("draft-suggest");
  const reply = document.getElementById("draft-reply");
  const diffRole = document.getElementById("diff-role");
  const diffLoad = document.getElementById("diff-load");
  const diffStatus = document.getElementById("diff-status");
  const diffResults = document.getElementById("diff-results");
  const notification = document.getElementById("teamup-notification");
  const fields = new Map();
  const policy = document.createElement("span");
  policy.className = "status-badge status-awaiting-approval";
  policy.hidden = true;
  document.querySelector(".header-actions").prepend(policy);
  let requestId = "";
  let previousBody = "";
  let pending = false;
  let submitting = false;
  let suggesting = false;
  let shownTask = "";
  let shownRoles = "";
  let shownAttempts = new Map();
  let diffSequence = 0;

  const node = (tag, text, className) => {
    const item = document.createElement(tag);
    item.textContent = text;
    if (className) item.className = className;
    return item;
  };
  function stateBadge(states, value) {
    if (typeof value !== "string" || !Object.hasOwn(states, value)) return null;
    const [label, tone] = states[value];
    return node("span", label, "status-badge status-" + tone);
  }
  for (const [role, name] of roles) {
    const label = node("label", name);
    const input = document.createElement("textarea");
    input.rows = 2;
    input.maxLength = 1200;
    input.required = role === "codex";
    input.placeholder = role === "codex" ? "汇总交回与终验" : "留空则不选择";
    label.append(input);
    document.getElementById("draft-roles").append(label);
    fields.set(role, input);
  }

  function composition() {
    return {
      title: title.value.trim(),
      scope: scope.value.trim(),
      plan: Object.fromEntries([...fields].map(([role, input]) => [role, input.value.trim()])
        .filter(([, instruction]) => instruction)),
    };
  }

  function updatePreview() {
    const draft = composition();
    const work = roles.filter(([role]) => draft.plan[role])
      .map(([role, name]) => name + " · " + draft.plan[role]).join("\n");
    preview.textContent = [
      "目标\n" + (draft.title || "待填写"), "范围\n" + (draft.scope || "待填写"),
      "分工\n" + (work || "待选择"), "状态\n" + (pending ? "待起跑批准" : "草案"),
      "下一步\n在 Team up 人工确认窗审核起跑，交回后独立终验。",
    ].join("\n\n");
  }

  function updateSessions(loaded = true) {
    const snapshot = window.SANYUAN_SAMPLE || {};
    const live = loaded && window.SANYUAN_WINDOW_META?.stale !== true;
    const stardust = live ? snapshot.stardust : null;
    const notice = stateBadge(notificationStates, stardust?.notification);
    if (notification.textContent !== (notice?.textContent || "")) {
      notification.replaceChildren(...(notice ? [notice] : []));
    }
    notification.hidden = !notice;
    const mode = modes[snapshot.approvalPolicy];
    policy.textContent = mode ? "审批 · " + mode : "";
    policy.hidden = !mode;
    const saved = Array.isArray(snapshot.bindingSessions) ? snapshot.bindingSessions : [];
    const active = Array.isArray(snapshot.agents) ? snapshot.agents : [];
    const list = document.getElementById("teamup-sessions");
    list.replaceChildren();
    for (const [role, name] of roles) {
      const binding = saved.find((item) => item.id === role);
      const agent = active.find((item) => item.id === role);
      const row = node("li", "", "workbench-session");
      const header = node("div", "", "workbench-session-header");
      const expiry = Date.parse(binding?.verifiedUntil || "");
      const bindingStatus = binding?.state === "verified" && expiry - Date.now() < 3600000 ? "expiring" : binding?.state;
      const label = node("span", bindingStatus === "expiring" ? "即将到期" :
        bindingStates[bindingStatus] || "状态待读取", "workbench-binding");
      label.dataset.state = bindingStatus || "";
      header.append(node("strong", name), label);
      row.append(header);
      if (binding?.sessionRef) {
        row.append(node("span", binding.sessionRef + " · 代次 " + (binding.generation || "—"), "workbench-session-ref"));
      }
      if (Number.isFinite(expiry)) {
        row.append(node("span", "有效至 " + new Date(expiry).toLocaleString("zh-CN", { hour12: false }), "workbench-session-meta"));
      }
      const runtime = stardust?.sessions?.[role];
      const badges = [stateBadge(sleepStates, runtime?.sleep), stateBadge(hookStates, runtime?.hooks)].filter(Boolean);
      if (badges.length) {
        const chips = node("div", "", "workbench-runtime");
        chips.append(...badges);
        row.append(chips);
      }
      const reason = agent?.activity?.reasonCode;
      if (typeof reason === "string" && /^headless_[a-z0-9_]{1,64}$/.test(reason)) {
        row.append(node("code", reason, "workbench-session-error"));
      }
      list.append(row);
    }
    updateDiff(snapshot, active);
  }

  function clearDiff() {
    diffSequence += 1;
    diffResults.replaceChildren();
    diffStatus.textContent = "";
    diffLoad.disabled = !shownTask || !diffRole.value;
  }

  function updateDiff(snapshot, active) {
    const task = snapshot.task?.id || "";
    const attempts = new Map(active.map((item) => [item.id, item.assignment?.currentAttemptId || ""]));
    const participants = roles.filter(([role]) => role !== "codex" && attempts.has(role));
    const signature = participants.map(([role]) => role).join(",");
    const selected = diffRole.value;
    const reset = task !== shownTask || signature !== shownRoles || attempts.get(selected) !== shownAttempts.get(selected);
    shownAttempts = attempts;
    if (!reset) return;
    shownTask = task;
    shownRoles = signature;
    diffRole.replaceChildren(...participants.map(([role, name]) => {
      const option = node("option", name);
      option.value = role;
      return option;
    }));
    if (participants.some(([role]) => role === selected)) diffRole.value = selected;
    diffRole.disabled = !task || !participants.length;
    clearDiff();
  }

  diffRole.addEventListener("change", clearDiff);
  diffLoad.addEventListener("click", async () => {
    const taskRef = shownTask;
    const role = diffRole.value;
    if (!taskRef || !role) return;
    clearDiff();
    const sequence = diffSequence;
    diffLoad.disabled = true;
    diffStatus.textContent = "正在读取…";
    try {
      const query = new URLSearchParams({ task_ref: taskRef, role });
      const response = await fetch("/api/diff?" + query, { cache: "no-store", signal: AbortSignal.timeout(8000) });
      if (sequence !== diffSequence) return;
      if (response.status === 404) {
        diffStatus.textContent = "暂无已封存差异。";
        return;
      }
      const value = await response.json();
      if (sequence !== diffSequence) return;
      if (!response.ok || value.ok !== true || value.taskRef !== taskRef || value.role !== role ||
          !Array.isArray(value.files)) throw new Error("diff unavailable");
      diffStatus.textContent = value.files.length
        ? ("内容已脱敏" + (value.truncated ? " · 部分变更未展示" : ""))
        : "暂无可展示差异。";
      for (const file of value.files) {
        const entry = node("details", "", "workbench-diff-file");
        const status = { added: "新增", modified: "修改", deleted: "删除" }[file.status];
        entry.append(node("summary", status + " · " + file.path));
        entry.append(file.content === "omitted"
          ? node("p", "无文本预览。")
          : node("pre", file.diff || "无行级变化。"));
        diffResults.append(entry);
      }
    } catch (_) {
      if (sequence === diffSequence) diffStatus.textContent = "差异暂不可用。";
    } finally {
      if (sequence === diffSequence) diffLoad.disabled = false;
    }
  });

  suggest.addEventListener("click", async () => {
    if (pending || submitting || suggesting) return;
    if (!message.value.trim()) {
      message.focus();
      return;
    }
    const initial = JSON.stringify(composition());
    const request = message.value;
    suggesting = true;
    draftControls();
    reply.textContent = "正在整理…";
    try {
      const response = await fetch("/api/drafts/chat", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: request }), signal: AbortSignal.timeout(8000),
      });
      if (response.status === 404) {
        reply.textContent = "当前版本不支持对话起草，请填写下方表单。";
        return;
      }
      const value = await response.json();
      if (!response.ok || value.ok !== true || typeof value.title !== "string" ||
          typeof value.scope !== "string" || !value.plan || typeof value.reply !== "string") {
        throw new Error("draft suggestion unavailable");
      }
      if (pending || submitting || message.value !== request || JSON.stringify(composition()) !== initial) {
        reply.textContent = "内容已更新，请重新整理。";
        return;
      }
      title.value = value.title;
      scope.value = value.scope;
      for (const [role, input] of fields) {
        input.value = Object.hasOwn(value.plan, role) && typeof value.plan[role] === "string" ? value.plan[role] : "";
      }
      reply.textContent = value.reply;
      updatePreview();
    } catch (_) {
      reply.textContent = "建议暂不可用，请继续填写表单。";
    } finally {
      suggesting = false;
      draftControls();
    }
  });

  function draftControls() {
    const locked = pending || submitting;
    for (const input of [title, scope, ...fields.values()]) input.readOnly = locked;
    suggest.disabled = locked || suggesting;
    action.disabled = locked || suggesting;
  }

  function report(value) {
    switch (value.state) {
      case "pending":
        pending = true;
        status.textContent = "待起跑批准。请打开 Team up 人工确认窗。";
        break;
      case "committed":
        pending = false;
        status.textContent = "已批准起跑" + (value.taskId ? " · " + value.taskId : "");
        break;
      case "rejected":
      case "expired":
        pending = false;
        requestId = "";
        status.textContent = value.state === "rejected" ? "草案已拒绝。" : "草案已过期，可以重新提交。";
        break;
      default:
        pending = false;
        status.textContent = "未能核对草案状态。可以重试同一草案。";
    }
    draftControls();
    updatePreview();
  }

  form.addEventListener("input", updatePreview);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (pending || submitting || suggesting) return;
    const draft = composition();
    if (!draft.title || !draft.scope || !draft.plan.codex || Object.keys(draft.plan).length < 2) {
      status.textContent = "请填写标题、范围、Codex 分工和至少一个执行端分工。";
      return;
    }
    const body = JSON.stringify(draft);
    if (!requestId || previousBody !== body) requestId = "start-" + crypto.randomUUID().replaceAll("-", "");
    previousBody = body;
    submitting = true;
    draftControls();
    status.textContent = "正在提交草案…";
    try {
      const response = await fetch("/api/drafts/propose", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ request_id: requestId, ...draft }),
        signal: AbortSignal.timeout(10000),
      });
      const value = await response.json();
      if (!response.ok || value.ok !== true) {
        status.textContent = "草案未获确认。请核对分工和本机协调器后重试。";
      } else {
        report(value);
      }
    } catch (_) {
      status.textContent = "提交结果待核。重试将使用同一份草案。";
    } finally {
      submitting = false;
      draftControls();
    }
  });

  async function readDraftStatus() {
    const id = requestId;
    if (!id || !pending || submitting) return;
    try {
      const response = await fetch("/api/drafts/status?request_id=" + encodeURIComponent(id),
        { cache: "no-store", signal: AbortSignal.timeout(8000) });
      const value = await response.json();
      if (response.ok && value.ok === true && requestId === id) report(value);
    } catch (_) {
      // Preserve the request ID and last confirmed state until the next poll.
    }
  }

  function poll() {
    const script = document.createElement("script");
    const finish = (loaded) => {
      script.remove();
      updateSessions(loaded);
      if (loaded) {
        window.dispatchEvent(new Event("teamup:snapshot"));
      }
      void readDraftStatus();
      window.setTimeout(poll, 8000);
    };
    script.onload = () => finish(true);
    script.onerror = () => finish(false);
    script.src = "/snapshot.js?refresh=" + Date.now();
    document.head.append(script);
  }

  updatePreview();
  updateSessions();
  window.setTimeout(poll, 8000);
})();
