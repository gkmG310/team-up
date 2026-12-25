/* Team Up Workbench — Task Lifecycle, Quota Dashboard, Model Popover & Ops Admin Actions Module (zero-build, CSP-compliant). */
(function attachWorkbenchOpsQuota(root) {
  "use strict";

  function formatProjectError(data) {
    const code = String(data?.code || data?.error || data?.detail || "");
    if (/workspace_path/i.test(code)) return "请输入有效的本地绝对路径（例如 D:\\Work\\project）。";
    if (/name_empty|name_too_long/i.test(code)) return "项目名称不能为空，且不超过 120 字。";
    if (/project_id_conflict/i.test(code)) return "项目标识已存在，请换一个名称重试。";
    return "创建项目失败，请检查输入后重试。";
  }

  function createWorkbenchOpsQuota(ctx) {
    const {
      node,
      svgIcon,
      agentAvatar,
      humanRoleName,
      hostOrigin,
      displayTaskTitle,
      findActiveTask,
      findTaskByRef,
      resolveTaskRef,
      isTerminalTaskStatus,
      isActiveLiveSnapshotTask,
      isPrimaryLiveSnapshotTask,
      isProtectedActiveLiveTask,
      isServerBackedTask,
      taskHasPendingApproval,
      getEffectiveSnapshot,
      apiJson,
      postAdminRequest,
      showToast,
      setDrawer,
      applyLiveTerminal,
      loadPendingDrafts,
      loadProjects,
      renderActiveWorkspace,
      renderSidebarTree,
      renderArchiveDrawer,
      renderReviewResults,
      updateDiff,
      report,
      closeApprovalModal,
      readDraftStatus,
      readHistoricalTaskStatus,
      persistLocalTaskStates,
      selectTask,
      clearTaskEphemeralState,
      markDraftDiscussionDeleted,
      createTaskInProject,
      buildDraftTask,
      closeProjectModal,
      cacheHistoricalSnapshot,
      classifyTaskAcceptance,
      ensureLiveTaskSession,
      notifyTaskLifecycleTransition,
      syncDynamicPoolChatEvents,
      normalizeQuotaPoolsArray,
      validPoolSubPools,
      validQuotaRatio,
      activeDisplayRoles,
      shortModelLabel,
      renderComposerModelFlyout,
      renderQuotaPoolView,
      isSnapshotStale,
      refreshQuotasApi,
      loadAnalyticsSummary,
      isProviderSwitchSupported,
    } = ctx;

    async function loadHistoricalSnapshot(task, { allowPrimary = false } = {}) {
      const ref = resolveTaskRef(task);
      if (!task || !/^TASK-[A-F0-9]{8}$/.test(ref) || (!allowPrimary && isPrimaryLiveSnapshotTask(task))) return null;
      const seq = (ctx.historicalLoadSeq.get(ref) || 0) + 1;
      ctx.historicalLoadSeq.set(ref, seq);
      const result = await apiJson(`/api/snapshot?task_ref=${encodeURIComponent(ref)}`);
      const snapshot = result.data?.snapshot;
      if (ctx.historicalLoadSeq.get(ref) !== seq) return null;
      if (!result.ok || result.data?.online !== true || result.data?.stale === true
          || snapshot?.task?.id !== ref || findTaskByRef(ref) !== task) return null;
      cacheHistoricalSnapshot(ref, snapshot);
      if (window.SANYUAN_SAMPLE?.task?.id === ref) {
        window.SANYUAN_SAMPLE = snapshot;
      }
      if (result.data?.historical === true && typeof result.data?.originDeployment === "string" && result.data.originDeployment) {
        task.originDeployment = result.data.originDeployment;
      }
      const phase = snapshot.task.stage?.label;
      const acceptance = classifyTaskAcceptance(snapshot);
      const terminal = acceptance.historicalAccepted || ["已验收", "已验收 · 当前待核"].includes(phase) || snapshot.task?.status === "accepted"
        ? "accepted" : (phase === "已取消" || snapshot.task?.status === "cancelled") ? "cancelled"
        : (["已失败", "工单已结束 · 未验收", "工单已结束", "失败"].includes(phase) || snapshot.task?.status === "failed") ? "failed" : "";
      if (terminal) {
        ctx.activeLiveTaskRefs.delete(ref);
        ctx.liveSnapshots.delete(ref);
        ctx.globalPendingApprovals = Array.isArray(ctx.globalPendingApprovals)
          ? ctx.globalPendingApprovals.filter((item) => item?.taskRef !== ref)
          : [];
      } else if (ctx.activeLiveTaskRefs.has(ref)) {
        ctx.liveSnapshots.set(ref, snapshot);
        ensureLiveTaskSession(snapshot, taskHasPendingApproval(task, snapshot), acceptance, { isPrimary: false });
      }
      notifyTaskLifecycleTransition(ref, task.title || snapshot.task?.title || ref, snapshot.task, acceptance.statusNote || phase);
      if (terminal) {
        if (acceptance?.kind && acceptance.kind !== "none") {
          task.acceptanceState = acceptance.kind;
        }
        applyLiveTerminal(task, terminal, acceptance.statusNote || phase);
        if (snapshot?.task?.dispatchPool?.mode === "dynamic_pool") {
          syncDynamicPoolChatEvents(task, snapshot, snapshot.task.dispatchPool, acceptance);
        }
        if (ctx.modalFinalTaskRef && ctx.modalFinalTaskRef === ref) {
          closeApprovalModal();
        }
      }
      if (Object.prototype.hasOwnProperty.call(snapshot?.task || {}, "reviewResult")) {
        task.reviewResult = snapshot.task.reviewResult || null;
      }
      if (findActiveTask() === task && ctx.activeView === "task") {
        updateDiff(snapshot, Array.isArray(snapshot.agents) ? snapshot.agents : []);
        renderReviewResults();
        renderActiveWorkspace();
      }
      renderSidebarTree();
      return snapshot;
    }

    function reacceptableTaskRef(task) {
      if (!task || task.archived || isTerminalTaskStatus(task) || !isActiveLiveSnapshotTask(task)) return "";
      const live = resolveTaskRef(task);
      if (!/^TASK-[A-F0-9]{8}$/.test(live)) return "";
      const fa = getEffectiveSnapshot(task).snapshot?.task?.finalApproval;
      return fa && fa.canReapply === true ? live : "";
    }

    async function handleChatReaccept() {
      const task = findActiveTask();
      const ref = reacceptableTaskRef(task);
      if (!ref || ctx.reacceptingTask) return;
      ctx.reacceptingTask = true;
      if (ctx.chatReacceptBtn) ctx.chatReacceptBtn.disabled = true;
      try {
        const result = await apiJson(`/api/tasks/${encodeURIComponent(ref)}/manage`, {
          method: "POST", body: { action: "accept" },
        });
        if (result.ok && result.data?.requestId) {
          const effSnap = getEffectiveSnapshot(task).snapshot;
          if (effSnap?.task?.finalApproval) {
            effSnap.task.finalApproval = {
              ...effSnap.task.finalApproval,
              requestId: result.data.requestId,
              state: result.data.state === "approved" ? "approved" : "pending",
              canReapply: false,
            };
          }
          if (result.data.state === "approved") {
            applyLiveTerminal(task, "accepted");
            showToast("已验收并合入代码", "ok");
          } else if (result.data.reapplied === false) {
            showToast(`已有进行中的终验单（${result.data.requestId}），请在系统终验窗确认`, "ok");
          } else {
            showToast(`已重新发起终验（${result.data.requestId}），请在系统终验窗确认`, "ok");
          }
          await loadPendingDrafts();
        } else if (result.data?.code === "final_approval_already_pending") {
          showToast("已有进行中的终验单，请在系统终验窗确认", "ok");
          await loadPendingDrafts();
        } else if (result.data?.code === "task_already_accepted") {
          showToast("任务已完成终验", "ok");
        } else if (result.data?.code === "review_blocker_requires_override") {
          showToast(result.data?.error || "只读对抗评审存在阻断项，请在右侧评审面板按意见转返工或人工复核放行", "warn");
          if (ctx.activeDrawer !== "review") setDrawer("review");
          if (ctx.reviewRunnerPanel) ctx.reviewRunnerPanel.open = true;
        } else if (result.data?.code === "final_approval_not_ready") {
          showToast("当前任务未处于可终验状态", "warn");
        } else {
          showToast("暂未确认重发终验结果，请查看任务状态", "warn");
        }
        await loadProjects();
      } finally {
        ctx.reacceptingTask = false;
        if (ctx.chatReacceptBtn) ctx.chatReacceptBtn.disabled = false;
        renderActiveWorkspace();
      }
    }

    function cancellableTaskRef(task) {
      if (!task || task.archived) return "";
      const live = resolveTaskRef(task);
      if (task.kind === "live" || /^TASK-[A-F0-9]{8}$/.test(live)) {
        return !isTerminalTaskStatus(task) && isActiveLiveSnapshotTask(task) && /^TASK-[A-F0-9]{8}$/.test(live) ? live : "";
      }
      const draft = task.requestId;
      if (!task.pendingStrict && ["pending", "queued"].includes(ctx.requests.get(draft)?.state ?? task.cliStartState)) {
        if (/^start-[a-f0-9]{32}$/.test(draft || "")) return draft;
      }
      return "";
    }

    async function handleChatCancel() {
      const task = findActiveTask();
      const ref = cancellableTaskRef(task);
      if (!ref || ctx.cancellingTask || window.confirm?.(`终止「${displayTaskTitle(task)}」？`) !== true) return;
      ctx.cancellingTask = true;
      if (ctx.chatCancelBtn) ctx.chatCancelBtn.disabled = true;
      try {
        const result = await apiJson(`/api/tasks/${encodeURIComponent(ref)}/manage`, {
          method: "POST", body: { action: "cancel" },
        });
        if (result.ok && result.data?.state === "cancelled" && result.data?.taskRef === ref) {
          task.status = "cancelled";
          if (ref.startsWith("start-")) {
            task.cliStartState = "cancelled";
            report(ref, { state: "cancelled" });
            ctx.requests.delete(ref);
          } else {
            applyLiveTerminal(task, "cancelled");
          }
          if (ctx.modalStartRequestId === ref || ctx.modalFinalTaskRef === ref) closeApprovalModal();
          showToast("任务已终止", "ok");
        } else if (result.data?.code === "cancel_stop_unconfirmed") {
          showToast("已请求停止，确认停写后结束任务", "warn");
        } else if (result.data?.code === "task_cancel_task_ref_required") {
          showToast("任务已起跑，请打开执行中的任务后再终止", "warn");
          await readDraftStatus();
        } else if (result.data?.code === "task_closed") {
          showToast("任务已结束", "warn");
          if (ref.startsWith("start-")) await readDraftStatus();
          else await readHistoricalTaskStatus(task);
        } else {
          showToast("暂未确认终止结果，请查看任务状态", "warn");
        }
        await loadProjects();
      } finally {
        ctx.cancellingTask = false;
        if (ctx.chatCancelBtn) ctx.chatCancelBtn.disabled = false;
        renderActiveWorkspace();
      }
    }

    async function handleTaskRenameSubmit(event) {
      event.preventDefault();
      const taskRenameSave = ctx.taskRenameSave;
      const taskRenameCancel = ctx.taskRenameCancel;
      const taskRenameInput = ctx.taskRenameInput;
      const taskRenameStatus = ctx.taskRenameStatus;
      const taskRenameDialog = ctx.taskRenameDialog;
      if (!ctx.renameTarget || taskRenameSave.disabled) return;
      const { kind, projectId, ref } = ctx.renameTarget;
      const title = taskRenameInput.value.trim();
      if (!title || Array.from(title).length > 120) {
        taskRenameStatus.textContent = "请输入 1–120 个字符";
        taskRenameStatus.hidden = false;
        return;
      }
      if (kind === "project") {
        taskRenameStatus.hidden = true;
        taskRenameSave.disabled = taskRenameCancel.disabled = true;
        try {
          const result = await apiJson("/api/projects/rename", {
            method: "POST", body: { project_id: projectId, name: title },
          });
          const targetProj = ctx.projects.find((p) => p.id === projectId);
          if ((result.ok && result.data?.project) || result.unavailable) {
            if (targetProj) targetProj.name = result.data?.project?.name || title;
            renderSidebarTree();
            if (ctx.activeView === "task") renderActiveWorkspace();
            taskRenameDialog.close();
            showToast("已重命名文件夹", "ok");
          } else {
            taskRenameStatus.textContent = "文件夹名称未保存";
            taskRenameStatus.hidden = false;
          }
        } finally {
          taskRenameSave.disabled = taskRenameCancel.disabled = false;
        }
        return;
      }
      const targetProj = ctx.projects.find((p) => p.id === projectId);
      const targetTask = targetProj?.tasks.find((task) => task.id === ref || resolveTaskRef(task) === ref);
      if (targetTask && !isServerBackedTask(targetTask)) {
        targetTask.title = title;
        taskRenameStatus.hidden = true;
        renderSidebarTree();
        if (ctx.activeView === "task") renderActiveWorkspace();
        taskRenameDialog.close();
        showToast("已重命名会话", "ok");
        return;
      }
      const manageSeq = (ctx.taskManageSeq += 1);
      taskRenameStatus.hidden = true;
      taskRenameSave.disabled = taskRenameCancel.disabled = true;
      try {
        const result = await apiJson(`/api/tasks/${encodeURIComponent(ref)}/manage`, {
          method: "POST", body: { action: "rename", projectId, title },
        });
        let confirmed = false;
        if (manageSeq === ctx.taskManageSeq && result.ok && result.data?.state) {
          ctx.serverTaskStates.set(ref, result.data.state);
          persistLocalTaskStates();
          confirmed = true;
        } else if (result.unavailable || result.timedOut) {
          const synced = await loadProjects();
          const observed = ctx.serverTaskStates.get(ref);
          confirmed = Boolean(synced && observed?.project_id === projectId && !observed.deleted && observed.display_title === title);
        }
        if (confirmed) {
          renderSidebarTree();
          if (ctx.activeView === "task") renderActiveWorkspace();
          taskRenameDialog.close();
        } else {
          taskRenameStatus.textContent = (result.unavailable || result.timedOut) ? "保存结果待确认，请刷新核对" : "任务名称未保存";
          taskRenameStatus.hidden = false;
        }
      } finally {
        taskRenameSave.disabled = taskRenameCancel.disabled = false;
      }
    }

    async function manageTaskSession(proj, task, action, targetProjectId) {
      if (!proj || !task) return;
      if ((action === "delete" || action === "archive") && isProtectedActiveLiveTask(task)) {
        showToast(action === "delete" ? "运行中的当前主任务不能删除" : "运行中的当前主任务不能归档", "warn");
        return;
      }
      if (action === "delete" && window.confirm?.(`确定删除会话「${displayTaskTitle(task)}」？此操作无法撤销。`) !== true) return;
      const manageSeq = (ctx.taskManageSeq += 1);
      const manageRef = resolveTaskRef(task) || task.requestId || task.id;
      if (!isServerBackedTask(task)) {
        if (action === "move" && targetProjectId) {
          const destProj = ctx.projects.find((p) => p.id === targetProjectId);
          if (!destProj || destProj === proj) return;
          if (task.discussionId && destProj.tasks.some((item) => item !== task && item.discussionId === task.discussionId)) {
            showToast("目标项目已存在同标识草稿讨论，无法移入", "warn");
            return;
          }
          if (!task.originProjectId) task.originProjectId = task.projectId || proj.id;
          proj.tasks = proj.tasks.filter((item) => item !== task);
          task.projectId = destProj.id;
          task.archived = false;
          destProj.collapsed = false;
          destProj.tasks.unshift(task);
          selectTask(destProj.id, task.id);
          showToast(`已移动至「${destProj.name}」`, "ok");
          return;
        }
        if (action === "archive" || action === "unarchive") {
          const nextArchived = action === "archive";
          task.archived = nextArchived;
          if (nextArchived) {
            proj.showArchived = true;
            clearTaskEphemeralState(task.id);
          }
          renderSidebarTree();
          if (ctx.activeView === "task") renderActiveWorkspace();
          if (ctx.activeDrawer === "archive") renderArchiveDrawer();
          showToast(nextArchived ? "已归档会话" : "已恢复会话", "ok");
          return;
        }
        if (action === "delete") {
          if (task.discussionId) {
            const primaryPid = task.originProjectId || task.projectId || proj.id;
            markDraftDiscussionDeleted(primaryPid, task.discussionId);
            void apiJson(`/api/tasks/${encodeURIComponent("draft-" + task.discussionId)}/manage`, {
              method: "POST",
              body: { action: "delete", projectId: primaryPid },
            });
          }
          proj.tasks = proj.tasks.filter((item) => item !== task);
          ctx.archivedLiveTasks.delete(task.id);
          clearTaskEphemeralState(task.id);
          if (ctx.activeTaskId === task.id) {
            ctx.activeTaskId = "";
            const nextTask = proj.tasks.find((item) => !item.archived);
            if (nextTask) selectTask(proj.id, nextTask.id);
            else createTaskInProject(proj.id);
          } else {
            renderSidebarTree();
          }
          if (ctx.activeDrawer === "archive") renderArchiveDrawer();
          showToast("已删除会话", "ok");
        }
        return;
      }
      const res = await apiJson(`/api/tasks/${encodeURIComponent(manageRef)}/manage`, {
        method: "POST",
        body: {
          action,
          targetProjectId: targetProjectId || undefined,
          projectId: task.projectId || proj.id,
          title: task.title || "",
        },
      });
      if (!res.ok) {
        if (res.unavailable || res.timedOut) {
          const synced = await loadProjects();
          if (manageSeq !== ctx.taskManageSeq) return;
          const st = ctx.serverTaskStates.get(manageRef) || ctx.serverTaskStates.get(task.id) || null;
          const confirmed = Boolean(synced && st && (
            (action === "delete" && Boolean(st.deleted))
            || (action === "archive" && !st.deleted && st.archived === true)
            || (action === "unarchive" && !st.deleted && st.archived === false)
            || (action === "move" && !st.deleted && targetProjectId && st.project_id === targetProjectId)
          ));
          if (confirmed) {
            if (action === "delete" || action === "archive") clearTaskEphemeralState(task.id);
            if (action === "delete" && ctx.activeTaskId === task.id) {
              ctx.activeTaskId = "";
              const nextTask = proj.tasks.find((t) => !t.archived);
              if (nextTask) selectTask(proj.id, nextTask.id);
              else createTaskInProject(proj.id);
            }
            if (action === "move") {
              const destProj = ctx.projects.find((p) => p.id === targetProjectId);
              showToast(`已移动至「${destProj?.name || targetProjectId}」`, "ok");
            } else if (action === "archive" || action === "unarchive") {
              showToast(action === "archive" ? "已归档会话" : "已恢复会话", "ok");
            } else {
              showToast("已删除会话", "ok");
            }
            return;
          }
          showToast("操作结果待确认，请刷新核对", "warn");
          return;
        }
        const code = res.data?.code || "";
        if (code === "active_live_task_cannot_delete") {
          showToast("运行中的当前主任务不能删除", "warn");
          return;
        }
        if (code === "active_live_task_cannot_archive") {
          showToast("运行中的当前主任务不能归档", "warn");
          return;
        }
        if (code === "live_task_status_unverified") {
          showToast("无法核验任务实时状态，操作已拒绝", "warn");
          return;
        }
        if (code === "historical_task_readonly") {
          showToast("历史部署任务为只读，不支持此操作", "warn");
          return;
        }
        showToast("操作未生效，请稍后重试", "warn");
        return;
      }
      if (manageSeq !== ctx.taskManageSeq) return;

      if (action === "move" && targetProjectId) {
        const destProj = ctx.projects.find((p) => p.id === targetProjectId);
        if (!destProj || destProj === proj) return;
        proj.tasks = proj.tasks.filter((t) => t !== task);
        task.projectId = destProj.id;
        task.archived = false;
        destProj.collapsed = false;
        destProj.tasks.unshift(task);
        const nextSt = res.data?.state || { task_id: manageRef, project_id: destProj.id, archived: false, deleted: false, title: task.title || "" };
        ctx.serverTaskStates.set(manageRef, nextSt);
        if (manageRef !== task.id) ctx.serverTaskStates.delete(task.id);
        persistLocalTaskStates();
        selectTask(destProj.id, task.id);
        await loadProjects();
        showToast(`已移动至「${destProj.name}」`, "ok");
        return;
      }

      if (action === "archive" || action === "unarchive") {
        const nextArchived = action === "archive";
        task.archived = nextArchived;
        if (nextArchived) {
          proj.showArchived = true;
          clearTaskEphemeralState(task.id);
        }
        const prevSt = ctx.serverTaskStates.get(manageRef) || ctx.serverTaskStates.get(task.id) || {};
        ctx.serverTaskStates.set(manageRef, {
          ...prevSt,
          task_id: manageRef,
          project_id: task.projectId || proj.id,
          archived: nextArchived,
          deleted: false,
          title: res.data?.state?.title || task.title || "",
        });
        if (manageRef !== task.id) ctx.serverTaskStates.delete(task.id);
        persistLocalTaskStates();
        renderSidebarTree();
        if (ctx.activeView === "task") renderActiveWorkspace();
        await loadProjects();
        showToast(nextArchived ? "已归档会话" : "已恢复会话", "ok");
        return;
      }

      if (action === "delete") {
        proj.tasks = proj.tasks.filter((t) => t !== task);
        ctx.archivedLiveTasks.delete(task.id);
        clearTaskEphemeralState(task.id);
        ctx.serverTaskStates.set(manageRef, { task_id: manageRef, project_id: proj.id, archived: false, deleted: true, title: "" });
        if (manageRef !== task.id) ctx.serverTaskStates.delete(task.id);
        persistLocalTaskStates();
        if (ctx.activeTaskId === task.id) {
          ctx.activeTaskId = "";
          const nextTask = proj.tasks.find((t) => !t.archived);
          if (nextTask) selectTask(proj.id, nextTask.id);
          else createTaskInProject(proj.id);
        } else {
          renderSidebarTree();
        }
        await loadProjects();
        showToast("已删除会话", "ok");
      }
    }

    async function handleProjectCreateSubmit(event) {
      event.preventDefault();
      const name = String(ctx.projectNameInput?.value || "").trim();
      const workspacePath = String(ctx.projectWorkspaceInput?.value || "").trim();
      const repoBranch = String(ctx.projectBranchInput?.value || "").trim();
      if (!name) {
        if (ctx.projectModalFeedback) {
          ctx.projectModalFeedback.textContent = "请填写项目名称。";
          ctx.projectModalFeedback.className = "approval-modal-feedback is-warn";
          ctx.projectModalFeedback.hidden = false;
        }
        ctx.projectNameInput?.focus();
        return;
      }

      if (ctx.projectModalSubmit) ctx.projectModalSubmit.disabled = true;
      const res = await apiJson("/api/projects", {
        method: "POST",
        body: { name, workspace_path: workspacePath, repo_branch: repoBranch },
      });
      if (ctx.projectModalSubmit) ctx.projectModalSubmit.disabled = false;

      if (res.ok && res.data?.ok !== false) {
        const p = res.data?.project || res.data || {};
        const pid = p.project_id || p.id || ("proj-" + (ctx.projectCounter += 1));
        let proj = ctx.projects.find((item) => item.id === pid);
        if (!proj) {
          proj = {
            id: pid,
            name: p.name || name,
            workspacePath: p.workspace_path ?? workspacePath,
            repoBranch: p.repo_branch ?? repoBranch,
            createdAt: p.created_at || new Date().toISOString(),
            collapsed: false,
            folderDeleted: false,
            archived: false,
            showAllTasks: false,
            tasks: [buildDraftTask(pid)],
          };
          ctx.projects.push(proj);
        }
        closeProjectModal();
        selectTask(proj.id, proj.tasks[0]?.id || "");
        showToast(`已创建本地项目分组「${proj.name}」（仅工作台本地视图）`, "ok");
        return;
      }

      if (res.unavailable) {
        ctx.projectCounter += 1;
        const localPid = "proj-" + ctx.projectCounter;
        const firstTask = buildDraftTask(localPid);
        const localProj = {
          id: localPid,
          name,
          workspacePath,
          repoBranch,
          createdAt: new Date().toISOString(),
          collapsed: false,
          folderDeleted: false,
          archived: false,
          showAllTasks: false,
          tasks: [firstTask],
        };
        ctx.projects.push(localProj);
        closeProjectModal();
        selectTask(localProj.id, firstTask.id);
        showToast("离线预览：项目仅保存在当前页面", "warn");
        return;
      }

      if (ctx.projectModalFeedback) {
        ctx.projectModalFeedback.textContent = formatProjectError(res.data);
        ctx.projectModalFeedback.className = "approval-modal-feedback is-danger";
        ctx.projectModalFeedback.hidden = false;
      }
    }

    function roleMiniQuotaInfo(roleId) {
      const poolsList = normalizeQuotaPoolsArray(ctx.liveQuotaPoolsData?.pools);
      const bindings = ctx.liveQuotaPoolsData?.bindings && typeof ctx.liveQuotaPoolsData.bindings === "object"
        ? ctx.liveQuotaPoolsData.bindings
        : {};
      const boundPoolId = bindings[roleId] || "";
      const pool = (boundPoolId ? poolsList.find((p) => p.id === boundPoolId) : null)
        || poolsList.find((p) => p.role === roleId || (Array.isArray(p.sharedByRoles) && p.sharedByRoles.includes(roleId)) || (Array.isArray(p.roles) && p.roles.includes(roleId)));
      if (pool) {
        const subs = validPoolSubPools(pool);
        if (pool.supported !== false && pool.status !== "unsupported" && subs.length) {
          const pct = Math.round(Math.min(...subs.map((s) => s.pct)));
          return { pct, label: `${pct}%` };
        }
        if (pool.statusText) return { pct: null, label: String(pool.statusText) };
      }
      const q = ctx.liveQuotasOverride?.[roleId] || window.SANYUAN_SAMPLE?.stardust?.quota?.[roleId];
      const ratio = validQuotaRatio(q?.remainingRatio) ?? validQuotaRatio(q?.fiveHourRatio) ?? validQuotaRatio(q?.weeklyRatio);
      if (ratio !== null) {
        const pct = Math.round(ratio * 100);
        return { pct, label: `${pct}%` };
      }
      return { pct: null, label: roleId === "dsh" ? "未开放" : "—" };
    }

    function modelTierText(roleId, modelId) {
      const id = typeof modelId === "string" ? modelId.trim() : "";
      const roleEntry = ctx.modelsCatalog?.[roleId];
      const list = Array.isArray(roleEntry?.availableModels)
        ? roleEntry.availableModels
        : (Array.isArray(roleEntry?.models) ? roleEntry.models : []);
      if (!id) {
        const defId = roleEntry?.selectedModel || roleEntry?.defaultModel || "";
        const defHit = list.find((m) => m?.id === defId);
        const defLabel = (defHit?.displayName && defHit.displayName !== "未识别档位")
          ? defHit.displayName
          : (roleEntry?.defaultDisplayName && roleEntry.defaultDisplayName !== "未识别档位" ? roleEntry.defaultDisplayName : defId);
        return defLabel ? `默认 · ${defLabel}` : "默认档位";
      }
      const hit = list.find((m) => m?.id === id);
      if (hit?.displayName && hit.displayName !== "未识别档位") return `${hit.displayName}`;
      return id;
    }

    function renderComposerModelPopover() {
      const composerModelRolesEl = ctx.composerModelRolesEl;
      const composerModelFlyoutEl = ctx.composerModelFlyoutEl;
      if (!composerModelRolesEl || !composerModelFlyoutEl) return;
      if (ctx.hoverRoleSwitchTimer) {
        window.clearTimeout(ctx.hoverRoleSwitchTimer);
        ctx.hoverRoleSwitchTimer = null;
      }
      const displayRoles = activeDisplayRoles();
      if (!ctx.activeModelHoverRole || !displayRoles.some(([rid]) => rid === ctx.activeModelHoverRole)) {
        ctx.activeModelHoverRole = displayRoles[0]?.[0] || "codex";
      }
      const activateRole = (targetRoleId) => {
        if (ctx.hoverRoleSwitchTimer) {
          window.clearTimeout(ctx.hoverRoleSwitchTimer);
          ctx.hoverRoleSwitchTimer = null;
        }
        ctx.activeModelHoverRole = targetRoleId;
        for (const el of composerModelRolesEl.children) {
          el.classList.toggle("is-active", el.dataset.role === targetRoleId);
        }
        renderComposerModelFlyout(targetRoleId);
      };
      const roleBtns = displayRoles.map(([roleId, roleName], idx) => {
        const btn = node("button", "", "composer-model-role-btn" + (ctx.activeModelHoverRole === roleId ? " is-active" : ""));
        btn.type = "button";
        const meta = node("span", "", "composer-model-role-meta");
        meta.append(agentAvatar(roleId, "is-sm"), node("strong", roleName));
        const right = node("span", "", "composer-model-role-right");
        right.append(node("span", shortModelLabel(roleId), "composer-model-role-cur"), svgIcon("icon-chevron-right"));
        btn.append(meta, right);
        btn.dataset.role = roleId;
        btn.addEventListener("mouseenter", () => {
          if (ctx.hoverRoleSwitchTimer) window.clearTimeout(ctx.hoverRoleSwitchTimer);
          if (ctx.activeModelHoverRole === roleId) return;
          ctx.hoverRoleSwitchTimer = window.setTimeout(() => {
            ctx.hoverRoleSwitchTimer = null;
            activateRole(roleId);
          }, 75);
        });
        btn.addEventListener("mouseleave", () => {
          if (ctx.hoverRoleSwitchTimer) {
            window.clearTimeout(ctx.hoverRoleSwitchTimer);
            ctx.hoverRoleSwitchTimer = null;
          }
        });
        btn.addEventListener("click", () => {
          if (ctx.hoverRoleSwitchTimer) {
            window.clearTimeout(ctx.hoverRoleSwitchTimer);
            ctx.hoverRoleSwitchTimer = null;
          }
          activateRole(roleId);
        });
        btn.addEventListener("keydown", (e) => {
          if (e.key === "ArrowDown") {
            e.preventDefault();
            const next = composerModelRolesEl.children[(idx + 1) % composerModelRolesEl.children.length];
            next?.focus();
            next?.click();
          } else if (e.key === "ArrowUp") {
            e.preventDefault();
            const prev = composerModelRolesEl.children[(idx - 1 + composerModelRolesEl.children.length) % composerModelRolesEl.children.length];
            prev?.focus();
            prev?.click();
          } else if (e.key === "ArrowRight") {
            e.preventDefault();
            activateRole(roleId);
            composerModelFlyoutEl.querySelector("button")?.focus();
          }
        });
        return btn;
      });
      composerModelRolesEl.replaceChildren(...roleBtns);
      renderComposerModelFlyout(ctx.activeModelHoverRole);
    }

    function quotaMeters(value) {
      const list = node("div", "", "workbench-quota");
      let reportedCount = 0;
      for (const [key, label] of Object.entries(ctx.quotaMetricLabels)) {
        const ratio = validQuotaRatio(value?.[key]);
        if (ratio === null) continue;
        reportedCount += 1;
        const percent = Math.round(ratio * 100) + "%";
        const row = node("div", "", "quota-metric");
        const bar = node("progress", "");
        bar.max = 1;
        bar.value = ratio;
        bar.setAttribute("aria-label", label);
        row.append(node("span", label), node("span", percent, "quota-value"), bar);
        list.append(row);
      }
      if (!reportedCount) {
        const row = node("div", "", "quota-metric");
        row.append(node("span", "额度"), node("span", "未上报", "quota-value is-unreported"));
        list.append(row);
      } else if (value?.source === "estimate") {
        list.append(node("span", "估算", "workbench-session-meta"));
      }
      return list;
    }

    function avgMetricRatio(quotaMap, key) {
      const vals = [];
      for (const [role] of activeDisplayRoles([quotaMap])) {
        const n = validQuotaRatio(quotaMap?.[role]?.[key]);
        if (n !== null) vals.push(n);
      }
      if (!vals.length) return null;
      return vals.reduce((a, b) => a + b, 0) / vals.length;
    }

    function roleQuotaSummary(roleId) {
      const liveQuotaPoolsData = ctx.liveQuotaPoolsData;
      if (liveQuotaPoolsData && Array.isArray(liveQuotaPoolsData.pools)) {
        const bindings = liveQuotaPoolsData.bindings || {};
        const poolId = bindings[roleId];
        const pool = liveQuotaPoolsData.pools.find((p) => p && (p.id === poolId || (Array.isArray(p.roles) && p.roles.includes(roleId))));
        if (pool) {
          const subPools = validPoolSubPools(pool);
          if (pool.supported !== false && pool.ok !== false && subPools.length) {
            const minPct = Math.min(...subPools.map((s) => s.pct));
            return { pct: minPct, label: `${minPct}%` };
          }
          if (typeof pool.remainingRatio === "number" && Number.isFinite(pool.remainingRatio)) {
            const pct = Math.max(0, Math.min(100, Math.round(pool.remainingRatio * 100)));
            return { pct, label: `${pct}%` };
          }
          return { pct: null, label: "暂不可查" };
        }
      }
      const snapshot = window.SANYUAN_SAMPLE || {};
      const qMap = ctx.liveQuotasOverride || (!isSnapshotStale() ? (snapshot.stardust?.quota || {}) : {});
      const q = qMap?.[roleId];
      const ratio = validQuotaRatio(q?.remainingRatio) ?? validQuotaRatio(q?.fiveHourRatio) ?? validQuotaRatio(q?.weeklyRatio);
      if (ratio !== null) {
        const pct = Math.round(ratio * 100);
        return { pct, label: `${pct}%` };
      }
      return { pct: null, label: roleId === "dsh" ? "暂不可查" : "未上报" };
    }

    function shouldExcludeKimiFromAutoRefresh() {
      const pools = normalizeQuotaPoolsArray(ctx.liveQuotaPoolsData?.pools);
      const kimiPool = pools.find(
        (item) => item && item.provider === "kimi_official" && item.reauthRole === "kimicode",
      );
      if (!kimiPool) return false;
      const current = ctx.poolLoginActivity.get(kimiPool.id);
      if (current?.busy || current?.confirmation || current?.error) return true;
      const now = Date.now();
      return ctx.lastKimiAutoRenewAt > 0 && (now - ctx.lastKimiAutoRenewAt) < ctx.KIMI_AUTO_RENEW_COOLDOWN_MS;
    }

    function renderQuotaDashboard() {
      if (ctx.liveQuotaPoolsData && normalizeQuotaPoolsArray(ctx.liveQuotaPoolsData.pools).length > 0) {
        renderQuotaPoolView(ctx.liveQuotaPoolsData);
        return;
      }
      if (ctx.quotaBindingsCard) ctx.quotaBindingsCard.hidden = true;
      ctx.quotaCardsGrid?.classList.remove("is-grouped");
      const snapshot = window.SANYUAN_SAMPLE || {};
      const live = !isSnapshotStale();
      const quotaMap = ctx.liveQuotasOverride || (live ? (snapshot.stardust?.quota || {}) : {});
      if (ctx.quotaSyncNote) {
        ctx.quotaSyncNote.textContent = ctx.ccSwitchAvailable
          ? "cc-switch 实时同步"
          : (ctx.liveQuotasOverride ? "本地配额实时同步" : (live ? "实时同步" : "快照离线 · 未虚构数值"));
      }

      const roles = ctx.roles;
      const quotaMetricLabels = ctx.quotaMetricLabels;
      const reportedRoles = roles.filter(([r]) => {
        const q = quotaMap?.[r];
        if (!q) return false;
        return Object.keys(quotaMetricLabels).some((k) => validQuotaRatio(q[k]) !== null)
          || (Number(q.requestCount) > 0 || Number(q.providerCount) > 0);
      });
      const avgRemain = avgMetricRatio(quotaMap, "remainingRatio");
      const avgContext = avgMetricRatio(quotaMap, "contextRatio");
      const avgCache = avgMetricRatio(quotaMap, "cacheHitRatio");
      const totalTodayUsd = roles.reduce((acc, [r]) => acc + (Number(quotaMap?.[r]?.todayCostUsd) || 0), 0);
      const totalAllUsd = roles.reduce((acc, [r]) => acc + (Number(quotaMap?.[r]?.totalCostUsd) || 0), 0);
      if (ctx.quotaSyncNote && ctx.ccSwitchAvailable && totalAllUsd > 0) {
        ctx.quotaSyncNote.textContent = `cc-switch 实时 · 今日 $${totalTodayUsd.toFixed(2)} · 累计 $${totalAllUsd.toFixed(2)}`;
      }
      const anyLow = reportedRoles.some(([r]) => {
        const q = quotaMap[r];
        const rem = validQuotaRatio(q?.remainingRatio);
        const fh = validQuotaRatio(q?.fiveHourRatio);
        return (rem !== null && rem < 0.25) || (fh !== null && fh < 0.25);
      });

      if (ctx.sidebarQuotaPill) {
        if (avgRemain !== null) {
          ctx.sidebarQuotaPill.textContent = Math.round(avgRemain * 100) + "%";
          ctx.sidebarQuotaPill.classList.toggle("is-low", anyLow);
          ctx.sidebarQuotaPill.hidden = false;
        } else if (avgCache !== null) {
          ctx.sidebarQuotaPill.textContent = Math.round(avgCache * 100) + "%";
          ctx.sidebarQuotaPill.classList.remove("is-low");
          ctx.sidebarQuotaPill.hidden = false;
        } else {
          ctx.sidebarQuotaPill.hidden = true;
        }
      }

      if (!ctx.quotaSummaryGrid || !ctx.quotaCardsGrid) return;

      const kpis = [
        {
          label: "平均剩余额度",
          value: avgRemain !== null ? Math.round(avgRemain * 100) + "%" : "—",
          tone: avgRemain !== null && avgRemain < 0.2 ? "is-low" : avgRemain !== null && avgRemain < 0.45 ? "is-warn" : "",
        },
        { label: "已上报成员", value: `${reportedRoles.length} / ${roles.length}`, tone: "" },
        { label: "平均上下文占用", value: avgContext !== null ? Math.round(avgContext * 100) + "%" : "—", tone: "" },
        {
          label: totalAllUsd > 0 && avgCache !== null ? "平均缓存命中" : (totalAllUsd > 0 ? "累计费用 / 今日" : "平均缓存命中"),
          value: avgCache !== null ? Math.round(avgCache * 100) + "%" : (totalAllUsd > 0 ? `$${totalAllUsd.toFixed(2)}` : "—"),
          tone: "",
        },
      ];
      ctx.quotaSummaryGrid.replaceChildren(...kpis.map((kpi) => {
        const card = node("div", "", "quota-kpi-card");
        card.append(node("span", kpi.label, "quota-kpi-label"), node("strong", kpi.value, "quota-kpi-value " + kpi.tone));
        return card;
      }));

      const ordered = [
        ...reportedRoles,
        ...roles.filter(([r]) => !reportedRoles.some(([rr]) => rr === r)),
      ];
      ctx.quotaCardsGrid.replaceChildren(...ordered.map(([roleId, roleName]) => {
        const q = quotaMap?.[roleId];
        const provList = Array.isArray(ctx.liveProvidersByRole?.[roleId]) ? ctx.liveProvidersByRole[roleId] : [];
        const hasMetrics = q && Object.keys(quotaMetricLabels).some((k) => validQuotaRatio(q[k]) !== null);
        const hasData = Boolean(hasMetrics || (q && (Number(q.requestCount) > 0 || Number(q.providerCount) > 0)) || provList.length);
        const card = node("article", "", "quota-agent-card");

        const head = node("div", "", "quota-agent-head");
        const meta = node("div", "", "quota-agent-meta");
        const [originLabel] = hostOrigin(roleId);
        meta.append(node("strong", roleName), node("span", originLabel));

        const badges = node("div", "", "quota-agent-badges");
        if (hasData) {
          if (q?.source === "estimate") badges.append(node("span", "估算", "kanban-chip is-muted"));
          const rem = validQuotaRatio(q?.remainingRatio) ?? validQuotaRatio(q?.fiveHourRatio);
          const activeName = q?.activeProvider?.name || "";
          const statusInfo = roleId === "dsh" && rem === null
            ? ["暂不支持查余额", "muted"]
            : rem === null ? [activeName || "已上报", "info"]
            : rem < 0.2 ? ["紧缺", "danger"]
            : rem < 0.5 ? ["偏低", "warn"]
            : ["充足", "ok"];
          badges.append(node("span", statusInfo[0], "kanban-chip is-" + statusInfo[1]));
        } else {
          badges.append(node("span", roleId === "dsh" ? "暂不支持查余额" : "未上报", "kanban-chip is-muted"));
        }
        head.append(agentAvatar(roleId, "is-lg"), meta, badges);
        card.append(head);

        if (q && (Number(q.requestCount) > 0 || Number(q.totalCostUsd) > 0 || Number(q.todayCostUsd) > 0)) {
          const usageLine = node("div", "", "quota-agent-usage");
          usageLine.append(
            node("span", `今日 $${Number(q.todayCostUsd || 0).toFixed(2)}`),
            node("span", `累计 $${Number(q.totalCostUsd || 0).toFixed(2)}`),
            node("span", `${Number(q.requestCount || 0).toLocaleString()} 次请求`),
          );
          card.append(usageLine);
        }

        const bars = node("div", "", "quota-bars");
        for (const [key, label] of Object.entries(quotaMetricLabels)) {
          const ratio = validQuotaRatio(q?.[key]);
          const row = node("div", "", "quota-bar-row");
          if (ratio === null) {
            const emptyText = hasData ? "—" : "未上报";
            row.append(node("span", label), node("span", emptyText, "quota-value is-unreported"));
            const track = node("div", "", "quota-bar-track is-unreported");
            bars.append(row, track);
            continue;
          }
          const pct = Math.round(ratio * 100);
          row.append(node("span", label), node("span", pct + "%", "quota-value"));
          const track = node("div", "", "quota-bar-track");
          const fill = node("div", "", "quota-bar-fill");
          if (["remainingRatio", "fiveHourRatio", "weeklyRatio"].includes(key)) {
            if (ratio < 0.2) fill.classList.add("is-low");
            else if (ratio < 0.45) fill.classList.add("is-warn");
            else fill.classList.add("is-ok");
          }
          fill.style.width = pct + "%";
          track.append(fill);
          row.append(track);
          bars.append(row);
        }
        card.append(bars);

        if (provList.length) {
          const swRow = node("div", "", "quota-provider-row");
          const switchableProvs = provList.filter((pv) => isProviderSwitchSupported(pv, roleId));
          if (switchableProvs.length) {
            const sel = node("select", "", "quota-provider-select");
            sel.setAttribute("aria-label", `${roleName} Provider 切换`);
            const defaultPv = switchableProvs.find((pv) => pv.isCurrent) || switchableProvs[0];
            for (const pv of switchableProvs) {
              const opt = node("option", pv.name + (pv.isCurrent ? "（当前）" : ""));
              opt.value = pv.id;
              if (pv.id === defaultPv.id) opt.selected = true;
              sel.append(opt);
            }
            sel.value = defaultPv.id;
            const swBtn = node("button", "申请切换", "button button-secondary quota-switch-btn");
            swBtn.type = "button";
            swBtn.addEventListener("click", async () => {
              const chosenId = sel.value;
              const chosen = switchableProvs.find((pv) => pv.id === chosenId);
              if (!chosen || !isProviderSwitchSupported(chosen, roleId)) return;
              swBtn.disabled = true;
              const res = await apiJson("/api/providers/switch", {
                method: "POST",
                body: { role: roleId, providerId: chosenId, requestedBy: "workbench" },
              });
              swBtn.disabled = false;
              if (res.ok && res.data?.status === "pending_approval") {
                showToast(`已提交 ${roleName} 切换至「${chosen?.name || chosenId}」，请在 High IL 确认窗物理批准`, "ok");
                void refreshQuotasApi();
              } else {
                showToast("无法提交配置切换请求", "warn");
              }
            });
            swRow.append(sel, swBtn);
            card.append(swRow);

            const pendingSw = ctx.pendingProviderSwitches.find((item) => item.role === roleId);
            if (pendingSw) {
              card.append(node("div", `待确认窗批准：${pendingSw.providerName}`, "quota-switch-pending"));
            }
          } else {
            const currentPv = provList.find((pv) => pv.isCurrent) || provList[0];
            const viewLabel = provList.length > 1
              ? `${currentPv.name} 等 ${provList.length} 项 · 仅查看`
              : `${currentPv.name} · 仅查看`;
            swRow.append(node("span", viewLabel, "workbench-session-meta"));
            card.append(swRow);
          }
        }
        return card;
      }));
    }

    async function requestControllerSwitch() {
      const opsLeadTargetSelect = ctx.opsLeadTargetSelect;
      const opsAdminFeedback = ctx.opsAdminFeedback;
      if (!opsLeadTargetSelect || !opsAdminFeedback) return;
      const targetRole = String(opsLeadTargetSelect.value || "").trim().toLowerCase();
      opsAdminFeedback.textContent = "正在提交主控切换申请…";
      const res = await postAdminRequest("/api/lead/controller/request", {
        target_role: targetRole, project_id: ctx.activeProjectId || "proj-default",
      });
      if (res.networkError || res.status >= 500) {
        opsAdminFeedback.textContent = "主控切换申请结果待核对，可查看确认窗，或重试同一请求";
        return;
      }
      if (res.ok && res.data?.requestId) {
        if (res.data.state === "pending") {
          ctx.pendingControlRole = { role: targetRole, expiresAt: Date.now() + 600000 };
          opsAdminFeedback.textContent = `已入队切换主控至 ${targetRole}（单号 ${res.data.requestId}），请前往桌面确认窗批准。`;
        } else {
          ctx.pendingControlRole = null;
          opsAdminFeedback.textContent = `原申请 ${res.data.requestId} 已处理，请查看确认窗历史。`;
        }
        return;
      }
      opsAdminFeedback.textContent = `未受理：${res.data?.code || "请核对当前主控绑定与在途任务"}`;
    }

    function syncRebindRoleUi() {
      const opsRebindRoleSelect = ctx.opsRebindRoleSelect;
      if (!opsRebindRoleSelect) return;
      const isZcode = String(opsRebindRoleSelect.value || "").trim().toLowerCase() === "zcode";
      if (ctx.opsRebindTargetInput) {
        ctx.opsRebindTargetInput.disabled = isZcode;
        if (isZcode) ctx.opsRebindTargetInput.value = "";
        ctx.opsRebindTargetInput.placeholder = isZcode
          ? "Z-Code 为隔离凭据端，点右侧按钮打开安全配置窗"
          : "原生端填新会话 ID（手动端留空）";
      }
      if (ctx.opsRebindRequestBtn) {
        ctx.opsRebindRequestBtn.textContent = isZcode ? "配置/更换 Z-Code 凭据" : "申请换绑";
      }
    }

    async function requestSessionRebind() {
      const opsRebindRoleSelect = ctx.opsRebindRoleSelect;
      const opsAdminFeedback = ctx.opsAdminFeedback;
      if (!opsRebindRoleSelect || !opsAdminFeedback) return;
      if (ctx.latestOpsCard?.capabilities?.providerSwitch?.wired === false) {
        opsAdminFeedback.textContent = "当前版本未接入会话换绑与凭据配置接口。";
        return;
      }
      const role = String(opsRebindRoleSelect.value || "").trim().toLowerCase();
      if (role === "zcode") {
        opsAdminFeedback.textContent = "正在打开本地安全凭据配置窗…";
        const out = await apiJson("/api/ops/credential-dialog", {
          method: "POST",
          body: { role: "zcode" },
        }).catch(() => ({ ok: false }));
        opsAdminFeedback.textContent = out.ok
          ? "已打开 Z-Code 本地凭据配置窗，完成后点上方「自检」刷新状态。"
          : "暂无法拉起本地配置窗，请确认桌面处于普通权限会话。";
        return;
      }
      const targetId = String(ctx.opsRebindTargetInput?.value || "").trim();
      const body = { role, project_id: ctx.activeProjectId || "proj-default" };
      if (targetId) body.target_id = targetId;
      opsAdminFeedback.textContent = "正在提交会话换绑申请…";
      const res = await postAdminRequest("/api/sessions/rebind/request", body);
      if (res.networkError || res.status >= 500) {
        opsAdminFeedback.textContent = "换绑申请结果待核对，可查看确认窗，或重试同一请求";
        return;
      }
      if (res.ok && res.data?.requestId) {
        opsAdminFeedback.textContent = res.data.state === "pending"
          ? `已入队更换 ${role} 会话（单号 ${res.data.requestId}），请前往桌面确认窗批准。`
          : `原申请 ${res.data.requestId} 已处理，请查看确认窗。`;
        return;
      }
      opsAdminFeedback.textContent = `未受理：${res.data?.code || "请核对目标会话与停写状态"}`;
    }

    async function updateAnalyticsBaseline(action) {
      if (ctx.analyticsBaselineResetBtn) ctx.analyticsBaselineResetBtn.disabled = true;
      if (ctx.analyticsBaselineClearBtn) ctx.analyticsBaselineClearBtn.disabled = true;
      try {
        const res = await apiJson("/api/telemetry/baseline", {
          method: "POST",
          body: { action },
        });
        if (!res.ok) {
          showToast("更新统计基线失败，请稍后重试", "error");
          return;
        }
        showToast(action === "reset" ? "已重置统计基线" : "已恢复全量统计", "ok");
        await loadAnalyticsSummary();
      } finally {
        if (ctx.analyticsBaselineResetBtn) ctx.analyticsBaselineResetBtn.disabled = false;
        if (ctx.analyticsBaselineClearBtn) ctx.analyticsBaselineClearBtn.disabled = false;
      }
    }

    async function copyAnalyticsReport() {
      const rawHours = Number(ctx.analyticsWindowSelect?.value || 168);
      const windowHours = Math.max(1, Math.min(2160, Number.isFinite(rawHours) ? rawHours : 168));
      if (ctx.analyticsCopyBtn) ctx.analyticsCopyBtn.disabled = true;
      const res = await apiJson(`/api/telemetry/report?window_hours=${windowHours}`);
      if (ctx.analyticsCopyBtn) ctx.analyticsCopyBtn.disabled = false;
      const markdown = typeof res.data?.markdown === "string" ? res.data.markdown : "";
      if (!res.ok || !markdown) {
        if (ctx.analyticsStatusMsg) ctx.analyticsStatusMsg.textContent = "导出报告失败，请稍后重试。";
        return;
      }
      if (navigator?.clipboard?.writeText) {
        try {
          await navigator.clipboard.writeText(markdown);
          if (ctx.analyticsStatusMsg) ctx.analyticsStatusMsg.textContent = "已复制 Markdown 断点分析报告";
          showToast("已复制 Markdown 断点分析报告", "ok");
          return;
        } catch (_) {
          // Fall through to status hint when clipboard API is blocked.
        }
      }
      if (ctx.analyticsStatusMsg) ctx.analyticsStatusMsg.textContent = "当前环境无法自动写入剪贴板，请通过报告接口读取 Markdown。";
    }

    return {
      loadHistoricalSnapshot,
      reacceptableTaskRef,
      handleChatReaccept,
      cancellableTaskRef,
      handleChatCancel,
      handleTaskRenameSubmit,
      manageTaskSession,
      formatProjectError,
      handleProjectCreateSubmit,
      roleMiniQuotaInfo,
      modelTierText,
      renderComposerModelPopover,
      quotaMeters,
      avgMetricRatio,
      roleQuotaSummary,
      shouldExcludeKimiFromAutoRefresh,
      renderQuotaDashboard,
      requestControllerSwitch,
      syncRebindRoleUi,
      requestSessionRebind,
      updateAnalyticsBaseline,
      copyAnalyticsReport,
    };
  }

  const api = Object.freeze({
    createWorkbenchOpsQuota,
    formatProjectError,
  });

  if (root && typeof root === "object") {
    root.TEAMUP_WORKBENCH_OPS_QUOTA = api;
  }
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this));
