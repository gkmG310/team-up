/* Team Up Workbench — Diff Renderer, Notice Audit & Modal Artifact Form Module (zero-build, CSP-compliant). */
(function attachWorkbenchDiff(root) {
  "use strict";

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

  function mergeReadbackGrantsByRev(cardList, ...sources) {
    const expectedDispByKey = new Map();
    for (const c of (Array.isArray(cardList) ? cardList : [])) {
      const cid = String(c?.cardId || "").trim();
      if (!cid) continue;
      const att = Number(c?.attempt || 0);
      const latestRun = Array.isArray(c?.runs) && c.runs.length ? c.runs[c.runs.length - 1] : null;
      const dispId = String(c?.latestDispatchId || latestRun?.dispatchId || "").trim();
      if (dispId) expectedDispByKey.set(`${cid}:${att}`, dispId);
    }
    const merged = {};
    for (const src of sources) {
      if (!src || typeof src !== "object") continue;
      for (const [gk, cand] of Object.entries(src)) {
        if (!cand || typeof cand !== "object") continue;
        const prev = merged[gk];
        if (!prev) {
          merged[gk] = cand;
          continue;
        }
        const expDisp = expectedDispByKey.get(gk) || "";
        const prevDispOk = !expDisp || !prev.dispatchId || String(prev.dispatchId) === expDisp;
        const candDispOk = !expDisp || !cand.dispatchId || String(cand.dispatchId) === expDisp;
        if (candDispOk && !prevDispOk) {
          merged[gk] = cand;
          continue;
        }
        if (prevDispOk && !candDispOk) continue;
        const prevRev = Number(prev.readbackRev || 0);
        const candRev = Number(cand.readbackRev || 0);
        if (candRev > prevRev) {
          merged[gk] = cand;
        } else if (candRev === prevRev) {
          const prevTs = String(prev.recordedAt || "");
          const candTs = String(cand.recordedAt || "");
          if (candTs > prevTs) merged[gk] = cand;
        }
      }
    }
    return merged;
  }

  function createWorkbenchDiff(ctx) {
    const {
      node,
      svgIcon,
      humanRoleName,
      hostOrigin,
      trackUiEvent,
      apiJson,
      findActiveTask,
      resolveTaskRef,
      taskOwnerProjectId,
      isCurrentlyViewing,
      isActiveLiveSnapshotTask,
      isTerminalTaskStatus,
      canLoadTaskDiff,
      getEffectiveSnapshot,
      getSnapshotLeadRole,
      activeDisplayRoles,
      isSnapshotStale,
      branchBlockReason,
      snapshotBlockRecords,
      publicBlockReason,
      blockReasonText,
      blockedReasonDisplay,
      classifyPoolGroup,
      setDrawer,
      clearDiff,
      loadTaskConclusions,
    } = ctx;

    function renderRedactedText(parent, text) {
      const raw = typeof text === "string" ? text : "";
      if (!raw) return;
      const tokenRe = /(\[SECRET_REDACTED\]|\[REDACTED_HEX\]|\[REDACTED\]|\[redacted\])/g;
      let lastIndex = 0;
      let match;
      while ((match = tokenRe.exec(raw)) !== null) {
        if (match.index > lastIndex) {
          parent.append(document.createTextNode(raw.slice(lastIndex, match.index)));
        }
        parent.append(node("span", match[0], "diff-redacted-pill"));
        lastIndex = match.index + match[0].length;
      }
      if (lastIndex < raw.length) {
        parent.append(document.createTextNode(raw.slice(lastIndex)));
      }
    }

    function setDiffStatus(message = ctx.diffMessage) {
      ctx.diffMessage = message;
      const snapshot = getEffectiveSnapshot(findActiveTask()).snapshot || window.SANYUAN_SAMPLE;
      const role = ctx.diffRole.value;
      const agent = Array.isArray(snapshot?.agents) ? snapshot.agents.find((item) => item?.id === role) : null;
      const diagnosis = isActiveLiveSnapshotTask() && snapshot?.task?.id === ctx.shownTask
        ? blockReasonText(branchBlockReason(snapshot, agent))
        : "";
      ctx.diffStatus.textContent = [message, diagnosis].filter(Boolean).join(" · ");
    }

    function diffSide(lineNumber, content, tone) {
      const present = Number.isInteger(lineNumber) && lineNumber > 0;
      const cell = node("span", "", "diff-side " + (present ? tone : "diff-empty"));
      const codeEl = document.createElement("code");
      if (present && typeof content === "string") renderRedactedText(codeEl, content);
      cell.append(node("span", present ? String(lineNumber) : "", "diff-line-number"), codeEl);
      return cell;
    }

    function renderUnifiedDiff(file) {
      const patchText = typeof file.unified === "string" && file.unified ? file.unified : (file.diff || "");
      const table = node("div", "", "diff-table diff-unified");
      table.setAttribute("aria-label", file.path + " 改动对比");
      const header = node("div", "", "diff-row diff-header");
      header.append(node("span", "旧"), node("span", "新"), node("span", "变更"));
      table.append(header);
      for (const row of parseDiffLines(patchText)) {
        const line = node("div", "", `diff-row is-${row.kind}`);
        const codeEl = document.createElement("code");
        if (["hunk", "note"].includes(row.kind)) {
          renderRedactedText(codeEl, row.text);
          line.append(codeEl);
        } else {
          const prefix = row.kind === "added" ? "+" : row.kind === "removed" ? "-" : "";
          renderRedactedText(codeEl, prefix + row.text);
          line.append(node("span", row.oldNumber ?? "", "diff-line-number"),
            node("span", row.newNumber ?? "", "diff-line-number"), codeEl);
        }
        table.append(line);
      }
      return table;
    }

    let diffFileFilterQuery = "";
    let diffActiveFilePath = "";

    function getDiffFileIndexEl() {
      if (ctx.diffFileIndex) return ctx.diffFileIndex;
      return typeof document.getElementById === "function" ? document.getElementById("diff-file-index") : null;
    }

    function resetDiffFileIndex() {
      diffFileFilterQuery = "";
      diffActiveFilePath = "";
      const el = getDiffFileIndexEl();
      if (el) {
        el.replaceChildren();
        el.hidden = true;
      }
    }

    function fileContainsRedaction(file) {
      const tokenRe = /\[SECRET_REDACTED\]|\[REDACTED_HEX\]|\[REDACTED\]|\[redacted\]/;
      if (typeof file?.unified === "string" && tokenRe.test(file.unified)) return true;
      if (typeof file?.diff === "string" && tokenRe.test(file.diff)) return true;
      if (Array.isArray(file?.rows)) {
        for (const r of file.rows) {
          if ((typeof r?.oldText === "string" && tokenRe.test(r.oldText))
              || (typeof r?.newText === "string" && tokenRe.test(r.newText))) return true;
        }
      }
      return false;
    }

    function jumpToDiffFile(filePath, { focusSummary = true } = {}) {
      const diffResults = ctx.diffResults;
      if (!diffResults || !filePath) return false;
      const entries = [...diffResults.querySelectorAll(".workbench-diff-file")];
      const target = entries.find((el) => el.dataset?.path === filePath) || null;
      if (!target) return false;
      target.open = true;
      diffActiveFilePath = filePath;
      const indexEl = getDiffFileIndexEl();
      if (indexEl) {
        for (const btn of indexEl.querySelectorAll(".diff-file-index-item")) {
          btn.classList.toggle("is-active", btn.dataset?.path === filePath);
        }
      }
      const firstHunk = target.querySelector(
        ".diff-row.is-hunk, .diff-row.is-added, .diff-row.is-removed, .diff-compare-row:not(.diff-headings)"
      );
      const scrollTarget = firstHunk || target.querySelector("summary") || target;
      try {
        scrollTarget.scrollIntoView?.({ block: "nearest", behavior: "smooth" });
      } catch (_) {
        try { scrollTarget.scrollIntoView?.(); } catch (_) {}
      }
      if (focusSummary) {
        try { target.querySelector("summary")?.focus?.({ preventScroll: true }); } catch (_) {}
      }
      return true;
    }

    function renderDiffFileIndex() {
      const indexEl = getDiffFileIndexEl();
      if (!indexEl) return;
      const files = Array.isArray(ctx.diffFiles) ? ctx.diffFiles : [];
      if (!files.length) {
        indexEl.replaceChildren();
        indexEl.hidden = true;
        return;
      }
      const q = diffFileFilterQuery.trim().toLowerCase();
      const filtered = q
        ? files.filter((f) => String(f?.path || "").toLowerCase().includes(q))
        : files;

      let box = indexEl.querySelector("details.diff-file-index-box");
      let countSpan = box?.querySelector?.(".diff-file-index-count") || null;
      let filterInput = box?.querySelector?.("input.diff-file-filter-input") || null;
      let filterCount = box?.querySelector?.(".diff-file-filter-count") || null;
      let list = box?.querySelector?.(".diff-file-index-list") || null;

      if (!box || !filterInput || !list) {
        box = node("details", "", "diff-file-index-box");
        box.open = files.length > 1 || Boolean(q);
        const summary = document.createElement("summary");
        countSpan = node("span", `文件 ${files.length}`, "diff-file-index-count");
        summary.append(
          countSpan,
          node("span", "基于任务基线至当前卡片提交", "diff-file-index-scope"),
        );
        box.append(summary);

        const filterRow = node("div", "", "diff-file-filter-row");
        filterInput = document.createElement("input");
        filterInput.type = "search";
        filterInput.id = "diff-file-filter";
        filterInput.className = "diff-file-filter-input";
        filterInput.placeholder = "筛选文件路径…";
        filterInput.setAttribute("aria-label", "筛选文件路径");
        filterInput.value = diffFileFilterQuery;
        filterInput.addEventListener("input", () => {
          diffFileFilterQuery = filterInput.value || "";
          renderDiffFileIndex();
        });
        filterCount = node("span", "", "diff-file-filter-count");
        filterCount.hidden = true;
        filterRow.append(filterInput, filterCount);
        box.append(filterRow);

        list = node("div", "", "diff-file-index-list");
        list.setAttribute("role", "list");
        box.append(list);
        indexEl.replaceChildren(box);
      } else {
        if (q) box.open = true;
        if (countSpan) countSpan.textContent = `文件 ${files.length}`;
        if (filterInput.value !== diffFileFilterQuery && document.activeElement !== filterInput) {
          filterInput.value = diffFileFilterQuery;
        }
      }

      if (filterCount) {
        filterCount.textContent = q ? `${filtered.length}/${files.length}` : "";
        filterCount.hidden = !q;
      }

      const items = [];
      if (!filtered.length) {
        items.push(node("div", "无匹配文件", "diff-file-index-scope"));
      } else {
        for (const file of filtered) {
          const itemBtn = node("button", "", "diff-file-index-item" + (diffActiveFilePath === file.path ? " is-active" : ""));
          itemBtn.type = "button";
          itemBtn.dataset.path = file.path;
          itemBtn.setAttribute("role", "listitem");
          const stText = { added: "新增", modified: "修改", deleted: "删除" }[file.status] || "";
          if (stText) {
            itemBtn.append(node("span", stText, "diff-file-index-flag is-muted"));
          }
          const pathSpan = node("span", "", "diff-file-index-path");
          pathSpan.setAttribute?.("data-i18n-skip", "1");
          pathSpan.title = file.path;
          renderRedactedText(pathSpan, file.path);
          itemBtn.append(pathSpan);

          const isBinary = file.binary === true || /binary|二进制/i.test(String(file.omittedReason || ""));
          if (isBinary) {
            itemBtn.append(node("span", "二进制", "diff-file-index-flag is-muted"));
          } else if (file.content === "omitted" || file.omittedReason) {
            itemBtn.append(node("span", "已省略", "diff-file-index-flag is-muted"));
          }
          if (file.truncated === true) {
            itemBtn.append(node("span", "截断", "diff-file-index-flag"));
          }
          if (fileContainsRedaction(file)) {
            itemBtn.append(node("span", "已脱敏", "diff-file-index-flag"));
          }
          if (Number.isInteger(file.additions) && Number.isInteger(file.deletions)) {
            itemBtn.append(node("span", `+${file.additions}/-${file.deletions}`, "diff-file-index-stat"));
          }
          itemBtn.addEventListener("click", () => {
            jumpToDiffFile(file.path, { focusSummary: true });
          });
          items.push(itemBtn);
        }
      }
      list.replaceChildren(...items);
      indexEl.hidden = false;
    }

    function renderDiff() {
      const diffResults = ctx.diffResults;
      const diffRole = ctx.diffRole;
      const split = ctx.split;
      const unified = ctx.unified;
      const open = new Set([...diffResults.querySelectorAll("details[open]")].map((item) => item.dataset.path));
      const focused = document.activeElement?.tagName === "SUMMARY" && diffResults.contains(document.activeElement)
        ? document.activeElement.closest(".workbench-diff-file")?.dataset.path : null;
      const pendingTargetPath = ctx.diffPendingFilePath;
      let matchedPendingPath = "";
      diffResults.replaceChildren();
      for (const file of ctx.diffFiles) {
        const entry = node("details", "", "workbench-diff-file");
        const state = { added: "新增", modified: "修改", deleted: "删除" }[file.status];
        entry.dataset.path = file.path;
        const isPendingMatch = Boolean(pendingTargetPath && file.path === pendingTargetPath);
        entry.open = open.has(file.path) || ctx.diffFiles.length === 1 || isPendingMatch;
        if (isPendingMatch) {
          matchedPendingPath = file.path;
          ctx.diffPendingFilePath = "";
        }
        const sum = document.createElement("summary");
        const statSuffix = (Number.isInteger(file.additions) && Number.isInteger(file.deletions))
          ? ` (+${file.additions}/-${file.deletions})`
          : "";
        renderRedactedText(sum, (state ? state + " · " : "") + file.path + statSuffix);
        entry.append(sum);
        const patchText = typeof file.unified === "string" && file.unified ? file.unified : (file.diff || "");
        if (file.truncated === true) {
          const truncNote = node("p", "该文件内容较大或已按预算截断。", "diff-truncated-note");
          if (!file._singleLoaded && canLoadTaskDiff() && typeof file.path === "string" && file.path) {
            const loadOneBtn = node("button", "加载此文件", "kanban-card-action");
            loadOneBtn.type = "button";
            loadOneBtn.style.marginLeft = "8px";
            loadOneBtn.addEventListener("click", async (event) => {
              event.preventDefault();
              event.stopPropagation();
              const activeTask = findActiveTask();
              const taskRef = resolveTaskRef(activeTask);
              const sentTaskId = activeTask?.id;
              const sentProjectId = taskOwnerProjectId(activeTask) || ctx.activeProjectId;
              const cardId = ctx.activeDiffCardId;
              const role = diffRole.value;
              if (!taskRef || (!cardId && !role)) return;
              const seq = ctx.diffSequence;
              loadOneBtn.disabled = true;
              loadOneBtn.textContent = "加载中…";
              try {
                const q = new URLSearchParams({ task_ref: taskRef, mode: "readable", file: file.path });
                if (cardId) q.set("card", cardId);
                else q.set("role", role);
                const resp = await fetch("/api/diff?" + q, { cache: "no-store", signal: AbortSignal.timeout(8000) });
                if (seq !== ctx.diffSequence || !isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) return;
                const val = await resp.json();
                const matchTarget = cardId ? (val?.cardId === cardId) : (val?.role === role);
                if (!resp.ok || val?.ok !== true || val?.taskRef !== taskRef || !matchTarget
                    || !Array.isArray(val.files) || !val.files.length || val.files[0]?.path !== file.path) {
                  loadOneBtn.textContent = "加载失败";
                  loadOneBtn.disabled = false;
                  return;
                }
                const updated = { ...val.files[0], _singleLoaded: true };
                ctx.diffFiles = ctx.diffFiles.map((item) => (item.path === file.path ? updated : item));
                ctx.diffPendingFilePath = file.path;
                renderDiff();
              } catch (_) {
                if (seq === ctx.diffSequence && isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) {
                  loadOneBtn.textContent = "加载失败";
                  loadOneBtn.disabled = false;
                }
              }
            });
            truncNote.append(loadOneBtn);
          }
          entry.append(truncNote);
        }
        if (file.content === "omitted") {
          entry.append(node("p", "暂无法预览此文件内容。"));
        } else if (ctx.diffMode === "split" && Array.isArray(file.rows) && file.rows.length) {
          const compared = node("div", "", "diff-compare");
          const headings = node("div", "", "diff-compare-row diff-headings");
          headings.append(node("span", "改前"), node("span", "改后"));
          compared.append(headings);
          for (const row of file.rows) {
            if (!row || typeof row !== "object") continue;
            const pair = node("div", "", "diff-compare-row");
            pair.append(diffSide(row.oldNumber, row.oldText, "diff-before"),
              diffSide(row.newNumber, row.newText, "diff-after"));
            compared.append(pair);
          }
          entry.append(compared);
        } else if (patchText) {
          const scroll = node("div", "", "diff-compare");
          scroll.append(renderUnifiedDiff(file));
          entry.append(scroll);
        } else {
          entry.append(node("p", file.omittedReason ? `已省略预览（${file.omittedReason}）。` : "暂无变化内容。"));
        }
        diffResults.append(entry);
        if (focused === file.path) entry.querySelector("summary").focus({ preventScroll: true });
      }
      split.disabled = !ctx.diffFiles.some((file) => file.rows?.length);
      unified.disabled = !ctx.diffFiles.length;
      split.setAttribute("aria-pressed", String(ctx.diffMode === "split" && !split.disabled));
      unified.setAttribute("aria-pressed", String(ctx.diffMode === "unified" || split.disabled));
      if (matchedPendingPath) {
        diffActiveFilePath = matchedPendingPath;
      } else {
        if (pendingTargetPath && ctx.diffFiles.length > 0) {
          ctx.diffPendingFilePath = "";
        }
        if (diffActiveFilePath && !ctx.diffFiles.some((f) => f.path === diffActiveFilePath)) {
          diffActiveFilePath = "";
        }
      }
      renderDiffFileIndex();
      if (matchedPendingPath) {
        jumpToDiffFile(matchedPendingPath, { focusSummary: false });
      }
    }

    let diffInFlightCount = 0;
    let activeDiffRequestSeq = 0;

    function getRoleDiffCards(roleId) {
      const safeRole = String(roleId || "").trim();
      if (!safeRole) return [];
      const activeTask = findActiveTask();
      const { snapshot } = getEffectiveSnapshot(activeTask);
      const pool = snapshot?.task?.dispatchPool;
      if (pool?.mode !== "dynamic_pool" || !Array.isArray(pool.cards)) return [];
      const matching = pool.cards.filter((c) => (
        c && String(c.assignedRole || "").trim() === safeRole && typeof c.cardId === "string" && c.cardId.trim()
      ));
      const isDelivered = (c) => {
        const st = String(c?.status || "");
        return st === "passed" || st === "rescued_passed" || Boolean(c?.commitSha)
          || (Array.isArray(c?.delivery?.changedFiles) && c.delivery.changedFiles.length > 0)
          || Number(c?.delivery?.diffStats?.filesChanged || 0) > 0;
      };
      const delivered = matching.filter(isDelivered);
      const ordered = delivered.length ? [...delivered, ...matching.filter((c) => !isDelivered(c))] : matching;
      return ordered.map((c) => ({
        cardId: String(c.cardId).trim(),
        title: String(c.title || "").trim(),
      }));
    }

    function ensureDiffCardSelect() {
      const diffRole = ctx.diffRole;
      if (!diffRole || typeof document.createElement !== "function") return { picker: null, select: null };
      let select = typeof document.getElementById === "function" ? document.getElementById("diff-card-select") : null;
      let picker = typeof document.getElementById === "function" ? document.getElementById("diff-card-picker") : null;
      if (!select) {
        const tools = diffRole.parentElement?.parentElement || null;
        if (!tools || typeof tools.insertBefore !== "function") return { picker: null, select: null };
        picker = document.createElement("label");
        picker.id = "diff-card-picker";
        picker.className = "diff-card-picker";
        picker.hidden = true;
        select = document.createElement("select");
        select.id = "diff-card-select";
        select.setAttribute("aria-label", "选择交付卡片");
        select.addEventListener("change", () => {
          ctx.activeDiffCardId = String(select.value || "").trim();
          ctx.diffPendingFilePath = "";
          clearDiff(false);
          if (ctx.diffLoad && !ctx.diffLoad.disabled) ctx.diffLoad.click();
        });
        picker.append(document.createTextNode("卡片"), select);
        const roleLabel = diffRole.parentElement;
        if (roleLabel && roleLabel.nextSibling) tools.insertBefore(picker, roleLabel.nextSibling);
        else tools.append(picker);
      }
      return { picker, select };
    }

    function syncDiffCardSelector(roleId, preferredCardId = "", explicitCards = null) {
      const safePreferred = String(preferredCardId || "").trim();
      const cards = Array.isArray(explicitCards) && explicitCards.length
        ? explicitCards.map((cid) => ({ cardId: String(cid || "").trim(), title: "" })).filter((c) => c.cardId)
        : getRoleDiffCards(roleId);
      const { picker, select } = ensureDiffCardSelect();
      if (cards.length > 1) {
        const chosen = (safePreferred && cards.some((c) => c.cardId === safePreferred))
          ? safePreferred
          : cards[0].cardId;
        if (select) {
          select.replaceChildren(...cards.map((c) => {
            const opt = node("option", c.title && c.title !== c.cardId ? `${c.cardId} · ${c.title}` : c.cardId);
            opt.value = c.cardId;
            return opt;
          }));
          select.value = chosen;
          select.disabled = false;
        }
        if (picker) picker.hidden = false;
        ctx.activeDiffCardId = chosen;
        return chosen;
      }
      if (picker) picker.hidden = true;
      if (select) {
        select.replaceChildren();
        select.disabled = true;
      }
      if (cards.length === 1) {
        const chosen = safePreferred || cards[0].cardId;
        ctx.activeDiffCardId = chosen;
        return chosen;
      }
      if (safePreferred) {
        ctx.activeDiffCardId = safePreferred;
        return safePreferred;
      }
      return "";
    }

    function updateDiff(snapshot, active) {
      const diffRole = ctx.diffRole;
      const task = snapshot.task?.id || "";
      const snapLead = getSnapshotLeadRole(snapshot);
      const attempts = new Map(active.map((item) => [item.id, item.assignment?.currentAttemptId || ""]));
      const participants = activeDisplayRoles([active]).filter(([role]) => role !== snapLead && attempts.has(role));
      const signature = participants.map(([role]) => role).join(",");
      const selected = diffRole.value;
      const reset = task !== ctx.shownTask || signature !== ctx.shownRoles || attempts.get(selected) !== ctx.shownAttempts.get(selected);
      ctx.shownAttempts = attempts;
      if (!reset) {
        syncDiffCardSelector(diffRole.value, ctx.activeDiffCardId);
        setDiffStatus();
        return;
      }
      ctx.shownTask = task;
      ctx.shownRoles = signature;
      diffRole.replaceChildren(...participants.map(([role, name]) => {
        const option = node("option", name);
        option.value = role;
        return option;
      }));
      if (participants.some(([role]) => role === selected)) diffRole.value = selected;
      diffRole.disabled = !task || !participants.length;
      clearDiff();
      syncDiffCardSelector(diffRole.value, "");
    }

    function openDiffForRole(roleId, cardId = "", targetFilePath = "") {
      const diffRole = ctx.diffRole;
      const diffLoad = ctx.diffLoad;
      const safeRole = typeof roleId === "string" ? roleId : "";
      const safeCard = typeof cardId === "string" ? cardId.trim() : "";
      const safeFile = typeof targetFilePath === "string" ? targetFilePath.trim() : "";
      trackUiEvent("ui", "diff_open", { role: safeRole, ...(safeCard ? { card: safeCard } : {}) });
      if (!canLoadTaskDiff()) {
        ctx.activeDiffCardId = "";
        ctx.diffPendingFilePath = "";
        clearDiff();
        syncDiffCardSelector("", "");
        if (ctx.activeDrawer !== "review") setDrawer("review");
        setDiffStatus("当前为本地草案，暂无已保存改动。");
        return;
      }
      if (ctx.activeDrawer !== "review") setDrawer("review");
      const hasRoleOpt = [...diffRole.options].some((opt) => opt.value === safeRole);
      if (!hasRoleOpt && !safeCard) {
        ctx.diffPendingFilePath = "";
        diffRole.selectedIndex = -1;
        clearDiff(true);
        syncDiffCardSelector("", "");
        setDiffStatus("该成员暂无已保存改动。");
        return;
      }
      if (hasRoleOpt) diffRole.value = safeRole;
      else diffRole.selectedIndex = -1;
      const resolvedCard = syncDiffCardSelector(safeRole, safeCard);
      ctx.activeDiffCardId = resolvedCard || safeCard;
      ctx.diffPendingFilePath = safeFile;
      clearDiff(false);
      if (!diffLoad.disabled) diffLoad.click();
    }

    async function handleDiffLoadClick(opts = {}) {
      const diffRole = ctx.diffRole;
      const diffLoad = ctx.diffLoad;
      const activeTask = findActiveTask();
      if (!canLoadTaskDiff(activeTask)) {
        clearDiff(true);
        setDiffStatus("当前为本地草案，暂无已保存改动。");
        return;
      }
      const sentTaskId = activeTask.id;
      const sentProjectId = taskOwnerProjectId(activeTask) || ctx.activeProjectId;
      const taskRef = resolveTaskRef(activeTask);
      const role = diffRole.value;
      let cardId = ctx.activeDiffCardId;
      if (!cardId && role) {
        cardId = syncDiffCardSelector(role, "");
      }
      if (!taskRef || (!role && !cardId)) return;
      clearDiff(false);
      const sequence = ctx.diffSequence;
      activeDiffRequestSeq = sequence;
      diffInFlightCount += 1;
      diffLoad.disabled = true;
      setDiffStatus(cardId ? `正在读取卡片 ${cardId} 改动…` : "正在读取改动…");
      let retryCardId = "";
      try {
        const readable = ctx.latestOpsCard?.capabilities?.readableDiff;
        const canReadSource = readable?.wired === true && readable.source !== "unwired_medium_il_readonly";
        const query = new URLSearchParams({ task_ref: taskRef });
        if (cardId) query.set("card", cardId);
        else query.set("role", role);
        if (canReadSource) query.set("mode", "readable");
        let response = await fetch("/api/diff?" + query, { cache: "no-store", signal: AbortSignal.timeout(8000) });
        if (sequence !== ctx.diffSequence || !isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) return;
        if (canReadSource && (response.status === 400 || response.status === 404)) {
          query.delete("mode");
          response = await fetch("/api/diff?" + query, { cache: "no-store", signal: AbortSignal.timeout(8000) });
          if (sequence !== ctx.diffSequence || !isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) return;
        }
        if (response.status === 404) { setDiffStatus("暂无已保存改动。"); return; }
        const value = await response.json();
        if (sequence !== ctx.diffSequence || !isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) return;
        if (response.status === 409 && value.code === "diff_card_selector_required") {
          const cardsList = Array.isArray(value.cards) ? value.cards.filter((c) => typeof c === "string" && c.trim()) : [];
          if (cardsList.length) {
            const picked = syncDiffCardSelector(role, "", cardsList);
            if (!opts._retried409 && picked) {
              retryCardId = picked;
              return;
            }
          }
          const cardNames = cardsList.slice(0, 4).join("、");
          setDiffStatus(cardNames
            ? `该成员交付了多张卡（${cardNames}），请直接点击对应卡片的「看改动」。`
            : "该成员交付了多张卡，请直接点击对应卡片的「看改动」。");
          return;
        }
        const matchTarget = cardId ? (value.cardId === cardId) : value.role === role;
        if (!response.ok || value.ok !== true || value.taskRef !== taskRef || !matchTarget || !Array.isArray(value.files)) {
          throw new Error("diff unavailable");
        }
        ctx.diffTruncated = Boolean(value.truncated);
        setDiffStatus(!value.files.length
          ? "暂无改动文件。"
          : ctx.diffTruncated
            ? "已加载安全预览（部分大文件或敏感结构已截断）"
            : "已加载改动预览");
        ctx.diffFiles = value.files.filter((file) => typeof file?.path === "string");
        renderDiff();
      } catch (_) {
        if (sequence === ctx.diffSequence && isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) {
          setDiffStatus("暂时无法读取改动。");
        }
      } finally {
        diffInFlightCount = Math.max(0, diffInFlightCount - 1);
        if (retryCardId && sequence === ctx.diffSequence && isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) {
          ctx.activeDiffCardId = retryCardId;
          void handleDiffLoadClick({ _retried409: true });
        } else if (sequence === activeDiffRequestSeq || diffInFlightCount === 0) {
          diffLoad.disabled = !canLoadTaskDiff() || (!diffRole.value && !ctx.activeDiffCardId);
          if (sequence !== ctx.diffSequence && diffInFlightCount === 0
              && String(ctx.diffStatus?.textContent || "").startsWith("正在读取")) {
            setDiffStatus("");
          }
        }
      }
    }

    function renderNoticeAudit(task) {
      const { snapshot } = getEffectiveSnapshot(task);
      const lines = new Set();
      for (const entry of ctx.desktopNotifyAuditLog.slice(0, 4)) lines.add(entry);
      const general = !isSnapshotStale() && ctx.notificationStates[snapshot?.stardust?.notification]?.[0];
      if (general) lines.add(general);
      if (snapshot?.task?.id && task?.kind === "live" && resolveTaskRef(task) === snapshot.task.id) {
        const diagnostics = new Map();
        for (const agent of Array.isArray(snapshot.agents) ? snapshot.agents : []) {
          const code = branchBlockReason(snapshot, agent);
          if (code) diagnostics.set(agent.id, code);
        }
        for (const record of snapshotBlockRecords(snapshot)) {
          const code = publicBlockReason(record);
          if (code && record?.agentId && !diagnostics.has(record.agentId)) {
            diagnostics.set(record.agentId, code);
          }
        }
        for (const [roleId, code] of diagnostics) {
          const role = ctx.roles.find(([id]) => id === roleId)?.[1]
            || (Object.hasOwn(ctx.optInRoles, roleId) ? ctx.optInRoles[roleId][0] : "执行端");
          lines.add(`${role} · ${blockReasonText(code)}`);
        }
        const pool = snapshot.task?.dispatchPool;
        if (pool?.mode === "dynamic_pool" && Array.isArray(pool.cards)) {
          for (const c of pool.cards) {
            if (classifyPoolGroup(c.status) === "red") {
              const msg = blockedReasonDisplay(c.reasonCode, c.reasonZh, c) || "子卡受阻";
              const vf = c.verifyFailure && typeof c.verifyFailure === "object" ? c.verifyFailure : null;
              const vfBrief = vf
                ? ` · ${vf.checkName || "verify"}${Number.isInteger(vf.exitCode) ? `(exit=${vf.exitCode})` : ""}${vf.mutatedWorktree ? " 工作树被写入" : ""}`
                : "";
              lines.add(`${c.cardId} · ${msg}${vfBrief}`);
            }
          }
        }
      }
      const content = [...lines].flatMap((line, index) => [
        ...(index ? [node("br", "")] : []), node("span", line, "chat-text"),
      ]);
      ctx.noticeAudit?.replaceChildren(...(content.length ? content : [node("span", "暂无提醒")]));
    }

    async function refreshTaskSnapshotAndGrants(ref, taskObj) {
      if (!ref) return null;
      if (taskObj && taskObj._readbackGrants) {
        taskObj._readbackGrants = {};
      }
      let freshSnap = null;
      try {
        const snapRes = await apiJson(`/api/snapshot?task_ref=${encodeURIComponent(ref)}`);
        if (snapRes.ok && snapRes.data?.task?.id === ref) {
          freshSnap = snapRes.data;
          if (ctx.historicalSnapshots.has(ref) || (taskObj && isTerminalTaskStatus(taskObj))) {
            ctx.historicalSnapshots.set(ref, freshSnap);
          }
          if (ctx.liveSnapshots.has(ref) || ctx.activeLiveTaskRefs.has(ref)) {
            ctx.liveSnapshots.set(ref, freshSnap);
          }
          if (window.SANYUAN_SAMPLE?.task?.id === ref) {
            window.SANYUAN_SAMPLE = freshSnap;
          }
        }
      } catch (_) {}
      if (taskObj) {
        await loadTaskConclusions(taskObj);
      }
      return freshSnap;
    }

    function renderModalArtifactForm(artifactType, targetTask, snapshot, { readbackOnly = false } = {}) {
      const approvalModalArtifactForm = ctx.approvalModalArtifactForm;
      const approvalModalConfirm = ctx.approvalModalConfirm;
      if (!approvalModalArtifactForm) return;
      approvalModalArtifactForm.replaceChildren();
      if (!artifactType || artifactType === "code") {
        approvalModalArtifactForm.hidden = true;
        return;
      }
      approvalModalArtifactForm.hidden = false;
      const defaultSummary = (() => {
        const cards = snapshot?.task?.dispatchPool?.cards || snapshot?.task?.cards || [];
        const summaries = cards
          .map((c) => String(c?.delivery?.deliverySummary || "").trim())
          .filter(Boolean);
        if (summaries.length) return summaries.join("\n");
        const concEvs = (targetTask?.events || []).filter((e) => e?.kind === "conclusion" && e.summaryText);
        return concEvs.map((e) => e.summaryText).join("\n");
      })();
      if (artifactType === "research" || artifactType === "consult") {
        const fConc = node("label", "", "approval-modal-artifact-field");
        fConc.append(node("span", artifactType === "research" ? "调研结论（必填）" : "咨询结论（必填）"));
        const taConc = document.createElement("textarea");
        taConc.id = "artifact-accept-conclusion";
        taConc.rows = 3;
        taConc.value = defaultSummary;
        taConc.placeholder = "填写经过核对的结论摘要…";
        fConc.append(taConc);
        approvalModalArtifactForm.append(fConc);
        if (artifactType === "research") {
          const fCit = node("label", "", "approval-modal-artifact-field");
          fCit.append(node("span", "引用来源（每行一条 URL 或证据锚点，至少 1 条）"));
          const taCit = document.createElement("textarea");
          taCit.id = "artifact-accept-citations";
          taCit.rows = 2;
          taCit.placeholder = "https://example.com/report\n或内部文档/数据出处";
          fCit.append(taCit);
          approvalModalArtifactForm.append(fCit);
        }
      } else if (artifactType === "file") {
        const fDel = node("label", "", "approval-modal-artifact-field");
        fDel.append(node("span", "交付文件路径（相对工作区，每行一个）"));
        const taDel = document.createElement("textarea");
        taDel.id = "artifact-accept-deliverables";
        taDel.rows = 3;
        const specDelivs = Array.isArray(targetTask?.artifactSpec?.deliverables) ? targetTask.artifactSpec.deliverables : [];
        taDel.value = specDelivs
          .map((d) => (typeof d === "string" ? d : String(d?.path || "")).trim())
          .filter(Boolean)
          .join("\n");
        taDel.placeholder = "out/report.md";
        fDel.append(taDel);
        approvalModalArtifactForm.append(fDel);
      } else if (artifactType === "controlled_op") {
        const allCards = Array.isArray(snapshot?.task?.dispatchPool?.cards)
          ? snapshot.task.dispatchPool.cards
          : (Array.isArray(snapshot?.task?.cards) ? snapshot.task.cards : []);
        const executedCards = allCards.filter((c) => Number(c?.attempt || 0) >= 1 || (Array.isArray(c?.runs) && c.runs.length > 0));
        const cardList = executedCards.length ? executedCards : allCards;
        const grants = mergeReadbackGrantsByRev(
          cardList,
          snapshot?.task?.artifactAcceptance?.readbackGrants,
          snapshot?.task?.readbackGrants,
          targetTask?.artifactAcceptance?.readbackGrants,
          targetTask?._readbackGrants,
        );
        if (cardList.length) {
          const fCard = node("label", "", "approval-modal-artifact-field");
          fCard.append(node("span", "核验目标卡片（逐卡绑定尝试与派发编号）"));
          const cardSel = document.createElement("select");
          cardSel.id = "artifact-accept-card-id";
          let firstUnconfirmedVal = "";
          for (const c of cardList) {
            const cid = String(c?.cardId || "").trim();
            if (!cid) continue;
            const att = Number(c?.attempt || 0);
            const latestRun = Array.isArray(c?.runs) && c.runs.length ? c.runs[c.runs.length - 1] : null;
            const dispId = String(c?.latestDispatchId || latestRun?.dispatchId || "").trim();
            const grantKey = `${cid}:${att}`;
            const g = grants[grantKey];
            const rbRev = Number(g?.readbackRev || 0);
            const isConfirmedOk = Boolean(g && g.readbackVerified === true && g.readbackState === "confirmed" && !g.used);
            const grantBadge = isConfirmedOk
              ? " · ✓ 已确认生效"
              : (g && g.readbackVerified === true && g.readbackState === "confirmed_not_applied" && !g.used)
                ? " · ✓ 已登记未生效"
                : (g && g.readbackState === "confirmed_not_applied" && g.readbackVerified !== true)
                  ? " · 已记未生效（未核验）"
                  : (g && g.readbackState === "unknown")
                    ? " · 已记未知"
                    : "";
            if (!isConfirmedOk && !firstUnconfirmedVal) firstUnconfirmedVal = cid;
            const opt = document.createElement("option");
            opt.value = cid;
            opt.dataset.attempt = String(att);
            opt.dataset.dispatchId = dispId;
            opt.dataset.readbackRev = String(rbRev);
            opt.textContent = `${cid} · 第 ${att} 次${dispId ? ` (${dispId})` : ""}${grantBadge}`;
            cardSel.append(opt);
          }
          if (firstUnconfirmedVal) cardSel.value = firstUnconfirmedVal;
          fCard.append(cardSel);
          approvalModalArtifactForm.append(fCard);
        }
        const chkLabel = node("label", "", "approval-modal-artifact-check");
        const chk = document.createElement("input");
        chk.type = "checkbox";
        chk.id = "artifact-accept-readback-verified";
        chkLabel.append(chk, document.createTextNode("已完成外部状态回读核验"));
        const fState = node("label", "", "approval-modal-artifact-field");
        fState.append(node("span", "回读结果"));
        const sel = document.createElement("select");
        sel.id = "artifact-accept-readback-state";
        const opts = readbackOnly
          ? [
              ["confirmed_not_applied", "已确认未生效（登记回读以解锁单次人工重试）"],
              ["unknown", "结果未知（仅记录回读，不解锁重试）"],
            ]
          : [
              ["confirmed", "已确认生效（完成验收）"],
              ["confirmed_not_applied", "已确认未生效（登记回读以解锁单次人工重试）"],
              ["unknown", "结果未知（仅记录回读，不解锁重试）"],
            ];
        for (const [val, txt] of opts) {
          const opt = document.createElement("option");
          opt.value = val;
          opt.textContent = txt;
          sel.append(opt);
        }
        const syncBtnText = () => {
          if (!approvalModalConfirm) return;
          if (sel.value === "confirmed" && !readbackOnly) approvalModalConfirm.textContent = "确认验收产物";
          else if (sel.value === "confirmed_not_applied") approvalModalConfirm.textContent = "登记未生效回读";
          else approvalModalConfirm.textContent = "登记未知回读";
        };
        sel.addEventListener("change", syncBtnText);
        fState.append(sel);
        const fSum = node("label", "", "approval-modal-artifact-field");
        fSum.append(node("span", "回读核验说明"));
        const inp = document.createElement("input");
        inp.type = "text";
        inp.id = "artifact-accept-readback-summary";
        inp.value = defaultSummary.slice(0, 200);
        inp.placeholder = "例如：查询目标接口返回 200 且版本号已更新";
        fSum.append(inp);
        approvalModalArtifactForm.append(chkLabel, fState, fSum);
      }
    }

    function renderModalPlanRows(planMap, modes = undefined) {
      const approvalModalPlan = ctx.approvalModalPlan;
      const entries = Object.entries(planMap || {}).filter(([, text]) => text);
      approvalModalPlan.replaceChildren();
      if (!entries.length) { approvalModalPlan.hidden = true; return; }
      approvalModalPlan.hidden = false;
      for (const [roleId, taskText] of entries) {
        const roleName = humanRoleName(roleId);
        const [originLabel, originIcon, originType] = hostOrigin(roleId, modes ? (modes[roleId] || null) : undefined);
        const row = node("div", "", "chat-routing-row");
        const chip = node("span", "", `kanban-chip is-${originType}`);
        chip.append(svgIcon(originIcon), document.createTextNode(`${roleName} · ${originLabel}`));
        row.append(chip, node("span", taskText, "chat-routing-task"));
        approvalModalPlan.append(row);
      }
    }

    return {
      renderRedactedText,
      setDiffStatus,
      diffSide,
      parseDiffLines,
      renderUnifiedDiff,
      renderDiff,
      renderDiffFileIndex,
      resetDiffFileIndex,
      jumpToDiffFile,
      updateDiff,
      openDiffForRole,
      syncDiffCardSelector,
      handleDiffLoadClick,
      renderNoticeAudit,
      mergeReadbackGrantsByRev,
      refreshTaskSnapshotAndGrants,
      renderModalArtifactForm,
      renderModalPlanRows,
    };
  }

  const api = Object.freeze({
    createWorkbenchDiff,
    parseDiffLines,
    mergeReadbackGrantsByRev,
  });

  if (root && typeof root === "object") {
    root.TEAMUP_WORKBENCH_DIFF = api;
  }
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this));
