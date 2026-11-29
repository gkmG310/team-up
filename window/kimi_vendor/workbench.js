(() => {
  "use strict";
  const roles = [
    ["codex", "Codex"], ["dsh", "DSH"], ["opencode", "OpenCode"], ["kimiwork", "Kimi Work"],
    ["kimicode", "Kimi Code"], ["antigravity", "Antigravity"],
  ];
  const modes = { strict: "严格审查", default: "默认", auto: "Auto", turbo: "Turbo 极速" };
  const bindingStates = { verified: "已验证", expired: "验证过期", unverified: "待验证", unbound: "未绑定" };
  const board = document.getElementById("teamup-workbench");
  if (!board) return;
  board.hidden = false;
  const form = document.getElementById("teamup-draft");
  const action = form.querySelector("button[type=submit]");
  const status = document.getElementById("draft-status");
  const title = document.getElementById("draft-title");
  const scope = document.getElementById("draft-scope");
  const preview = document.getElementById("draft-preview");
  const fields = new Map();
  const policy = document.createElement("span");
  policy.className = "status-badge status-awaiting-approval";
  policy.hidden = true;
  document.querySelector(".header-actions").prepend(policy);
  let requestId = "";
  let previousBody = "";
  let pending = false;
  let submitting = false;

  const node = (tag, text, className) => {
    const item = document.createElement(tag);
    item.textContent = text;
    if (className) item.className = className;
    return item;
  };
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
      "分工\n" + (work || "待选择"), "状态\n待提交草案",
      "下一步\n在 Team up 人工确认窗审核起跑，交回后独立终验。",
    ].join("\n\n");
  }

  function updateSessions() {
    const snapshot = window.SANYUAN_SAMPLE || {};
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
        row.append(node("span", binding.sessionRef + " · 代次 " + (binding.generation || "—"), "workbench-session-meta"));
      }
      if (Number.isFinite(expiry)) {
        row.append(node("span", "有效至 " + new Date(expiry).toLocaleString("zh-CN", { hour12: false }), "workbench-session-meta"));
      }
      const reason = agent?.activity?.reasonCode;
      if (typeof reason === "string" && /^headless_[a-z0-9_]{1,64}$/.test(reason)) {
        row.append(node("code", reason, "workbench-session-error"));
      }
      list.append(row);
    }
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
    action.disabled = pending || submitting;
  }

  form.addEventListener("input", updatePreview);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (pending || submitting) return;
    const draft = composition();
    if (!draft.title || !draft.scope || !draft.plan.codex || Object.keys(draft.plan).length < 2) {
      status.textContent = "请填写标题、范围、Codex 分工和至少一个执行端分工。";
      return;
    }
    const body = JSON.stringify(draft);
    if (!requestId || previousBody !== body) requestId = "start-" + crypto.randomUUID().replaceAll("-", "");
    previousBody = body;
    submitting = true;
    action.disabled = true;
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
      action.disabled = pending;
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
      if (loaded) {
        updateSessions();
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
