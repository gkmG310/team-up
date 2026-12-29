/* Team Up Workbench — Gantt Timeline & Board Diff View Module (zero-build, CSP-compliant). */
(function attachWorkbenchGantt(root) {
  "use strict";

  function formatGanttDuration(ms) {
    if (!Number.isFinite(ms) || ms < 0) return "—";
    const totalSec = Math.max(0, Math.round(ms / 1000));
    const hours = Math.floor(totalSec / 3600);
    const mins = Math.floor((totalSec % 3600) / 60);
    const secs = totalSec % 60;
    if (hours > 0) return `${hours}h${mins < 10 ? "0" : ""}${mins}m`;
    return mins > 0 ? `${mins}m${secs < 10 ? "0" : ""}${secs}s` : `${secs}s`;
  }

  function formatGanttTick(mins) {
    if (mins <= 0) return "0m";
    if (mins >= 1440) {
      const days = mins / 1440;
      return `+${Number.isInteger(days) ? days : days.toFixed(1)}d`;
    }
    if (mins >= 60) {
      const hrs = mins / 60;
      return `+${Number.isInteger(hrs) ? hrs : hrs.toFixed(1)}h`;
    }
    return `+${mins}m`;
  }

  function createWorkbenchGantt(ctx) {
    const {
      node,
      svgIcon,
      agentAvatar,
      humanRoleName,
      hostOrigin,
      resolveTaskRef,
      getSnapshotLeadRole,
      classifyTaskAcceptance,
      classifyLiveAgentState,
      branchBlockReason,
      humanDeliverable,
      blockReasonText,
      blockedReasonDisplay,
      classifyPoolGroup,
      poolCardClaimed,
      poolCardMatchesRole,
      poolStatusLabel,
      formatDeliveryDiffStats,
      openDiffForRole,
      renderKanban,
    } = ctx;

    function hideGanttTooltip() {
      const ganttTooltip = ctx.ganttTooltip;
      if (!ganttTooltip || ganttTooltip.hidden) return;
      ganttTooltip.hidden = true;
      ganttTooltip.replaceChildren();
    }

    function normalizeGanttPool(effectiveSnapshot, activeTask) {
      const pool = effectiveSnapshot?.task?.dispatchPool;
      if (pool && Array.isArray(pool.cards)) {
        return {
          mode: pool.mode || "dynamic_pool",
          taskRef: pool.taskRef || effectiveSnapshot?.task?.id || resolveTaskRef(activeTask) || "",
          windowStartAt: typeof pool.windowStartAt === "number" ? pool.windowStartAt : null,
          windowEndAt: typeof pool.windowEndAt === "number" ? pool.windowEndAt : null,
          terminal: pool.terminal === true,
          allowPartialAcceptance: pool.allowPartialAcceptance === true,
          counts: pool.counts && typeof pool.counts === "object" ? pool.counts : null,
          byRole: Array.isArray(pool.byRole) ? pool.byRole : null,
          cards: pool.cards,
        };
      }
      const agents = Array.isArray(effectiveSnapshot?.agents) ? effectiveSnapshot.agents : [];
      const snapLead = getSnapshotLeadRole(effectiveSnapshot);
      const nonLead = agents.filter((a) => a?.id && a.id !== snapLead);
      if (nonLead.length > 0) {
        const taskAcceptance = classifyTaskAcceptance(effectiveSnapshot);
        const cards = nonLead.map((agent) => {
          const cls = classifyLiveAgentState(agent, taskAcceptance, effectiveSnapshot);
          const reasonCode = branchBlockReason(effectiveSnapshot, agent) || null;
          let status = "queued";
          if (cls.col === "executing") status = "executing";
          else if (cls.statusKey === "blocked" || cls.statusKey === "needs-verification" || reasonCode) status = "blocked_non_retryable";
          else if (cls.col === "review") status = "passed";
          return {
            cardId: agent.id,
            title: humanDeliverable(agent.id, agent, (agent.receipts || []).slice(-1)[0], taskAcceptance, effectiveSnapshot),
            status,
            assignedRole: agent.id,
            eligibleRoles: [agent.id],
            executionMode: agent.executionMode || undefined,
            attempt: 1,
            maxAttempts: 1,
            rescueAttempted: false,
            reasonCode,
            reasonZh: reasonCode ? blockReasonText(reasonCode) : null,
            createdAt: null,
            claimedAt: null,
            startedAt: null,
            endedAt: null,
            commitSha: null,
            runs: [],
          };
        });
        return {
          mode: "legacy",
          taskRef: effectiveSnapshot?.task?.id || resolveTaskRef(activeTask) || "",
          windowStartAt: null,
          windowEndAt: null,
          terminal: Boolean(taskAcceptance.isTerminal),
          allowPartialAcceptance: false,
          counts: null,
          byRole: null,
          cards,
        };
      }
      return null;
    }

    function positionGanttTooltip(event) {
      const ganttTooltip = ctx.ganttTooltip;
      if (!ganttTooltip || ganttTooltip.hidden) return;
      const pad = 12;
      let x = 0;
      let y = 0;
      const rect = ganttTooltip.getBoundingClientRect();
      if (event && typeof event.clientX === "number" && typeof event.clientY === "number") {
        x = event.clientX + 12;
        y = event.clientY + 12;
        if (x + rect.width > window.innerWidth - pad) x = Math.max(pad, event.clientX - rect.width - 12);
        if (y + rect.height > window.innerHeight - pad) y = Math.max(pad, event.clientY - rect.height - 12);
      } else if (event?.currentTarget?.getBoundingClientRect) {
        const targetRect = event.currentTarget.getBoundingClientRect();
        x = Math.min(window.innerWidth - rect.width - pad, Math.max(pad, targetRect.left));
        y = targetRect.bottom + 8;
        if (y + rect.height > window.innerHeight - pad) y = Math.max(pad, targetRect.top - rect.height - 8);
      }
      ganttTooltip.style.left = `${x}px`;
      ganttTooltip.style.top = `${y}px`;
    }

    function showGanttTooltip(event, titleText, durationText, metaText, errorText) {
      const ganttTooltip = ctx.ganttTooltip;
      if (!ganttTooltip) return;
      const head = node("div", "", "gantt-tt-head");
      head.append(node("span", titleText));
      if (durationText) head.append(node("span", durationText));
      const parts = [head];
      if (metaText) parts.push(node("div", metaText, "gantt-tt-meta"));
      if (errorText) parts.push(node("div", errorText, "gantt-tt-err"));
      ganttTooltip.replaceChildren(...parts);
      ganttTooltip.hidden = false;
      positionGanttTooltip(event);
    }

    function renderGantt(effectiveSnapshot, activeTask, isViewingLive) {
      const todosGantt = ctx.todosGantt;
      if (!todosGantt) return;
      hideGanttTooltip();
      const prevFocusKey = (document.activeElement && todosGantt.contains(document.activeElement))
        ? (document.activeElement.dataset?.ganttFocusKey || "")
        : "";
      const prevViewport = todosGantt.querySelector(".gantt-viewport");
      const prevScrollTop = prevViewport ? prevViewport.scrollTop : 0;
      const prevScrollLeft = prevViewport ? prevViewport.scrollLeft : 0;

      const pool = normalizeGanttPool(effectiveSnapshot, activeTask);
      if (!pool || !pool.cards.length) {
        const empty = node("div", "", "gantt-empty");
        const tile = node("span", "", "kanban-empty-tile");
        tile.append(svgIcon("icon-gantt"));
        empty.append(tile, node("p", "当前任务暂无可展示的子任务甘特数据"));
        todosGantt.replaceChildren(empty);
        return;
      }

      if (pool.taskRef && pool.taskRef !== ctx.ganttBoundTaskRef) {
        ctx.ganttBoundTaskRef = pool.taskRef;
        ctx.ganttRoleFilter = "";
        ctx.ganttGroupFilter = "";
        ctx.ganttExpandedCardId = "";
      }

      const snapLead = getSnapshotLeadRole(effectiveSnapshot);
      const derivedCounts = { total: pool.cards.length, claimed: 0, unclaimed: 0, green: 0, red: 0, running: 0, rework: 0 };
      const roleMap = new Map();
      for (const c of pool.cards) {
        const grp = classifyPoolGroup(c.status);
        if (poolCardClaimed(c)) derivedCounts.claimed += 1;
        if (grp === "queued") derivedCounts.unclaimed += 1;
        if (grp === "green") derivedCounts.green += 1;
        else if (grp === "red") derivedCounts.red += 1;
        else if (grp === "active") {
          derivedCounts.running += 1;
          if (c.status === "rescuing" || Number(c.attempt || 0) > 1) derivedCounts.rework += 1;
        }
        if (c.assignedRole) {
          if (!roleMap.has(c.assignedRole)) {
            roleMap.set(c.assignedRole, { role: c.assignedRole, claimed: 0, green: 0, red: 0, running: 0 });
          }
          const entry = roleMap.get(c.assignedRole);
          entry.claimed += 1;
          if (grp === "green") entry.green += 1;
          else if (grp === "red") entry.red += 1;
          else if (grp === "active") entry.running += 1;
        }
      }
      const counts = {
        total: typeof pool.counts?.total === "number" ? pool.counts.total : derivedCounts.total,
        claimed: typeof pool.counts?.claimed === "number" ? pool.counts.claimed : derivedCounts.claimed,
        unclaimed: typeof pool.counts?.unclaimed === "number" ? pool.counts.unclaimed : derivedCounts.unclaimed,
        green: typeof pool.counts?.green === "number" ? pool.counts.green : derivedCounts.green,
        red: typeof pool.counts?.red === "number" ? pool.counts.red : derivedCounts.red,
        running: typeof pool.counts?.running === "number" ? pool.counts.running : derivedCounts.running,
        rework: typeof pool.counts?.rework === "number" ? pool.counts.rework : derivedCounts.rework,
      };
      const roleOrder = ["antigravity", "opencode", "dsh", "kimicode", "codex", "zcode", "kimiwork", "geminiweb"];
      const byRole = (pool.byRole && pool.byRole.length ? pool.byRole : [...roleMap.values()])
        .slice()
        .sort((a, b) => {
          const ia = roleOrder.indexOf(a.role);
          const ib = roleOrder.indexOf(b.role);
          return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
        });

      const summaryShell = node("div", "", "gantt-summary-shell");
      const kpiRow = node("div", "", "gantt-kpi-row");
      const progCluster = node("div", "", "gantt-progress-cluster");
      const progTrack = node("div", "", "gantt-progress-track");
      const denom = Math.max(1, counts.total);
      const activePlain = Math.max(0, counts.running - counts.rework);
      for (const [clsName, val] of [
        ["is-green", counts.green],
        ["is-running", activePlain],
        ["is-rework", counts.rework],
        ["is-red", counts.red],
      ]) {
        const seg = node("div", "", "gantt-progress-seg " + clsName);
        seg.style.width = `${((Math.max(0, val) / denom) * 100).toFixed(2)}%`;
        progTrack.append(seg);
      }
      const ratio = node("span", "", "gantt-progress-ratio");
      ratio.append(document.createTextNode(`${counts.green} `), node("span", `/ ${counts.total} 绿灯`));
      progCluster.append(progTrack, ratio);

      const counters = node("div", "", "gantt-counters");
      counters.setAttribute("role", "group");
      counters.setAttribute("aria-label", "状态汇总筛选");
      const kpiSpecs = [
        { key: "", label: "总卡", val: counts.total, dot: "", cls: "" },
        { key: "claimed", label: "已领", val: counts.claimed, dot: "is-running", cls: "" },
        { key: "active", label: "进行中", val: counts.running, dot: "is-running", cls: "" },
        { key: "queued", label: "待领", val: counts.unclaimed, dot: "is-queued", cls: "" },
        { key: "green", label: "绿灯", val: counts.green, dot: "is-green", cls: "is-green" },
        { key: "red", label: "红灯", val: counts.red, dot: "is-red", cls: "is-red" },
      ];
      for (const spec of kpiSpecs) {
        const chip = node("button", "", "gantt-kpi-chip" + (spec.cls ? " " + spec.cls : "") + (ctx.ganttGroupFilter === spec.key ? " is-active" : ""));
        chip.type = "button";
        chip.dataset.ganttFocusKey = `kpi:${spec.key || "all"}`;
        chip.setAttribute("aria-pressed", String(ctx.ganttGroupFilter === spec.key));
        if (spec.dot) {
          const d = node("i", "", "gantt-kpi-dot " + spec.dot);
          d.setAttribute("aria-hidden", "true");
          chip.append(d);
        }
        chip.append(document.createTextNode(spec.label + " "), node("strong", String(spec.val)));
        chip.addEventListener("click", () => {
          ctx.ganttGroupFilter = ctx.ganttGroupFilter === spec.key ? "" : spec.key;
          renderGantt(effectiveSnapshot, activeTask, isViewingLive);
        });
        counters.append(chip);
      }
      if (ctx.ganttRoleFilter || ctx.ganttGroupFilter) {
        const resetBtn = node("button", "重置筛选", "gantt-kpi-chip is-active");
        resetBtn.type = "button";
        resetBtn.dataset.ganttFocusKey = "kpi:reset";
        resetBtn.addEventListener("click", () => {
          ctx.ganttRoleFilter = "";
          ctx.ganttGroupFilter = "";
          renderGantt(effectiveSnapshot, activeTask, isViewingLive);
        });
        counters.append(resetBtn);
      }
      kpiRow.append(progCluster, counters);
      summaryShell.append(kpiRow);

      if (byRole.length > 0) {
        const hostsRow = node("div", "", "gantt-hosts-row");
        hostsRow.setAttribute("role", "group");
        hostsRow.setAttribute("aria-label", "各端领取汇总");
        for (const r of byRole) {
          const pill = node("button", "", "gantt-host-pill" + (ctx.ganttRoleFilter === r.role ? " is-active" : ""));
          pill.type = "button";
          pill.dataset.ganttFocusKey = `role:${r.role}`;
          pill.setAttribute("aria-pressed", String(ctx.ganttRoleFilter === r.role));
          pill.append(
            agentAvatar(r.role, "is-xs"),
            node("span", humanRoleName(r.role), "gantt-host-name"),
            node("span", String(r.claimed || 0), "gantt-host-count"),
          );
          const stats = node("span", "", "gantt-host-stats");
          if (r.green) stats.append(node("span", `${r.green}绿`, "gantt-mini-stat is-g"));
          if (r.running) stats.append(node("span", `${r.running}跑`, "gantt-mini-stat is-b"));
          if (r.red) stats.append(node("span", `${r.red}红`, "gantt-mini-stat is-r"));
          if (stats.childNodes.length) pill.append(stats);
          pill.addEventListener("click", () => {
            ctx.ganttRoleFilter = ctx.ganttRoleFilter === r.role ? "" : r.role;
            renderGantt(effectiveSnapshot, activeTask, isViewingLive);
          });
          hostsRow.append(pill);
        }
        summaryShell.append(hostsRow);
      }

      const MIN_VALID_TS = 946684800000;
      const validTs = (v) => typeof v === "number" && Number.isFinite(v) && v >= MIN_VALID_TS;
      const nowMs = Date.now();
      let minTs = validTs(pool.windowStartAt) ? pool.windowStartAt : Infinity;
      let maxTs = validTs(pool.windowEndAt) ? pool.windowEndAt : -Infinity;
      for (const c of pool.cards) {
        for (const ts of [c.createdAt, c.claimedAt, c.startedAt]) {
          if (validTs(ts) && ts < minTs) minTs = ts;
        }
        if (validTs(c.endedAt) && c.endedAt > maxTs) maxTs = c.endedAt;
        for (const r of Array.isArray(c.runs) ? c.runs : []) {
          for (const ts of [r.claimedAt, r.startedAt]) {
            if (validTs(ts) && ts < minTs) minTs = ts;
          }
          if (validTs(r.endedAt) && r.endedAt > maxTs) maxTs = r.endedAt;
        }
      }
      const isLiveWindow = !pool.terminal && !validTs(pool.windowEndAt);
      if (!Number.isFinite(minTs)) minTs = nowMs - 60000;
      if (isLiveWindow) maxTs = Math.max(nowMs, maxTs, minTs + 60000);
      else if (!Number.isFinite(maxTs) || maxTs <= minTs) maxTs = minTs + 60000;
      const spanMs = Math.max(60000, maxTs - minTs);
      const totalMins = Math.max(1, Math.ceil(spanMs / 60000));
      const niceSteps = [1, 2, 3, 5, 10, 15, 30, 60, 120, 240, 360, 720, 1440, 2880, 4320, 10080];
      const minStep = totalMins / 6;
      const stepMins = niceSteps.find((s) => s >= minStep) || Math.ceil(minStep / 1440) * 1440;
      const nowPct = isLiveWindow ? 94 : 100;
      const ticks = [];
      for (let t = 0; t <= totalMins && ticks.length < 8; t += stepMins) {
        const pct = Math.min(100, ((t * 60000) / spanMs) * 100) * (nowPct / 100);
        if (isLiveWindow && t > 0 && pct >= nowPct - 10) continue;
        ticks.push({ pct, label: formatGanttTick(t), isEnd: false });
      }
      if (!isLiveWindow && ticks.length > 1 && ticks[ticks.length - 1].pct >= 92) {
        ticks[ticks.length - 1].isEnd = true;
      }
      const scalePct = (ts) => {
        if (!validTs(ts)) return 0;
        const ratioVal = (ts - minTs) / spanMs;
        return Math.max(0, Math.min(nowPct, ratioVal * nowPct));
      };

      const filteredCards = pool.cards.filter((c) => {
        const roleForFilter = c.assignedRole || (Array.isArray(c.eligibleRoles) ? c.eligibleRoles[0] : "");
        if (ctx.focusedRole && !poolCardMatchesRole(c, ctx.focusedRole)) return false;
        if (ctx.ganttRoleFilter && !poolCardMatchesRole(c, ctx.ganttRoleFilter)) return false;
        if (ctx.originFilter !== "all" && roleForFilter) {
          const modeHint = pool.mode === "dynamic_pool" ? "cli" : c.executionMode;
          const [, , originType] = hostOrigin(roleForFilter, modeHint);
          if (ctx.originFilter !== originType) return false;
        }
        if (ctx.ganttGroupFilter === "claimed") return poolCardClaimed(c);
        if (ctx.ganttGroupFilter && classifyPoolGroup(c.status) !== ctx.ganttGroupFilter) return false;
        return true;
      });
      if (ctx.boardProgressSummary) {
        const gPassed = filteredCards.filter((c) => classifyPoolGroup(c.status) === "green").length;
        const gRunning = filteredCards.filter((c) => classifyPoolGroup(c.status) === "active").length;
        const gBlocked = filteredCards.filter((c) => classifyPoolGroup(c.status) === "red").length;
        ctx.boardProgressSummary.textContent = filteredCards.length > 0
          ? `已交回 ${gPassed}/${filteredCards.length}`
            + (gRunning > 0 ? ` · 进行中 ${gRunning}` : "")
            + (gBlocked > 0 ? ` · 受阻 ${gBlocked}` : "")
          : "当前筛选无卡片";
      }

      const viewport = node("div", "", "gantt-viewport");
      viewport.addEventListener("scroll", hideGanttTooltip, { passive: true });
      const canvas = node("div", "", "gantt-canvas");

      const rulerRow = node("div", "", "gantt-ruler-row");
      const rulerLabel = node("div", "", "gantt-ruler-label");
      rulerLabel.append(node("span", "子任务卡 · 领取端"), node("span", `${filteredCards.length} 张`));
      const rulerAxis = node("div", "", "gantt-ruler-axis");
      for (const tick of ticks) {
        const tk = node("span", tick.label, "gantt-tick" + (tick.isEnd ? " is-end" : ""));
        tk.style.left = `${tick.pct.toFixed(2)}%`;
        rulerAxis.append(tk);
      }
      if (isLiveWindow) {
        const nb = node("span", "现在", "gantt-now-badge");
        nb.style.left = `${nowPct}%`;
        rulerAxis.append(nb);
      }
      rulerRow.append(rulerLabel, rulerAxis);
      canvas.append(rulerRow);

      const groups = [
        { key: "red", title: "需关注 · 红灯受阻", dot: "is-red" },
        { key: "active", title: "进行中 · 含自动返工与兜底", dot: "is-active" },
        { key: "queued", title: "待领取 · 动态任务池", dot: "is-queued" },
        { key: "green", title: "已通过 · 绿灯就绪", dot: "is-green" },
      ];

      let renderedGroups = 0;
      for (const grp of groups) {
        const grpCards = filteredCards.filter((c) => classifyPoolGroup(c.status) === grp.key);
        if (!grpCards.length) continue;
        renderedGroups += 1;
        const collapsed = ctx.ganttCollapsedGroups.has(grp.key);
        const bodyId = `gantt-group-body-${grp.key}`;
        const section = node("section", "", "gantt-group" + (collapsed ? " is-collapsed" : ""));
        section.dataset.groupKey = grp.key;

        const headBtn = node("button", "", "gantt-group-head");
        headBtn.type = "button";
        headBtn.dataset.ganttFocusKey = `group:${grp.key}`;
        headBtn.setAttribute("aria-expanded", String(!collapsed));
        headBtn.setAttribute("aria-controls", bodyId);
        const headLeft = node("div", "", "gantt-group-head-left");
        const chev = svgIcon("icon-chevron-down");
        chev.classList.add("gantt-group-chevron");
        const dot = node("span", "", "gantt-group-dot " + grp.dot);
        dot.setAttribute("aria-hidden", "true");
        headLeft.append(chev, dot, node("span", grp.title, "gantt-group-title"), node("span", String(grpCards.length), "gantt-group-count"));
        headBtn.append(headLeft);
        headBtn.addEventListener("click", () => {
          if (ctx.ganttCollapsedGroups.has(grp.key)) ctx.ganttCollapsedGroups.delete(grp.key);
          else ctx.ganttCollapsedGroups.add(grp.key);
          renderGantt(effectiveSnapshot, activeTask, isViewingLive);
        });
        section.append(headBtn);

        const body = node("div", "", "gantt-group-body");
        body.id = bodyId;
        for (const card of grpCards) {
          const expanded = ctx.ganttExpandedCardId === card.cardId;
          const safeId = String(card.cardId || "card").replace(/[^A-Za-z0-9_-]/g, "_");
          const drawerId = `gantt-detail-${safeId}`;
          const rowWrap = node("div", "", "gantt-row-wrap" + (expanded ? " is-expanded" : ""));
          const row = node("div", "", "gantt-card-row");
          row.tabIndex = 0;
          row.dataset.ganttFocusKey = `card:${card.cardId}`;
          row.setAttribute("role", "button");
          row.setAttribute("aria-expanded", String(expanded));
          if (expanded) row.setAttribute("aria-controls", drawerId);
          const toggleCard = () => {
            ctx.ganttExpandedCardId = ctx.ganttExpandedCardId === card.cardId ? "" : card.cardId;
            renderGantt(effectiveSnapshot, activeTask, isViewingLive);
          };
          row.addEventListener("click", toggleCard);
          row.addEventListener("keydown", (event) => {
            if (event.key === "Enter" || event.key === " ") {
              event.preventDefault();
              toggleCard();
            }
          });

          const metaCell = node("div", "", "gantt-card-meta");
          if (card.assignedRole) {
            metaCell.append(agentAvatar(card.assignedRole, "is-sm"));
          } else {
            const stack = node("span", "", "gantt-avatar-stack");
            const elig = Array.isArray(card.eligibleRoles) && card.eligibleRoles.length ? card.eligibleRoles : ["codex"];
            for (const er of elig.slice(0, 3)) stack.append(agentAvatar(er, "is-xs"));
            metaCell.append(stack);
          }
          const copy = node("div", "", "gantt-card-copy");
          const line1 = node("div", "", "gantt-card-line1");
          line1.append(node("span", card.cardId, "gantt-card-id"));
          const titleEl = node("span", card.title || card.cardId, "gantt-card-title");
          titleEl.title = card.title || card.cardId;
          line1.append(titleEl);

          const line2 = node("div", "", "gantt-card-line2");
          const assigneeText = card.assignedRole
            ? humanRoleName(card.assignedRole)
            : `可领: ${(card.eligibleRoles || []).map((r) => humanRoleName(r)).join(" / ")}`;
          const assigneeEl = node("span", assigneeText, "gantt-assignee-txt");
          assigneeEl.title = assigneeText;
          line2.append(assigneeEl);
          if (card.status === "executing" && Number(card.attempt || 0) > 1) {
            line2.append(node("span", `返工 ${card.attempt}/${card.maxAttempts || 3}`, "gantt-micro-badge is-rework"));
          } else if (card.status === "rescuing") {
            line2.append(node("span", "Codex 兜底", "gantt-micro-badge is-rescue"));
          } else if (card.status === "rescued_passed") {
            line2.append(node("span", "兜底通过", "gantt-micro-badge is-rescue"));
          } else if (grp.key === "red") {
            const runCount = Array.isArray(card.runs) && card.runs.length ? card.runs.length : (card.attempt || 1);
            line2.append(node("span", `×${runCount}`, "gantt-micro-badge is-red"));
          } else if (card.status === "queued") {
            line2.append(node("span", "待领", "gantt-micro-badge is-queued"));
          } else if (Number(card.attempt || 0) > 1 && grp.key === "green") {
            line2.append(node("span", `第${card.attempt}次通过`, "gantt-micro-badge is-green"));
          }
          copy.append(line1, line2);
          metaCell.append(copy);

          const track = node("div", "", "gantt-track");
          for (const tick of ticks.slice(1)) {
            const gl = node("span", "", "gantt-gridline");
            gl.style.left = `${tick.pct.toFixed(2)}%`;
            track.append(gl);
          }
          if (isLiveWindow) {
            const nl = node("span", "", "gantt-now-line");
            nl.style.left = `${nowPct}%`;
            track.append(nl);
          }

          const bindBarTooltip = (barEl, ttTitle, ttDur, ttMeta, ttErr) => {
            barEl.tabIndex = 0;
            barEl.setAttribute("aria-describedby", "gantt-tooltip");
            const openTip = (e) => showGanttTooltip(e, ttTitle, ttDur, ttMeta, ttErr);
            barEl.addEventListener("mouseenter", openTip);
            barEl.addEventListener("mousemove", positionGanttTooltip);
            barEl.addEventListener("mouseleave", hideGanttTooltip);
            barEl.addEventListener("focus", openTip);
            barEl.addEventListener("blur", hideGanttTooltip);
          };

          const runs = Array.isArray(card.runs) ? card.runs : [];
          if (card.status === "queued" && !runs.length) {
            const qSeg = node("div", "", "gantt-seg is-queued");
            qSeg.style.left = "1%";
            qSeg.style.width = `${Math.max(14, nowPct - 3).toFixed(2)}%`;
            qSeg.append(node("span", "排队等待空闲端领取", "gantt-seg-label"));
            bindBarTooltip(qSeg, `${card.cardId} · 待领取`, "", `${card.title || ""} · ${assigneeText}`, "");
            track.append(qSeg);
          } else if (runs.length) {
            for (const run of runs) {
              const startTs = validTs(run.startedAt) ? run.startedAt
                : (validTs(run.claimedAt) ? run.claimedAt
                  : (validTs(card.startedAt) ? card.startedAt : minTs));
              const endTs = validTs(run.endedAt) ? run.endedAt : maxTs;
              const rawLeft = scalePct(startTs);
              const rawRight = scalePct(endTs);
              const clampedW = Math.min(nowPct, Math.max(3.5, rawRight - rawLeft));
              const clampedL = Math.max(0, Math.min(rawLeft, nowPct - clampedW));
              const durText = formatGanttDuration(endTs - startTs);
              const visualState = (run.status === "executing" && run.kind !== "rescue" && Number(run.attempt || 0) > 1)
                ? "retrying"
                : (run.status || card.status);
              const seg = node("div", "", "gantt-seg is-" + visualState);
              seg.style.left = `${clampedL.toFixed(2)}%`;
              seg.style.width = `${clampedW.toFixed(2)}%`;
              const accent = node("span", "", "gantt-seg-accent");
              accent.setAttribute("aria-hidden", "true");
              const labelTxt = run.kind === "rescue"
                ? `兜底 · ${durText}`
                : (runs.length > 1 ? `#${run.attempt} · ${durText}` : durText);
              seg.append(accent, node("span", labelTxt, "gantt-seg-label"));
              const runCtx = { timeoutSeconds: run.timeoutSeconds ?? card.timeoutSeconds, errorDetail: run.errorDetail };
              const errTxt = blockedReasonDisplay(run.reasonCode, run.reasonZh, runCtx);
              bindBarTooltip(
                seg,
                `${card.cardId} · ${run.kind === "rescue" ? "Codex 兜底" : `第 ${run.attempt} 次`}`,
                durText,
                `${humanRoleName(run.role)} · ${poolStatusLabel(run.status, run.attempt, card.maxAttempts)}`,
                errTxt,
              );
              track.append(seg);
            }
          } else {
            const startTs = validTs(card.startedAt) ? card.startedAt : minTs;
            const endTs = validTs(card.endedAt) ? card.endedAt : maxTs;
            const rawLeft = scalePct(startTs);
            const clampedW = Math.min(nowPct, Math.max(10, scalePct(endTs) - rawLeft));
            const clampedL = Math.max(0, Math.min(rawLeft, nowPct - clampedW));
            const seg = node("div", "", "gantt-seg is-" + (card.status || "queued"));
            seg.style.left = `${clampedL.toFixed(2)}%`;
            seg.style.width = `${clampedW.toFixed(2)}%`;
            const accent = node("span", "", "gantt-seg-accent");
            accent.setAttribute("aria-hidden", "true");
            seg.append(accent, node("span", poolStatusLabel(card.status, card.attempt, card.maxAttempts), "gantt-seg-label"));
            bindBarTooltip(seg, `${card.cardId}`, "", `${assigneeText} · ${poolStatusLabel(card.status, card.attempt, card.maxAttempts)}`, blockedReasonDisplay(card.reasonCode, card.reasonZh, card));
            track.append(seg);
          }

          row.append(metaCell, track);
          rowWrap.append(row);

          if (expanded) {
            const drawer = node("div", "", "gantt-detail-drawer");
            drawer.id = drawerId;
            const inner = node("div", "", "gantt-detail-inner");
            const topBar = node("div", "", "gantt-detail-top");
            const metaInfo = [];
            if (typeof card.pathCount === "number") metaInfo.push(`独占路径 ${card.pathCount} 条`);
            metaInfo.push(`尝试 ${card.attempt || 0}/${card.maxAttempts || 3}`);
            topBar.append(node("span", metaInfo.join(" · ")));
            if (card.commitSha) {
              topBar.append(node("span", `commit ${String(card.commitSha).slice(0, 8)}`, "mono"));
            } else {
              topBar.append(node("span", poolStatusLabel(card.status, card.attempt, card.maxAttempts)));
            }
            inner.append(topBar);

            const RESCUE_SKIP_LABELS = {
              lead_rescue_circuit_tripped: "主控沙箱熔断",
              lead_excluded_by_card: "主控已被该卡排除",
              verify_hook_config_invalid: "验证配置无效",
              lead_offline_or_unconfigured: "主控未就绪",
            };
            const cardReason = blockedReasonDisplay(card.reasonCode, card.reasonZh, card);
            const rescueSkipText = typeof card.rescueSkippedReason === "string" && card.rescueSkippedReason.trim()
              ? (RESCUE_SKIP_LABELS[card.rescueSkippedReason.trim()] || card.rescueSkippedReason.trim())
              : "";
            if (cardReason || rescueSkipText) {
              const reasonBox = node("div", "", "gantt-detail-reason");
              const parts = [];
              if (cardReason) {
                const hasCode = card.reasonCode && cardReason.includes(card.reasonCode);
                parts.push(card.reasonCode && !hasCode ? `${cardReason} (${card.reasonCode})` : cardReason);
              }
              if (rescueSkipText) parts.push(`未兜底：${rescueSkipText}`);
              reasonBox.append(
                svgIcon("icon-alert-triangle"),
                node("span", parts.join(" · ")),
              );
              inner.append(reasonBox);
            }

            const formatVerifyFailure = (vf) => {
              if (!vf || typeof vf !== "object") return "";
              const name = typeof vf.checkName === "string" && vf.checkName.trim() ? vf.checkName.trim() : "verify";
              const exitPart = Number.isInteger(vf.exitCode) ? ` (exit ${vf.exitCode})` : "";
              const mutPart = vf.mutatedWorktree === true ? " · 工作树被写入" : "";
              const toPart = vf.timedOut === true ? " · 超时" : "";
              const prev = typeof vf.outputPreview === "string" ? vf.outputPreview.replace(/\s+/g, " ").trim().slice(0, 360) : "";
              return `${name}${exitPart}${mutPart}${toPart}${prev ? `: ${prev}` : ""}`;
            };
            const runsWrap = node("div", "", "gantt-detail-runs");
            if (runs.length) {
              for (const r of runs) {
                const rItem = node("div", "", "gantt-detail-run");
                const rLeft = node("div", "", "gantt-detail-run-left");
                rLeft.append(
                  agentAvatar(r.role, "is-xs"),
                  node("strong", r.kind === "rescue" ? `${humanRoleName(r.role)} 兜底` : `第 ${r.attempt} 次`),
                  node("span", humanRoleName(r.role)),
                  node("span", poolStatusLabel(r.status, r.attempt, card.maxAttempts), "gantt-micro-badge " + (
                    r.status === "passed" || r.status === "rescued_passed" ? "is-green"
                      : r.status === "rescuing" ? "is-rescue"
                        : r.status === "executing" ? (Number(r.attempt || 0) > 1 ? "is-rework" : "is-running")
                          : "is-red"
                  )),
                );
                if (r.warmHandoff === true) {
                  rLeft.append(node("span", "热接棒", "gantt-micro-badge is-rework"));
                }
                const rRight = node("div", "", "gantt-detail-run-right");
                const rCtx = { timeoutSeconds: r.timeoutSeconds ?? card.timeoutSeconds, errorDetail: r.errorDetail };
                const rReason = blockedReasonDisplay(r.reasonCode, r.reasonZh, rCtx);
                if (rReason) rRight.append(node("span", rReason));
                const rStart = validTs(r.startedAt) ? r.startedAt : r.claimedAt;
                const rEnd = validTs(r.endedAt) ? r.endedAt : maxTs;
                rRight.append(node("span", validTs(rStart) ? formatGanttDuration(rEnd - rStart) : "—"));
                rItem.append(rLeft, rRight);
                runsWrap.append(rItem);
                const vfText = formatVerifyFailure(r.verifyFailure);
                if (vfText) {
                  const vfRow = node("div", vfText, "gantt-detail-reason");
                  vfRow.title = typeof r.verifyFailure?.outputPreview === "string" ? r.verifyFailure.outputPreview : vfText;
                  runsWrap.append(vfRow);
                }
              }
            } else {
              const waitItem = node("div", "", "gantt-detail-run");
              waitItem.append(node("span", "尚未领取，空闲兼容端将自动接入。"));
              runsWrap.append(waitItem);
            }
            inner.append(runsWrap);

            const actRow = node("div", "", "gantt-detail-actions");
            actRow.append(node("span", pool.mode === "legacy" ? "旧静态分工兼容视图" : "按卡隔离执行 · 核验通过纳入终验"));
            const canGanttDiff = Boolean(
              card.assignedRole && isViewingLive && resolveTaskRef(activeTask)
              && (card.assignedRole !== snapLead
                || (pool.mode === "dynamic_pool" && (card.status === "rescued_passed" || card.rescueAttempted === true)))
            );
            if (canGanttDiff) {
              const diffBtn = node("button", "看改动", "kanban-card-action");
              diffBtn.type = "button";
              diffBtn.addEventListener("click", (event) => {
                event.stopPropagation();
                openDiffForRole(card.assignedRole, pool.mode === "dynamic_pool" ? card.cardId : "");
              });
              actRow.append(diffBtn);
            }
            inner.append(actRow);
            drawer.append(inner);
            rowWrap.append(drawer);
          }

          body.append(rowWrap);
        }
        section.append(body);
        canvas.append(section);
      }

      if (!renderedGroups) {
        const noMatch = node("div", "", "gantt-empty");
        noMatch.append(node("p", "当前筛选条件下暂无匹配子任务卡"));
        if (ctx.originFilter !== "all" || ctx.ganttRoleFilter || ctx.ganttGroupFilter) {
          const resetBtn = node("button", "重置筛选并显示全部", "button button-secondary");
          resetBtn.type = "button";
          resetBtn.addEventListener("click", () => {
            ctx.originFilter = "all";
            ctx.ganttRoleFilter = "";
            ctx.ganttGroupFilter = "";
            for (const b of ctx.originButtons) {
              const active = (b.dataset.origin || "all") === "all";
              b.classList.toggle("is-active", active);
              b.setAttribute("aria-pressed", String(active));
            }
            renderKanban();
          });
          noMatch.append(resetBtn);
        }
        canvas.append(noMatch);
      }

      viewport.append(canvas);

      const footer = node("div", "", "gantt-footer");
      const legend = node("div", "", "gantt-legend");
      for (const [clsName, lbl] of [
        ["is-ok", "绿灯"],
        ["is-run", "执行中"],
        ["is-rework", "返工"],
        ["is-rescue", "兜底"],
        ["is-red", "红灯"],
        ["is-q", "待领"],
      ]) {
        const item = node("span", "", "gantt-legend-item");
        const sw = node("i", "", "gantt-legend-swatch " + clsName);
        sw.setAttribute("aria-hidden", "true");
        item.append(sw, document.createTextNode(lbl));
        legend.append(item);
      }
      footer.append(legend);

      todosGantt.replaceChildren(summaryShell, viewport, footer);
      if (prevScrollTop || prevScrollLeft) {
        viewport.scrollTop = prevScrollTop;
        viewport.scrollLeft = prevScrollLeft;
      }
      if (prevFocusKey) {
        for (const el of todosGantt.querySelectorAll("[data-gantt-focus-key]")) {
          if (el.dataset.ganttFocusKey === prevFocusKey) {
            el.focus({ preventScroll: true });
            break;
          }
        }
      }
    }

    function renderBoardDiffView(task, snapshot, hasSnapshotView) {
      const todosDiffView = ctx.todosDiffView;
      if (!todosDiffView) return;
      const artifactLabels = { code: "代码改动", research: "资料调研", consult: "只读咨询", file: "文件交付", controlled_op: "受控操作" };
      const artType = String(task?.artifactType || (hasSnapshotView ? snapshot?.task?.artifactType : "") || "code").trim().toLowerCase() || "code";
      const isCodeTask = artType === "code";

      const nodes = [];
      const hero = node("div", "", "u1-result-hero");
      hero.append(node("h3", isCodeTask ? "代码改动与独立审查" : "交付核对与独立审查"));
      const openBtn = node("button", isCodeTask ? "打开完整对比与审查" : "查看审查记录", "button workbench-primary");
      openBtn.type = "button";
      openBtn.addEventListener("click", () => {
        if (isCodeTask && hasSnapshotView && ctx.chatDiffBtn && !ctx.chatDiffBtn.hidden) ctx.chatDiffBtn.click();
        else ctx.railReview?.click();
      });
      hero.append(openBtn);
      nodes.push(hero);

      if (!isCodeTask) {
        const nonCodeCard = node("div", "", "u1-result-card");
        nonCodeCard.append(
          node("strong", `当前任务为「${artifactLabels[artType] || artType}」，不涉及代码 Diff`),
          node("small", "非代码类任务不会产生 Git worktree 代码改动；请切换到「成果」核对交回正文与依据，或点击右上角查看独立审查记录。"),
        );
        nodes.push(nonCodeCard);
        todosDiffView.replaceChildren(...nodes);
        return;
      }

      const pool = hasSnapshotView ? snapshot?.task?.dispatchPool : null;
      const isDynamic = pool?.mode === "dynamic_pool" && Array.isArray(pool.cards);
      const snapLead = hasSnapshotView ? getSnapshotLeadRole(snapshot) : "";
      const summaryCard = node("div", "", "u1-result-card");

      if (hasSnapshotView && isDynamic) {
        const returnedCards = pool.cards.filter((c) => {
          if (!c || !c.assignedRole) return false;
          const st = String(c.status || "");
          const hasDiffEvidence = Boolean(
            c.commitSha
            || (Array.isArray(c.delivery?.changedFiles) && c.delivery.changedFiles.length > 0)
            || Number(c.delivery?.diffStats?.filesChanged || 0) > 0
          );
          return st === "passed" || st === "rescued_passed" || hasDiffEvidence;
        });
        if (returnedCards.length > 0) {
          const uniqueRoles = [...new Set(returnedCards.map((c) => c.assignedRole))];
          summaryCard.append(
            node("strong", `当前共有 ${returnedCards.length} 张代码卡已交回改动（涉及 ${uniqueRoles.length} 个成员）`),
            node("div", `涉及成员：${uniqueRoles.map((r) => humanRoleName(r)).join(" · ")}`),
            node("small", "可点击下方单卡直接打开并排/统一 Diff，或点击右上角发起多视角只读评审会。"),
          );
          nodes.push(summaryCard);
          for (const c of returnedCards) {
            const item = node("div", "", "u1-result-card");
            const stats = formatDeliveryDiffStats(c.delivery);
            item.append(
              node("strong", `${c.cardId || ""} · ${c.title || "代码卡"}`),
              node("small", `${humanRoleName(c.assignedRole)}${stats ? ` · ${stats}` : ""}${c.commitSha ? ` · ${String(c.commitSha).slice(0, 8)}` : ""}`),
            );
            const btn = node("button", "查看该卡改动", "kanban-card-action");
            btn.type = "button";
            btn.addEventListener("click", () => openDiffForRole(c.assignedRole, c.cardId));
            item.append(btn);
            const reportedFiles = Array.isArray(c.delivery?.changedFiles)
              ? c.delivery.changedFiles.map((f) => String(f || "").trim()).filter(Boolean)
              : [];
            if (reportedFiles.length > 0) {
              const filesBox = node("details", "", "u1-card-files-index");
              filesBox.append(node("summary", `本卡上报文件 ${reportedFiles.length}`));
              const chipList = node("div", "", "u1-card-files-list");
              for (const fPath of reportedFiles.slice(0, 40)) {
                const chip = node("button", fPath, "u1-card-file-chip");
                chip.type = "button";
                chip.setAttribute?.("data-i18n-skip", "1");
                chip.title = fPath;
                chip.addEventListener("click", () => openDiffForRole(c.assignedRole, c.cardId, fPath));
                chipList.append(chip);
              }
              if (reportedFiles.length > 40) {
                chipList.append(node("span", `还有 ${reportedFiles.length - 40} 个文件`, "diff-file-index-scope"));
              }
              filesBox.append(chipList);
              item.append(filesBox);
            }
            nodes.push(item);
          }
        } else {
          summaryCard.append(
            node("strong", "尚未有代码卡片交回改动"),
            node("small", "代码卡片在独立 Git worktree 完成改动并交回后，将在此列出可对比的卡片与成员。"),
          );
          nodes.push(summaryCard);
        }
      } else if (hasSnapshotView) {
        const agents = Array.isArray(snapshot?.agents) ? snapshot.agents : [];
        const returnedAgents = agents.filter((a) => {
          if (!a?.id || a.id === snapLead) return false;
          const st = String(a.status || "").toLowerCase();
          return ["returned", "accepted", "done", "completed"].includes(st)
            || (Array.isArray(a.receipts) && a.receipts.length > 0)
            || Boolean(a.commitSha || a.headSha);
        });
        if (returnedAgents.length > 0) {
          summaryCard.append(
            node("strong", `当前共有 ${returnedAgents.length} 份成员改动可对比`),
            node("div", `涉及成员：${returnedAgents.map((a) => humanRoleName(a.id, a.name)).join(" · ")}`),
            node("small", "点击右上角「打开完整对比与审查」可查看并排/统一 Diff、发起多视角只读评审会或一键转返工。"),
          );
        } else {
          summaryCard.append(
            node("strong", "尚未有成员交回代码改动"),
            node("small", "成员在独立 Git worktree 产生改动并交回后，将在此列出并开放并排/统一对比。"),
          );
        }
        nodes.push(summaryCard);
      } else {
        summaryCard.append(
          node("strong", "当前尚无可对比代码改动"),
          node("small", "代码卡片在独立 Git worktree 产生改动并交回后，将在此列出涉及成员并开放并排/统一对比。"),
        );
        nodes.push(summaryCard);
      }
      todosDiffView.replaceChildren(...nodes);
    }

    return {
      hideGanttTooltip,
      formatGanttDuration,
      formatGanttTick,
      normalizeGanttPool,
      positionGanttTooltip,
      showGanttTooltip,
      renderGantt,
      renderBoardDiffView,
    };
  }

  const api = Object.freeze({
    createWorkbenchGantt,
    formatGanttDuration,
    formatGanttTick,
  });

  if (root && typeof root === "object") {
    root.TEAMUP_WORKBENCH_GANTT = api;
  }
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this));
