/* Team Up Workbench — Blueprint, Drafts, Bakeoff & Lead-Switch Module (zero-build, CSP-compliant). */
(function attachWorkbenchBlueprint(root) {
  "use strict";

  function topicSlugHash(text) {
    let h = 2166136261;
    const raw = String(text || "bakeoff");
    for (let i = 0; i < raw.length; i += 1) {
      h ^= raw.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(16).padStart(8, "0");
  }

  async function requestSuggestion(messages, request) {
    const options = (body) => ({
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(8000),
    });
    let response = await fetch("/api/drafts/chat", options({ messages }));
    if (response.status === 400) {
      const rejected = await response.clone().json().catch(() => null);
      if (rejected?.code === "bad_task_draft") {
        response = await fetch("/api/drafts/chat", options({ message: request }));
      }
    }
    return response;
  }

  function createWorkbenchBlueprint(ctx) {
    const {
      node,
      agentAvatar,
      humanRoleName,
      hostOrigin,
      hostModeFor,
      dynamicLeadRoles,
      dynamicModeRoles,
      findActiveTask,
      resolveTaskRef,
      taskOwnerProjectId,
      isCurrentlyViewing,
      isActiveLiveSnapshotTask,
      getEffectiveSnapshot,
      getSnapshotLeadRole,
      setDrawer,
      renderActiveWorkspace,
      renderTaskChatHistory,
      apiJson,
      postAdminRequest,
      showToast,
      roleMiniQuotaInfo,
      modelTierText,
      representedEfforts,
      effortLabel,
      modelEffortText,
      buildEffortSlider,
      refreshQuotasApi,
      updateComposerModelUi,
      draftControls,
      markPostEventSeen,
    } = ctx;

    function openBlueprintDrawer(mode = "plan", focusRole = "") {
      const task = findActiveTask();
      if (!task) return;
      const sameTarget = ctx.activeDrawer === "blueprint"
        && ctx.blueprintDrawerMode === mode
        && (!focusRole || ctx.blueprintFocusRole === focusRole);
      if (sameTarget) {
        setDrawer("");
        return;
      }
      const wasOpen = ctx.activeDrawer === "blueprint";
      ctx.blueprintDrawerMode = mode;
      ctx.blueprintFocusRole = mode === "plan" ? (focusRole || "") : "";
      if (wasOpen && ctx.blueprintDrawerBody && !ctx.reducedMotion.matches) {
        ctx.blueprintDrawerBody.classList.add("is-swapping");
        window.setTimeout(() => {
          renderBlueprintDrawer();
          ctx.blueprintDrawerBody.classList.remove("is-swapping");
        }, 140);
        setDrawer("blueprint", { keepOpen: true });
      } else {
        setDrawer("blueprint", { keepOpen: true });
      }
      if (ctx.activeView === "task") renderTaskChatHistory(task);
    }

    function renderDraftsDrawer() {
      const draftsDrawerBody = ctx.draftsDrawerBody;
      const draftsDrawerFoot = ctx.draftsDrawerFoot;
      if (!draftsDrawerBody) return;
      const pendingExternalDrafts = ctx.pendingExternalDrafts;
      if (!pendingExternalDrafts.length) {
        draftsDrawerBody.replaceChildren(node("p", "当前没有等待确认的外部安排。", "chat-msg-meta"));
        if (draftsDrawerFoot) draftsDrawerFoot.replaceChildren();
        return;
      }
      const items = pendingExternalDrafts.map((item) => {
        const card = node("article", "", "drawer-row-card");
        const top = node("div", "", "drawer-row-top");
        const titleEl = node("strong", String(item.title || "外部待审安排"));
        const leadPill = node("span", `主控 · ${humanRoleName(item.leadRole || "codex")}`, "conc-pill");
        top.append(titleEl, leadPill);
        card.append(top);
        if (item.scope) card.append(node("p", String(item.scope), "chat-text"));
        const ps = item.planSummary && typeof item.planSummary === "object" ? Object.entries(item.planSummary) : [];
        if (ps.length) {
          const ul = node("ul", "", "bakeoff-compare-points");
          for (const [rk, desc] of ps) {
            const prefix = rk === "_summary" ? "概述" : humanRoleName(rk);
            ul.append(node("li", `${prefix}：${desc}`));
          }
          card.append(ul);
        }
        const metaRow = node("div", "", "conc-meta-row");
        const epEntries = item.exclusivePaths && typeof item.exclusivePaths === "object" ? Object.keys(item.exclusivePaths) : [];
        if (epEntries.length) metaRow.append(node("span", `写域：${epEntries.map(humanRoleName).join("、")}`, "conc-pill"));
        metaRow.append(node("span", `来源：${item.sourceOrigin || "workbench"}`, "conc-pill"));
        card.append(metaRow);
        return card;
      });
      draftsDrawerBody.replaceChildren(...items);
      if (draftsDrawerFoot) {
        draftsDrawerFoot.replaceChildren(
          node("span", "安全边界：涉及起跑与终验的最终确认，请在系统 High IL 确认窗完成。", "chat-msg-meta"),
        );
      }
    }

    async function reviseBlueprint(task, patch = {}) {
      const bp = task?.blueprint;
      if (!task || task.archived || !bp?.blueprintId) return false;
      const body = {
        blueprintId: bp.blueprintId,
        expectedRevision: bp.revision,
      };
      if (patch.leadRole) body.leadRole = patch.leadRole;
      if (patch.strategyId) body.strategyId = patch.strategyId;
      if (patch.inlineComments) body.inlineComments = patch.inlineComments;
      if (patch.mutations) body.mutations = patch.mutations;
      const res = await apiJson("/api/lead/blueprint/revise", { method: "POST", body });
      if (!res.ok) {
        const code = res.data?.code || "";
        if (code === "blueprint_already_submitted") {
          showToast("该方案已提交执行，无法再修改", "warn");
        } else if (code === "blueprint_revision_conflict") {
          showToast("方案已被更新，请刷新当前方案后再调整", "warn");
        } else if (code === "cli_write_paths_overlap") {
          showToast("多个成员的负责路径存在重叠，请拆分后再保存", "warn");
        } else if (code === "invalid_exclusive_paths") {
          showToast("路径格式无效，请使用相对路径（如 README.md 或 src/app.py）", "warn");
        } else if (code === "hard_gate_cannot_be_disabled") {
          showToast("启动与终验门禁为安全硬边界，不可关闭", "warn");
        } else if (code === "bad_model_override") {
          showToast("所选模型不在该成员可用目录中，已保留原设置", "warn");
        } else {
          showToast("方案调整未生效，请稍后重试", "warn");
        }
        return false;
      }
      const nextBp = res.data?.blueprint || res.data;
      if (nextBp && nextBp.blueprintId) {
        task.blueprint = nextBp;
        if (task.draft) {
          task.draft.plan = { ...(nextBp.plan || task.draft.plan) };
          task.draft.exclusivePaths = { ...(nextBp.exclusivePaths || {}) };
          task.draft.pathsResolved = Boolean(nextBp.pathsResolved);
          task.draft.leadRole = nextBp.leadRole;
          task.draft.projectId = nextBp.projectId;
          task.draft.baseCommit = nextBp.baseCommit;
          task.draft.blueprintId = nextBp.blueprintId;
          task.draft.revision = task.draft.expectedRevision = nextBp.revision;
          task.draft.blueprintDigest = nextBp.blueprintDigest;
          task.draft.modelOverrides = { ...(nextBp.modelOverrides || {}) };
          task.draft.effortOverrides = { ...(nextBp.effortOverrides || {}) };
          task.draft.workflow = {
            complexityTier: nextBp.complexityTier,
            strategyId: nextBp.strategyId,
            gates: { ...(nextBp.gates || {}) },
            maxReviewRounds: nextBp.maxReviewRounds || 2,
          };
        }
        for (const ev of (task.events || [])) {
          if (ev?.kind === "action-plan" && ev.blueprint?.blueprintId === nextBp.blueprintId) {
            ev.blueprint = nextBp;
            if (task.draft) ev.draft = task.draft;
          }
        }
        if (task._routingEvent && task.draft) task._routingEvent.draft = task.draft;
      }
      if (ctx.activeDrawer === "blueprint") renderBlueprintDrawer();
      if (ctx.activeView === "task") renderActiveWorkspace();
      return true;
    }

    async function decideTaskGate(task, gateId, decision, comment = "") {
      if (!task) return false;
      const taskRef = resolveTaskRef(task) || task.id;
      const safeGate = String(gateId || "").trim().toLowerCase();
      if (safeGate !== "gate2" && safeGate !== "gate3") {
        showToast("该节点必须通过系统安全确认窗处理", "warn");
        return false;
      }
      const idemKey = `ui-${safeGate}-${decision}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      const body = { decision, idempotencyKey: idemKey };
      if (comment && comment.trim()) body.comment = comment.trim();
      const res = await apiJson(`/api/tasks/${encodeURIComponent(taskRef)}/gates/${encodeURIComponent(safeGate)}/decide`, {
        method: "POST",
        body,
      });
      if (!res.ok) {
        const code = res.data?.code || "";
        if (code === "gate_escalation") {
          task.gateStates = { ...(task.gateStates || {}), [safeGate]: res.data };
          showToast("已超过 2 轮修改上限，已升级为人工裁决状态", "warn");
          if (ctx.activeDrawer === "blueprint") renderBlueprintDrawer();
        } else if (code === "high_il_required") {
          showToast("该关键确认不可绕过桌面确认窗", "warn");
        } else {
          showToast("确认记录提交失败，请稍后重试", "warn");
        }
        return false;
      }
      task.gateStates = { ...(task.gateStates || {}), [safeGate]: res.data };
      showToast(decision === "approve" ? "已记录本节点通过" : "已记录修改意见并进入新一轮", "ok");
      if (ctx.activeDrawer === "blueprint") renderBlueprintDrawer();
      if (ctx.activeView === "task") renderTaskChatHistory(task);
      return true;
    }

    function renderBlueprintDrawer() {
      const blueprintDrawer = ctx.blueprintDrawer;
      const blueprintDrawerBody = ctx.blueprintDrawerBody;
      const blueprintDrawerTitle = ctx.blueprintDrawerTitle;
      const blueprintDrawerFoot = ctx.blueprintDrawerFoot;
      if (!blueprintDrawerBody) return;
      const task = findActiveTask();
      const bp = task?.blueprint || null;
      if (!bp) {
        const snapshot = getEffectiveSnapshot(task).snapshot || {};
        const isLiveBo = ctx.blueprintDrawerMode === "compare" && isActiveLiveSnapshotTask(task) && snapshot?.task?.bakeoff?.enabled === true;
        if (isLiveBo) {
          if (blueprintDrawerTitle) blueprintDrawerTitle.textContent = "比稿对比";
          const snapLead = getSnapshotLeadRole(snapshot);
          const agentsList = Array.isArray(snapshot.agents) ? snapshot.agents.filter((a) => a?.id && a.id !== snapLead) : [];
          const wrap = node("div", "", "drawer-section");
          wrap.append(node("p", `当前正在进行多端比稿（总负责：${humanRoleName(snapLead)}），参与成员：${agentsList.map((a) => humanRoleName(a.id)).join("、") || "待读取"}。`, "chat-text"));
          const runBoBtn = node("button", "生成主控比稿对比", "button workbench-primary");
          runBoBtn.type = "button";
          runBoBtn.addEventListener("click", () => { setDrawer(""); void runBakeoffSummary(); });
          wrap.append(runBoBtn);
          blueprintDrawerBody.replaceChildren(wrap);
          if (blueprintDrawerFoot) blueprintDrawerFoot.replaceChildren(node("span", `实时任务 ${resolveTaskRef(task) || ""}`, "chat-msg-meta"));
          return;
        }
        if (blueprintDrawerTitle) blueprintDrawerTitle.textContent = "方案与分工调整";
        blueprintDrawerBody.replaceChildren(node("p", "发送需求后，可在此查看并调整方案档位、成员模型与分工细节。", "chat-msg-meta"));
        if (blueprintDrawerFoot) blueprintDrawerFoot.replaceChildren();
        return;
      }

      const editable = task.kind === "draft" && Boolean(task.pendingStrict) && !task.liveTaskId && !task.archived;

      if (ctx.blueprintDrawerMode === "compare") {
        if (blueprintDrawerTitle) blueprintDrawerTitle.textContent = "方案对比";
        const strategies = Array.isArray(bp.strategies) ? bp.strategies : [];
        if (!strategies.length) {
          blueprintDrawerBody.replaceChildren(node("p", "当前任务仅有一个默认方案。", "chat-msg-meta"));
        } else {
          const tbl = node("table", "", "compare-table");
          const thead = document.createElement("thead");
          const hrow = document.createElement("tr");
          hrow.append(node("th", "方案"), node("th", "成员数"), node("th", "核心分工"), node("th", "操作"));
          thead.append(hrow);
          tbl.append(thead);
          const tbody = document.createElement("tbody");
          for (const st of strategies) {
            const tr = document.createElement("tr");
            const isCur = st.id === bp.strategyId;
            const rolesList = Object.keys(st.plan || {});
            tr.append(
              node("td", `${st.label || st.id}${isCur ? "（当前）" : ""}`),
              node("td", `${rolesList.length} 端`),
              node("td", rolesList.map((r) => `${humanRoleName(r)}`).join(" + ")),
            );
            const actTd = document.createElement("td");
            const useBtn = node("button", isCur ? "当前使用" : (editable ? "选用" : "已锁定"), "button " + (isCur || !editable ? "button-secondary" : "workbench-primary"));
            useBtn.type = "button";
            useBtn.disabled = isCur || !editable;
            useBtn.addEventListener("click", () => { if (editable) void reviseBlueprint(task, { strategyId: st.id }); });
            actTd.append(useBtn);
            tr.append(actTd);
            tbody.append(tr);
          }
          tbl.append(tbody);
          blueprintDrawerBody.replaceChildren(tbl);
        }
        if (blueprintDrawerFoot) {
          blueprintDrawerFoot.replaceChildren(node("span", `总负责：${humanRoleName(bp.leadRole)} · 复杂度 ${bp.complexityTier || "L1"} · 修订 v${bp.revision || 1}`, "chat-msg-meta"));
        }
        return;
      }

      if (blueprintDrawerTitle) blueprintDrawerTitle.textContent = "方案与分工调整";
      const fragments = [];

      const strategies = Array.isArray(bp.strategies) ? bp.strategies : [];
      if (strategies.length >= 2) {
        const stratSec = node("div", "", "drawer-section");
        stratSec.append(node("div", "推进方式", "drawer-section-title"));
        const segWrap = node("div", "", "seg-wrap");
        const activeIdx = Math.max(0, strategies.findIndex((s) => s.id === bp.strategyId));
        segWrap.dataset.active = String(activeIdx > 0 ? 1 : 0);
        segWrap.append(node("div", "", "seg-indicator"));
        strategies.slice(0, 2).forEach((st) => {
          const isActive = st.id === bp.strategyId;
          const btn = node("button", st.label || st.id, "seg-item" + (isActive ? " is-active" : ""));
          btn.type = "button";
          btn.disabled = !editable && !isActive;
          btn.addEventListener("click", () => {
            if (editable && !isActive) void reviseBlueprint(task, { strategyId: st.id });
          });
          segWrap.append(btn);
        });
        stratSec.append(segWrap);
        fragments.push(stratSec);
      }

      const rosterSec = node("div", "", "drawer-section");
      rosterSec.append(node("div", "成员分工与模型档位", "drawer-section-title"));
      const planEntries = Object.entries(bp.plan || {});
      for (const [roleId, roleDesc] of planEntries) {
        const card = node("div", "", "drawer-row-card" + (ctx.blueprintFocusRole === roleId ? " is-highlighted" : ""));
        const top = node("div", "", "drawer-row-top");
        const left = node("div", "", "drawer-row-left");
        const miniQ = roleMiniQuotaInfo(roleId);
        left.append(
          agentAvatar(roleId, "is-sm"),
          node("strong", humanRoleName(roleId)),
          node("span", miniQ.label ? `额度 ${miniQ.label}` : "", "conc-pill"),
        );
        top.append(left);
        card.append(top, node("p", String(roleDesc || ""), "chat-text"));

        const ctrlRow = node("div", "", "drawer-row-controls");
        const roleCat = ctx.modelsCatalog?.[roleId];
        const avail = Array.isArray(roleCat?.availableModels) ? roleCat.availableModels : [];
        const curOverride = bp.modelOverrides?.[roleId] || "";
        const canReviseExecution = editable && avail.length > 0 && !roleCat.stale
          && (bp.executionModes?.[roleId] || hostModeFor(roleId)) === "cli"
          && bp.exclusivePaths?.[roleId]?.length && ctx.approvalTier !== "strict";
        const canReviseModel = Boolean(canReviseExecution && roleCat.supportsCliOverride);
        if (canReviseModel) {
          const sel = node("select", "", "quota-select");
          sel.setAttribute("aria-label", `${humanRoleName(roleId)} 模型档位`);
          const defOpt = node("option", `跟随默认（${modelTierText(roleId, "")}）`);
          defOpt.value = "";
          sel.append(defOpt);
          for (const m of avail) {
            if (!m?.id) continue;
            const label = m.displayName && m.displayName !== "未识别档位"
              ? `${m.displayName} (${m.id})`
              : `未识别档位 (${m.id})`;
            const opt = node("option", label);
            opt.value = m.id;
            if (curOverride === m.id) opt.selected = true;
            sel.append(opt);
          }
          sel.value = curOverride;
          sel.addEventListener("change", async () => {
            const ok = await reviseBlueprint(task, { mutations: { modelOverrides: { [roleId]: sel.value } } });
            if (!ok && ctx.activeDrawer === "blueprint") renderBlueprintDrawer();
          });
          ctrlRow.append(sel);
        } else {
          ctrlRow.append(node("span", `模型：${modelTierText(roleId, curOverride)}`, "conc-pill"));
        }

        const modelId = curOverride || roleCat?.selectedModel || roleCat?.defaultModel;
        const model = avail.find((item) => item?.id === modelId);
        const variants = new Map(representedEfforts(model, avail));
        const allowed = [...variants.keys()];
        const canReviseEffort = canReviseExecution && !model?.effortLocked && allowed.length
          && (roleCat.supportsEffortOverride === true || (canReviseModel && roleCat.supportsEffortOverride !== false));
        const effort = bp.effortOverrides?.[roleId] || null;
        if (canReviseEffort) {
          const effortDisplay = !effort && model?.defaultEffort ? `默认 · ${effortLabel(model.defaultEffort)}` : "";
          ctrlRow.append(buildEffortSlider(roleId, [null, ...allowed], effort, effortDisplay, async (value) => {
            const mutations = { effortOverrides: { [roleId]: value } };
            const exactModel = variants.get(value) || modelId;
            if (!canReviseModel) {
              mutations.modelOverrides = { [roleId]: value ? modelId : null };
            } else if (value && curOverride !== exactModel) {
              mutations.modelOverrides = { [roleId]: exactModel };
            }
            return reviseBlueprint(task, { mutations });
          }, () => {
            if (ctx.activeDrawer === "blueprint") {
              blueprintDrawer?.querySelector(`.drawer-row-controls [aria-label="${humanRoleName(roleId)} 推理等级"]`)?.focus({ preventScroll: true });
            }
          }));
        } else {
          const label = effort ? effortLabel(effort) : model?.effortLocked ? modelEffortText({}, model) : "";
          if (label) ctrlRow.append(node("span", label, "conc-pill"));
        }
        if (task.kind === "draft" && task.pendingStrict && bp.exclusivePaths?.[roleId]?.length
            && Object.keys(bp.exclusivePaths).length > 1) {
          const remove = node("button", "移出本次分工", "button button-secondary");
          remove.type = "button";
          remove.setAttribute("aria-label", `将 ${humanRoleName(roleId)} 移出本次分工`);
          remove.addEventListener("click", () => void reviseBlueprint(task, {
            mutations: { workerRoles: Object.keys(bp.exclusivePaths).filter((role) => role !== roleId) },
          }));
          ctrlRow.append(remove);
        }
        card.append(ctrlRow);

        const epList = Array.isArray(bp.exclusivePaths?.[roleId]) ? bp.exclusivePaths[roleId] : [];
        const det = document.createElement("details");
        det.className = "scope-details";
        if (editable && epList.length && bp.pathsResolved === false) det.open = true;
        det.append(node("summary", epList.length
          ? `负责范围（${epList.length} 项${bp.pathsResolved === false ? " · 待核对" : ""}）`
          : "负责范围说明"));
        const detBody = node("div", "", "scope-details-body");
        if (editable && epList.length) {
          const pathForm = document.createElement("form");
          pathForm.className = "comment-bar";
          const pathIn = document.createElement("input");
          pathIn.type = "text";
          pathIn.value = epList.join(", ");
          pathIn.placeholder = "如 README.md, src/app.py";
          pathIn.setAttribute("aria-label", `${humanRoleName(roleId)} 负责路径`);
          const pathSaveBtn = node("button", "保存路径", "button button-secondary");
          pathSaveBtn.type = "submit";
          pathForm.append(pathIn, pathSaveBtn);
          pathForm.addEventListener("submit", async (e) => {
            e.preventDefault();
            const parsed = pathIn.value.split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean);
            if (!parsed.length) return;
            pathSaveBtn.disabled = true;
            await reviseBlueprint(task, { mutations: { exclusivePaths: { [roleId]: parsed } } });
            pathSaveBtn.disabled = false;
          });
          detBody.append(pathForm);
        } else {
          detBody.append(node("span", epList.length ? epList.join("、") : "只读协调或全仓库只读审查，不直接改源码"));
        }
        det.append(detBody);
        card.append(det);

        rosterSec.append(card);
      }
      fragments.push(rosterSec);

      const gatesSec = node("div", "", "drawer-section");
      gatesSec.append(node("div", "节奏确认卡点", "drawer-section-title"));
      const gatesMeta = [
        ["gate1", "1. 正式开工前确认（硬门禁）", true],
        ["gate2", "2. 界面交互与文案验收", false],
        ["gate3", "3. 接口与验收标准对齐", false],
        ["gate4", "4. 最终独立终验放行（硬门禁）", true],
      ];
      for (const [gid, glabel, isHard] of gatesMeta) {
        const enabled = Boolean(bp.gates?.[gid]);
        const gRow = node("div", "", "drawer-row-card");
        const gTop = node("div", "", "drawer-row-top");
        gTop.append(node("span", glabel));
        if (isHard) {
          gTop.append(node("span", "必经系统确认窗", "conc-pill is-ok"));
        } else if (editable) {
          const swLabel = document.createElement("label");
          swLabel.className = "switch-ctrl";
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.checked = enabled;
          cb.addEventListener("change", async () => {
            const ok = await reviseBlueprint(task, { mutations: { gates: { [gid]: cb.checked } } });
            if (!ok && ctx.activeDrawer === "blueprint") renderBlueprintDrawer();
          });
          swLabel.append(cb, node("span", enabled ? "已开启" : "已跳过"));
          gTop.append(swLabel);
        } else {
          gTop.append(node("span", enabled ? "已开启" : "已跳过", "conc-pill"));
        }
        gRow.append(gTop);
        if (!isHard && enabled && ctx.latestOpsCard?.capabilities?.taskGates?.wired === true && (task.kind === "live" || task.liveTaskId)) {
          const gState = task.gateStates?.[gid];
          const actRow = node("div", "", "drawer-row-controls");
          const roundText = gState?.status === "gate_escalation"
            ? "已超 2 轮 · 待人工裁决"
            : (gState?.status === "approved" ? "已确认通过" : `修改轮次 ${gState?.reviewRound || 0}/2`);
          actRow.append(node("span", roundText, "conc-pill"));
          if (gState?.status !== "gate_escalation" && gState?.status !== "approved") {
            const okBtn = node("button", "确认通过", "button button-secondary");
            okBtn.type = "button";
            okBtn.addEventListener("click", () => void decideTaskGate(task, gid, "approve"));
            const revBtn = node("button", "要求改一轮", "button button-ghost");
            revBtn.type = "button";
            revBtn.addEventListener("click", () => void decideTaskGate(task, gid, "revise"));
            actRow.append(okBtn, revBtn);
          }
          gRow.append(actRow);
        }
        gatesSec.append(gRow);
      }
      fragments.push(gatesSec);

      const existingComments = Array.isArray(bp.inlineComments) ? bp.inlineComments : [];
      if (existingComments.length) {
        const notesSec = node("div", "", "drawer-section");
        notesSec.append(node("div", `已附加备注（${existingComments.length}）`, "drawer-section-title"));
        for (const c of existingComments) {
          const cTxt = typeof c === "string" ? c : String(c?.text || "").trim();
          if (!cTxt) continue;
          const cRole = typeof c === "object" && c?.role ? humanRoleName(c.role) : "全体成员";
          const cRow = node("div", "", "drawer-row-card");
          cRow.append(node("span", cRole, "conc-pill"), node("p", cTxt, "chat-text"));
          notesSec.append(cRow);
        }
        fragments.push(notesSec);
      }

      if (editable) {
        const commentForm = document.createElement("form");
        commentForm.className = "comment-bar";
        const commentIn = document.createElement("input");
        commentIn.type = "text";
        commentIn.placeholder = "补充一条调整要求或边界备注…";
        commentIn.maxLength = 300;
        const commentBtn = node("button", "应用备注", "button button-secondary");
        commentBtn.type = "submit";
        commentForm.append(commentIn, commentBtn);
        commentForm.addEventListener("submit", async (e) => {
          e.preventDefault();
          const txt = commentIn.value.trim();
          if (!txt) return;
          commentBtn.disabled = true;
          const targetRole = (ctx.blueprintFocusRole && ctx.blueprintFocusRole !== bp.leadRole) ? ctx.blueprintFocusRole : undefined;
          const ok = await reviseBlueprint(task, { inlineComments: [{ text: txt, role: targetRole }] });
          commentBtn.disabled = false;
          if (ok) commentIn.value = "";
        });
        fragments.push(commentForm);
      }

      blueprintDrawerBody.replaceChildren(...fragments);
      if (blueprintDrawerFoot) {
        blueprintDrawerFoot.replaceChildren(
          node("span", `版本 v${bp.revision || 1} · 摘要 ${(bp.blueprintDigest || "").slice(0, 10)}…`, "chat-msg-meta"),
        );
      }
    }

    async function refreshQuotaByRequest() {
      if (ctx.quotaManualRefreshActive) return;
      ctx.quotaManualRefreshActive = true;
      if (ctx.quotaRefreshBtn) {
        ctx.quotaRefreshBtn.disabled = true;
        ctx.quotaRefreshBtn.setAttribute("aria-busy", "true");
      }
      ctx.quotaRefreshIcon?.classList.add("is-spinning");
      try {
        await refreshQuotasApi(true);
      } finally {
        ctx.quotaManualRefreshActive = false;
        if (ctx.quotaRefreshBtn) {
          ctx.quotaRefreshBtn.disabled = false;
          ctx.quotaRefreshBtn.removeAttribute("aria-busy");
        }
        ctx.quotaRefreshIcon?.classList.remove("is-spinning");
      }
    }

    async function handleLeadSelectChange() {
      const leadSelect = ctx.leadSelect;
      const status = ctx.status;
      if (!leadSelect) return;
      const allowedLeads = dynamicLeadRoles();
      const rawLead = String(leadSelect.value || "").trim().toLowerCase();
      const nextLead = allowedLeads.includes(rawLead) ? rawLead : (allowedLeads[0] || "codex");
      const baseLead = ctx.confirmedControlRole || ctx.currentLeadRole || "antigravity";
      if (nextLead === baseLead) {
        leadSelect.value = baseLead;
        updateComposerModelUi();
        return;
      }
      leadSelect.value = baseLead;
      ctx.currentLeadRole = baseLead;
      updateComposerModelUi();
      const seq = (ctx.leadRequestSeq += 1);
      const res = await postAdminRequest("/api/lead/controller/request", {
        target_role: nextLead,
        project_id: ctx.activeProjectId || "proj-default",
      });
      if (seq !== ctx.leadRequestSeq) return;
      if (res.unavailable) {
        ctx.currentLeadRole = nextLead;
        leadSelect.value = nextLead;
        try { window.localStorage.setItem("teamup_v4_lead_role", ctx.currentLeadRole); } catch {}
        updateComposerModelUi();
        const task = findActiveTask();
        if (task?.blueprint) {
          void reviseBlueprint(task, { leadRole: ctx.currentLeadRole });
        } else if (ctx.activeView === "task") {
          renderActiveWorkspace();
        }
        status.textContent = `离线预览模式：已调整总负责为「${humanRoleName(ctx.currentLeadRole)}」（仅本地生效）`;
        showToast(`离线预览模式：当前总负责：${humanRoleName(ctx.currentLeadRole)}`, "ok");
        return;
      }
      if (res.networkError || res.status >= 500) {
        status.textContent = "主控切换申请结果待核对，可查看确认窗，或重试同一请求";
        showToast("主控切换申请结果待核对，请查看确认窗", "warn");
        return;
      }
      if (res.ok && res.data?.requestId) {
        if (res.data.applied === true || res.data.state === "applied") {
          ctx.pendingControlRole = null;
          ctx.confirmedControlRole = nextLead;
          ctx.currentLeadRole = nextLead;
          leadSelect.value = nextLead;
          try { window.localStorage.setItem("teamup_v4_lead_role", ctx.currentLeadRole); } catch {}
          updateComposerModelUi();
          status.textContent = `总负责已切换为 ${humanRoleName(nextLead)}`;
          showToast(`当前总负责：${humanRoleName(nextLead)}`, "ok");
          const task = findActiveTask();
          if (task?.blueprint && task.kind === "draft" && task.pendingStrict && !task.liveTaskId && !task.archived) {
            void reviseBlueprint(task, { leadRole: nextLead });
          } else if (ctx.activeView === "task") {
            renderActiveWorkspace();
          }
        } else if (res.data.state === "pending") {
          ctx.pendingControlRole = { role: nextLead, expiresAt: Date.now() + 600000 };
          status.textContent = `已提交主控切换申请：${humanRoleName(nextLead)}（单号 ${res.data.requestId}，待桌面确认窗批准生效）`;
          showToast(`已提交主控切换申请：${humanRoleName(nextLead)}，请在桌面确认窗批准`, "ok");
        } else if (["expired", "rejected", "stale"].includes(res.data.state)) {
          ctx.pendingControlRole = null;
          status.textContent = `原主控切换申请 ${res.data.requestId} 已失效或被拒绝，请重新提交`;
          showToast("原主控切换申请已失效，请重新提交", "warn");
        } else {
          ctx.pendingControlRole = null;
          status.textContent = `原主控切换申请 ${res.data.requestId} 已处理，当前主控以工作台状态为准`;
        }
        return;
      }
      const reasonCode = res.data?.code || "请求未受理";
      const activeLead = ctx.confirmedControlRole || baseLead;
      status.textContent = `主控切换申请未受理（${reasonCode}），已保留当前主控 ${humanRoleName(activeLead)}`;
      showToast(`主控切换未受理（${reasonCode}）`, "warn");
    }

    async function runBakeoffSummary() {
      if (ctx.suggesting || ctx.submitting) return;
      const status = ctx.status;
      const task = findActiveTask();
      const taskRef = resolveTaskRef(task);
      if (!task || !isActiveLiveSnapshotTask(task) || !taskRef) {
        status.textContent = "仅支持对当前运行中的实时任务做比稿汇总。";
        return;
      }
      const sentProjectId = taskOwnerProjectId(task) || ctx.activeProjectId;
      const sentTaskId = task.id;
      const sentTaskRef = taskRef;
      const snapshot = getEffectiveSnapshot(task).snapshot || {};
      const snapLead = getSnapshotLeadRole(snapshot);
      const workerRoles = Array.isArray(snapshot.agents)
        ? snapshot.agents.map((a) => a?.id).filter((id) => typeof id === "string" && id !== snapLead)
        : [];

      ctx.suggesting = true;
      draftControls();
      status.textContent = "主控正在读取各端改动并生成比稿汇总…";
      const res = await apiJson("/api/lead/bakeoff-summary", {
        method: "POST",
        body: {
          task_ref: sentTaskRef,
          project_id: sentProjectId,
          lead_role: snapLead,
          roles: workerRoles.length ? workerRoles : undefined,
        },
        timeoutMs: 50000,
      });
      ctx.suggesting = false;
      draftControls();

      const stillViewing = isCurrentlyViewing(sentProjectId, sentTaskId, sentTaskRef);
      if (res.ok && res.data?.bakeoff) {
        const bo = res.data.bakeoff;
        const evtId = res.data?.event?.id;
        const alreadyRendered = Boolean(evtId && ctx.seenChatEventIds.has(`${task.id}::${sentTaskRef}::${evtId}`));
        markPostEventSeen(res.data?.event);
        if (evtId) {
          ctx.seenChatEventIds.add(`${task.id}::${sentTaskRef}::${evtId}`);
        }
        if (!alreadyRendered) {
          task.events.push({
            kind: "bakeoff-summary",
            taskRef: bo.taskRef || sentTaskRef,
            summary: bo.summary || "",
            source: bo.source || "rules_fallback",
            controllerUsed: bo.controllerUsed || "rules",
            participants: Array.isArray(bo.participants) ? bo.participants : [],
            recommendation: bo.recommendation || "",
            recommendedRole: bo.recommendedRole || "",
            comparison: Array.isArray(bo.comparison) ? bo.comparison : [],
            warnings: Array.isArray(bo.warnings) ? bo.warnings : [],
          });
        }
        task.statusNote = "比稿汇总已生成（只读对比），请人工决策定稿";
        if (stillViewing) {
          status.textContent = task.statusNote;
          renderActiveWorkspace();
        }
        return;
      }

      task.statusNote = (res.status === 409 || res.status === 503)
        ? "实时快照已过期或任务不一致，未能生成比稿汇总。"
        : "比稿汇总请求失败，请稍后重试。";
      if (stillViewing) status.textContent = task.statusNote;
    }

    function buildLeadReasoning(userText, plan) {
      const parts = Object.entries(plan || {}).map(([roleId, desc]) => {
        const [origin] = hostOrigin(roleId);
        return `${humanRoleName(roleId)}（${origin}）负责${desc}`;
      });
      const q = String(userText || "");
      const focus = /页面|登录|界面|文案|排版|交互/i.test(q) && /测试|单测|接口|限流|后端/i.test(q)
        ? "拆分目标：需要界面改造与后端验证同时推进，拆为并行执行 + 主控终验"
        : /页面|登录|界面|文案|排版|交互/i.test(q)
          ? "拆分目标：聚焦页面设计与交互完善，拆为前端实现 + 主控把关"
          : "拆分目标：拆分为核心改动、测试检查与结果汇总";
      return [
        focus,
        parts.length ? "成员分工：" + parts.join("；") : "成员分工：由空闲成员协作推进",
        "推进顺序：执行成员先并行落地改动并自查，完成后由主控汇总提交给你确认",
      ];
    }

    return {
      openBlueprintDrawer,
      renderDraftsDrawer,
      reviseBlueprint,
      decideTaskGate,
      renderBlueprintDrawer,
      refreshQuotaByRequest,
      handleLeadSelectChange,
      runBakeoffSummary,
      buildLeadReasoning,
    };
  }

  const api = Object.freeze({
    createWorkbenchBlueprint,
    topicSlugHash,
    requestSuggestion,
  });

  if (root && typeof root === "object") {
    root.TEAMUP_WORKBENCH_BLUEPRINT = api;
  }
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this));
