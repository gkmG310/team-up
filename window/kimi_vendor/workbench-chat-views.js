/* Team Up Workbench — Result View, Chat Signatures, Delivery Formatters & Decision Strip Module (zero-build, CSP-compliant). */
(function attachWorkbenchChatViews(root) {
  "use strict";

  function createWorkbenchChatViews(ctx) {
    const {
      node,
      agentAvatar,
      humanRoleName,
      displayTaskTitle,
      isTaskAcceptedNow,
      isGenericConclusionSummary,
      formatDeliveryDiffStats,
      poolStatusLabel,
      parseReceiptAttempt,
      formatLiveProgressLine,
      roleMiniQuotaInfo,
      currentUiLocale,
      getEffectiveSnapshot,
      canLoadTaskDiff,
      isTerminalTaskStatus,
      isActiveLiveSnapshotTask,
      taskHasPendingApproval,
      dynamicLeadRoles,
      dynamicModeRoles,
      resolveTaskRef,
      authoritativeTaskProjectId,
      findActiveTask,
      renderTaskChatHistory,
      renderTaskBriefPanel,
      updateU1TopicAndStage,
      loadTaskConclusions,
      apiJson,
      showToast,
      _setBoundedMap,
    } = ctx;

    function renderBoardResultView(task, snapshot, hasSnapshotView) {
      const todosResultView = ctx.todosResultView;
      if (!todosResultView) return;
      const artifactLabels = { code: "代码改动", research: "资料调研", consult: "只读咨询", file: "文件交付", controlled_op: "受控操作" };
      const artType = String(task?.artifactType || (hasSnapshotView ? snapshot?.task?.artifactType : "") || "code").trim().toLowerCase() || "code";
      const artLabel = artifactLabels[artType] || artType;
      const isNonCode = Boolean(artType && artType !== "code");
      const taskIsAccepted = isTaskAcceptedNow(task, hasSnapshotView ? snapshot : null);

      const isGenericSummary = isGenericConclusionSummary;
      const pickRicherSummary = (cur, next) => {
        const a = String(cur || "").trim();
        const b = String(next || "").trim();
        if (!b) return a;
        if (!a || (isGenericSummary(a) && !isGenericSummary(b))) return b;
        return b.length > a.length && isGenericSummary(a) ? b : a;
      };
      const normalizeList = (arr) => {
        if (!Array.isArray(arr)) return [];
        return arr
          .map((x) => (typeof x === "string" ? x.trim() : String(x?.text || x?.label || x?.path || "").trim()))
          .filter(Boolean);
      };
      const normalizeFilePaths = (arr) => {
        if (!Array.isArray(arr)) return [];
        const seen = new Set();
        const out = [];
        for (const x of arr) {
          const raw = typeof x === "string" ? x : String(x?.path || x?.label || "");
          const norm = raw.trim().replace(/\\/g, "/");
          if (!norm || seen.has(norm)) continue;
          seen.add(norm);
          out.push(norm);
        }
        return out;
      };

      const entries = [];
      const byKey = new Map();
      const upsertEntry = (key, data) => {
        if (!key) return;
        const existing = byKey.get(key);
        if (!existing) {
          const created = {
            key,
            cardId: data.cardId || "",
            attempt: Number(data.attempt || 0) || 0,
            receiptId: data.receiptId || "",
            roleId: data.roleId || "",
            roleName: data.roleName || (data.roleId ? humanRoleName(data.roleId) : ""),
            title: data.title || "",
            summary: String(data.summary || "").trim(),
            citations: [...new Set(normalizeList(data.citations))],
            files: normalizeFilePaths(data.files),
            checkText: String(data.checkText || "").trim(),
            diffStatsText: String(data.diffStatsText || "").trim(),
            modelLabel: String(data.modelLabel || "").trim(),
            statusLabel: String(data.statusLabel || "").trim(),
          };
          byKey.set(key, created);
          entries.push(created);
          return;
        }
        if (!existing.cardId && data.cardId) existing.cardId = data.cardId;
        if (!existing.receiptId && data.receiptId) existing.receiptId = data.receiptId;
        if (!existing.roleId && data.roleId) existing.roleId = data.roleId;
        if (!existing.roleName && (data.roleName || data.roleId)) {
          existing.roleName = data.roleName || humanRoleName(data.roleId);
        }
        if (data.title && (!existing.title || existing.title === "结论" || existing.title === "交付成果")) {
          existing.title = data.title;
        }
        existing.summary = pickRicherSummary(existing.summary, data.summary);
        for (const c of normalizeList(data.citations)) {
          if (!existing.citations.includes(c)) existing.citations.push(c);
        }
        for (const f of normalizeFilePaths(data.files)) {
          if (!existing.files.includes(f)) existing.files.push(f);
        }
        if (!existing.checkText && data.checkText) existing.checkText = String(data.checkText).trim();
        if (!existing.diffStatsText && data.diffStatsText) existing.diffStatsText = String(data.diffStatsText).trim();
        if (!existing.modelLabel && data.modelLabel) existing.modelLabel = String(data.modelLabel).trim();
        if (!existing.statusLabel && data.statusLabel) existing.statusLabel = String(data.statusLabel).trim();
      };

      const rawConclusionSources = [];
      if (task?.conclusionsByReceiptId instanceof Map) {
        for (const item of task.conclusionsByReceiptId.values()) rawConclusionSources.push(item);
      } else if (task?.conclusionsByReceiptId && typeof task.conclusionsByReceiptId === "object") {
        for (const item of Object.values(task.conclusionsByReceiptId)) rawConclusionSources.push(item);
      }
      for (const ev of (task?.events || [])) {
        if (ev?.kind === "conclusion") rawConclusionSources.push(ev);
      }

      const pool = hasSnapshotView ? snapshot?.task?.dispatchPool : null;
      const isDynamicPool = Boolean(pool?.mode === "dynamic_pool" && Array.isArray(pool.cards));
      const cards = isDynamicPool ? pool.cards : [];
      const poolCardById = new Map();
      for (const c of cards) {
        const cid = String(c?.cardId || "").trim();
        if (cid) poolCardById.set(cid, c);
      }

      for (let idx = 0; idx < cards.length; idx += 1) {
        const c = cards[idx];
        if (!c || typeof c !== "object") continue;
        const isCurrentPassed = c.status === "passed" || c.status === "rescued_passed";
        if (!isCurrentPassed) continue;
        const cid = String(c.cardId || "").trim();
        const key = cid ? `card:${cid}` : `pool-idx:${idx}`;
        const roleId = String(c.assignedRole || "").trim();
        const attempt = Number(c.attempt || 0) || 0;
        const commitCite = typeof c.commitSha === "string" && c.commitSha.length >= 7 ? [c.commitSha.slice(0, 8)] : [];
        const verifyPassed = Number(c.delivery?.verifyPassedCount || 0);
        const checkText = isNonCode
          ? (taskIsAccepted ? "产物已验收" : "产物已交回 · 待按类型验收")
          : (verifyPassed > 0 ? `验证通过 (${verifyPassed} 项)` : "封存核验通过");
        upsertEntry(key, {
          cardId: cid,
          attempt,
          roleId,
          roleName: roleId ? humanRoleName(roleId) : "待认领",
          title: cid && c.title ? `${cid} · ${c.title}` : (c.title || cid || "交付卡片"),
          summary: String(c.delivery?.deliverySummary || "").trim(),
          citations: commitCite,
          files: c.delivery?.changedFiles || [],
          checkText,
          diffStatsText: formatDeliveryDiffStats(c.delivery),
          modelLabel: typeof c.delivery?.actualModel === "string" ? c.delivery.actualModel : "",
          statusLabel: taskIsAccepted ? "已验收" : poolStatusLabel(c.status, c.attempt, c.maxAttempts),
        });
      }

      let anonIdx = 0;
      for (const item of rawConclusionSources) {
        if (!item || typeof item !== "object") continue;
        const cardId = String(item.cardId || "").trim();
        const receiptId = String(item.receiptId || item.receipt_id || item.publicRef || item.id || "").trim();
        const itemAttempt = Number(item.attempt || parseReceiptAttempt(receiptId) || 0) || 0;
        const roleId = String(item.roleId || item.role || item.senderRole || "").trim();
        const roleName = String(item.roleName || (roleId ? humanRoleName(roleId) : "")).trim();
        const rawTitle = String(item.cardTitle || item.title || item.badgeText || "").trim();
        const title = rawTitle || (cardId ? `卡片 ${cardId}` : "交付结论");
        const summary = String(item.summaryText || item.summary || item.conclusion || item.text || "").trim();
        const citations = [
          ...normalizeList(item.citations),
          ...normalizeList(item.evidence),
        ];
        const files = normalizeFilePaths(item.files || item.changedFiles);

        if (isDynamicPool && cardId && poolCardById.has(cardId)) {
          const snapCard = poolCardById.get(cardId);
          if (snapCard.status !== "passed" && snapCard.status !== "rescued_passed") {
            continue;
          }
          const cardAttempt = Number(snapCard.attempt || 0) || 0;
          const cardRole = String(snapCard.assignedRole || "").trim();
          if (itemAttempt > 0 && cardAttempt > 0 && itemAttempt !== cardAttempt) {
            continue;
          }
          if (roleId && cardRole && roleId !== cardRole) {
            continue;
          }
          if (itemAttempt === 0 && cardAttempt > 1) {
            const cardCommitShort = typeof snapCard.commitSha === "string" && snapCard.commitSha.length >= 7
              ? snapCard.commitSha.slice(0, 8) : "";
            const matchesCommit = cardCommitShort && citations.some((c) => c.includes(cardCommitShort));
            const cardDelSum = String(snapCard.delivery?.deliverySummary || "").trim();
            const matchesSummary = cardDelSum && summary === cardDelSum;
            if (!matchesCommit && !matchesSummary) {
              continue;
            }
          }
          upsertEntry(`card:${cardId}`, {
            cardId,
            attempt: cardAttempt,
            receiptId,
            roleId: cardRole || roleId,
            roleName: cardRole ? humanRoleName(cardRole) : roleName,
            title,
            summary,
            citations,
            files,
            checkText: item.checkText || "",
            diffStatsText: item.diffStatsText || "",
            modelLabel: item.modelLabel || "",
          });
          continue;
        }

        const key = cardId
          ? `card:${cardId}`
          : (receiptId ? `receipt:${receiptId}` : `conc:${roleId}:${anonIdx++}`);
        upsertEntry(key, {
          cardId,
          attempt: itemAttempt,
          receiptId,
          roleId,
          roleName,
          title,
          summary,
          citations,
          files,
          checkText: item.checkText || "",
          diffStatsText: item.diffStatsText || "",
          modelLabel: item.modelLabel || "",
        });
      }

      const nodes = [];
      const hero = node("div", "", "u1-result-hero");
      hero.append(node("h3", task ? displayTaskTitle(task) : "成果工作区"));
      const heroBadges = node("div", "", "u1-result-hero-badges");
      heroBadges.append(node("span", artLabel, "conc-pill"));
      if (entries.length) {
        heroBadges.append(node("span", `共 ${entries.length} 项`, "conc-pill"));
      }
      hero.append(heroBadges);
      nodes.push(hero);

      if (entries.length) {
        for (const item of entries) {
          const card = node("div", "", "u1-result-card");
          if (item.cardId) card.dataset.cardId = item.cardId;
          const author = item.roleName || (item.roleId ? humanRoleName(item.roleId) : "成员");
          const headingText = item.title && item.title.includes(author)
            ? item.title
            : `${author} · ${item.title || "交付结论"}`;
          card.append(
            node("strong", headingText),
            node("div", item.summary || "已完成交回"),
          );
          if (item.citations.length) {
            card.append(node("small", `依据：${item.citations.join(" · ")}`));
          }
          if (item.files.length) {
            card.append(node("small", `文件：${item.files.slice(0, 6).join(" · ")}${item.files.length > 6 ? ` 等 ${item.files.length} 个` : ""}`));
          }
          const resolvedCheckText = (taskIsAccepted && item.checkText && item.checkText.includes("待按类型验收"))
            ? "产物已验收"
            : (taskIsAccepted && isNonCode && !item.checkText ? "产物已验收" : item.checkText);
          const resolvedStatus = taskIsAccepted && item.statusLabel && item.statusLabel.includes("绿灯")
            ? "已验收"
            : item.statusLabel;
          const metaParts = [
            resolvedStatus ? `状态：${resolvedStatus}` : "",
            resolvedCheckText || "",
            item.diffStatsText || "",
            item.modelLabel ? `模型：${item.modelLabel}` : "",
          ].filter(Boolean);
          if (metaParts.length) {
            card.append(node("small", metaParts.join(" · ")));
          }
          nodes.push(card);
        }
      } else {
        const empty = node("div", "", "u1-result-card");
        empty.append(
          node("strong", task ? "当前暂无阶段成果" : "等待开始新协作"),
          node("small", task
            ? "成员完成交回、记录短结论或产物验收后，将在此集中展示真实成果与依据。"
            : "在左侧输入任务目标后，可在此直接查看交付成果、切换到看板追踪多卡进度，或在改动页核对 Diff。"),
        );
        nodes.push(empty);
      }
      todosResultView.replaceChildren(...nodes);
    }

    function renderPlanList(task, routingEv) {
      const planList = node("div", "", "chat-plan-list");
      const doneLabel = task?.acceptanceState === "accepted_historical"
        ? "历史已验收"
        : task?.acceptanceState === "accepted_verified"
          ? "已验收"
          : "已完成";
      const warnLabel = task?.acceptanceState === "accepted_unchecked" ? "当前未核" : "已验收 · 待核";
      const subtaskStatusMap = {
        backlog: ["待开始", "is-backlog"],
        standby: ["候补待命 (0卡)", "is-backlog"],
        busyOther: ["执行他务", "is-executing"],
        queued: ["排队中", "is-backlog"],
        pending: ["待批准", "is-backlog"],
        executing: ["进行中", "is-executing"],
        review: ["已完成", "is-review"],
        done: [doneLabel, "is-done"],
        warn: [warnLabel, "is-warn"],
      };
      const planEntries = Object.entries(routingEv.draft?.plan || {});
      for (const [roleId, desc] of planEntries) {
        if (!desc) continue;
        const roleName = humanRoleName(roleId);
        const row = node("div", "", "chat-plan-item");
        const stKey = routingEv.subtaskStates?.[roleId] || "backlog";
        const [baseLabel, stCls] = subtaskStatusMap[stKey] || ["待开始", "is-backlog"];
        const stLabel = stKey === "queued" && routingEv.queueLabel ? routingEv.queueLabel : baseLabel;

        const rightWrap = node("div", "", "chat-plan-right");
        rightWrap.style.display = "inline-flex";
        rightWrap.style.alignItems = "center";
        rightWrap.style.gap = "6px";
        rightWrap.append(node("span", stLabel, "chat-plan-state " + stCls));

        if (task?.kind !== "live") {
          task.pinnedRoles = task.pinnedRoles || new Set();
          const isPinned = task.pinnedRoles.has(roleId);
          const pinBtn = node("button", isPinned ? "已锁定" : "锁定", "chat-plan-pin-btn" + (isPinned ? " is-pinned" : ""));
          pinBtn.type = "button";
          pinBtn.title = "多轮调整时保留该成员分工不被覆盖";
          pinBtn.addEventListener("click", () => {
            if (task.pinnedRoles.has(roleId)) task.pinnedRoles.delete(roleId);
            else task.pinnedRoles.add(roleId);
            renderTaskChatHistory(task);
          });
          rightWrap.append(pinBtn);
        }

        row.append(
          agentAvatar(roleId, "is-sm"),
          node("span", roleName, "chat-plan-who"),
          node("span", desc, "chat-plan-desc"),
          rightWrap,
        );
        planList.append(row);
      }
      return planList;
    }

    function buildChatEventSignature(ev, task) {
      if (!ev || typeof ev !== "object") return null;
      if (ev.collapsibleSystem) {
        return [
          "sys",
          ev.foldId || "",
          ev.roleName || "",
          ev.summaryText || "",
          ev.text || "",
          ev.badgeText || "",
          ev.timeText || "",
        ];
      }
      switch (ev.kind) {
        case "user":
          return [
            "user",
            ev.text || "",
            ev.deliveryState || "",
            ev.deliveryReason || "",
            ev.recipientRole || "",
            Boolean(ev.cliAgent),
            Boolean(ev.localNote),
          ];
        case "lead-thinking":
          return ["lead-thinking", ev.headline || "", Boolean(ev.open), ev.steps || []];
        case "routing":
          return [
            "routing",
            ev.state || "",
            ev.queueLabel || "",
            ev.draft?.title || "",
            ev.draft?.plan || null,
            ev.subtaskStates || null,
          ];
        case "worker-report":
          return [
            "worker-report",
            ev.roleId || "",
            ev.roleName || "",
            ev.executionMode || "",
            ev.badgeText || "",
            ev.timeText || "",
            ev.summaryText || "",
            Boolean(ev.isSystemSummary),
            Boolean(ev.canDiff),
            ev.cardId || "",
            formatLiveProgressLine(ev.liveProgress) || "",
            String(ev.liveProgress?.phase || ""),
          ];
        case "lead-discuss": {
          const cardDiscId = ev.discussionId || ev.discussionState?.discussionId || task?.discussionId || "_default";
          const discStateById = task?.discussionStates?.[cardDiscId] || null;
          return [
            "lead-discuss",
            ev.streamId || "",
            Boolean(ev.streaming),
            ev.source || "",
            ev.controllerUsed || "",
            ev.leadRole || "",
            ev.mode || "",
            ev.streamStatus || "",
            ev.thinking || "",
            Boolean(ev.thinkingOpen),
            ev.reply || "",
            ev.warnings || [],
            ev.activeRosterMode || "",
            ev.selectedRoles || [],
            ev.dispatchIntendedRoles || [],
            ev.bakeoffIntendedRoles || [],
            ev.readyToDispatch !== false,
            Number(ev.stateSeq || ev.discussionState?.stateSeq || 0),
            Boolean(ev.discussionState?.dispatchLocked),
            Boolean(discStateById ? discStateById.dispatchLocked : task?.discussionState?.dispatchLocked),
            Number(discStateById?.stateSeq || task?.discussionState?.stateSeq || 0),
            Boolean(ev.dispatchDraft),
          ];
        }
        case "bakeoff-summary":
          return [
            "bakeoff-summary",
            ev.source || "",
            ev.controllerUsed || "",
            ev.taskRef || "",
            ev.summary || "",
            ev.recommendedRole || "",
            ev.recommendation || "",
            ev.comparison || [],
          ];
        case "lead-summary":
          return ["lead-summary", ev.actionKind || "", ev.statusLabel || "", Boolean(ev.approved), ev.text || ""];
        case "action-plan": {
          const bp = ev.blueprint || task?.blueprint || null;
          const quotaBits = bp?.plan
            ? Object.keys(bp.plan).map((r) => {
                const info = roleMiniQuotaInfo(r);
                return [r, info.label, info.pct];
              })
            : [];
          return [
            "action-plan",
            Boolean(ev.superseded),
            bp?.blueprintId || "",
            bp?.revision || 0,
            bp?.leadRole || ctx.currentLeadRole || "",
            bp?.pathsResolved !== false,
            bp?.gates || null,
            bp?.plan || null,
            quotaBits,
          ];
        }
        case "conclusion":
          return [
            "conclusion",
            ev.roleId || "",
            ev.roleName || "",
            ev.badgeText || "",
            ev.timeText || "",
            ev.cardTitle || "",
            ev.summaryText || "",
            ev.files || [],
            ev.diffStatsText || "",
            ev.checkText || "",
            ev.checkPassed !== false,
            ev.modelLabel || "",
            Boolean(ev.downgraded),
            ev.citations || [],
            Boolean(ev.canDiff),
            ev.cardId || "",
          ];
        default:
          return [ev.kind || "", ev.text || "", ev.summaryText || ""];
      }
    }

    function buildChatRenderSignature(task) {
      const locale = currentUiLocale();
      if (!task) return JSON.stringify({ id: "", locale, empty: true });
      const effSnap = getEffectiveSnapshot(task).snapshot;
      const pinned = task.pinnedRoles ? [...task.pinnedRoles].sort().join(",") : "";
      const hostModes = ctx.hostModes;
      return JSON.stringify({
        id: task.id || "",
        locale,
        kind: task.kind || "",
        status: task.status || "",
        archived: Boolean(task.archived),
        acceptanceState: task.acceptanceState || "",
        pendingStrict: Boolean(task.pendingStrict),
        liveTaskId: task.liveTaskId || "",
        draftTurns: task.draftTurns?.length || 0,
        canDiff: canLoadTaskDiff(task),
        acceptedNow: isTaskAcceptedNow(task),
        terminalNow: isTerminalTaskStatus(task),
        activeLive: isActiveLiveSnapshotTask(task),
        pendingApproval: taskHasPendingApproval(task, effSnap),
        diffOpts: ctx.diffRole?.options?.length || 0,
        bpFocus: ctx.activeDrawer === "blueprint" ? ctx.blueprintFocusRole : "",
        pinned,
        routingState: task._routingEvent?.state || "",
        bpId: task.blueprint?.blueprintId || "",
        bpRev: task.blueprint?.revision || 0,
        g2: task.gateStates?.gate2?.status || "",
        g3: task.gateStates?.gate3?.status || "",
        suggesting: Boolean(ctx.suggesting),
        submitting: Boolean(ctx.submitting),
        leads: dynamicLeadRoles().join(","),
        modeRoles: dynamicModeRoles().join(","),
        hostModes: hostModes && typeof hostModes === "object"
          ? Object.keys(hostModes).sort().map((r) => `${r}:${hostModes[r]?.mode || ""}`).join(",")
          : "",
        events: (task.events || []).map((ev) => buildChatEventSignature(ev, task)),
      });
    }

    function appendDeliverySummary(parent, text) {
      const raw = String(text || "").replace(/\r\n?/g, "\n");
      const fencePattern = /```([\s\S]*?)```/g;
      let cursor = 0;
      let match;
      const unescapeOutsideCode = (segment) => {
        if (segment.includes("\n")) return segment;
        return segment.replace(/(?<![A-Za-z]:)\\n(?![A-Za-z0-9_.-]+(?:[\\/]|[.](?:py|ts|tsx|js|jsx|json|md|txt|ps1|yaml|yml|css|html|exe|dll)\b))/g, "\n");
      };
      const appendText = (value) => {
        const content = unescapeOutsideCode(value).trim();
        if (!content) return;
        const paragraph = node("p", "", "conc-line");
        paragraph.textContent = content;
        parent.append(paragraph);
      };
      while ((match = fencePattern.exec(raw)) !== null) {
        appendText(raw.slice(cursor, match.index));
        const codeText = match[1]
          .replace(/^[ \t]*[\w+#.-]+[ \t]*\n/, "")
          .replace(/^\n/, "")
          .replace(/\n$/, "");
        const pre = document.createElement("pre");
        pre.className = "conc-line conc-code";
        const code = document.createElement("code");
        code.textContent = codeText;
        pre.append(code);
        parent.append(pre);
        cursor = fencePattern.lastIndex;
      }
      appendText(raw.slice(cursor));
    }

    function formatDeliveryReceipt(ev) {
      if (!ev) return null;
      const state = String(ev.deliveryState || "").toLowerCase();
      const recip = ev.recipientRole ? `@${humanRoleName(ev.recipientRole)}` : "";
      if (ev.cliAgent) return { text: "CLI Agent · 工作台记录", cls: "" };
      if (state === "delivered") {
        return { text: recip ? `已送达 ${recip}` : "已送达", cls: "is-delivered" };
      }
      if (state === "queued") {
        const suffix = ev.deliveryReason === "queued_for_next_safe_boundary" ? "下一安全边界投递" : "等待定向投递";
        return { text: `排队中 · ${suffix}${recip ? ` ${recip}` : ""}`, cls: "is-queued" };
      }
      if (state === "undelivered") {
        const r = String(ev.deliveryReason || "");
        const why = r === "host_disabled"
          ? "成员已禁用"
          : r === "task_inactive"
            ? "任务未运行"
            : r.startsWith("host_unavailable:")
              ? `端不可用（${r.split(":")[1] || "offline"}）`
              : r.startsWith("unknown_role:")
                ? "未识别角色"
                : "未送达";
        return { text: `未送达${recip ? ` ${recip}` : ""} · ${why}`, cls: "is-undelivered" };
      }
      if (ev.localNote || state === "local_note") {
        return { text: "本地备注 · 未派发宿主", cls: "" };
      }
      return null;
    }

    function buildDeterministicBrief(task) {
      if (!task) return null;
      if (task.brief && typeof task.brief === "object") return task.brief;
      const changed = [];
      const blocked = [];
      const pendingDecisions = [];
      for (const ev of (task.events || [])) {
        if (ev.kind === "conclusion") changed.push(`${ev.roleName || humanRoleName(ev.roleId)}：${ev.summaryText || "已交回成果"}`);
        else if (ev.kind === "worker-report" && ev.tone === "blocked") blocked.push(`${ev.roleName || humanRoleName(ev.roleId)}：${ev.summaryText || "受阻"}`);
      }
      for (const d of (task.decisions || [])) {
        if (d && d.status === "pending") pendingDecisions.push(d);
      }
      const nextSteps = pendingDecisions.length
        ? [`有 ${pendingDecisions.length} 项待拍板决定需确认`]
        : [task.status === "done" ? "任务已完成验收" : "推进中，可随时查看看板或发送 @追问"];
      return {
        changed: changed.slice(-6),
        pendingDecisions,
        blocked: blocked.slice(-4),
        nextSteps,
        issueVersion: task.issueVersion || 1,
        modelCalls: 0,
      };
    }

    function renderTaskDecisionStrip(task) {
      const chatDecisionStrip = ctx.chatDecisionStrip;
      if (!chatDecisionStrip) return;
      const pending = Array.isArray(task?.decisions)
        ? task.decisions.filter((d) => d && d.status === "pending" && !String(d.decisionId || "").startsWith("approval:"))
        : [];
      if (!task || !pending.length || task.archived) {
        chatDecisionStrip.hidden = true;
        chatDecisionStrip.replaceChildren();
        return;
      }
      chatDecisionStrip.hidden = false;
      chatDecisionStrip.replaceChildren();

      const decisionPreviewByKey = ctx.decisionPreviewByKey;
      const confirmingDecisionKeys = ctx.confirmingDecisionKeys;
      const taskRef = resolveTaskRef(task);
      const projId = authoritativeTaskProjectId(task, getEffectiveSnapshot(task).snapshot);
      for (const dec of pending) {
        const decKey = `${task.id}::${dec.decisionId}`;
        const decVer = Number.isInteger(dec.issueVersion) && dec.issueVersion >= 1
          ? dec.issueVersion
          : (Number.isInteger(task.issueVersion) && task.issueVersion >= 1 ? task.issueVersion : 1);
        const rawOpts = Array.isArray(dec.options) ? dec.options : [];
        const normOpts = rawOpts.map((rawOpt) => ({
          id: typeof rawOpt === "string" ? rawOpt : String(rawOpt.id || rawOpt.label || ""),
          label: typeof rawOpt === "string" ? rawOpt : String(rawOpt.label || rawOpt.id || ""),
          impact: typeof rawOpt === "object" && rawOpt ? String(rawOpt.impact || "").trim() : "",
          reason: typeof rawOpt === "object" && rawOpt ? String(rawOpt.reason || "").trim() : "",
          evidenceRefs: typeof rawOpt === "object" && rawOpt && Array.isArray(rawOpt.evidenceRefs)
            ? rawOpt.evidenceRefs.map((e) => String(e || "").trim()).filter(Boolean)
            : [],
        })).filter((o) => o.id);
        const rawPreview = decisionPreviewByKey.get(decKey);
        let previewOpt = "";
        if (rawPreview && typeof rawPreview === "object") {
          if (rawPreview.issueVersion === decVer && normOpts.some((o) => o.id === rawPreview.optionId)) {
            previewOpt = rawPreview.optionId;
          } else {
            decisionPreviewByKey.delete(decKey);
          }
        } else if (typeof rawPreview === "string" && rawPreview) {
          decisionPreviewByKey.delete(decKey);
        }
        const previewObj = normOpts.find((o) => o.id === previewOpt) || null;
        const isConfirming = confirmingDecisionKeys.has(decKey);

        const card = node("div", "", "decision-card");
        card.dataset.decisionId = String(dec.decisionId || "");
        const head = node("div", "", "decision-card-head");
        head.append(
          node("strong", dec.title || "待拍板事项"),
          node("span", `待确认 · v${decVer}`, "chat-msg-meta"),
        );
        card.append(head);
        if (dec.impact && !previewObj?.impact) card.append(node("p", dec.impact, "decision-impact"));

        if (normOpts.length) {
          const optRow = node("div", "", "decision-options");
          for (const opt of normOpts) {
            const btn = node("button", opt.label, "decision-option-btn" + (previewOpt === opt.id ? " is-previewing" : ""));
            btn.type = "button";
            btn.disabled = isConfirming;
            btn.setAttribute("aria-pressed", String(previewOpt === opt.id));
            btn.dataset.decisionOption = opt.id;
            btn.addEventListener("click", () => {
              if (confirmingDecisionKeys.has(decKey)) return;
              _setBoundedMap(decisionPreviewByKey, decKey, { optionId: opt.id, issueVersion: decVer });
              renderTaskDecisionStrip(task);
            });
            optRow.append(btn);
          }
          card.append(optRow);
        }

        if (previewObj && (previewObj.impact || previewObj.reason || previewObj.evidenceRefs.length)) {
          const detailBox = node("div", "", "decision-preview-detail");
          if (previewObj.impact) detailBox.append(node("div", `影响：${previewObj.impact}`, "decision-preview-impact"));
          if (previewObj.reason) detailBox.append(node("div", `依据：${previewObj.reason}`, "decision-preview-reason"));
          if (previewObj.evidenceRefs.length) {
            const evUl = node("ul", "", "decision-evidence-list");
            for (const evRef of previewObj.evidenceRefs) evUl.append(node("li", evRef));
            detailBox.append(evUl);
          }
          card.append(detailBox);
        }

        const actions = node("div", "", "decision-actions");
        const previewNote = node(
          "span",
          !normOpts.length
            ? "暂无可选方案，请等待主控补充选项"
            : previewObj
              ? `预览方案：${previewObj.label}（尚未拍板）`
              : "先点选方案预览影响，再点击确认拍板",
          "decision-preview-note",
        );
        const statusMsg = node("span", "", "decision-status-msg");
        const confirmBtn = node("button", isConfirming ? "提交中…" : "确认拍板", "button button-primary");
        confirmBtn.type = "button";
        confirmBtn.disabled = isConfirming || !previewObj || !taskRef;
        confirmBtn.addEventListener("click", async () => {
          if (!previewObj || !taskRef || confirmingDecisionKeys.has(decKey)) return;
          confirmingDecisionKeys.add(decKey);
          confirmBtn.disabled = true;
          statusMsg.textContent = "";
          const expectedVer = decVer;
          let res;
          try {
            res = await apiJson(`/api/tasks/${encodeURIComponent(taskRef)}/decisions/confirm`, {
              method: "POST",
              body: {
                projectId: projId,
                decisionId: dec.decisionId,
                selectedOption: previewObj.id,
                expectedIssueVersion: expectedVer,
              },
            });
          } finally {
            confirmingDecisionKeys.delete(decKey);
          }
          const curActiveTask = findActiveTask();
          const stillViewing = Boolean(curActiveTask && curActiveTask.id === task.id && resolveTaskRef(curActiveTask) === taskRef);
          if (res.ok) {
            dec.status = "confirmed";
            dec.selectedOption = previewObj.id;
            const nextVer = Number.isInteger(res.data?.decision?.issueVersion)
              ? res.data.decision.issueVersion
              : (expectedVer + 1);
            task.issueVersion = nextVer;
            for (const other of (task.decisions || [])) {
              if (other && other.status === "pending") other.issueVersion = nextVer;
            }
            task.brief = null;
            const prefix = `${task.id}::`;
            for (const [k, v] of [...decisionPreviewByKey.entries()]) {
              if (k.startsWith(prefix) && (!v || typeof v !== "object" || v.issueVersion !== nextVer)) {
                decisionPreviewByKey.delete(k);
              }
            }
            decisionPreviewByKey.delete(decKey);
            if (stillViewing) {
              renderTaskDecisionStrip(task);
              renderTaskBriefPanel(task);
              const effCtx = getEffectiveSnapshot(task);
              const hasSnapCtx = effCtx.isViewingLive || Boolean(resolveTaskRef(task) && ctx.historicalSnapshots.has(resolveTaskRef(task)));
              updateU1TopicAndStage(task, effCtx.snapshot, hasSnapCtx);
              void loadTaskConclusions(task);
            }
            return;
          }
          if (res.status === 409 || res.data?.code === "stale_issue_version") {
            decisionPreviewByKey.delete(decKey);
            if (stillViewing) {
              showToast("议题版本已变化，旧选择已失效，正在同步最新状态", "warn");
              renderTaskDecisionStrip(task);
              void loadTaskConclusions(task);
            }
          } else if (stillViewing) {
            renderTaskDecisionStrip(task);
            showToast(res.data?.error || "拍板提交失败，请重试", "warn");
          }
        });
        actions.append(previewNote, confirmBtn);
        card.append(actions);
        if (statusMsg) card.append(statusMsg);
        chatDecisionStrip.append(card);
      }
    }

    return {
      renderBoardResultView,
      renderPlanList,
      buildChatEventSignature,
      buildChatRenderSignature,
      appendDeliverySummary,
      formatDeliveryReceipt,
      buildDeterministicBrief,
      renderTaskDecisionStrip,
    };
  }

  const api = Object.freeze({
    createWorkbenchChatViews,
  });

  if (root && typeof root === "object") {
    root.TEAMUP_WORKBENCH_CHAT_VIEWS = api;
  }
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this));
