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
  document.body.classList.add("workbench-v3");
  const form = document.getElementById("teamup-draft");
  const action = form.querySelector("button[type=submit]");
  const status = document.getElementById("draft-status");
  const title = document.getElementById("draft-title");
  const scope = document.getElementById("draft-scope");
  const preview = document.getElementById("draft-preview");
  const message = document.getElementById("draft-message");
  const suggest = document.getElementById("draft-suggest");
  const reply = document.getElementById("draft-reply");
  const history = document.getElementById("draft-history");
  const stream = document.getElementById("workbench-stream");
  const taskView = document.getElementById("teamup-task-view");
  const queue = document.getElementById("teamup-queue");
  const stage = document.getElementById("workbench-stage");
  const approval = document.getElementById("workbench-approval");
  const disclosure = document.getElementById("draft-settings");
  const review = document.getElementById("workbench-review");
  const reviewToggle = document.getElementById("workbench-review-toggle");
  const reviewClose = document.getElementById("workbench-review-close");
  const noticeAudit = document.getElementById("workbench-notice-audit");
  const diffRole = document.getElementById("diff-role");
  const diffLoad = document.getElementById("diff-load");
  const diffStatus = document.getElementById("diff-status");
  const diffResults = document.getElementById("diff-results");
  const split = document.getElementById("diff-split");
  const unified = document.getElementById("diff-unified");
  const notification = document.getElementById("teamup-notification");
  const sessionList = document.getElementById("teamup-sessions");
  const fields = new Map();
  const sessions = new Map();
  const turns = [];
  const requests = new Map();
  const outstanding = new Set(["", "pending", "queued"]);
  const maxTrackedDrafts = 16;
  let currentRequest = "";
  let pollOffset = 0;
  let queueCounts = null;
  let readingDrafts = false;
  let submitting = false;
  let suggesting = false;
  let shownTask = "";
  let shownRoles = "";
  let shownAttempts = new Map();
  let diffSequence = 0;
  let diffFiles = [];
  let diffMode = "split";
  let focusedRole = "";

  stream.prepend(taskView);
  document.getElementById("current-task").after(document.getElementById("agent-progress"));
  reviewToggle.hidden = false;
  function setReview(open) {
    reviewToggle.setAttribute("aria-expanded", String(open));
    review.hidden = !open;
    (open ? reviewClose : reviewToggle).focus({ preventScroll: true });
  }
  reviewToggle.addEventListener("click", () => setReview(review.hidden));
  reviewClose.addEventListener("click", () => setReview(false));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !review.hidden) {
      event.preventDefault();
      setReview(false);
    }
  });

  const node = (tag, text, className) => {
    const item = document.createElement(tag);
    item.textContent = text;
    if (className) item.className = className;
    return item;
  };
  function appendChat(role, text) {
    const item = node("li", "", `draft-chat-turn is-${role}`);
    item.append(node("span", role === "user" ? "你" : "草案建议", "draft-chat-author"),
      node("p", text, "draft-chat-bubble"));
    history.hidden = false;
    history.append(item);
  }
  function stateBadge(states, value) {
    if (typeof value !== "string" || !Object.hasOwn(states, value)) return null;
    const [label, tone] = states[value];
    return node("span", label, "status-badge status-" + tone);
  }
  for (const [role, name] of roles) {
    const row = node("li", "", "workbench-session");
    const select = node("button", name, "workbench-session-select");
    select.type = "button";
    select.setAttribute("aria-pressed", "false");
    const details = node("div", "", "workbench-session-details");
    select.addEventListener("click", () => {
      focusedRole = focusedRole === role ? "" : role;
      applyFilter();
    });
    row.append(select, details);
    sessionList.append(row);
    sessions.set(role, { select, details });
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

  function applyFilter() {
    const cards = [...taskView.querySelectorAll("#agent-progress .agent-card")];
    if (focusedRole && !cards.some((card) => card.dataset.agent === focusedRole)) focusedRole = "";
    for (const [role, item] of sessions) {
      item.select.setAttribute("aria-pressed", String(focusedRole === role));
      item.select.disabled = !cards.some((card) => card.dataset.agent === role);
    }
    for (const card of cards) card.hidden = Boolean(focusedRole && card.dataset.agent !== focusedRole);
  }

  function quotaMeters(value) {
    const metrics = {
      remainingRatio: "配额剩余", contextRatio: "上下文", cacheHitRatio: "缓存命中",
      fiveHourRatio: "5 小时配额", weeklyRatio: "周配额",
    };
    const list = node("div", "", "workbench-quota");
    list.setAttribute("role", "group");
    list.setAttribute("aria-label", "Stardust 配额");
    for (const [key, label] of Object.entries(metrics)) {
      const ratio = value?.[key];
      if (!Number.isFinite(ratio) || ratio < 0 || ratio > 1) continue;
      const percent = Math.round(ratio * 100) + "%";
      const row = node("div", "", "quota-metric");
      const bar = node("progress", "");
      bar.max = 1;
      bar.value = ratio;
      bar.setAttribute("aria-label", label);
      row.append(node("span", label), node("span", percent, "quota-value"), bar);
      list.append(row);
    }
    if (list.childElementCount && value?.source === "estimate") {
      list.append(node("span", "估算", "workbench-session-meta"));
    }
    return list.childElementCount ? list : null;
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
      "分工\n" + (work || "待选择"), "状态\n草案",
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
    noticeAudit.textContent = notice?.textContent || "暂无通知";
    const taskStage = snapshot.task?.stage;
    const step = Number.isInteger(taskStage?.current) && Number.isInteger(taskStage?.total)
      && taskStage.current > 0 && taskStage.current <= taskStage.total && taskStage.total <= 20
      ? `${taskStage.current}/${taskStage.total} · ` : "";
    stage.textContent = typeof taskStage?.label === "string" ? step + taskStage.label.slice(0, 40) : "";
    stage.hidden = !stage.textContent;
    const mode = modes[snapshot.approvalPolicy];
    const counts = live ? snapshot.taskQueue : null;
    queueCounts = live ? {
      pending: Number.isSafeInteger(counts?.pendingCount) && counts.pendingCount > 0 ? counts.pendingCount : 0,
      queued: Number.isSafeInteger(counts?.queuedCount) && counts.queuedCount > 0 ? counts.queuedCount : 0,
      observedAt: Date.now(),
    } : null;
    const pending = queueCounts?.pending || 0;
    const waitingApproval = pending > 0 || stardust?.notification === "pending_approval";
    approval.textContent = [mode ? "审批 · " + mode : "", waitingApproval ? "到人工确认窗确认" : ""].filter(Boolean).join(" · ");
    approval.hidden = !approval.textContent;
    renderQueue();
    if (!live && requests.get(currentRequest)?.state === "queued") {
      status.textContent = "已批准，队列位置待核。";
    }
    const saved = Array.isArray(snapshot.bindingSessions) ? snapshot.bindingSessions : [];
    const active = Array.isArray(snapshot.agents) ? snapshot.agents : [];
    for (const [role] of roles) {
      const binding = saved.find((item) => item.id === role);
      const agent = active.find((item) => item.id === role);
      const { select, details } = sessions.get(role);
      details.replaceChildren();
      select.dataset.state = agent?.activity?.state || binding?.state || "";
      const expiry = Date.parse(binding?.verifiedUntil || "");
      const bindingStatus = binding?.state === "verified" && expiry - Date.now() < 3600000 ? "expiring" : binding?.state;
      const label = node("span", bindingStatus === "expiring" ? "即将到期" :
        bindingStates[bindingStatus] || "状态待读取", "workbench-binding");
      label.dataset.state = bindingStatus || "";
      details.append(label);
      if (binding?.sessionRef) {
        details.append(node("span", binding.sessionRef + " · 代次 " + (binding.generation || "—"), "workbench-session-ref"));
      }
      if (Number.isFinite(expiry)) {
        details.append(node("span", "有效至 " + new Date(expiry).toLocaleString("zh-CN", { hour12: false }), "workbench-session-meta"));
      }
      const runtime = stardust?.sessions?.[role];
      const badges = [stateBadge(sleepStates, runtime?.sleep), stateBadge(hookStates, runtime?.hooks)].filter(Boolean);
      if (badges.length) {
        const chips = node("div", "", "workbench-runtime");
        chips.append(...badges);
        details.append(chips);
      }
      const reason = agent?.activity?.reasonCode;
      if (typeof reason === "string" && /^headless_[a-z0-9_]{1,64}$/.test(reason)) {
        details.append(node("code", reason, "workbench-session-error"));
      }
      const meters = quotaMeters(stardust?.quota?.[role]);
      if (meters) details.append(meters);
    }
    updateDiff(snapshot, active);
  }

  function clearDiff() {
    diffSequence += 1;
    diffFiles = [];
    diffResults.replaceChildren();
    diffStatus.textContent = "";
    diffLoad.disabled = !shownTask || !diffRole.value;
    split.disabled = true;
    unified.disabled = true;
  }

  function diffSide(lineNumber, content, tone) {
    const present = Number.isInteger(lineNumber) && lineNumber > 0;
    const cell = node("span", "", "diff-side " + (present ? tone : "diff-empty"));
    cell.append(node("span", present ? String(lineNumber) : "", "diff-line-number"),
      node("code", present && typeof content === "string" ? content : ""));
    return cell;
  }

  function parseDiffLines(diff) {
    const rows = [];
    let oldNumber = 0;
    let newNumber = 0;
    for (const line of String(diff || "").split("\n")) {
      if (!line) continue;
      const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
      if (hunk) {
        oldNumber = Number(hunk[1]);
        newNumber = Number(hunk[2]);
        rows.push({ kind: "hunk", text: line });
        continue;
      }
      if (line.startsWith("diff ") || line.startsWith("index ") || line.startsWith("--- ") || line.startsWith("+++ ")) continue;
      if (line.startsWith("\\")) {
        rows.push({ kind: "note", text: line });
        continue;
      }
      const prefix = line[0];
      if (!["+", "-", " "].includes(prefix)) continue;
      const row = { kind: prefix === "+" ? "added" : prefix === "-" ? "removed" : "context", text: line.slice(1) };
      if (prefix !== "+") row.oldNumber = oldNumber++;
      if (prefix !== "-") row.newNumber = newNumber++;
      rows.push(row);
    }
    return rows;
  }

  function renderUnifiedDiff(file) {
    const table = node("div", "", "diff-table diff-unified");
    table.setAttribute("aria-label", file.path + " 统一差异");
    const header = node("div", "", "diff-row diff-header");
    header.append(node("span", "旧"), node("span", "新"), node("span", "变更"));
    table.append(header);
    for (const row of parseDiffLines(file.diff)) {
      const line = node("div", "", `diff-row is-${row.kind}`);
      if (["hunk", "note"].includes(row.kind)) {
        line.append(node("code", row.text));
      } else {
        const prefix = row.kind === "added" ? "+" : row.kind === "removed" ? "-" : "";
        line.append(node("span", row.oldNumber ?? "", "diff-line-number"),
          node("span", row.newNumber ?? "", "diff-line-number"), node("code", prefix + row.text));
      }
      table.append(line);
    }
    return table;
  }

  function renderDiff() {
    const open = new Set([...diffResults.querySelectorAll("details[open]")].map((item) => item.dataset.path));
    const focused = document.activeElement?.tagName === "SUMMARY" && diffResults.contains(document.activeElement)
      ? document.activeElement.closest(".workbench-diff-file")?.dataset.path : null;
    diffResults.replaceChildren();
    for (const file of diffFiles) {
      const entry = node("details", "", "workbench-diff-file");
      const state = { added: "新增", modified: "修改", deleted: "删除" }[file.status];
      entry.dataset.path = file.path;
      entry.open = open.has(file.path);
      entry.append(node("summary", (state ? state + " · " : "") + file.path));
      if (file.content === "omitted") {
        entry.append(node("p", "无文本预览。"));
      } else if (diffMode === "split" && Array.isArray(file.rows) && file.rows.length) {
        const compared = node("div", "", "diff-compare");
        const headings = node("div", "", "diff-compare-row diff-headings");
        headings.append(node("span", "原版"), node("span", "修订"));
        compared.append(headings);
        for (const row of file.rows) {
          if (!row || typeof row !== "object") continue;
          const pair = node("div", "", "diff-compare-row");
          pair.append(diffSide(row.oldNumber, row.oldText, "diff-before"),
            diffSide(row.newNumber, row.newText, "diff-after"));
          compared.append(pair);
        }
        entry.append(compared);
      } else {
        if (file.diff) {
          const scroll = node("div", "", "diff-compare");
          scroll.append(renderUnifiedDiff(file));
          entry.append(scroll);
        } else {
          entry.append(node("p", "无行级变化。"));
        }
      }
      diffResults.append(entry);
      if (focused === file.path) entry.querySelector("summary").focus({ preventScroll: true });
    }
    split.disabled = !diffFiles.some((file) => file.rows?.length);
    unified.disabled = !diffFiles.length;
    split.setAttribute("aria-pressed", String(diffMode === "split" && !split.disabled));
    unified.setAttribute("aria-pressed", String(diffMode === "unified" || split.disabled));
  }

  split.addEventListener("click", () => { diffMode = "split"; renderDiff(); });
  unified.addEventListener("click", () => { diffMode = "unified"; renderDiff(); });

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
      diffFiles = value.files.filter((file) => typeof file?.path === "string");
      renderDiff();
    } catch (_) {
      if (sequence === diffSequence) diffStatus.textContent = "差异暂不可用。";
    } finally {
      if (sequence === diffSequence) diffLoad.disabled = false;
    }
  });

  async function requestSuggestion(messages, request) {
    const options = (body) => ({
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body), signal: AbortSignal.timeout(8000),
    });
    let response = await fetch("/api/drafts/chat", options({ messages }));
    let legacy = false;
    if (response.status === 400) {
      const rejected = await response.clone().json().catch(() => null);
      if (rejected?.code === "bad_task_draft") {
        legacy = true;
        response = await fetch("/api/drafts/chat", options({ message: request }));
      }
    }
    return { response, legacy };
  }

  suggest.addEventListener("click", async () => {
    if (submitting || suggesting) return;
    if (!message.value.trim()) {
      message.focus();
      return;
    }
    const initial = JSON.stringify(composition());
    const request = message.value;
    const context = [...turns.slice(-10), { role: "user", content: request.trim() }];
    while (context.length > 1 && new TextEncoder().encode(JSON.stringify({ messages: context })).length > 32768) {
      context.splice(0, 2);
    }
    suggesting = true;
    draftControls();
    reply.textContent = "正在整理…";
    try {
      const { response, legacy } = await requestSuggestion(context, request.trim());
      if (response.status === 404) {
        reply.textContent = "当前版本不支持对话起草，请填写下方表单。";
        disclosure.open = true;
        return;
      }
      const value = await response.json();
      if (!response.ok || value.ok !== true || typeof value.title !== "string" ||
          typeof value.scope !== "string" || !value.plan || typeof value.plan !== "object" ||
          Array.isArray(value.plan) || typeof value.reply !== "string") {
        throw new Error("draft suggestion unavailable");
      }
      if (message.value !== request || JSON.stringify(composition()) !== initial) {
        reply.textContent = "保留了正在编辑的内容，请重新整理。";
        return;
      }
      for (const turn of [
        { role: "user", content: request.trim() },
        { role: "assistant", content: value.reply.slice(0, 2400) || "草案已整理" },
      ]) {
        turns.push(turn);
        appendChat(turn.role, turn.content);
      }
      if (turns.length > 24) {
        turns.splice(0, 2);
        history.firstElementChild.remove();
        history.firstElementChild.remove();
      }
      stream.scrollTop = stream.scrollHeight;
      message.value = "";
      title.value = value.title;
      scope.value = value.scope;
      for (const [role, input] of fields) {
        input.value = Object.hasOwn(value.plan, role) && typeof value.plan[role] === "string" ? value.plan[role] : "";
      }
      reply.textContent = legacy ? "当前版本已根据本轮内容整理。" : "";
      updatePreview();
    } catch (_) {
      reply.textContent = "建议暂不可用，请继续填写表单。";
      disclosure.open = true;
    } finally {
      suggesting = false;
      draftControls();
    }
  });

  message.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.isComposing) {
      event.preventDefault();
      suggest.click();
    }
  });

  function draftControls() {
    suggest.disabled = submitting || suggesting;
    action.disabled = submitting || suggesting;
  }

  function renderQueue() {
    const positions = queueCounts ? [...new Set([...requests.values()]
      .filter((entry) => entry.state === "queued" && entry.position && Date.now() - entry.observedAt < 30000
        && (entry.position <= queueCounts.queued || entry.observedAt >= queueCounts.observedAt))
      .map((entry) => entry.position))].sort((a, b) => a - b) : [];
    const count = Math.max(queueCounts?.queued || 0, positions.length);
    const text = [queueCounts?.pending ? `待确认 ${queueCounts.pending}` : "",
      count ? `排队中 ${count} · 按顺序自动起跑` : "",
      positions.length ? "本页已批准 " + positions.map((position) => "#" + position).join("、") : "",
    ].filter(Boolean).join(" · ");
    if (queue.textContent !== text) queue.textContent = text;
    queue.hidden = !text;
  }

  function report(id, value) {
    const request = requests.get(id);
    if (!request) return;
    request.state = value.state;
    request.position = value.state === "queued" && Number.isSafeInteger(value.position) && value.position > 0
      ? value.position : null;
    request.observedAt = Date.now();
    renderQueue();
    if (["rejected", "expired", "stale"].includes(value.state)) requests.delete(id);
    if (currentRequest !== id) return;
    switch (value.state) {
      case "pending":
        status.textContent = "待起跑批准。请打开 Team up 人工确认窗。";
        break;
      case "queued":
        status.textContent = "排队中" + (Number.isSafeInteger(value.position) && value.position > 0
          ? " #" + value.position : "") + " · 已批准，待自动起跑";
        break;
      case "committed":
        status.textContent = "已批准起跑" + (value.taskId ? " · " + value.taskId : "");
        break;
      case "rejected":
      case "expired":
      case "stale":
        currentRequest = "";
        status.textContent = {
          rejected: "草案已拒绝。", expired: "草案已过期，可以重新提交。",
          stale: "原批准条件已变化，请重新提交草案。",
        }[value.state];
        break;
      default:
        status.textContent = "未能核对草案状态。可以重试同一草案。";
    }
    draftControls();
    updatePreview();
  }

  form.addEventListener("input", updatePreview);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submitting || suggesting) return;
    const draft = composition();
    if (!draft.title || !draft.scope || !draft.plan.codex || Object.keys(draft.plan).length < 2) {
      status.textContent = "请填写标题、范围、Codex 分工和至少一个执行端分工。";
      disclosure.open = true;
      (!draft.title ? title : !draft.scope ? scope : !draft.plan.codex ? fields.get("codex") : fields.get("dsh")).focus();
      return;
    }
    const body = JSON.stringify(draft);
    const previous = [...requests.entries()].find(([, entry]) => entry.body === body);
    const requestId = previous?.[0] || "start-" + crypto.randomUUID().replaceAll("-", "");
    if (requests.size >= maxTrackedDrafts && !previous) {
      const terminal = [...requests].find(([, entry]) => !outstanding.has(entry.state));
      requests.delete(terminal?.[0] || requests.keys().next().value);
    }
    requests.set(requestId, { body, state: "" });
    currentRequest = requestId;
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
        report(requestId, value);
      }
    } catch (_) {
      status.textContent = "提交结果待核。重试将使用同一份草案。";
    } finally {
      submitting = false;
      draftControls();
    }
  });

  async function readDraftStatus() {
    if (submitting || readingDrafts) return;
    const older = [...requests].filter(([id, entry]) => id !== currentRequest && outstanding.has(entry.state));
    const ids = outstanding.has(requests.get(currentRequest)?.state) ? [currentRequest] : [];
    const count = Math.min(3, older.length);
    for (let index = 0; index < count; index += 1) ids.push(older[(pollOffset + index) % older.length][0]);
    if (older.length) pollOffset = (pollOffset + count) % older.length;
    readingDrafts = true;
    try {
      await Promise.all(ids.map(async (id) => {
        const tracked = requests.get(id);
        try {
          const response = await fetch("/api/drafts/status?request_id=" + encodeURIComponent(id),
            { cache: "no-store", signal: AbortSignal.timeout(8000) });
          const value = await response.json();
          if (requests.get(id) !== tracked) return;
          if (response.ok && value.ok === true) report(id, value);
          else if (response.status === 404 && value.code === "task_draft_not_found" && tracked.state === "") {
            tracked.state = "unsubmitted";
          }
        } catch (_) {
          // Reconcile again without resubmitting the draft.
        }
      }));
    } finally {
      readingDrafts = false;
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
      applyFilter();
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
  applyFilter();
  window.setTimeout(poll, 8000);
})();
