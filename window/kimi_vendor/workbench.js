(() => {
  "use strict";

  const workbenchCatalog = (typeof globalThis !== "undefined"
    && globalThis.TeamUpWorkbenchCatalog
    && typeof globalThis.TeamUpWorkbenchCatalog === "object")
    ? globalThis.TeamUpWorkbenchCatalog
    : {};
  const roles = Array.isArray(workbenchCatalog.roles) ? workbenchCatalog.roles : [];
  const optInRoles = (workbenchCatalog.optInRoles && typeof workbenchCatalog.optInRoles === "object")
    ? workbenchCatalog.optInRoles
    : {};
  const PULL_WORKER_ROLES = new Set(
    Array.isArray(workbenchCatalog.pullWorkerRoles)
      ? workbenchCatalog.pullWorkerRoles
      : ["kimiwork", "geminiweb"],
  );
  const isPullWorkerRole = typeof workbenchCatalog.isPullWorkerRole === "function"
    ? workbenchCatalog.isPullWorkerRole
    : (r) => PULL_WORKER_ROLES.has(String(r || "").trim().toLowerCase());
  const modeRoles = Array.isArray(workbenchCatalog.modeRoles) ? workbenchCatalog.modeRoles : [];
  let hostsCatalog = null;
  let hostsCatalogById = new Map();
  let hostsCatalogRevision = 0;
  let reloadingHostsCatalog = false;
  let hostsCatalogInFlight = null;
  let hostModes = null;
  let hostModesLoaded = false;
  let hostModesLoading = false;
  let hostModesInFlight = 0;
  let hostModeRevision = 0;
  let changingHostMode = "";

  function dynamicModeRoles() {
    const out = [];
    const seen = new Set();
    const pushRole = (r) => {
      const id = String(r || "").trim().toLowerCase();
      if (!id || isPullWorkerRole(id) || seen.has(id)) return;
      seen.add(id);
      out.push(id);
    };
    if (Array.isArray(hostsCatalog?.roles)) {
      for (const r of hostsCatalog.roles) pushRole(r);
      return out;
    }
    for (const r of modeRoles) pushRole(r);
    if (hostModes && typeof hostModes === "object") {
      for (const r of Object.keys(hostModes)) pushRole(r);
    }
    return out;
  }

  function dynamicLeadRoles() {
    if (Array.isArray(hostsCatalog?.leadRoles)) {
      return [...new Set(hostsCatalog.leadRoles.map((r) => String(r || "").trim().toLowerCase()).filter(Boolean))];
    }
    return ["codex", "antigravity"];
  }

  function syncLeadSelectors() {
    const leads = dynamicLeadRoles();
    for (const sel of [leadSelect, opsLeadTargetSelect]) {
      if (!sel || typeof document.createElement !== "function") continue;
      const prev = String(sel.value || "").trim().toLowerCase();
      const existing = Array.from(sel.options || []).map((o) => [
        String(o.value || "").trim().toLowerCase(),
        String(o.textContent || ""),
      ]);
      const expected = leads.map((roleId) => [roleId, humanRoleName(roleId)]);
      const same = existing.length === expected.length
        && existing.every(([v, t], i) => v === expected[i][0] && t === expected[i][1]);
      if (!same) {
        const frag = [];
        for (const [roleId, label] of expected) {
          const opt = document.createElement("option");
          opt.value = roleId;
          opt.textContent = label;
          frag.push(opt);
        }
        sel.replaceChildren(...frag);
      }
      if (prev && leads.includes(prev)) {
        sel.value = prev;
      } else if (sel === leadSelect && currentLeadRole && leads.includes(currentLeadRole)) {
        sel.value = currentLeadRole;
      } else if (leads.length) {
        sel.value = leads[0];
        if (sel === leadSelect) {
          currentLeadRole = leads[0];
        }
      } else {
        sel.value = "";
        if (sel === leadSelect) {
          currentLeadRole = "";
          confirmedControlRole = "";
        }
      }
    }
  }

  async function loadHostsCatalog({ reload = false } = {}) {
    if (!reload && reloadingHostsCatalog) {
      // Do not let concurrent SSE workbench_sync clobber an in-flight explicit reload
      return hostsCatalogInFlight || null;
    }
    if (reload && reloadingHostsCatalog) return null;
    if (reload) reloadingHostsCatalog = true;
    const revision = ++hostsCatalogRevision;
    let request = null;
    request = (async () => {
      try {
        const result = reload
          ? await apiJson("/api/hosts/reload", { method: "POST", body: {} })
          : await apiJson("/api/hosts");
        if (revision !== hostsCatalogRevision) {
          if (hostsCatalogInFlight && hostsCatalogInFlight !== request) {
            return hostsCatalogInFlight;
          }
          return null;
        }
        if (!result.ok || !Array.isArray(result.data?.hosts)) return null;
        hostsCatalog = result.data;
        const nextMap = new Map();
        for (const h of result.data.hosts) {
          if (!h || typeof h !== "object") continue;
          const id = String(h.id || "").trim().toLowerCase();
          if (id) nextMap.set(id, h);
        }
        hostsCatalogById = nextMap;
        if (hostModes && typeof hostModes === "object" && Array.isArray(result.data.roles)) {
          const allowedSet = new Set(result.data.roles.map((r) => String(r || "").trim().toLowerCase()));
          const pruned = {};
          for (const [k, v] of Object.entries(hostModes)) {
            if (allowedSet.has(k)) pruned[k] = v;
          }
          hostModes = pruned;
        }
        syncLeadSelectors();
        renderHostModeSettings();
        updateComposerModelUi();
        updateSessions();
        if (latestOpsCard) renderOpsCard(latestOpsCard);
        if (isQuotaPanelVisible()) renderQuotaDashboard();
        if (activeView === "task") renderActiveWorkspace();
        syncV5HubStatus();
        maybeAutoOpenV5Onboarding();
        return result.data;
      } finally {
        if (reload) reloadingHostsCatalog = false;
        if (hostsCatalogInFlight === request) hostsCatalogInFlight = null;
      }
    })();
    hostsCatalogInFlight = request;
    return request;
  }
  const tierLabels = workbenchCatalog.tierLabels || {};
  const bindingStates = workbenchCatalog.bindingStates || {};
  const sleepStates = workbenchCatalog.sleepStates || {};
  const notificationStates = workbenchCatalog.notificationStates || {};
  const activityLabels = workbenchCatalog.activityLabels || {};
  const reviewVerdictLabels = workbenchCatalog.reviewVerdictLabels || {};
  const opsOverallLabels = workbenchCatalog.opsOverallLabels || {};
  const opsHostLabels = workbenchCatalog.opsHostLabels || {};
  const sseEventKinds = Array.isArray(workbenchCatalog.sseEventKinds) ? workbenchCatalog.sseEventKinds : [];

  const shell = document.getElementById("teamup-workbench");
  const splitPane = document.getElementById("todos-split");
  if (!shell || !splitPane) return;

  shell.hidden = false;
  const earlyBootLoader = document.getElementById("v5-boot-loader");
  const earlyBootGuard = { released: false, timer: null, onError: null };
  if (earlyBootLoader) {
    if (earlyBootLoader.dataset) earlyBootLoader.dataset.bootStage = "scripts";
    else if (typeof earlyBootLoader.setAttribute === "function") earlyBootLoader.setAttribute("data-boot-stage", "scripts");
  }
  const releaseEarlyBootLoader = () => {
    if (earlyBootGuard.released) return;
    earlyBootGuard.released = true;
    if (earlyBootGuard.timer !== null) {
      try { window.clearTimeout(earlyBootGuard.timer); } catch (_) {}
      earlyBootGuard.timer = null;
    }
    if (earlyBootGuard.onError && typeof window.removeEventListener === "function") {
      try { window.removeEventListener("error", earlyBootGuard.onError); } catch (_) {}
      earlyBootGuard.onError = null;
    }
    if (!earlyBootLoader) return;
    earlyBootLoader.hidden = true;
    if (earlyBootLoader.dataset) earlyBootLoader.dataset.bootReady = "true";
    if (typeof earlyBootLoader.setAttribute === "function") {
      earlyBootLoader.setAttribute("data-boot-ready", "true");
      earlyBootLoader.setAttribute("aria-hidden", "true");
    }
  };
  if (typeof window.setTimeout === "function") {
    earlyBootGuard.timer = window.setTimeout(releaseEarlyBootLoader, 6000);
  }
  if (typeof window.addEventListener === "function") {
    earlyBootGuard.onError = () => {
      if (!earlyBootGuard.released) releaseEarlyBootLoader();
    };
    try {
      window.addEventListener("error", earlyBootGuard.onError, { once: true });
    } catch (_) {
      window.addEventListener("error", earlyBootGuard.onError);
    }
  }
  document.body.classList.add("workbench-v3");

  const storedTheme = (() => {
    try { return window.localStorage.getItem("teamup_v4_theme"); } catch { return null; }
  })();
  let currentTheme = storedTheme === "dark" ? "dark" : "light";
  document.body.dataset.theme = currentTheme;

  const U1_MOBILE_BREAKPOINT = 820;
  const U1_DEFAULT_SIDEBAR_W = 250;
  const U1_DEFAULT_CHAT_PCT = 42;

  const storedPct = (() => {
    try {
      const n = Number(window.localStorage.getItem("teamup_todos_chat_pct"));
      return Number.isFinite(n) && n >= 26 && n <= 62 ? n : U1_DEFAULT_CHAT_PCT;
    } catch { return U1_DEFAULT_CHAT_PCT; }
  })();
  let chatPct = storedPct;
  splitPane.style.setProperty("--chat-pct", chatPct + "%");

  const storedSidebarW = (() => {
    try {
      const n = Number(window.localStorage.getItem("teamup_sidebar_width"));
      return Number.isFinite(n) && n >= 180 && n <= 440 ? n : U1_DEFAULT_SIDEBAR_W;
    } catch { return U1_DEFAULT_SIDEBAR_W; }
  })();
  let sidebarWidth = storedSidebarW;
  let effectiveSidebarW = storedSidebarW;
  let effectiveChatPct = chatPct;
  shell.style.setProperty("--sidebar-w", sidebarWidth + "px");
  let sidebarSearchQuery = "";
  let mobileBoardOpen = false;
  const taskDraftInputs = new Map();
  const taskScrollTops = new Map();
  let pendingScrollRestoreTaskId = "";
  let scrollRestoreSeq = 0;
  let suppressScrollCapture = false;

  const storedTier = (() => {
    try { return window.localStorage.getItem("teamup_v4_tier"); } catch { return null; }
  })();
  let approvalTier = normalizePolicyKey(storedTier) || "turbo";
  let approvalTierTouched = Boolean(normalizePolicyKey(storedTier));
  let confirmedPolicy = "";
  let policyRequestSeq = 0;
  let pendingPolicy = (() => {
    try {
      const saved = window.sessionStorage.getItem("teamup_v4_pending_policy");
      const parsed = saved ? JSON.parse(saved) : null;
      const norm = normalizePolicyKey(parsed?.policy);
      const expiresAt = Number(parsed?.expiresAt);
      if (Number.isFinite(expiresAt) && Date.now() >= expiresAt) {
        window.sessionStorage.removeItem("teamup_v4_pending_policy");
        return null;
      }
      return norm
        ? {
            policy: norm,
            label: String(parsed?.label || tierLabels[norm] || norm),
            expiresAt: Number.isFinite(expiresAt) ? expiresAt : Date.now() + 600000,
          }
        : null;
    } catch { return null; }
  })();

  function setPendingPolicy(next) {
    pendingPolicy = next
      ? {
          policy: next.policy,
          label: next.label,
          expiresAt: Number.isFinite(Number(next.expiresAt)) ? Number(next.expiresAt) : Date.now() + 600000,
        }
      : null;
    try {
      if (pendingPolicy) window.sessionStorage.setItem("teamup_v4_pending_policy", JSON.stringify(pendingPolicy));
      else window.sessionStorage.removeItem("teamup_v4_pending_policy");
    } catch {}
  }

  const form = document.getElementById("teamup-draft");
  const action = document.getElementById("composer-send") || form.querySelector("button[type=submit]");
  const newCopy = document.getElementById("draft-new-copy");
  const status = document.getElementById("draft-status");
  const preview = document.getElementById("draft-preview");
  const message = document.getElementById("draft-message");
  const history = document.getElementById("draft-history");
  const stream = document.getElementById("workbench-stream");
  const filterBar = document.getElementById("workbench-filter-bar");
  const taskView = document.getElementById("teamup-task-view");
  const chatTaskTitle = document.getElementById("chat-task-title");
  const chatRenameBtn = document.getElementById("chat-rename-btn");
  const chatBriefBtn = document.getElementById("chat-brief-btn");
  const chatBriefPanel = document.getElementById("chat-brief-panel");
  const chatDecisionStrip = document.getElementById("chat-decision-strip");
  const chatReacceptBtn = document.getElementById("chat-reaccept-btn");
  const briefOpenByTask = new Map();
  const decisionPreviewByKey = new Map();
  const confirmingDecisionKeys = new Set();
  const sysFoldOpenByKey = new Map();
  const chatCancelBtn = document.getElementById("chat-cancel-btn");
  const chatArchivedBadge = document.getElementById("chat-archived-badge");
  const taskRenameDialog = document.getElementById("task-rename-dialog");
  const taskRenameLabel = document.getElementById("task-rename-label");
  const taskRenameForm = document.getElementById("task-rename-form");
  const taskRenameInput = document.getElementById("task-rename-input");
  const taskRenameStatus = document.getElementById("task-rename-status");
  const taskRenameSave = document.getElementById("task-rename-save");
  const taskRenameCancel = document.getElementById("task-rename-cancel");
  const chatProjectTag = document.getElementById("chat-project-tag");
  const chatCompareBtn = document.getElementById("chat-compare-btn");
  const chatBakeoffBtn = document.getElementById("chat-bakeoff-btn");
  const chatDiffBtn = document.getElementById("chat-diff-btn");
  const composerModeSelect = document.getElementById("composer-mode");
  const composerArtifactTypeSelect = document.getElementById("composer-artifact-type");
  const leadSelect = document.getElementById("lead-select");
  const composerModelWrap = document.getElementById("composer-model-wrap");
  const composerModelBtn = document.getElementById("composer-model-btn");
  const composerModelBtnLabel = document.getElementById("composer-model-btn-label");
  const composerModelQuotaTag = document.getElementById("composer-model-quota-tag");
  const composerModelPopover = document.getElementById("composer-model-popover");
  const composerModelRolesEl = document.getElementById("composer-model-roles");
  const composerModelFlyoutEl = document.getElementById("composer-model-flyout");
  const composerModelQuotaLink = document.getElementById("composer-model-quota-link");
  let activeModelHoverRole = "";
  let applyingDefaultModel = false;
  let hoverRoleSwitchTimer = null;
  const sseStatusPill = document.getElementById("sse-status-pill");
  const pauseBanner = document.getElementById("v4-pause-banner");
  const connBanner = document.getElementById("v4-conn-banner");
  const toastEl = document.getElementById("v4-toast");
  const taskEmptyHalo = document.getElementById("task-empty-halo");
  const sidebarSplitter = document.getElementById("sidebar-splitter");
  const splitter = document.getElementById("todos-splitter");
  const mobileSidebarBackdrop = document.getElementById("mobile-sidebar-backdrop");
  const mobilePaneToggle = document.getElementById("mobile-pane-toggle");
  const mobileBackChatBtn = document.getElementById("mobile-back-chat-btn");
  const sidebarSearchInput = document.getElementById("sidebar-search-input");
  const sidebarSearchClear = document.getElementById("sidebar-search-clear");
  const boardThemeBtn = document.getElementById("board-theme-btn");
  const boardThemeIcon = document.getElementById("board-theme-icon");
  const boardThemeLabel = document.getElementById("board-theme-label");
  const boardUnfoldChat = document.getElementById("board-unfold-chat");
  const boardFullscreenBtn = document.getElementById("board-fullscreen-btn");
  const boardViewButtons = [...document.querySelectorAll("#board-view-switch .board-view-pill")];
  const todosColumns = document.getElementById("todos-columns");
  const todosGantt = document.getElementById("todos-gantt");
  const todosResultView = document.getElementById("todos-result-view");
  const todosDiffView = document.getElementById("todos-diff-view");
  const boardSubtools = document.getElementById("board-subtools");
  const boardProgressSummary = document.getElementById("board-progress-summary");
  const chatStatusDot = document.getElementById("chat-status-dot");
  const chatStatusText = document.getElementById("chat-status-text");
  const chatRosterBtn = document.getElementById("chat-roster-btn");
  const chatRosterAvatars = document.getElementById("chat-roster-avatars");
  const composerMentionBtn = document.getElementById("composer-mention-btn");
  const stageStepper = document.getElementById("stage-stepper");
  const stageCacheMeter = document.getElementById("stage-cache-meter");
  const stageCacheRing = document.getElementById("stage-cache-ring");
  const stageCacheRate = document.getElementById("stage-cache-rate");
  const stageCacheCover = document.getElementById("stage-cache-cover");
  const ganttTooltip = document.getElementById("gantt-tooltip");
  const originButtons = [...document.querySelectorAll(".origin-filter .filter-pill")];

  const projectTree = document.getElementById("project-tree");
  const sidebarPendingWrap = document.getElementById("sidebar-pending-wrap");
  const navPendingDraftsBtn = document.getElementById("nav-pending-drafts-btn");
  const sidebarDraftsPill = document.getElementById("sidebar-drafts-pill");
  const navArchivedBtn = document.getElementById("nav-archived-btn");
  const sidebarArchiveCount = document.getElementById("sidebar-archive-count");
  const archiveDrawer = document.getElementById("workbench-archive-drawer");
  const archiveDrawerClose = document.getElementById("archive-drawer-close");
  const archiveDrawerBody = document.getElementById("archive-drawer-body");
  const newProjectBtn = document.getElementById("new-project-btn");
  const newTaskBtn = document.getElementById("new-task-btn");
  const navQuotaBtn = document.getElementById("nav-quota-btn");
  const sidebarQuotaPill = document.getElementById("sidebar-quota-pill");
  const navOpsBtn = document.getElementById("nav-ops-btn");
  const sidebarOpsPill = document.getElementById("sidebar-ops-pill");
  const navAnalyticsBtn = document.getElementById("nav-analytics-btn");
  const navApprovalsBtn = document.getElementById("nav-approvals-btn");
  const quotaView = document.getElementById("quota-view");
  const quotaSidebarExpand = document.getElementById("quota-sidebar-expand");
  const quotaSyncNote = document.getElementById("quota-sync-note");
  const quotaRefreshBtn = document.getElementById("quota-refresh-btn");
  const quotaRefreshIcon = document.getElementById("quota-refresh-icon");
  const quotaBackBtn = document.getElementById("quota-back-btn");
  const quotaBindingsCard = document.getElementById("quota-bindings-card");
  const quotaBindingsList = document.getElementById("quota-bindings-list");
  const quotaSummaryGrid = document.getElementById("quota-summary-grid");
  const quotaCardsGrid = document.getElementById("quota-cards-grid");
  const draftModeHelp = document.getElementById("draft-mode-help");
  const sidebarCollapseBtn = document.getElementById("sidebar-collapse-btn");
  const sidebarExpandBtn = document.getElementById("sidebar-expand-btn");

  const approvalTierSelect = document.getElementById("approval-tier");
  const policyPendingBadge = document.getElementById("policy-pending-badge");
  const approvalAlertBtn = document.getElementById("approval-alert-btn");
  const approvalAlertLabel = document.getElementById("approval-alert-label");
  const approvalModal = document.getElementById("approval-modal");
  const approvalModalTitle = document.getElementById("approval-modal-title");
  const approvalModalBadge = document.getElementById("approval-modal-badge");
  const approvalModalSummary = document.getElementById("approval-modal-summary");
  const approvalModalPlan = document.getElementById("approval-modal-plan");
  const approvalModalArtifactForm = document.getElementById("approval-modal-artifact-form");
  const approvalModalBoundary = document.getElementById("approval-modal-boundary");
  const approvalModalFeedback = document.getElementById("approval-modal-feedback");
  const approvalModalClose = document.getElementById("approval-modal-close");
  const approvalModalDiff = document.getElementById("approval-modal-diff");
  const approvalModalLater = document.getElementById("approval-modal-later");
  const approvalModalConfirm = document.getElementById("approval-modal-confirm");

  const projectModal = document.getElementById("project-modal");
  const projectCreateForm = document.getElementById("project-create-form");
  const projectNameInput = document.getElementById("project-name-input");
  const projectWorkspaceInput = document.getElementById("project-workspace-input");
  const projectBranchInput = document.getElementById("project-branch-input");
  const projectModalFeedback = document.getElementById("project-modal-feedback");
  const projectModalClose = document.getElementById("project-modal-close");
  const projectModalCancel = document.getElementById("project-modal-cancel");
  const projectModalSubmit = document.getElementById("project-modal-submit");

  const railSessions = document.getElementById("rail-sessions");
  const railSessionsBadge = document.getElementById("rail-sessions-badge");
  const railReview = document.getElementById("rail-review");
  const railTheme = document.getElementById("rail-theme");
  const railThemeIcon = document.getElementById("rail-theme-icon");

  const sessionsDrawer = document.getElementById("workbench-sessions-drawer");
  const sessionsHostModes = document.getElementById("sessions-host-modes");
  const opsHostModes = document.getElementById("ops-host-modes");
  const sessionsDrawerClose = document.getElementById("sessions-drawer-close");
  const review = document.getElementById("workbench-review");
  const reviewClose = document.getElementById("workbench-review-close");
  const opsDrawer = document.getElementById("workbench-ops-drawer");
  const opsDrawerClose = document.getElementById("ops-drawer-close");
  const opsRefreshBtn = document.getElementById("ops-refresh-btn");
  const opsStatusMsg = document.getElementById("ops-status-msg");
  const opsStatusCard = document.getElementById("ops-status-card");
  const opsLanAccessBox = document.getElementById("ops-lan-access-box");
  const opsLanToggleBtn = document.getElementById("ops-lan-toggle-btn");
  const opsLanReloadBtn = document.getElementById("ops-lan-reload-btn");
  const opsLanAddressWrap = document.getElementById("ops-lan-address-wrap");
  const opsLanAddressSelect = document.getElementById("ops-lan-address-select");
  const opsLanQrBox = document.getElementById("ops-lan-qr-box");
  const opsLanUrlText = document.getElementById("ops-lan-url-text");
  const opsLanCopyBtn = document.getElementById("ops-lan-copy-btn");
  const opsLanPin = document.getElementById("ops-lan-pin");
  const opsLanGenPinBtn = document.getElementById("ops-lan-gen-pin-btn");
  const opsLanSessionCount = document.getElementById("ops-lan-session-count");
  const opsLanRevokeBtn = document.getElementById("ops-lan-revoke-btn");
  const opsLanStatusMsg = document.getElementById("ops-lan-status-msg");
  const analyticsDrawer = document.getElementById("workbench-analytics-drawer");
  const analyticsDrawerClose = document.getElementById("analytics-drawer-close");
  const analyticsRefreshBtn = document.getElementById("analytics-refresh-btn");
  const analyticsBaselineResetBtn = document.getElementById("analytics-baseline-reset-btn");
  const analyticsBaselineClearBtn = document.getElementById("analytics-baseline-clear-btn");
  const analyticsCopyBtn = document.getElementById("analytics-copy-btn");
  const analyticsWindowSelect = document.getElementById("analytics-window-select");
  const analyticsStatusMsg = document.getElementById("analytics-status-msg");
  const analyticsContent = document.getElementById("analytics-content");
  const approvalsDrawer = document.getElementById("workbench-approvals-drawer");
  const approvalsDrawerClose = document.getElementById("approvals-drawer-close");
  const approvalsRefreshBtn = document.getElementById("approvals-refresh-btn");
  const approvalsFilterSelect = document.getElementById("approvals-filter-select");
  const approvalsStatusMsg = document.getElementById("approvals-status-msg");
  const approvalsHistoryList = document.getElementById("approvals-history-list");
  const opsLeadTargetSelect = document.getElementById("ops-lead-target-select");
  const opsLeadSwitchBtn = document.getElementById("ops-lead-switch-btn");
  const opsRebindRoleSelect = document.getElementById("ops-rebind-role-select");
  const opsRebindTargetInput = document.getElementById("ops-rebind-target-input");
  const opsRebindRequestBtn = document.getElementById("ops-rebind-request-btn");
  const opsAdminFeedback = document.getElementById("ops-admin-feedback");
  const blueprintDrawer = document.getElementById("workbench-blueprint-drawer");
  const blueprintDrawerTitle = document.getElementById("blueprint-drawer-title");
  const blueprintDrawerClose = document.getElementById("blueprint-drawer-close");
  const blueprintDrawerBody = document.getElementById("blueprint-drawer-body");
  const blueprintDrawerFoot = document.getElementById("blueprint-drawer-foot");
  const draftsDrawer = document.getElementById("workbench-drafts-drawer");
  const draftsDrawerClose = document.getElementById("drafts-drawer-close");
  const draftsRefreshBtn = document.getElementById("drafts-refresh-btn");
  const draftsDrawerBody = document.getElementById("drafts-drawer-body");
  const draftsDrawerFoot = document.getElementById("drafts-drawer-foot");
  const noticeAudit = document.getElementById("workbench-notice-audit");
  const notifyToggleBtn = document.getElementById("notify-toggle-btn");
  const reviewRunnerPanel = document.getElementById("review-runner-panel");
  const diffRole = document.getElementById("diff-role");
  const diffLoad = document.getElementById("diff-load");
  const diffStatus = document.getElementById("diff-status");
  const diffResults = document.getElementById("diff-results");
  const split = document.getElementById("diff-split");
  const unified = document.getElementById("diff-unified");
  const reviewModeSelect = document.getElementById("review-mode-select");
  const reviewRunBtn = document.getElementById("review-run-btn");
  const reviewStatus = document.getElementById("review-status");
  const reviewBlockerBanner = document.getElementById("review-blocker-banner");
  const reviewResults = document.getElementById("review-results");
  const notification = document.getElementById("teamup-notification");
  const sessionList = document.getElementById("teamup-sessions");

  const colBacklog = document.getElementById("kanban-col-backlog");
  const colExecuting = document.getElementById("kanban-col-executing");
  const colReview = document.getElementById("kanban-col-review");
  const colReviewDot = document.getElementById("kanban-dot-review");
  const colReviewTitle = document.getElementById("kanban-title-review");
  const countBacklog = document.getElementById("kanban-count-backlog");
  const countExecuting = document.getElementById("kanban-count-executing");
  const countReview = document.getElementById("kanban-count-review");

  const sessions = new Map();
  const requests = new Map();
  const outstanding = new Set(["", "submitting", "pending", "queued"]);
  const maxTrackedDrafts = 16;
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

  const projects = [
    { id: "proj-default", name: "当前工作区", workspacePath: "", repoBranch: "", createdAt: "", collapsed: true, folderDeleted: false, archived: false, showAllTasks: false, tasks: [] },
  ];
  let activeProjectId = "proj-default";
  let activeTaskId = "live-task";
  let activeView = "task";
  let projectCounter = 1;
  let taskCounter = 1;

  let strictPendingDraft = null;
  let strictPendingTask = null;
  let modalMode = "high-il-pending";
  let modalStartRequestId = "";
  let modalFinalTaskRef = "";
  let modalArtifactType = "code";
  let modalArtifactProjectId = "";
  let modalReadbackOnly = false;
  let modalOpenedAt = 0;
  let modalGeneration = 0;
  let lastAutoModalFingerprint = "";
  let modalAutoDismissKey = "";
  const DISMISSED_MODALS_STORAGE_KEY = "teamup_v4_dismissed_modals";
  const MAX_DISMISSED_MODAL_KEYS = 64;
  function readDismissedAutoModalKeysFromStorage() {
    const out = new Set();
    try {
      const raw = window.localStorage?.getItem?.(DISMISSED_MODALS_STORAGE_KEY);
      if (raw) {
        const arr = JSON.parse(raw);
        if (Array.isArray(arr)) {
          for (const item of arr) {
            if (typeof item === "string" && item.trim()) {
              const trimmed = item.trim();
              out.delete(trimmed);
              out.add(trimmed);
            }
          }
          while (out.size > MAX_DISMISSED_MODAL_KEYS) {
            out.delete(out.values().next().value);
          }
        }
      }
      return out;
    } catch {
      return null;
    }
  }
  const dismissedAutoModalKeys = readDismissedAutoModalKeysFromStorage() || new Set();

  function syncDismissedAutoModalKeysFromStorage() {
    const fresh = readDismissedAutoModalKeysFromStorage();
    if (!fresh) return dismissedAutoModalKeys;
    dismissedAutoModalKeys.clear();
    for (const key of fresh) dismissedAutoModalKeys.add(key);
    return dismissedAutoModalKeys;
  }

  function persistDismissedAutoModalKeys(keySet = dismissedAutoModalKeys) {
    try {
      while (keySet.size > MAX_DISMISSED_MODAL_KEYS) {
        keySet.delete(keySet.values().next().value);
      }
      window.localStorage?.setItem?.(DISMISSED_MODALS_STORAGE_KEY, JSON.stringify([...keySet]));
      if (keySet !== dismissedAutoModalKeys) {
        dismissedAutoModalKeys.clear();
        for (const k of keySet) dismissedAutoModalKeys.add(k);
      }
    } catch {}
  }

  function markAutoModalDismissed(key) {
    if (typeof key !== "string" || !key) return;
    const latest = readDismissedAutoModalKeysFromStorage() || new Set(dismissedAutoModalKeys);
    latest.delete(key);
    latest.add(key);
    dismissedAutoModalKeys.delete(key);
    dismissedAutoModalKeys.add(key);
    persistDismissedAutoModalKeys(latest);
  }

  function clearDismissedAutoModalsForTask(taskRef) {
    const prefix = taskRef ? `${taskRef}:` : "";
    if (!prefix) return;
    const latest = readDismissedAutoModalKeysFromStorage() || new Set(dismissedAutoModalKeys);
    let changed = false;
    for (const key of [...latest]) {
      if (key.startsWith(prefix)) {
        latest.delete(key);
        changed = true;
      }
    }
    if (changed) {
      persistDismissedAutoModalKeys(latest);
    } else {
      syncDismissedAutoModalKeysFromStorage();
    }
  }

  window.addEventListener?.("storage", (ev) => {
    if (ev?.key === DISMISSED_MODALS_STORAGE_KEY || ev?.key === null) {
      syncDismissedAutoModalKeysFromStorage();
    }
  });

  function computeAutoModalDismissKey(taskObj, snap) {
    const ref = resolveTaskRef(taskObj) || snap?.task?.id || "";
    if (!ref) return "";
    const isStart = Boolean(
      taskObj?.cliStartState === "pending"
      || snap?.task?.status === "pending_approval"
      || snap?.task?.startState === "pending"
    );
    const phase = isStart ? "start" : "final";
    const cards = snap?.task?.dispatchPool?.cards || snap?.task?.cards || [];
    const attemptSig = Array.isArray(cards) && cards.length
      ? cards.map((c) => `${c?.cardId || ""}:${Number(c?.attempt || 0)}:${c?.status || ""}`).join(",")
      : String(snap?.task?.status || "");
    return `${ref}:${phase}:${attemptSig}`;
  }
  let currentRequest = "";
  let pollOffset = 0;
  let queueCounts = null;
  let readingDrafts = false;
  let submitting = false;
  let suggesting = false;
  let shownTask = "";
  let primaryLiveTaskRef = "";
  const activeLiveTaskRefs = new Set();
  const liveSnapshots = new Map();
  let globalRunningRoles = {};
  let globalPendingApprovals = [];
  let shownRoles = "";
  let shownAttempts = new Map();
  let diffSequence = 0;
  let activeDiffCardId = "";
  let diffFiles = [];
  let diffTruncated = false;
  let diffMode = "split";
  let diffMessage = "";
  let focusedRole = "";
  let originFilter = "all";
  let boardViewMode = "kanban";
  let ganttRoleFilter = "";
  let ganttGroupFilter = "";
  const ganttCollapsedGroups = new Set();
  let ganttExpandedCardId = "";
  let ganttBoundTaskRef = "";
  const historicalSnapshots = new Map();
  const historicalLoadSeq = new Map();
  let activeDrawer = "";
  const V5_LAYER2_TABS = ["team", "cache", "tasks", "connect", "system"];
  const V5_DRAWER_TO_TAB = {
    sessions: "team",
    analytics: "cache",
    archive: "tasks",
    approvals: "tasks",
    ops: "system",
  };
  const V5_TAB_PRIMARY_DRAWER = {
    team: "sessions",
    cache: "analytics",
    tasks: "archive",
    connect: "",
    system: "ops",
  };
  let v5Layer2Open = false;
  let v5Layer2Tab = "team";
  let v5Layer2SuppressSync = false;

  function isQuotaPanelVisible() {
    return activeView === "quota" || (v5Layer2Open && v5Layer2Tab === "team");
  }
  let v5OnboardOpen = false;
  let v5OnboardAutoShown = false;
  let v5OnboardSelected = new Set();
  let v5ReducedMotion = (() => {
    try { return window.localStorage.getItem("teamup_v5_reduced_motion") === "1"; } catch { return false; }
  })();
  let railActivePillEl = null;
  let boardFullscreen = false;
  const seenLiveEventSigs = new Map();
  const seenChatEventIds = new Set();
  const seenPostEventIds = new Set();
  const archivedLiveTasks = new Map();
  const seenLiveApprovalSigs = new Map();
  const seenLiveTerminalSigs = new Map();
  let liveQuotasOverride = null;
  let liveQuotaPoolsData = null;
  let quotaReadRevision = 0;
  let quotaManualRefreshActive = false;
  let liveProvidersByRole = null;
  let pendingProviderSwitches = [];
  let pendingExternalDrafts = [];
  let pendingProject = "";
  let pendingRequestSeq = 0;
  let modelsCatalog = null;
  let modelCatalogReadFailed = false;
  let modelCatalogRevision = 0;
  let ccSwitchAvailable = false;
  let quotaSourceLabel = "";
  const serverTaskStates = new Map();
  const DELETED_DRAFTS_STORAGE_KEY = "teamup_deleted_draft_discussions";
  const deletedDraftDiscussionIds = new Set();
  try {
    const rawSavedDeleted = window.localStorage?.getItem?.(DELETED_DRAFTS_STORAGE_KEY);
    if (rawSavedDeleted) {
      const parsedDel = JSON.parse(rawSavedDeleted);
      if (Array.isArray(parsedDel)) {
        for (const item of parsedDel) {
          if (typeof item === "string" && item.trim()) deletedDraftDiscussionIds.add(item.trim());
        }
      }
    }
  } catch {}
  function markDraftDiscussionDeleted(projectId, discId) {
    const did = String(discId || "").trim();
    if (!did) return;
    const pid = String(projectId || "").trim();
    deletedDraftDiscussionIds.add(pid ? `${pid}::${did}` : did);
    try {
      const arr = Array.from(deletedDraftDiscussionIds).slice(-500);
      window.localStorage?.setItem?.(DELETED_DRAFTS_STORAGE_KEY, JSON.stringify(arr));
    } catch {}
  }
  function isDraftDiscussionDeleted(projectId, discId) {
    const did = String(discId || "").trim();
    if (!did) return false;
    const pid = String(projectId || "").trim();
    return Boolean((pid && deletedDraftDiscussionIds.has(`${pid}::${did}`)) || deletedDraftDiscussionIds.has(did));
  }
  let taskContextMenuEl = null;
  let latestOpsCard = null;
  let reviewTimeoutSec = 180;
  let latestAnalyticsSummary = null;
  let latestAnalyticsUnitCost = null;
  let analyticsRequestSeq = 0;
  let cacheMeterSeq = 0;
  let reviewRequestSeq = 0;
  let toastTimer = null;
  let blueprintFocusRole = "";
  let blueprintDrawerMode = "plan";
  let diffPendingFilePath = "";
  let currentLeadRole = (() => {
    try {
      const saved = window.localStorage.getItem("teamup_v4_lead_role");
      return saved === "antigravity" ? "antigravity" : "codex";
    } catch { return "codex"; }
  })();
  let confirmedControlRole = "";
  let pendingControlRole = null;
  let leadRequestSeq = 0;

  let eventSource = null;
  let eventPollTimer = null;
  let eventReconnectTimer = null;
  let lastEventSeq = 0;
  let lastServerEpoch = "";
  let eventsMode = "init"; // init | sse | polling | disabled
  let pendingOpsStatusRefresh = false;
  let sseOverflowResyncInFlight = false;
  let eventStreamGen = 0;

  function createInlineSseWatermarkGate(options) {
    const opts = options && typeof options === "object" ? options : {};
    const rawLimit = Number(opts.maxBuffer === undefined ? 500 : opts.maxBuffer);
    const maxBuffer = Number.isFinite(rawLimit) && rawLimit > 0 ? Math.floor(rawLimit) : 500;
    let watermark = 0;
    let syncing = false;
    let overflow = false;
    let buffer = [];
    const seenIds = new Set();
    const eventIdOf = (ev) => {
      if (!ev || typeof ev !== "object") return "";
      const raw = ev.id ?? ev.eventId ?? ev.event_id;
      if (typeof raw === "string") return raw.trim();
      if (typeof raw === "number" && Number.isFinite(raw)) return String(raw);
      return "";
    };
    const hasSeq = (ev) => Boolean(ev && typeof ev === "object" && Number.isInteger(ev.seq));
    const markSeen = (key) => { if (key) seenIds.add(key); };
    const deliverDirect = (ev, deliver) => {
      if (!ev || typeof ev !== "object") return false;
      if (hasSeq(ev)) {
        if (ev.seq <= watermark) return false;
        watermark = ev.seq;
        markSeen(eventIdOf(ev));
        if (typeof deliver === "function") deliver(ev);
        return true;
      }
      const key = eventIdOf(ev);
      if (key && seenIds.has(key)) return false;
      markSeen(key);
      if (typeof deliver === "function") deliver(ev);
      return true;
    };
    return {
      get syncing() { return syncing; },
      get watermark() { return watermark; },
      get overflow() { return overflow; },
      get buffer() { return buffer; },
      get seenIds() { return seenIds; },
      get maxBuffer() { return maxBuffer; },
      beginSync() {
        syncing = true;
        overflow = false;
        buffer = [];
      },
      onSseEvent(ev, deliver) {
        if (!ev || typeof ev !== "object") return;
        if (syncing) {
          if (buffer.length >= maxBuffer) {
            overflow = true;
            return;
          }
          buffer.push(ev);
          return;
        }
        deliverDirect(ev, deliver);
      },
      commitHistoryWatermark(historySeq, deliver) {
        if (Number.isInteger(historySeq) && historySeq > watermark) watermark = historySeq;
        syncing = false;
        const overflowed = overflow;
        overflow = false;
        const buffered = buffer;
        buffer = [];
        let droppedCount = 0;
        let drainedCount = 0;
        const sequenced = [];
        const unsequenced = [];
        for (const ev of buffered) {
          if (!ev || typeof ev !== "object") {
            droppedCount += 1;
            continue;
          }
          if (hasSeq(ev)) {
            if (ev.seq <= watermark) {
              droppedCount += 1;
              continue;
            }
            sequenced.push(ev);
            continue;
          }
          const key = eventIdOf(ev);
          if (key && seenIds.has(key)) {
            droppedCount += 1;
            continue;
          }
          unsequenced.push(ev);
        }
        sequenced.sort((a, b) => a.seq - b.seq);
        for (const ev of sequenced) {
          if (ev.seq <= watermark) {
            droppedCount += 1;
            continue;
          }
          watermark = ev.seq;
          markSeen(eventIdOf(ev));
          drainedCount += 1;
          if (typeof deliver === "function") deliver(ev);
        }
        for (const ev of unsequenced) {
          const key = eventIdOf(ev);
          if (key && seenIds.has(key)) {
            droppedCount += 1;
            continue;
          }
          markSeen(key);
          drainedCount += 1;
          if (typeof deliver === "function") deliver(ev);
        }
        return { watermark, drainedCount, droppedCount, overflow: overflowed };
      },
      resetForEpochChange() {
        watermark = 0;
        buffer = [];
        seenIds.clear();
        syncing = false;
        overflow = false;
      },
    };
  }

  const sseGateFactory = (() => {
    const mod = typeof globalThis !== "undefined" ? globalThis.TeamUpSseWatermark : null;
    if (mod && typeof mod.createSseWatermarkGate === "function") {
      return mod.createSseWatermarkGate;
    }
    return createInlineSseWatermarkGate;
  })();
  const sseGate = sseGateFactory({ maxBuffer: 500 });
  let messageLoadSeq = 0;
  const conclusionsLoadSeqByTask = new Map();
  let snapshotFetchFailed = false;

  function isSnapshotStale() {
    return snapshotFetchFailed || window.SANYUAN_WINDOW_META?.stale === true;
  }

  let activePause = (() => {
    try {
      const saved = window.sessionStorage.getItem("teamup_v4_last_pause");
      const parsed = saved ? JSON.parse(saved) : null;
      return parsed && parsed.pauseActive === true ? parsed : null;
    } catch { return null; }
  })();
  const drawerTimers = new WeakMap();

  function normalizePolicyKey(raw) {
    if (typeof raw !== "string") return "";
    const key = raw.trim().toLowerCase();
    if (key === "default") return "auto";
    return ["auto", "strict", "turbo"].includes(key) ? key : "";
  }

  const node = (tag, text, className) => {
    const item = document.createElement(tag);
    item.textContent = text;
    if (className) item.className = className;
    return item;
  };

  function svgIcon(id, extraClass) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("class", extraClass ? "icon " + extraClass : "icon");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS(ns, "use");
    use.setAttribute("href", "#" + id);
    svg.append(use);
    return svg;
  }

  function showToast(text, tone = "info", durationMs = 5200) {
    if (!toastEl || !text) return;
    toastEl.textContent = text;
    const toneClass = tone === "error" ? " is-error" : tone === "warn" ? " is-warn" : tone === "ok" ? " is-ok" : "";
    toastEl.className = "v4-toast" + toneClass;
    toastEl.hidden = false;
    if (toastTimer) window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => { toastEl.hidden = true; }, durationMs);
  }

  async function apiJson(url, options = {}) {
    const timeoutMs = options.timeoutMs || 8000;
    const headers = { ...(options.headers || {}) };
    if (options.body !== undefined && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    let reqSignal = AbortSignal.timeout(timeoutMs);
    if (options.signal) {
      reqSignal = typeof AbortSignal.any === "function"
        ? AbortSignal.any([reqSignal, options.signal])
        : options.signal;
    }
    try {
      const response = await fetch(url, {
        method: options.method || "GET",
        headers,
        body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
        cache: "no-store",
        credentials: "same-origin",
        signal: reqSignal,
      });
      const data = await response.json().catch(() => null);
      const unavailable = response.status === 404 || response.status === 501;
      return { ok: response.ok, status: response.status, unavailable, timedOut: false, networkError: false, data };
    } catch (err) {
      const timedOut = Boolean(err && (err.name === "TimeoutError" || err.name === "AbortError"));
      return { ok: false, status: 0, unavailable: !timedOut, timedOut, networkError: true, data: null };
    }
  }

  const pendingAdminPosts = new Map();
  function postAdminRequest(url, body) {
    const signature = url + JSON.stringify(body);
    let entry = pendingAdminPosts.get(signature);
    if (!entry) {
      entry = { key: "admin-" + window.crypto.randomUUID() };
      pendingAdminPosts.set(signature, entry);
    }
    if (!entry.request) {
      entry.request = apiJson(url, { method: "POST", body, headers: { "Idempotency-Key": entry.key } })
        .then((result) => {
          if (result.networkError || result.status >= 500) entry.request = null;
          else pendingAdminPosts.delete(signature);
          return result;
        });
    }
    return entry.request;
  }

  function trackUiEvent(category, action, extra = {}) {
    if (typeof fetch !== "function") return;
    const task = typeof findActiveTask === "function" ? findActiveTask() : null;
    const rawProject = typeof extra.project_id === "string"
      ? extra.project_id
      : (typeof taskOwnerProjectId === "function" ? taskOwnerProjectId(task) : "") || activeProjectId || "";
    const rawTask = typeof extra.task_id === "string"
      ? extra.task_id
      : String(task?.liveTaskId || task?.id || "");
    const payload = {
      category: String(category || "").trim(),
      action: String(action || "").trim(),
      outcome: typeof extra.outcome === "string" && extra.outcome ? extra.outcome : "ok",
      role: typeof extra.role === "string" ? extra.role : "",
      mode: typeof extra.mode === "string" ? extra.mode : (composerModeSelect?.value || ""),
      project_id: String(rawProject).replace(/[^A-Za-z0-9_:-]/g, "_").slice(0, 64),
      task_id: String(rawTask).replace(/[^A-Za-z0-9_:-]/g, "_").slice(0, 64),
      session_id: "workbench-v4",
    };
    if (extra.meta && typeof extra.meta === "object" && !Array.isArray(extra.meta)) {
      payload.meta = extra.meta;
    }
    try {
      void fetch("/api/telemetry/event", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        keepalive: true,
      }).catch(() => {});
    } catch (_) {
      // Ignore telemetry fire-and-forget failures.
    }
  }

  const agentIconDataUris = {
    dsh: "data:image/png;base64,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",
    zcode: "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAALEklEQVR42u2be4xU1R3HP79z78ydmXVfLOxCYoFW4oNaK434iP4B1WgixViTmmKqUgV8o9Y2JqUmWugjhbSFJkVQAzQ0sY/0Ly1GTauINKKoNbE+WhMfFBZkZXfZ3Zmduff8+sfcYWd3Z+6dGRa7RA+5zHLZc87v8f09zu/8Bj4fn4/P9JBJtk69Q493AafBeSacKxNFyHEI3injQ0+05kz4ace+nzVrVnJoaMi11oqqHlu39LO1LcV3rRq9Z58ogDH9CiAix5gSETXGqOd5wb59+/JAUIEfU+H9hAjAKS3c2dl5DsZcppb5wBcRpoCmFXFRDIxiUsK/RMPPiH1VR7So47UqimAFDRTJivAJ8D6qr6jjPHt4//7XxtI6EQIoEWynTZtxiRpWCXq5iJjx1H9KliCCqIJICRlYaxX4m0V/0nPw4N9rNU+plfmOrq41BlkFgqoF8Mf8zqfpDCuhxJVQIKq67vChgz8IzUGjhCAxzBsgmNrZucUYZ6m11oaLOUzOERT9h3ECGzzec+jQdSEPtpoQnDib75g2bY0xzkprbV6K78wkDusGMFY1b4z5ajqTbs4ODT0V8qL1IMABgvbOzoscZLeq+mPC3mQfCgQi4mrAwp6eg89Vc4xulI2J1TVFK9LRnrvcvUiEhUmVlOXEzy/SK4DoT4GL60GAAWx7Z+dXjNXXNTpsTfZhRcRgg/k9PT2vVEKBqZrsBMGViBhUgxFHepI9YbhSkUXVFO5GhJj5qBZRpien+hVEVFGr86vlBJUEUExzVWYX8zk1Os4YR4xQRHAcZ/TrejBqLdbakXVqdXEC1irWBmWOYJxzEEVQmBW+iHWCxZXmzk3S3d2uakKZaUWQiAiFQoEjnxyJorPqe1UllUqRaWoiCPxx62hkzqwkEgmam5vLMlAdR6OioLTNmDEjfeDAgaGxbrNiFOg4eNALlLQUp1cOuCJkcznOOP107rnnblSLaFCrRYJi0BAElmQywe7d/2Dbtq20t09hzeo1NDVljq0VhRpjDB99tI+169aRcN1qdIqoApoaHBxMAUM1hUHf9x0xxg2VX5kSYyjk80yfPp0bb7ihMRtVZdOmTeSyWR7a8CDLly2ra/53rr+e4VwOr6WFIKh89gmPZa61tqJ9uVUIM4ApOb9KIZhQS/l8nuHh4VitlTOtQDqV4rs338zuF1/k20uuY/myZeTzeYwxMcgJ8DyPtevW8fvt2+mYNg3fD8rsl1E/ixb50UzGMDBQmwCstY4xjlOcPXpFLdvFqsVNuHieV7f2t27bxu+2buVLp83h17/6JaqK67qRAigx/+prr/HQQw/R2t5O4AfFQzRltMmI61IJhT4wIDUjwFrrGFUzypDH+BlrLSkvxXv/eY+Vd99N2ek0UvuC8PHhj9mx4ymM47Bh/Xq6uroIgiAyCpQcXTabZcWKFRQKBTwvNRr61X0h0FTJBVRNhSPcX/j/VnETLt3d3fxmw4a6tJ9IehTyw9x9zz0sWnQlvu/jum4s9F3XZdWPHmDvK6/QMXUahUKhptBb5GWwpuOwAJrJZKY7buIdEWmJiUb1xW8U4zgMDgxwxhln8uKuF0ilUohIpP8ooeOvO3awePFiWltbCQJbc8agqv2BXzhjaGiou6YwWB6FS0iodv5QVaxvayw9CfjFzPqRzZvIZDIEQRBp96WQd+jQIW677XY8z8OqxiJ09L7Vf7e6CYxJgPQ4a9EKuAmHIz09/GLtWs4777yaoG+txXVd7rxrJR9+8D7tUzrwfb+ufaMqde6nUHovFhhcl94jR7j8iiv4/n33xTq9MB/BdV0eefRR/vTHP9A+ZQq+X5jQwndVHyCOU/QB2miWX54zCb7vk8lkeHnPHmbPnn0M2nHQf/vtt7nwwovwQ1Ops/CqCKJW+9UGFX2AicZOtfqjRkyoUJ0Qw9DgIOvXr2f27Nmxdq9aTKd932f58hUcHTiK67rh6bae/TUWwCbGesJCvZb+daxwr+P+jNjbsd9WxXUd+nqPcOPSpVy3ZAm+78dCv2Qeq1evYdeuF2hpacX3/bL14/cv0RpTFK5uAoipKQxGQ98wnMsxc9ZMXt6zh5aWFkAwJj7k7dy5k0svvYx0Jk2x5N9wbVBUtR+1jYTB4y9JBEHA5s2baWtrC5mLhr6I0NfXx7Lly8tyAz1hd6hu1Jzj2dZ1Xfr7evnhqlUsXLCgrmzv3nu/x7/ffZeW1rbQ68sJu0OuagIKDZuA4zgMDAxwwfkXsHPn8xhjMMbUlO09/vjjLFmyhOaII24jJiBQrwk0hgIjxZDXlMnw2GOPkkgkjpW84kLeBx98wF13rcRLpbDWMhFXjXGac6vk92qtaiPVUOM4DPYP8NuNG5k7d24s9EshT4ywfMUKDh/+mOaWlrqyvVoywWryj7gYCetaWl+2d7S/n6uv/ia33XprXXa/dt06nnn6aZqbW/ALE8P8CASqW3FFH3DKKadM8/3gHYT2Wn2AMYZCocDUqVN5de9eurq6UNXYAofjOOzdu5eLL74EE0aICbxmL53o+o2RunyAKqpSjW8dLz5BKOTzPLxxI9OnT6+rwHHTTTdjbUAqlRrv+CKuzoIgGF+AraCuqGzejQsdkcdOLYW8BIMDR7n9jju46qqr6oL+/fffzxtv/BOAvr7eOkNtIkyRteEUpqIJNDc3d+Tz+XcQ6YgzAcc45HJZzjrrLPbs2YPneTWHvCeffJJvLF6Ml/RYtOhKOjs7i5vF19ZAhCeeeILu7u7KQhhjAo5jKppARYE0Nzd3JD3vsOel1PM8G36GT2rkSaU0lUprIpHUl17ao6qqvu9r1AiCQK212n2wW2fOnKmAPrxpkzYyFi5cqICmM5nRdI3Qaz0vpUnP68tkMtMrKT06E5TIKiOOccgODfHj1as5//z55HI5XNeNDGHWWpLJJHfcficffvgh37r2Wm5ZsYJsNltTWb08ZR7O58vyFZ2QZEYAWltb2xPJ5KFk0tNk0rPh56gnnU6riOg111xTt+Ye3rRJAZ03b54GQaCNjgULQgSk01qJxhHak0eampq6akaA4zgBSqBVEiEBAmtxXJezzz6bLVu2EMQUOEp2Ozg4yAMPPIDjOJw7bx7bt28vXog4dbQdhQjYf2A/xphaaoSBMcav2QkCKTeReEtEZqPYanUDEciXYFhnecwxpqG5o/Y3phhtqvMe0q77C4XCmcDRWvOAYVR7a1AEnuchYzQvMd0vNozfyTBiVL3WiolopXVq8Bl9FW9FKghAR9rK5COFc+OiamAtWNuQBjXsDeBE9xOK7At7A8zYNl+3Wo+Qqn1dkMX/x0boiTsLqb5ezltcTbDUpPxMWE1zTtIOIbTInwDPVMsRJcIxJoxxdovwtVBqzkmm/QAwCm/aIJgPDFcSgonoYMmL8LMafNFkhr+g+nMgV40PJ2KyUdW3MOY0VM8FCicRCgogCdA/W2sfjDoixTGkrS0tz+WH8/MR5pR1WU3WxkkbPi6qu6zqDcBA5GEuLtcYHh7ONp3StCOfz38B5Jyw/0LDUDly9ShSdgspMT1jOv6w39h8PUaLiBC29gB/SafTSwuFwqGJMGEBmDNnjmeMuUVE3hARnaTPm8aYO0899dR0rUiVOoSgAJlMZkYul/u6qi4AvgzMAJqBZFlHuZxgmAdAPoR3N/AvEXne87xns9nsf+NrSY19Z2gU/lRV2traWnO5XJu1tllVU2FiZT4FO/dFJGeMGUilUr29vb29ZV+uOuHfZJus3eMN0SUn4ZclT2wnx+fj8/HZGv8D2IfxsSCoGBgAAAAASUVORK5CYII=",
    codex: "data:image/png;base64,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",
    antigravity: "data:image/png;base64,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",
    opencode: "data:image/png;base64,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",
    kimicode: "data:image/png;base64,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",
    kimiwork: "data:image/png;base64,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",
    geminiweb: "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0%25' y1='0%25' x2='100%25' y2='100%25'%3E%3Cstop offset='0%25' stop-color='%234285F4'/%3E%3Cstop offset='55%25' stop-color='%239B72CB'/%3E%3Cstop offset='100%25' stop-color='%23D96570'/%3E%3C/linearGradient%3E%3C/defs%3E%3Cpath fill='url(%23g)' d='M32 6C34.2 21.8 42.2 29.8 58 32 42.2 34.2 34.2 42.2 32 58 29.8 42.2 21.8 34.2 6 32 21.8 29.8 29.8 21.8 32 6Z'/%3E%3C/svg%3E",
  };
  const framedAgentIcons = new Set(["codex", "antigravity", "kimicode", "dsh"]);

  function agentAvatar(roleId, sizeClass = "is-md") {
    const uri = Object.hasOwn(agentIconDataUris, roleId) ? agentIconDataUris[roleId] : "";
    if (uri) {
      const framed = framedAgentIcons.has(roleId) ? " is-framed" : "";
      const wrap = node("span", "", `agent-avatar ${sizeClass} has-img${framed}`);
      const img = document.createElement("img");
      img.className = "agent-icon-img" + (roleId === "codex" ? " is-codex" : "");
      img.src = uri;
      img.alt = "";
      img.decoding = "async";
      wrap.append(img);
      return wrap;
    }
    const normalizedRole = String(roleId || "").trim().toLowerCase();
    const meta = hostsCatalogById.get(normalizedRole);
    const optInMeta = Object.hasOwn(optInRoles, normalizedRole) ? optInRoles[normalizedRole] : null;
    if ((meta || optInMeta) && normalizedRole !== "lead" && normalizedRole !== "coordinator") {
      const badgeText = String(meta?.badge || optInMeta?.[1] || normalizedRole.slice(0, 2)).slice(0, 2).toUpperCase();
      return node("span", badgeText, `agent-avatar ${sizeClass} is-custom-badge`);
    }
    const wrap = node("span", "", `agent-avatar ${sizeClass} is-agent-lead`);
    wrap.append(svgIcon("icon-teamup-logo"));
    return wrap;
  }

  function cleanText(raw, fallback) {
    const text = String(raw || "").trim();
    if (!text) return fallback;
    if (/进展原文不在看板展示|原会话分支|锁定计划摘要|本机协调器|人工确认窗|High\s*IL|FIFO/i.test(text)) {
      return fallback;
    }
    const stripped = text.replace(/^[A-Za-z]+\s*·\s*/, "").trim();
    return stripped || fallback;
  }

  function humanRoleName(roleId, rawName) {
    if (roleId === "user") return "你";
    if (roleId === "lead" || roleId === "coordinator") return "主控";
    const meta = hostsCatalogById.get(String(roleId || "").trim().toLowerCase());
    if (meta?.label) return String(meta.label);
    return roles.find(([id]) => id === roleId)?.[1] || optInRoles[roleId]?.[0] || rawName || roleId;
  }

  const BLOCKED_REASON_LABELS = {
    headless_bad_model_override: "模型或档位校验未通过",
    headless_write_scope_mismatch: "改动超出独占写域（含未忽略的临时/缓存文件）",
    headless_timed_out: "单次执行超时（建议拆分任务或调大超时）",
    headless_stalled: "执行长时间无活动",
    headless_zero_progress_stalled: "360s 零文件进展早退",
    headless_no_project_changes: "未产生有效工作树改动",
    headless_tool_permission_denied: "宿主拒绝执行工具命令",
    headless_cli_failed: "无头 CLI 执行异常退出",
    headless_launch_failed: "无头 CLI 启动失败",
    headless_result_overdue: "执行租约已过期",
    headless_quota_exceeded: "订阅额度或速率受限 (429)（建议切换其他额度池）",
    headless_auth_failed: "宿主认证或凭据失效",
    headless_sandbox_failed: "宿主沙箱启动失败",
    headless_output_limit: "输出超过上限",
    prompt_budget_exceeded: "强制输入超出提示词预算",
    readback_required_before_retry: "受控操作重试前需先回读确认",
    orphan_process_drain_unverified: "旧进程排空未核实，已暂停续派",
    worktree_prepare_failed: "工作树创建失败",
    readonly_mount_tampered: "只读依赖挂载目录异常",
    verify_hook_failed: "验证钩子执行失败",
    verify_hook_timeout: "验证钩子执行超时",
    verify_hook_config_invalid: "验证钩子配置无效",
  };

  function publicBlockReason(...records) {
    for (const record of records) {
      for (const code of [record?.reasonCode, record?.wakeDiagnostic, record?.reason_code]) {
        if (typeof code === "string" && code.length <= 80
            && /^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$/.test(code) && !/[a-f0-9]{24,}/.test(code)) {
          return code;
        }
      }
    }
    return "";
  }

  function formatTimeoutLimitText(timeoutSeconds) {
    const seconds = Number(timeoutSeconds);
    if (!Number.isFinite(seconds) || seconds <= 0) return "";
    return seconds % 60 === 0 ? `${seconds / 60} 分钟 (${seconds}s)` : `${seconds}s`;
  }

  function blockReasonText(code, ctx) {
    if (!code) return "";
    let label = BLOCKED_REASON_LABELS[code]
      || (/^headless_cli_exit_[1-9][0-9]{0,9}$/.test(code) ? "无头 CLI 执行异常退出" : "本次执行待核验");
    if (code === "headless_timed_out") {
      const limit = formatTimeoutLimitText(ctx?.timeoutSeconds);
      if (limit) label = `单次执行超时（达到 ${limit} 上限，建议拆卡或调大超时）`;
    }
    return `${label}（${code}）`;
  }

  function blockedErrorDetail(ctx) {
    if (typeof ctx?.errorDetail !== "string") return "";
    const trimmed = ctx.errorDetail.trim();
    if (!trimmed) return "";
    return trimmed.split(/\r\n|\n|\r/, 1)[0].replace(/\s+/g, " ").trim().slice(0, 240);
  }

  function blockedReasonDisplay(reasonCode, reasonZh, ctx) {
    const rawZh = typeof reasonZh === "string" ? reasonZh.trim() : "";
    const preferredZh = rawZh && rawZh !== reasonCode ? rawZh : "";
    const reason = reasonCode === "headless_timed_out"
      ? blockReasonText(reasonCode, ctx)
      : (preferredZh || blockReasonText(reasonCode, ctx));
    const detail = blockedErrorDetail(ctx);
    if (!reason) return detail;
    return detail && !reason.includes(detail) ? `${reason} · ${detail}` : reason;
  }

  const SECURITY_BLOCK_REASONS = new Set([
    "headless_write_scope_mismatch",
    "headless_tool_permission_denied",
    "readonly_mount_tampered",
    "prompt_budget_exceeded",
    "readback_required_before_retry",
    "orphan_process_drain_unverified",
  ]);

  function blockedChipMeta(reasonCode, reasonZh, ctx) {
    if (reasonCode === "headless_quota_exceeded") return { text: "额度受限 · 429", tone: "warn" };
    if (reasonCode === "headless_timed_out") {
      const seconds = Number(ctx?.timeoutSeconds);
      const limit = Number.isFinite(seconds) && seconds > 0
        ? (seconds % 60 === 0 ? `${seconds / 60}分钟` : `${seconds}s`)
        : "";
      return { text: `执行超时${limit ? ` · ${limit}` : ""}`, tone: "warn" };
    }
    if (reasonCode === "headless_stalled") return { text: "静默超时", tone: "warn" };
    if (reasonCode === "headless_auth_failed") return { text: "认证失效", tone: "danger" };
    if (["headless_cli_failed", "headless_launch_failed", "headless_sandbox_failed"].includes(reasonCode)
        || /^headless_cli_exit_[1-9][0-9]{0,9}$/.test(reasonCode || "")) {
      return { text: "CLI 异常", tone: "danger" };
    }
    if (SECURITY_BLOCK_REASONS.has(reasonCode)) return { text: "安全门禁", tone: "danger" };
    return { text: reasonZh || blockReasonText(reasonCode, ctx) || "执行受阻", tone: "danger" };
  }

  function snapshotBlockRecords(snapshot) {
    return ["userActions", "exceptions"].flatMap((field) => Array.isArray(snapshot?.[field]) ? snapshot[field] : []);
  }

  function branchBlockReason(snapshot, agent) {
    if (!["blocked", "needs-verification"].includes(agent?.activity?.state)) return "";
    const matching = snapshotBlockRecords(snapshot).filter((record) => record?.agentId === agent.id);
    return publicBlockReason(agent.activity, ...matching);
  }

  const SAFE_PUBLIC_GAPS = new Set([
    "工件缺失或摘要不一致",
    "历史交回或验收关联待核",
    "证据文件不可读或校验失败",
    "历史汇总读取失败",
  ]);

  function sanitizePublicGaps(rawGaps) {
    if (!Array.isArray(rawGaps)) return [];
    const seen = new Set();
    const out = [];
    for (const item of rawGaps) {
      if (typeof item !== "string" || !item.trim()) continue;
      const safe = SAFE_PUBLIC_GAPS.has(item.trim()) ? item.trim() : "工件或证据核验待核";
      if (!seen.has(safe)) {
        seen.add(safe);
        out.push(safe);
      }
    }
    return out;
  }

  function verificationHasDrift(ver) {
    if (!ver || typeof ver !== "object") return false;
    if (ver.comparisonStatus === "mismatch") return true;
    if (ver.currentStatus === "missing" || ver.currentStatus === "unreadable") return true;
    if (ver.registeredStatus === "missing" || ver.registeredStatus === "invalid") return true;
    return false;
  }

  function agentHasEvidencedDrift(agent) {
    if (!agent || typeof agent !== "object") return false;
    const receipts = Array.isArray(agent.receipts) ? agent.receipts : [];
    for (const receipt of receipts) {
      if (!receipt || typeof receipt !== "object") continue;
      if (verificationHasDrift(receipt.verification)) return true;
      const artifacts = Array.isArray(receipt.artifacts) ? receipt.artifacts : [];
      for (const artifact of artifacts) {
        if (artifact && verificationHasDrift(artifact.verification)) return true;
      }
    }
    const acceptances = Array.isArray(agent.acceptances) ? agent.acceptances : [];
    for (const acc of acceptances) {
      if (!acc || typeof acc !== "object") continue;
      if (["mismatch", "missing", "invalid"].includes(acc.verificationState)) return true;
      if (verificationHasDrift(acc.verification)) return true;
    }
    return false;
  }

  function agentHasMatchingAcceptance(agent) {
    if (!agent || typeof agent !== "object") return false;
    const currentAttempt = String(agent?.assignment?.currentAttemptId || "").trim();
    if (!currentAttempt) return false;
    const receipts = Array.isArray(agent.receipts) ? agent.receipts : [];
    const returned = receipts.filter((r) => r && typeof r === "object"
      && r.kind === "returned"
      && String(r.id || "").trim()
      && String(r.attemptId || "").trim() === currentAttempt
      && (r.state === undefined || r.state === null || r.state === "completed"));
    if (!returned.length) return false;
    const latestReturned = returned[returned.length - 1];
    const latestReceiptId = String(latestReturned.id || "").trim();
    if (!latestReceiptId) return false;
    const acceptances = Array.isArray(agent.acceptances) ? agent.acceptances : [];
    return acceptances.some((acc) => {
      if (!acc || typeof acc !== "object" || !String(acc.id || "").trim()) return false;
      if (["mismatch", "missing", "invalid"].includes(acc.verificationState)) return false;
      if (verificationHasDrift(acc.verification)) return false;
      const accRcp = String(acc.receiptId || "").trim();
      const accAtt = String(acc.attemptId || "").trim();
      return Boolean(accRcp && accAtt && accRcp === latestReceiptId && accAtt === currentAttempt);
    });
  }

  function classifyTaskAcceptance(snapshot) {
    const hv = snapshot?.task?.historyVerification;
    const stageLabel = snapshot?.task?.stage?.label || "";
    const agents = Array.isArray(snapshot?.agents) ? snapshot.agents : [];
    const historicalAccepted = Boolean(hv ? hv.historicalAccepted === true : stageLabel === "已验收");
    if (!historicalAccepted) {
      const stopped = ["已取消", "已失败", "工单已结束 · 未验收"].includes(stageLabel)
        || snapshot?.task?.status === "failed"
        || snapshot?.task?.status === "cancelled";
      return {
        kind: "none",
        historicalAccepted: false,
        isTerminal: stopped,
        current: hv?.current || "pending",
        gaps: [],
        hasDrift: false,
        statusLabel: stopped ? (stageLabel || (snapshot?.task?.status === "failed" ? "已失败" : "已取消")) : "",
        statusNote: stopped ? (stageLabel || (snapshot?.task?.status === "failed" ? "已失败" : "已取消")) : "",
      };
    }
    const gaps = sanitizePublicGaps(hv?.gaps);
    const anyAgentDrift = agents.some(agentHasEvidencedDrift);
    const hasDrift = hv?.current === "needs_verification" || gaps.length > 0 || anyAgentDrift;
    if (hasDrift) {
      return {
        kind: "accepted_drift",
        historicalAccepted: true,
        isTerminal: true,
        current: "needs_verification",
        gaps,
        hasDrift: true,
        statusLabel: "历史已验收 · 当前待核",
        statusNote: gaps.length ? `历史已验收 · 当前待核（${gaps.join("；")}）` : "历史已验收 · 检测到漂移待核",
      };
    }
    if (hv?.current === "accepted") {
      return {
        kind: "accepted_verified",
        historicalAccepted: true,
        isTerminal: true,
        current: "accepted",
        gaps: [],
        hasDrift: false,
        statusLabel: "已验收",
        statusNote: "已验收 · 当前工件核验一致",
      };
    }
    if (hv?.current === "not_checked") {
      return {
        kind: "accepted_historical",
        historicalAccepted: true,
        isTerminal: true,
        current: "not_checked",
        gaps: [],
        hasDrift: false,
        statusLabel: "历史已验收",
        statusNote: "历史已验收 · 未重读原文件",
      };
    }
    return {
      kind: "accepted_unchecked",
      historicalAccepted: true,
      isTerminal: true,
      current: typeof hv?.current === "string" && hv.current ? hv.current : "pending",
      gaps: [],
      hasDrift: false,
      statusLabel: "历史已验收 · 当前未核",
      statusNote: "历史已验收 · 当前未核",
    };
  }

  function classifyLiveAgentState(agent, taskAcceptance, snapshot = window.SANYUAN_SAMPLE) {
    const receipts = Array.isArray(agent?.receipts) ? agent.receipts : [];
    const hasReturned = receipts.some((r) => r?.kind === "returned");
    const actState = agent?.activity?.state || "pending";
    if (!taskAcceptance?.historicalAccepted) {
      const pool = snapshot?.task?.dispatchPool;
      if (!hasReturned && (actState === "pending" || actState === "pending-receipt")
          && pool?.mode === "dynamic_pool" && Array.isArray(pool.cards) && pool.cards.length > 0) {
        const roleId = agent?.id;
        const roleRow = (Array.isArray(pool.byRole) ? pool.byRole : []).find((r) => r?.role === roleId);
        if (roleRow) {
          if (Number(roleRow.running || 0) > 0) {
            return {
              statusKey: "executing",
              statusText: `执行中 (${roleRow.claimed || roleRow.running}卡)`,
              chipTone: "executing",
              col: "executing",
              planState: "executing",
            };
          }
          if (Number(roleRow.red || 0) > 0) {
            return {
              statusKey: "blocked",
              statusText: `受阻 (${roleRow.red}红)`,
              chipTone: "blocked",
              col: "review",
              planState: "warn",
            };
          }
          if (Number(roleRow.green || 0) > 0) {
            return {
              statusKey: "returned",
              statusText: `已交付 (${roleRow.green}绿)`,
              chipTone: "returned",
              col: "review",
              planState: "review",
            };
          }
        }
        const leadRole = getSnapshotLeadRole(snapshot);
        if (roleId === leadRole && Number(pool.counts?.claimed || 0) > 0) {
          return {
            statusKey: "executing",
            statusText: `统筹中 (${pool.counts.green || 0}/${pool.counts.total || pool.cards.length}绿)`,
            chipTone: "executing",
            col: "executing",
            planState: "executing",
          };
        }
        const busyOther = globalRunningRoles?.[roleId];
        const busyOtherItems = Array.isArray(busyOther?.items) ? busyOther.items : null;
        const currentTaskRef = snapshot?.task?.id;
        const hasOtherTask = busyOtherItems
          ? busyOtherItems.some((item) => typeof item?.taskRef === "string" && item.taskRef && item.taskRef !== currentTaskRef)
            && !busyOtherItems.some((item) => item?.taskRef === currentTaskRef)
          : Boolean(busyOther && typeof busyOther.taskRef === "string" && busyOther.taskRef
            && busyOther.taskRef !== currentTaskRef);
        if (roleId !== leadRole && !pool.terminal && !(roleRow && Number(roleRow.claimed || 0) > 0)
            && activeLiveTaskRefs.has(currentTaskRef)
            && hasOtherTask) {
          return {
            statusKey: "executing",
            statusText: "执行他务",
            chipTone: "executing",
            col: "backlog",
            planState: "busyOther",
          };
        }
        const isStandbyEligible = roleId !== leadRole
          && !pool.terminal
          && !(roleRow && Number(roleRow.claimed || 0) > 0)
          && Number(pool.counts?.claimed || 0) > 0
          && pool.cards.some((c) => Array.isArray(c?.eligibleRoles) && c.eligibleRoles.includes(roleId));
        if (isStandbyEligible) {
          return {
            statusKey: "pending",
            statusText: "候补待命 (0卡)",
            chipTone: "pending",
            col: "backlog",
            planState: "standby",
          };
        }
      }
      const st = hasReturned ? "returned" : actState;
      const [stText, stTone] = activityLabels[st] || [st || "待开始", "pending"];
      return {
        statusKey: st,
        statusText: stText,
        chipTone: stTone,
        col: mapAgentColumn(agent, receipts),
        planState: ["returned", "accepted"].includes(st) ? "review"
          : ["blocked", "needs-verification"].includes(st) ? "warn"
          : ["executing", "working"].includes(st) ? "executing" : "backlog",
      };
    }
    if (actState === "blocked") {
      return {
        statusKey: "blocked",
        statusText: "需要协助",
        chipTone: "blocked",
        col: "review",
        planState: "warn",
      };
    }
    const ownDrift = agentHasEvidencedDrift(agent);
    const hasAcc = agentHasMatchingAcceptance(agent);
    if (ownDrift || actState === "needs-verification" || !hasAcc || taskAcceptance.kind === "accepted_drift") {
      let statusText = "当前待核";
      if (ownDrift || (taskAcceptance.kind === "accepted_drift" && hasAcc)) {
        statusText = "历史已验收 · 当前待核";
      } else if (hasReturned && !hasAcc) {
        statusText = "已交回 · 待核验收";
      }
      return {
        statusKey: "needs-verification",
        statusText,
        chipTone: "needs-verification",
        col: "review",
        planState: "warn",
      };
    }
    if (taskAcceptance.kind === "accepted_unchecked") {
      return {
        statusKey: "needs-verification",
        statusText: "历史已验收 · 当前未核",
        chipTone: "needs-verification",
        col: "review",
        planState: "warn",
      };
    }
    return {
      statusKey: "accepted",
      statusText: taskAcceptance.kind === "accepted_historical" ? "历史已验收" : "已验收",
      chipTone: "accepted",
      col: "review",
      planState: "done",
    };
  }

  function humanDeliverable(roleId, agent, latestReceipt, taskAcceptance = null, snapshot = window.SANYUAN_SAMPLE) {
    const leadRole = getSnapshotLeadRole(snapshot);
    const raw = latestReceipt?.summary || agent?.assignment?.title || agent?.assignment?.summary || "";
    if (taskAcceptance?.historicalAccepted) {
      if (taskAcceptance.kind === "accepted_drift" && (agentHasEvidencedDrift(agent) || latestReceipt?.kind === "returned")) {
        return cleanText(raw, "历史已验收，检测到工件漂移待核");
      }
      if (agent?.activity?.state === "needs-verification") {
        return cleanText(raw, "分支待核，请核对回执与验收匹配");
      }
      if (!agentHasMatchingAcceptance(agent)) {
        return cleanText(raw, latestReceipt?.kind === "returned" ? "已交回，待核对应验收记录" : "分支尚无匹配交回与验收记录");
      }
      if (taskAcceptance.kind === "accepted_unchecked") {
        return cleanText(raw, "已完成历史终验，当前核验状态未知或未核");
      }
      if (roleId === leadRole) return cleanText(raw, "已完成统筹汇总与最终验收");
      return cleanText(raw, "已完成改动并已终验");
    }
    if (agent?.activity?.state === "needs-verification") return "本次执行待核验";
    if (roleId === leadRole) return cleanText(raw, "负责统筹各端结果与最终把关");
    if (agent?.activity?.state === "returned" || latestReceipt?.kind === "returned") {
      return cleanText(raw, "已完成改动，待你核对结果");
    }
    return cleanText(raw, "正在推进这项开发改动");
  }

  function formatShortTime(ts) {
    if (typeof ts === "number" && Number.isFinite(ts) && ts > 0) {
      return new Date(ts).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" });
    }
    if (!ts || typeof ts !== "string") return "";
    const parsed = Date.parse(ts);
    if (!Number.isFinite(parsed)) return "";
    return new Date(parsed).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" });
  }

  function formatElapsedSec(sec) {
    if (typeof sec !== "number" || !Number.isFinite(sec) || sec < 0) return "";
    const total = Math.floor(sec);
    if (total < 60) return `${total}秒`;
    const mins = Math.floor(total / 60);
    const rem = total % 60;
    return rem > 0 ? `${mins}分${rem}秒` : `${mins}分`;
  }

  function formatDeliveryDiffStats(delivery) {
    if (!delivery || typeof delivery !== "object") return "";
    const ds = delivery.diffStats;
    const files = Number(ds?.files || delivery.changedFileCount || (Array.isArray(delivery.changedFiles) ? delivery.changedFiles.length : 0));
    if (!Number.isFinite(files) || files <= 0) return "";
    const ins = Number(ds?.insertions || 0);
    const dels = Number(ds?.deletions || 0);
    if (ins > 0 || dels > 0) {
      return `改动 ${files} 个文件 (+${ins} / -${dels})`;
    }
    return `改动 ${files} 个文件`;
  }

  const LIVE_PHASE_LABELS = {
    thinking: "思考中",
    reading: "阅读代码",
    editing: "修改代码",
    testing: "自测验证",
    running_cmd: "执行命令",
    advising: "顾问会诊",
    verifying: "门禁验收",
    responding: "整理输出",
  };

  function formatLiveProgressLine(lp) {
    if (!lp || typeof lp !== "object") return "";
    const parts = [];
    const phaseKey = typeof lp.phase === "string" ? lp.phase.trim().toLowerCase() : "";
    const phaseLabel = Object.prototype.hasOwnProperty.call(LIVE_PHASE_LABELS, phaseKey) ? LIVE_PHASE_LABELS[phaseKey] : "";
    const tail = Array.isArray(lp.tailLines) && lp.tailLines.length
      ? String(lp.tailLines[lp.tailLines.length - 1] || "").trim()
      : "";
    const activity = String(lp.currentAction || lp.lastTool || tail || "").trim();
    if (phaseLabel) {
      parts.push(activity && activity.includes(phaseLabel) ? activity : (activity ? `${phaseLabel}：${activity}` : phaseLabel));
    } else if (activity) {
      parts.push(activity);
    }
    const toolCount = Number(lp.toolCallCount || 0);
    if (Number.isFinite(toolCount) && toolCount > 0) {
      parts.push(`工具 ${toolCount} 次`);
    }
    const elapsed = formatElapsedSec(lp.elapsedSec);
    if (elapsed) parts.push(`已运行 ${elapsed}`);
    const ds = lp.diffStats && typeof lp.diffStats === "object" ? lp.diffStats : null;
    const files = Number(ds?.files ?? lp.changedFiles ?? 0);
    const ins = Number(ds?.insertions ?? lp.insertions ?? 0);
    const dels = Number(ds?.deletions ?? lp.deletions ?? 0);
    if (Number.isFinite(files) && files > 0) {
      parts.push(ins > 0 || dels > 0 ? `改动 ${files} 文件 (+${ins}/-${dels})` : `改动 ${files} 文件`);
    } else if (typeof lp.fsChanges === "number" && lp.fsChanges > 0) {
      parts.push(`文件事件 ${lp.fsChanges} 次`);
    } else if (elapsed && phaseKey !== "advising") {
      parts.push("尚无代码改动");
    }
    return parts.join(" · ");
  }

  function buildDynamicPoolPlan(active, pool, leadRole, taskAcceptance, snapshot = window.SANYUAN_SAMPLE) {
    const cards = Array.isArray(pool?.cards) ? pool.cards : [];
    const total = Number(pool?.counts?.total || cards.length || 0);
    const green = Number(pool?.counts?.green || 0);
    const planMap = {};
    const subtaskStates = {};
    for (const agent of active) {
      const roleId = agent?.id || agent?.role;
      if (!roleId) continue;
      const cls = classifyLiveAgentState(agent, taskAcceptance, snapshot);
      subtaskStates[roleId] = cls.planState;
      if (roleId === leadRole) {
        planMap[roleId] = taskAcceptance?.historicalAccepted
          ? `已完成统筹汇总与最终验收（${green}/${total} 绿灯）`
          : `统筹本轮 ${total} 张卡片（已交付 ${green}/${total}）`;
        continue;
      }
      const owned = cards.filter((c) => c?.assignedRole === roleId);
      if (owned.length === 1) {
        const c = owned[0];
        const st = c.status === "passed" || c.status === "rescued_passed"
          ? "已交付"
          : c.status === "executing" || c.status === "rescuing"
            ? "执行中"
            : c.status === "blocked_non_retryable" || c.status === "failed_exhausted" || c.status === "rescue_failed"
              ? "已受阻"
              : "已分配";
        planMap[roleId] = `${st}「${c.title || c.cardId}」`;
      } else if (owned.length > 1) {
        const names = owned.slice(0, 2).map((c) => c.title || c.cardId).join("、");
        planMap[roleId] = `负责 ${owned.length} 张卡：${names}${owned.length > 2 ? " 等" : ""}`;
      } else {
        planMap[roleId] = "动态任务池待命";
      }
    }
    return { planMap, subtaskStates };
  }

  function syncDynamicPoolChatEvents(liveTask, snapshot, pool, taskAcceptance) {
    liveTask._isDynamicPool = true;
    liveTask._poolEventsByKey = liveTask._poolEventsByKey || new Map();
    const byKey = liveTask._poolEventsByKey;
    const leadRole = getSnapshotLeadRole(snapshot);
    const cards = [...(Array.isArray(pool?.cards) ? pool.cards : [])].sort((a, b) => {
      const ta = Number(a?.claimedAt || a?.startedAt || a?.createdAt || 0);
      const tb = Number(b?.claimedAt || b?.startedAt || b?.createdAt || 0);
      return ta - tb;
    });
    const passedCountByRole = new Map();
    for (const c of cards) {
      if (c && (c.status === "passed" || c.status === "rescued_passed") && c.assignedRole) {
        passedCountByRole.set(c.assignedRole, (passedCountByRole.get(c.assignedRole) || 0) + 1);
      }
    }

    const removePoolEvent = (key) => {
      const existing = byKey.get(key);
      if (!existing) return;
      const idx = liveTask.events.indexOf(existing);
      if (idx >= 0) liveTask.events.splice(idx, 1);
      byKey.delete(key);
    };

    const upsertPoolEvent = (key, payload, { moveToEnd = false } = {}) => {
      const existing = byKey.get(key);
      const nextEv = { ...payload, _poolKey: key };
      if (existing) {
        const idx = liveTask.events.indexOf(existing);
        if (idx >= 0) {
          if (moveToEnd) {
            liveTask.events.splice(idx, 1);
            liveTask.events.push(nextEv);
          } else {
            liveTask.events[idx] = nextEv;
          }
          byKey.set(key, nextEv);
          return nextEv;
        }
      }
      byKey.set(key, nextEv);
      liveTask.events.push(nextEv);
      return nextEv;
    };

    for (const card of cards) {
      if (!card || !card.cardId) continue;
      const cardId = String(card.cardId);
      const cardTitle = String(card.title || cardId);
      const runs = Array.isArray(card.runs) ? card.runs : [];
      let addedNewRun = false;

      for (let i = 0; i < runs.length; i += 1) {
        const run = runs[i];
        if (!run || !run.role) continue;
        const nextRun = runs[i + 1] || null;
        const isRetryOrHandoffFailure = run.status === "rework_failed"
          || ((run.status === "failed" || run.status === "blocked_non_retryable" || run.status === "failed_exhausted") && Boolean(nextRun));
        if (isRetryOrHandoffFailure) {
          const runIdentity = run.dispatchId ? String(run.dispatchId) : `${run.attempt || i + 1}:${run.kind || "worker"}:${i}`;
          const runKey = `pool-run:${cardId}:${runIdentity}`;
          if (!byKey.has(runKey)) addedNewRun = true;
          const runCtx = { timeoutSeconds: run.timeoutSeconds ?? card.timeoutSeconds, errorDetail: run.errorDetail };
          const reason = blockedReasonDisplay(run.reasonCode, run.reasonZh, runCtx) || "执行未通过";
          const handoff = nextRun && nextRun.role
            ? `，已转交 ${humanRoleName(nextRun.role)} ${nextRun.kind === "rescue" ? "兜底接手" : "接手重试"}`
            : "";
          upsertPoolEvent(runKey, {
            kind: "worker-report",
            roleId: run.role,
            roleName: humanRoleName(run.role),
            executionMode: "cli",
            tone: "blocked",
            badgeText: `${run.kind === "rescue" ? "兜底" : `第 ${run.attempt || i + 1} 轮`}未通过 · ${cardId}`,
            summaryText: `「${cardTitle}」${reason}${handoff}。`,
            timeText: formatShortTime(run.endedAt || run.startedAt || snapshot.snapshotAt),
            liveProgress: null,
            canDiff: false,
          });
        }
      }

      const lastRun = runs[runs.length - 1] || null;
      const cardKey = `pool-card:${cardId}`;
      const roleId = card.assignedRole || lastRun?.role || "";
      if (!roleId) {
        removePoolEvent(cardKey);
        continue;
      }

      if (card.status === "executing" || card.status === "rescuing" || card.status === "verifying") {
        const isAdvising = String(card.liveProgress?.phase || "").trim().toLowerCase() === "advising";
        const badgePrefix = isAdvising
          ? "顾问会诊"
          : (card.status === "rescuing" ? "兜底执行中" : (card.status === "verifying" ? "验收中" : "执行中"));
        upsertPoolEvent(cardKey, {
          kind: "worker-report",
          roleId,
          roleName: humanRoleName(roleId),
          executionMode: "cli",
          tone: "executing",
          badgeText: `${badgePrefix} · ${cardId}`,
          summaryText: isAdvising
            ? `只读顾问会诊「${cardTitle}」`
            : (card.status === "verifying" ? `正在验收「${cardTitle}」` : `正在推进「${cardTitle}」`),
          liveProgress: card.liveProgress || null,
          timeText: formatShortTime(card.startedAt || card.claimedAt || snapshot.snapshotAt),
          canDiff: false,
        }, { moveToEnd: addedNewRun });
      } else if (card.status === "passed" || card.status === "rescued_passed") {
        const delivery = card.delivery && typeof card.delivery === "object" ? card.delivery : {};
        const taskArtifactType = String(snapshot.task?.artifactType || delivery.artifactType || liveTask?.artifactType || "code").trim().toLowerCase();
        const isNonCode = Boolean(taskArtifactType && taskArtifactType !== "code");
        const files = Array.isArray(delivery.changedFiles)
          ? delivery.changedFiles.slice(0, 6).map((p) => {
            const pathStr = String(p || "");
            const parts = pathStr.split("/");
            return { path: pathStr, label: parts[parts.length - 1] || pathStr };
          }).filter((f) => f.path)
          : [];
        const diffStatsText = formatDeliveryDiffStats(delivery);
        const verifyPassed = Number(delivery.verifyPassedCount || 0);
        const advisorInfo = delivery.advisorConsult && typeof delivery.advisorConsult === "object" ? delivery.advisorConsult : null;
        const advisorTag = advisorInfo?.rescued && advisorInfo.role
          ? ` · 顾问会诊(${humanRoleName(advisorInfo.role)})`
          : "";
        const isAcceptedTask = Boolean(
          taskAcceptance?.historicalAccepted
          || snapshot?.task?.status === "accepted"
          || liveTask?.confirmedTerminal === "done"
          || liveTask?.status === "done"
        );
        const checkText = isNonCode
          ? (isAcceptedTask ? "产物已验收" : "产物已交回 · 待按类型验收")
          : (verifyPassed > 0 ? `验证通过 (${verifyPassed} 项)` : "封存核验通过") + advisorTag;
        const citations = typeof card.commitSha === "string" && card.commitSha.length >= 7
          ? [card.commitSha.slice(0, 8)]
          : [];
        const deliverySummary = typeof delivery.deliverySummary === "string" ? delivery.deliverySummary.trim() : "";
        const curAttempt = Number(card.attempt || 0);
        const prevCard = byKey.get(cardKey);
        const prevMatchesAttempt = Boolean(
          prevCard && prevCard.kind === "conclusion"
          && (!curAttempt || !prevCard.attempt || Number(prevCard.attempt) === curAttempt)
          && (!roleId || !prevCard.roleId || prevCard.roleId === roleId)
        );
        const prevSummary = (prevMatchesAttempt && typeof prevCard.summaryText === "string"
          && !isGenericConclusionSummary(prevCard.summaryText))
          ? prevCard.summaryText
          : "";
        const upgraded = Boolean(addedNewRun || (prevCard && prevCard.kind !== "conclusion") || (prevCard && !prevMatchesAttempt));
        const canOpenRoleDiff = !isNonCode && roleId !== leadRole && (passedCountByRole.get(roleId) || 0) <= 1;
        upsertPoolEvent(cardKey, {
          kind: "conclusion",
          cardId,
          attempt: curAttempt,
          roleId,
          roleName: humanRoleName(roleId),
          badgeText: `${card.status === "rescued_passed" ? "兜底交付" : "已交付"} · ${cardId}`,
          cardTitle: `完成「${cardTitle}」`,
          summaryText: deliverySummary || prevSummary || (isNonCode ? "已完成产物交回" : "已完成改动并通过封存核验"),
          files,
          diffStatsText,
          checkText,
          checkPassed: true,
          modelLabel: typeof delivery.actualModel === "string" ? delivery.actualModel : (prevMatchesAttempt ? (prevCard?.modelLabel || "") : ""),
          citations,
          timeText: formatShortTime(card.endedAt || snapshot.snapshotAt),
          canDiff: canOpenRoleDiff,
        }, { moveToEnd: upgraded });
      } else if (card.status === "blocked_non_retryable" || card.status === "failed_exhausted" || card.status === "rescue_failed") {
        const reason = blockedReasonDisplay(card.reasonCode, card.reasonZh, card) || "需要处理";
        upsertPoolEvent(cardKey, {
          kind: "worker-report",
          roleId,
          roleName: humanRoleName(roleId),
          executionMode: "cli",
          tone: "blocked",
          badgeText: `${card.status === "rescue_failed" ? "兜底受阻" : "已受阻"} · ${cardId}`,
          summaryText: `「${cardTitle}」受阻：${reason}`,
          liveProgress: null,
          timeText: formatShortTime(card.endedAt || card.startedAt || snapshot.snapshotAt),
          canDiff: false,
        }, { moveToEnd: addedNewRun });
      } else {
        // Card transitioned back to queued (retry backoff) -> remove stale executing bubble.
        removePoolEvent(cardKey);
      }
    }

    const leadKey = `pool-lead:${snapshot.task.id}`;
    const stageLabel = String(snapshot.task?.stage?.label || "");
    const taskClosedWithoutAcceptance = stageLabel === "已取消" || stageLabel === "工单已结束 · 未验收";
    if (!taskAcceptance?.historicalAccepted) {
      const counts = pool?.counts || {};
      const total = Number(counts.total || cards.length || 0);
      const green = Number(counts.green || 0);
      const running = Number(counts.running || 0);
      const unclaimed = Number(counts.unclaimed || 0);
      const red = Number(counts.red || 0);
      const leadSummary = taskClosedWithoutAcceptance
        ? `本轮任务已结束（${stageLabel}，${green} 绿${red ? ` / ${red} 红` : ""}）。`
        : pool?.terminal
          ? (green > 0
            ? `本轮 ${total} 张卡片已收尾（${green} 绿${red ? ` / ${red} 红` : ""}），待确认最终验收。`
            : `本轮 ${total} 张卡片已结束，无绿灯交付（${red} 红）。`)
          : `正在统筹 ${total} 张卡片：已绿灯交付 ${green} 张，执行中 ${running} 张${unclaimed ? `，待领 ${unclaimed} 张` : ""}${red ? `，受阻 ${red} 张` : ""}。`;
      upsertPoolEvent(leadKey, {
        kind: "worker-report",
        roleId: leadRole,
        roleName: humanRoleName(leadRole),
        executionMode: "cli",
        tone: taskClosedWithoutAcceptance ? "blocked" : (pool?.terminal ? (green > 0 ? "returned" : "blocked") : "executing"),
        badgeText: `主控统筹 · ${green}/${total} 绿灯`,
        summaryText: leadSummary,
        isSystemSummary: true,
        liveProgress: null,
        timeText: formatShortTime(snapshot.snapshotAt),
        canDiff: false,
      }, { moveToEnd: true });
    } else {
      removePoolEvent(leadKey);
    }
  }

  function findActiveProject() {
    return projects.find((p) => p.id === activeProjectId)
      || projects.find((p) => !p.folderDeleted && !p.archived)
      || projects[0];
  }

  function findActiveTask() {
    const proj = findActiveProject();
    return proj?.tasks.find((t) => t.id === activeTaskId) || proj?.tasks[0] || null;
  }

  function resolveTaskRef(task) {
    if (!task) return "";
    if (typeof task.liveTaskId === "string" && task.liveTaskId) return task.liveTaskId;
    if (typeof task.taskRef === "string" && task.taskRef) return task.taskRef;
    if (task.kind === "live" && shownTask) return shownTask;
    return "";
  }

  function isServerBackedTask(task) {
    if (!task) return false;
    const ref = resolveTaskRef(task);
    const reqId = typeof task.requestId === "string" ? task.requestId : "";
    const hasSubmittedReq = /^start-[a-f0-9]{32}$/.test(reqId)
      && (Boolean(task._hasSubmittedDraft) || requests.has(reqId) || task.cliStartState === "pending");
    return /^TASK-[A-F0-9]{8}$/.test(ref) || /^start-[a-f0-9]{32}$/.test(ref)
      || hasSubmittedReq || task.kind === "live" || serverTaskStates.has(ref);
  }

  function taskOwnerProjectId(task) {
    if (!task) return "";
    const owner = projects.find((p) => p.tasks.includes(task));
    return owner?.id || (typeof task.projectId === "string" ? task.projectId : "");
  }

  function authoritativeTaskProjectId(task, snapshot = null) {
    const ref = resolveTaskRef(task);
    const snapTask = snapshot?.task || null;
    if (snapTask && (!ref || snapTask.id === ref)) {
      const snapPid = typeof snapTask.projectId === "string" ? snapTask.projectId.trim() : "";
      if (snapPid) return snapPid;
    }
    const srvPid = typeof task?._serverProjectId === "string" ? task._serverProjectId.trim() : "";
    if (srvPid) return srvPid;
    if (ref) {
      const st = serverTaskStates.get(ref) || serverTaskStates.get("live:" + ref);
      const stPid = typeof st?.project_id === "string" ? st.project_id.trim() : "";
      if (stPid) return stPid;
    }
    return taskOwnerProjectId(task) || activeProjectId || "";
  }

  function isCurrentlyViewing(projId, taskId, taskRef = "") {
    if (activeProjectId !== projId) return false;
    const cur = findActiveTask();
    if (!cur || cur.id !== taskId) return false;
    if (taskRef && resolveTaskRef(cur) !== taskRef) return false;
    return true;
  }

  function isReadOnlyTask(task = findActiveTask()) {
    const proj = (task && projects.find((p) => p.tasks?.includes(task)))
      || (task?.projectId ? projects.find((p) => p.id === task.projectId) : null);
    return Boolean(task?.archived || task?.originDeployment || proj?.archived === true);
  }

  function isPrimaryLiveSnapshotTask(task = findActiveTask()) {
    const ref = resolveTaskRef(task);
    const primary = primaryLiveTaskRef || window.SANYUAN_SAMPLE?.task?.id || shownTask;
    return Boolean(task && task.kind === "live" && ref && primary && ref === primary);
  }

  function isActiveLiveSnapshotTask(task = findActiveTask()) {
    if (!task || task.kind !== "live") return false;
    const ref = resolveTaskRef(task);
    if (!ref) return false;
    const primary = primaryLiveTaskRef || window.SANYUAN_SAMPLE?.task?.id || shownTask;
    if (primary && ref === primary) return true;
    return activeLiveTaskRefs.has(ref);
  }

  function canLoadTaskDiff(task = findActiveTask()) {
    if (!task) return false;
    if (isActiveLiveSnapshotTask(task)) return true;
    return /^TASK-[A-F0-9]{8}$/.test(resolveTaskRef(task));
  }

  function taskHasPendingApproval(task, snapshot = null) {
    if (!task || task.archived) return false;
    const ref = resolveTaskRef(task);
    const snapTask = snapshot?.task || null;
    const faState = snapTask?.finalApproval?.state || "";
    const directPendingFinal = faState === "pending" || faState === "pending_human_approval"
      || snapTask?.collectReady === true || snapTask?.status === "ready_to_accept";
    const directPendingStart = snapTask?.status === "pending_approval" || snapTask?.startState === "pending"
      || task.cliStartState === "pending";
    if (directPendingFinal || directPendingStart) return true;
    if (Array.isArray(globalPendingApprovals) && globalPendingApprovals.length > 0) {
      if (ref && globalPendingApprovals.some((item) => item?.taskRef === ref)) return true;
      if (task.requestId && globalPendingApprovals.some((item) => item?.requestId === task.requestId)) return true;
      return false;
    }
    if (!isPrimaryLiveSnapshotTask(task)) return false;
    const live = !isSnapshotStale();
    const pending = (live ? queueCounts?.pending : 0) || 0;
    const snap = snapshot || window.SANYUAN_SAMPLE || {};
    return !classifyTaskAcceptance(snap).historicalAccepted
      && (pending > 0 || (live && snap.stardust?.notification === "pending_approval"));
  }

  function markPostEventSeen(ev) {
    if (!ev || typeof ev !== "object") return;
    if (typeof ev.id === "string" && ev.id) seenPostEventIds.add(ev.id);
    const metaMsgId = ev.meta?.messageId ?? ev.meta?.msgId;
    if (metaMsgId !== undefined && metaMsgId !== null) {
      seenPostEventIds.add("msg:" + String(metaMsgId));
    }
  }

  function findTaskByRef(taskRef, projectId) {
    if (!taskRef) return null;
    for (const proj of projects) {
      if (projectId && proj.id !== projectId) continue;
      const hit = proj.tasks.find((t) => t.liveTaskId === taskRef || t.taskRef === taskRef);
      if (hit) return hit;
    }
    for (const archived of archivedLiveTasks.values()) {
      if (projectId && taskOwnerProjectId(archived) !== projectId) continue;
      if (archived.liveTaskId === taskRef || archived.taskRef === taskRef) return archived;
    }
    return null;
  }

  function applyDiscussionStateToTask(task, incomingState, opts = {}) {
    if (!task || !incomingState || typeof incomingState !== "object") return null;
    if (!task.discussionStates || typeof task.discussionStates !== "object") {
      task.discussionStates = {};
    }
    const rawDiscId = String(opts.discussionId || incomingState.discussionId || task.discussionId || "").trim();
    const discKey = rawDiscId || "_default";
    const inStateSeq = Number.isInteger(opts.stateSeq) && opts.stateSeq > 0
      ? opts.stateSeq
      : (Number.isInteger(incomingState.stateSeq) && incomingState.stateSeq > 0 ? incomingState.stateSeq : 0);
    const inEventSeq = Number.isInteger(opts.eventSeq) && opts.eventSeq > 0 ? opts.eventSeq : 0;
    const prev = task.discussionStates[discKey] || null;
    if (prev) {
      if (prev.stateSeq > 0 && inStateSeq > 0 && inStateSeq < prev.stateSeq) return prev;
      if (prev.stateSeq > 0 && inStateSeq === 0 && !opts.optimistic) return prev;
      if (prev.stateSeq === 0 && inStateSeq === 0 && prev.eventSeq > 0 && inEventSeq > 0 && inEventSeq < prev.eventSeq) {
        return prev;
      }
    }
    const sameSeqTie = Boolean(prev && ((inStateSeq > 0 && prev.stateSeq === inStateSeq) || (inStateSeq === 0 && prev.stateSeq === 0)));
    const sameSeqLock = Boolean(sameSeqTie || opts.optimistic);
    const mergedConstraints = [...(Array.isArray(prev?.constraints) ? prev.constraints : [])];
    for (const rawC of (Array.isArray(incomingState.constraints) ? incomingState.constraints : [])) {
      if (typeof rawC === "string" && rawC.trim() && !mergedConstraints.includes(rawC.trim()) && mergedConstraints.length < 24) {
        mergedConstraints.push(rawC.trim());
      }
    }
    const nextState = {
      dispatchLocked: sameSeqLock
        ? Boolean(prev?.dispatchLocked || incomingState.dispatchLocked)
        : Boolean(incomingState.dispatchLocked),
      constraints: mergedConstraints.length
        ? mergedConstraints
        : (Array.isArray(incomingState.constraints) ? [...incomingState.constraints] : []),
      pinnedGoal: String(incomingState.pinnedGoal || prev?.pinnedGoal || "").slice(0, 120),
      discussionId: rawDiscId,
      stateSeq: Math.max(inStateSeq, prev?.stateSeq || 0),
      eventSeq: Math.max(inEventSeq, prev?.eventSeq || 0),
    };
    task.discussionStates[discKey] = nextState;
    if (rawDiscId && !task.discussionId) task.discussionId = rawDiscId;
    if (!task.discussionId || discKey === "_default" || discKey === task.discussionId) {
      task.discussionState = nextState;
    }
    return nextState;
  }

  function ingestChatRecord(task, rec) {
    if (!task || !rec || typeof rec !== "object") return false;
    if (rec.msg_kind === "user_followup" && rec.meta?.source === "cli_agent" && Number.isInteger(rec.id)) {
      if (rec.meta.cliPlan?.plan && typeof rec.meta.cliPlan.plan === "object") task.cliPlan = rec.meta.cliPlan;
      if (task.events.some((event) => event.cliMessageId === rec.id)) return false;
      task.events.push({
        kind: "user", text: String(rec.body || ""), timeText: formatShortTime(rec.created_at),
        localNote: true, cliAgent: true, cliMessageId: rec.id,
      });
      return true;
    }
    const recId = rec.id || (rec.seq !== undefined ? `seq-${rec.seq}` : "");
    if (typeof rec.id === "string" && seenPostEventIds.has(rec.id)) return false;
    const rawMeta = rec.meta && typeof rec.meta === "object" ? rec.meta : {};
    const metaMsgId = rawMeta.messageId ?? rawMeta.msgId;
    const recKindHint = rec.kind || rec.msg_kind || "";
    const isFollowupRec = recKindHint === "user_followup" || recKindHint === "user";
    const rowMsgId = rec.messageId ?? (Number.isInteger(rec.id) ? rec.id : null);
    const matchedMsgId = (metaMsgId !== undefined && metaMsgId !== null) ? metaMsgId : rowMsgId;
    if (isFollowupRec && matchedMsgId !== null && seenPostEventIds.has("msg:" + String(matchedMsgId))) {
      // Authoritative GET /messages row carries untruncated body (fixes 400-char SSE preview truncation)
      // AND authoritative deliveryState transitions (queued -> delivered / undelivered / requeued).
      const incomingText = String(rec.text ?? rec.body ?? "").trim();
      const incomingState = String(rec.deliveryState || rec.delivery_state || rawMeta.deliveryState || "").trim().toLowerCase();
      const incomingReason = String(rec.deliveryReason || rec.delivery_reason || rawMeta.deliveryReason || "").trim();
      const incomingDeliveredAt = rec.deliveredAt || rec.delivered_at || "";
      const incomingRecipient = String(rec.recipientRole || rec.recipient_role || rawMeta.recipientRole || "").trim().toLowerCase();
      const isValidState = ["delivered", "undelivered", "queued", "local_note"].includes(incomingState);
      let updated = false;
      const keyStr = String(matchedMsgId);
      for (const ev of task.events) {
        if (!ev || ev.kind !== "user" || String(ev.messageId ?? "") !== keyStr) continue;
        if (incomingText && incomingText.length > String(ev.text || "").length) {
          ev.text = incomingText;
          updated = true;
        }
        if (incomingRecipient && !ev.recipientRole) {
          ev.recipientRole = incomingRecipient;
          updated = true;
        }
        if (isValidState && ev.deliveryState !== incomingState) {
          // Do not regress a confirmed SSE-delivered/undelivered receipt back to stale queued unless authoritative GET /messages explicitly carries requeued reason.
          const isStaleQueuedReplay = incomingState === "queued"
            && (ev.deliveryState === "delivered" || ev.deliveryState === "undelivered")
            && incomingReason !== "requeued_after_launch_failure";
          if (!isStaleQueuedReplay) {
            ev.deliveryState = incomingState;
            ev.localNote = incomingState === "local_note";
            if (incomingReason) ev.deliveryReason = incomingReason;
            if (incomingDeliveredAt) ev.deliveredAt = incomingDeliveredAt;
            updated = true;
          }
        } else if (incomingReason && incomingReason !== ev.deliveryReason && ev.deliveryState === incomingState) {
          ev.deliveryReason = incomingReason;
          updated = true;
        }
      }
      return updated;
    }
    const taskScope = resolveTaskRef(task) || task.id;
    const dedupeKey = recId ? `${task.id}::${taskScope}::${recId}` : "";
    if (dedupeKey && seenChatEventIds.has(dedupeKey)) return false;
    if (dedupeKey) seenChatEventIds.add(dedupeKey);

    const kind = rec.kind || rec.msg_kind || "worker_progress";
    const sender = rec.senderRole || rec.sender_role || "lead";
    const text = String(rec.text ?? rec.body ?? "").trim();
    const title = String(rec.title || "").trim();
    const meta = rawMeta;
    if (isFollowupRec) {
      if (metaMsgId !== undefined && metaMsgId !== null) seenPostEventIds.add("msg:" + String(metaMsgId));
      if (rowMsgId !== null) seenPostEventIds.add("msg:" + String(rowMsgId));
    }
    const timeText = formatShortTime(rec.ts || rec.created_at || rec.createdAt);

    if (kind === "mention_delivered") {
      const targetMsgId = meta.messageId ?? meta.msgId;
      const deliveredAt = meta.deliveredAt || rec.ts || "";
      if (targetMsgId !== undefined && targetMsgId !== null) {
        const keyStr = String(targetMsgId);
        task._deliveredMentions = task._deliveredMentions || {};
        task._deliveredMentions[keyStr] = { deliveredAt };
        task._settledMentions = task._settledMentions || {};
        task._settledMentions[keyStr] = { state: "delivered", reason: "delivered_at_safe_boundary", deliveredAt };
        for (const ev of task.events) {
          if (ev && ev.kind === "user" && String(ev.messageId ?? "") === keyStr) {
            ev.deliveryState = "delivered";
            ev.deliveryReason = "delivered_at_safe_boundary";
            ev.deliveredAt = deliveredAt;
          }
        }
      }
      task.events.push({
        kind: "system-event",
        collapsibleSystem: true,
        foldId: `mention:${targetMsgId || recId}`,
        text: text || `@${meta.recipientRole || sender} 已接收定向消息`,
        timeText,
      });
      return true;
    }

    if (kind === "mention_undelivered") {
      const targetMsgId = meta.messageId ?? meta.msgId;
      const reason = String(meta.deliveryReason || "no_remaining_turn_for_role").trim();
      if (targetMsgId !== undefined && targetMsgId !== null) {
        const keyStr = String(targetMsgId);
        task._settledMentions = task._settledMentions || {};
        task._settledMentions[keyStr] = { state: "undelivered", reason, deliveredAt: "" };
        for (const ev of task.events) {
          if (ev && ev.kind === "user" && String(ev.messageId ?? "") === keyStr) {
            ev.deliveryState = "undelivered";
            ev.deliveryReason = reason;
          }
        }
      }
      task.events.push({
        kind: "system-event",
        collapsibleSystem: true,
        foldId: `mention-undeliv:${targetMsgId || recId}`,
        text: text || `@${meta.recipientRole || sender} 定向消息未送达（${reason}）`,
        timeText,
      });
      return true;
    }

    if (kind === "decision_confirmed") {
      const decId = String(meta.decisionId || "").trim();
      const decVer = Number.isInteger(meta.issueVersion) ? meta.issueVersion : 0;
      const decDedupeKey = decId && decVer ? `${task.id}::${taskScope}::dec_conf::${decId}::${decVer}` : "";
      if (decDedupeKey && seenChatEventIds.has(decDedupeKey)) return false;
      if (decDedupeKey) seenChatEventIds.add(decDedupeKey);

      if (decVer > (task.issueVersion || 1)) {
        task.issueVersion = decVer;
        const prefix = `${task.id}::`;
        for (const [k, v] of [...decisionPreviewByKey.entries()]) {
          if (k.startsWith(prefix) && (!v || typeof v !== "object" || v.issueVersion !== decVer)) {
            decisionPreviewByKey.delete(k);
          }
        }
      }
      if (decId && Array.isArray(task.decisions)) {
        for (const d of task.decisions) {
          if (d && String(d.decisionId || "") === decId) {
            d.status = "confirmed";
            d.selectedOption = String(meta.selectedOption || d.selectedOption || "");
          } else if (d && d.status === "pending" && decVer > (d.issueVersion || 0)) {
            d.issueVersion = decVer;
          }
        }
        decisionPreviewByKey.delete(`${task.id}::${decId}`);
      }
      task.brief = null;
      task.events.push({
        kind: "lead-summary",
        actionKind: "approval-receipt",
        approved: true,
        statusLabel: `已拍板 · v${decVer || task.issueVersion || 1}`,
        text: text || `已确认决定 ${decId}：${meta.selectedOption || ""}`,
      });
      return true;
    }

    if (kind === "user_followup" || kind === "user") {
      if (!text) return false;
      const recipientRole = String(rec.recipientRole || rec.recipient_role || meta.recipientRole || "").trim().toLowerCase();
      const rawDeliveryState = String(rec.deliveryState || rec.delivery_state || meta.deliveryState || "").trim().toLowerCase();
      const messageId = rec.messageId ?? meta.messageId ?? meta.msgId ?? (Number.isInteger(rec.id) ? rec.id : null);
      const earlySettled = (messageId !== null && task._settledMentions)
        ? task._settledMentions[String(messageId)]
        : ((messageId !== null && task._deliveredMentions && task._deliveredMentions[String(messageId)])
          ? { state: "delivered", reason: "delivered_at_safe_boundary", deliveredAt: task._deliveredMentions[String(messageId)].deliveredAt || "" }
          : null);
      let deliveryState = ["delivered", "queued", "undelivered", "local_note"].includes(rawDeliveryState)
        ? rawDeliveryState
        : ((meta.deliveryMode === "local_workbench_note" || meta.deliveredToHosts === false || kind === "user_followup") ? "local_note" : "");
      let deliveryReason = String(rec.deliveryReason || rec.delivery_reason || meta.deliveryReason || "").trim();
      let deliveredAt = rec.deliveredAt || rec.delivered_at || "";
      if (earlySettled && deliveryState !== earlySettled.state) {
        deliveryState = earlySettled.state;
        deliveryReason = earlySettled.reason || deliveryReason;
        deliveredAt = earlySettled.deliveredAt || deliveredAt;
      }
      const localNote = deliveryState === "local_note";
      const replyToId = rec.replyToId ?? rec.reply_to_id ?? meta.replyToId ?? null;
      task.events.push({
        kind: "user",
        text,
        timeText,
        localNote,
        cliAgent: meta.source === "cli_agent",
        messageId,
        recipientRole,
        replyToId,
        deliveryState,
        deliveryReason,
        deliveredAt,
        sourceKind: String(rec.sourceKind || rec.source_kind || meta.sourceKind || "user"),
      });
      return true;
    }

    if (kind === "lead_thinking") {
      const steps = Array.isArray(meta.steps) && meta.steps.length
        ? meta.steps.map((s) => String(s))
        : (text ? text.split("\n").filter(Boolean) : []);
      task.events.push({
        kind: "lead-thinking",
        done: true,
        headline: title || meta.headline || "主控已拆解需求",
        steps,
        open: false,
      });
      return true;
    }

    if (kind === "lead_plan" || kind === "dispatch") {
      const plan = {};
      if (meta.plan && typeof meta.plan === "object") {
        Object.assign(plan, meta.plan);
      } else if (Array.isArray(meta.subtasks)) {
        for (const sub of meta.subtasks) {
          if (sub?.role && sub?.deliverable) plan[sub.role] = sub.deliverable;
        }
      }
      if (!Object.keys(plan).length && text) plan.codex = text;
      const subtaskStates = Object.fromEntries(Object.keys(plan).map((r) => [r, "backlog"]));
      const evObj = {
        kind: "routing",
        draft: { title: meta.title || title || task.title || "协作任务", plan },
        state: meta.state || "committed",
        subtaskStates,
        quotaNotes: meta.quotaNotes || {},
      };
      task.events.push(evObj);
      task._routingEvent = evObj;
      return true;
    }

    if (kind === "lead_summary") {
      if (meta.subkind === "lead_discuss_state") {
        const evDiscId = String(meta.discussionId || meta.discussionState?.discussionId || task.discussionId || "").trim();
        const evStateSeq = Number.isInteger(meta.stateSeq) && meta.stateSeq > 0
          ? meta.stateSeq
          : (Number.isInteger(meta.discussionState?.stateSeq) && meta.discussionState.stateSeq > 0 ? meta.discussionState.stateSeq : 0);
        const evSeq = Number.isInteger(rec.seq) && rec.seq > 0 ? rec.seq : 0;
        if (meta.discussionState && typeof meta.discussionState === "object") {
          applyDiscussionStateToTask(task, meta.discussionState, {
            discussionId: evDiscId,
            stateSeq: evStateSeq,
            eventSeq: evSeq,
          });
          return true;
        }
        return false;
      }
      if (meta.subkind === "lead_discuss") {
        const suggested = Array.isArray(meta.suggestedRoles) ? [...meta.suggestedRoles] : [];
        const evDiscId = String(meta.discussionId || meta.discussionState?.discussionId || task.discussionId || "").trim();
        const evStateSeq = Number.isInteger(meta.stateSeq) && meta.stateSeq > 0
          ? meta.stateSeq
          : (Number.isInteger(meta.discussionState?.stateSeq) && meta.discussionState.stateSeq > 0 ? meta.discussionState.stateSeq : 0);
        const evSeq = Number.isInteger(rec.seq) && rec.seq > 0 ? rec.seq : 0;
        let syncedState = null;
        if (meta.discussionState && typeof meta.discussionState === "object") {
          syncedState = applyDiscussionStateToTask(task, meta.discussionState, {
            discussionId: evDiscId,
            stateSeq: evStateSeq,
            eventSeq: evSeq,
          });
        }
        const isStaleEvent = Boolean(
          evStateSeq > 0
          && syncedState
          && Number.isInteger(syncedState.stateSeq)
          && syncedState.stateSeq > evStateSeq
        );
        const isLockedEvent = Boolean(syncedState?.dispatchLocked || meta.discussionState?.dispatchLocked);
        const userPromptText = typeof meta.userPrompt === "string" ? sanitizeTurnText(meta.userPrompt, 2400) : "";
        const recEventId = String(rec.id || rec.event_id || "").trim();
        const replacesEventId = typeof meta.replacesEventId === "string" ? meta.replacesEventId.trim() : "";
        const finalizedDiscussEv = {
          kind: "lead-discuss",
          eventId: recEventId,
          reply: text,
          thinking: typeof meta.thinking === "string" ? meta.thinking : "",
          retryPrompt: userPromptText,
          source: meta.source || "rules_fallback",
          controllerUsed: meta.controllerUsed || "rules",
          leadRole: meta.leadRole || meta.bakeoffDraft?.leadRole || "codex",
          mode: meta.mode || "discuss",
          title: meta.title || "",
          discussionId: evDiscId,
          stateSeq: evStateSeq,
          suggestedRoles: suggested,
          selectedRoles: [...suggested],
          userCustomizedRoles: false,
          bakeoffSuggested: Boolean(meta.bakeoffSuggested) && !isLockedEvent && !isStaleEvent,
          readyToDispatch: Boolean(meta.readyToDispatch) && !isLockedEvent && !isStaleEvent,
          discussionState: meta.discussionState || syncedState || null,
          warnings: Array.isArray(meta.warnings) ? meta.warnings : [],
          bakeoffDraft: (isLockedEvent || isStaleEvent) ? null : (meta.bakeoffDraft || null),
          dispatchDraft: (isLockedEvent || isStaleEvent) ? null : (meta.dispatchDraft || null),
        };
        const streamIdx = task.events.findIndex(
          (item) => item && item.kind === "lead-discuss" && item.streaming
            && item.stateSeq > 0 && evStateSeq > 0 && item.stateSeq === evStateSeq
            && (!evDiscId || !item.discussionId || item.discussionId === evDiscId)
        );
        if (streamIdx >= 0) {
          const prevStream = task.events[streamIdx];
          if (!finalizedDiscussEv.thinking && typeof prevStream.thinking === "string" && prevStream.thinking) {
            finalizedDiscussEv.thinking = prevStream.thinking;
          }
          finalizedDiscussEv.thinkingOpen = Boolean(prevStream.userToggledThinking && prevStream.thinkingOpen);
          finalizedDiscussEv.retryPrompt = prevStream.retryPrompt || userPromptText;
          task.events.splice(streamIdx, 1, finalizedDiscussEv);
        } else {
          if (!Array.isArray(task.draftTurns)) task.draftTurns = [];
          let replacedIdx = -1;
          if (replacesEventId) {
            replacedIdx = task.events.findIndex(
              (item) => item && item.kind === "lead-discuss" && item.eventId === replacesEventId
            );
          }
          if (replacedIdx >= 0) {
            task.events.splice(replacedIdx, 1, finalizedDiscussEv);
          } else {
            if (userPromptText) {
              const lastEv = task.events[task.events.length - 1];
              const samePrevUser = lastEv && lastEv.kind === "user" && sanitizeTurnText(lastEv.text || "", 2400) === userPromptText;
              if (!samePrevUser) {
                task.events.push({ kind: "user", text: userPromptText, timeText });
              }
              const lastTurn = task.draftTurns[task.draftTurns.length - 1];
              if (!lastTurn || lastTurn.role !== "user" || sanitizeTurnText(lastTurn.content || "", 2400) !== userPromptText) {
                task.draftTurns.push({ role: "user", content: userPromptText });
              }
            }
            task.events.push(finalizedDiscussEv);
          }
          if (finalizedDiscussEv.source !== "rules_fallback" && finalizedDiscussEv.reply) {
            const cleanReply = sanitizeTurnText(finalizedDiscussEv.reply, 2400);
            const lastTurn = task.draftTurns[task.draftTurns.length - 1];
            if (cleanReply && (!lastTurn || lastTurn.role !== "assistant" || sanitizeTurnText(lastTurn.content || "", 2400) !== cleanReply)) {
              task.draftTurns.push({ role: "assistant", content: cleanReply });
            }
          }
          if (task.title === "新任务" && finalizedDiscussEv.title) {
            task.title = finalizedDiscussEv.title;
          }
        }
        return true;
      }
      if (meta.subkind === "bakeoff_summary") {
        task.events.push({
          kind: "bakeoff-summary",
          taskRef: meta.taskRef || "",
          summary: text,
          source: meta.source || "rules_fallback",
          controllerUsed: meta.controllerUsed || "rules",
          participants: Array.isArray(meta.participants) ? meta.participants : [],
          recommendation: meta.recommendation || "",
          recommendedRole: meta.recommendedRole || "",
          comparison: Array.isArray(meta.comparison) ? meta.comparison : [],
          warnings: Array.isArray(meta.warnings) ? meta.warnings : [],
        });
        return true;
      }
      const blocksRelease = meta.blocksRelease === true || meta.verdict === "blocker";
      const targetTaskRef = resolveTaskRef(task);
      const verdictTaskRef = typeof meta.taskRef === "string" && meta.taskRef ? meta.taskRef : targetTaskRef;
      if (meta.verdict && (!verdictTaskRef || !targetTaskRef || verdictTaskRef === targetTaskRef)) {
        task.reviewResult = {
          mode: meta.mode || "committee",
          taskRef: verdictTaskRef,
          verdict: meta.verdict,
          blocksRelease,
          reviewSource: meta.reviewSource || "",
          advisoryOnly: meta.advisoryOnly === true || meta.reviewSource === "snapshot_state_rules",
          independentReview: meta.independentReview === true || (meta.independentReview !== false && Boolean(meta.reviewSource) && meta.reviewSource !== "snapshot_state_rules"),
          summary: text,
          findings: Array.isArray(meta.findings) ? meta.findings : [],
          reviewers: Array.isArray(meta.reviewers) ? meta.reviewers : [],
        };
        if (findActiveTask() === task) renderReviewResults();
      }
      task.events.push({
        kind: "lead-summary",
        text: text || (blocksRelease ? "发现阻断项，请核查后决定是否继续。" : "阶段汇总已就绪，待你确认。"),
        actionKind: blocksRelease ? "blocker" : "confirm",
        verdict: meta.verdict || "",
        blocksRelease,
        advisoryOnly: meta.advisoryOnly === true || meta.reviewSource === "snapshot_state_rules",
      });
      return true;
    }

    if (kind === "review_committee" || kind === "review_blocked") {
      const blocksRelease = kind === "review_blocked" || meta.blocksRelease === true || meta.verdict === "blocker";
      const isReplayed = rec._replayed === true || rec.replayed === true || meta._replayed === true;
      const targetTaskRef = resolveTaskRef(task);
      const verdictTaskRef = typeof meta.taskRef === "string" && meta.taskRef ? meta.taskRef : targetTaskRef;
      const expectedSnapTaskId = verdictTaskRef || targetTaskRef;
      const rawSnapObj = getEffectiveSnapshot(task).snapshot || null;
      const rawSnapTask = rawSnapObj?.task || null;
      const rawSnapTaskId = String(rawSnapTask?.id || rawSnapTask?.taskRef || rawSnapTask?.taskId || "");
      // ONLY compare against a cached snapshot whose task ID matches the event target!
      // Never compare a secondary uncached task against another primary task's fallback snapshot.
      const snapMatchesTarget = Boolean(rawSnapTask && expectedSnapTaskId && rawSnapTaskId === expectedSnapTaskId);
      const effSnapObj = snapMatchesTarget ? rawSnapObj : null;
      const effSnapTask = snapMatchesTarget ? rawSnapTask : null;
      const hasAuthoritativeFp = Boolean(effSnapTask && Object.prototype.hasOwnProperty.call(effSnapTask, "diffFingerprint"));
      const curSnapFp = hasAuthoritativeFp ? String(effSnapTask.diffFingerprint || "") : "";
      const evFp = String(meta.diffFingerprint || "");
      const evSeq = Number(meta.reviewSeq || rec.seq || 0);
      const snapSeq = Number(effSnapTask?.eventSeq || 0);
      const evTs = Date.parse(String(meta.createdAt || rec.ts || "")) || 0;
      const rawSnapAt = effSnapTask?.updatedAt || effSnapObj?.snapshotAt;
      const snapTs = typeof rawSnapAt === "number"
        ? (rawSnapAt >= 1e12 ? rawSnapAt : 0)
        : (Date.parse(String(rawSnapAt || "")) || 0);
      const evRevId = String(meta.reviewId || "");
      const snapStatus = String(effSnapTask?.status || "").toLowerCase();

      // Determine relative freshness between this live event and the cached snapshot:
      // - When both have authoritative SQLite eventSeq watermarks, evSeq > snapSeq proves the event
      //   is strictly newer than the cached pre-handback snapshot (e.g. cached diffFingerprint="").
      // - Conversely snapSeq >= evSeq proves the cached snapshot (including post-rework diffFingerprint="")
      //   is at least as new as the event, so any mismatch is definitively stale!
      // - When watermarks are absent and cached diffFingerprint is "", treat as ambiguous until
      //   readback confirms server truth (never blindly resurrect or alert on a delayed old event).
      const hasSeqWatermark = snapSeq > 0 && evSeq > 0;
      const eventNewerThanSnap = hasSeqWatermark
        ? (evSeq > snapSeq)
        : Boolean(snapTs > 0 && evTs > 0 && evTs > snapTs);
      const snapAtLeastEvent = hasSeqWatermark
        ? (snapSeq >= evSeq)
        : Boolean(snapTs > 0 && evTs > 0 && snapTs >= evTs);
      const ambiguousEmptySnap = Boolean(
        hasAuthoritativeFp && !curSnapFp && evFp && !eventNewerThanSnap && !snapAtLeastEvent,
      );
      const isFpMismatch = Boolean(
        hasAuthoritativeFp && evFp && curSnapFp !== evFp && !eventNewerThanSnap
        && (Boolean(curSnapFp) || snapAtLeastEvent),
      );
      let isSupersededEv = Boolean(
        snapStatus === "accepted" || snapStatus === "cancelled" || task.status === "done" || task.status === "cancelled",
      );
      if (!isSupersededEv) {
        const authRev = (effSnapTask && Object.prototype.hasOwnProperty.call(effSnapTask, "reviewResult"))
          ? effSnapTask.reviewResult
          : undefined;
        if (snapAtLeastEvent && authRev === null && hasAuthoritativeFp && !curSnapFp) {
          isSupersededEv = true;
        }
        const compareRevs = [];
        if (task.reviewResult && typeof task.reviewResult === "object" && task.reviewResult.stale !== true) {
          compareRevs.push({ rev: task.reviewResult, fromSnap: false });
        }
        if (authRev && typeof authRev === "object" && authRev.stale !== true && !eventNewerThanSnap) {
          compareRevs.push({ rev: authRev, fromSnap: true });
        }
        for (const { rev: refRev, fromSnap } of compareRevs) {
          const refSeq = Number(refRev.reviewSeq || 0);
          const refTs = Date.parse(String(refRev.createdAt || "")) || 0;
          const refId = String(refRev.reviewId || "");
          if (evSeq > 0 && refSeq > 0) {
            if (evSeq < refSeq) {
              isSupersededEv = true;
              break;
            }
          } else if (refTs > 0 && evTs > 0 && evTs < refTs) {
            isSupersededEv = true;
            break;
          } else if (fromSnap && refId && evRevId && refId !== evRevId && evSeq === 0 && refSeq === 0 && (!evTs || (refTs > 0 && evTs <= refTs))) {
            isSupersededEv = true;
            break;
          }
        }
      }
      const isStaleEv = isFpMismatch || isSupersededEv;
      if (!isReplayed && !isStaleEv && !ambiguousEmptySnap && (!verdictTaskRef || !targetTaskRef || verdictTaskRef === targetTaskRef)) {
        if (meta.verdict || Array.isArray(meta.findings)) {
          task.reviewResult = {
            reviewId: evRevId,
            reviewSeq: evSeq,
            createdAt: String(meta.createdAt || rec.ts || ""),
            mode: meta.mode || "committee",
            taskRef: verdictTaskRef || targetTaskRef,
            verdict: meta.verdict || (blocksRelease ? "blocker" : "concern"),
            blocksRelease,
            reviewSource: meta.reviewSource || "local_readonly_committee",
            triggeredBy: meta.triggeredBy || "manual",
            diffFingerprint: evFp,
            stale: false,
            incomplete: meta.incomplete === true,
            degradedSingleReviewer: meta.degradedSingleReviewer === true,
            blockerCount: Number(meta.blockerCount || 0),
            concernCount: Number(meta.concernCount || 0),
            advisoryOnly: false,
            independentReview: true,
            summary: text || "",
            findings: Array.isArray(meta.findings) ? meta.findings : [],
            reviewers: Array.isArray(meta.reviewers) ? meta.reviewers : [],
          };
          if (findActiveTask() === task) renderReviewResults();
        }
        // Refresh snapshot immediately on live non-stale review_blocked so ready_to_accept / finalApproval action buttons appear without waiting 8s
        if (blocksRelease && verdictTaskRef && effSnapTask?.status !== "ready_to_accept") {
          void loadHistoricalSnapshot(task);
        }
      } else if (!isReplayed && ambiguousEmptySnap && verdictTaskRef && (!targetTaskRef || verdictTaskRef === targetTaskRef)) {
        // Ambiguous pre-handback vs post-rework empty snapshot with no comparable watermark:
        // read back authoritative snapshot before accepting/alerting or dropping.
        void apiJson(`/api/snapshot?task_ref=${encodeURIComponent(verdictTaskRef)}`).then((rb) => {
          const rbTask = rb.ok && rb.data?.snapshot?.task?.id === verdictTaskRef ? rb.data.snapshot.task : null;
          if (!rbTask || findTaskByRef(verdictTaskRef) !== task) return;
          cacheHistoricalSnapshot(verdictTaskRef, rb.data.snapshot);
          const rbRev = rbTask.reviewResult && typeof rbTask.reviewResult === "object" ? rbTask.reviewResult : null;
          if (rbRev && rbRev.stale !== true && String(rbTask.diffFingerprint || "") === String(rbRev.diffFingerprint || "")) {
            task.reviewResult = rbRev;
            if (findActiveTask() === task) renderReviewResults();
            if (blocksRelease && rbRev.blocksRelease === true) {
              maybeSendDesktopNotification(
                `review_blocked:${verdictTaskRef || task.id}:${rbRev.reviewId || rbRev.diffFingerprint || rec.id || ""}`,
                `评审阻断 · ${task.title || verdictTaskRef || "任务"}`,
                rbRev.summary || text || "只读对抗评审发现阻断项，请复核处理。",
                verdictTaskRef || targetTaskRef,
              );
            }
          }
        }).catch(() => {});
      }
      task.events.push({
        kind: "lead-summary",
        text: text || (blocksRelease ? "只读对抗评审发现阻断项，已暂停自动放行。" : "只读对抗评审已完成。"),
        actionKind: blocksRelease ? "blocker" : "confirm",
        verdict: meta.verdict || (blocksRelease ? "blocker" : "pass"),
        blocksRelease,
        stale: isStaleEv,
        advisoryOnly: false,
      });
      if (blocksRelease && !isReplayed && !isStaleEv && !ambiguousEmptySnap) {
        maybeSendDesktopNotification(
          `review_blocked:${verdictTaskRef || task.id}:${evRevId || meta.diffFingerprint || rec.id || ""}`,
          `评审阻断 · ${task.title || verdictTaskRef || "任务"}`,
          text || "只读对抗评审发现阻断项，请复核处理。",
          verdictTaskRef || targetTaskRef,
        );
      }
      return true;
    }

    if (kind === "advisor_consult") {
      const advisorRole = String(meta.advisorRole || sender || "").trim() || "codex";
      task.events.push({
        kind: "worker-report",
        roleId: advisorRole,
        roleName: humanRoleName(advisorRole),
        tone: "executing",
        badgeText: meta.cardId ? `只读顾问会诊 · ${meta.cardId}` : "只读顾问会诊",
        summaryText: text || title || "只读顾问已完成诊断",
        timeText,
        canDiff: false,
      });
      return true;
    }

    const snapLead = getSnapshotLeadRole();
    const roleId = sender === "lead" || sender === "coordinator" ? snapLead : sender;
    const roleName = humanRoleName(roleId);
    const receiptId = String(meta.receiptId || meta.publicRef || rec.receiptId || rec.publicRef || "").trim();
    const toneMap = {
      worker_claimed: ["已领单", "executing", "executing"],
      worker_progress: ["进展更新", "executing", "executing"],
      worker_blocked: ["需要协助", "blocked", "review"],
      worker_handback: ["已交回成果", "returned", "review"],
      status: ["状态更新", "executing", "executing"],
    };
    const [badgeText, tone, col] = toneMap[kind] || ["进展", "executing", "executing"];
    const reasonCode = kind === "worker_blocked" ? publicBlockReason(meta, rec) : "";
    const taskAccepted = ["accepted_verified", "accepted_historical", "accepted_drift", "accepted_unchecked"].includes(task.acceptanceState);
    if (!taskAccepted) {
      task.cards = task.cards || {};
      task.cards[roleId] = {
        col,
        statusKey: tone,
        statusText: badgeText,
        canDiff: roleId !== snapLead && Boolean(shownTask || task.liveTaskId),
        ...(reasonCode ? { reasonCode } : {}),
      };
      if (task._routingEvent?.subtaskStates) {
        task._routingEvent.subtaskStates[roleId] = col === "review" ? "review" : "executing";
      }
    }
    if (kind === "worker_handback") {
      return ingestConclusionRecord(task, {
        receiptId,
        cardId: String(meta.cardId || "").trim(),
        attempt: Number(meta.attempt || 0) || 0,
        title: String(meta.cardTitle || title || "").trim(),
        role: roleId,
        summary: text || title || badgeText,
        files: meta.files || meta.changedFiles || [],
        checks: meta.checks || (meta.checkText ? { label: meta.checkText, passed: meta.checksPassed !== false } : null),
        model: meta.model || (meta.modelDisplayName ? { displayName: meta.modelDisplayName, downgraded: meta.downgraded === true, requestedDisplayName: meta.requestedModelDisplayName || "" } : null),
        downgraded: meta.downgraded === true,
        citations: meta.citations || (meta.linkText ? [meta.linkText] : []),
        ts: rec.ts || rec.created_at || rec.createdAt,
        badgeText,
      });
    }
    const isCollapsibleProgress = kind === "worker_claimed" || kind === "worker_progress";
    const cardKey = String(meta.cardId || rec.cardId || "").trim();
    const progressKey = isCollapsibleProgress ? `${cardKey || roleId}:${roleId}` : "";
    const reportSummary = kind === "worker_blocked"
      ? (blockedReasonDisplay(reasonCode, meta.reasonZh || rec.reasonZh, { ...rec, ...meta }) || badgeText)
      : text || title || badgeText;
    if (kind === "worker_blocked") task.brief = null;
    if (kind === "worker_progress" && progressKey) {
      // Stop scan at the first non-collapsible event so retries never mutate stale folds across intervening messages!
      for (let i = task.events.length - 1; i >= 0; i -= 1) {
        const prevEv = task.events[i];
        if (!prevEv?.collapsibleSystem) break;
        if (prevEv.kind === "worker-report" && prevEv.progressKey === progressKey) {
          prevEv.tone = tone;
          prevEv.badgeText = badgeText;
          prevEv.summaryText = reportSummary;
          prevEv.timeText = timeText || prevEv.timeText;
          return true;
        }
      }
    }
    task.events.push({
      kind: "worker-report",
      roleId,
      roleName,
      tone,
      badgeText,
      summaryText: reportSummary,
      timeText,
      canDiff: roleId !== snapLead && Boolean(shownTask || task.liveTaskId),
      collapsibleSystem: isCollapsibleProgress,
      progressKey,
      foldId: String(recId || progressKey || `${kind}:${task.events.length}`),
    });
    return true;
  }

  function normalizeConclusionFiles(rawFiles) {
    if (!Array.isArray(rawFiles)) return [];
    const out = [];
    for (const item of rawFiles) {
      if (typeof item === "string" && item.trim()) {
        const p = item.trim();
        out.push({ path: p, label: p.split(/[\\/]/).pop() || p, status: "modified" });
      } else if (item && typeof item === "object" && typeof (item.path || item.filePath) === "string") {
        const p = String(item.path || item.filePath).trim();
        if (!p) continue;
        out.push({
          path: p,
          label: cleanText(item.label || item.name, p.split(/[\\/]/).pop() || p),
          status: item.status || "modified",
        });
      }
    }
    return out;
  }

  function parseReceiptAttempt(receiptId) {
    const m = /:att:(\d+)$/i.exec(String(receiptId || "").trim());
    return m ? Number(m[1]) || 0 : 0;
  }

  function isGenericConclusionSummary(s) {
    const t = String(s || "").trim();
    return !t
      || t === "已完成交回"
      || t === "已完成改动并通过封存核验"
      || t === "已完成产物交回"
      || t === "已完成改动并交回结果"
      || /^[a-z0-9_-]+\s+完成\s+[A-Za-z0-9_.-]+$/i.test(t);
  }

  function isTaskAcceptedNow(task, snapshot = null) {
    if (!task && !snapshot) return false;
    if (task && ["accepted_verified", "accepted_historical", "accepted_drift", "accepted_unchecked"].includes(task.acceptanceState)) {
      return true;
    }
    if (task && (task.status === "done" || task.status === "accepted" || task.confirmedTerminal === "done")) {
      return true;
    }
    const snap = snapshot || (task ? getEffectiveSnapshot(task).snapshot : null);
    const ref = resolveTaskRef(task);
    if (snap?.task && (!ref || snap.task.id === ref)) {
      const acc = classifyTaskAcceptance(snap);
      if (acc.historicalAccepted || snap.task.status === "accepted") return true;
    }
    return false;
  }

  function ingestConclusionRecord(task, raw) {
    if (!task || !raw || typeof raw !== "object") return false;
    const roleId = String(raw.role || raw.roleId || raw.senderRole || "dsh").trim() || "dsh";
    const roleName = humanRoleName(roleId);
    const receiptId = String(raw.receiptId || raw.receipt_id || raw.publicRef || raw.id || "").trim();
    const cardId = String(raw.cardId || raw.card_id || "").trim();
    const attempt = Number(raw.attempt || parseReceiptAttempt(receiptId) || 0) || 0;
    const recTitle = String(raw.cardTitle || raw.title || "").trim();
    const files = normalizeConclusionFiles(raw.files || raw.changedFiles);
    const rawChecks = raw.checks;
    let checkText = "";
    let checkPassed = true;
    if (typeof rawChecks === "string") {
      checkText = rawChecks.trim();
    } else if (rawChecks && typeof rawChecks === "object") {
      checkPassed = rawChecks.passed !== false && rawChecks.ok !== false && rawChecks.status !== "failed";
      if (typeof rawChecks.label === "string" && rawChecks.label.trim()) {
        checkText = rawChecks.label.trim();
      } else if (Number.isFinite(Number(rawChecks.passedCount ?? rawChecks.passed)) && Number.isFinite(Number(rawChecks.total))) {
        checkText = `${Number(rawChecks.passedCount ?? rawChecks.passed)}/${Number(rawChecks.total)} 项检查通过`;
      } else if (Number.isFinite(Number(rawChecks.count))) {
        checkText = `${Number(rawChecks.count)} 项检查${checkPassed ? "通过" : "未通过"}`;
      } else {
        checkText = checkPassed ? "检查通过" : "检查未通过";
      }
    } else if (typeof raw.checkText === "string" && raw.checkText.trim()) {
      checkText = raw.checkText.trim();
    }

    const rawModel = raw.model && typeof raw.model === "object" ? raw.model : null;
    const downgraded = Boolean(raw.downgraded === true || rawModel?.downgraded === true);
    const actualModelName = String(
      rawModel?.displayName || rawModel?.label || raw.modelLabel || raw.modelDisplayName || ""
    ).trim();
    const requestedModelName = String(
      rawModel?.requestedDisplayName || raw.requestedModelDisplayName || ""
    ).trim();
    const modelLabel = downgraded
      ? (requestedModelName && actualModelName
        ? `原定 ${requestedModelName} · 已自动改用 ${actualModelName}`
        : (actualModelName ? `已自动降级使用 ${actualModelName}` : "已自动改用备选模型"))
      : actualModelName;

    const rawCitations = Array.isArray(raw.citations)
      ? raw.citations.map((c) => (typeof c === "string" ? c : c?.text || c?.label || "")).filter(Boolean)
      : (typeof raw.linkText === "string" && raw.linkText.trim() ? [raw.linkText.trim()] : []);

    const summaryText = cleanText(raw.summary || raw.conclusion || raw.text, "已完成改动并交回结果");
    const timeText = formatShortTime(raw.ts || raw.time || raw.createdAt || raw.created_at);
    const badgeText = raw.badgeText || "已交回成果";
    const canDiff = roleId !== getSnapshotLeadRole() && Boolean(shownTask || task.liveTaskId || files.length);

    task.conclusionsByReceiptId = task.conclusionsByReceiptId || new Map();
    if (receiptId && task.conclusionsByReceiptId.has(receiptId)) {
      const existing = task.conclusionsByReceiptId.get(receiptId);
      if (summaryText && !isGenericConclusionSummary(summaryText)
          && (isGenericConclusionSummary(existing.summaryText) || summaryText.length > existing.summaryText.length)) {
        existing.summaryText = summaryText;
      }
      if (files.length && (!existing.files || !existing.files.length)) existing.files = files;
      if (checkText && !existing.checkText) {
        existing.checkText = checkText;
        existing.checkPassed = checkPassed;
      }
      if (modelLabel && !existing.modelLabel) {
        existing.modelLabel = modelLabel;
        existing.downgraded = downgraded;
      }
      if (rawCitations.length && (!existing.citations || !existing.citations.length)) {
        existing.citations = rawCitations;
      }
      if (timeText && !existing.timeText) existing.timeText = timeText;
      return true;
    }

    const evObj = {
      kind: "conclusion",
      receiptId,
      cardId,
      attempt,
      title: recTitle,
      roleId,
      roleName,
      tone: "returned",
      badgeText,
      summaryText,
      files,
      checkText,
      checkPassed,
      modelLabel,
      downgraded,
      citations: rawCitations,
      timeText,
      canDiff,
    };
    if (receiptId) task.conclusionsByReceiptId.set(receiptId, evObj);
    task.brief = null;
    task.events.push(evObj);
    return true;
  }

  function getSnapshotLeadRole(snapshot = window.SANYUAN_SAMPLE) {
    const raw = String(
      snapshot?.task?.bakeoff?.leadRole
      || snapshot?.task?.leadRole
      || snapshot?.leadRole
      || "codex"
    ).trim().toLowerCase();
    return raw === "antigravity" ? "antigravity" : "codex";
  }

  function isEventStreamAlive() {
    if (!eventSource) return false;
    if (typeof eventSource.readyState === "number") return eventSource.readyState !== 2;
    return eventsMode === "sse";
  }

  function syncServerEpoch(nextEpoch) {
    if (typeof nextEpoch !== "string") return false;
    const ep = nextEpoch.trim();
    if (!ep) return false;
    if (!lastServerEpoch) {
      lastServerEpoch = ep;
      return false;
    }
    if (lastServerEpoch !== ep) {
      lastServerEpoch = ep;
      lastEventSeq = 0;
      seenPostEventIds.clear();
      if (typeof sseGate !== "undefined" && sseGate && typeof sseGate.resetForEpochChange === "function") {
        sseGate.resetForEpochChange();
      }
      if (typeof isEventStreamAlive === "function" && isEventStreamAlive() && typeof connectEventStream === "function") {
        connectEventStream();
      } else {
        if (typeof eventStreamGen === "number") {
          eventStreamGen += 1;
        }
        if (typeof eventPollTimer !== "undefined" && eventPollTimer && typeof window !== "undefined" && typeof window.clearTimeout === "function") {
          window.clearTimeout(eventPollTimer);
          eventPollTimer = null;
        }
        if (typeof eventsMode !== "undefined" && eventsMode === "polling" && typeof pollEventsOnce === "function") {
          void pollEventsOnce(typeof eventStreamGen === "number" ? eventStreamGen : undefined);
        }
      }
      const active = findActiveTask();
      if (active && active.kind === "live") {
        void loadTaskMessages(active);
      }
      const v5Layer2OpsVisible = typeof v5Layer2Open !== "undefined" && v5Layer2Open
        && (v5Layer2Tab === "system" || v5Layer2Tab === "connect");
      const opsVisible = typeof activeDrawer !== "undefined" && activeDrawer === "ops";
      const opsLoaded = typeof latestOpsCard !== "undefined" && Boolean(latestOpsCard);
      if (opsVisible || opsLoaded || v5Layer2OpsVisible) {
        void loadOpsStatus();
      }
      return true;
    }
    return false;
  }

  async function loadTaskConclusions(task) {
    const taskRef = resolveTaskRef(task);
    if (!task || !taskRef || (task.kind !== "live" && !(task.archived && taskRef.startsWith("TASK-")))) return;
    const seq = (conclusionsLoadSeqByTask.get(taskRef) || 0) + 1;
    conclusionsLoadSeqByTask.set(taskRef, seq);
    const ownerProjId = authoritativeTaskProjectId(task, getEffectiveSnapshot(task).snapshot);
    const sentTaskId = task.id;
    const projParam = ownerProjId ? `?project_id=${encodeURIComponent(ownerProjId)}` : "";
    const path = `/api/tasks/${encodeURIComponent(taskRef)}/conclusions${projParam}`;
    const stillViewingTask = () => {
      const cur = findActiveTask();
      return Boolean(cur && cur.id === sentTaskId && resolveTaskRef(cur) === taskRef);
    };
    let res = await apiJson(path);
    if (res.status === 503 && seq === conclusionsLoadSeqByTask.get(taskRef) && stillViewingTask()) {
      await new Promise((resolve) => window.setTimeout(resolve, 500));
      if (seq !== conclusionsLoadSeqByTask.get(taskRef) || !stillViewingTask()) return;
      res = await apiJson(path);
    }
    if (res.ok && res.data?.serverEpoch) syncServerEpoch(res.data.serverEpoch);
    if (seq !== conclusionsLoadSeqByTask.get(taskRef) || !res.ok || !res.data || !Array.isArray(res.data.conclusions)) return;
    if (resolveTaskRef(task) !== taskRef) return;
    let changed = false;
    const incomingVer = Number.isInteger(res.data.issueVersion) && res.data.issueVersion >= 1 ? res.data.issueVersion : null;
    const curVer = Number.isInteger(task.issueVersion) && task.issueVersion >= 1 ? task.issueVersion : 1;
    const isStaleVersion = incomingVer !== null && incomingVer < curVer;
    if (res.data.gateStates && typeof res.data.gateStates === "object" && Object.keys(res.data.gateStates).length) {
      task.gateStates = { ...(task.gateStates || {}), ...res.data.gateStates };
      changed = true;
    }
    if (!isStaleVersion && incomingVer !== null) {
      if (incomingVer > curVer) {
        const prefix = `${task.id}::`;
        for (const [k, v] of [...decisionPreviewByKey.entries()]) {
          if (k.startsWith(prefix) && (!v || typeof v !== "object" || v.issueVersion !== incomingVer)) {
            decisionPreviewByKey.delete(k);
          }
        }
      }
      task.issueVersion = incomingVer;
      changed = true;
    }
    if (typeof res.data.artifactType === "string" && res.data.artifactType) {
      task.artifactType = res.data.artifactType;
      changed = true;
    }
    if (res.data.artifactSpec && typeof res.data.artifactSpec === "object") {
      task.artifactSpec = res.data.artifactSpec;
      changed = true;
    }
    if (res.data.artifactAcceptance && typeof res.data.artifactAcceptance === "object") {
      task.artifactAcceptance = res.data.artifactAcceptance;
      const srvGrants = res.data.artifactAcceptance.readbackGrants;
      if (srvGrants && typeof srvGrants === "object") {
        // Monotonically prune any stale local _readbackGrants superseded by server grants!
        if (task._readbackGrants && typeof task._readbackGrants === "object") {
          for (const [gk, sg] of Object.entries(srvGrants)) {
            const lg = task._readbackGrants[gk];
            if (lg && sg && (Number(sg.readbackRev || 0) >= Number(lg.readbackRev || 0) || String(sg.dispatchId || "") !== String(lg.dispatchId || ""))) {
              delete task._readbackGrants[gk];
            }
          }
        }
        const hSnapC = historicalSnapshots.get(taskRef);
        if (hSnapC?.task) hSnapC.task.readbackGrants = mergeReadbackGrantsByRev([], hSnapC.task.readbackGrants, srvGrants);
        const lSnapC = liveSnapshots.get(taskRef);
        if (lSnapC?.task) lSnapC.task.readbackGrants = mergeReadbackGrantsByRev([], lSnapC.task.readbackGrants, srvGrants);
        if (window.SANYUAN_SAMPLE?.task?.id === taskRef) {
          window.SANYUAN_SAMPLE.task.readbackGrants = mergeReadbackGrantsByRev([], window.SANYUAN_SAMPLE.task.readbackGrants, srvGrants);
        }
      }
      changed = true;
    }
    if (!isStaleVersion && Array.isArray(res.data.decisions)) {
      task.decisions = res.data.decisions;
      changed = true;
    }
    if (!isStaleVersion && res.data.brief && typeof res.data.brief === "object") {
      task.brief = res.data.brief;
      changed = true;
    }
    const snapForConc = getEffectiveSnapshot(task).snapshot;
    const snapMatchesTask = Boolean(snapForConc?.task?.id && snapForConc.task.id === taskRef);
    const poolCardsForConc = snapMatchesTask && Array.isArray(snapForConc?.task?.dispatchPool?.cards)
      ? snapForConc.task.dispatchPool.cards
      : [];
    const poolCardMapForConc = new Map(
      poolCardsForConc.map((c) => [String(c?.cardId || "").trim(), c]).filter(([k]) => Boolean(k))
    );
    for (const item of res.data.conclusions) {
      if (!item || typeof item !== "object") continue;
      const cid = String(item.cardId || "").trim();
      const recId = String(item.receiptId || item.receipt_id || item.publicRef || item.id || "").trim();
      const itemAttempt = Number(item.attempt || parseReceiptAttempt(recId) || 0) || 0;
      const itemRole = String(item.roleId || item.role || "").trim();
      if (cid && poolCardMapForConc.has(cid)) {
        const curCard = poolCardMapForConc.get(cid);
        const curAtt = Number(curCard?.attempt || 0);
        if (itemAttempt > 0 && curAtt > 0 && itemAttempt < curAtt) {
          continue; // Stale conclusion from superseded attempt
        }
      }
      if (task._isDynamicPool) {
        const existingPoolEv = cid
          ? task.events.find((ev) => ev && ev.kind === "conclusion" && (ev.cardId === cid || ev._poolKey === `pool-card:${cid}`))
          : null;
        if (existingPoolEv) {
          const evAtt = Number(existingPoolEv.attempt || 0);
          const sameAttempt = !itemAttempt || !evAtt || itemAttempt === evAtt;
          const sameRole = !itemRole || !existingPoolEv.roleId || itemRole === existingPoolEv.roleId;
          if (!sameAttempt || !sameRole) {
            continue;
          }
          const realSum = String(item.summary || item.conclusion || "").trim();
          const isPlaceholder = isGenericConclusionSummary(existingPoolEv.summaryText);
          if (realSum && !isGenericConclusionSummary(realSum) && (isPlaceholder || realSum.length > existingPoolEv.summaryText.length)) {
            existingPoolEv.summaryText = realSum;
            changed = true;
          }
          if (item.modelLabel && !existingPoolEv.modelLabel) {
            existingPoolEv.modelLabel = String(item.modelLabel);
            changed = true;
          }
          const incomingCites = Array.isArray(item.citations)
            ? item.citations.map((c) => (typeof c === "string" ? c : c?.text || c?.label || "")).filter(Boolean)
            : [];
          if (incomingCites.length) {
            const merged = [...new Set([...(Array.isArray(existingPoolEv.citations) ? existingPoolEv.citations : []), ...incomingCites])];
            if (merged.length !== (existingPoolEv.citations || []).length) {
              existingPoolEv.citations = merged;
              changed = true;
            }
          }
          const incomingFiles = normalizeConclusionFiles(item.files || item.changedFiles);
          if (incomingFiles.length && (!Array.isArray(existingPoolEv.files) || !existingPoolEv.files.length)) {
            existingPoolEv.files = incomingFiles;
            changed = true;
          }
          if (recId) {
            if (!existingPoolEv.receiptId) existingPoolEv.receiptId = recId;
            if (!existingPoolEv.attempt && itemAttempt) existingPoolEv.attempt = itemAttempt;
            task.conclusionsByReceiptId = task.conclusionsByReceiptId || new Map();
            task.conclusionsByReceiptId.set(recId, existingPoolEv);
          }
          continue;
        }
      }
      if (ingestConclusionRecord(task, item)) changed = true;
    }
    if (changed && activeView === "task" && stillViewingTask()) {
      renderActiveWorkspace();
      if (activeDrawer === "blueprint") renderBlueprintDrawer();
    }
  }

  async function loadTaskMessages(task) {
    const taskRef = resolveTaskRef(task);
    if (!task || !taskRef) return;
    const seq = ++messageLoadSeq;
    const ownerProjId = authoritativeTaskProjectId(task, getEffectiveSnapshot(task).snapshot);
    const sentTaskId = task.id;
    if (task.kind === "live" || (task.archived && taskRef.startsWith("TASK-"))) void loadTaskConclusions(task);
    let added = false;
    let cursor = task.messageCursor || 0;
    for (let page = 0; page < 20; page += 1) {
      const projPrefix = ownerProjId ? `project_id=${encodeURIComponent(ownerProjId)}&` : "";
      const query = `${projPrefix}since_id=${cursor}&limit=500`;
      const res = await apiJson(`/api/tasks/${encodeURIComponent(taskRef)}/messages?${query}`);
      if (res.ok && res.data?.serverEpoch) syncServerEpoch(res.data.serverEpoch);
      if (seq !== messageLoadSeq || !res.ok || !res.data || resolveTaskRef(task) !== taskRef) break;
      const list = Array.isArray(res.data.messages) ? res.data.messages
        : Array.isArray(res.data.items) ? res.data.items
        : Array.isArray(res.data) ? res.data : null;
      if (!list) break;
      for (const item of list) {
        if (item?.created_at) {
          const ts = parseActivityTs(item.created_at);
          if (ts > parseActivityTs(task.lastActivityAt)) task.lastActivityAt = item.created_at;
        }
        if (ingestChatRecord(task, { ...item, _replayed: true })) added = true;
      }
      if (!Number.isInteger(res.data.cursor) || res.data.cursor <= cursor) break;
      cursor = task.messageCursor = res.data.cursor;
      if (list.length < 500) break;
    }
    if (added) renderSidebarTree();
    const curViewed = findActiveTask();
    if (added && activeView === "task" && curViewed && curViewed.id === sentTaskId && resolveTaskRef(curViewed) === taskRef) {
      renderActiveWorkspace();
    }
  }

  function ensureLiveTaskSession(snapshot, waitingApproval, taskAcceptance = classifyTaskAcceptance(snapshot), { isPrimary = true } = {}) {
    const rawLiveProjId = (typeof snapshot.projectId === "string" && snapshot.projectId.trim())
      ? snapshot.projectId.trim()
      : (typeof snapshot.task?.projectId === "string" && snapshot.task.projectId.trim()
        ? snapshot.task.projectId.trim()
        : "");
    const liveProjId = rawLiveProjId || "proj-default";
    const mainProj = projects.find((p) => p.id === liveProjId) || projects[0];
    const active = Array.isArray(snapshot.agents) ? snapshot.agents : [];
    const hasLiveTask = Boolean(snapshot.task?.id && snapshot.scenarioId !== "no-task" && active.length);
    if (!hasLiveTask) {
      if (isPrimary && activeLiveTaskRefs.size === 0) {
        seenLiveEventSigs.clear();
        seenLiveApprovalSigs.clear();
        seenLiveTerminalSigs.clear();
      }
      if (!mainProj.tasks.length) {
        const welcomeTask = {
          id: "task-welcome",
          projectId: mainProj.id,
          kind: "draft",
          title: "新任务",
          status: "draft",
          events: [],
          draftTurns: [],
          discussionState: null,
          draft: null,
          leadPlan: null,
          pinnedRoles: new Set(),
          reviewResult: null,
          requestId: "",
        };
        mainProj.tasks.push(welcomeTask);
        if (activeTaskId === "live-task") switchActiveTaskIds(mainProj.id, welcomeTask.id);
      }
      return;
    }

    const cleanedTitle = cleanText(snapshot.task?.title, "工作台联合优化")
      .replace("Kimi 只读窗联合调", "页面交互与协作推进");
    const liveId = snapshot.task.id;
    const liveKey = "live:" + liveId;
    const savedState = serverTaskStates.get(liveId) || serverTaskStates.get(liveKey) || null;
    const stageLabelNow = snapshot.task?.stage?.label || "";
    const backendStatusNow = snapshot.task?.status || "";
    const isTerminalLabel = Boolean(
      taskAcceptance?.isTerminal
      || ["已验收", "已取消", "已失败", "工单已结束 · 未验收"].includes(stageLabelNow)
      || ["accepted", "cancelled", "failed"].includes(backendStatusNow)
    );
    const effectiveWaitingApproval = !isTerminalLabel && waitingApproval;
    const terminalStatus = (stageLabelNow === "已取消" || backendStatusNow === "cancelled") ? "cancelled"
      : (["已失败", "工单已结束 · 未验收"].includes(stageLabelNow) || backendStatusNow === "failed") ? "failed" : "done";
    const nextLiveStatus = isTerminalLabel ? terminalStatus : (effectiveWaitingApproval ? "approval" : "executing");
    const desiredProjId = (savedState?.project_id && projects.some((p) => p.id === savedState.project_id))
      ? savedState.project_id
      : mainProj.id;
    const destProj = projects.find((p) => p.id === desiredProjId) || mainProj;
    let liveTask = null;
    let liveOwnerProj = null;
    for (const p of projects) {
      const hit = p.tasks.find((t) => t.kind === "live" && t.liveTaskId === liveId);
      if (hit) {
        liveTask = hit;
        liveOwnerProj = p;
        break;
      }
    }
    if (!liveTask) {
      if (savedState?.deleted && isTerminalLabel) return;
      const archived = archivedLiveTasks.get(liveKey);
      const currentViewed = findActiveTask();
      const viewingOtherActiveLive = Boolean(
        currentViewed && currentViewed.kind === "live" && !currentViewed.archived
        && !isTerminalTaskStatus(currentViewed)
        && currentViewed.liveTaskId && currentViewed.liveTaskId !== liveId
        && activeLiveTaskRefs.has(currentViewed.liveTaskId)
      );
      const wasViewingLive = !viewingOtherActiveLive && (
        activeTaskId === "live-task"
        || activeTaskId === liveId
        || projects.some((p) => p.tasks.some((t) => t.kind === "live" && !t.archived && !isTerminalTaskStatus(t)
          && t.liveTaskId !== liveId && !activeLiveTaskRefs.has(t.liveTaskId) && t.id === activeTaskId))
      );
      for (const p of projects) {
        p.tasks = p.tasks.filter((t) => !(t.id === liveId && t.taskRef === liveId && t.status === "done"));
        const prevLives = p.tasks.filter((t) => t.kind === "live" && t.liveTaskId !== liveId
          && !activeLiveTaskRefs.has(t.liveTaskId)
          && !t.archived && !serverTaskStates.has(t.liveTaskId) && !serverTaskStates.has(t.id));
        for (const prev of prevLives) {
          archivedLiveTasks.set(prev.id, prev);
        }
        if (prevLives.length) {
          const previous = new Set(prevLives);
          p.tasks = p.tasks.filter((t) => !previous.has(t));
        }
      }
      if (archived) {
        archivedLiveTasks.delete(liveKey);
        liveTask = archived;
        liveTask.projectId = destProj.id;
        if (rawLiveProjId) liveTask._serverProjectId = rawLiveProjId;
      liveTask.title = cleanedTitle;
        liveTask.status = liveTask.confirmedTerminal || nextLiveStatus;
        if (!liveTask.confirmedTerminal || isTerminalLabel) {
          liveTask.acceptanceState = taskAcceptance?.historicalAccepted ? taskAcceptance.kind : "";
          liveTask.statusNote = taskAcceptance?.statusNote || "";
        }
        liveTask.archived = Boolean(savedState?.archived ?? liveTask.archived);
      } else {
        liveTask = {
          id: liveKey,
          projectId: destProj.id,
          _serverProjectId: rawLiveProjId || "",
          kind: "live",
          taskRef: liveId,
          liveTaskId: liveId,
          title: cleanedTitle,
          status: nextLiveStatus,
          acceptanceState: taskAcceptance?.historicalAccepted ? taskAcceptance.kind : "",
          archived: Boolean(savedState?.archived),
          statusNote: taskAcceptance?.statusNote || "",
          events: [],
          draftTurns: [],
          discussionState: null,
          draft: null,
          blueprint: null,
          gateStates: {},
          leadPlan: null,
          pinnedRoles: new Set(),
          reviewResult: (snapshot?.task && Object.prototype.hasOwnProperty.call(snapshot.task, "reviewResult"))
            ? (snapshot.task.reviewResult || null)
            : null,
          cards: {},
        };
      }
      destProj.tasks.unshift(liveTask);
      const activeExistsAnywhere = projects.some((p) => p.tasks.some((t) => t.id === activeTaskId));
      if (isPrimary && (wasViewingLive || !activeExistsAnywhere)) {
        reviewRequestSeq += 1;
        switchActiveTaskIds(destProj.id, liveTask.id);
        syncReviewRunButtonState();
        if (reviewStatus) reviewStatus.textContent = "";
        clearDiff();
        renderReviewResults();
      }
    } else {
      if (rawLiveProjId) liveTask._serverProjectId = rawLiveProjId;
      liveTask.title = cleanedTitle;
      liveTask.status = liveTask.confirmedTerminal || nextLiveStatus;
      if (!liveTask.confirmedTerminal || isTerminalLabel) {
        liveTask.acceptanceState = taskAcceptance?.historicalAccepted ? taskAcceptance.kind : "";
        liveTask.statusNote = taskAcceptance?.statusNote || "";
      }
      if (Object.prototype.hasOwnProperty.call(snapshot?.task || {}, "reviewResult")) {
        liveTask.reviewResult = snapshot.task.reviewResult || null;
        if (findActiveTask() === liveTask) renderReviewResults();
      }
      notifyTaskLifecycleTransition(liveId, cleanedTitle, snapshot?.task, liveTask.statusNote);
      const targetRealProjId = (savedState?.project_id && projects.some((p) => p.id === savedState.project_id))
        ? savedState.project_id
        : (rawLiveProjId && projects.some((p) => p.id === rawLiveProjId) ? rawLiveProjId : "");
      if (targetRealProjId && liveOwnerProj && targetRealProjId !== liveOwnerProj.id && destProj !== liveOwnerProj) {
        liveOwnerProj.tasks = liveOwnerProj.tasks.filter((t) => t !== liveTask);
        liveTask.projectId = destProj.id;
        destProj.tasks.unshift(liveTask);
        if (activeTaskId === liveTask.id) activeProjectId = destProj.id;
      }
    }

    if (isTerminalLabel && !isSnapshotStale()) {
      liveTask.status = liveTask.confirmedTerminal = terminalStatus;
    }
    if (typeof snapshot.task?.artifactType === "string" && snapshot.task.artifactType) {
      liveTask.artifactType = snapshot.task.artifactType;
    }
    if (snapshot.task?.artifactSpec && typeof snapshot.task.artifactSpec === "object") {
      liveTask.artifactSpec = snapshot.task.artifactSpec;
    }
    if (snapshot.task?.artifactAcceptance && typeof snapshot.task.artifactAcceptance === "object") {
      liveTask.artifactAcceptance = snapshot.task.artifactAcceptance;
    }
    if (Number.isInteger(snapshot.task?.issueVersion) && snapshot.task.issueVersion > (liveTask.issueVersion || 0)) {
      liveTask.issueVersion = snapshot.task.issueVersion;
    }
    const viewedDraft = findActiveTask();
    const submitted = viewedDraft?.kind === "draft" ? requests.get(viewedDraft.requestId) : null;
    if (!isSnapshotStale() && submitted?.task === viewedDraft && submitted.taskRef === liveId
        && viewedDraft.followedLiveRef !== liveId) {
      viewedDraft.followedLiveRef = liveId;
      liveTask.draft ||= JSON.parse(submitted.body);
      if (submitted.blueprintJson) liveTask.blueprint ||= JSON.parse(submitted.blueprintJson);
      switchActiveTaskIds(taskOwnerProjectId(liveTask) || destProj.id, liveTask.id, { clearOldDraft: true });
    }

    const stardust = !isSnapshotStale() ? snapshot.stardust : null;
    const snapPool = snapshot.task?.dispatchPool;
    const isDynamicPoolTask = Boolean(
      snapPool?.mode === "dynamic_pool" && Array.isArray(snapPool.cards) && snapPool.cards.length > 0
    );
    const snapLeadRole = getSnapshotLeadRole(snapshot);
    let planMap;
    let subtaskStates;
    if (isDynamicPoolTask) {
      const builtPoolPlan = buildDynamicPoolPlan(active, snapPool, snapLeadRole, taskAcceptance, snapshot);
      planMap = builtPoolPlan.planMap;
      subtaskStates = builtPoolPlan.subtaskStates;
    } else {
      planMap = Object.fromEntries(active.map((a) => [
        a.id,
        humanDeliverable(a.id, a, a.receipts?.[a.receipts.length - 1], taskAcceptance, snapshot),
      ]));
      subtaskStates = Object.fromEntries(active.map((a) => [
        a.id,
        classifyLiveAgentState(a, taskAcceptance, snapshot).planState,
      ]));
    }
    const headlineText = isDynamicPoolTask
      ? `已拆解为 ${snapPool.cards.length} 张动态任务卡（主控：${humanRoleName(snapLeadRole)}）`
      : `已拆解为 ${active.length} 项并行分工`;
    if (!liveTask._seeded) {
      liveTask._seeded = true;
      liveTask.events.push(
        { kind: "user", text: cleanedTitle },
        {
          kind: "lead-thinking",
          done: true,
          headline: headlineText,
          steps: buildLeadReasoning(cleanedTitle, planMap),
        },
        { kind: "routing", draft: { title: cleanedTitle, plan: planMap }, state: "committed", subtaskStates },
      );
      liveTask._thinkingEvent = liveTask.events[liveTask.events.length - 2];
      liveTask._routingEvent = liveTask.events[liveTask.events.length - 1];
      void loadTaskMessages(liveTask);
    } else if (liveTask._routingEvent) {
      if (liveTask._thinkingEvent) liveTask._thinkingEvent.headline = headlineText;
      liveTask._routingEvent.draft = { title: cleanedTitle, plan: planMap };
      liveTask._routingEvent.subtaskStates = subtaskStates;
    }

    if (isDynamicPoolTask) {
      syncDynamicPoolChatEvents(liveTask, snapshot, snapPool, taskAcceptance);
    } else {
      for (const agent of active) {
        const roleId = agent.id;
        const roleName = humanRoleName(roleId, agent.name);
        const receipts = Array.isArray(agent.receipts) ? agent.receipts : [];
        const cls = classifyLiveAgentState(agent, taskAcceptance, snapshot);
        const latestReceipt = receipts[receipts.length - 1];
        const runtime = stardust?.sessions?.[roleId];
        const reasonCode = branchBlockReason(snapshot, agent);
        const sigKey = `${liveId}:${roleId}`;
        const sig = [
          snapshot.task.id,
          taskAcceptance?.kind || "none",
          cls.statusKey,
          cls.statusText,
          reasonCode,
          runtime?.hooks || "",
          latestReceipt?.receiptId || latestReceipt?.id || latestReceipt?.summary || "",
        ].join("|");
        if (seenLiveEventSigs.get(sigKey) === sig) continue;
        seenLiveEventSigs.set(sigKey, sig);

        const hookText = runtime?.hooks === "passed" ? " · 检查通过" : runtime?.hooks === "failed" ? " · 检查未通过" : "";
        const summary = blockReasonText(reasonCode) || humanDeliverable(roleId, agent, latestReceipt, taskAcceptance, snapshot);
        const rcpId = String(latestReceipt?.publicRef || latestReceipt?.receiptId || latestReceipt?.id || "").trim();
        if (!reasonCode && (latestReceipt?.kind === "returned" || cls.statusKey === "returned")) {
          const hookPassed = runtime?.hooks === "failed" ? false : true;
          ingestConclusionRecord(liveTask, {
            receiptId: rcpId,
            role: roleId,
            summary,
            files: Array.isArray(latestReceipt?.artifacts)
              ? latestReceipt.artifacts
                .filter((art) => typeof art?.path === "string" || typeof art?.name === "string")
                .map((art) => ({ path: art.path || art.name, label: art.name || "" }))
              : [],
            checks: runtime?.hooks === "passed" ? "检查通过" : runtime?.hooks === "failed" ? "检查未通过" : "",
            checkPassed: hookPassed,
            ts: latestReceipt?.time || snapshot.snapshotAt,
            badgeText: cls.statusText + hookText,
          });
        } else {
          liveTask.events.push({
            kind: "worker-report",
            roleId,
            roleName,
            executionMode: agent.executionMode,
            tone: cls.statusKey,
            badgeText: cls.statusText + hookText,
            summaryText: summary,
            timeText: formatShortTime(latestReceipt?.time || snapshot.snapshotAt),
            canDiff: roleId !== getSnapshotLeadRole(snapshot),
          });
        }
      }
    }

    if (taskAcceptance?.historicalAccepted) {
      const termSig = [snapshot.task.id, taskAcceptance.kind, taskAcceptance.gaps.join("|")].join("|");
      if (seenLiveTerminalSigs.get(liveId) !== termSig) {
        seenLiveTerminalSigs.set(liveId, termSig);
        if (taskAcceptance.kind === "accepted_verified") {
          liveTask.events.push({
            kind: "lead-summary",
            actionKind: "accepted",
            statusLabel: "已验收",
            text: "本任务已完成最终验收，当前工件核验一致。",
          });
        } else if (taskAcceptance.kind === "accepted_historical") {
          liveTask.events.push({
            kind: "lead-summary",
            actionKind: "accepted",
            statusLabel: "历史已验收",
            text: "本任务已完成历史终验；共享看板未重读原文件，如需复核原工件请到协调器核验。",
          });
        } else if (taskAcceptance.kind === "accepted_unchecked") {
          liveTask.events.push({
            kind: "lead-summary",
            actionKind: "unchecked",
            statusLabel: "历史已验收 · 当前未核",
            text: "本任务已完成历史终验，当前核验状态未知或尚未完成核验。",
          });
        } else {
          liveTask.events.push({
            kind: "lead-summary",
            actionKind: "drift",
            statusLabel: "历史已验收 · 当前待核",
            text: taskAcceptance.gaps.length
              ? `本任务已完成历史终验，但当前核验发现漂移：${taskAcceptance.gaps.join("；")}。`
              : "本任务已完成历史终验，但检测到工件或证据漂移，请核查。",
          });
        }
      }
      return;
    }

    const snapLead = getSnapshotLeadRole(snapshot);
    const workerMembers = active.filter((a) => a.id !== snapLead);
    const allReturned = workerMembers.length > 0 && workerMembers.every((a) => (a.receipts || []).some((r) => r?.kind === "returned")
      || ["returned", "accepted"].includes(a.activity?.state));
    const approvalSig = effectiveWaitingApproval ? `${snapshot.task.id}:${queueCounts?.pending || 0}:${stardust?.notification || ""}:${allReturned ? "1" : "0"}` : "";
    if (effectiveWaitingApproval && approvalSig && seenLiveApprovalSigs.get(liveId) !== approvalSig) {
      seenLiveApprovalSigs.set(liveId, approvalSig);
      liveTask.events.push({
        kind: "lead-summary",
        text: allReturned ? "各成员已交回改动，待你核对后确认放行。" : "当前有待确认事项，请前往桌面 Team up 确认窗核对并决定是否放行。",
        actionKind: "confirm",
      });
    }
  }

  function ensureActiveTaskStub(entry) {
    const ref = typeof entry?.taskRef === "string" ? entry.taskRef.trim() : "";
    if (!/^TASK-[A-F0-9]{8}$/.test(ref)) return null;
    const liveKey = "live:" + ref;
    const savedState = serverTaskStates.get(ref) || serverTaskStates.get(liveKey) || null;
    const projId = (savedState?.project_id && projects.some((p) => p.id === savedState.project_id))
      ? savedState.project_id
      : (typeof entry.projectId === "string" && projects.some((p) => p.id === entry.projectId) ? entry.projectId : projects[0]?.id || "proj-default");
    const destProj = projects.find((p) => p.id === projId) || projects[0];
    if (!destProj) return null;
    let task = findTaskByRef(ref);
    const nextStatus = entry.hasPendingFinal ? "approval" : "executing";
    const title = cleanText(entry.title, ref);
    if (!task) {
      task = {
        id: liveKey,
        projectId: destProj.id,
        kind: "live",
        taskRef: ref,
        liveTaskId: ref,
        title,
        status: nextStatus,
        acceptanceState: "",
        archived: Boolean(savedState?.archived),
        statusNote: cleanText(entry.stageLabel, ""),
        events: [],
        draftTurns: [],
        discussionState: null,
        draft: null,
        blueprint: null,
        gateStates: {},
        leadPlan: null,
        pinnedRoles: new Set(),
        reviewResult: null,
        cards: {},
      };
      destProj.tasks.unshift(task);
    } else if (!task.confirmedTerminal) {
      task.kind = "live";
      task.liveTaskId = ref;
      task.taskRef = ref;
      if (title) task.title = title;
      task.status = nextStatus;
      if (entry.stageLabel) task.statusNote = cleanText(entry.stageLabel, task.statusNote);
      notifyTaskLifecycleTransition(
        ref,
        task.title || ref,
        { status: entry.status || (nextStatus === "approval" ? "ready_to_accept" : ""), collectReady: entry.collectReady === true || nextStatus === "approval" },
        task.statusNote,
      );
    }
    return task;
  }

  function isTerminalTaskStatus(task) {
    return ["done", "accepted", "completed", "cancelled", "rejected", "expired", "failed", "pool_closed"].includes(task?.status);
  }

  function isProtectedActiveLiveTask(task) {
    return task?.kind === "live" && !isTerminalTaskStatus(task);
  }

  function applyLiveTerminal(task, terminal, note = "") {
    if (task?.kind !== "live") return false;
    const statuses = { accepted: "done", cancelled: "cancelled", failed: "failed" };
    if (!Object.hasOwn(statuses, terminal)) return false;
    task.status = task.confirmedTerminal = statuses[terminal];
    task.statusNote = note || { accepted: "已验收", cancelled: "任务已取消", failed: "工单已结束 · 未验收" }[terminal];
    const ref = resolveTaskRef(task);
    if (terminal === "accepted") {
      if (!["accepted_verified", "accepted_historical", "accepted_drift", "accepted_unchecked"].includes(task.acceptanceState)) {
        task.acceptanceState = "accepted_verified";
      }
      if (Array.isArray(task.events)) {
        if (ref) {
          task.events = task.events.filter((ev) => ev?._poolKey !== `pool-lead:${ref}`);
        }
        for (const ev of task.events) {
          if (ev?.kind === "conclusion" && typeof ev.checkText === "string" && ev.checkText.includes("待按类型验收")) {
            ev.checkText = "产物已验收";
          }
        }
      }
    } else if (ref && Array.isArray(task.events)) {
      task.events = task.events.filter((ev) => ev?._poolKey !== `pool-lead:${ref}`);
    }
    return true;
  }

  function cacheHistoricalSnapshot(ref, snapshot) {
    if (!ref || !snapshot || snapshot?.task?.id !== ref) return;
    const prev = historicalSnapshots.get(ref);
    if (prev && typeof prev.snapshotAt === "number" && typeof snapshot.snapshotAt === "number"
        && snapshot.snapshotAt < prev.snapshotAt) {
      return;
    }
    if (historicalSnapshots.has(ref)) historicalSnapshots.delete(ref);
    historicalSnapshots.set(ref, snapshot);
    while (historicalSnapshots.size > 24) {
      const oldest = historicalSnapshots.keys().next().value;
      if (oldest === undefined) break;
      historicalSnapshots.delete(oldest);
    }
  }

  async function readHistoricalTaskStatus(task) {
    const ref = resolveTaskRef(task);
    if (!isProtectedActiveLiveTask(task) || !/^TASK-[A-F0-9]{8}$/.test(ref)) return false;
    const seq = (historicalLoadSeq.get(ref) || 0) + 1;
    historicalLoadSeq.set(ref, seq);
    const result = await apiJson(`/api/snapshot?task_ref=${encodeURIComponent(ref)}`);
    const snapshot = result.data?.snapshot;
    if (historicalLoadSeq.get(ref) !== seq) return false;
    if (!result.ok || result.data?.online !== true || result.data?.stale === true
        || snapshot?.task?.id !== ref || findTaskByRef(ref) !== task) return false;
    cacheHistoricalSnapshot(ref, snapshot);
    const phase = snapshot.task.stage?.label;
    const acceptance = classifyTaskAcceptance(snapshot);
    const terminal = acceptance.historicalAccepted || ["已验收", "已验收 · 当前待核"].includes(phase) || snapshot.task?.status === "accepted"
      ? "accepted" : (phase === "已取消" || snapshot.task?.status === "cancelled") ? "cancelled"
      : (["已失败", "工单已结束 · 未验收"].includes(phase) || snapshot.task?.status === "failed") ? "failed" : "";
    notifyTaskLifecycleTransition(ref, task.title || snapshot.task?.title || ref, snapshot.task, acceptance.statusNote || phase);
    if (!applyLiveTerminal(task, terminal, acceptance.statusNote || phase)) return false;
    if (findActiveTask() === task && activeView === "task") renderActiveWorkspace();
    renderSidebarTree();
    return true;
  }

  async function loadHistoricalSnapshot(task, { allowPrimary = false } = {}) {
    const ref = resolveTaskRef(task);
    if (!task || !/^TASK-[A-F0-9]{8}$/.test(ref) || (!allowPrimary && isPrimaryLiveSnapshotTask(task))) return null;
    const seq = (historicalLoadSeq.get(ref) || 0) + 1;
    historicalLoadSeq.set(ref, seq);
    const result = await apiJson(`/api/snapshot?task_ref=${encodeURIComponent(ref)}`);
    const snapshot = result.data?.snapshot;
    if (historicalLoadSeq.get(ref) !== seq) return null;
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
      activeLiveTaskRefs.delete(ref);
      liveSnapshots.delete(ref);
      globalPendingApprovals = Array.isArray(globalPendingApprovals)
        ? globalPendingApprovals.filter((item) => item?.taskRef !== ref)
        : [];
    } else if (activeLiveTaskRefs.has(ref)) {
      liveSnapshots.set(ref, snapshot);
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
      if (modalFinalTaskRef && modalFinalTaskRef === ref) {
        closeApprovalModal();
      }
    }
    if (Object.prototype.hasOwnProperty.call(snapshot?.task || {}, "reviewResult")) {
      task.reviewResult = snapshot.task.reviewResult || null;
    }
    if (findActiveTask() === task && activeView === "task") {
      updateDiff(snapshot, Array.isArray(snapshot.agents) ? snapshot.agents : []);
      renderReviewResults();
      renderActiveWorkspace();
    }
    renderSidebarTree();
    return snapshot;
  }

  function closeTaskContextMenu() {
    if (taskContextMenuEl) {
      taskContextMenuEl.remove();
      taskContextMenuEl = null;
    }
  }

  function persistLocalTaskStates() {
    try {
      const obj = Object.fromEntries(serverTaskStates.entries());
      window.localStorage?.setItem("teamup_v4_task_states", JSON.stringify(obj));
    } catch (_) {}
  }

  let taskManageSeq = 0;

  function loadLocalTaskStates() {
    try {
      const raw = window.localStorage?.getItem("teamup_v4_task_states");
      if (!raw) return;
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        for (const [k, v] of Object.entries(parsed)) {
          if (v && typeof v === "object") serverTaskStates.set(k, v);
        }
      }
    } catch (_) {}
  }
  loadLocalTaskStates();

  function displayTaskTitle(task) {
    const saved = task && (serverTaskStates.get(resolveTaskRef(task)) || serverTaskStates.get(task.id));
    return saved?.display_title || saved?.title || task?.title || "新任务";
  }

  let renameTarget = null;
  function openTaskRename(proj, task) {
    if (!proj || !task || !taskRenameDialog || taskRenameDialog.open) return;
    renameTarget = { kind: "task", projectId: proj.id, ref: resolveTaskRef(task) || task.requestId || task.id };
    if (taskRenameLabel) taskRenameLabel.textContent = "重命名任务";
    taskRenameInput.value = displayTaskTitle(task);
    taskRenameStatus.hidden = true;
    taskRenameDialog.showModal();
    taskRenameInput.select();
  }

  function openProjectRename(proj) {
    if (!proj || !taskRenameDialog || taskRenameDialog.open) return;
    renameTarget = { kind: "project", projectId: proj.id };
    if (taskRenameLabel) taskRenameLabel.textContent = "重命名文件夹";
    taskRenameInput.value = String(proj.name || "");
    taskRenameStatus.hidden = true;
    taskRenameDialog.showModal();
    taskRenameInput.select();
  }

  chatRenameBtn?.addEventListener("click", () => openTaskRename(findActiveProject(), findActiveTask()));
  let cancellingTask = false;
  let reacceptingTask = false;
  function reacceptableTaskRef(task) {
    if (!task || task.archived || isTerminalTaskStatus(task) || !isActiveLiveSnapshotTask(task)) return "";
    const live = resolveTaskRef(task);
    if (!/^TASK-[A-F0-9]{8}$/.test(live)) return "";
    const fa = getEffectiveSnapshot(task).snapshot?.task?.finalApproval;
    return fa && fa.canReapply === true ? live : "";
  }
  chatReacceptBtn?.addEventListener("click", async () => {
    const task = findActiveTask();
    const ref = reacceptableTaskRef(task);
    if (!ref || reacceptingTask) return;
    reacceptingTask = true;
    chatReacceptBtn.disabled = true;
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
        if (activeDrawer !== "review") setDrawer("review");
        if (reviewRunnerPanel) reviewRunnerPanel.open = true;
      } else if (result.data?.code === "final_approval_not_ready") {
        showToast("当前任务未处于可终验状态", "warn");
      } else {
        showToast("暂未确认重发终验结果，请查看任务状态", "warn");
      }
      await loadProjects();
    } finally {
      reacceptingTask = false;
      chatReacceptBtn.disabled = false;
      renderActiveWorkspace();
    }
  });
  function cancellableTaskRef(task) {
    if (!task || task.archived) return "";
    const live = resolveTaskRef(task);
    if (task.kind === "live" || /^TASK-[A-F0-9]{8}$/.test(live)) {
      return !isTerminalTaskStatus(task) && isActiveLiveSnapshotTask(task) && /^TASK-[A-F0-9]{8}$/.test(live) ? live : "";
    }
    const draft = task.requestId;
    if (!task.pendingStrict && ["pending", "queued"].includes(requests.get(draft)?.state ?? task.cliStartState)) {
      if (/^start-[a-f0-9]{32}$/.test(draft || "")) return draft;
    }
    return "";
  }
  chatCancelBtn?.addEventListener("click", async () => {
    const task = findActiveTask();
    const ref = cancellableTaskRef(task);
    if (!ref || cancellingTask || window.confirm?.(`终止「${displayTaskTitle(task)}」？`) !== true) return;
    cancellingTask = true;
    chatCancelBtn.disabled = true;
    try {
      const result = await apiJson(`/api/tasks/${encodeURIComponent(ref)}/manage`, {
        method: "POST", body: { action: "cancel" },
      });
      if (result.ok && result.data?.state === "cancelled" && result.data?.taskRef === ref) {
        task.status = "cancelled";
        if (ref.startsWith("start-")) {
          task.cliStartState = "cancelled";
          report(ref, { state: "cancelled" });
          requests.delete(ref);
        } else {
          applyLiveTerminal(task, "cancelled");
        }
        if (modalStartRequestId === ref || modalFinalTaskRef === ref) closeApprovalModal();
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
      cancellingTask = false;
      chatCancelBtn.disabled = false;
      renderActiveWorkspace();
    }
  });
  taskRenameCancel?.addEventListener("click", () => taskRenameDialog.close());
  taskRenameDialog?.addEventListener("cancel", (event) => {
    if (taskRenameSave.disabled) event.preventDefault();
  });
  taskRenameForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!renameTarget || taskRenameSave.disabled) return;
    const { kind, projectId, ref } = renameTarget;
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
        const targetProj = projects.find((p) => p.id === projectId);
        if ((result.ok && result.data?.project) || result.unavailable) {
          if (targetProj) targetProj.name = result.data?.project?.name || title;
          renderSidebarTree();
          if (activeView === "task") renderActiveWorkspace();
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
    const targetProj = projects.find((p) => p.id === projectId);
    const targetTask = targetProj?.tasks.find((task) => task.id === ref || resolveTaskRef(task) === ref);
    if (targetTask && !isServerBackedTask(targetTask)) {
      targetTask.title = title;
      taskRenameStatus.hidden = true;
      renderSidebarTree();
      if (activeView === "task") renderActiveWorkspace();
      taskRenameDialog.close();
      showToast("已重命名会话", "ok");
      return;
    }
    const manageSeq = ++taskManageSeq;
    taskRenameStatus.hidden = true;
    taskRenameSave.disabled = taskRenameCancel.disabled = true;
    try {
      const result = await apiJson(`/api/tasks/${encodeURIComponent(ref)}/manage`, {
        method: "POST", body: { action: "rename", projectId, title },
      });
      let confirmed = false;
      if (manageSeq === taskManageSeq && result.ok && result.data?.state) {
        serverTaskStates.set(ref, result.data.state);
        persistLocalTaskStates();
        confirmed = true;
      } else if (result.unavailable || result.timedOut) {
        const synced = await loadProjects();
        const observed = serverTaskStates.get(ref);
        confirmed = Boolean(synced && observed?.project_id === projectId && !observed.deleted && observed.display_title === title);
      }
      if (confirmed) {
        renderSidebarTree();
        if (activeView === "task") renderActiveWorkspace();
        taskRenameDialog.close();
      } else {
        taskRenameStatus.textContent = (result.unavailable || result.timedOut) ? "保存结果待确认，请刷新核对" : "任务名称未保存";
        taskRenameStatus.hidden = false;
      }
    } finally {
      taskRenameSave.disabled = taskRenameCancel.disabled = false;
    }
  });

  async function manageTaskSession(proj, task, action, targetProjectId) {
    if (!proj || !task) return;
    if ((action === "delete" || action === "archive") && isProtectedActiveLiveTask(task)) {
      showToast(action === "delete" ? "运行中的当前主任务不能删除" : "运行中的当前主任务不能归档", "warn");
      return;
    }
    if (action === "delete" && window.confirm?.(`确定删除会话「${displayTaskTitle(task)}」？此操作无法撤销。`) !== true) return;
    const manageSeq = ++taskManageSeq;
    const manageRef = resolveTaskRef(task) || task.requestId || task.id;
    if (!isServerBackedTask(task)) {
      if (action === "move" && targetProjectId) {
        const destProj = projects.find((p) => p.id === targetProjectId);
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
        if (activeView === "task") renderActiveWorkspace();
        if (activeDrawer === "archive") renderArchiveDrawer();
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
        archivedLiveTasks.delete(task.id);
        clearTaskEphemeralState(task.id);
        if (activeTaskId === task.id) {
          activeTaskId = "";
          const nextTask = proj.tasks.find((item) => !item.archived);
          if (nextTask) selectTask(proj.id, nextTask.id);
          else createTaskInProject(proj.id);
        } else {
          renderSidebarTree();
        }
        if (activeDrawer === "archive") renderArchiveDrawer();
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
        if (manageSeq !== taskManageSeq) return;
        const st = serverTaskStates.get(manageRef) || serverTaskStates.get(task.id) || null;
        const confirmed = Boolean(synced && st && (
          (action === "delete" && Boolean(st.deleted))
          || (action === "archive" && !st.deleted && st.archived === true)
          || (action === "unarchive" && !st.deleted && st.archived === false)
          || (action === "move" && !st.deleted && targetProjectId && st.project_id === targetProjectId)
        ));
        if (confirmed) {
          if (action === "delete" || action === "archive") clearTaskEphemeralState(task.id);
          if (action === "delete" && activeTaskId === task.id) {
            activeTaskId = "";
            const nextTask = proj.tasks.find((t) => !t.archived);
            if (nextTask) {
              selectTask(proj.id, nextTask.id);
            } else {
              createTaskInProject(proj.id);
            }
          }
          if (action === "move") {
            const destProj = projects.find((p) => p.id === targetProjectId);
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
    if (manageSeq !== taskManageSeq) return;

    if (action === "move" && targetProjectId) {
      const destProj = projects.find((p) => p.id === targetProjectId);
      if (!destProj || destProj === proj) return;
      proj.tasks = proj.tasks.filter((t) => t !== task);
      task.projectId = destProj.id;
      task.archived = false;
      destProj.collapsed = false;
      destProj.tasks.unshift(task);
      const nextSt = res.data?.state || { task_id: manageRef, project_id: destProj.id, archived: false, deleted: false, title: task.title || "" };
      serverTaskStates.set(manageRef, nextSt);
      if (manageRef !== task.id) serverTaskStates.delete(task.id);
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
      const prevSt = serverTaskStates.get(manageRef) || serverTaskStates.get(task.id) || {};
      serverTaskStates.set(manageRef, {
        ...prevSt,
        task_id: manageRef,
        project_id: task.projectId || proj.id,
        archived: nextArchived,
        deleted: false,
        title: res.data?.state?.title || task.title || "",
      });
      if (manageRef !== task.id) serverTaskStates.delete(task.id);
      persistLocalTaskStates();
      renderSidebarTree();
      if (activeView === "task") renderActiveWorkspace();
      await loadProjects();
      showToast(nextArchived ? "已归档会话" : "已恢复会话", "ok");
      return;
    }

    if (action === "delete") {
      proj.tasks = proj.tasks.filter((t) => t !== task);
      archivedLiveTasks.delete(task.id);
      clearTaskEphemeralState(task.id);
      serverTaskStates.set(manageRef, { task_id: manageRef, project_id: proj.id, archived: false, deleted: true, title: "" });
      if (manageRef !== task.id) serverTaskStates.delete(task.id);
      persistLocalTaskStates();
      if (activeTaskId === task.id) {
        activeTaskId = "";
        const nextTask = proj.tasks.find((t) => !t.archived);
        if (nextTask) {
          selectTask(proj.id, nextTask.id);
        } else {
          createTaskInProject(proj.id);
        }
      } else {
        renderSidebarTree();
      }
      await loadProjects();
      showToast("已删除会话", "ok");
    }
  }

  function openTaskContextMenu(proj, task, clientX, clientY) {
    closeTaskContextMenu();
    const menu = node("div", "", "task-context-menu");
    menu.id = "task-context-menu";
    menu.setAttribute("role", "menu");
    const protectedActive = isProtectedActiveLiveTask(task);

    const renameBtn = node("button", "重命名任务", "task-ctx-item");
    renameBtn.type = "button";
    renameBtn.addEventListener("click", () => {
      closeTaskContextMenu();
      openTaskRename(proj, task);
    });
    menu.append(renameBtn);

    const archBtn = node("button", task.archived ? "取消归档" : "归档会话", "task-ctx-item");
    archBtn.type = "button";
    archBtn.disabled = protectedActive && !task.archived;
    if (archBtn.disabled) archBtn.title = "运行中主任务不可归档";
    archBtn.addEventListener("click", () => {
      closeTaskContextMenu();
      void manageTaskSession(proj, task, task.archived ? "unarchive" : "archive");
    });
    menu.append(archBtn);

    const otherProjects = task.originDeployment ? [] : projects.filter((p) => !p.folderDeleted && !p.archived && p.id !== proj.id);
    if (otherProjects.length) {
      menu.append(node("div", "移动到项目", "task-ctx-section"));
      for (const dest of otherProjects) {
        const moveBtn = node("button", dest.name || dest.id, "task-ctx-item");
        moveBtn.type = "button";
        moveBtn.addEventListener("click", () => {
          closeTaskContextMenu();
          void manageTaskSession(proj, task, "move", dest.id);
        });
        menu.append(moveBtn);
      }
    }

    menu.append(node("div", "", "task-ctx-section"));
    const delBtn = node("button", "删除会话", "task-ctx-item is-danger");
    delBtn.type = "button";
    delBtn.disabled = protectedActive;
    if (delBtn.disabled) delBtn.title = "运行中主任务不可删除";
    delBtn.addEventListener("click", () => {
      closeTaskContextMenu();
      void manageTaskSession(proj, task, "delete");
    });
    menu.append(delBtn);

    const hostRoot = document.querySelector(".workbench-v3") || document.body;
    hostRoot.append(menu);
    const maxW = typeof window.innerWidth === "number" ? window.innerWidth : 1280;
    const maxH = typeof window.innerHeight === "number" ? window.innerHeight : 800;
    const estH = Math.min(360, menu.offsetHeight || (menu.children.length * 32 + 24) || 240);
    const x = Math.max(8, Math.min(Number(clientX) || 24, maxW - 210));
    const y = Math.max(8, Math.min(Number(clientY) || 24, maxH - estH - 8));
    menu.style.left = x + "px";
    menu.style.top = y + "px";
    taskContextMenuEl = menu;
    if (protectedActive && !isPrimaryLiveSnapshotTask(task)) {
      void readHistoricalTaskStatus(task).then((verified) => {
        if (!verified || taskContextMenuEl !== menu) return;
        archBtn.disabled = delBtn.disabled = false;
        archBtn.removeAttribute("title");
        delBtn.removeAttribute("title");
      });
    }
  }

  document.addEventListener("pointerdown", (ev) => {
    if (taskContextMenuEl && !taskContextMenuEl.contains(ev.target)) {
      closeTaskContextMenu();
    }
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") closeTaskContextMenu();
  });
  window.addEventListener("resize", closeTaskContextMenu);

  function buildTaskNavRow(proj, task) {
    const row = node("div", "", "task-nav-row");
    const item = node(
      "button",
      "",
      "task-nav-item"
        + (activeView === "task" && task.id === activeTaskId ? " is-active" : "")
        + (task.archived ? " is-archived" : ""),
    );
    item.type = "button";
    item.dataset.taskId = task.id;
    const dot = node("span", "", "task-nav-dot" + (task.status === "approval" ? " is-approval" : task.status === "executing" || task.status === "queued" ? " is-executing" : task.status === "done" ? " is-done" : task.status === "cancelled" ? " is-cancelled" : task.status === "failed" ? " is-failed" : ""));
    item.append(dot, node("span", displayTaskTitle(task), "task-nav-label"));
    item.addEventListener("click", () => selectTask(proj.id, task.id));
    item.addEventListener("contextmenu", (ev) => {
      ev.preventDefault();
      openTaskContextMenu(proj, task, ev.clientX, ev.clientY);
    });

    const moreBtn = node("button", "⋯", "task-nav-more");
    moreBtn.type = "button";
    moreBtn.title = "会话操作（归档/移动/删除）";
    moreBtn.setAttribute("aria-label", "会话操作");
    moreBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const rect = moreBtn.getBoundingClientRect ? moreBtn.getBoundingClientRect() : { right: 180, bottom: 120 };
      openTaskContextMenu(proj, task, rect.right, rect.bottom);
    });
    row.append(item, moreBtn);
    return row;
  }

  function parseActivityTs(value) {
    if (!value) return 0;
    if (typeof value === "number") return Number.isFinite(value) ? value : 0;
    const parsed = Date.parse(String(value));
    return Number.isFinite(parsed) ? parsed : 0;
  }

  function taskActivityTs(task) {
    if (!task) return 0;
    const ref = resolveTaskRef(task) || task.id;
    const st = ref ? serverTaskStates.get(ref) : null;
    const lastEv = Array.isArray(task.events) && task.events.length ? task.events[task.events.length - 1] : null;
    return Math.max(
      parseActivityTs(task.lastActivityAt),
      parseActivityTs(task.updatedAt),
      parseActivityTs(task.createdAt),
      parseActivityTs(st?.last_activity_at),
      parseActivityTs(st?.last_message_at),
      parseActivityTs(st?.updated_at),
      parseActivityTs(lastEv?.ts || lastEv?.created_at),
    );
  }

  function projectActivityTs(proj) {
    if (!proj) return 0;
    let latest = parseActivityTs(proj.createdAt);
    for (const task of proj.tasks || []) {
      if (task.archived) continue;
      const ts = taskActivityTs(task);
      if (ts > latest) latest = ts;
    }
    return latest;
  }

  const activeProjectArchiveActions = new Set();
  let projectManageSeq = 0;

  function findNextVisibleProject() {
    return (projects || [])
      .filter((p) => p && !p.folderDeleted && !p.archived)
      .sort((a, b) => projectActivityTs(b) - projectActivityTs(a))[0] || null;
  }

  function resetToEmptyProjectState(nextProj) {
    saveActiveTaskEphemeralState();
    activeProjectId = nextProj?.id || "";
    activeTaskId = "";
    focusedRole = "";
    clearDiff();
    restoreActiveTaskEphemeralState("");
    syncComposerModeForTask(null);
    renderReviewResults();
  }

  function projectActionErrorCode(res) {
    return String(res?.data?.code || res?.data?.error_code || "");
  }

  async function deleteProjectFolder(proj) {
    if (!proj || proj.folderDeleted || activeProjectArchiveActions.has(proj.id)) return;
    if (window.confirm?.(`删除文件夹「${proj.name || proj.id}」？其历史会话将移至外层列表保留，不会删除本地目录。`) !== true) {
      return;
    }
    projectManageSeq += 1;
    activeProjectArchiveActions.add(proj.id);
    renderV5ArchivedProjectsList();
    let res;
    try {
      res = await apiJson("/api/projects/delete", {
        method: "POST",
        body: { project_id: proj.id },
      });
    } finally {
      activeProjectArchiveActions.delete(proj.id);
    }
    renderV5ArchivedProjectsList();
    if ((res.ok && res.data?.ok !== false) || res.unavailable) {
      proj.folderDeleted = true;
      proj.archived = false;
      proj.collapsed = true;
      renderSidebarTree();
      renderV5TasksActiveList();
      renderV5ArchivedProjectsList();
      if (activeView === "task") renderActiveWorkspace();
      showToast("已删除文件夹，历史会话保留在外层列表", "ok");
    } else if (projectActionErrorCode(res) === "project_has_active_tasks") {
      showToast("该项目仍有进行中任务，暂不可删除", "warn");
    } else {
      showToast("删除文件夹失败", "warn");
    }
  }

  async function archiveProjectFolder(proj) {
    if (!proj || proj.folderDeleted || proj.archived || activeProjectArchiveActions.has(proj.id)) return;
    projectManageSeq += 1;
    activeProjectArchiveActions.add(proj.id);
    let res;
    try {
      res = await apiJson("/api/projects/archive", {
        method: "POST",
        body: { project_id: proj.id },
      });
    } finally {
      activeProjectArchiveActions.delete(proj.id);
    }
    if (res.ok && res.data?.ok !== false) {
      const wasActive = activeProjectId === proj.id;
      proj.archived = true;
      proj.collapsed = true;
      if (wasActive) {
        const nextProj = findNextVisibleProject();
        const nextTask = nextProj ? ((nextProj.tasks || [])
          .filter((t) => !t.archived)
          .sort((a, b) => taskActivityTs(b) - taskActivityTs(a))[0] || (nextProj.tasks || [])[0] || null) : null;
        if (nextTask && activeView === "task") {
          selectTask(nextProj.id, nextTask.id);
        } else if (nextTask) {
          activeProjectId = nextProj.id;
          activeTaskId = nextTask.id;
        } else {
          resetToEmptyProjectState(nextProj || null);
        }
      }
      renderSidebarTree();
      renderV5TasksActiveList();
      renderV5ArchivedProjectsList();
      syncV5RailCounts();
      if (wasActive) renderActiveWorkspace();
      showToast("已归档文件夹，可在「任务管理」中恢复", "ok");
    } else if (projectActionErrorCode(res) === "project_has_active_tasks") {
      showToast("该项目仍有进行中任务，暂不可归档", "warn");
    } else {
      showToast("归档文件夹失败", "warn");
    }
  }

  async function unarchiveProjectFolder(proj) {
    if (!proj || proj.folderDeleted || !proj.archived || activeProjectArchiveActions.has(proj.id)) return;
    projectManageSeq += 1;
    activeProjectArchiveActions.add(proj.id);
    renderV5ArchivedProjectsList();
    let res;
    try {
      res = await apiJson("/api/projects/unarchive", {
        method: "POST",
        body: { project_id: proj.id },
      });
    } finally {
      activeProjectArchiveActions.delete(proj.id);
    }
    renderV5ArchivedProjectsList();
    if (res.ok && res.data?.ok !== false) {
      proj.archived = false;
      renderSidebarTree();
      renderV5TasksActiveList();
      renderV5ArchivedProjectsList();
      syncV5RailCounts();
      showToast("已恢复项目文件夹", "ok");
    } else {
      showToast("恢复项目文件夹失败", "warn");
    }
  }

  function openProjectContextMenu(proj, clientX, clientY) {
    closeTaskContextMenu();
    const menu = node("div", "", "task-context-menu");
    menu.id = "project-context-menu";
    menu.setAttribute("role", "menu");

    const renameBtn = node("button", "重命名文件夹", "task-ctx-item");
    renameBtn.type = "button";
    renameBtn.addEventListener("click", () => {
      closeTaskContextMenu();
      openProjectRename(proj);
    });
    menu.append(renameBtn);

    if (proj.id !== "proj-default") {
      const archiveBtn = node("button", "归档文件夹", "task-ctx-item");
      archiveBtn.type = "button";
      archiveBtn.addEventListener("click", () => {
        closeTaskContextMenu();
        void archiveProjectFolder(proj);
      });
      menu.append(archiveBtn);

      menu.append(node("div", "", "task-ctx-section"));
      const delBtn = node("button", "删除文件夹", "task-ctx-item is-danger");
      delBtn.type = "button";
      delBtn.addEventListener("click", () => {
        closeTaskContextMenu();
        void deleteProjectFolder(proj);
      });
      menu.append(delBtn);
    }

    const hostRoot = document.querySelector(".workbench-v3") || document.body;
    hostRoot.append(menu);
    const maxW = typeof window.innerWidth === "number" ? window.innerWidth : 1280;
    const maxH = typeof window.innerHeight === "number" ? window.innerHeight : 800;
    const estH = Math.min(200, menu.offsetHeight || 136);
    const x = Math.max(8, Math.min(Number(clientX) || 24, maxW - 210));
    const y = Math.max(8, Math.min(Number(clientY) || 24, maxH - estH - 8));
    menu.style.left = x + "px";
    menu.style.top = y + "px";
    taskContextMenuEl = menu;
  }

  function renderSidebarTree() {
    if (pendingProject !== activeProjectId) void loadPendingDrafts();
    if (!projectTree) return;
    const nodes = [];
    const q = sidebarSearchQuery.trim().toLowerCase();
    const taskMatchesQuery = (proj, task) => {
      if (!q) return true;
      const hay = [
        proj?.name || "",
        proj?.workspacePath || "",
        displayTaskTitle(task) || "",
        task?.id || "",
        task?.taskRef || "",
      ].join(" ").toLowerCase();
      return hay.includes(q);
    };
    const projectMatchesQuery = (proj) => {
      if (!q) return true;
      const hay = `${proj?.name || ""} ${proj?.workspacePath || ""}`.toLowerCase();
      return hay.includes(q);
    };
    const visibleProjects = projects
      .filter((p) => !p.folderDeleted && !p.archived)
      .sort((a, b) => projectActivityTs(b) - projectActivityTs(a));
    for (const proj of visibleProjects) {
      const projHit = projectMatchesQuery(proj);
      const matchedActive = proj.tasks
        .filter((t) => !t.archived && (projHit || taskMatchesQuery(proj, t)))
        .sort((a, b) => taskActivityTs(b) - taskActivityTs(a));
      const matchedArchived = proj.tasks
        .filter((t) => t.archived && (projHit || taskMatchesQuery(proj, t)))
        .sort((a, b) => taskActivityTs(b) - taskActivityTs(a));
      if (q && !projHit && !matchedActive.length) continue;

      const isCollapsed = q ? false : Boolean(proj.collapsed);
      const group = node("div", "", "project-group" + (isCollapsed ? " is-collapsed" : ""));
      const headRow = node("div", "", "v5-proj-head-row");
      const head = node("button", "", "project-group-head");
      head.type = "button";
      head.append(svgIcon("icon-chevron-down", "project-chevron"), svgIcon("icon-folder"), node("span", proj.name, "project-group-name"));
      head.addEventListener("click", () => {
        if (q) {
          // While searching, project groups are forced open; select matching task or select empty project without mutating collapsed state
          const firstMatch = matchedActive[0];
          if (firstMatch) {
            selectTask(proj.id, firstMatch.id);
          } else if (!proj.tasks.length) {
            createTaskInProject(proj.id, { preserveCollapsed: true });
          } else {
            activeProjectId = proj.id;
            renderSidebarTree();
          }
          return;
        }
        proj.collapsed = !proj.collapsed;
        if (!proj.collapsed && proj.id !== activeProjectId) {
          activeProjectId = proj.id;
          const visible = proj.tasks.filter((t) => !t.archived).sort((a, b) => taskActivityTs(b) - taskActivityTs(a));
          if (!visible.length && !proj.tasks.length) {
            createTaskInProject(proj.id);
            return;
          }
          selectTask(proj.id, (visible[0] || proj.tasks[0]).id);
          return;
        }
        renderSidebarTree();
      });
      head.addEventListener("contextmenu", (ev) => {
        ev.preventDefault();
        openProjectContextMenu(proj, ev.clientX, ev.clientY);
      });
      const projMore = node("button", "⋯", "proj-nav-more");
      projMore.type = "button";
      projMore.title = "文件夹操作";
      projMore.setAttribute("aria-label", "文件夹操作");
      projMore.addEventListener("click", (ev) => {
        ev.stopPropagation?.();
        const rect = typeof projMore.getBoundingClientRect === "function"
          ? projMore.getBoundingClientRect()
          : { right: ev?.clientX || 180, bottom: ev?.clientY || 120 };
        openProjectContextMenu(proj, rect.right, rect.bottom);
      });
      headRow.append(head, projMore);
      group.append(headRow);
      if (proj.workspacePath && !isCollapsed) {
        const metaText = proj.repoBranch ? `${proj.workspacePath} (${proj.repoBranch})` : proj.workspacePath;
        group.append(node("div", metaText, "project-group-meta"));
      }

      const list = node("div", "", "project-task-list");
      const activeTasks = matchedActive;
      const archivedTasks = matchedArchived;
      const folded = !q && activeTasks.length > 3 && !proj.showAllTasks;
      const shownActive = folded ? activeTasks.slice(0, 3) : activeTasks;
      for (const task of shownActive) {
        list.append(buildTaskNavRow(proj, task));
      }
      if (!q && activeTasks.length > 3) {
        const foldBtn = node("button", folded ? "···" : "收起", "task-fold-toggle");
        foldBtn.type = "button";
        foldBtn.title = folded ? `展开其余 ${activeTasks.length - 3} 个任务` : "收起任务列表";
        foldBtn.setAttribute("aria-label", foldBtn.title);
        foldBtn.addEventListener("click", () => {
          proj.showAllTasks = !proj.showAllTasks;
          renderSidebarTree();
        });
        list.append(foldBtn);
      }
      group.append(list);
      nodes.push(group);
    }

    const ungroupedEntries = [];
    for (const proj of projects) {
      if (!proj.folderDeleted || proj.archived) continue;
      for (const task of proj.tasks) {
        if (task.archived) continue;
        if (q && !taskMatchesQuery(proj, task)) continue;
        ungroupedEntries.push({ proj, task });
      }
    }
    ungroupedEntries.sort((a, b) => taskActivityTs(b.task) - taskActivityTs(a.task));
    if (ungroupedEntries.length) {
      const outerList = node("div", "", "sidebar-ungrouped-list" + (visibleProjects.length ? "" : " is-only"));
      for (const { proj, task } of ungroupedEntries) {
        outerList.append(buildTaskNavRow(proj, task));
      }
      nodes.push(outerList);
    }

    if (q && !nodes.length) {
      nodes.push(node("div", `未找到匹配「${sidebarSearchQuery.trim()}」的项目或会话`, "sidebar-search-empty"));
    }
    const pill = ensureV5RailActivePill();
    if (pill) nodes.unshift(pill);
    projectTree.replaceChildren(...nodes);
    positionV5RailActivePill();
    renderArchiveDrawer();
    renderV5ArchivedProjectsList();
    if (v5Layer2Open && v5Layer2Tab === "tasks") renderV5TasksActiveList();
    syncV5RailCounts();
  }

  const activeArchiveActions = new Set();

  function renderArchiveDrawer() {
    const listed = projects.filter((project) => !project.folderDeleted).flatMap((project) => project.tasks.filter((task) => task.archived)
      .map((task) => ({ project, task })));
    if (sidebarArchiveCount) sidebarArchiveCount.textContent = String(listed.length);
    if (!archiveDrawerBody || (activeDrawer !== "archive" && !(v5Layer2Open && v5Layer2Tab === "tasks"))) return;
    const cards = listed.map(({ project, task }) => {
      const card = node("article", "", "drawer-row-card archive-task");
      const read = node("button", displayTaskTitle(task), "archive-task-title");
      read.type = "button";
      read.addEventListener("click", () => {
        setDrawer("");
        selectTask(project.id, task.id);
      });
      const actions = node("div", "", "drawer-row-controls");
      for (const [action, text] of [["unarchive", "取消归档"], ["delete", "删除"]]) {
        const button = node("button", text, "button button-secondary");
        button.type = "button";
        button.disabled = activeArchiveActions.has(task.id) || (action === "delete" && isProtectedActiveLiveTask(task))
          || (action === "unarchive" && Boolean(project.archived));
        if (action === "unarchive" && project.archived) button.title = "所属项目已归档，请先恢复该项目";
        button.setAttribute("aria-label", text + "：" + displayTaskTitle(task));
        button.addEventListener("click", async () => {
          if (button.disabled || activeArchiveActions.has(task.id)) return;
          activeArchiveActions.add(task.id);
          renderArchiveDrawer();
          try { await manageTaskSession(project, task, action); }
          finally {
            activeArchiveActions.delete(task.id);
            renderArchiveDrawer();
          }
        });
        actions.append(button);
      }
      card.append(read, node("span", project.archived ? `${project.name}（项目已归档）` : project.name, "chat-msg-meta"), actions);
      return card;
    });
    archiveDrawerBody.replaceChildren(...(cards.length ? cards : [node("p", "暂无已归档任务", "chat-msg-meta")]));
  }

  function hostModeFor(role) {
    return isPullWorkerRole(role) ? "desktop" : hostModes?.[role]?.mode === "desktop" ? "desktop" : "cli";
  }

  function hostOrigin(role, actual = undefined) {
    const mode = isPullWorkerRole(role) ? "desktop" : actual === undefined ? hostModeFor(role) : actual;
    if (mode === "cli") return ["CLI", "icon-terminal", "cli"];
    if (mode === "desktop") return ["桌面", "icon-monitor", "desktop"];
    return ["方式未记录", "icon-activity", "muted"];
  }

  function jumpToHostBinding(role) {
    setDrawer("ops", { keepOpen: true });
    opsRebindRoleSelect.value = role;
    syncRebindRoleUi();
    opsRebindRoleSelect.focus({ preventScroll: true });
  }

  function renderHostModeSettings() {
    const activeRoles = dynamicModeRoles();
    const needsHostModes = activeRoles.some((role) => !hostModes?.[role]);
    if (needsHostModes && !hostModesLoading && !hostModesLoaded) {
      void loadHostModes();
    }
    for (const container of [sessionsHostModes, opsHostModes]) {
      if (!container) continue;
      const rows = activeRoles.map((role) => {
        const entry = hostModes?.[role];
        const current = hostModeFor(role);
        const row = node("div", "", "host-mode-row");
        row.dataset.role = role;
        const head = node("div", "", "host-mode-head");
        head.append(node("strong", humanRoleName(role)));
        const toggle = node("div", "", "host-mode-toggle");
        toggle.setAttribute("role", "group");
        toggle.setAttribute("aria-label", `${humanRoleName(role)} 执行方式`);
        for (const [mode, label] of [["cli", "CLI"], ["desktop", "桌面端"]]) {
          const button = node("button", label, "button button-secondary");
          button.type = "button";
          button.dataset.mode = mode;
          const desktopUnavailable = mode === "desktop" && entry && entry.desktopReady !== true && current !== "desktop";
          button.disabled = !entry || Boolean(changingHostMode) || mode === current || desktopUnavailable;
          if (desktopUnavailable && entry.desktopReason) {
            button.title = String(entry.desktopReason);
          }
          button.setAttribute("aria-pressed", String(mode === current));
          button.addEventListener("click", () => void changeHostMode(role, mode));
          toggle.append(button);
        }
        head.append(toggle);
        row.append(head);
        if (!entry) {
          const pending = hostModesLoading || !hostModesLoaded;
          row.append(node("p", pending ? "正在读取执行方式…" : "执行方式暂无法读取", "chat-msg-meta"));
        } else if (current === "desktop" && entry.desktopReady !== true) {
          row.append(node("p", "桌面端未连接，请先换绑或切回 CLI", "host-mode-warning"));
          if (latestOpsCard?.capabilities?.providerSwitch?.wired !== false
              && opsRebindRoleSelect && Array.from(opsRebindRoleSelect.options).some((option) => option.value === role)) {
            const bind = node("button", "去换绑", "button button-secondary");
            bind.type = "button";
            bind.addEventListener("click", () => jumpToHostBinding(role));
            row.append(bind);
          }
        } else if (current === "cli" && entry.cliReady !== true) {
          row.append(node("p", "CLI 未就绪，暂无法按此方式派工", "host-mode-warning"));
        }
        return row;
      });
      container.replaceChildren(...rows, node("p", "Kimi Work 由桌面端托管", "chat-msg-meta"));
    }
  }

  async function loadHostModes() {
    if (changingHostMode) return;
    const revision = ++hostModeRevision;
    hostModesInFlight += 1;
    hostModesLoading = true;
    if (!hostModes) renderHostModeSettings();
    let result = { ok: false, data: null };
    try {
      result = await apiJson("/api/hosts/mode");
    } finally {
      hostModesInFlight = Math.max(0, hostModesInFlight - 1);
      hostModesLoading = hostModesInFlight > 0;
    }
    if (revision !== hostModeRevision) return;
    hostModesLoaded = true;
    hostModes = result.ok && result.data?.roles && typeof result.data.roles === "object" ? result.data.roles : null;
    renderHostModeSettings();
    refreshHostOriginBadges();
    updateComposerModelUi();
    if (activeView === "task") renderKanban();
  }

  async function changeHostMode(role, mode) {
    if (changingHostMode || !dynamicModeRoles().includes(role) || !["cli", "desktop"].includes(mode)
        || !hostModes?.[role] || hostModeFor(role) === mode) return;
    changingHostMode = role;
    hostModeRevision += 1;
    const catalogRevBefore = hostsCatalogRevision;
    renderHostModeSettings();
    let acknowledged = false;
    try {
      const result = await apiJson("/api/hosts/mode", { method: "POST", body: { role, mode } });
      if (result.ok && result.data?.roles?.[role]?.mode === mode) {
        if (hostsCatalogRevision === catalogRevBefore) {
          hostModes = result.data.roles;
          acknowledged = true;
        }
        showToast("已保存执行方式，适用于后续派工", "ok");
      } else {
        showToast((result.unavailable || result.timedOut) ? "保存结果待核对" : "执行方式未保存", "warn");
      }
    } finally {
      changingHostMode = "";
      if (!acknowledged || hostsCatalogRevision !== catalogRevBefore) void loadHostModes();
      renderHostModeSettings();
      refreshHostOriginBadges();
      updateComposerModelUi();
      if (activeView === "task") renderActiveWorkspace();
    }
  }

  function setActiveView(view) {
    hideGanttTooltip();
    const prevView = activeView;
    const nextView = view === "quota" ? "quota" : "task";
    const wasChatVisible = isChatStreamVisible();
    if (nextView === "quota" && wasChatVisible) {
      saveActiveTaskScrollTop();
    }
    activeView = nextView;
    const isQuota = activeView === "quota";
    if (isQuota && activeDrawer) {
      setDrawer("");
      navQuotaBtn?.focus({ preventScroll: true });
    }
    splitPane.hidden = isQuota;
    if (quotaView) quotaView.hidden = !isQuota;
    if (navQuotaBtn) {
      navQuotaBtn.classList.toggle("is-active", isQuota);
      navQuotaBtn.setAttribute("aria-pressed", String(isQuota));
    }
    if (prevView !== activeView) {
      trackUiEvent("ui", "view_switch", { meta: { view: activeView } });
    }
    renderSidebarTree();
    if (isQuota) {
      lastRenderedChatTaskId = "";
      lastRenderedChatSig = "";
      lastRenderedChatItemKeys = new Set();
      void triggerAutoQuotaRefresh({ minIntervalMs: 3000 });
      renderQuotaDashboard();
      syncQuotaAutoRefreshTimer();
    } else {
      syncQuotaAutoRefreshTimer();
      renderActiveWorkspace();
      if (!wasChatVisible && activeTaskId) {
        scheduleTaskScrollRestore(activeTaskId);
      }
    }
    if (!v5Layer2SuppressSync) {
      if (isQuota) openV5Layer2("team", { fromQuotaView: true });
      else if (v5Layer2Open) closeV5Layer2({ keepDrawer: true, keepQuotaView: true });
    }
  }

  navQuotaBtn?.addEventListener("click", () => {
    const hostedInLayer2 = Boolean(
      quotaView
      && (quotaView.parentNode || (typeof quotaView.closest === "function" && quotaView.closest("#v5-slot-quota")))
    );
    if (hostedInLayer2) openV5Layer2("team");
    else setActiveView("quota");
    if (window.innerWidth <= U1_MOBILE_BREAKPOINT) {
      setMobileSidebarOpen(false);
      navQuotaBtn?.focus?.({ preventScroll: true });
    }
  });
  quotaBackBtn?.addEventListener("click", () => {
    if (v5Layer2Open) {
      closeV5Layer2();
      return;
    }
    setActiveView("task");
  });

  function _setBoundedMap(map, key, value, maxEntries = 64) {
    if (map.has(key)) map.delete(key);
    map.set(key, value);
    while (map.size > maxEntries) {
      const oldest = map.keys().next().value;
      if (oldest === undefined) break;
      map.delete(oldest);
    }
  }

  function clearTaskEphemeralState(taskId) {
    if (!taskId) return;
    taskDraftInputs.delete(taskId);
    taskScrollTops.delete(taskId);
    briefOpenByTask.delete(taskId);
    const prefix = `${taskId}::`;
    for (const k of Array.from(decisionPreviewByKey.keys())) {
      if (k.startsWith(prefix)) decisionPreviewByKey.delete(k);
    }
    for (const k of Array.from(sysFoldOpenByKey.keys())) {
      if (k.startsWith(prefix)) sysFoldOpenByKey.delete(k);
    }
    if (pendingScrollRestoreTaskId === taskId) pendingScrollRestoreTaskId = "";
    if (activeTaskId === taskId && message) {
      message.value = "";
      message.style.height = "auto";
    }
  }

  function isChatStreamVisible() {
    return Boolean(
      stream
      && activeView === "task"
      && !boardFullscreen
      && !mobileBoardOpen
      && !splitPane.hidden
      && ((stream.clientHeight || 0) > 0 || (stream.scrollTop || 0) > 0),
    );
  }

  function saveActiveTaskScrollTop() {
    if (!activeTaskId || !isChatStreamVisible()) return;
    if (pendingScrollRestoreTaskId === activeTaskId) return;
    const top = stream.scrollTop || 0;
    const canScroll = (stream.scrollHeight || 0) > (stream.clientHeight || 0);
    if (top === 0 && !canScroll && !taskScrollTops.has(activeTaskId)) return;
    _setBoundedMap(taskScrollTops, activeTaskId, top);
  }

  function applyTaskScrollNow(taskId, { keepPending = false } = {}) {
    if (!stream || !taskId || activeTaskId !== taskId) return false;
    if (!isChatStreamVisible()) {
      pendingScrollRestoreTaskId = taskId;
      return false;
    }
    const hasSaved = taskScrollTops.has(taskId);
    const targetTop = hasSaved ? (taskScrollTops.get(taskId) || 0) : (stream.scrollHeight || 0);
    suppressScrollCapture = true;
    try {
      stream.scrollTop = targetTop;
    } finally {
      suppressScrollCapture = false;
    }
    if (!keepPending && pendingScrollRestoreTaskId === taskId) pendingScrollRestoreTaskId = "";
    return true;
  }

  function scheduleTaskScrollRestore(taskId) {
    if (!stream || !taskId) return;
    scrollRestoreSeq += 1;
    const seq = scrollRestoreSeq;
    if (!isChatStreamVisible()) {
      pendingScrollRestoreTaskId = taskId;
      return;
    }
    pendingScrollRestoreTaskId = taskId;
    applyTaskScrollNow(taskId, { keepPending: true });
    window.requestAnimationFrame(() => {
      if (seq !== scrollRestoreSeq || activeTaskId !== taskId) return;
      applyTaskScrollNow(taskId);
    });
  }

  function saveActiveTaskEphemeralState() {
    if (!activeTaskId) return;
    if (message) {
      if (message.value) _setBoundedMap(taskDraftInputs, activeTaskId, message.value);
      else taskDraftInputs.delete(activeTaskId);
    }
    saveActiveTaskScrollTop();
  }

  function restoreActiveTaskEphemeralState(taskId) {
    if (message) {
      const saved = taskDraftInputs.get(taskId) || "";
      if (message.value !== saved) {
        message.value = saved;
        message.style.height = "auto";
        if (saved) message.style.height = Math.min(message.scrollHeight, 180) + "px";
      }
    }
    if (stream) {
      scheduleTaskScrollRestore(taskId);
    }
  }

  if (stream) {
    stream.addEventListener("scroll", () => {
      if (suppressScrollCapture || !activeTaskId) return;
      saveActiveTaskScrollTop();
    }, { passive: true });
  }

  if (message) {
    message.addEventListener("input", () => {
      if (!activeTaskId) return;
      if (message.value) _setBoundedMap(taskDraftInputs, activeTaskId, message.value);
      else taskDraftInputs.delete(activeTaskId);
    });
  }

  if (sidebarSearchInput) {
    const syncSearch = () => {
      sidebarSearchQuery = sidebarSearchInput.value || "";
      if (sidebarSearchClear) sidebarSearchClear.hidden = !sidebarSearchQuery.trim();
      renderSidebarTree();
    };
    sidebarSearchInput.addEventListener("input", syncSearch);
    sidebarSearchInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && sidebarSearchInput.value) {
        ev.preventDefault();
        ev.stopPropagation();
        sidebarSearchInput.value = "";
        syncSearch();
      }
    });
    sidebarSearchClear?.addEventListener("click", () => {
      sidebarSearchInput.value = "";
      syncSearch();
      sidebarSearchInput.focus();
    });
  }

  function switchActiveTaskIds(nextProjectId, nextTaskId, { clearOldDraft = false } = {}) {
    const prevTaskId = activeTaskId;
    if (prevTaskId && prevTaskId !== nextTaskId) {
      if (clearOldDraft) clearTaskEphemeralState(prevTaskId);
      else saveActiveTaskEphemeralState();
    }
    activeProjectId = nextProjectId;
    activeTaskId = nextTaskId;
    if (prevTaskId !== nextTaskId) {
      restoreActiveTaskEphemeralState(nextTaskId);
      return true;
    }
    return false;
  }

  function selectTask(projectId, taskId) {
    const isSameTask = activeTaskId === taskId && activeProjectId === projectId;
    const wasChatVisible = isChatStreamVisible();
    const liveScrollTop = isSameTask && wasChatVisible ? stream.scrollTop : null;
    if (activeTaskId && activeTaskId !== taskId) {
      saveActiveTaskEphemeralState();
    } else if (isSameTask && liveScrollTop !== null) {
      const canScroll = (stream.scrollHeight || 0) > (stream.clientHeight || 0);
      if (liveScrollTop > 0 || canScroll || taskScrollTops.has(taskId)) {
        _setBoundedMap(taskScrollTops, taskId, liveScrollTop);
      }
    }
    activeProjectId = projectId;
    activeTaskId = taskId;
    focusedRole = "";
    status.textContent = "";
    const targetTask = findActiveTask();
    syncComposerModeForTask(targetTask);
    reviewRequestSeq += 1;
    syncReviewRunButtonState();
    if (reviewStatus) reviewStatus.textContent = "";
    renderReviewResults();
    clearDiff();
    if (targetTask) {
      const eff = getEffectiveSnapshot(targetTask);
      updateDiff(eff.snapshot, Array.isArray(eff.snapshot?.agents) ? eff.snapshot.agents : []);
      void loadTaskMessages(targetTask);
      if (!isPrimaryLiveSnapshotTask(targetTask)) {
        void loadHistoricalSnapshot(targetTask);
      }
    }
    if (activeView !== "task") {
      setActiveView("task");
    } else {
      renderSidebarTree();
      renderActiveWorkspace();
    }
    if (!isSameTask) {
      restoreActiveTaskEphemeralState(taskId);
    } else if (liveScrollTop !== null || (!wasChatVisible && isChatStreamVisible())) {
      scheduleTaskScrollRestore(taskId);
    }
    if (window.innerWidth <= U1_MOBILE_BREAKPOINT) setMobileSidebarOpen(false);
  }

  function buildDraftTask(projectId) {
    taskCounter += 1;
    const nowIso = new Date().toISOString();
    const randPart = (typeof crypto !== "undefined" && crypto?.randomUUID)
      ? crypto.randomUUID().replace(/-/g, "")
      : (Date.now().toString(36) + Math.random().toString(36).slice(2, 10));
    return {
      id: `task-${taskCounter}-${randPart.slice(-12)}`,
      discussionId: `disc-${randPart.slice(0, 12)}-${taskCounter}`,
      projectId: projectId || "",
      kind: "draft",
      title: "新任务",
      status: "draft",
      createdAt: nowIso,
      lastActivityAt: nowIso,
      events: [],
      draftTurns: [],
      discussionState: null,
      draft: null,
      leadPlan: null,
      pinnedRoles: new Set(getV5PreferredRoles()),
      reviewResult: null,
      requestId: "",
    };
  }

  function createTaskInProject(projectId, { preserveCollapsed = false } = {}) {
    let proj = projects.find((p) => p.id === projectId) || findActiveProject();
    if (proj?.archived) {
      const nextProj = findNextVisibleProject();
      if (!nextProj) {
        showToast("当前项目已归档，请先恢复或新建项目", "warn");
        return null;
      }
      proj = nextProj;
    }
    if (!proj) {
      showToast("当前项目已归档，请先恢复或新建项目", "warn");
      return null;
    }
    if (!proj.folderDeleted && !preserveCollapsed && !sidebarSearchQuery.trim()) proj.collapsed = false;
    const nextTask = buildDraftTask(proj.id);
    proj.tasks.unshift(nextTask);
    selectTask(proj.id, nextTask.id);
    message.focus();
    return nextTask;
  }

  function openProjectModal() {
    setComposerModelPopoverOpen(false);
    if (!projectModal) return;
    if (projectNameInput) projectNameInput.value = "";
    if (projectWorkspaceInput) projectWorkspaceInput.value = "";
    if (projectBranchInput) projectBranchInput.value = "";
    if (projectModalFeedback) {
      projectModalFeedback.hidden = true;
      projectModalFeedback.textContent = "";
      projectModalFeedback.className = "approval-modal-feedback";
    }
    projectModal.hidden = false;
    projectModal.classList.add("is-open");
    projectNameInput?.focus({ preventScroll: true });
  }

  function closeProjectModal() {
    if (!projectModal || projectModal.hidden) return;
    projectModal.classList.remove("is-open");
    const finish = () => { if (!projectModal.classList.contains("is-open")) projectModal.hidden = true; };
    if (reducedMotion.matches) finish();
    else window.setTimeout(finish, 180);
  }

  function formatProjectError(data) {
    const code = String(data?.code || data?.error || data?.detail || "");
    if (/workspace_path/i.test(code)) return "请输入有效的本地绝对路径（例如 D:\\Work\\project）。";
    if (/name_empty|name_too_long/i.test(code)) return "项目名称不能为空，且不超过 120 字。";
    if (/project_id_conflict/i.test(code)) return "项目标识已存在，请换一个名称重试。";
    return "创建项目失败，请检查输入后重试。";
  }

  newProjectBtn?.addEventListener("click", () => openProjectModal());
  projectModalClose?.addEventListener("click", closeProjectModal);
  projectModalCancel?.addEventListener("click", closeProjectModal);
  projectModal?.addEventListener("click", (event) => {
    if (event.target === projectModal) closeProjectModal();
  });

  projectCreateForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const name = String(projectNameInput?.value || "").trim();
    const workspacePath = String(projectWorkspaceInput?.value || "").trim();
    const repoBranch = String(projectBranchInput?.value || "").trim();
    if (!name) {
      if (projectModalFeedback) {
        projectModalFeedback.textContent = "请填写项目名称。";
        projectModalFeedback.className = "approval-modal-feedback is-warn";
        projectModalFeedback.hidden = false;
      }
      projectNameInput?.focus();
      return;
    }

    if (projectModalSubmit) projectModalSubmit.disabled = true;
    const res = await apiJson("/api/projects", {
      method: "POST",
      body: { name, workspace_path: workspacePath, repo_branch: repoBranch },
    });
    if (projectModalSubmit) projectModalSubmit.disabled = false;

    if (res.ok && res.data?.ok !== false) {
      const p = res.data?.project || res.data || {};
      const pid = p.project_id || p.id || ("proj-" + (++projectCounter));
      let proj = projects.find((item) => item.id === pid);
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
        projects.push(proj);
      }
      closeProjectModal();
      selectTask(proj.id, proj.tasks[0]?.id || "");
      showToast(`已创建本地项目分组「${proj.name}」（仅工作台本地视图）`, "ok");
      return;
    }

    if (res.unavailable) {
      projectCounter += 1;
      const localPid = "proj-" + projectCounter;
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
      projects.push(localProj);
      closeProjectModal();
      selectTask(localProj.id, firstTask.id);
      showToast("离线预览：项目仅保存在当前页面", "warn");
      return;
    }

    if (projectModalFeedback) {
      projectModalFeedback.textContent = formatProjectError(res.data);
      projectModalFeedback.className = "approval-modal-feedback is-danger";
      projectModalFeedback.hidden = false;
    }
  });

  async function loadProjects() {
    const seqBefore = taskManageSeq;
    const projSeqBefore = projectManageSeq;
    const readAuthEpoch = () => (typeof remoteAuthEpoch === "number" ? remoteAuthEpoch : 0);
    const authEpochBefore = readAuthEpoch();
    const retryDelaysMs = [1000, 2000, 4000];
    let res = await apiJson("/api/projects?include_archived=1", { timeoutMs: 20000 });
    if (authEpochBefore !== readAuthEpoch()) return false;
    for (let retry = 0; retry < retryDelaysMs.length; retry++) {
      if (!(res.networkError || res.status === 0)) break;
      if (authEpochBefore !== readAuthEpoch() || (remoteSessionActive && !remoteSessionAuthenticated)) return false;
      await new Promise((resolve) => window.setTimeout(resolve, retryDelaysMs[retry]));
      if (authEpochBefore !== readAuthEpoch() || (remoteSessionActive && !remoteSessionAuthenticated)) return false;
      res = await apiJson("/api/projects?include_archived=1", { timeoutMs: 20000 });
      if (authEpochBefore !== readAuthEpoch()) return false;
    }
    if (res.networkError || res.status === 0) {
      if (authEpochBefore !== readAuthEpoch()) return false;
      showToast("拉取项目与会话超时，请稍后刷新重试", "error");
      return false;
    }
    if (!res.ok || !res.data) return false;
    const list = Array.isArray(res.data.projects) ? res.data.projects
      : Array.isArray(res.data.items) ? res.data.items
      : Array.isArray(res.data) ? res.data : null;
    if (!list) return false;
    const activeIds = new Set();
    for (const raw of list) {
      if (!raw || typeof raw !== "object") continue;
      const pid = raw.project_id || raw.id;
      if (!pid) continue;
      activeIds.add(pid);
      const existing = projects.find((p) => p.id === pid);
      if (existing) {
        existing.name = raw.name || existing.name;
        existing.workspacePath = raw.workspace_path ?? existing.workspacePath ?? "";
        existing.repoBranch = raw.repo_branch ?? existing.repoBranch ?? "";
        existing.createdAt = raw.created_at || existing.createdAt || "";
        if (projSeqBefore === projectManageSeq && !activeProjectArchiveActions.has(existing.id)) {
          existing.folderDeleted = Boolean(raw.deleted);
          existing.archived = Boolean(raw.archived);
        }
      } else {
        projects.push({
          id: pid,
          name: raw.name || pid,
          workspacePath: raw.workspace_path || "",
          repoBranch: raw.repo_branch || "",
          createdAt: raw.created_at || "",
          collapsed: true,
          folderDeleted: Boolean(raw.deleted),
          archived: Boolean(raw.archived),
          showAllTasks: false,
          tasks: [],
        });
      }
    }
    for (const existing of projects) {
      if (!activeIds.has(existing.id) && projSeqBefore === projectManageSeq && !activeProjectArchiveActions.has(existing.id)) {
        existing.folderDeleted = true;
        existing.archived = false;
        existing.collapsed = true;
      }
    }
    if (Array.isArray(res.data.deletedDraftDiscussions)) {
      for (const item of res.data.deletedDraftDiscussions) {
        if (typeof item === "string" && item.trim()) deletedDraftDiscussionIds.add(item.trim());
      }
    }
    if (seqBefore === taskManageSeq && res.data.taskStates && typeof res.data.taskStates === "object") {
      for (const [tid, st] of Object.entries(res.data.taskStates)) {
        if (!st || typeof st !== "object") continue;
        serverTaskStates.set(tid, st);
        let existingTask = findTaskByRef(tid) || projects.flatMap((p) => p.tasks).find((t) => t.id === tid);
        if (st.request_id && tid.startsWith("TASK-")) {
          const pendingProject = projects.find((p) => p.tasks.some((t) => t.id === st.request_id));
          const pendingTask = pendingProject?.tasks.find((t) => t.id === st.request_id);
          if (pendingTask) {
            if (existingTask) {
              const seen = new Set(existingTask.events.map((event) => event.cliMessageId));
              existingTask.events.unshift(...pendingTask.events.filter((event) => !seen.has(event.cliMessageId)));
              existingTask.messageCursor = 0;
              pendingProject.tasks = pendingProject.tasks.filter((t) => t !== pendingTask);
            } else {
              pendingTask.kind = "live";
              pendingTask.status = "executing";
              pendingTask.taskRef = pendingTask.liveTaskId = tid;
              pendingTask.id = "live:" + tid;
              existingTask = pendingTask;
            }
            if (activeTaskId === st.request_id) activeTaskId = existingTask.id;
            serverTaskStates.delete(st.request_id);
          }
        }
        if (!existingTask) {
          if (st.deleted || !st.project_id || tid === "task-welcome") continue;
          const isLivePrefixed = tid.toLowerCase().startsWith("live:");
          const bareRef = isLivePrefixed ? tid.slice(5) : tid;
          const looksLikeTaskRef = isLivePrefixed || bareRef.startsWith("TASK-");
          let targetProj = projects.find((p) => p.id === st.project_id);
          if (!targetProj) {
            targetProj = {
              id: st.project_id,
              name: "",
              workspacePath: "",
              repoBranch: "",
              createdAt: "",
              collapsed: true,
              folderDeleted: true,
              archived: false,
              showAllTasks: false,
              tasks: [],
            };
            projects.push(targetProj);
          }
          const restoredTask = {
            id: looksLikeTaskRef ? "live:" + bareRef : tid,
            projectId: targetProj.id,
            kind: looksLikeTaskRef ? "live" : "draft",
            taskRef: looksLikeTaskRef ? bareRef : tid,
            liveTaskId: looksLikeTaskRef ? bareRef : undefined,
            title: st.display_title || st.title || tid,
            status: looksLikeTaskRef ? (st.request_id && !st.origin_deployment ? "executing" : "done")
              : cliDraftStatus(st.start_state),
            archived: Boolean(st.archived),
            updatedAt: st.updated_at || "",
            lastActivityAt: st.last_activity_at || st.last_message_at || st.updated_at || "",
            originDeployment: typeof st.origin_deployment === "string" ? st.origin_deployment : "",
            hasSnapshot: Boolean(st.has_snapshot),
            events: [],
            draftTurns: [],
            discussionState: null,
            draft: null,
            leadPlan: null,
            pinnedRoles: new Set(),
            requestId: st.origin_deployment ? "" : (st.request_id || ""),
            cliStartState: st.start_state || "",
          };
          applyLiveTerminal(restoredTask, st.terminal_state);
          targetProj.tasks.push(restoredTask);
          continue;
        }
        applyLiveTerminal(existingTask, st.terminal_state);
        if (st.updated_at) existingTask.updatedAt = st.updated_at;
        const nextAct = st.last_activity_at || st.last_message_at || st.updated_at || "";
        if (parseActivityTs(nextAct) > parseActivityTs(existingTask.lastActivityAt)) {
          existingTask.lastActivityAt = nextAct;
        }
        if (typeof st.origin_deployment === "string" && st.origin_deployment) {
          existingTask.originDeployment = st.origin_deployment;
        }
        if (st.has_snapshot !== undefined) {
          existingTask.hasSnapshot = Boolean(st.has_snapshot);
        }
        let curProj = projects.find((p) => p.tasks.includes(existingTask));
        if (!curProj && !st.deleted) {
          const owner = projects.find((p) => p.id === st.project_id);
          if (owner) {
            existingTask.projectId = owner.id;
            owner.tasks.push(existingTask);
            archivedLiveTasks.delete(existingTask.id);
            curProj = owner;
          }
        }
        if (st.deleted && !isProtectedActiveLiveTask(existingTask)) {
          if (curProj) curProj.tasks = curProj.tasks.filter((t) => t !== existingTask);
          archivedLiveTasks.delete(existingTask.id);
          continue;
        }
        existingTask.archived = Boolean(st.archived);
        if (!existingTask.taskRef) existingTask.taskRef = tid;
        if (st.request_id) {
          existingTask.requestId = st.request_id;
          existingTask.cliStartState = st.start_state;
          if (existingTask.kind !== "live") {
            existingTask.status = cliDraftStatus(st.start_state);
          }
        }
        if (st.project_id && curProj && curProj.id !== st.project_id) {
          const destProj = projects.find((p) => p.id === st.project_id);
          if (destProj) {
            curProj.tasks = curProj.tasks.filter((t) => t !== existingTask);
            existingTask.projectId = destProj.id;
            destProj.tasks.unshift(existingTask);
            if (activeTaskId === existingTask.id) activeProjectId = destProj.id;
          }
        }
      }
      persistLocalTaskStates();
    }
    const activeProj = projects.find((p) => p.id === activeProjectId);
    if (activeProj && activeProj.archived && !activeProj.folderDeleted) {
      const curTask = (activeProj.tasks || []).find((t) => t.id === activeTaskId) || null;
      if (!curTask?.archived) {
        const nextProj = (projects || [])
          .filter((p) => p && !p.folderDeleted && !p.archived)
          .sort((a, b) => (typeof projectActivityTs === "function" ? projectActivityTs(b) - projectActivityTs(a) : 0))[0] || null;
        const nextTasks = nextProj && Array.isArray(nextProj.tasks) ? nextProj.tasks : [];
        const nextTask = nextTasks
          .filter((t) => !t.archived)
          .sort((a, b) => (typeof taskActivityTs === "function" ? taskActivityTs(b) - taskActivityTs(a) : 0))[0]
          || nextTasks[0] || null;
        if (nextTask && activeView === "task" && typeof selectTask === "function") {
          selectTask(nextProj.id, nextTask.id);
        } else if (nextTask) {
          activeProjectId = nextProj.id;
          activeTaskId = nextTask.id;
        } else {
          resetToEmptyProjectState(nextProj);
        }
      }
    }
    renderSidebarTree();
    if (activeView === "task") {
      renderActiveWorkspace();
      const viewedTask = findActiveTask();
      if (!isPrimaryLiveSnapshotTask(viewedTask)) void readHistoricalTaskStatus(viewedTask);
    }
    return true;
  }

  newTaskBtn?.addEventListener("click", () => {
    createTaskInProject(activeProjectId);
  });

  let activeSplitterCancel = null;
  function cancelActiveSplitterDrag() {
    if (typeof activeSplitterCancel === "function") {
      const fn = activeSplitterCancel;
      activeSplitterCancel = null;
      fn();
    }
  }

  function getSidebarWidthBounds() {
    const totalW = (typeof shell.getBoundingClientRect === "function" ? shell.getBoundingClientRect().width : 0) || window.innerWidth || 1280;
    const minW = 180;
    const maxW = Math.max(minW, Math.min(440, Math.floor(totalW - 560)));
    return { minW, maxW, totalW };
  }

  function getChatPctBounds() {
    const splitW = (typeof splitPane.getBoundingClientRect === "function" ? splitPane.getBoundingClientRect().width : 0) || 0;
    const boardMin = window.innerWidth <= 1050 ? 220 : 260;
    const chatMin = window.innerWidth <= 1050 ? 220 : 260;
    let minPct = 26;
    let maxPct = 62;
    if (splitW > 0) {
      const dynMin = Math.ceil((chatMin / splitW) * 1000) / 10;
      const dynMax = Math.floor(((splitW - 7 - boardMin) / splitW) * 1000) / 10;
      minPct = Math.max(26, Math.min(55, dynMin));
      maxPct = Math.max(minPct, Math.min(62, dynMax));
    }
    return { minPct, maxPct };
  }

  function syncSidebarExpandVisibility() {
    const isMobile = window.innerWidth <= U1_MOBILE_BREAKPOINT;
    const showExpand = isMobile
      ? !shell.classList.contains("is-mobile-sidebar-open")
      : shell.classList.contains("is-sidebar-collapsed");
    if (sidebarExpandBtn) sidebarExpandBtn.hidden = !showExpand;
    if (quotaSidebarExpand) quotaSidebarExpand.hidden = !showExpand;
  }

  function setMobileSidebarOpen(open, { moveFocus = false } = {}) {
    const isOpen = Boolean(open);
    const wasOpen = shell.classList.contains("is-mobile-sidebar-open");
    shell.classList.toggle("is-mobile-sidebar-open", isOpen);
    if (mobileSidebarBackdrop) mobileSidebarBackdrop.hidden = !isOpen;
    syncSidebarExpandVisibility();
    if (!moveFocus && wasOpen === isOpen) return;
    if (isOpen && moveFocus) {
      (sidebarSearchInput || sidebarCollapseBtn)?.focus?.();
    } else if (!isOpen && wasOpen) {
      const sbEl = document.getElementById("project-sidebar");
      const active = document.activeElement;
      if (moveFocus || (sbEl && active && sbEl.contains?.(active))) {
        const target = activeView === "quota" ? quotaSidebarExpand : sidebarExpandBtn;
        if (target && !target.hidden) target.focus?.();
      }
    }
  }
  mobileSidebarBackdrop?.addEventListener("click", () => setMobileSidebarOpen(false, { moveFocus: true }));

  function setMobileBoardOpen(open, { moveFocus = false, exitFullscreen = false } = {}) {
    const wasOpen = mobileBoardOpen;
    const wasChatVisible = isChatStreamVisible();
    const nextOpen = Boolean(open);
    if (nextOpen && wasChatVisible) {
      saveActiveTaskScrollTop();
    }
    mobileBoardOpen = nextOpen;
    splitPane.classList.toggle("is-mobile-board", mobileBoardOpen);
    mobilePaneToggle?.setAttribute("aria-pressed", String(mobileBoardOpen));
    if (!mobileBoardOpen && exitFullscreen && boardFullscreen) {
      boardFullscreen = false;
      splitPane.classList.remove("is-board-fullscreen");
      if (boardUnfoldChat) boardUnfoldChat.hidden = true;
      boardFullscreenBtn?.setAttribute("aria-pressed", "false");
    }
    if (!mobileBoardOpen && !wasChatVisible && activeTaskId && isChatStreamVisible()) {
      scheduleTaskScrollRestore(activeTaskId);
    }
    if (wasOpen === mobileBoardOpen) return;
    if (mobileBoardOpen && moveFocus) {
      mobileBackChatBtn?.focus?.();
    } else if (!mobileBoardOpen) {
      const bpEl = document.getElementById("todos-board-pane");
      const active = document.activeElement;
      if (moveFocus || (bpEl && active && bpEl.contains?.(active))) {
        mobilePaneToggle?.focus?.();
      }
    }
  }
  mobilePaneToggle?.addEventListener("click", () => setMobileBoardOpen(true, { moveFocus: true }));
  mobileBackChatBtn?.addEventListener("click", () => setMobileBoardOpen(false, { moveFocus: true, exitFullscreen: true }));

  function applyResponsiveClamps() {
    if (window.innerWidth <= U1_MOBILE_BREAKPOINT) {
      cancelActiveSplitterDrag();
      shell.classList.remove("is-sidebar-collapsed");
      syncSidebarExpandVisibility();
      return;
    }
    setMobileSidebarOpen(false);
    setMobileBoardOpen(false);
    const { minW, maxW } = getSidebarWidthBounds();
    const effSidebar = Math.max(minW, Math.min(maxW, sidebarWidth));
    effectiveSidebarW = effSidebar;
    shell.style.setProperty("--sidebar-w", effSidebar + "px");
    sidebarSplitter?.setAttribute("aria-valuemax", String(maxW));
    sidebarSplitter?.setAttribute("aria-valuenow", String(Math.round(effSidebar)));
    const { minPct, maxPct } = getChatPctBounds();
    const effChat = Math.max(minPct, Math.min(maxPct, chatPct));
    effectiveChatPct = effChat;
    splitPane.style.setProperty("--chat-pct", effChat + "%");
    splitter?.setAttribute("aria-valuemin", String(Math.round(minPct)));
    splitter?.setAttribute("aria-valuemax", String(Math.round(maxPct)));
    splitter?.setAttribute("aria-valuenow", String(Math.round(effChat)));
    syncSidebarExpandVisibility();
  }

  function setSidebarCollapsed(collapsed) {
    if (window.innerWidth <= U1_MOBILE_BREAKPOINT) {
      setMobileSidebarOpen(!collapsed, { moveFocus: true });
      return;
    }
    if (collapsed) cancelActiveSplitterDrag();
    shell.classList.toggle("is-sidebar-collapsed", collapsed);
    applyResponsiveClamps();
  }
  sidebarCollapseBtn?.addEventListener("click", () => setSidebarCollapsed(true));
  sidebarExpandBtn?.addEventListener("click", () => setSidebarCollapsed(false));
  quotaSidebarExpand?.addEventListener("click", () => setSidebarCollapsed(false));

  function syncThemeUI() {
    document.body.dataset.theme = currentTheme;
    const isDark = currentTheme === "dark";
    railTheme?.setAttribute("aria-pressed", String(isDark));
    railThemeIcon?.setAttribute("href", isDark ? "#icon-sun" : "#icon-moon");
    if (boardThemeBtn) {
      boardThemeBtn.setAttribute("aria-pressed", String(isDark));
      boardThemeBtn.title = isDark ? "切换为浅色主题" : "切换为深色主题";
      if (boardThemeIcon) boardThemeIcon.setAttribute("href", isDark ? "#icon-sun" : "#icon-moon");
      if (boardThemeLabel) boardThemeLabel.textContent = isDark ? "浅色" : "深色";
      else boardThemeBtn.textContent = isDark ? "浅色" : "深色";
    }
    try { window.localStorage.setItem("teamup_v4_theme", currentTheme); } catch {}
  }
  function toggleTheme() {
    currentTheme = currentTheme === "dark" ? "light" : "dark";
    syncThemeUI();
  }
  syncThemeUI();
  railTheme?.addEventListener("click", toggleTheme);
  boardThemeBtn?.addEventListener("click", toggleTheme);

  function setBoardFullscreen(full) {
    const nextFull = Boolean(full);
    const wasChatVisible = isChatStreamVisible();
    if (nextFull && wasChatVisible) {
      saveActiveTaskScrollTop();
    }
    if (nextFull) cancelActiveSplitterDrag();
    boardFullscreen = nextFull;
    splitPane.classList.toggle("is-board-fullscreen", nextFull);
    if (boardUnfoldChat) boardUnfoldChat.hidden = !nextFull;
    boardFullscreenBtn?.setAttribute("aria-pressed", String(nextFull));
    if (!nextFull && mobileBoardOpen) {
      mobileBoardOpen = false;
      splitPane.classList.remove("is-mobile-board");
      mobilePaneToggle?.setAttribute("aria-pressed", "false");
    }
    if (!nextFull) {
      applyResponsiveClamps();
      if (!wasChatVisible && activeTaskId && isChatStreamVisible()) {
        scheduleTaskScrollRestore(activeTaskId);
      }
    }
  }
  boardFullscreenBtn?.addEventListener("click", () => setBoardFullscreen(!boardFullscreen));
  boardUnfoldChat?.addEventListener("click", () => setBoardFullscreen(false));
  window.addEventListener("resize", applyResponsiveClamps);
  window.addEventListener("blur", cancelActiveSplitterDrag);
  applyResponsiveClamps();

  const drawerRegistry = [
    ["review", review, railReview, reviewClose],
    ["sessions", sessionsDrawer, railSessions, sessionsDrawerClose],
    ["ops", opsDrawer, navOpsBtn, opsDrawerClose],
    ["analytics", analyticsDrawer, navAnalyticsBtn, analyticsDrawerClose],
    ["approvals", approvalsDrawer, navApprovalsBtn, approvalsDrawerClose],
    ["blueprint", blueprintDrawer, null, blueprintDrawerClose],
    ["drafts", draftsDrawer, navPendingDraftsBtn, draftsDrawerClose],
    ["archive", archiveDrawer, navArchivedBtn, archiveDrawerClose],
  ];

  function setDrawerState(el, open) {
    if (!el) return;
    const prevTimer = drawerTimers.get(el);
    if (prevTimer) { window.clearTimeout(prevTimer); drawerTimers.delete(el); }
    if (open) {
      el.hidden = false;
      el.classList.add("is-open");
      return;
    }
    el.classList.remove("is-open");
    if (reducedMotion.matches || el.hidden) { el.hidden = true; return; }
    const entry = drawerRegistry.find(([, nodeEl]) => nodeEl === el);
    const drawerName = entry ? entry[0] : "";
    const done = () => {
      if (activeDrawer !== drawerName) el.hidden = true;
      drawerTimers.delete(el);
    };
    el.addEventListener("transitionend", done, { once: true });
    drawerTimers.set(el, window.setTimeout(done, 290));
  }

  function setDrawer(next, opts = {}) {
    hideGanttTooltip();
    if (next) setComposerModelPopoverOpen(false);
    if (!v5Layer2SuppressSync && next && Object.hasOwn(V5_DRAWER_TO_TAB, next)) {
      openV5Layer2(V5_DRAWER_TO_TAB[next], { sourceDrawer: next });
      return;
    }
    if (next && activeView === "quota") setActiveView("task");
    const prev = activeDrawer;
    activeDrawer = next === prev && !opts.keepOpen ? "" : next;
    if (activeDrawer !== "ops" && typeof stopOpsUpgradePoll === "function") stopOpsUpgradePoll();
    if (activeDrawer && window.innerWidth <= U1_MOBILE_BREAKPOINT) setMobileSidebarOpen(false);
    for (const [name, el, trigger] of drawerRegistry) {
      const isOpen = activeDrawer === name;
      setDrawerState(el, isOpen);
      trigger?.setAttribute("aria-expanded", String(isOpen));
      trigger?.classList.toggle("is-active", isOpen);
    }
    chatCompareBtn?.setAttribute("aria-expanded", String(activeDrawer === "blueprint" && blueprintDrawerMode === "compare"));
    chatCompareBtn?.classList.toggle("is-active", activeDrawer === "blueprint" && blueprintDrawerMode === "compare");
    chatRosterBtn?.setAttribute("aria-expanded", String(activeDrawer === "sessions"));
    stageCacheMeter?.setAttribute("aria-expanded", String(activeDrawer === "analytics"));
    if (activeDrawer && activeDrawer !== prev && ["review", "sessions", "ops", "analytics"].includes(activeDrawer)) {
      trackUiEvent("ui", "drawer_open", { meta: { drawer: activeDrawer } });
    }
    const activeEntry = drawerRegistry.find(([name]) => name === activeDrawer);
    if (activeEntry) {
      activeEntry[3]?.focus({ preventScroll: true });
      if (activeDrawer === "ops") {
        void loadOpsStatus();
        void loadHostModes();
      } else if (activeDrawer === "sessions") {
        void loadHostModes();
      } else if (activeDrawer === "analytics") void loadAnalyticsSummary();
      else if (activeDrawer === "approvals") void loadApprovalHistory();
      else if (activeDrawer === "blueprint") {
        if (!modelsCatalog) void loadModelsCatalog();
        renderBlueprintDrawer();
      } else if (activeDrawer === "drafts") {
        void loadPendingDrafts();
        renderDraftsDrawer();
      } else if (activeDrawer === "archive") {
        renderArchiveDrawer();
        void loadProjects();
      }
    } else if (prev) {
      blueprintFocusRole = "";
      if (window.innerWidth <= U1_MOBILE_BREAKPOINT) sidebarExpandBtn?.focus({ preventScroll: true });
      else drawerRegistry.find(([name]) => name === prev)?.[2]?.focus({ preventScroll: true });
    }
    if (!v5Layer2SuppressSync && v5Layer2Open && (next === "" || (next && !Object.hasOwn(V5_DRAWER_TO_TAB, next)))) {
      closeV5Layer2({ keepDrawer: true });
    }
  }

  function openBlueprintDrawer(mode = "plan", focusRole = "") {
    const task = findActiveTask();
    if (!task) return;
    const sameTarget = activeDrawer === "blueprint" && blueprintDrawerMode === mode && (!focusRole || blueprintFocusRole === focusRole);
    if (sameTarget) {
      setDrawer("");
      return;
    }
    const wasOpen = activeDrawer === "blueprint";
    blueprintDrawerMode = mode;
    blueprintFocusRole = mode === "plan" ? (focusRole || "") : "";
    if (wasOpen && blueprintDrawerBody && !reducedMotion.matches) {
      blueprintDrawerBody.classList.add("is-swapping");
      window.setTimeout(() => {
        renderBlueprintDrawer();
        blueprintDrawerBody.classList.remove("is-swapping");
      }, 140);
      setDrawer("blueprint", { keepOpen: true });
    } else {
      setDrawer("blueprint", { keepOpen: true });
    }
    if (activeView === "task") renderTaskChatHistory(task);
  }

  function normalizeQuotaPoolsArray(rawPools) {
    if (Array.isArray(rawPools)) return rawPools.filter((p) => p && typeof p === "object");
    if (rawPools && typeof rawPools === "object") {
      return Object.entries(rawPools)
        .filter(([, p]) => p && typeof p === "object")
        .map(([pid, p]) => (p.id ? p : { id: pid, ...p }));
    }
    return [];
  }

  function roleMiniQuotaInfo(roleId) {
    const poolsList = normalizeQuotaPoolsArray(liveQuotaPoolsData?.pools);
    const bindings = liveQuotaPoolsData?.bindings && typeof liveQuotaPoolsData.bindings === "object"
      ? liveQuotaPoolsData.bindings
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
    const q = liveQuotasOverride?.[roleId] || window.SANYUAN_SAMPLE?.stardust?.quota?.[roleId];
    const ratio = validQuotaRatio(q?.remainingRatio) ?? validQuotaRatio(q?.fiveHourRatio) ?? validQuotaRatio(q?.weeklyRatio);
    if (ratio !== null) {
      const pct = Math.round(ratio * 100);
      return { pct, label: `${pct}%` };
    }
    return { pct: null, label: roleId === "dsh" ? "未开放" : "—" };
  }

  function activeDisplayRoles(extraSources = []) {
    const out = [];
    const seen = new Set();
    for (const [id, name, badge] of roles) {
      const meta = hostsCatalogById.get(id);
      if (meta && meta.enabled === false) continue;
      out.push(meta ? [id, String(meta.label || name), String(meta.badge || badge)] : [id, name, badge]);
      seen.add(id);
    }
    const zMeta = hostsCatalogById.get("zcode");
    const zDisabled = Boolean(zMeta && zMeta.enabled === false);
    let hasZcode = !zDisabled && Boolean(modelsCatalog?.zcode || liveQuotaPoolsData?.bindings?.zcode || hostsCatalog?.roles?.includes("zcode"));
    if (!zDisabled) {
      for (const src of extraSources) {
        if (!src || typeof src !== "object") continue;
        if (Array.isArray(src)) {
          if (src.some((it) => it && (it.id === "zcode" || it.role === "zcode") && it.state !== "unbound")) {
            hasZcode = true;
          }
        } else if (src.zcode != null) {
          hasZcode = true;
        }
      }
    }
    if (hasZcode && optInRoles.zcode) {
      out.push(["zcode", String(zMeta?.label || optInRoles.zcode[0]), String(zMeta?.badge || optInRoles.zcode[1])]);
      seen.add("zcode");
    }
    if (Array.isArray(hostsCatalog?.roles)) {
      for (const rId of hostsCatalog.roles) {
        const id = String(rId || "").trim().toLowerCase();
        if (!id || seen.has(id)) continue;
        const meta = hostsCatalogById.get(id);
        if (meta && meta.enabled === false) continue;
        out.push([id, String(meta?.label || id), String(meta?.badge || id.slice(0, 2).toUpperCase())]);
        seen.add(id);
      }
    }
    for (const src of extraSources) {
      if (!src || typeof src !== "object" || Array.isArray(src)) continue;
      for (const [rawKey, rawVal] of Object.entries(src)) {
        const id = String(rawKey || "").trim().toLowerCase();
        if (!id || seen.has(id)) continue;
        const meta = hostsCatalogById.get(id);
        if (meta) {
          if (meta.enabled === false) continue;
          out.push([id, String(meta.label || id), String(meta.badge || id.slice(0, 2).toUpperCase())]);
          seen.add(id);
        } else if (rawVal && typeof rawVal === "object" && (typeof rawVal.label === "string" || typeof rawVal.status === "string")) {
          // Graceful display if /api/ops/status beats /api/hosts on startup
          out.push([id, String(rawVal.label || id), id.slice(0, 2).toUpperCase()]);
          seen.add(id);
        }
      }
    }
    return out;
  }

  function modelTierText(roleId, modelId) {
    const id = typeof modelId === "string" ? modelId.trim() : "";
    const roleEntry = modelsCatalog?.[roleId];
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

  function shortModelLabel(roleId) {
    const roleEntry = modelsCatalog?.[roleId];
    const cur = roleEntry?.selectedModel || roleEntry?.defaultModel || "";
    if (!cur) return "默认";
    const list = Array.isArray(roleEntry?.availableModels) ? roleEntry.availableModels : [];
    const hit = list.find((m) => m?.id === cur);
    const lbl = (hit?.displayName && hit.displayName !== "未识别档位") ? hit.displayName : cur;
    return lbl.replace(/^opencode-go\//i, "");
  }

  function updateComposerModelUi() {
    if (!composerModelBtnLabel) return;
    const activeLead = String(leadSelect?.value || "antigravity").trim().toLowerCase();
    const displayRoles = activeDisplayRoles();
    const fallbackRole = displayRoles.find(([rid]) => rid === activeLead)?.[0]
      || displayRoles.find(([rid]) => modelsCatalog?.[rid]?.selectedModel || modelsCatalog?.[rid]?.defaultModel)?.[0]
      || "codex";
    const curModel = shortModelLabel(fallbackRole);
    composerModelBtnLabel.textContent = curModel && curModel !== "默认"
      ? `${humanRoleName(fallbackRole)} · ${curModel}`
      : "各端模型";

    if (composerModelQuotaTag) {
      const poolsMap = new Map(normalizeQuotaPoolsArray(liveQuotaPoolsData?.pools).map((p) => [p.id, p]));
      const pid = liveQuotaPoolsData?.bindings?.[fallbackRole];
      const pool = pid ? poolsMap.get(pid) : null;
      const subs = pool && !pool.stale && pool.status === "ok" ? validPoolSubPools(pool) : [];
      const minPct = subs.length ? Math.min(...subs.map((s) => s.pct)) : null;
      if (minPct !== null && Number.isFinite(minPct)) {
        composerModelQuotaTag.textContent = `${minPct}%`;
        composerModelQuotaTag.hidden = false;
      } else {
        composerModelQuotaTag.hidden = true;
      }
    }
    if (composerModelPopover && !composerModelPopover.hidden) {
      const renderedMeta = [...(composerModelRolesEl?.children || [])].map((el) => [
        el.dataset?.role || "",
        el.querySelector?.("strong")?.textContent || "",
      ]).filter(([rid]) => Boolean(rid));
      const nextMeta = displayRoles.map(([rid, rName]) => [rid, rName]);
      const sameRoleList = renderedMeta.length === nextMeta.length
        && renderedMeta.every(([rid, lbl], idx) => rid === nextMeta[idx][0] && (!lbl || lbl === nextMeta[idx][1]));
      const nextRoleIds = displayRoles.map(([rid]) => rid);
      if (sameRoleList) {
        for (const el of composerModelRolesEl.children) {
          const rid = el.dataset?.role;
          const curSpan = el.querySelector?.(".composer-model-role-cur");
          if (rid && curSpan) curSpan.textContent = shortModelLabel(rid);
        }
        if (composerModelFlyoutEl && !composerModelFlyoutEl.contains?.(document.activeElement)) {
          const hoverTarget = nextRoleIds.includes(activeModelHoverRole) ? activeModelHoverRole : (nextRoleIds[0] || "codex");
          renderComposerModelFlyout(hoverTarget);
        }
      } else {
        renderComposerModelPopover();
      }
    }
  }

  const effortLabels = {
    disabled: "关闭", enabled: "开启", none: "无", minimal: "极低", low: "低", medium: "中", high: "高",
    xhigh: "很高", max: "最高", ultra: "Ultra", thinking: "开启思考",
    no_thinking: "关闭思考", on: "开启思考", off: "关闭思考",
  };

  function effortLabel(effort) {
    return Object.hasOwn(effortLabels, effort) ? effortLabels[effort] : effort;
  }

  function availableEfforts(model) {
    return Array.isArray(model?.supportedEfforts)
      ? [...new Set(model.supportedEfforts.filter((v) => typeof v === "string" && v.trim()))]
      : [];
  }

  function representedEfforts(model, catalog) {
    const scoped = model?.effortVariants;
    if (scoped && typeof scoped === "object" && !Array.isArray(scoped)) {
      return Object.entries(scoped).filter(([effort, id]) => catalog.some((variant) =>
        variant?.id === id && variant.family === model.family && availableEfforts(variant).includes(effort)));
    }
    return availableEfforts(model).map((effort) => [effort, model.id]);
  }

  function modelEffortText(role, model) {
    if (model?.effortLocked === true && model.alwaysThinking === true) return "始终思考";
    const effort = role?.selectedEffort || (role?.workbenchOverride ? "" : role?.defaultEffort) || model?.defaultEffort;
    return effort ? effortLabel(effort) : "";
  }

  async function applyRoleDefaultModel(roleId, modelId, effort = null) {
    if (applyingDefaultModel) return false;
    applyingDefaultModel = true;
    try {
      const res = await apiJson("/api/models/default", {
        method: "POST", timeoutMs: 25000,
        body: { role: roleId, model: modelId || null, effort },
      });
      if (!res.ok) {
        showToast(`模型偏好未保存（${res.data?.code || "请求未受理"}）`, "warn");
        return false;
      }
      modelCatalogRevision += 1;
      if (res.data?.roles && typeof res.data.roles === "object") {
        modelsCatalog = res.data.roles;
      } else {
        await loadModelsCatalog();
      }
      updateComposerModelUi();
      renderComposerModelPopover();
      if (isQuotaPanelVisible() || liveQuotaPoolsData) renderQuotaDashboard();
      if (activeDrawer === "blueprint") renderBlueprintDrawer();
      if (opsDrawer && !opsDrawer.hidden) void loadOpsStatus();
      const label = modelId ? shortModelLabel(roleId) : "端默认";
      const suffix = effort ? ` · ${effortLabel(effort)}` : "";
      showToast(`已保存 ${humanRoleName(roleId)} 的后续任务偏好：${label}${suffix}`, "ok");
      return true;
    } finally {
      applyingDefaultModel = false;
    }
  }

  function buildEffortSlider(roleId, levels, selected, displayLabel, onChange, restoreFocus) {
    const footer = node("div", "", "composer-model-effort");
    const title = node("div", "", "composer-model-effort-title");
    const choiceName = (value) => value ? effortLabel(value) : "默认";
    const initial = Math.max(0, levels.indexOf(selected));
    const chosen = node("strong", displayLabel || (levels.length ? choiceName(levels[initial]) : "由本机配置决定"));
    title.append(node("span", "推理等级（Effort）"), chosen);
    footer.append(title);
    if (!levels.length) return footer;
    const slider = node("input", "", "composer-model-effort-range");
    slider.type = "range";
    slider.min = "0";
    slider.max = String(levels.length - 1);
    slider.step = "1";
    slider.value = String(initial);
    slider.disabled = !onChange;
    slider.setAttribute("aria-label", `${humanRoleName(roleId)} 推理等级`);
    const ticks = node("div", "", "composer-model-effort-ticks");
    const renderValue = (index, preview) => {
      const text = preview ? choiceName(levels[index]) : displayLabel || choiceName(levels[index]);
      slider.setAttribute("aria-valuetext", text);
      chosen.textContent = text;
      for (const [i, mark] of [...ticks.children].entries()) mark.classList.toggle("is-active", i === index);
    };
    let committing = false;
    const commit = async () => {
      const index = Number(slider.value);
      if (!onChange || committing || !Number.isInteger(index) || index < 0 || index >= levels.length || index === initial) return;
      committing = true;
      const hadFocus = document.activeElement === slider;
      slider.disabled = true;
      let saved = false;
      try {
        saved = await onChange(levels[index]);
      } finally {
        committing = false;
        if (slider.isConnected) {
          slider.disabled = false;
          if (!saved) {
            slider.value = String(initial);
            renderValue(initial, false);
          }
        }
        if (hadFocus) restoreFocus?.();
      }
    };
    if (onChange) {
      slider.addEventListener("input", () => renderValue(Number(slider.value), true));
      slider.addEventListener("change", () => void commit());
    }
    for (const [index, level] of levels.entries()) {
      const tick = node(onChange ? "button" : "span", choiceName(level), "composer-model-effort-tick");
      if (onChange) {
        tick.type = "button";
        tick.tabIndex = -1;
        tick.addEventListener("click", () => {
          if (committing) return;
          slider.value = String(index);
          slider.focus({ preventScroll: true });
          renderValue(index, true);
          void commit();
        });
      }
      ticks.append(tick);
    }
    renderValue(initial, false);
    footer.append(slider, ticks);
    return footer;
  }

  function renderComposerModelFlyout(roleId) {
    if (!composerModelFlyoutEl) return;
    const roleEntry = modelsCatalog?.[roleId] || {};
    const avail = Array.isArray(roleEntry.availableModels) ? roleEntry.availableModels : [];
    const curId = roleEntry.selectedModel || roleEntry.defaultModel || "";
    const defId = roleEntry.defaultModel || "";
    const current = avail.find((m) => m?.id === curId);
    const isDesktop = hostModeFor(roleId) === "desktop";
    const canExecOverride = Boolean(!isDesktop && roleEntry.supportsCliOverride && !roleEntry.stale);
    const effortVariants = new Map(representedEfforts(current, avail));
    const availableLevels = [...effortVariants.keys()];
    const hasRecoverableVariant = Boolean(
      canExecOverride && current?.effortLocked
      && availableLevels.some((lvl) => effortVariants.get(lvl) && effortVariants.get(lvl) !== curId),
    );
    const canSelectEffort = !isDesktop && !roleEntry.stale && (!current?.effortLocked || hasRecoverableVariant)
      && (hasRecoverableVariant || roleEntry.supportsEffortOverride === true
        || (canExecOverride && roleEntry.supportsEffortOverride !== false))
      && availableLevels.length > 0;
    const signature = JSON.stringify([roleId, avail, curId, defId, canExecOverride, canSelectEffort, isDesktop,
      Boolean(modelsCatalog), modelCatalogReadFailed,
      Boolean(roleEntry.workbenchOverride), Boolean(roleEntry.workbenchEffortOverride),
      roleEntry.selectedEffort, roleEntry.defaultEffort, latestOpsCard?.capabilities?.providerSwitch?.wired]);
    if (composerModelFlyoutEl.dataset.signature === signature) return;
    composerModelFlyoutEl.dataset.signature = signature;

    const head = node("div", "", "composer-model-flyout-head");
    head.append(
      node("strong", `${humanRoleName(roleId)} 模型`),
      node("span", canExecOverride ? "适用于后续无头任务"
        : isDesktop ? "模型由桌面端决定" : canSelectEffort ? "后续无头任务可调整推理等级" : "由本机配置决定"),
    );

    const list = node("div", "", "composer-model-options");
    if (canExecOverride && avail.length) {
      const followSelected = !roleEntry.workbenchOverride;
      const defBtn = node("button", "", "composer-model-opt" + (followSelected ? " is-selected" : ""));
      defBtn.type = "button";
      defBtn.setAttribute("aria-pressed", String(followSelected));
      defBtn.append(node("span", defId ? `跟随端默认 (${defId})` : "跟随端默认"));
      if (followSelected) defBtn.append(svgIcon("icon-check"));
      defBtn.addEventListener("click", () => void applyRoleDefaultModel(roleId, null));
      list.append(defBtn);
    }

    const isSupportedPeer = (entry) => availableEfforts(entry).length > 0;
    const families = new Map();
    const regularFamilies = new Set();
    for (let m of avail) {
      const familyName = roleId === "antigravity" && typeof m?.family === "string" ? m.family.trim() : "";
      const isVariant = Boolean(familyName && m.variantLabel);
      let clickTargetId = "";
      let clickTargetEffort = null;
      if (familyName && !isVariant) {
        if (regularFamilies.has(familyName)) continue;
        regularFamilies.add(familyName);
        const peers = avail.filter((entry) => entry?.family === familyName && !entry.variantLabel);
        const curPeer = peers.find((entry) => entry.id === curId);
        const validPeer = peers.find((entry) => entry.defaultEffort === "high" && !entry.effortLocked)
          || peers.find((entry) => !entry.effortLocked)
          || peers.find((entry) => entry.defaultEffort === "high" && isSupportedPeer(entry))
          || peers.find((entry) => isSupportedPeer(entry))
          || peers.find((entry) => entry.defaultEffort === "high")
          || m;
        m = curPeer || validPeer;
        if (curPeer && !isSupportedPeer(curPeer) && validPeer && isSupportedPeer(validPeer) && validPeer.id !== curPeer.id) {
          clickTargetId = validPeer.id;
          clickTargetEffort = validPeer.defaultEffort || null;
        }
      }
      const mid = String(m?.id || "").trim();
      if (!mid) continue;
      const targetMid = clickTargetId || mid;
      const selected = curId === mid;
      const modelName = m.displayName && m.displayName !== "未识别档位" ? m.displayName : mid;
      const disp = isVariant ? m.variantLabel : familyName || (modelName === mid ? mid : `${modelName} · ${mid}`);
      const option = node(canExecOverride ? "button" : "div", "",
        "composer-model-opt" + (selected ? " is-selected" : ""));
      option.title = mid;
      if (canExecOverride) {
        option.type = "button";
        option.setAttribute("aria-pressed", String(Boolean(roleEntry.workbenchOverride && selected)));
        option.addEventListener("click", () => {
          if (selected && roleEntry.workbenchOverride && targetMid === mid) return;
          void applyRoleDefaultModel(roleId, targetMid, clickTargetEffort);
        });
      }
      option.append(node("span", disp));
      if (selected) option.append(svgIcon("icon-check"));
      else if (defId === mid) option.append(node("span", "端默认", "composer-model-opt-sub"));
      if (!isVariant) {
        list.append(option);
        continue;
      }
      if (!families.has(familyName)) {
        const family = node("details", "", "composer-model-family");
        const summary = node("summary", familyName);
        family.addEventListener("toggle", () => summary.setAttribute("aria-expanded", String(family.open)));
        family.append(summary);
        families.set(familyName, { family, summary });
        list.append(family);
      }
      const { family, summary } = families.get(familyName);
      if (selected) family.open = true;
      summary.setAttribute("aria-expanded", String(Boolean(family.open)));
      family.append(option);
    }
    if (!avail.length) {
      const empty = isPullWorkerRole(roleId) ? (roleId === "geminiweb" ? "远程 MCP 协作托管" : "桌面端协作托管")
        : modelsCatalog ? "暂无可用模型记录" : modelCatalogReadFailed ? "暂无法读取本机模型" : "正在读取本机模型…";
      list.append(node("p", curId || empty, "composer-model-empty"));
    }
    if (roleId === "zcode" && latestOpsCard?.capabilities?.providerSwitch?.wired !== false) {
      const connect = node("button", "管理 Z-Code 连接", "composer-model-opt");
      connect.type = "button";
      connect.addEventListener("click", () => {
        setComposerModelPopoverOpen(false);
        setDrawer("ops");
      });
      list.append(connect);
    }

    const effortText = modelEffortText(roleEntry, current);
    const lockedEffort = roleEntry.selectedEffort || current?.defaultEffort || roleEntry.defaultEffort;
    const levels = canSelectEffort ? [null, ...availableLevels]
      : availableLevels.length ? availableLevels : lockedEffort ? [lockedEffort] : [];
    const selected = canSelectEffort
      ? (roleEntry.workbenchEffortOverride && availableLevels.includes(roleEntry.selectedEffort)
        ? roleEntry.selectedEffort
        : null)
      : lockedEffort;
    const effortDisplay = canSelectEffort && !selected
      ? (effortText ? `默认 · ${effortText}` : "默认")
      : effortText;
    const footer = buildEffortSlider(
      roleId, levels, selected, effortDisplay || "",
      canSelectEffort ? (choice) => applyRoleDefaultModel(
        roleId, choice === null && !canExecOverride ? null : (effortVariants.get(choice) || curId), choice,
      ) : null,
      () => {
        if (activeModelHoverRole === roleId && !composerModelPopover?.hidden) {
          composerModelFlyoutEl.querySelector?.(".composer-model-effort-range")?.focus({ preventScroll: true });
        }
      },
    );
    if (!canSelectEffort) {
      const note = current?.effortLocked && current.alwaysThinking ? "模型内置"
        : roleId === "zcode" && levels.length ? "由受保护配置决定"
        : current?.effortLocked ? "由本机配置决定" : "";
      if (note && (effortText || levels.length)) footer.append(node("span", note, "composer-model-effort-note"));
    }
    composerModelFlyoutEl.replaceChildren(head, list, footer);
  }

  function renderComposerModelPopover() {
    if (!composerModelRolesEl || !composerModelFlyoutEl) return;
    if (hoverRoleSwitchTimer) {
      window.clearTimeout(hoverRoleSwitchTimer);
      hoverRoleSwitchTimer = null;
    }
    const displayRoles = activeDisplayRoles();
    if (!activeModelHoverRole || !displayRoles.some(([rid]) => rid === activeModelHoverRole)) {
      activeModelHoverRole = displayRoles[0]?.[0] || "codex";
    }
    const activateRole = (targetRoleId) => {
      if (hoverRoleSwitchTimer) {
        window.clearTimeout(hoverRoleSwitchTimer);
        hoverRoleSwitchTimer = null;
      }
      activeModelHoverRole = targetRoleId;
      for (const el of composerModelRolesEl.children) {
        el.classList.toggle("is-active", el.dataset.role === targetRoleId);
      }
      renderComposerModelFlyout(targetRoleId);
    };
    const roleBtns = displayRoles.map(([roleId, roleName], idx) => {
      const btn = node("button", "", "composer-model-role-btn" + (activeModelHoverRole === roleId ? " is-active" : ""));
      btn.type = "button";
      const meta = node("span", "", "composer-model-role-meta");
      meta.append(agentAvatar(roleId, "is-sm"), node("strong", roleName));
      const right = node("span", "", "composer-model-role-right");
      right.append(node("span", shortModelLabel(roleId), "composer-model-role-cur"), svgIcon("icon-chevron-right"));
      btn.append(meta, right);
      btn.dataset.role = roleId;
      btn.addEventListener("mouseenter", () => {
        if (hoverRoleSwitchTimer) window.clearTimeout(hoverRoleSwitchTimer);
        if (activeModelHoverRole === roleId) return;
        hoverRoleSwitchTimer = window.setTimeout(() => {
          hoverRoleSwitchTimer = null;
          activateRole(roleId);
        }, 75);
      });
      btn.addEventListener("mouseleave", () => {
        if (hoverRoleSwitchTimer) {
          window.clearTimeout(hoverRoleSwitchTimer);
          hoverRoleSwitchTimer = null;
        }
      });
      btn.addEventListener("click", () => {
        if (hoverRoleSwitchTimer) {
          window.clearTimeout(hoverRoleSwitchTimer);
          hoverRoleSwitchTimer = null;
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
    renderComposerModelFlyout(activeModelHoverRole);
  }

  function setComposerModelPopoverOpen(open) {
    if (!composerModelPopover || !composerModelBtn) return;
    if (!open && hoverRoleSwitchTimer) {
      window.clearTimeout(hoverRoleSwitchTimer);
      hoverRoleSwitchTimer = null;
    }
    composerModelPopover.hidden = !open;
    composerModelBtn.setAttribute("aria-expanded", String(open));
    syncComposerModelPopoverPane();
    if (open) {
      if (!modelsCatalog) void loadModelsCatalog();
      renderComposerModelPopover();
      fitComposerModelPopover();
    }
  }

  function syncComposerModelPopoverPane() {
    const pane = composerModelWrap?.closest?.(".todos-chat-pane");
    if (!pane) return null;
    pane.classList.toggle("has-open-popover", Boolean(composerModelPopover && !composerModelPopover.hidden));
    return pane;
  }

  function fitComposerModelPopover() {
    if (!composerModelPopover || composerModelPopover.hidden || !composerModelWrap) return;
    const anchor = composerModelWrap.getBoundingClientRect();
    const pane = composerModelWrap.closest(".todos-chat-pane");
    const top = Math.max(0, pane?.getBoundingClientRect().top || 0);
    const room = Math.max(0, Math.floor(anchor.top - top - 16));
    composerModelPopover.style.setProperty("--model-popover-room", `${room}px`);
    composerModelPopover.classList.remove("is-align-right");
    if (composerModelPopover.getBoundingClientRect().right > window.innerWidth - 12) {
      composerModelPopover.classList.add("is-align-right");
      if (composerModelPopover.getBoundingClientRect().left < 12) {
        composerModelPopover.classList.remove("is-align-right");
      }
    }
    syncComposerModelPopoverPane();
  }
  window.addEventListener("resize", fitComposerModelPopover);

  async function loadModelsCatalog() {
    const revision = ++modelCatalogRevision;
    const res = await apiJson("/api/models", { timeoutMs: 25000 });
    if (revision !== modelCatalogRevision) return;
    if (res.ok && res.data?.roles && typeof res.data.roles === "object") {
      modelsCatalog = res.data.roles;
      modelCatalogReadFailed = false;
      updateComposerModelUi();
      if (isQuotaPanelVisible() || liveQuotaPoolsData) renderQuotaDashboard();
      if (activeDrawer === "blueprint") renderBlueprintDrawer();
    } else if (!modelsCatalog) {
      modelCatalogReadFailed = true;
      if (!composerModelPopover?.hidden) renderComposerModelFlyout(activeModelHoverRole || "codex");
    }
  }

  async function loadPendingDrafts() {
    const project = activeProjectId;
    const seq = ++pendingRequestSeq;
    if (pendingProject !== project) showPendingDrafts([]);
    pendingProject = project;
    const res = await apiJson("/api/drafts/pending?project_id=" + encodeURIComponent(project));
    if (activeProjectId !== project || seq !== pendingRequestSeq) return;
    if (res.ok && res.data?.serverEpoch) syncServerEpoch(res.data.serverEpoch);
    showPendingDrafts(res.ok && Array.isArray(res.data?.drafts) ? res.data.drafts : []);
  }

  function showPendingDrafts(items) {
    pendingExternalDrafts = items;
    const count = pendingExternalDrafts.length;
    if (sidebarDraftsPill) sidebarDraftsPill.textContent = String(count);
    if (sidebarPendingWrap) sidebarPendingWrap.hidden = count === 0;
    if (activeDrawer === "drafts") renderDraftsDrawer();
  }

  function renderDraftsDrawer() {
    if (!draftsDrawerBody) return;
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
    if (activeDrawer === "blueprint") renderBlueprintDrawer();
    if (activeView === "task") renderActiveWorkspace();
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
        if (activeDrawer === "blueprint") renderBlueprintDrawer();
      } else if (code === "high_il_required") {
        showToast("该关键确认不可绕过桌面确认窗", "warn");
      } else {
        showToast("确认记录提交失败，请稍后重试", "warn");
      }
      return false;
    }
    task.gateStates = { ...(task.gateStates || {}), [safeGate]: res.data };
    showToast(decision === "approve" ? "已记录本节点通过" : "已记录修改意见并进入新一轮", "ok");
    if (activeDrawer === "blueprint") renderBlueprintDrawer();
    if (activeView === "task") renderTaskChatHistory(task);
    return true;
  }

  function renderBlueprintDrawer() {
    if (!blueprintDrawerBody) return;
    const task = findActiveTask();
    const bp = task?.blueprint || null;
    if (!bp) {
      const snapshot = getEffectiveSnapshot(task).snapshot || {};
      const isLiveBo = blueprintDrawerMode === "compare" && isActiveLiveSnapshotTask(task) && snapshot?.task?.bakeoff?.enabled === true;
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

    if (blueprintDrawerMode === "compare") {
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
      strategies.slice(0, 2).forEach((st, idx) => {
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
      const card = node("div", "", "drawer-row-card" + (blueprintFocusRole === roleId ? " is-highlighted" : ""));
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
      const roleCat = modelsCatalog?.[roleId];
      const avail = Array.isArray(roleCat?.availableModels) ? roleCat.availableModels : [];
      const curOverride = bp.modelOverrides?.[roleId] || "";
      const canReviseExecution = editable && avail.length > 0 && !roleCat.stale
        && (bp.executionModes?.[roleId] || hostModeFor(roleId)) === "cli"
        && bp.exclusivePaths?.[roleId]?.length && approvalTier !== "strict";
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
          if (!ok && activeDrawer === "blueprint") renderBlueprintDrawer();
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
          if (activeDrawer === "blueprint") {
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
          if (!ok && activeDrawer === "blueprint") renderBlueprintDrawer();
        });
        swLabel.append(cb, node("span", enabled ? "已开启" : "已跳过"));
        gTop.append(swLabel);
      } else {
        gTop.append(node("span", enabled ? "已开启" : "已跳过", "conc-pill"));
      }
      gRow.append(gTop);
      if (!isHard && enabled && latestOpsCard?.capabilities?.taskGates?.wired === true && (task.kind === "live" || task.liveTaskId)) {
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
        const targetRole = (blueprintFocusRole && blueprintFocusRole !== bp.leadRole) ? blueprintFocusRole : undefined;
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

  reviewClose?.addEventListener("click", () => setDrawer(""));
  railReview?.addEventListener("click", () => setDrawer("review"));
  railSessions?.addEventListener("click", () => setDrawer("sessions"));
  sessionsDrawerClose?.addEventListener("click", () => setDrawer(""));
  navOpsBtn?.addEventListener("click", () => setDrawer("ops"));
  opsDrawerClose?.addEventListener("click", () => setDrawer(""));
  opsRefreshBtn?.addEventListener("click", () => void loadOpsStatus());
  opsLanToggleBtn?.addEventListener("click", () => void toggleLanAccess());
  opsLanReloadBtn?.addEventListener("click", () => void reloadForLanBindChange());
  opsLanGenPinBtn?.addEventListener("click", () => void generateLanPin());
  opsLanRevokeBtn?.addEventListener("click", () => void revokeLanSessions());
  opsLanCopyBtn?.addEventListener("click", () => void copyLanAccessUrl());
  opsLanAddressSelect?.addEventListener("change", () => {
    lanSelectedUrl = String(opsLanAddressSelect.value || "");
    if (lanAccessState) renderLanAccessState(lanAccessState);
  });
  navAnalyticsBtn?.addEventListener("click", () => setDrawer("analytics"));
  analyticsDrawerClose?.addEventListener("click", () => setDrawer(""));
  analyticsRefreshBtn?.addEventListener("click", () => void loadAnalyticsSummary());
  analyticsBaselineResetBtn?.addEventListener("click", () => void updateAnalyticsBaseline("reset"));
  analyticsBaselineClearBtn?.addEventListener("click", () => void updateAnalyticsBaseline("clear"));
  analyticsWindowSelect?.addEventListener("change", () => void loadAnalyticsSummary());
  analyticsCopyBtn?.addEventListener("click", () => void copyAnalyticsReport());
  navApprovalsBtn?.addEventListener("click", () => setDrawer("approvals"));
  approvalsDrawerClose?.addEventListener("click", () => setDrawer(""));
  approvalsRefreshBtn?.addEventListener("click", () => void loadApprovalHistory());
  approvalsFilterSelect?.addEventListener("change", () => void loadApprovalHistory());
  opsLeadSwitchBtn?.addEventListener("click", () => void requestControllerSwitch());
  opsRebindRoleSelect?.addEventListener("change", () => syncRebindRoleUi());
  opsRebindRequestBtn?.addEventListener("click", () => void requestSessionRebind());
  syncRebindRoleUi();
  composerModelBtn?.addEventListener("click", (e) => {
    e.stopPropagation();
    setComposerModelPopoverOpen(Boolean(composerModelPopover?.hidden));
  });
  composerModelQuotaLink?.addEventListener("click", () => {
    setComposerModelPopoverOpen(false);
    openV5Layer2("team");
  });
  document.addEventListener("click", (e) => {
    if (!composerModelPopover || composerModelPopover.hidden || !composerModelWrap) return;
    const path = typeof e.composedPath === "function" ? e.composedPath() : [];
    if (!composerModelWrap.contains(e.target) && !path.includes(composerModelWrap)) {
      setComposerModelPopoverOpen(false);
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === "Escape" && composerModelPopover && !composerModelPopover.hidden) {
      e.preventDefault();
      e.stopImmediatePropagation();
      setComposerModelPopoverOpen(false);
      composerModelBtn?.focus();
    }
  });
  blueprintDrawerClose?.addEventListener("click", () => setDrawer(""));
  draftsDrawerClose?.addEventListener("click", () => setDrawer(""));
  navPendingDraftsBtn?.addEventListener("click", () => setDrawer("drafts"));
  navArchivedBtn?.addEventListener("click", () => setDrawer("archive"));
  archiveDrawerClose?.addEventListener("click", () => setDrawer(""));
  draftsRefreshBtn?.addEventListener("click", () => void loadPendingDrafts());
  chatCompareBtn?.addEventListener("click", () => openBlueprintDrawer("compare"));
  chatDiffBtn?.addEventListener("click", () => {
    const active = findActiveTask();
    const { snapshot, isViewingLive } = getEffectiveSnapshot(active);
    const hasSnap = isViewingLive || Boolean(resolveTaskRef(active) && historicalSnapshots.has(resolveTaskRef(active)));
    const pool = hasSnap ? snapshot?.task?.dispatchPool : null;
    if (pool?.mode === "dynamic_pool" && Array.isArray(pool.cards)) {
      const returned = pool.cards.filter((c) => c?.assignedRole && (c.status === "passed" || c.status === "rescued_passed" || c.commitSha));
      if (returned.length > 0) {
        openDiffForRole(returned[0].assignedRole, returned[0].cardId || "");
        return;
      }
    }
    const first = [...(diffRole?.options || [])].map((o) => o.value).find(Boolean) || "dsh";
    openDiffForRole(first);
  });
  quotaRefreshBtn?.addEventListener("click", () => void refreshQuotaByRequest());
  draftModeHelp?.addEventListener("click", () => setDrawer("sessions", { keepOpen: true }));

  async function refreshQuotaByRequest() {
    if (quotaManualRefreshActive) return;
    quotaManualRefreshActive = true;
    if (quotaRefreshBtn) {
      quotaRefreshBtn.disabled = true;
      quotaRefreshBtn.setAttribute("aria-busy", "true");
    }
    quotaRefreshIcon?.classList.add("is-spinning");
    try {
      await refreshQuotasApi(true);
    } finally {
      quotaManualRefreshActive = false;
      if (quotaRefreshBtn) {
        quotaRefreshBtn.disabled = false;
        quotaRefreshBtn.removeAttribute("aria-busy");
      }
      quotaRefreshIcon?.classList.remove("is-spinning");
    }
  }

  if (leadSelect) {
    leadSelect.value = currentLeadRole;
    leadSelect.addEventListener("change", async () => {
      const allowedLeads = dynamicLeadRoles();
      const rawLead = String(leadSelect.value || "").trim().toLowerCase();
      const nextLead = allowedLeads.includes(rawLead) ? rawLead : (allowedLeads[0] || "codex");
      const baseLead = confirmedControlRole || currentLeadRole || "antigravity";
      if (nextLead === baseLead) {
        leadSelect.value = baseLead;
        updateComposerModelUi();
        return;
      }
      leadSelect.value = baseLead;
      currentLeadRole = baseLead;
      updateComposerModelUi();
      const seq = ++leadRequestSeq;
      const res = await postAdminRequest("/api/lead/controller/request", {
        target_role: nextLead,
        project_id: activeProjectId || "proj-default",
      });
      if (seq !== leadRequestSeq) return;
      if (res.unavailable) {
        currentLeadRole = nextLead;
        leadSelect.value = nextLead;
        try { window.localStorage.setItem("teamup_v4_lead_role", currentLeadRole); } catch {}
        updateComposerModelUi();
        const task = findActiveTask();
        if (task?.blueprint) {
          void reviseBlueprint(task, { leadRole: currentLeadRole });
        } else if (activeView === "task") {
          renderActiveWorkspace();
        }
        status.textContent = `离线预览模式：已调整总负责为「${humanRoleName(currentLeadRole)}」（仅本地生效）`;
        showToast(`离线预览模式：当前总负责：${humanRoleName(currentLeadRole)}`, "ok");
        return;
      }
      if (res.networkError || res.status >= 500) {
        status.textContent = "主控切换申请结果待核对，可查看确认窗，或重试同一请求";
        showToast("主控切换申请结果待核对，请查看确认窗", "warn");
        return;
      }
      if (res.ok && res.data?.requestId) {
        if (res.data.applied === true || res.data.state === "applied") {
          pendingControlRole = null;
          confirmedControlRole = nextLead;
          currentLeadRole = nextLead;
          leadSelect.value = nextLead;
          try { window.localStorage.setItem("teamup_v4_lead_role", currentLeadRole); } catch {}
          updateComposerModelUi();
          status.textContent = `总负责已切换为 ${humanRoleName(nextLead)}`;
          showToast(`当前总负责：${humanRoleName(nextLead)}`, "ok");
          const task = findActiveTask();
          if (task?.blueprint && task.kind === "draft" && task.pendingStrict && !task.liveTaskId && !task.archived) {
            void reviseBlueprint(task, { leadRole: nextLead });
          } else if (activeView === "task") {
            renderActiveWorkspace();
          }
        } else if (res.data.state === "pending") {
          pendingControlRole = { role: nextLead, expiresAt: Date.now() + 600000 };
          status.textContent = `已提交主控切换申请：${humanRoleName(nextLead)}（单号 ${res.data.requestId}，待桌面确认窗批准生效）`;
          showToast(`已提交主控切换申请：${humanRoleName(nextLead)}，请在桌面确认窗批准`, "ok");
        } else if (["expired", "rejected", "stale"].includes(res.data.state)) {
          pendingControlRole = null;
          status.textContent = `原主控切换申请 ${res.data.requestId} 已失效或被拒绝，请重新提交`;
          showToast("原主控切换申请已失效，请重新提交", "warn");
        } else {
          pendingControlRole = null;
          status.textContent = `原主控切换申请 ${res.data.requestId} 已处理，当前主控以工作台状态为准`;
        }
        return;
      }
      const reasonCode = res.data?.code || "请求未受理";
      const activeLead = confirmedControlRole || baseLead;
      status.textContent = `主控切换申请未受理（${reasonCode}），已保留当前主控 ${humanRoleName(activeLead)}`;
      showToast(`主控切换未受理（${reasonCode}）`, "warn");
    });
  }

  const composerModePlaceholders = {
    dispatch: "说下想做什么，主控会按复杂度自动规划分工（说「先讨论」可先只读探讨）…",
    discuss: "和主控讨论方案细节、技术选型或拆单边界（只读不改文件）…",
    bakeoff: "描述比稿主题，主控将安排多端写入各自独立方案文件以便对比…",
  };
  let lastComposerMode = composerModeSelect?.value || "dispatch";
  function syncModePlaceholder() {
    if (!composerModeSelect || !message) return;
    const m = composerModeSelect.value || "dispatch";
    if (composerModePlaceholders[m]) message.placeholder = composerModePlaceholders[m];
  }
  function syncComposerModeForTask(task) {
    if (!composerModeSelect) return;
    void task;
    const nextMode = "dispatch";
    composerModeSelect.value = nextMode;
    lastComposerMode = nextMode;
    syncModePlaceholder();
  }
  if (composerModeSelect && message) {
    composerModeSelect.addEventListener("change", () => {
      const nextMode = composerModeSelect.value || "dispatch";
      if (nextMode !== lastComposerMode) {
        trackUiEvent("ui", "mode_switch", {
          mode: nextMode,
          meta: { fromMode: lastComposerMode, toMode: nextMode },
        });
        lastComposerMode = nextMode;
      }
      syncModePlaceholder();
    });
    syncModePlaceholder();
  }

  async function runBakeoffSummary() {
    if (suggesting || submitting) return;
    const task = findActiveTask();
    const taskRef = resolveTaskRef(task);
    if (!task || !isActiveLiveSnapshotTask(task) || !taskRef) {
      status.textContent = "仅支持对当前运行中的实时任务做比稿汇总。";
      return;
    }
    const sentProjectId = taskOwnerProjectId(task) || activeProjectId;
    const sentTaskId = task.id;
    const sentTaskRef = taskRef;
    const snapshot = getEffectiveSnapshot(task).snapshot || {};
    const snapLead = getSnapshotLeadRole(snapshot);
    const workerRoles = Array.isArray(snapshot.agents)
      ? snapshot.agents.map((a) => a?.id).filter((id) => typeof id === "string" && id !== snapLead)
      : [];

    suggesting = true;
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
    suggesting = false;
    draftControls();

    const stillViewing = isCurrentlyViewing(sentProjectId, sentTaskId, sentTaskRef);
    if (res.ok && res.data?.bakeoff) {
      const bo = res.data.bakeoff;
      const evtId = res.data?.event?.id;
      const alreadyRendered = Boolean(evtId && seenChatEventIds.has(`${task.id}::${sentTaskRef}::${evtId}`));
      markPostEventSeen(res.data?.event);
      if (evtId) {
        seenChatEventIds.add(`${task.id}::${sentTaskRef}::${evtId}`);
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

  chatBakeoffBtn?.addEventListener("click", () => {
    trackUiEvent("bakeoff", "summary_click", { role: "codex" });
    void runBakeoffSummary();
  });

  document.addEventListener("keydown", (event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === "Escape") {
      if (taskRenameDialog?.open) return;
      if (v5OnboardOpen) { event.preventDefault(); closeV5Onboarding(false); return; }
      if (v5Layer2Open) { event.preventDefault(); closeV5Layer2(); return; }
      if (projectModal && !projectModal.hidden) { event.preventDefault(); closeProjectModal(); return; }
      if (approvalModal && !approvalModal.hidden) { event.preventDefault(); closeApprovalModal({ userDismissed: true }); return; }
      if (chatBriefPanel && !chatBriefPanel.hidden && closeTaskBriefPanel()) { event.preventDefault(); return; }
      if (activeDrawer) { event.preventDefault(); setDrawer(""); return; }
      if (shell.classList.contains("is-mobile-sidebar-open")) { event.preventDefault(); setMobileSidebarOpen(false, { moveFocus: true }); }
    }
  });

  function syncPolicyUI() {
    if (pendingPolicy?.expiresAt && Date.now() >= pendingPolicy.expiresAt) {
      setPendingPolicy(null);
    }
    if (approvalTierSelect && approvalTier) {
      approvalTierSelect.value = approvalTier;
    }
    if (policyPendingBadge) {
      const showPending = Boolean(pendingPolicy && pendingPolicy.policy !== confirmedPolicy);
      policyPendingBadge.hidden = !showPending;
      if (showPending) {
        policyPendingBadge.textContent = "待系统确认";
        policyPendingBadge.title = `已请求切换为「${pendingPolicy.label}」，待桌面确认窗批准生效`;
      }
    }
  }

  if (approvalTierSelect) {
    if (approvalTier) approvalTierSelect.value = approvalTier;
    approvalTierSelect.addEventListener("change", async () => {
      const nextTier = normalizePolicyKey(approvalTierSelect.value);
      if (!nextTier) return;
      approvalTierTouched = true;
      const baseTier = confirmedPolicy || approvalTier || "auto";
      approvalTierSelect.value = baseTier;
      if (confirmedPolicy && nextTier === confirmedPolicy) {
        approvalTier = nextTier;
        try { window.localStorage.setItem("teamup_v4_tier", approvalTier); } catch {}
        syncPolicyUI();
        return;
      }
      const seq = ++policyRequestSeq;
      const res = await postAdminRequest("/api/policy/request", {
        target_policy: nextTier,
        requested_by: "workbench",
        reason: "用户从工作台切换确认方式",
      });
      if (seq !== policyRequestSeq) return;
      const activeTier = confirmedPolicy || baseTier;
      if (res.networkError || res.status >= 500) {
        approvalTier = activeTier;
        status.textContent = "改档结果待核对，可查看确认窗，或重试同一请求";
        syncPolicyUI();
        return;
      }

      if (res.ok && res.data) {
        const payload = res.data.request || res.data;
        const applied = payload.applied === true;
        const statusVal = payload.status;
        const label = payload.target_label || tierLabels[nextTier] || nextTier;
        if (["expired", "rejected", "stale"].includes(payload.state)) {
          approvalTier = activeTier;
          setPendingPolicy(null);
          status.textContent = "原改档请求已失效，请重新提交";
          syncPolicyUI();
          return;
        }
        if (["approved", "committed", "used"].includes(payload.state)) {
          approvalTier = activeTier;
          setPendingPolicy(null);
          status.textContent = "原改档请求已处理，当前挡位以工作台状态为准";
          syncPolicyUI();
          return;
        }
        if (!applied || statusVal === "pending_approval") {
          approvalTier = activeTier;
          setPendingPolicy({ policy: payload.target_policy || nextTier, label, expiresAt: Date.now() + 600000 });
          status.textContent = `已提交改档请求：${label}（待系统确认窗批准生效）`;
          syncPolicyUI();
          return;
        }
        setPendingPolicy(null);
        confirmedPolicy = nextTier;
        approvalTier = nextTier;
        try { window.localStorage.setItem("teamup_v4_tier", approvalTier); } catch {}
        status.textContent = "已调整为：" + label;
        syncPolicyUI();
        return;
      }

      if (res.unavailable) {
        setPendingPolicy(null);
        approvalTier = nextTier;
        try { window.localStorage.setItem("teamup_v4_tier", approvalTier); } catch {}
        status.textContent = `离线预览模式：已调整为「${tierLabels[nextTier]}」（仅本地生效）`;
        syncPolicyUI();
        return;
      }

      approvalTier = activeTier;
      status.textContent = "切换确认方式请求未受理，已保留当前档位。";
      syncPolicyUI();
    });
  }

  if (splitter) {
    const updateSplit = (pct, { persist = true } = {}) => {
      const { minPct, maxPct } = getChatPctBounds();
      const clamped = Math.max(minPct, Math.min(maxPct, Math.round(pct * 10) / 10));
      effectiveChatPct = clamped;
      chatPct = clamped;
      splitPane.style.setProperty("--chat-pct", clamped + "%");
      splitter.setAttribute("aria-valuemin", String(Math.round(minPct)));
      splitter.setAttribute("aria-valuemax", String(Math.round(maxPct)));
      splitter.setAttribute("aria-valuenow", String(Math.round(clamped)));
      if (persist) {
        try { window.localStorage.setItem("teamup_todos_chat_pct", String(clamped)); } catch {}
      }
    };
    splitter.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || window.innerWidth <= U1_MOBILE_BREAKPOINT) return;
      event.preventDefault();
      cancelActiveSplitterDrag();
      const rect = splitPane.getBoundingClientRect();
      if (!rect.width) return;
      const pointerId = event.pointerId;
      try { splitter.setPointerCapture(pointerId); } catch {}
      splitter.classList.add("is-dragging");
      document.body.classList.add("is-resizing-pane");
      const onMove = (moveEvent) => {
        if (moveEvent.pointerId !== pointerId || window.innerWidth <= U1_MOBILE_BREAKPOINT) return;
        const curRect = splitPane.getBoundingClientRect();
        if (!curRect.width) return;
        updateSplit(((moveEvent.clientX - curRect.left) / curRect.width) * 100);
      };
      const finishDrag = (endEvent) => {
        if (endEvent && endEvent.pointerId !== undefined && endEvent.pointerId !== pointerId) return;
        if (activeSplitterCancel === cleanup) activeSplitterCancel = null;
        cleanup();
      };
      const cleanup = () => {
        splitter.classList.remove("is-dragging");
        document.body.classList.remove("is-resizing-pane");
        try { splitter.releasePointerCapture(pointerId); } catch {}
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", finishDrag);
        window.removeEventListener("pointercancel", finishDrag);
        splitter.removeEventListener("lostpointercapture", finishDrag);
      };
      activeSplitterCancel = cleanup;
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", finishDrag);
      window.addEventListener("pointercancel", finishDrag);
      splitter.addEventListener("lostpointercapture", finishDrag);
    });
    splitter.addEventListener("dblclick", () => updateSplit(U1_DEFAULT_CHAT_PCT));
    splitter.addEventListener("keydown", (event) => {
      const { minPct, maxPct } = getChatPctBounds();
      const curEff = Math.max(minPct, Math.min(maxPct, effectiveChatPct));
      if (event.key === "ArrowLeft") { event.preventDefault(); updateSplit(curEff - 3); }
      else if (event.key === "ArrowRight") { event.preventDefault(); updateSplit(curEff + 3); }
      else if (event.key === "Home") { event.preventDefault(); updateSplit(minPct); }
      else if (event.key === "End") { event.preventDefault(); updateSplit(maxPct); }
    });
  }

  if (sidebarSplitter) {
    const updateSidebarW = (px, { persist = true } = {}) => {
      const { minW, maxW } = getSidebarWidthBounds();
      const clamped = Math.max(minW, Math.min(maxW, Math.round(px)));
      effectiveSidebarW = clamped;
      // Preserve a user's wider saved preference when squeezed at narrow maxW,
      // while always updating saved preference if they widen up to maxW from below or narrow below maxW.
      if (maxW >= 320 || clamped < maxW || sidebarWidth < clamped) {
        sidebarWidth = clamped;
        if (persist) {
          try { window.localStorage.setItem("teamup_sidebar_width", String(sidebarWidth)); } catch {}
        }
      }
      shell.style.setProperty("--sidebar-w", clamped + "px");
      sidebarSplitter.setAttribute("aria-valuemax", String(maxW));
      sidebarSplitter.setAttribute("aria-valuenow", String(clamped));
      const { minPct, maxPct } = getChatPctBounds();
      const effChat = Math.max(minPct, Math.min(maxPct, chatPct));
      effectiveChatPct = effChat;
      splitPane.style.setProperty("--chat-pct", effChat + "%");
      splitter?.setAttribute("aria-valuemin", String(Math.round(minPct)));
      splitter?.setAttribute("aria-valuemax", String(Math.round(maxPct)));
      splitter?.setAttribute("aria-valuenow", String(Math.round(effChat)));
    };
    sidebarSplitter.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || window.innerWidth <= U1_MOBILE_BREAKPOINT) return;
      event.preventDefault();
      cancelActiveSplitterDrag();
      const pointerId = event.pointerId;
      try { sidebarSplitter.setPointerCapture(pointerId); } catch {}
      sidebarSplitter.classList.add("is-dragging");
      document.body.classList.add("is-resizing-pane");
      const onMove = (moveEvent) => {
        if (moveEvent.pointerId !== pointerId || window.innerWidth <= U1_MOBILE_BREAKPOINT) return;
        const rect = shell.getBoundingClientRect();
        updateSidebarW(moveEvent.clientX - rect.left);
      };
      const finishDrag = (endEvent) => {
        if (endEvent && endEvent.pointerId !== undefined && endEvent.pointerId !== pointerId) return;
        if (activeSplitterCancel === cleanup) activeSplitterCancel = null;
        cleanup();
      };
      const cleanup = () => {
        sidebarSplitter.classList.remove("is-dragging");
        document.body.classList.remove("is-resizing-pane");
        try { sidebarSplitter.releasePointerCapture(pointerId); } catch {}
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", finishDrag);
        window.removeEventListener("pointercancel", finishDrag);
        sidebarSplitter.removeEventListener("lostpointercapture", finishDrag);
      };
      activeSplitterCancel = cleanup;
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", finishDrag);
      window.addEventListener("pointercancel", finishDrag);
      sidebarSplitter.addEventListener("lostpointercapture", finishDrag);
    });
    sidebarSplitter.addEventListener("dblclick", () => {
      sidebarWidth = U1_DEFAULT_SIDEBAR_W;
      try { window.localStorage.setItem("teamup_sidebar_width", String(U1_DEFAULT_SIDEBAR_W)); } catch {}
      applyResponsiveClamps();
    });
    sidebarSplitter.addEventListener("keydown", (event) => {
      const { minW, maxW } = getSidebarWidthBounds();
      const curEff = Math.max(minW, Math.min(maxW, effectiveSidebarW));
      if (event.key === "ArrowLeft") { event.preventDefault(); updateSidebarW(curEff - 16); }
      else if (event.key === "ArrowRight") { event.preventDefault(); updateSidebarW(curEff + 16); }
      else if (event.key === "Home") { event.preventDefault(); updateSidebarW(minW); }
      else if (event.key === "End") { event.preventDefault(); updateSidebarW(maxW); }
    });
  }

  function hideGanttTooltip() {
    if (!ganttTooltip) return;
    ganttTooltip.hidden = true;
    ganttTooltip.replaceChildren();
  }
  window.addEventListener("blur", hideGanttTooltip);
  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape") hideGanttTooltip();
  });

  function setBoardViewMode(mode) {
    const allowed = new Set(["result", "kanban", "gantt", "diff"]);
    const next = allowed.has(mode) ? mode : "kanban";
    const prevMode = boardViewMode;
    boardViewMode = next;
    hideGanttTooltip();
    for (const b of boardViewButtons) {
      const active = (b.dataset.boardView || "kanban") === next;
      b.classList.toggle("is-active", active);
      b.setAttribute("aria-pressed", String(active));
    }
    if (boardSubtools) boardSubtools.hidden = next !== "kanban" && next !== "gantt";
    if (todosColumns) todosColumns.hidden = next !== "kanban";
    if (todosGantt) todosGantt.hidden = next !== "gantt";
    if (todosResultView) todosResultView.hidden = next !== "result";
    if (todosDiffView) todosDiffView.hidden = next !== "diff";
    if (activeView === "task") renderKanban();
    positionV5BoardThumb();
    if (prevMode !== next) {
      const order = ["result", "kanban", "gantt", "diff"];
      const dir = order.indexOf(next) >= order.indexOf(prevMode) ? 1 : -1;
      const target = next === "result" ? todosResultView : next === "gantt" ? todosGantt : next === "diff" ? todosDiffView : todosColumns;
      animateV5Directional(target, dir);
    }
  }

  for (const btn of boardViewButtons) {
    btn.addEventListener("click", () => {
      setBoardViewMode(btn.dataset.boardView || "kanban");
    });
  }

  chatRosterBtn?.addEventListener("click", () => {
    railSessions?.click();
  });
  stageStepper?.addEventListener("click", () => {
    if (window.innerWidth <= U1_MOBILE_BREAKPOINT && splitPane?.classList.contains("is-mobile-board")) {
      mobileBackChatBtn?.click();
    }
    chatBriefBtn?.click();
  });
  stageCacheMeter?.addEventListener("click", () => {
    openV5Layer2("cache");
  });
  composerMentionBtn?.addEventListener("click", () => {
    if (!message || message.readOnly || message.disabled || isReadOnlyTask()) return;
    const cur = message.value || "";
    const prefix = cur && !/\s$/.test(cur) ? " @" : "@";
    message.value = cur + prefix;
    message.focus();
    message.dispatchEvent(new Event("input"));
  });

  function updateStageCacheMeter(cacheLedger) {
    if (!stageCacheMeter) return;
    if (!cacheLedger || typeof cacheLedger !== "object") {
      if (stageCacheRing) {
        stageCacheRing.style.setProperty("--cache-pct", "0%");
        stageCacheRing.className = "u1-cache-ring is-empty";
      }
      stageCacheMeter.classList.remove("is-warn");
      if (stageCacheRate) stageCacheRate.textContent = "暂无";
      if (stageCacheCover) stageCacheCover.textContent = "覆盖 0/0";
      stageCacheMeter.title = "查看真实逐调用缓存账本";
      return;
    }
    const mc = cacheLedger.modelCache || {};
    const cc = cacheLedger.collaborationCost || {};
    const rate = typeof mc.cacheHitRate === "number" && Number.isFinite(mc.cacheHitRate) ? mc.cacheHitRate : null;
    const covered = Number(mc.coveredCalls || 0);
    const total = Number(mc.totalCalls || 0);
    const sumCalls = Number(mc.sessionSummaryCalls || 0);
    const zeroInputCalls = Number(mc.zeroInputCalls || 0);
    const unknownCalls = Number(mc.unknownCalls || 0);
    const unreported = Number(mc.unreportedDispatches ?? cc.unreportedDispatches ?? 0);
    const conflicts = Number(mc.summaryConflicts ?? cc.summaryConflicts ?? 0);
    const warnParts = [];
    if (conflicts > 0) warnParts.push(`冲突 ${conflicts}`);
    if (unreported > 0) warnParts.push(`漏报 ${unreported}`);
    const hasWarn = warnParts.length > 0;
    const sumSuffix = sumCalls > 0 ? ` + 汇总 ${sumCalls}` : "";
    const warnSuffix = warnParts.length ? ` · ${warnParts.join(" · ")}` : "";

    stageCacheMeter.classList.toggle("is-warn", hasWarn);
    if (conflicts > 0) {
      if (stageCacheRing) {
        stageCacheRing.style.setProperty("--cache-pct", "100%");
        stageCacheRing.className = "u1-cache-ring is-warn";
      }
      if (stageCacheRate) stageCacheRate.textContent = "冲突";
      if (stageCacheCover) stageCacheCover.textContent = `冲突 ${conflicts} 处${unreported > 0 ? ` · 漏报 ${unreported}` : ""}`;
    } else if (rate !== null && Number(mc.knownInputTokens || 0) > 0) {
      const pct = Math.max(0, Math.min(100, Math.round(rate * 1000) / 10));
      if (stageCacheRing) {
        stageCacheRing.style.setProperty("--cache-pct", `${pct}%`);
        stageCacheRing.className = hasWarn ? "u1-cache-ring is-warn" : "u1-cache-ring";
      }
      if (stageCacheRate) stageCacheRate.textContent = `${pct}%`;
      if (stageCacheCover) stageCacheCover.textContent = `覆盖 ${covered}/${total}${sumSuffix}${warnSuffix}`;
    } else if (zeroInputCalls > 0 && unknownCalls === 0 && Number(mc.knownInputTokens || 0) === 0) {
      if (stageCacheRing) {
        stageCacheRing.style.setProperty("--cache-pct", "0%");
        stageCacheRing.className = hasWarn ? "u1-cache-ring is-warn" : "u1-cache-ring is-empty";
      }
      if (stageCacheRate) stageCacheRate.textContent = "无可计算";
      if (stageCacheCover) stageCacheCover.textContent = `覆盖 0/${total}${sumSuffix}${warnSuffix}`;
    } else if (total > 0) {
      if (stageCacheRing) {
        stageCacheRing.style.setProperty("--cache-pct", "0%");
        stageCacheRing.className = hasWarn ? "u1-cache-ring is-warn" : "u1-cache-ring is-unknown";
      }
      if (stageCacheRate) stageCacheRate.textContent = "未知";
      if (stageCacheCover) stageCacheCover.textContent = `覆盖 0/${total}${sumSuffix}${warnSuffix}`;
    } else if (sumCalls > 0) {
      if (stageCacheRing) {
        stageCacheRing.style.setProperty("--cache-pct", "0%");
        stageCacheRing.className = hasWarn ? "u1-cache-ring is-warn" : "u1-cache-ring is-unknown";
      }
      if (stageCacheRate) stageCacheRate.textContent = "汇总";
      if (stageCacheCover) stageCacheCover.textContent = `覆盖未知${warnSuffix}`;
    } else if (unreported > 0) {
      if (stageCacheRing) {
        stageCacheRing.style.setProperty("--cache-pct", "100%");
        stageCacheRing.className = "u1-cache-ring is-warn";
      }
      if (stageCacheRate) stageCacheRate.textContent = "漏报";
      if (stageCacheCover) stageCacheCover.textContent = `漏报 ${unreported} 笔`;
    } else {
      if (stageCacheRing) {
        stageCacheRing.style.setProperty("--cache-pct", "0%");
        stageCacheRing.className = "u1-cache-ring is-empty";
      }
      if (stageCacheRate) stageCacheRate.textContent = "暂无";
      if (stageCacheCover) stageCacheCover.textContent = "覆盖 0/0";
    }
    stageCacheMeter.title = mc.displayText ? `缓存账本：${mc.displayText}` : "查看真实逐调用缓存账本";
  }

  async function refreshStageCacheMeter() {
    if (!stageCacheMeter) return;
    const meterSeq = ++cacheMeterSeq;
    const rawHours = Number(analyticsWindowSelect?.value || 168);
    const windowHours = Math.max(1, Math.min(2160, Number.isFinite(rawHours) ? rawHours : 168));
    try {
      const res = await apiJson(`/api/telemetry/summary?window_hours=${windowHours}`, { timeoutMs: 20000 });
      if (meterSeq !== cacheMeterSeq) return;
      if (res.ok && res.data?.summary) {
        updateStageCacheMeter(res.data.summary.cacheLedger || null);
      }
    } catch (_) {
      // Non-blocking UI hint only
    }
  }

  function renderBoardResultView(task, snapshot, hasSnapshotView) {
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

    // 1. Seed authoritative current-round deliverables from dynamic pool snapshot cards FIRST.
    // Cards currently reworked/queued/executing/blocked are NOT shown as current deliverables.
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

    // 2. Enrich current-round pool cards ONLY from same-attempt + same-role conclusions,
    //    and append non-card conclusions (e.g. review findings / legacy receipts).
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
          continue; // Superseded by rework / retry / non-passed current state
        }
        const cardAttempt = Number(snapCard.attempt || 0) || 0;
        const cardRole = String(snapCard.assignedRole || "").trim();
        if (itemAttempt > 0 && cardAttempt > 0 && itemAttempt !== cardAttempt) {
          continue; // Different attempt -> do not mix rounds
        }
        if (roleId && cardRole && roleId !== cardRole) {
          continue; // Reassigned to a different role -> do not mix authors/commits
        }
        if (itemAttempt === 0 && cardAttempt > 1) {
          const cardCommitShort = typeof snapCard.commitSha === "string" && snapCard.commitSha.length >= 7
            ? snapCard.commitSha.slice(0, 8) : "";
          const matchesCommit = cardCommitShort && citations.some((c) => c.includes(cardCommitShort));
          const cardDelSum = String(snapCard.delivery?.deliverySummary || "").trim();
          const matchesSummary = cardDelSum && summary === cardDelSum;
          if (!matchesCommit && !matchesSummary) {
            continue; // Untagged older handback cannot bleed into attempt >= 2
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

  function renderBoardDiffView(task, snapshot, hasSnapshotView) {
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
      if (isCodeTask && hasSnapshotView && chatDiffBtn && !chatDiffBtn.hidden) chatDiffBtn.click();
      else railReview?.click();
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

  function updateU1TopicAndStage(task, effSnap, hasSnapshotView = false) {
    const snapTask = hasSnapshotView ? (effSnap?.task || null) : null;
    const statusRaw = String(snapTask?.status || task?.status || "").toLowerCase();
    const acceptance = hasSnapshotView ? classifyTaskAcceptance(effSnap) : null;
    const pendingDecs = Array.isArray(task?.decisions)
      ? task.decisions.filter((d) => d && d.status !== "confirmed" && d.blocking !== false)
      : [];
    const pool = snapTask?.dispatchPool;
    const hasRunning = Boolean(
      (pool?.counts && (
        Number(pool.counts.running || 0) > 0
        || Number(pool.counts.rework || 0) > 0
        || Number(pool.counts.unclaimed || 0) > 0
      ))
      || (Array.isArray(pool?.cards) && pool.cards.some((c) => (
        ["executing", "running", "verifying", "retrying", "rescuing", "queued"].includes(String(c?.status || ""))
      )))
    );
    const curTaskRef = resolveTaskRef(task);
    const reviewActive = Boolean(
      (reviewInFlightTaskRef && curTaskRef && reviewInFlightTaskRef === curTaskRef)
      || snapTask?.review?.status === "running"
    );
    const isAccepted = Boolean(
      statusRaw === "accepted"
      || task?.confirmedTerminal === "done"
      || task?.status === "done"
      || acceptance?.historicalAccepted === true
    );
    const isCancelled = Boolean(statusRaw === "cancelled" || task?.confirmedTerminal === "cancelled");
    const isFailed = Boolean(
      statusRaw === "failed"
      || statusRaw === "blocked_failed"
      || task?.confirmedTerminal === "failed"
    );

    let label = "准备就绪";
    let dotCls = "chat-status-dot";
    let activeStep = 0; // 0: decide, 1: execute, 2: review, 3: accept, 4: all done
    let allDone = false;

    if (isAccepted) {
      label = task?.archived ? "已归档 · 已验收" : "已验收";
      dotCls = "chat-status-dot";
      activeStep = 4;
      allDone = true;
    } else if (isCancelled) {
      label = task?.archived ? "已归档 · 已取消" : "已取消";
      dotCls = "chat-status-dot";
      activeStep = 0;
    } else if (isFailed) {
      label = task?.archived ? "已归档 · 未验收" : "受阻 · 待核验";
      dotCls = "chat-status-dot is-err";
      activeStep = 1;
    } else if (task?.archived) {
      label = "已归档";
      dotCls = "chat-status-dot";
      activeStep = 0;
    } else if (reviewActive) {
      label = "独立复核中";
      dotCls = "chat-status-dot is-run";
      activeStep = 2;
    } else if (statusRaw === "ready_to_accept" || snapTask?.collectReady === true) {
      label = "待验收";
      dotCls = "chat-status-dot is-warn";
      activeStep = 3;
    } else if (
      pendingDecs.length > 0
      || statusRaw === "pending_approval"
      || statusRaw === "approval"
      || task?.pendingStrict === true
      || task?.cliStartState === "pending"
      || taskHasPendingApproval(task, hasSnapshotView ? effSnap : null)
    ) {
      label = pendingDecs.length > 0 ? `待拍板 (${pendingDecs.length})` : "待你确认";
      dotCls = "chat-status-dot is-warn";
      activeStep = 0;
    } else if (statusRaw === "running" || statusRaw === "queued" || statusRaw === "executing" || hasRunning) {
      label = "执行中";
      dotCls = "chat-status-dot is-run";
      activeStep = 1;
    }
    if (chatStatusText) chatStatusText.textContent = label;
    if (chatStatusDot) chatStatusDot.className = dotCls;

    if (stageStepper) {
      const steps = [...stageStepper.querySelectorAll(".u1-step")];
      steps.forEach((el, idx) => {
        const isDone = allDone || idx < activeStep;
        const isNow = !allDone && idx === activeStep;
        el.classList.toggle("is-done", isDone);
        el.classList.toggle("is-now", isNow);
        if (isNow) el.setAttribute("aria-current", "step");
        else el.removeAttribute("aria-current");
      });
      const needsHuman = !allDone && !isFailed && !isCancelled && (
        pendingDecs.length > 0 || label === "待你确认" || task?.pendingStrict === true || taskHasPendingApproval(task, hasSnapshotView ? effSnap : null)
      );
      const autoFlow = !isFailed && !isCancelled && !needsHuman && (approvalTier || "turbo") === "turbo";
      stageStepper.classList.toggle("is-v5-auto-flow", autoFlow);
      stageStepper.classList.toggle("is-v5-all-done", allDone);
      stageStepper.classList.toggle("is-v5-attention", isFailed || needsHuman);
      stageStepper.title = allDone
        ? (approvalTier === "turbo" ? "已自动完成验收，全部产物已就绪" : "已完成验收，全部产物已就绪")
        : isFailed
          ? "执行受阻，点击查看处理详情"
          : needsHuman
            ? "有事项等你拍板，点击查看"
            : autoFlow
              ? `全自动推进中 · ${label}`
              : "查看任务进展简报";
    }

    if (chatRosterAvatars) {
      const roleSet = [];
      const addRole = (r) => {
        const norm = typeof r === "string" ? r.trim() : "";
        if (norm && !roleSet.includes(norm)) roleSet.push(norm);
      };
      if (hasSnapshotView) {
        addRole(getSnapshotLeadRole(effSnap));
        const pool = effSnap?.task?.dispatchPool;
        if (pool?.mode === "dynamic_pool" && Array.isArray(pool.cards)) {
          for (const c of pool.cards) {
            if (c?.assignedRole) addRole(c.assignedRole);
          }
        } else {
          const agents = Array.isArray(effSnap?.agents) ? effSnap.agents : [];
          for (const a of agents) addRole(a?.id);
        }
      } else if (task?.draft?.plan || task?.cliPlan?.plan) {
        const planView = task.draft || task.cliPlan;
        addRole(planView?.leadRole);
        for (const r of Object.keys(planView?.plan || {})) addRole(r);
      }
      const dots = roleSet.slice(0, 4).map((r) => {
        const lbl = String(humanRoleName(r) || r || "");
        const dot = node("span", "", "chat-roster-dot");
        dot.title = lbl;
        dot.dataset.role = r;
        dot.append(agentAvatar(r, "is-xs"));
        return dot;
      });
      chatRosterAvatars.replaceChildren(...dots);
      chatRosterAvatars.hidden = dots.length === 0;
    }
  }

  for (const btn of originButtons) {
    btn.addEventListener("click", () => {
      originFilter = btn.dataset.origin || "all";
      for (const b of originButtons) {
        const active = b === btn;
        b.classList.toggle("is-active", active);
        b.setAttribute("aria-pressed", String(active));
      }
      renderKanban();
    });
  }

  function stateBadge(states, value) {
    if (typeof value !== "string" || !Object.hasOwn(states, value)) return null;
    const [label, tone] = states[value];
    return node("span", label, "status-badge status-" + tone);
  }

  function ensureSessionRow(role, name) {
    const meta = hostsCatalogById.get(role);
    const badgeKey = String(meta?.badge || "");
    if (sessions.has(role)) {
      const existing = sessions.get(role);
      if (existing.nameEl && existing.nameEl.textContent !== name) {
        existing.nameEl.textContent = name;
      }
      if (existing.badgeKey !== badgeKey && existing.avatarEl) {
        const freshAv = agentAvatar(role, "is-sm");
        if (typeof existing.avatarEl.replaceWith === "function") {
          existing.avatarEl.replaceWith(freshAv);
        } else if (existing.select?.children) {
          const idx = existing.select.children.indexOf(existing.avatarEl);
          if (idx >= 0) existing.select.children[idx] = freshAv;
        }
        existing.avatarEl = freshAv;
        existing.badgeKey = badgeKey;
      }
      return existing;
    }
    const row = node("li", "", "workbench-session");
    const select = node("button", "", "workbench-session-select");
    select.type = "button";
    select.setAttribute("aria-pressed", "false");
    const [originLabel, originIcon] = hostOrigin(role);
    const originChip = node("span", "", "workbench-origin-chip");
    originChip.append(svgIcon(originIcon), document.createTextNode(originLabel));
    const avatarEl = agentAvatar(role, "is-sm");
    const nameEl = node("span", name, "workbench-session-name");
    select.append(avatarEl, nameEl, originChip);
    const details = node("div", "", "workbench-session-details");
    select.addEventListener("click", () => {
      focusedRole = focusedRole === role ? "" : role;
      applyFilter();
    });
    row.append(select, details);
    sessionList.append(row);
    const entry = { row, select, details, originChip, nameEl, avatarEl, badgeKey };
    sessions.set(role, entry);
    return entry;
  }

  for (const [role, name] of roles) {
    ensureSessionRow(role, name);
  }

  function refreshHostOriginBadges() {
    for (const [role, item] of sessions) {
      const [label, icon] = hostOrigin(role);
      item.originChip.replaceChildren(svgIcon(icon), document.createTextNode(label));
    }
  }

  function applyFilter() {
    const snapshot = window.SANYUAN_SAMPLE || {};
    const active = Array.isArray(snapshot.agents) ? snapshot.agents : [];
    const cards = [...taskView.querySelectorAll("#agent-progress .agent-card")];
    if (focusedRole && !active.some((a) => a.id === focusedRole) && !cards.some((c) => c.dataset.agent === focusedRole)) {
      focusedRole = "";
    }
    refreshHostOriginBadges();
    for (const [role, item] of sessions) {
      item.select.setAttribute("aria-pressed", String(focusedRole === role));
      item.select.disabled = !active.some((a) => a.id === role);
    }
    for (const card of cards) card.hidden = Boolean(focusedRole && card.dataset.agent !== focusedRole);
    if (focusedRole) {
      const displayName = humanRoleName(focusedRole);
      const clearBtn = node("button", "", "button button-secondary workbench-filter-clear");
      clearBtn.type = "button";
      clearBtn.append(svgIcon("icon-x"), document.createTextNode("看全部"));
      clearBtn.addEventListener("click", () => { focusedRole = ""; applyFilter(); });
      filterBar.replaceChildren(node("span", "只看：" + displayName, "workbench-filter-label"), clearBtn);
      filterBar.hidden = false;
    } else {
      filterBar.hidden = true;
      filterBar.replaceChildren();
    }
    renderKanban();
  }

  const quotaMetricLabels = {
    remainingRatio: "剩余额度",
    fiveHourRatio: "5 小时额度",
    weeklyRatio: "周额度",
    contextRatio: "上下文占用",
    cacheHitRatio: "缓存命中",
  };

  function validQuotaRatio(val) {
    return typeof val === "number" && Number.isFinite(val) && val >= 0 && val <= 1 ? val : null;
  }

  function quotaMeters(value) {
    const list = node("div", "", "workbench-quota");
    let reportedCount = 0;
    for (const [key, label] of Object.entries(quotaMetricLabels)) {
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

  function validPoolSubPools(pool) {
    const raw = Array.isArray(pool?.subPools) ? pool.subPools
      : Array.isArray(pool?.windows) ? pool.windows : [];
    return raw.map((sp) => {
      const pct = typeof sp?.pct === "number" && Number.isFinite(sp.pct)
        ? Math.max(0, Math.min(100, Math.round(sp.pct * 100) / 100))
        : (typeof sp?.remainingRatio === "number" && Number.isFinite(sp.remainingRatio)
          ? Math.max(0, Math.min(100, Math.round(sp.remainingRatio * 10000) / 100))
          : null);
      return {
        name: String(sp?.name || sp?.label || "余量"),
        pct,
        reset: String(sp?.reset || sp?.resetText || sp?.resetIn || ""),
      };
    }).filter((sp) => sp.pct !== null);
  }

  function roleQuotaSummary(roleId) {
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
    const qMap = liveQuotasOverride || (!isSnapshotStale() ? (snapshot.stardust?.quota || {}) : {});
    const q = qMap?.[roleId];
    const ratio = validQuotaRatio(q?.remainingRatio) ?? validQuotaRatio(q?.fiveHourRatio) ?? validQuotaRatio(q?.weeklyRatio);
    if (ratio !== null) {
      const pct = Math.round(ratio * 100);
      return { pct, label: `${pct}%` };
    }
    return { pct: null, label: roleId === "dsh" ? "暂不可查" : "未上报" };
  }

  const QUOTA_AUTO_REFRESH_INTERVAL_MS = 60000;
  const KIMI_AUTO_RENEW_COOLDOWN_MS = 180000;
  const NON_KIMI_QUOTA_ROLES = ["codex", "antigravity", "opencode", "dsh", "zcode", "kimiwork", "geminiweb"];
  let quotaAutoRefreshTimer = null;
  let quotaAutoRefreshInFlight = false;
  let lastQuotaForceRefreshAt = 0;
  let lastKimiAutoRenewAt = 0;

  function shouldExcludeKimiFromAutoRefresh() {
    const pools = normalizeQuotaPoolsArray(liveQuotaPoolsData?.pools);
    const kimiPool = pools.find(
      (item) => item && item.provider === "kimi_official" && item.reauthRole === "kimicode",
    );
    if (!kimiPool) return false;
    const current = poolLoginActivity.get(kimiPool.id);
    if (current?.busy || current?.confirmation || current?.error) return true;
    const now = Date.now();
    return lastKimiAutoRenewAt > 0 && (now - lastKimiAutoRenewAt) < KIMI_AUTO_RENEW_COOLDOWN_MS;
  }

  function canUseKimiRenewal() {
    return latestOpsCard?.capabilities?.kimiRenewal?.wired === true
      && latestOpsCard?.capabilities?.kimiRenewal?.supported !== false;
  }

  function maybeAutoRenewKimiPool(data) {
    if (typeof latestOpsCard !== "undefined" && latestOpsCard && !canUseKimiRenewal() && latestOpsCard?.capabilities?.providerSwitch?.wired !== true) return false;
    if (quotaManualRefreshActive || quotaAutoRefreshInFlight) return false;
    const now = Date.now();
    if (lastQuotaForceRefreshAt > 0 && (now - lastQuotaForceRefreshAt) < 5000) return false;
    const pools = normalizeQuotaPoolsArray(data?.pools);
    const kimiPool = pools.find(
      (item) => item && item.provider === "kimi_official" && item.reauthRole === "kimicode" && item.status === "refresh_pending",
    );
    if (!kimiPool) return false;
    const current = poolLoginActivity.get(kimiPool.id);
    if (current?.busy || current?.confirmation || current?.error) return false;
    if (lastKimiAutoRenewAt > 0 && (now - lastKimiAutoRenewAt) < KIMI_AUTO_RENEW_COOLDOWN_MS) return false;
    lastKimiAutoRenewAt = now;
    void triggerAutoQuotaRefresh({ minIntervalMs: 0, allowKimiAutoRenew: true });
    return true;
  }

  async function triggerAutoQuotaRefresh({ minIntervalMs = 0, allowKimiAutoRenew = false } = {}) {
    if (quotaManualRefreshActive || quotaAutoRefreshInFlight) return null;
    if (minIntervalMs > 0 && lastQuotaForceRefreshAt > 0 && (Date.now() - lastQuotaForceRefreshAt) < minIntervalMs) {
      return null;
    }
    const excludeKimi = !allowKimiAutoRenew && shouldExcludeKimiFromAutoRefresh();
    quotaAutoRefreshInFlight = true;
    try {
      return await refreshQuotasApi(true, false, {
        silent: true,
        roles: excludeKimi ? NON_KIMI_QUOTA_ROLES : null,
      });
    } finally {
      quotaAutoRefreshInFlight = false;
    }
  }

  function syncQuotaAutoRefreshTimer() {
    if (quotaAutoRefreshTimer !== null && typeof window.clearInterval === "function") {
      window.clearInterval(quotaAutoRefreshTimer);
      quotaAutoRefreshTimer = null;
    }
    if (isQuotaPanelVisible() && typeof window.setInterval === "function") {
      quotaAutoRefreshTimer = window.setInterval(() => {
        if (remoteSessionActive && !remoteSessionAuthenticated) return;
        if (isQuotaPanelVisible() && !document.hidden) {
          void triggerAutoQuotaRefresh({ minIntervalMs: 55000 });
        }
      }, QUOTA_AUTO_REFRESH_INTERVAL_MS);
    }
  }

  if (typeof document.addEventListener === "function") {
    document.addEventListener("visibilitychange", () => {
      if (remoteSessionActive && !remoteSessionAuthenticated) return;
      if (!document.hidden && isQuotaPanelVisible()) {
        void triggerAutoQuotaRefresh({ minIntervalMs: QUOTA_AUTO_REFRESH_INTERVAL_MS });
      }
    });
  }

  async function refreshQuotasApi(forcePoolRefresh = false, afterLogin = false, options = {}) {
    const silent = Boolean(options?.silent);
    const refreshRoles = Array.isArray(options?.roles) ? options.roles : null;
    if (!forcePoolRefresh && !afterLogin && (quotaManualRefreshActive || quotaAutoRefreshInFlight)) return;
    if (forcePoolRefresh) lastQuotaForceRefreshAt = Date.now();
    const revision = ++quotaReadRevision;
    const loginRevision = kimiLoginRevision;
    const refreshBody = refreshRoles ? { roles: refreshRoles } : {};
    const poolReq = forcePoolRefresh
      ? apiJson("/api/quota-pools/refresh", { method: "POST", body: refreshBody, timeoutMs: 20000 })
      : apiJson("/api/quota-pools");
    const [qpRes, qRes, pRes] = await Promise.all([
      poolReq,
      apiJson("/api/quotas"),
      apiJson("/api/providers"),
    ]);
    const hasPools = qpRes.ok && normalizeQuotaPoolsArray(qpRes.data?.pools).length > 0;
    const freshPools = hasPools && !qpRes.data.cache?.stale ? qpRes.data : null;
    if (revision !== quotaReadRevision) {
      if (forcePoolRefresh && loginRevision === kimiLoginRevision) {
        if (observeKimiRenewal(qpRes.data, hasPools)) lastKimiAutoRenewAt = Date.now();
      }
      return freshPools;
    }
    let changed = false;
    if (hasPools) {
      liveQuotaPoolsData = qpRes.data;
      changed = true;
    } else if (forcePoolRefresh && liveQuotaPoolsData) {
      liveQuotaPoolsData = { ...liveQuotaPoolsData, cache: { ...liveQuotaPoolsData.cache, stale: true } };
      changed = true;
    }
    if (qRes.ok && qRes.data) {
      const raw = qRes.data.quotas || qRes.data.projected || qRes.data;
      if (raw && typeof raw === "object" && !Array.isArray(raw)) {
        liveQuotasOverride = raw;
        ccSwitchAvailable = Boolean(qRes.data.dbAvailable);
        quotaSourceLabel = String(qRes.data.source || "");
        changed = true;
      }
    }
    if (pRes.ok && pRes.data) {
      if (pRes.data.roles && typeof pRes.data.roles === "object") {
        liveProvidersByRole = pRes.data.roles;
        changed = true;
      }
      pendingProviderSwitches = Array.isArray(pRes.data.pendingSwitches) ? pRes.data.pendingSwitches : [];
      if (typeof pRes.data.dbAvailable === "boolean") ccSwitchAvailable = pRes.data.dbAvailable;
    }
    if (forcePoolRefresh && loginRevision === kimiLoginRevision) {
      const renewalObserved = observeKimiRenewal(qpRes.data, hasPools);
      if (renewalObserved) lastKimiAutoRenewAt = Date.now();
      if (!renewalObserved && !silent) {
        if (hasPools && !qpRes.data.cache?.stale) showToast("额度数据已更新", "ok");
        else showToast(liveQuotaPoolsData ? "额度刷新未确认，显示上次数据" : "暂时无法刷新额度", "warn");
      }
    } else if (!forcePoolRefresh && !afterLogin && hasPools) {
      const renewalObserved = loginRevision === kimiLoginRevision ? observeKimiRenewal(qpRes.data, hasPools) : false;
      if (renewalObserved) lastKimiAutoRenewAt = Date.now();
      if (!renewalObserved) maybeAutoRenewKimiPool(qpRes.data);
    }
    if (changed) {
      updateComposerModelUi();
      if (isQuotaPanelVisible() || liveQuotaPoolsData) renderQuotaDashboard();
      else if (activeView === "task") {
        const activeTask = findActiveTask();
        if (activeTask) renderTaskChatHistory(activeTask);
      }
    }
    return freshPools;
  }

  const switchableApps = new Set(["codex", "kimi", "opencode"]);
  const switchableRoles = new Set(["codex", "kimicode", "opencode"]);

  function isProviderSwitchSupported(pv, roleId) {
    if (typeof pv?.switchSupported === "boolean") return pv.switchSupported;
    const app = String(pv?.appType || "").trim().toLowerCase();
    if (app) return switchableApps.has(app);
    return switchableRoles.has(String(roleId || "").trim().toLowerCase());
  }

  const openQuotaProviders = new Set();

  function selectPoolSubPoolsForModel(pool, modelId) {
    const subs = validPoolSubPools(pool);
    if (!subs.length) return subs;
    const raw = String(modelId || "").trim().toLowerCase();
    if (!raw) return subs;
    const exact = subs.filter((item) => String(item.name || "").trim().toLowerCase() === raw);
    if (exact.length) return exact;
    if (raw.includes("gemini")) {
      const gemini = subs.filter((item) => /gemini/i.test(String(item.name || "")));
      if (gemini.length) return gemini;
    } else if (/(claude|gpt|opus|sonnet|haiku|(^|[-_/])o[134]([-_.]|$))/i.test(raw)) {
      const thirdParty = subs.filter((item) => /(claude|gpt|3p|opus|sonnet)/i.test(String(item.name || "")));
      if (thirdParty.length) return thirdParty;
    }
    return subs;
  }

  function minPoolPct(pool, modelId = "") {
    const subs = selectPoolSubPoolsForModel(pool, modelId);
    return pool?.ok !== false && pool?.supported !== false && !pool?.stale && subs.length
      ? Math.min(...subs.map((item) => item.pct))
      : null;
  }

  function quotaTrack(pct) {
    const track = node("div", "", "quota-bar-track");
    const fill = node("div", "", "quota-bar-fill " + (pct < 20 ? "is-low" : pct < 30 ? "is-warn" : "is-ok"));
    fill.style.width = `${pct}%`;
    track.append(fill);
    return track;
  }

  function quotaSwitchButton(roleId, provider, label) {
    const button = node("button", label, "button button-secondary quota-switch-btn");
    button.type = "button";
    button.addEventListener("click", async () => {
      if (button.disabled || provider.switchSupported !== true || provider.isCurrent) return;
      button.disabled = true;
      const res = await apiJson("/api/providers/switch", {
        method: "POST",
        body: { role: roleId, providerId: provider.id, requestedBy: "workbench" },
      });
      button.disabled = false;
      if (res.ok && res.data?.status === "pending_approval") {
        showToast(`已提交 ${humanRoleName(roleId)} 账号切换，待系统确认窗批准`, "ok");
        void refreshQuotasApi();
      } else {
        showToast("切换账号请求待确认或未受理", "warn");
      }
    });
    return button;
  }

  const reauthRoles = new Set([...modeRoles, "kimiwork", "geminiweb"]);
  const kimiLoginRegions = new Set(["mainland-cn", "global"]);
  let kimiLoginRevision = 0;
  const poolLoginActivity = new Map();
  const lastKimiSamples = new Map();

  function setPoolLoginStatus(pool, region, label, details = {}, tone = "info") {
    const previous = poolLoginActivity.get(pool.id);
    const next = { label, region, ...details };
    if (previous && JSON.stringify(previous) === JSON.stringify(next)) return;
    poolLoginActivity.set(pool.id, next);
    if (typeof isQuotaPanelVisible === "function" ? isQuotaPanelVisible() : activeView === "quota") renderQuotaDashboard();
    if (pool.reauthRole === "kimicode") showToast(label, tone);
  }

  function trustedKimiVerificationUrl(value, userCode, region = "") {
    if (typeof value !== "string" || /\s/.test(value)
        || !/^https:\/\/(?:www\.)?kimi\.(?:com|ai)\/(?:code(?:\/(?:device|authorize_device))?|(?:oauth\/)?device)$/.test(value)
        || typeof userCode !== "string" || !/^[A-Z0-9-]{4,24}$/.test(userCode)) return "";
    const url = new URL(value);
    if (region === "global" && url.hostname !== "kimi.ai" && url.hostname !== "www.kimi.ai") return "";
    if (region === "mainland-cn" && url.hostname !== "kimi.com" && url.hostname !== "www.kimi.com") return "";
    if (url.pathname === "/code/authorize_device") url.searchParams.set("user_code", userCode);
    return url.href;
  }

  const loginErrors = {
    credential_dialog_busy: "该宿主已有授权正在进行，请先完成当前授权。",
    credential_dialog_unavailable: "暂时无法打开授权，请刷新后重试。",
    credential_confirmation_invalid: "换号确认已失效，请重新打开换号确认。",
    kimi_config_invalid: "Kimi Code 配置校验失败，请在终端运行 kimi doctor config。",
    kimi_region_mismatch: "Kimi 当前登录地区已变化，请刷新额度页后重试。",
    kimi_credential_changed: "Kimi 凭据已被其他操作更新，请刷新额度查看。",
    kimi_renewal_required: "当前凭据无法续期，请选择换号或重新登录。",
    kimi_renewal_timeout: "Kimi 凭据续期超时，请检查网络后重试。",
    kimi_switch_conflict: "Kimi 凭据已被其他操作更新，请刷新后重新确认。",
    kimi_credential_unverified: "Kimi CLI 未返回可验证的登录凭据，请检查宿主登录状态。",
    kimi_credential_commit_unavailable: "暂时无法安全保存 Kimi 凭据，请稍后重试。",
    kimi_quota_refresh_unverified: "授权已完成，额度读取待确认，请稍后刷新。",
    login_process_failed: "授权程序未成功完成，请检查宿主登录状态后重试。",
  };

  function showPoolLoginFailure(pool, region, reply, fallback, receipt) {
    const code = reply?.errorCode || reply?.code;
    const errorCode = Object.hasOwn(loginErrors, code) ? code : "";
    setPoolLoginStatus(pool, region, loginErrors[errorCode] || fallback, { error: true, errorCode, receipt }, "warn");
  }

  function kimiRenewalPending(pool) {
    return pool?.provider === "kimi_official" && pool.reauthRole === "kimicode" && pool.status === "refresh_pending";
  }

  function observeKimiRenewal(reply, hasPools) {
    const renewal = reply?.kimiRenewal;
    if (!renewal || renewal.mode !== "renew") return false;
    const pool = normalizeQuotaPoolsArray((hasPools ? reply : liveQuotaPoolsData)?.pools)
      .find((item) => item.id === renewal.poolId && item.provider === "kimi_official" && item.reauthRole === "kimicode");
    if (!pool) return false;
    const current = poolLoginActivity.get(pool.id);
    if (current?.busy || current?.confirmation) return true;
    if (renewal.state === "active" && /^login-[a-f0-9]{24}$/.test(renewal.loginReceipt || "")) {
      if (current?.receipt === renewal.loginReceipt) return true;
      void watchPoolLogin(pool, pool.reauthRegion, "renew", renewal.loginReceipt, renewal.pollExpiresAt);
      return true;
    }
    if (renewal.state === "failed") {
      const code = renewal.errorCode || renewal.code;
      const mappedCode = Object.hasOwn(loginErrors, code) ? code : "";
      if (renewal.loginReceipt && current?.receipt === renewal.loginReceipt) return false;
      if (!renewal.loginReceipt && current?.error && current.errorCode === mappedCode) return false;
      showPoolLoginFailure(pool, pool.reauthRegion, renewal, "Kimi 续期未能启动，请稍后重试。", renewal.loginReceipt);
      return true;
    }
    return false;
  }

  async function requestPoolLogin(pool, region, mode = "", confirmation = "") {
    if (typeof latestOpsCard !== "undefined" && latestOpsCard) {
      const kimiLogin = pool.provider === "kimi_official" && pool.reauthRole === "kimicode";
      const allowed = kimiLogin
        ? canUseKimiRenewal() || latestOpsCard?.capabilities?.providerSwitch?.wired === true
        : latestOpsCard?.capabilities?.providerSwitch?.wired === true;
      if (!allowed) return;
    }
    const role = pool.reauthRole;
    const current = poolLoginActivity.get(pool.id);
    if (!reauthRoles.has(role) || current?.busy) return;
    if (role === "kimicode" && (!kimiLoginRegions.has(region) || region !== pool.reauthRegion)) {
      showPoolLoginFailure(pool, region, { code: "kimi_region_mismatch" });
      return;
    }
    if (confirmation && (mode !== "switch" || confirmation !== current?.confirmation || region !== current?.region)) {
      showPoolLoginFailure(pool, region, null, "换号确认已变化，请重新确认。");
      return;
    }
    const body = { role, poolId: pool.id };
    if (mode) body.mode = mode;
    if (role === "kimicode") {
      kimiLoginRevision += 1;
      body.region = region;
    }
    if (confirmation) body.confirmation = confirmation;
    const state = (label, details = {}, tone = "info") => setPoolLoginStatus(pool, region, label, details, tone);
    state(mode === "renew" ? "正在通过 Kimi CLI 续期凭据…"
      : mode === "switch" && !confirmation ? "正在准备换号确认…" : "正在打开宿主…", { busy: true, mode });
    const result = await apiJson("/api/ops/credential-dialog", { method: "POST", body, timeoutMs: 20000 });
    if (!result.ok) {
      showPoolLoginFailure(pool, region, result.data, result.networkError
        ? "请求已中断，打开结果待确认。" : "授权请求未受理，请刷新后重试。");
      return;
    }
    if (mode === "switch" && !confirmation) {
      if (result.data?.state === "confirmation_required" && /^confirm-[a-f0-9]{32}$/.test(result.data.confirmation || "")) {
        state("授权成功后将更换当前 Kimi Official 登录。", { mode, confirmation: result.data.confirmation });
      } else {
        showPoolLoginFailure(pool, region, result.data, "未取得换号确认，请稍后重试。");
      }
      return;
    }
    const receipt = result.data?.loginReceipt;
    if (result.data?.state === "manual") {
      state("请在宿主窗口完成授权，再手动刷新额度。");
      return;
    }
    if (!/^login-[a-f0-9]{24}$/.test(receipt || "") || result.data?.state !== "active") {
      showPoolLoginFailure(pool, region, result.data, "未取得授权回执，请刷新后重试。");
      return;
    }
    await watchPoolLogin(pool, region, mode, receipt, result.data.pollExpiresAt);
  }

  async function watchPoolLogin(pool, region, mode, receipt, pollExpiresAt) {
    const state = (label, details = {}, tone = "info") => setPoolLoginStatus(pool, region, label, { mode, receipt, ...details }, tone);
    const failed = (reply, fallback) => showPoolLoginFailure(pool, region, reply, fallback, receipt);
    state(mode === "renew" ? "正在通过 Kimi CLI 续期凭据…" : "等待宿主授权…", { busy: true });
    const watchBudget = mode === "switch" ? 345000 : mode === "renew" ? 105000 : 120000;
    const localDeadline = Date.now() + watchBudget;
    const deadline = Number.isFinite(pollExpiresAt) ? Math.min(pollExpiresAt, localDeadline) : localDeadline;
    for (let i = 0; i <= watchBudget / 2000 && Date.now() < deadline; i += 1) {
      await new Promise((resolve) => window.setTimeout(resolve, 2000));
      if (poolLoginActivity.get(pool.id)?.receipt !== receipt) return;
      const observed = await apiJson("/api/ops/credential-dialog?receipt=" + encodeURIComponent(receipt), { timeoutMs: 5000 });
      if (poolLoginActivity.get(pool.id)?.receipt !== receipt) return;
      if (!observed.ok || !observed.data?.ok) {
        if (observed.networkError) continue;
        failed(observed.data, "授权状态暂不可查，请检查宿主。");
        return;
      }
      const reply = observed.data;
      if (reply.state === "active") {
        const url = pool.reauthRole === "kimicode" ? trustedKimiVerificationUrl(reply.verificationUrl, reply.userCode, region) : "";
        if (url) {
          state("设备码已就绪，请打开 Kimi 授权页。", { busy: true, userCode: reply.userCode, url });
        }
        continue;
      }
      if (reply.state === "completed") {
        if (mode === "switch") lastKimiSamples.delete(pool.id);
        state("授权已确认，正在读取额度…", { busy: true });
        const fresh = await refreshQuotasApi(false, true);
        if (poolLoginActivity.get(pool.id)?.receipt !== receipt) return;
        const latestPool = normalizeQuotaPoolsArray(fresh?.pools).find((item) => item.id === pool.id);
        const refreshed = reply.quotaRefreshed === true && latestPool?.status === "ok"
          && !latestPool.stale && validPoolSubPools(latestPool).length > 0;
        if (mode === "renew") {
          if (!refreshed) {
            failed(reply, "Kimi 授权已确认，额度读取待确认。");
          } else {
            state(reply.renewed === true ? "凭据已续期，额度已刷新" : "当前凭据仍有效，额度已刷新", {}, "ok");
          }
        } else if (mode === "switch" && !refreshed) {
          failed(reply, "Kimi 授权已完成，额度读取待确认。");
        } else {
          state(mode === "switch" ? "Kimi 授权已完成，额度已刷新" : "授权已完成。", {}, "ok");
        }
      } else if (reply.state === "manual") {
        state("请在宿主窗口完成授权，再手动刷新额度。");
      } else if (reply.state === "failed") {
        failed(reply, "宿主授权失败，请检查登录状态后重试。");
      } else {
        break;
      }
      return;
    }
    failed(null, "等待授权结果超时，请检查宿主或稍后刷新。");
  }

  function renderQuotaPoolView(poolsData) {
    const rememberDisclosure = (details) => {
      const key = details.dataset.quotaProvider;
      if (details.open) openQuotaProviders.add(key);
      else openQuotaProviders.delete(key);
    };
    for (const details of quotaCardsGrid?.querySelectorAll("details[data-quota-provider]") || []) {
      rememberDisclosure(details);
    }
    const poolsList = normalizeQuotaPoolsArray(poolsData.pools);
    const poolsById = new Map(poolsList.map((pool) => [pool.id, pool]));
    const bindings = poolsData.bindings && typeof poolsData.bindings === "object" ? poolsData.bindings : {};
    const localUsage = poolsData.localUsage && typeof poolsData.localUsage === "object" ? poolsData.localUsage : null;
    const viewRoles = [...new Set([...dynamicModeRoles(), "kimiwork", "geminiweb"])]
      .map((role) => [role, humanRoleName(role)]);
    const boundPools = new Set(viewRoles.map(([role]) => bindings[role]).filter((id) => poolsById.has(id)));
    const pricedUsage = localUsage ? viewRoles.map(([role]) => localUsage[role]) : poolsList;
    const price = (value) => (typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null);
    const costText = (value) => price(value) === null ? "—" : `$${value.toFixed(2)}`;
    const costs = pricedUsage.map((usage) => price(usage?.todayCostUsd)).filter((value) => value !== null);
    const totalTodayUsd = costs.length ? costs.reduce((sum, n) => sum + n, 0) : null;
    const roleModelId = (role) => {
      const roleModel = modelsCatalog?.[role] || {};
      return roleModel.selectedModel || roleModel.defaultModel || "";
    };
    const freshPct = (pool, modelId = "") => poolsData.cache?.stale ? null : minPoolPct(pool, modelId);
    const poolModels = new Map();
    for (const [role] of viewRoles) {
      const id = bindings[role];
      if (!poolsById.has(id)) continue;
      if (!poolModels.has(id)) poolModels.set(id, []);
      const mid = roleModelId(role);
      if (mid) poolModels.get(id).push(mid);
    }
    const remainPcts = [...boundPools].map((id) => {
      const pool = poolsById.get(id);
      const mids = poolModels.get(id) || [];
      if (!mids.length) return freshPct(pool);
      const matched = mids.map((mid) => freshPct(pool, mid)).filter((pct) => pct !== null);
      return matched.length ? Math.min(...matched) : freshPct(pool);
    }).filter((pct) => pct !== null);
    const avgRemain = remainPcts.length ? Math.round(remainPcts.reduce((sum, n) => sum + n, 0) / remainPcts.length) : null;
    const pctText = (pct) => pct === null ? "—" : `${pct}%`;
    const providerGroups = new Map();
    for (const pool of poolsList) {
      const key = pool.provider || pool.id;
      if (!providerGroups.has(key)) providerGroups.set(key, []);
      providerGroups.get(key).push(pool);
    }
    if (quotaSyncNote) {
      const stamp = formatShortTime(poolsData.syncedAt || poolsData.updatedAt || "");
      quotaSyncNote.textContent = poolsData.cache?.stale ? "使用上次额度快照"
        : stamp ? `更新于 ${stamp}` : "本地额度";
    }
    if (sidebarQuotaPill) {
      sidebarQuotaPill.textContent = avgRemain === null ? `${poolsList.length} 池` : pctText(avgRemain);
      sidebarQuotaPill.classList.toggle("is-low", remainPcts.some((p) => p < 25));
      sidebarQuotaPill.hidden = false;
    }

    if (quotaSummaryGrid) {
      const cards = [
        ["可查池平均剩余", pctText(avgRemain), avgRemain !== null && avgRemain < 20 ? "is-low" : ""],
        ["活跃绑定端", `${viewRoles.filter(([role]) => boundPools.has(bindings[role])).length} / ${viewRoles.length}`, ""],
        ["供应商池 / 账号", `${providerGroups.size} / ${poolsList.length}`, ""],
        ["今日本地花费", costText(totalTodayUsd), ""],
      ];
      quotaSummaryGrid.replaceChildren(...cards.map(([label, value, tone]) => {
        const card = node("div", "", "quota-kpi-card");
        card.append(node("span", label, "quota-kpi-label"), node("strong", value, "quota-kpi-value " + tone));
        return card;
      }));
    }

    if (quotaBindingsCard && quotaBindingsList) {
      const heading = node("div", "", "quota-binding-row quota-binding-heading");
      heading.setAttribute("role", "row");
      for (const text of ["端", "当前绑定账号 / 池", "模型与 Effort", "实时剩余", "今日耗费"]) {
        const cell = node("span", text);
        cell.setAttribute("role", "columnheader");
        heading.append(cell);
      }
      const bindingRows = viewRoles.map(([role, name]) => {
        const pool = poolsById.get(bindings[role]);
        const row = node("div", "", "quota-binding-row");
        row.setAttribute("role", "row");
        row.dataset.role = role;
        const host = node("div", "", "quota-binding-host");
        host.append(agentAvatar(role, "is-sm"), node("strong", name));
        const account = node("div", "", "quota-binding-account");
        account.append(node("strong", pool ? (pool.title || pool.provider || "额度池") : "未绑定"));
        if (pool?.account) account.append(node("span", pool.account));
        const roleModel = modelsCatalog?.[role] || {};
        const modelId = roleModel.selectedModel || roleModel.defaultModel;
        const model = roleModel.availableModels?.find((item) => item?.id === modelId);
        const label = modelId ? shortModelLabel(role) : isPullWorkerRole(role) ? (role === "geminiweb" ? "远程 MCP 协作托管" : "桌面端协作托管") : "查看模型";
        const modelCell = node("div", "", "quota-binding-model");
        const canOpen = role !== "zcode" || Boolean(pool || modelsCatalog?.zcode);
        const modelButton = node(canOpen ? "button" : "span", "", "quota-model-button");
        modelButton.append(node("span", canOpen ? label : "未接入"));
        const effort = modelEffortText(roleModel, model);
        if (effort) modelButton.append(node("span", effort, "quota-effort-badge"));
        if (canOpen) {
          modelButton.type = "button";
          modelButton.setAttribute("aria-label", `查看 ${name} 模型与推理等级`);
          modelButton.addEventListener("click", (event) => {
            event.stopPropagation();
            activeModelHoverRole = role;
            setActiveView("task");
            setComposerModelPopoverOpen(true);
            composerModelBtn?.focus({ preventScroll: true });
          });
        }
        modelCell.append(modelButton);
        const pct = freshPct(pool, modelId);
        const balance = node("div", "", "quota-binding-balance");
        if (pct === null) {
          balance.append(node("span", pool?.statusText || "—", "quota-empty-note"));
        } else {
          const matchedSubs = selectPoolSubPoolsForModel(pool, modelId);
          const allSubs = validPoolSubPools(pool);
          if (matchedSubs.length && matchedSubs.length < allSubs.length) {
            balance.title = `按当前模型匹配：${matchedSubs.map((s) => `${s.name} ${pctText(s.pct)}`).join(" / ")}`;
          }
          balance.append(quotaTrack(pct), node("span", pctText(pct), "quota-value"));
        }
        const cost = node("div", costText(localUsage?.[role]?.todayCostUsd), "quota-binding-cost");
        for (const cell of [host, account, modelCell, balance, cost]) cell.setAttribute("role", "cell");
        row.append(host, account, modelCell, balance, cost);
        return row;
      });
      quotaBindingsCard.hidden = false;
      quotaBindingsList.replaceChildren(heading, ...bindingRows);
    }

    if (!quotaCardsGrid) return;
    const renderPool = (pool, boundRoles) => {
      const card = node("article", "", "quota-agent-card");
      const login = poolLoginActivity.get(pool.id);
      const kimiLogin = pool.provider === "kimi_official" && pool.reauthRole === "kimicode";
      let subs = validPoolSubPools(pool);
      let showingPrevious = kimiRenewalPending(pool) && pool.stale === true && subs.length > 0;
      if (kimiLogin && login?.mode !== "switch") {
        const account = pool.account;
        const region = pool.reauthRegion;
        if (subs.length && pool.status === "ok" && !pool.stale && !poolsData.cache?.stale) {
          lastKimiSamples.set(pool.id, { account, region, subs });
        }
        const previous = lastKimiSamples.get(pool.id);
        if (!subs.length && kimiRenewalPending(pool) && previous && previous.account === account && previous.region === region) {
          subs = previous.subs;
          showingPrevious = true;
        }
      }
      const head = node("div", "", "quota-agent-head");
      const meta = node("div", "", "quota-agent-meta");
      const accountName = pool.account || (pool.provider === "geminiweb" ? "远程 MCP 协作托管" : pool.provider === "kimiwork" ? "桌面端协作托管" : "账号");
      meta.append(node("strong", accountName), node("span", boundRoles.length
        ? `正用于：${boundRoles.map((role) => humanRoleName(role)).join(" · ")}`
        : "备用账号"));
      const st = pool.status || "";
      const status = pool.statusText || (subs.length ? "正常" : "暂无额度");
      const tone = pool.stale ? "" : st === "auth_expired" || st === "ssrf_blocked" ? " is-danger"
        : pool.ok === true ? " is-ok" : st === "refresh_pending" || st === "rate_limited" || st === "network_error" ? " is-warn" : "";
      if (boundRoles.length === 1) head.append(agentAvatar(boundRoles[0], "is-sm"));
      head.append(meta, node("span", status, "conc-pill" + tone));
      card.append(head);
      if (pool.refreshStatusText) card.append(node("p", pool.refreshStatusText, "chat-msg-meta"));

      if (subs.length) {
        const bars = node("div", "", "quota-bars quota-account-bars");
        if (showingPrevious) bars.append(node("span", "上次额度", "quota-empty-note"));
        for (const sp of subs) {
          const row = node("div", "", "quota-bar-row");
          row.append(node("span", sp.name), node("span", sp.reset ? `${sp.pct}% · ${sp.reset}` : pctText(sp.pct), "quota-value"));
          row.append(quotaTrack(sp.pct));
          bars.append(row);
        }
        card.append(bars);
      }

      if (boundRoles.length > 1) {
        const breakdown = node("div", "", "quota-shared-details");
        for (const role of boundRoles) {
          const item = node("div", "", "quota-shared-role");
          const usage = localUsage?.[role];
          const hit = validQuotaRatio(usage?.cacheHitRatio);
          const identity = node("div", "", "quota-shared-model");
          identity.append(node("strong", humanRoleName(role)));
          const model = shortModelLabel(role);
          if (model !== "默认") identity.append(node("span", model));
          item.append(
            agentAvatar(role, "is-sm"),
            identity,
            node("span", costText(usage?.todayCostUsd)),
            node("span", `缓存 ${hit === null ? "—" : pctText(Math.round(hit * 100))}`),
          );
          breakdown.append(item);
        }
        card.append(breakdown);
      }

      const choices = node("div", "", "quota-account-actions");
      const canUseLegacyOpsDialogs = latestOpsCard?.capabilities?.providerSwitch?.wired === true;
      const canShowKimiRenewal = canUseKimiRenewal() || canUseLegacyOpsDialogs;
      if (pool.provider === "kimiwork") {
        card.append(node("p", "月度总额度（Kimi / Code 拆分）无官方公开 API。", "chat-msg-meta"));
        const subscription = node("a", "查看官方订阅页", "button button-secondary");
        subscription.href = "https://www.kimi.com/settings/subscription";
        subscription.target = "_blank";
        subscription.rel = "noopener noreferrer";
        choices.append(subscription);
      }
      if (pool.provider === "geminiweb") {
        card.append(node("p", "Gemini 网页端通过官方自定义远程 MCP 接入（Tailscale Funnel + OAuth 2.0）。", "chat-msg-meta"));
        const usageLink = node("a", "查看官方额度页", "button button-secondary");
        usageLink.href = "https://gemini.google.com/usage";
        usageLink.target = "_blank";
        usageLink.rel = "noopener noreferrer";
        const connectorLink = node("a", "打开 Gemini 自定义连接器", "button button-secondary");
        connectorLink.href = "https://gemini.google.com/customize/connectors";
        connectorLink.target = "_blank";
        connectorLink.rel = "noopener noreferrer";
        choices.append(usageLink, connectorLink);
      }
      if (reauthRoles.has(pool.reauthRole) && (kimiLogin ? canShowKimiRenewal : canUseLegacyOpsDialogs)) {
        if (kimiLogin) {
          const region = pool.reauthRegion;
          const renew = node("button", "立即续期", "button button-secondary");
          renew.type = "button";
          renew.disabled = Boolean(login?.busy || login?.confirmation);
          renew.setAttribute("aria-label", "立即续期 Kimi Official");
          renew.addEventListener("click", () => void requestPoolLogin(pool, region, "renew"));
          choices.append(renew);
          if (login?.confirmation) {
            const confirm = node("button", "继续换号", "button button-secondary");
            confirm.type = "button";
            confirm.addEventListener("click", () => void requestPoolLogin(pool, login.region, "switch", login.confirmation));
            const cancel = node("button", "取消", "button button-secondary");
            cancel.type = "button";
            cancel.addEventListener("click", () => setPoolLoginStatus(pool, login.region, "已取消换号。"));
            choices.append(confirm, cancel);
          } else {
            const change = node("button", "换号 / 重新登录", "button button-secondary");
            change.type = "button";
            change.disabled = Boolean(login?.busy);
            change.setAttribute("aria-label", "换号或重新登录 Kimi Official");
            change.addEventListener("click", () => void requestPoolLogin(pool, region, "switch"));
            choices.append(change);
          }
        } else {
          const label = pool.reauthRole === "geminiweb" ? "打开连接器配置" : pool.reauthRole === "kimiwork" ? "打开桌面客户端" : "重新登录授权";
          const reauth = node("button", label, "button button-secondary");
          reauth.type = "button";
          reauth.disabled = Boolean(login?.busy);
          reauth.setAttribute("aria-label", `${label} ${humanRoleName(pool.reauthRole)}`);
          reauth.addEventListener("click", () => void requestPoolLogin(pool, undefined));
          choices.append(reauth);
        }
        if (login?.label) {
          const feedback = node("div", "", "quota-login-status");
          feedback.setAttribute("role", login.error ? "alert" : "status");
          feedback.setAttribute("aria-atomic", "true");
          if (login.errorCode) feedback.dataset.errorCode = login.errorCode;
          feedback.append(node("span", login.label));
          if (login.userCode) {
            feedback.append(node("code", login.userCode));
            const link = node("a", "打开 Kimi 授权页");
            link.href = login.url;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            feedback.append(link);
          }
          card.append(feedback);
        }
      }
      if (Array.isArray(pool.switchTargets)) {
        const shownTargets = new Set();
        for (const target of pool.switchTargets) {
          const role = target?.role;
          const available = liveProvidersByRole?.[role];
          const pv = Array.isArray(available) && typeof target?.providerId === "string" && target.providerId
            ? available.find((item) => item.id === target.providerId && item.switchSupported === true && !item.isCurrent)
            : null;
          if (!pv || bindings[role] === pool.id || !viewRoles.some(([rid]) => rid === role) || shownTargets.has(role)) continue;
          shownTargets.add(role);
          choices.append(quotaSwitchButton(role, pv, `设为 ${humanRoleName(role)} 当前账号`));
        }
      }
      if (choices.children.length) card.append(choices);
      return card;
    };

    const providerSections = [...providerGroups.entries()].sort((a, b) => (
      Number(b[1].some((pool) => boundPools.has(pool.id))) - Number(a[1].some((pool) => boundPools.has(pool.id)))
    )).map(([key, accounts]) => {
      const section = node("section", "", "quota-provider-group");
      const active = accounts.filter((pool) => boundPools.has(pool.id));
      const backups = accounts.filter((pool) => !boundPools.has(pool.id));
      const sharedSubscription = active.some((pool) => viewRoles.filter(([role]) => bindings[role] === pool.id).length > 1);
      const groupTitle = key === "opencode_go"
        ? (sharedSubscription ? "OpenCode Go · 共享订阅池" : "OpenCode Go · 订阅池")
        : (accounts[0]?.title || "账号池");
      const head = node("div", "", "quota-provider-heading");
      head.append(node("h4", groupTitle), node("span", `${accounts.length} 个账号`, "quota-empty-note"));
      section.append(head);
      for (const pool of active) {
        section.append(renderPool(pool, viewRoles.filter(([role]) => bindings[role] === pool.id).map(([role]) => role)));
      }
      if (backups.length) {
        const best = backups.map(freshPct).filter((pct) => pct !== null);
        const suffix = best.length ? ` · 最高可用 ${Math.max(...best)}%` : "";
        const more = node("details", "", "quota-backups");
        more.dataset.quotaProvider = key;
        more.open = openQuotaProviders.has(key);
        const label = active.length ? `其余 ${backups.length} 个备用账号` : `${backups.length} 个备用账号`;
        const summary = node("summary", label + suffix);
        summary.setAttribute("aria-expanded", String(more.open));
        more.addEventListener("toggle", () => {
          if (more.isConnected === false) return;
          summary.setAttribute("aria-expanded", String(more.open));
          rememberDisclosure(more);
        });
        more.append(summary, ...backups.map((pool) => renderPool(pool, [])));
        section.append(more);
      }
      return section;
    });

    const switches = node("section", "", "quota-provider-group");
    for (const [role, name] of viewRoles) {
      const available = liveProvidersByRole?.[role];
      const options = Array.isArray(available)
        ? available.filter((pv) => pv.switchSupported === true && !pv.isCurrent) : [];
      if (!options.length) continue;
      const sel = node("select", "", "quota-select quota-provider-select");
      sel.setAttribute("aria-label", `${name} 供应商配置`);
      const placeholder = node("option", `选择 ${name} 配置`);
      placeholder.value = "";
      sel.append(placeholder);
      for (const pv of options) {
        const opt = node("option", pv.name);
        opt.value = pv.id;
        sel.append(opt);
      }
      const row = node("div", "", "quota-account-actions");
      const action = node("div");
      sel.addEventListener("change", () => {
        const selection = options.find((pv) => pv.id === sel.value);
        action.replaceChildren(...(selection ? [quotaSwitchButton(role, selection, "申请切换配置")] : []));
      });
      row.append(sel, action);
      const pending = pendingProviderSwitches.find((item) => item.role === role);
      if (pending) row.append(node("span", `待确认：${pending.providerName}`, "quota-switch-pending"));
      switches.append(row);
    }
    if (switches.children.length) {
      switches.prepend(node("h4", "供应商配置切换"));
      providerSections.push(switches);
    }
    quotaCardsGrid.classList.add("is-grouped");
    quotaCardsGrid.replaceChildren(node("h3", "供应商账号池", "quota-section-title"), ...providerSections);
  }

  function renderQuotaDashboard() {
    if (liveQuotaPoolsData && normalizeQuotaPoolsArray(liveQuotaPoolsData.pools).length > 0) {
      renderQuotaPoolView(liveQuotaPoolsData);
      return;
    }
    if (quotaBindingsCard) quotaBindingsCard.hidden = true;
    quotaCardsGrid?.classList.remove("is-grouped");
    const snapshot = window.SANYUAN_SAMPLE || {};
    const live = !isSnapshotStale();
    const quotaMap = liveQuotasOverride || (live ? (snapshot.stardust?.quota || {}) : {});
    if (quotaSyncNote) {
      quotaSyncNote.textContent = ccSwitchAvailable
        ? "cc-switch 实时同步"
        : (liveQuotasOverride ? "本地配额实时同步" : (live ? "实时同步" : "快照离线 · 未虚构数值"));
    }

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
    if (quotaSyncNote && ccSwitchAvailable && totalAllUsd > 0) {
      quotaSyncNote.textContent = `cc-switch 实时 · 今日 $${totalTodayUsd.toFixed(2)} · 累计 $${totalAllUsd.toFixed(2)}`;
    }
    const anyLow = reportedRoles.some(([r]) => {
      const q = quotaMap[r];
      const rem = validQuotaRatio(q?.remainingRatio);
      const fh = validQuotaRatio(q?.fiveHourRatio);
      return (rem !== null && rem < 0.25) || (fh !== null && fh < 0.25);
    });

    if (sidebarQuotaPill) {
      if (avgRemain !== null) {
        sidebarQuotaPill.textContent = Math.round(avgRemain * 100) + "%";
        sidebarQuotaPill.classList.toggle("is-low", anyLow);
        sidebarQuotaPill.hidden = false;
      } else if (avgCache !== null) {
        sidebarQuotaPill.textContent = Math.round(avgCache * 100) + "%";
        sidebarQuotaPill.classList.remove("is-low");
        sidebarQuotaPill.hidden = false;
      } else {
        sidebarQuotaPill.hidden = true;
      }
    }

    if (!quotaSummaryGrid || !quotaCardsGrid) return;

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
    quotaSummaryGrid.replaceChildren(...kpis.map((kpi) => {
      const card = node("div", "", "quota-kpi-card");
      card.append(node("span", kpi.label, "quota-kpi-label"), node("strong", kpi.value, "quota-kpi-value " + kpi.tone));
      return card;
    }));

    const ordered = [
      ...reportedRoles,
      ...roles.filter(([r]) => !reportedRoles.some(([rr]) => rr === r)),
    ];
    quotaCardsGrid.replaceChildren(...ordered.map(([roleId, roleName]) => {
      const q = quotaMap?.[roleId];
      const provList = Array.isArray(liveProvidersByRole?.[roleId]) ? liveProvidersByRole[roleId] : [];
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

          const pendingSw = pendingProviderSwitches.find((item) => item.role === roleId);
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

  let lastRenderedChatTaskId = "";
  let lastRenderedChatSig = "";
  let lastRenderedChatItemKeys = new Set();
  let lastRenderedKanbanTaskId = "";
  let lastRenderedKanbanSig = "";

  function currentUiLocale() {
    try {
      if (window.TeamUpI18n && typeof window.TeamUpI18n.getLocale === "function") {
        return String(window.TeamUpI18n.getLocale() || "zh-CN");
      }
    } catch {}
    return String(document.documentElement?.lang || "zh-CN");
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
          bp?.leadRole || currentLeadRole || "",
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
      diffOpts: diffRole?.options?.length || 0,
      bpFocus: activeDrawer === "blueprint" ? blueprintFocusRole : "",
      pinned,
      routingState: task._routingEvent?.state || "",
      bpId: task.blueprint?.blueprintId || "",
      bpRev: task.blueprint?.revision || 0,
      g2: task.gateStates?.gate2?.status || "",
      g3: task.gateStates?.gate3?.status || "",
      suggesting: Boolean(suggesting),
      submitting: Boolean(submitting),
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

  function renderTaskBriefPanel(task) {
    if (!chatBriefPanel || !chatBriefBtn) return;
    const isOpen = Boolean(task && briefOpenByTask.get(task.id));
    chatBriefBtn.setAttribute("aria-expanded", String(isOpen));
    stageStepper?.setAttribute("aria-expanded", String(isOpen));
    chatBriefBtn.hidden = !task;
    if (!task || !isOpen) {
      chatBriefPanel.hidden = true;
      chatBriefPanel.replaceChildren();
      return;
    }
    const brief = buildDeterministicBrief(task);
    chatBriefPanel.hidden = false;
    chatBriefPanel.replaceChildren();

    const head = node("div", "", "chat-brief-head");
    const verLabel = `v${brief?.issueVersion || task.issueVersion || 1} · 零模型调用`;
    head.append(
      node("strong", "进展简报"),
      node("span", verLabel, "chat-msg-meta"),
    );
    const closeBtn = node("button", "收起", "button button-ghost");
    closeBtn.type = "button";
    closeBtn.addEventListener("click", () => {
      briefOpenByTask.delete(task.id);
      renderTaskBriefPanel(task);
    });
    head.append(closeBtn);
    chatBriefPanel.append(head);

    const grid = node("div", "", "chat-brief-grid");
    const addRow = (label, items, emptyText) => {
      const row = node("div", "", "chat-brief-row");
      row.append(node("span", label, "chat-brief-label"));
      const ul = node("ul", "", "chat-brief-items");
      const list = Array.isArray(items) && items.length ? items : [emptyText];
      for (const it of list) {
        const txt = typeof it === "string" ? it : `${it.title || it.decisionId || ""}${it.impact ? `（${it.impact}）` : ""}`;
        ul.append(node("li", txt));
      }
      row.append(ul);
      grid.append(row);
    };
    addRow("变化", brief?.changed, "暂无新增里程碑变化");
    addRow("待拍板", [...(brief?.pendingDecisions || []), ...(brief?.blocked || [])], "当前无待拍板或受阻事项");
    addRow("下一步", brief?.nextSteps, "按当前计划继续推进");
    chatBriefPanel.append(grid);
  }

  function closeTaskBriefPanel({ restoreFocus = true } = {}) {
    if (!chatBriefPanel || chatBriefPanel.hidden) return false;
    const task = findActiveTask();
    if (!task) return false;
    briefOpenByTask.delete(task.id);
    renderTaskBriefPanel(task);
    if (restoreFocus) chatBriefBtn?.focus();
    return true;
  }

  chatBriefBtn?.addEventListener("click", () => {
    const task = findActiveTask();
    if (!task) return;
    const wasNearBottom = Boolean(
      stream && isChatStreamVisible()
      && (stream.scrollHeight - stream.scrollTop - stream.clientHeight) < 80
    );
    const nextOpen = !briefOpenByTask.get(task.id);
    if (nextOpen) _setBoundedMap(briefOpenByTask, task.id, true);
    else briefOpenByTask.delete(task.id);
    renderTaskBriefPanel(task);
    if (nextOpen && wasNearBottom && stream && isChatStreamVisible()) {
      window.requestAnimationFrame(() => {
        if (activeTaskId === task.id && isChatStreamVisible()) {
          stream.scrollTop = stream.scrollHeight;
        }
      });
    }
  });

  function renderTaskDecisionStrip(task) {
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
            // Switching preview NEVER confirms or mutates the committed decision; bound strictly to decVer!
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
            const hasSnapCtx = effCtx.isViewingLive || Boolean(resolveTaskRef(task) && historicalSnapshots.has(resolveTaskRef(task)));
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

  function renderTaskChatHistory(task) {
    const taskId = task?.id || "";
    const switchingTask = taskId !== lastRenderedChatTaskId;
    const chatVisibleNow = isChatStreamVisible();
    const nextChatSig = buildChatRenderSignature(task);
    if (!switchingTask && nextChatSig === lastRenderedChatSig) {
      if (stream && chatVisibleNow && pendingScrollRestoreTaskId === taskId) {
        suppressScrollCapture = true;
        try {
          stream.scrollTop = taskScrollTops.has(taskId)
            ? (taskScrollTops.get(taskId) || 0)
            : stream.scrollHeight;
          pendingScrollRestoreTaskId = "";
        } finally {
          suppressScrollCapture = false;
        }
      }
      return;
    }
    const prevScrollTop = stream && chatVisibleNow ? stream.scrollTop : null;
    const wasNearBottom = switchingTask || !stream || !chatVisibleNow
      || (stream.scrollHeight - stream.scrollTop - stream.clientHeight) < 80;
    const prevChatKeys = switchingTask ? new Set() : lastRenderedChatItemKeys;
    const nextChatKeys = new Set();
    const chatKeyCounts = new Map();
    const appendChatItem = (el, baseKey) => {
      const seq = (chatKeyCounts.get(baseKey) || 0) + 1;
      chatKeyCounts.set(baseKey, seq);
      const itemKey = `${baseKey}#${seq}`;
      nextChatKeys.add(itemKey);
      if (!switchingTask && prevChatKeys.size > 0 && !prevChatKeys.has(itemKey) && !isMotionReduced()) {
        el.classList.add("is-entering");
      }
      history.append(el);
    };
    lastRenderedChatTaskId = taskId;
    lastRenderedChatSig = nextChatSig;
    suppressScrollCapture = true;
    try {
      history.replaceChildren();
      if (taskEmptyHalo) {
        taskEmptyHalo.hidden = !(task?.kind === "draft" && task.status === "draft" && !task.archived
          && !task.events.length && !task.draftTurns?.length);
      }
      if (!task || !task.events.length) {
        history.hidden = true;
        lastRenderedChatItemKeys = new Set();
        return;
      }
      history.hidden = false;

    for (let idx = 0; idx < task.events.length; idx += 1) {
      const ev = task.events[idx];
      if (ev.collapsibleSystem) {
        const group = [ev];
        while (idx + 1 < task.events.length && task.events[idx + 1]?.collapsibleSystem) {
          idx += 1;
          group.push(task.events[idx]);
        }
        const foldLi = node("li", "", "chat-msg is-system-fold");
        const det = document.createElement("details");
        det.className = "chat-sys-fold";
        const foldKey = `${task.id}::${group[0]?.foldId || idx}`;
        det.open = Boolean(sysFoldOpenByKey.get(foldKey));
        det.addEventListener("toggle", () => {
          if (det.open) _setBoundedMap(sysFoldOpenByKey, foldKey, true);
          else sysFoldOpenByKey.delete(foldKey);
        });
        const latestItem = group[group.length - 1];
        const latestSummary = latestItem.summaryText || latestItem.text || latestItem.badgeText || "进展更新";
        const sumEl = document.createElement("summary");
        sumEl.textContent = `${group.length} 条系统/进度记录 · 最新：${String(latestSummary).slice(0, 64)}`;
        const ul = node("ul", "", "chat-sys-fold-list");
        for (const item of group) {
          const row = node("li", "", "chat-sys-fold-item");
          const who = item.roleName ? `${item.roleName} · ` : "";
          row.append(
            node("span", `${who}${item.summaryText || item.text || item.badgeText || ""}`),
            node("span", item.timeText || "", "chat-msg-meta"),
          );
          ul.append(row);
        }
        det.append(sumEl, ul);
        foldLi.append(det);
        appendChatItem(foldLi, `fold:${group[0]?.foldId || "sys"}`);
      } else if (ev.kind === "user") {
        const li = node("li", "", "chat-msg is-user");
        li.append(node("p", ev.text, "chat-user-bubble"));
        const receipt = formatDeliveryReceipt(ev);
        if (receipt) {
          const pill = node("span", receipt.text, "chat-receipt-pill" + (receipt.cls ? ` ${receipt.cls}` : ""));
          li.append(pill);
        }
        appendChatItem(li, `user:${String(ev.text || "").slice(0, 64)}`);
      } else if (ev.kind === "lead-thinking") {
        const nextEv = task.events[idx + 1]?.kind === "routing" ? task.events[++idx] : null;
        const li = node("li", "", "chat-msg is-lead");
        li.append(agentAvatar("lead", "is-md"));
        const body = node("div", "", "chat-msg-body");
        const head = node("div", "", "chat-msg-head");
        head.append(node("strong", "主控"), node("span", ev.headline || "已拆解安排", "chat-msg-meta"));
        body.append(head);

        const thought = document.createElement("details");
        thought.className = "chat-thought";
        thought.open = Boolean(ev.open);
        const sum = document.createElement("summary");
        sum.append(svgIcon("icon-chevron-right"), node("span", "思考过程"));
        const stepsList = node("ul", "", "chat-thought-steps");
        for (const stepText of (ev.steps || [])) stepsList.append(node("li", stepText));
        thought.append(sum, stepsList);
        body.append(thought);

        if (nextEv) {
          const splitIntro = node("p", `我把「${nextEv.draft.title}」拆给下面几位成员同步推进：`, "chat-text");
          splitIntro.setAttribute("data-i18n-system", "1");
          body.append(splitIntro);
          body.append(renderPlanList(task, nextEv));
          if (nextEv.state === "strict-wait") {
            const actWrap = node("div", "", "chat-msg-actions");
            const startBtn = node("button", "确认并开始", "chat-link-btn is-pill");
            startBtn.type = "button";
            startBtn.addEventListener("click", () => openApprovalModal("strict-dispatch", nextEv.draft, task));
            actWrap.append(startBtn);
            body.append(actWrap);
          }
        }
        li.append(body);
        appendChatItem(li, `lead-thinking:${ev.headline || ""}`);
      } else if (ev.kind === "routing") {
        const li = node("li", "", "chat-msg is-lead");
        li.append(agentAvatar("lead", "is-md"));
        const body = node("div", "", "chat-msg-body");
        const head = node("div", "", "chat-msg-head");
        head.append(node("strong", "主控"));
        const routeIntro = node("p", `我把「${ev.draft.title}」拆给下面几位成员同步推进：`, "chat-text");
        routeIntro.setAttribute("data-i18n-system", "1");
        body.append(head, routeIntro);
        body.append(renderPlanList(task, ev));
        li.append(body);
        appendChatItem(li, `routing:${ev.draft?.title || ""}`);
      } else if (ev.kind === "worker-report") {
        const [originLabel] = hostOrigin(ev.roleId, ev.executionMode || null);
        const li = node("li", "", "chat-msg is-worker");
        li.append(agentAvatar(ev.roleId, "is-md"));
        const body = node("div", "", "chat-msg-body");
        const head = node("div", "", "chat-msg-head");
        const metaParts = [originLabel, ev.badgeText, ev.timeText].filter(Boolean).join(" · ");
        head.append(node("strong", ev.roleName), node("span", metaParts, "chat-msg-meta"));
        const summaryEl = node("p", ev.summaryText, "chat-text");
        if (ev.isSystemSummary) summaryEl.setAttribute("data-i18n-system", "1");
        body.append(head, summaryEl);
        const liveLine = formatLiveProgressLine(ev.liveProgress);
        if (liveLine) {
          const livePhase = String(ev.liveProgress?.phase || "").trim().toLowerCase();
          const liveCls = livePhase === "advising" ? "chat-live-strip is-advising" : "chat-live-strip";
          body.append(node("p", liveLine, liveCls));
        }
        if (ev.canDiff && canLoadTaskDiff(task)) {
          const acts = node("div", "", "chat-msg-actions");
          const diffBtn = node("button", "看改动 →", "chat-link-btn");
          diffBtn.type = "button";
          diffBtn.addEventListener("click", () => openDiffForRole(ev.roleId, ev.cardId || ""));
          acts.append(diffBtn);
          body.append(acts);
        }
        li.append(body);
        appendChatItem(li, `worker:${ev.cardId || ev.roleId || "worker"}`);
      } else if (ev.kind === "lead-discuss") {
        const li = node("li", "", "chat-msg is-lead");
        if (ev.streamId) li.dataset.streamId = ev.streamId;
        li.append(agentAvatar("lead", "is-md"));
        const body = node("div", "", "chat-msg-body");
        const head = node("div", "", "chat-msg-head");
        const srcText = ev.streaming
          ? `本机主控 · ${humanRoleName(ev.controllerUsed || ev.leadRole || "codex")}`
          : ev.source === "local_cli"
            ? `本机主控 · ${humanRoleName(ev.controllerUsed)}`
            : ev.source === "custom_discusser"
              ? "主控讨论"
              : "规则辅助";
        head.append(
          node("strong", "主控"),
          node("span", srcText, "lead-discuss-source"),
          node("span", ev.mode === "bakeoff" ? "比稿规划" : "方案讨论", "chat-msg-meta"),
        );
        body.append(head);

        const thinkingText = typeof ev.thinking === "string" ? ev.thinking.trim() : "";
        if (ev.streaming || thinkingText) {
          const thought = document.createElement("details");
          thought.className = "chat-thought";
          const initialOpen = ev.streaming
            ? (ev.userToggledThinking ? Boolean(ev.thinkingOpen) : true)
            : Boolean(ev.thinkingOpen);
          thought.open = initialOpen;
          let suppressInitToggle = initialOpen;
          const sum = document.createElement("summary");
          const sumLabel = node(
            "span",
            ev.streaming ? (ev.streamStatus || "思考中…") : "思考过程",
            "chat-thought-label",
          );
          sum.append(svgIcon("icon-chevron-right"), sumLabel);
          const thoughtBody = node(
            "div",
            ev.streaming ? (ev.thinking || ev.streamStatus || "正在连接主控…") : thinkingText,
            "chat-thought-body",
          );
          thought.addEventListener("toggle", () => {
            if (suppressInitToggle && thought.open === initialOpen) {
              suppressInitToggle = false;
              return;
            }
            suppressInitToggle = false;
            ev.userToggledThinking = true;
            ev.thinkingOpen = thought.open;
          });
          thought.append(sum, thoughtBody);
          body.append(thought);
        }

        const replyEl = node(
          "p",
          ev.reply || "",
          "chat-text lead-discuss-reply" + (ev.streaming ? " is-streaming" : ""),
        );
        body.append(replyEl);

        if (ev.streaming) {
          const streamActs = node("div", "", "chat-msg-actions");
          if (typeof ev.onCancel === "function") {
            const stopBtn = node("button", "停止生成", "chat-link-btn");
            stopBtn.type = "button";
            stopBtn.addEventListener("click", () => ev.onCancel());
            streamActs.append(stopBtn);
          }
          body.append(streamActs);
          li.append(body);
          appendChatItem(li, `discuss:${ev.streamId || ev.discussionId || "stream"}`);
          continue;
        }

        const warns = Array.isArray(ev.warnings) ? ev.warnings.filter((w) => typeof w === "string" && w.trim()) : [];
        if (warns.length > 0) {
          body.append(node("p", warns.join("；"), "lead-discuss-warning"));
        }

        const lead = ev.leadRole || ev.bakeoffDraft?.leadRole || "codex";
        const rosterState = resolveDiscussCardRoster(ev);
        const selectableRoles = rosterState.selectableRoles;
        const activeMode = rosterState.activeMode;
        const viewRoster = activeMode === "bakeoff" ? rosterState.bakeoff : rosterState.dispatch;
        const selected = viewRoster.active;
        const missingSelected = viewRoster.missing;
        ev.selectedRoles = [...viewRoster.intended];

        if (rosterState.rostersSplit) {
          const modeSwitch = node("div", "", "host-mode-toggle");
          modeSwitch.setAttribute("role", "group");
          modeSwitch.setAttribute("aria-label", "查看拟派工或比稿成员");
          for (const [mKey, mLabel] of [["dispatch", "派工成员"], ["bakeoff", "比稿成员"]]) {
            const mBtn = node("button", mLabel, "button button-secondary");
            mBtn.type = "button";
            mBtn.dataset.rosterMode = mKey;
            mBtn.setAttribute("aria-pressed", String(activeMode === mKey));
            mBtn.addEventListener("click", () => {
              ev.activeRosterMode = mKey;
              renderTaskChatHistory(task);
            });
            modeSwitch.append(mBtn);
          }
          body.append(modeSwitch);
        }

        const pillsWrap = node("div", "", "lead-role-pills");
        pillsWrap.setAttribute("role", "group");
        pillsWrap.setAttribute("aria-label", "选择参与成员");
        for (const rId of selectableRoles) {
          const active = selected.includes(rId);
          const pill = node("button", humanRoleName(rId), "lead-role-pill" + (active ? " is-selected" : ""));
          pill.type = "button";
          pill.setAttribute("aria-pressed", String(active));
          pill.addEventListener("click", () => {
            const nextIntended = [...viewRoster.intended];
            const idxSel = nextIntended.indexOf(rId);
            if (idxSel >= 0) nextIntended.splice(idxSel, 1);
            else nextIntended.push(rId);
            setDiscussCardIntendedRoles(ev, activeMode, nextIntended);
            renderTaskChatHistory(task);
          });
          pillsWrap.append(pill);
        }
        for (const mRole of missingSelected) {
          const deadPill = node("button", `${humanRoleName(mRole)}（已禁用 ×）`, "lead-role-pill is-selected");
          deadPill.type = "button";
          deadPill.dataset.missingRole = mRole;
          deadPill.addEventListener("click", () => {
            const nextIntended = viewRoster.intended.filter((r) => r !== mRole);
            setDiscussCardIntendedRoles(ev, activeMode, nextIntended);
            renderTaskChatHistory(task);
          });
          pillsWrap.append(deadPill);
        }
        body.append(pillsWrap);
        if (missingSelected.length > 0) {
          body.append(node(
            "p",
            `已选成员当前不可用（${missingSelected.map((r) => humanRoleName(r)).join("、")}），请移除不可用成员并确认名单后再发起。`,
            "lead-discuss-warning",
          ));
        }

        const acts = node("div", "", "chat-msg-actions");
        const cardDiscId = ev.discussionId || ev.discussionState?.discussionId || task.discussionId || "_default";
        const discStateById = task.discussionStates?.[cardDiscId] || null;
        const isLockedByLatest = Boolean(discStateById ? discStateById.dispatchLocked : task.discussionState?.dispatchLocked);
        const latestStateSeq = Number(discStateById?.stateSeq || task.discussionState?.stateSeq || 0);
        const cardStateSeq = Number(ev.stateSeq || ev.discussionState?.stateSeq || 0);
        const isStaleCard = Boolean(cardStateSeq > 0 && latestStateSeq > cardStateSeq);
        const enabledLeadsForCard = dynamicLeadRoles();
        const leadDisabled = !enabledLeadsForCard.includes(lead);
        const isReady = !leadDisabled && ev.readyToDispatch !== false && !ev.discussionState?.dispatchLocked && !isLockedByLatest && !isStaleCard;
        if (!isReady) {
          const waitText = leadDisabled
            ? `该讨论卡片的主控端（${humanRoleName(lead)}）已禁用，请重新发起讨论或切换启用主控端。`
            : isStaleCard
              ? "已有更新的讨论结论，请基于最新一条发起派工。"
              : ev.source === "rules_fallback" && warns.length > 0
                ? "主控 CLI 暂未响应，已降级为规则辅助。"
                : "讨论尚未收敛，请补充约束或选择方向后再派工。";
          acts.append(node("span", waitText, "chat-msg-meta"));
        }
        if (ev.source === "rules_fallback" && warns.length > 0 && !isStaleCard && !leadDisabled) {
          const retryBtn = node("button", "重试主控", "chat-link-btn is-pill");
          retryBtn.type = "button";
          retryBtn.disabled = Boolean(suggesting || submitting);
          retryBtn.addEventListener("click", () => {
            void retryLeadDiscussCard(task, ev);
          });
          acts.append(retryBtn);
        }
        const bakeoffNeedsPreview = rosterState.rostersDiverge && activeMode !== "bakeoff";
        const bakeoffReadyToClick = bakeoffNeedsPreview
          ? isReady
          : (isReady && rosterState.bakeoff.missing.length === 0 && rosterState.bakeoff.active.length >= 2);
        const bakeoffBtn = node("button", bakeoffNeedsPreview ? "预览比稿成员" : "发起比稿", "chat-link-btn is-pill");
        bakeoffBtn.type = "button";
        bakeoffBtn.disabled = !bakeoffReadyToClick;
        bakeoffBtn.addEventListener("click", () => {
          const cur = resolveDiscussCardRoster(ev);
          if (!isReady) return;
          if (cur.rostersDiverge && cur.activeMode !== "bakeoff") {
            ev.activeRosterMode = "bakeoff";
            renderTaskChatHistory(task);
            return;
          }
          if (cur.bakeoff.missing.length > 0 || cur.bakeoff.active.length < 2) {
            renderTaskChatHistory(task);
            return;
          }
          const boDraft = buildBakeoffDraftForRoles(ev, cur.bakeoff.active);
          void launchDraftFromDiscussion(task, boDraft, false, ev);
        });
        const dispatchNeedsPreview = rosterState.rostersDiverge && activeMode !== "dispatch";
        const dispatchReadyToClick = dispatchNeedsPreview
          ? (isReady && Boolean(ev.dispatchDraft))
          : (isReady && Boolean(ev.dispatchDraft) && rosterState.dispatch.missing.length === 0 && rosterState.dispatch.active.length >= 1);
        const dispatchBtn = node("button", dispatchNeedsPreview ? "预览派工成员" : "按此派工", "chat-link-btn");
        dispatchBtn.type = "button";
        dispatchBtn.disabled = !dispatchReadyToClick;
        dispatchBtn.addEventListener("click", () => {
          const cur = resolveDiscussCardRoster(ev);
          if (!isReady || !ev.dispatchDraft) return;
          if (cur.rostersDiverge && cur.activeMode !== "dispatch") {
            ev.activeRosterMode = "dispatch";
            renderTaskChatHistory(task);
            return;
          }
          if (cur.dispatch.missing.length > 0 || cur.dispatch.active.length < 1) {
            renderTaskChatHistory(task);
            return;
          }
          const dispDraft = buildDispatchDraftForRoles(ev, cur.dispatch.active);
          void launchDraftFromDiscussion(task, dispDraft, false, ev);
        });
        acts.append(bakeoffBtn, dispatchBtn);
        body.append(acts);
        li.append(body);
        appendChatItem(li, `discuss:${ev.streamId || ev.discussionId || "card"}`);
      } else if (ev.kind === "bakeoff-summary") {
        const li = node("li", "", "chat-msg is-lead");
        li.append(agentAvatar("lead", "is-md"));
        const body = node("div", "", "chat-msg-body");
        const head = node("div", "", "chat-msg-head");
        const srcText = ev.source === "local_cli"
          ? `本机主控 · ${humanRoleName(ev.controllerUsed)}`
          : ev.source === "custom_synthesizer"
            ? "主控比稿汇总"
            : "规则汇总";
        head.append(
          node("strong", "主控"),
          node("span", srcText, "lead-discuss-source"),
          node("span", ev.taskRef ? `比稿对比 · ${ev.taskRef}` : "比稿对比", "chat-msg-meta"),
        );
        body.append(head, node("p", ev.summary || "", "chat-text lead-discuss-reply"));

        if (Array.isArray(ev.comparison) && ev.comparison.length) {
          const list = node("div", "", "bakeoff-compare-list");
          for (const row of ev.comparison) {
            if (!row || !row.role) continue;
            const item = node("div", "", "bakeoff-compare-item");
            const rHead = node("div", "", "bakeoff-compare-head");
            const badgeText = row.role === ev.recommendedRole ? "建议基准" : (row.returned ? "已交回" : "未交回");
            rHead.append(
              node("strong", humanRoleName(row.role)),
              node("span", badgeText, "lead-discuss-source"),
            );
            item.append(rHead);
            const filesText = Array.isArray(row.files) && row.files.length
              ? `文件：${row.files.join("、")}`
              : "文件：暂无可读改动";
            item.append(node("div", filesText, "bakeoff-compare-files"));
            const pts = [...(Array.isArray(row.strengths) ? row.strengths : []), ...(Array.isArray(row.risks) ? row.risks : [])];
            if (pts.length) {
              const ul = node("ul", "", "bakeoff-compare-points");
              for (const pt of pts.slice(0, 4)) ul.append(node("li", String(pt)));
              item.append(ul);
            }
            list.append(item);
          }
          body.append(list);
        }
        if (ev.recommendation) {
          const recBox = node("div", "", "bakeoff-rec-box");
          recBox.append(node("strong", "主控建议："), document.createTextNode(ev.recommendation));
          body.append(recBox);
        }
        li.append(body);
        appendChatItem(li, `bakeoff:${ev.taskRef || "summary"}`);
      } else if (ev.kind === "lead-summary") {
        const taskAccepted = isTaskAcceptedNow(task);
        const taskClosed = taskAccepted || isTerminalTaskStatus(task);
        const li = node("li", "", "chat-msg is-lead");
        li.append(agentAvatar("lead", "is-md"));
        const body = node("div", "", "chat-msg-body");
        const head = node("div", "", "chat-msg-head");
        let statusText = "待你确认";
        let statusCls = "chat-msg-status-dot";
        let summaryBody = ev.text || "";
        if (ev.actionKind === "blocker") {
          statusText = "存在阻断项";
        } else if (ev.actionKind === "accepted") {
          statusText = ev.statusLabel || "已验收";
          statusCls = "chat-msg-status-dot is-ok";
        } else if (ev.actionKind === "drift") {
          statusText = ev.statusLabel || "历史已验收 · 当前待核";
        } else if (ev.actionKind === "unchecked") {
          statusText = ev.statusLabel || "历史已验收 · 当前未核";
        } else if (ev.actionKind === "approval-receipt") {
          statusText = ev.statusLabel || "审批回执";
          statusCls = ev.approved ? "chat-msg-status-dot is-ok" : "chat-msg-status-dot is-muted";
        } else if (ev.actionKind === "confirm" && taskClosed) {
          statusText = "历史说明";
          statusCls = "chat-msg-status-dot is-muted";
          summaryBody = taskAccepted
            ? "（历史阶段记录）本任务已完成终验，原等待确认提示已转为历史说明，无需再确认放行。"
            : "（历史阶段记录）本任务已结束，原确认入口已失效。";
        }
        head.append(node("strong", "主控"), node("span", statusText, statusCls));
        body.append(head, node("p", summaryBody, "chat-text"));
        const acts = node("div", "", "chat-msg-actions");
        if (ev.actionKind !== "approval-receipt" && isActiveLiveSnapshotTask(task)) {
          const snapLead = getSnapshotLeadRole();
          const diffTarget = [...(diffRole?.options || [])].map((o) => o.value).find(Boolean)
            || (Array.isArray(window.SANYUAN_SAMPLE?.agents) ? window.SANYUAN_SAMPLE.agents.find((a) => a?.id && a.id !== snapLead)?.id : "")
            || "";
          if (diffTarget) {
            const diffBtn = node("button", "查看改动", "chat-link-btn");
            diffBtn.type = "button";
            diffBtn.addEventListener("click", () => openDiffForRole(diffTarget));
            acts.append(diffBtn);
          }
        }
        if (ev.actionKind === "blocker") {
          const revBtn = node("button", "查看审查详情", "chat-link-btn is-warn-pill");
          revBtn.type = "button";
          revBtn.addEventListener("click", () => setDrawer("review"));
          acts.append(revBtn);
        } else if (ev.actionKind === "confirm" && !taskClosed && taskHasPendingApproval(task, getEffectiveSnapshot(task).snapshot)) {
          const confirmBtn = node("button", "去确认", "chat-link-btn is-warn-pill");
          confirmBtn.type = "button";
          confirmBtn.addEventListener("click", () => openApprovalModal("high-il-pending", null, task));
          acts.append(confirmBtn);
        }
        if (acts.children?.length || acts.childNodes?.length) body.append(acts);
        li.append(body);
        appendChatItem(li, `lead-summary:${ev.actionKind || "summary"}`);
      } else if (ev.kind === "action-plan") {
        const bp = ev.blueprint || task.blueprint;
        if (!bp) continue;
        const li = node("li", "", "chat-msg is-lead");
        li.append(agentAvatar("lead", "is-md"));
        const body = node("div", "", "chat-msg-body");
        const head = node("div", "", "chat-msg-head");
        head.append(
          node("strong", humanRoleName(bp.leadRole || currentLeadRole)),
          node("span", `行动方案 · 修订 v${bp.revision || 1}${bp.pathsResolved === false ? " · 写域待核对" : ""}`, "chat-msg-meta"),
        );
        body.append(head);

        const card = node("div", "", "action-plan-card");
        const rhythm = node("div", "", "rhythm-strip");
        const gates = bp.gates || {};
        const stageDefs = [
          ["1. 开工确认", gates.gate1 !== false ? "current" : "done"],
          ["2. 界面验收", gates.gate2 ? (task.gateStates?.gate2?.status === "approved" ? "done" : "current") : "skipped"],
          ["3. 接口对齐", gates.gate3 ? (task.gateStates?.gate3?.status === "approved" ? "done" : "pending") : "skipped"],
          ["4. 独立终验", "pending"],
        ];
        for (const [label, st] of stageDefs) {
          rhythm.append(node("span", label, "rhythm-pill" + (st === "current" ? " is-current" : st === "done" ? " is-done" : st === "skipped" ? " is-skipped" : "")));
        }
        card.append(rhythm);

        const roster = node("div", "", "plan-roster-rows");
        for (const [roleId, roleDesc] of Object.entries(bp.plan || {})) {
          const rowBtn = document.createElement("button");
          rowBtn.type = "button";
          rowBtn.className = "plan-roster-row" + (activeDrawer === "blueprint" && blueprintFocusRole === roleId ? " is-active-drawer" : "");
          rowBtn.addEventListener("click", () => openBlueprintDrawer("plan", roleId));
          const miniQ = roleMiniQuotaInfo(roleId);
          const qWrap = node("span", "", "mini-quota");
          if (miniQ.pct !== null) {
            const bar = node("span", "", "mini-bar");
            const fill = node("span", "", "mini-bar-fill" + (miniQ.pct < 20 ? " is-low" : miniQ.pct < 40 ? " is-warn" : ""));
            fill.style.width = `${miniQ.pct}%`;
            bar.append(fill);
            qWrap.append(bar);
          }
          qWrap.append(node("span", miniQ.label));
          rowBtn.append(
            agentAvatar(roleId, "is-sm"),
            node("span", humanRoleName(roleId), "plan-who"),
            node("span", String(roleDesc || ""), "plan-role-desc"),
            qWrap,
          );
          roster.append(rowBtn);
        }
        card.append(roster);

        const isCurrentBp = !ev.superseded && bp.blueprintId === task.blueprint?.blueprintId;
        if (isCurrentBp) {
          const actions = node("div", "", "plan-actions");
          const isEditableBp = task.kind === "draft" && Boolean(task.pendingStrict) && !task.liveTaskId && !task.archived;
          const adjBtn = node("button", isEditableBp ? "调整分工与模型" : "查看方案详情", "button button-secondary");
          adjBtn.type = "button";
          adjBtn.addEventListener("click", () => openBlueprintDrawer("plan"));
          actions.append(adjBtn);
          const isSubmittingBp = task._routingEvent?.state === "submitting";
          if (!isSubmittingBp && (task.status === "approval" || task.pendingStrict)) {
            const goBtn = node("button", task.pendingStrict ? "确认分工" : "查看审批", "button workbench-primary");
            goBtn.type = "button";
            goBtn.addEventListener("click", () => openApprovalModal(task.pendingStrict ? "strict-dispatch" : "high-il-pending", task.draft || ev.draft, task));
            actions.append(goBtn);
          }
          card.append(actions);
        }
        body.append(card);
        li.append(body);
        appendChatItem(li, `action-plan:${bp.blueprintId || "bp"}`);
      } else if (ev.kind === "conclusion") {
        const li = node("li", "", "chat-msg is-worker");
        li.append(agentAvatar(ev.roleId, "is-md"));
        const body = node("div", "", "chat-msg-body");
        const head = node("div", "", "chat-msg-head");
        head.append(
          node("strong", ev.roleName || humanRoleName(ev.roleId)),
          node("span", [ev.badgeText || "已交回成果", ev.timeText].filter(Boolean).join(" · "), "chat-msg-meta"),
        );
        body.append(head);

        const bubble = node("div", "", "conclusion-bubble");
        if (ev.cardTitle) {
          bubble.append(node("p", ev.cardTitle, "conc-title"));
        }
        appendDeliverySummary(bubble, ev.summaryText || "已完成本阶段工作");

        if (Array.isArray(ev.files) && ev.files.length) {
          const filesRow = node("div", "", "conc-meta-row");
          const filesClickable = ev.canDiff !== false && canLoadTaskDiff(task);
          for (const f of ev.files.slice(0, 6)) {
            if (filesClickable) {
              const fBtn = node("button", "", "conc-file-btn");
              fBtn.type = "button";
              fBtn.title = f.path;
              fBtn.append(svgIcon("icon-git-compare"), node("span", f.label || f.path));
              fBtn.addEventListener("click", () => {
                diffPendingFilePath = f.path;
                openDiffForRole(ev.roleId, ev.cardId || "");
              });
              filesRow.append(fBtn);
            } else {
              const fChip = node("span", f.label || f.path, "conc-pill");
              fChip.title = f.path;
              filesRow.append(fChip);
            }
          }
          bubble.append(filesRow);
        }

        if (ev.diffStatsText || ev.checkText || ev.modelLabel) {
          const pillsRow = node("div", "", "conc-meta-row");
          if (ev.diffStatsText) {
            pillsRow.append(node("span", ev.diffStatsText, "conc-pill"));
          }
          if (ev.checkText) {
            pillsRow.append(node("span", ev.checkText, "conc-pill" + (ev.checkPassed === false ? " is-danger" : " is-ok")));
          }
          if (ev.modelLabel) {
            pillsRow.append(node("span", ev.modelLabel, "conc-pill" + (ev.downgraded ? " is-warn" : "")));
          }
          bubble.append(pillsRow);
        }

        if (Array.isArray(ev.citations) && ev.citations.length) {
          const citeRow = node("div", "", "conc-meta-row");
          for (const c of ev.citations) {
            citeRow.append(node("span", String(c), "conc-pill"));
          }
          bubble.append(citeRow);
        }

        if (ev.canDiff && (!Array.isArray(ev.files) || !ev.files.length) && canLoadTaskDiff(task)) {
          const acts = node("div", "", "chat-msg-actions");
          const diffBtn = node("button", "看改动 →", "chat-link-btn");
          diffBtn.type = "button";
          diffBtn.addEventListener("click", () => openDiffForRole(ev.roleId, ev.cardId || ""));
          acts.append(diffBtn);
          bubble.append(acts);
        }

        body.append(bubble);
        li.append(body);
        appendChatItem(li, `conclusion:${ev.cardId || ev.roleId || "conc"}`);
      }
    }
      lastRenderedChatItemKeys = nextChatKeys;
      if (stream) {
        if (!chatVisibleNow) {
          if (taskId) pendingScrollRestoreTaskId = taskId;
        } else if (switchingTask || pendingScrollRestoreTaskId === taskId) {
          if (taskId && taskScrollTops.has(taskId)) {
            stream.scrollTop = taskScrollTops.get(taskId) || 0;
          } else {
            stream.scrollTop = stream.scrollHeight;
          }
        } else if (wasNearBottom) {
          stream.scrollTop = stream.scrollHeight;
        } else if (prevScrollTop !== null) {
          stream.scrollTop = prevScrollTop;
        }
      }
    } finally {
      suppressScrollCapture = false;
    }
  }

  function updatePreview() {
    const task = findActiveTask();
    const draft = task?.draft || { title: "", scope: "", plan: {} };
    const work = activeDisplayRoles([draft.plan]).filter(([role]) => draft.plan?.[role])
      .map(([role, name]) => name + " · " + draft.plan[role]).join("\n");
    const activePending = pendingPolicy
      && pendingPolicy.policy !== confirmedPolicy
      && (!pendingPolicy.expiresAt || Date.now() < pendingPolicy.expiresAt)
      ? pendingPolicy
      : null;
    const policyText = activePending
      ? `${tierLabels[confirmedPolicy || "auto"]}（待系统确认切换为：${activePending.label}）`
      : (tierLabels[approvalTier || "auto"] || "常规自动 · 关键确认");
    preview.textContent = [
      "目标\n" + (draft.title || task?.title || "暂无"),
      "分工\n" + (work || "由主协调自动安排"),
      "确认方式\n" + policyText,
    ].join("\n\n");
  }

  function mapAgentColumn(agent, receipts) {
    const st = agent?.activity?.state || "";
    const hasReturned = receipts.some((r) => r?.kind === "returned");
    if (hasReturned || ["returned", "needs-verification", "blocked", "accepted"].includes(st)) return "review";
    if (["executing", "working"].includes(st)) return "executing";
    return "backlog";
  }

  function measureCardRects() {
    const rects = new Map();
    if (isMotionReduced()) return rects;
    for (const el of document.querySelectorAll(".kanban-col-body .kanban-card[data-card-id]")) {
      if (el.dataset.flying === "1") continue;
      const colKey = el.parentElement?.id || el.closest?.(".kanban-col-body")?.id || "";
      rects.set(el.dataset.cardId, { colKey, rect: el.getBoundingClientRect() });
    }
    return rects;
  }

  function animateCardFlight(prevRects, { sameTask = true } = {}) {
    if (isMotionReduced() || !sameTask || !prevRects?.size) return;
    for (const el of document.querySelectorAll(".kanban-col-body .kanban-card[data-card-id]")) {
      const old = prevRects.get(el.dataset.cardId);
      if (!old) continue;
      const curColKey = el.parentElement?.id || el.closest?.(".kanban-col-body")?.id || "";
      if (!old.colKey || !curColKey || old.colKey === curColKey) continue;
      el.dataset.flying = "1";
      el.classList.add("is-col-arriving");
      const clearArrival = () => {
        delete el.dataset.flying;
        el.classList.remove("is-col-arriving");
      };
      el.addEventListener("animationend", clearArrival, { once: true });
      window.setTimeout(clearArrival, 260);
    }
  }

  function renderColEmpty(container, iconId, hint) {
    const empty = node("div", "", "kanban-empty");
    const tile = node("span", "", "kanban-empty-tile");
    tile.append(svgIcon(iconId));
    empty.append(tile, node("p", hint));
    container.append(empty);
  }

  function buildKanbanCard({ cardId, title: cardTitle, roleId, statusKey, chips, meta, reasonCode, actionLabel, onAction, synthetic = false }) {
    const card = node("article", "", "kanban-card glass-sheen");
    card.dataset.cardId = cardId;
    card.dataset.role = roleId;
    card.dataset.state = statusKey;
    if (synthetic) card.dataset.synthetic = "true";

    const diagnosis = blockReasonText(reasonCode);
    const titleEl = node("h4", diagnosis || cardTitle, diagnosis ? "chat-text" : "kanban-card-title");
    if (synthetic || diagnosis) titleEl.setAttribute("data-i18n-system", "1");
    card.append(titleEl);

    if (chips?.length) {
      const chipRow = node("div", "", "kanban-card-chips");
      for (const [text, tone, iconId] of chips) {
        const chip = node("span", "", `kanban-chip is-${tone}`);
        if (iconId) chip.append(svgIcon(iconId));
        chip.append(document.createTextNode(text));
        chipRow.append(chip);
      }
      card.append(chipRow);
    }

    const foot = node("div", "", "kanban-card-foot");
    const author = node("div", "", "kanban-card-agent");
    const avatar = agentAvatar(roleId, "is-sm");
    avatar.classList.add("kanban-avatar");
    avatar.dataset.state = statusKey;
    const dot = node("i", "", "kanban-avatar-dot");
    dot.setAttribute("aria-hidden", "true");
    avatar.append(dot);
    const metaNode = node("span", meta || humanRoleName(roleId), "kanban-card-meta");
    if (meta && meta.length > 24) metaNode.title = meta;
    author.append(avatar, metaNode);
    foot.append(author);

    if (actionLabel && onAction) {
      const actBtn = node("button", actionLabel, "kanban-card-action");
      actBtn.type = "button";
      actBtn.addEventListener("click", (event) => {
        event.stopPropagation();
        onAction();
      });
      foot.append(actBtn);
    }
    card.append(foot);
    return card;
  }

  function getEffectiveSnapshot(activeTask) {
    const live = window.SANYUAN_SAMPLE || {};
    const ref = resolveTaskRef(activeTask);
    if (ref && live.task?.id === ref) {
      return { snapshot: live, isViewingLive: true };
    }
    if (ref && liveSnapshots.has(ref)) {
      return { snapshot: liveSnapshots.get(ref), isViewingLive: activeLiveTaskRefs.has(ref) };
    }
    if (ref && historicalSnapshots.has(ref)) {
      return { snapshot: historicalSnapshots.get(ref), isViewingLive: activeLiveTaskRefs.has(ref) };
    }
    if (isPrimaryLiveSnapshotTask(activeTask)) {
      return { snapshot: live, isViewingLive: true };
    }
    if (ref && activeLiveTaskRefs.has(ref)) {
      return { snapshot: { task: { id: ref, title: activeTask?.title || ref }, agents: [] }, isViewingLive: true };
    }
    return { snapshot: live, isViewingLive: false };
  }

  function classifyPoolGroup(status) {
    if (status === "passed" || status === "rescued_passed") return "green";
    if (status === "rework_failed" || status === "failed_exhausted"
        || status === "rescue_failed" || status === "blocked_non_retryable" || status === "failed") {
      return "red";
    }
    if (status === "executing" || status === "running" || status === "verifying"
        || status === "retrying" || status === "rescuing") {
      return "active";
    }
    return "queued";
  }

  function poolCardClaimed(card) {
    return (Array.isArray(card?.runs) && card.runs.length > 0) || classifyPoolGroup(card?.status) !== "queued";
  }

  function poolCardMatchesRole(card, roleId) {
    if (!roleId) return true;
    if (card?.assignedRole === roleId) return true;
    if (Array.isArray(card?.runs) && card.runs.some((r) => r?.role === roleId)) return true;
    return !card?.assignedRole && Array.isArray(card?.eligibleRoles) && card.eligibleRoles.includes(roleId);
  }

  function poolStatusLabel(status, attempt, maxAttempts) {
    if (status === "executing" && Number(attempt || 0) > 1) {
      return `自动返工 ${attempt}/${maxAttempts || 3}`;
    }
    return {
      queued: "待领取",
      executing: "执行中",
      rescuing: "Codex 兜底中",
      rework_failed: "单次未通过",
      passed: "绿灯通过",
      rescued_passed: "兜底通过",
      failed_exhausted: "返工耗尽 · 红灯",
      rescue_failed: "兜底未过 · 红灯",
      blocked_non_retryable: "受阻 · 红灯",
      failed: "红灯受阻",
    }[status] || String(status || "待开始");
  }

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

    if (pool.taskRef && pool.taskRef !== ganttBoundTaskRef) {
      ganttBoundTaskRef = pool.taskRef;
      ganttRoleFilter = "";
      ganttGroupFilter = "";
      ganttExpandedCardId = "";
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

    // Summary & Host Filter Strip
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
      const chip = node("button", "", "gantt-kpi-chip" + (spec.cls ? " " + spec.cls : "") + (ganttGroupFilter === spec.key ? " is-active" : ""));
      chip.type = "button";
      chip.dataset.ganttFocusKey = `kpi:${spec.key || "all"}`;
      chip.setAttribute("aria-pressed", String(ganttGroupFilter === spec.key));
      if (spec.dot) {
        const d = node("i", "", "gantt-kpi-dot " + spec.dot);
        d.setAttribute("aria-hidden", "true");
        chip.append(d);
      }
      chip.append(document.createTextNode(spec.label + " "), node("strong", String(spec.val)));
      chip.addEventListener("click", () => {
        ganttGroupFilter = ganttGroupFilter === spec.key ? "" : spec.key;
        renderGantt(effectiveSnapshot, activeTask, isViewingLive);
      });
      counters.append(chip);
    }
    if (ganttRoleFilter || ganttGroupFilter) {
      const resetBtn = node("button", "重置筛选", "gantt-kpi-chip is-active");
      resetBtn.type = "button";
      resetBtn.dataset.ganttFocusKey = "kpi:reset";
      resetBtn.addEventListener("click", () => {
        ganttRoleFilter = "";
        ganttGroupFilter = "";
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
        const pill = node("button", "", "gantt-host-pill" + (ganttRoleFilter === r.role ? " is-active" : ""));
        pill.type = "button";
        pill.dataset.ganttFocusKey = `role:${r.role}`;
        pill.setAttribute("aria-pressed", String(ganttRoleFilter === r.role));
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
          ganttRoleFilter = ganttRoleFilter === r.role ? "" : r.role;
          renderGantt(effectiveSnapshot, activeTask, isViewingLive);
        });
        hostsRow.append(pill);
      }
      summaryShell.append(hostsRow);
    }

    // Time window calculation (guarded against bad/epoch-0 timestamps and capped at <= 8 ticks)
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

    // Filter cards by host pill, focusedRole, originFilter, and group filter
    const filteredCards = pool.cards.filter((c) => {
      const roleForFilter = c.assignedRole || (Array.isArray(c.eligibleRoles) ? c.eligibleRoles[0] : "");
      if (focusedRole && !poolCardMatchesRole(c, focusedRole)) return false;
      if (ganttRoleFilter && !poolCardMatchesRole(c, ganttRoleFilter)) return false;
      if (originFilter !== "all" && roleForFilter) {
        const modeHint = pool.mode === "dynamic_pool" ? "cli" : c.executionMode;
        const [, , originType] = hostOrigin(roleForFilter, modeHint);
        if (originFilter !== originType) return false;
      }
      if (ganttGroupFilter === "claimed") return poolCardClaimed(c);
      if (ganttGroupFilter && classifyPoolGroup(c.status) !== ganttGroupFilter) return false;
      return true;
    });
    if (boardProgressSummary) {
      const gPassed = filteredCards.filter((c) => classifyPoolGroup(c.status) === "green").length;
      const gRunning = filteredCards.filter((c) => classifyPoolGroup(c.status) === "active").length;
      const gBlocked = filteredCards.filter((c) => classifyPoolGroup(c.status) === "red").length;
      boardProgressSummary.textContent = filteredCards.length > 0
        ? `已交回 ${gPassed}/${filteredCards.length}`
          + (gRunning > 0 ? ` · 进行中 ${gRunning}` : "")
          + (gBlocked > 0 ? ` · 受阻 ${gBlocked}` : "")
        : "当前筛选无卡片";
    }

    const viewport = node("div", "", "gantt-viewport");
    viewport.addEventListener("scroll", hideGanttTooltip, { passive: true });
    const canvas = node("div", "", "gantt-canvas");

    // Sticky Time Ruler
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

    // Option-3 Status Groups (Red pinned top -> Active -> Queued -> Green)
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
      const collapsed = ganttCollapsedGroups.has(grp.key);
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
        if (ganttCollapsedGroups.has(grp.key)) ganttCollapsedGroups.delete(grp.key);
        else ganttCollapsedGroups.add(grp.key);
        renderGantt(effectiveSnapshot, activeTask, isViewingLive);
      });
      section.append(headBtn);

      const body = node("div", "", "gantt-group-body");
      body.id = bodyId;
      for (const card of grpCards) {
        const expanded = ganttExpandedCardId === card.cardId;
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
          ganttExpandedCardId = ganttExpandedCardId === card.cardId ? "" : card.cardId;
          renderGantt(effectiveSnapshot, activeTask, isViewingLive);
        };
        row.addEventListener("click", toggleCard);
        row.addEventListener("keydown", (event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            toggleCard();
          }
        });

        // Left pinned cell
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

        // Right timeline track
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

        // Inline accordion detail drawer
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
      if (originFilter !== "all" || ganttRoleFilter || ganttGroupFilter) {
        const resetBtn = node("button", "重置筛选并显示全部", "button button-secondary");
        resetBtn.type = "button";
        resetBtn.addEventListener("click", () => {
          originFilter = "all";
          ganttRoleFilter = "";
          ganttGroupFilter = "";
          for (const b of originButtons) {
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

  function renderKanban() {
    const activeTask = findActiveTask();
    const { snapshot, isViewingLive } = getEffectiveSnapshot(activeTask);
    const stardust = isViewingLive && !isSnapshotStale() ? snapshot.stardust : null;
    const hasSnapshotView = isViewingLive || Boolean(resolveTaskRef(activeTask) && historicalSnapshots.has(resolveTaskRef(activeTask)));
    const taskAcceptance = hasSnapshotView ? classifyTaskAcceptance(snapshot) : { kind: "none", historicalAccepted: false };

    if (boardSubtools) boardSubtools.hidden = boardViewMode !== "kanban" && boardViewMode !== "gantt";
    if (todosColumns) todosColumns.hidden = boardViewMode !== "kanban";
    if (todosGantt) todosGantt.hidden = boardViewMode !== "gantt";
    if (todosResultView) todosResultView.hidden = boardViewMode !== "result";
    if (todosDiffView) todosDiffView.hidden = boardViewMode !== "diff";
    if (boardViewMode === "result") {
      renderBoardResultView(activeTask, snapshot, hasSnapshotView);
      return;
    }
    if (boardViewMode === "diff") {
      renderBoardDiffView(activeTask, snapshot, hasSnapshotView);
      return;
    }
    if (boardViewMode === "gantt") {
      if (boardProgressSummary) {
        if (boardProgressSummary.dataset) delete boardProgressSummary.dataset.kanbanRawSummary;
        if (!hasSnapshotView || !normalizeGanttPool(snapshot, activeTask)?.cards?.length) {
          boardProgressSummary.textContent = "暂无派工";
        }
      }
      renderGantt(hasSnapshotView ? snapshot : null, activeTask, isViewingLive);
      return;
    }

    const backlogSpecs = [];
    const executingSpecs = [];
    const reviewSpecs = [];
    const dispatchPool = hasSnapshotView ? snapshot.task?.dispatchPool : null;
    const isDynamicPoolView = Boolean(hasSnapshotView && dispatchPool?.mode === "dynamic_pool" && Array.isArray(dispatchPool.cards));

    if (isDynamicPoolView) {
      const snapLead = getSnapshotLeadRole(snapshot);
      const poolTaskScope = dispatchPool.taskRef || activeTask?.id || "live";
      for (const poolCard of dispatchPool.cards) {
        const displayRole = poolCard.assignedRole || (Array.isArray(poolCard.eligibleRoles) ? poolCard.eligibleRoles[0] : "") || "codex";
        if (focusedRole && !poolCardMatchesRole(poolCard, focusedRole)) continue;
        const [originLabel, originIcon, originType] = hostOrigin(displayRole, "cli");
        if (originFilter !== "all" && originFilter !== originType) continue;

        const grp = classifyPoolGroup(poolCard.status);
        const col = grp === "active" ? "executing" : (grp === "queued" ? "backlog" : "review");
        const statusKey = grp === "active"
          ? "executing"
          : grp === "queued"
            ? "pending"
            : grp === "red"
              ? "blocked"
              : (taskAcceptance.historicalAccepted ? "accepted" : "returned");
        const chipTone = grp === "active"
          ? (poolCard.status === "rescuing" || Number(poolCard.attempt || 0) > 1 ? "warn" : "info")
          : grp === "queued"
            ? "muted"
            : grp === "red"
              ? "danger"
              : "ok";
        const chips = [
          [originLabel, originType, originIcon],
          [poolStatusLabel(poolCard.status, poolCard.attempt, poolCard.maxAttempts), chipTone],
        ];
        const rawCardZh = typeof poolCard.reasonZh === "string" ? poolCard.reasonZh.trim() : "";
        const cardZh = rawCardZh && rawCardZh !== poolCard.reasonCode ? rawCardZh : "";
        const reasonSummary = poolCard.reasonCode === "headless_timed_out"
          ? blockReasonText(poolCard.reasonCode, poolCard)
          : cardZh || (poolCard.reasonCode ? blockReasonText(poolCard.reasonCode, poolCard) : "");
        if (grp === "red" && reasonSummary) {
          const chipMeta = blockedChipMeta(poolCard.reasonCode, reasonSummary, poolCard);
          chips.push([chipMeta.text, chipMeta.tone]);
        } else if (poolCard.status === "rescued_passed") {
          chips.push(["Codex 兜底", "info"]);
        }
        const metaText = poolCard.assignedRole
          ? humanRoleName(poolCard.assignedRole)
          : `待领 · ${(poolCard.eligibleRoles || []).map((r) => humanRoleName(r)).join(" / ")}`;
        const errorDetail = grp === "red" ? blockedErrorDetail(poolCard) : "";
        const cardMeta = [metaText, errorDetail].filter(Boolean).join(" · ");
        const canDiff = Boolean(
          isViewingLive && resolveTaskRef(activeTask) && poolCard.assignedRole
          && (poolCard.assignedRole !== snapLead || poolCard.status === "rescued_passed" || poolCard.rescueAttempted === true)
        );
        const spec = {
          cardId: `pool-${poolTaskScope}-${poolCard.cardId}`,
          title: `${poolCard.cardId} · ${poolCard.title || poolCard.cardId}`,
          roleId: displayRole,
          statusKey,
          chips,
          meta: cardMeta,
          reasonCode: null,
          actionLabel: canDiff ? "看改动" : null,
          onAction: canDiff ? () => openDiffForRole(poolCard.assignedRole, poolCard.cardId) : null,
          synthetic: false,
        };
        if (col === "executing") executingSpecs.push(spec);
        else if (col === "review") reviewSpecs.push(spec);
        else backlogSpecs.push(spec);
      }

      if (isViewingLive && !taskAcceptance.historicalAccepted && taskHasPendingApproval(activeTask, snapshot)) {
        reviewSpecs.unshift({
          cardId: "live-approval-gate",
          title: "本次推进需要你确认后继续放行",
          roleId: "codex",
          statusKey: "needs-verification",
          chips: [["等待你确认", "warn"]],
          meta: "主协调提醒",
          reasonCode: null,
          actionLabel: "查看详情",
          onAction: () => openApprovalModal("high-il-pending", null, activeTask),
          synthetic: true,
        });
      }
    } else if (hasSnapshotView) {
      const active = Array.isArray(snapshot.agents) ? snapshot.agents : [];
      for (const agent of active) {
        const roleId = agent.id;
        if (focusedRole && focusedRole !== roleId) continue;
        const fallbackPoolMode = snapshot?.task?.dispatchPool?.mode === "dynamic_pool" ? "cli" : null;
        const [originLabel, originIcon, originType] = hostOrigin(roleId, agent.executionMode || fallbackPoolMode);
        if (originFilter !== "all" && originFilter !== originType) continue;

        const roleName = humanRoleName(roleId, agent.name);
        const receipts = Array.isArray(agent.receipts) ? agent.receipts : [];
        const snapshotReason = branchBlockReason(snapshot, agent);
        const liveOverride = taskAcceptance.historicalAccepted || snapshotReason ? null : activeTask.cards?.[roleId];
        const cls = classifyLiveAgentState(agent, taskAcceptance, snapshot);
        const col = liveOverride?.col || cls.col;
        const st = liveOverride?.statusKey || cls.statusKey;
        const [stText, stTone] = liveOverride?.statusKey
          ? (activityLabels[st] || [liveOverride.statusText || st || "待开始", "pending"])
          : [cls.statusText, cls.chipTone];
        const runtime = stardust?.sessions?.[roleId];

        const chips = [
          [originLabel, originType, originIcon],
          [stText, stTone === "executing" ? "info" : stTone === "blocked" || stTone === "needs-verification" ? "warn" : stTone === "returned" || stTone === "accepted" ? "ok" : "muted"],
        ];
        if (runtime?.hooks === "passed") chips.push(["检查通过", "ok"]);
        else if (runtime?.hooks === "failed") chips.push(["检查未通过", "danger"]);

        const deliverable = humanDeliverable(roleId, agent, receipts[receipts.length - 1], taskAcceptance, snapshot);
        const snapLead = getSnapshotLeadRole(snapshot);
        const canDiff = roleId !== snapLead && Boolean(isViewingLive && resolveTaskRef(activeTask));
        const spec = {
          cardId: "live-" + roleId,
          title: deliverable,
          roleId,
          statusKey: st,
          chips,
          meta: roleName,
          reasonCode: snapshotReason,
          actionLabel: canDiff ? "看改动" : null,
          onAction: canDiff ? () => openDiffForRole(roleId) : null,
          synthetic: false,
        };
        if (col === "executing") executingSpecs.push(spec);
        else if (col === "review") reviewSpecs.push(spec);
        else backlogSpecs.push(spec);
      }

      if (isViewingLive && !taskAcceptance.historicalAccepted && taskHasPendingApproval(activeTask, snapshot)) {
        reviewSpecs.unshift({
          cardId: "live-approval-gate",
          title: "本次推进需要你确认后继续放行",
          roleId: "codex",
          statusKey: "needs-verification",
          chips: [["等待你确认", "warn"]],
          meta: "主协调提醒",
          reasonCode: null,
          actionLabel: "查看详情",
          onAction: () => openApprovalModal("high-il-pending", null, activeTask),
          synthetic: true,
        });
      }
    } else if (activeTask?.draft || activeTask?.cliPlan) {
      const planView = activeTask.draft || activeTask.cliPlan;
      const planEntries = Object.entries(planView.plan || {});
      for (const [roleId, taskText] of planEntries) {
        if (focusedRole && focusedRole !== roleId) continue;
        const planMode = (activeTask.blueprint || activeTask.cliPlan)?.executionModes?.[roleId];
        const [originLabel, originIcon, originType] = hostOrigin(roleId, planMode || (activeTask.archived ? null : undefined));
        if (originFilter !== "all" && originFilter !== originType) continue;
        const roleName = humanRoleName(roleId);
        const cardState = activeTask.cards?.[roleId];
        const col = cardState?.col || "backlog";
        const statusKey = cardState?.statusKey || (activeTask.status === "approval" ? "needs-verification" : "pending");
        const statusText = cardState?.statusText || (activeTask.status === "queued" ? (activeTask._routingEvent?.queueLabel || "排队中") : activeTask.status === "approval" ? "待批准" : "待开始");
        const chipTone = col === "executing" ? "info" : col === "review" ? (statusKey === "returned" ? "ok" : "warn") : "muted";

        const chips = [
          [originLabel, originType, originIcon],
          [statusText, chipTone],
        ];
        const draftLead = planView.leadRole || "codex";
        const canDiff = Boolean(cardState?.canDiff && shownTask && roleId !== draftLead);
        const spec = {
          cardId: activeTask.id + "-" + roleId,
          title: taskText,
          roleId,
          statusKey,
          chips,
          meta: roleName,
          reasonCode: cardState?.reasonCode,
          actionLabel: canDiff ? "看改动" : activeTask.draft && activeTask.status === "approval" ? "去确认" : null,
          onAction: canDiff ? () => openDiffForRole(roleId)
            : activeTask.draft && activeTask.status === "approval"
              ? () => openApprovalModal(activeTask.pendingStrict ? "strict-dispatch" : "high-il-pending", activeTask.draft, activeTask)
              : null,
          synthetic: false,
        };
        if (col === "executing") executingSpecs.push(spec);
        else if (col === "review") reviewSpecs.push(spec);
        else backlogSpecs.push(spec);
      }
    }

    const activeReview = activeTask?.reviewResult || null;
    const activeReviewBlocking = Boolean(
      activeReview?.blocksRelease
      && !activeReview?.stale
      && !isTerminalTaskStatus(activeTask)
      && !taskAcceptance.historicalAccepted
    );
    if (activeReviewBlocking) {
      const blockerAdvisory = activeReview.advisoryOnly === true
        || activeReview.reviewSource === "snapshot_state_rules"
        || activeReview.independentReview === false;
      reviewSpecs.unshift({
        cardId: "review-blocker-card",
        title: blockerAdvisory ? "快照状态规则提示阻断，建议核查" : "独立审查发现阻断项，已阻止静默放行",
        roleId: "codex",
        statusKey: "blocked",
        chips: [["阻断放行", "danger"]],
        meta: blockerAdvisory ? "规则建议（非独立审查）" : "独立审查",
        reasonCode: null,
        actionLabel: "看详情",
        onAction: () => setDrawer("review"),
        synthetic: true,
      });
    }

    const reviewTitleEl = colReviewTitle || colReview?.closest?.(".kanban-col")?.querySelector?.("h3");
    const reviewDotEl = colReviewDot || colReview?.closest?.(".kanban-col")?.querySelector?.(".col-dot");
    let reviewHeadingText = "待确认";
    let reviewDotClass = "col-dot is-review";
    let reviewEmptyHint = "暂无待确认事项";
    const stageLabel = hasSnapshotView ? (snapshot?.task?.stage?.label || "") : "";
    const taskIsCancelled = activeTask?.status === "cancelled" || activeTask?.confirmedTerminal === "cancelled" || stageLabel === "已取消";
    const taskIsFailed = activeTask?.status === "failed" || activeTask?.confirmedTerminal === "failed"
      || ["已失败", "工单已结束 · 未验收"].includes(stageLabel)
      || snapshot?.task?.status === "failed";
    const allAgentsAccepted = reviewSpecs.length > 0 && reviewSpecs.every((s) => s?.statusKey === "accepted");
    const poolAcceptedClean = isDynamicPoolView
      && (taskAcceptance.kind === "accepted_verified" || taskAcceptance.kind === "accepted_historical")
      && !activeReviewBlocking;
    const poolHasRedCards = isDynamicPoolView && (
      (typeof dispatchPool.counts?.red === "number" && dispatchPool.counts.red > 0)
      || dispatchPool.cards.some((c) => classifyPoolGroup(c.status) === "red")
    );
    if (taskIsCancelled) {
      reviewHeadingText = "已取消";
      reviewDotClass = "col-dot is-cancelled";
      reviewEmptyHint = "暂无已取消记录";
    } else if (taskIsFailed) {
      reviewHeadingText = "已结束 · 未验收";
      reviewDotClass = "col-dot is-failed";
      reviewEmptyHint = "暂无未验收记录";
    } else if (poolAcceptedClean) {
      reviewHeadingText = poolHasRedCards ? "已验收 · 部分通过" : "已验收";
      reviewDotClass = "col-dot is-done";
      reviewEmptyHint = "暂无已验收记录";
    } else if ((taskAcceptance.kind === "accepted_verified" || taskAcceptance.kind === "accepted_historical")
      && !activeReviewBlocking && (!reviewSpecs.length || allAgentsAccepted)) {
      reviewHeadingText = "已验收";
      reviewDotClass = "col-dot is-done";
      reviewEmptyHint = "暂无已验收记录";
    } else if (taskAcceptance.kind === "accepted_drift" || taskAcceptance.kind === "accepted_unchecked" || taskAcceptance.historicalAccepted) {
      reviewHeadingText = taskAcceptance.kind === "accepted_unchecked" ? "已验收 · 未核" : "已验收 · 待核";
      reviewDotClass = "col-dot is-review";
      reviewEmptyHint = "暂无待核记录";
    }

    const isRealSpec = (s) => !s?.synthetic
      && s?.cardId !== "live-approval-gate"
      && s?.cardId !== "review-blocker-card";
    const realReviewSpecs = reviewSpecs.filter(isRealSpec);
    const passedCount = realReviewSpecs.filter((s) => ["returned", "accepted"].includes(String(s?.statusKey || ""))).length;
    const blockedCount = realReviewSpecs.filter((s) => String(s?.statusKey || "") === "blocked").length;
    const realTotal = backlogSpecs.length + executingSpecs.length + realReviewSpecs.length;
    const progressSummaryText = realTotal > 0
      ? `已交回 ${passedCount}/${realTotal}`
        + (executingSpecs.length > 0 ? ` · 进行中 ${executingSpecs.length}` : "")
        + (blockedCount > 0 ? ` · 受阻 ${blockedCount}` : "")
      : "暂无派工";

    const kanbanTaskId = activeTask?.id || "";
    const serializeSpec = (s) => [
      s.cardId || "",
      s.statusKey || "",
      s.roleId || "",
      s.title || "",
      s.reasonCode || "",
      s.synthetic ? 1 : 0,
      s.meta || "",
      s.actionLabel || "",
      (s.chips || []).map((c) => c.join(":")).join(","),
    ];
    const nextKanbanSig = JSON.stringify({
      taskId: kanbanTaskId,
      taskRef: resolveTaskRef(activeTask) || "",
      focusedRole: focusedRole || "",
      originFilter: originFilter || "all",
      locale: currentUiLocale(),
      reviewHeadingText,
      reviewDotClass,
      reviewEmptyHint,
      progressSummaryText,
      backlog: backlogSpecs.map(serializeSpec),
      executing: executingSpecs.map(serializeSpec),
      review: reviewSpecs.map(serializeSpec),
    });
    const hasKanbanDom = Boolean(
      colBacklog?.childElementCount || colExecuting?.childElementCount || colReview?.childElementCount
    );
    if (kanbanTaskId === lastRenderedKanbanTaskId && nextKanbanSig === lastRenderedKanbanSig && hasKanbanDom) {
      if (boardProgressSummary && boardProgressSummary.dataset?.kanbanRawSummary !== progressSummaryText) {
        boardProgressSummary.textContent = progressSummaryText;
        if (boardProgressSummary.dataset) boardProgressSummary.dataset.kanbanRawSummary = progressSummaryText;
      }
      return;
    }

    const sameKanbanTask = kanbanTaskId === lastRenderedKanbanTaskId && hasKanbanDom;
    if (reviewTitleEl && reviewTitleEl.textContent !== reviewHeadingText) reviewTitleEl.textContent = reviewHeadingText;
    if (reviewDotEl && reviewDotEl.className !== reviewDotClass) reviewDotEl.className = reviewDotClass;

    const prevRects = measureCardRects();
    const backlogCards = backlogSpecs.map(buildKanbanCard);
    const executingCards = executingSpecs.map(buildKanbanCard);
    const reviewCards = reviewSpecs.map(buildKanbanCard);
    colBacklog.replaceChildren(...backlogCards);
    if (!backlogCards.length) renderColEmpty(colBacklog, "icon-inbox", "暂无待开始分工");
    colExecuting.replaceChildren(...executingCards);
    if (!executingCards.length) renderColEmpty(colExecuting, "icon-play", "暂无进行中任务");
    colReview.replaceChildren(...reviewCards);
    if (!reviewCards.length) renderColEmpty(colReview, "icon-badge-check", reviewEmptyHint);

    countBacklog.textContent = String(backlogCards.length);
    countExecuting.textContent = String(executingCards.length);
    countReview.textContent = String(reviewCards.length);
    if (boardProgressSummary) {
      boardProgressSummary.textContent = progressSummaryText;
      if (boardProgressSummary.dataset) boardProgressSummary.dataset.kanbanRawSummary = progressSummaryText;
    }
    lastRenderedKanbanTaskId = kanbanTaskId;
    lastRenderedKanbanSig = nextKanbanSig;
    animateCardFlight(prevRects, { sameTask: sameKanbanTask });
  }

  const cliStartLabels = {
    submitting: "正在提交起跑请求",
    pending: "待人工批准起跑",
    queued: "已批准 · 排队待起跑",
    rejected: "起跑已拒绝",
    stale: "起跑请求已失效",
    expired: "起跑请求已过期",
    cancelled: "起跑请求已终止",
    historical: "历史部署 · 只读",
    submission_unknown: "提交结果待确认",
    submission_failed: "起跑请求提交失败",
  };

  function cliDraftStatus(startState) {
    return startState === "queued" ? "queued" : (startState === "pending" ? "approval" : (startState === "cancelled" ? "cancelled" : "draft"));
  }

  const DESKTOP_NOTIFY_KEY = "teamup_desktop_notify_v1";
  let desktopNotifyEnabled = (() => {
    try { return window.localStorage.getItem(DESKTOP_NOTIFY_KEY) === "1"; } catch { return false; }
  })();
  const sentDesktopNotifyKeys = new Set();
  const desktopNotifyAuditLog = [];
  const lastNotifiedTaskStatus = new Map();
  let initialSnapshotSeeded = false;
  let reviewInFlightTaskRef = "";
  let reviewActionInFlight = false;

  function notifyTaskLifecycleTransition(taskRef, title, snapTask, note = "") {
    if (!taskRef || !snapTask || typeof snapTask !== "object") return;
    const status = String(snapTask.status || "").trim()
      || (snapTask.stage?.label === "已验收" ? "accepted"
        : snapTask.stage?.label === "已失败" ? "failed"
        : snapTask.collectReady === true ? "ready_to_accept" : "");
    if (!status) return;
    const prev = lastNotifiedTaskStatus.get(taskRef);
    lastNotifiedTaskStatus.set(taskRef, status);
    // Do not spam notifications when seeding statuses on initial page load
    if (!initialSnapshotSeeded || !prev || prev === status) return;
    if (status === "accepted") {
      maybeSendDesktopNotification(
        `task_accepted:${taskRef}`,
        `已完成合入 · ${title || taskRef}`,
        "任务已验收并合入代码。",
        taskRef,
      );
    } else if (status === "failed") {
      maybeSendDesktopNotification(
        `task_failed:${taskRef}`,
        `任务执行失败 · ${title || taskRef}`,
        note || "部分或全部子卡执行失败，请检查。",
        taskRef,
      );
    } else if (status === "ready_to_accept") {
      maybeSendDesktopNotification(
        `task_ready:${taskRef}:${snapTask.diffFingerprint || ""}`,
        `待验收 · ${title || taskRef}`,
        "任务已产出可合入代码，等待确认。",
        taskRef,
      );
    }
  }

  function syncNotifyToggleBtn() {
    if (!notifyToggleBtn) return;
    if (typeof window.Notification !== "function") {
      notifyToggleBtn.disabled = true;
      notifyToggleBtn.textContent = "浏览器不支持桌面通知";
      return;
    }
    const perm = window.Notification.permission;
    if (perm === "denied") {
      notifyToggleBtn.disabled = false;
      notifyToggleBtn.textContent = "桌面通知已被浏览器拦截";
    } else if (desktopNotifyEnabled && perm === "granted") {
      notifyToggleBtn.disabled = false;
      notifyToggleBtn.textContent = "桌面通知已开启";
    } else {
      notifyToggleBtn.disabled = false;
      notifyToggleBtn.textContent = "开启桌面通知";
    }
  }

  function maybeSendDesktopNotification(dedupeKey, title, body, taskRef = "") {
    const key = String(dedupeKey || "").trim();
    if (!key || sentDesktopNotifyKeys.has(key)) return false;
    sentDesktopNotifyKeys.add(key);
    if (sentDesktopNotifyKeys.size > 200) {
      const oldest = sentDesktopNotifyKeys.values().next().value;
      if (oldest !== undefined) sentDesktopNotifyKeys.delete(oldest);
    }
    const stamp = new Date().toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
    desktopNotifyAuditLog.unshift(`${stamp} · ${title}`);
    if (desktopNotifyAuditLog.length > 8) desktopNotifyAuditLog.length = 8;
    const active = findActiveTask();
    if (active) renderNoticeAudit(active);

    if (!desktopNotifyEnabled || typeof window.Notification !== "function" || window.Notification.permission !== "granted") {
      return false;
    }
    if (document.hidden !== true) return false;
    try {
      const n = new window.Notification(String(title || "Team Up"), {
        body: String(body || "").slice(0, 180),
        tag: key,
      });
      n.onclick = () => {
        try { window.focus(); } catch {}
        if (taskRef) {
          const target = findTaskByRef(taskRef);
          if (target) {
            const ownerPid = taskOwnerProjectId(target) || activeProjectId;
            if (ownerPid) selectTask(ownerPid, target.id);
          }
        }
        try { n.close(); } catch {}
      };
      return true;
    } catch {
      return false;
    }
  }

  notifyToggleBtn?.addEventListener("click", async () => {
    if (typeof window.Notification !== "function") {
      showToast("当前浏览器不支持桌面通知", "warn");
      syncNotifyToggleBtn();
      return;
    }
    if (desktopNotifyEnabled && window.Notification.permission === "granted") {
      desktopNotifyEnabled = false;
      try { window.localStorage.setItem(DESKTOP_NOTIFY_KEY, "0"); } catch {}
      syncNotifyToggleBtn();
      showToast("已关闭后台桌面通知", "ok");
      return;
    }
    let perm = window.Notification.permission;
    if (perm === "default" && typeof window.Notification.requestPermission === "function") {
      try { perm = await window.Notification.requestPermission(); } catch { perm = "denied"; }
    }
    if (perm === "granted") {
      desktopNotifyEnabled = true;
      try { window.localStorage.setItem(DESKTOP_NOTIFY_KEY, "1"); } catch {}
      syncNotifyToggleBtn();
      showToast("已开启后台桌面通知（切离页面时在完成/阻断/失败时提醒）", "ok");
    } else {
      desktopNotifyEnabled = false;
      try { window.localStorage.setItem(DESKTOP_NOTIFY_KEY, "0"); } catch {}
      syncNotifyToggleBtn();
      showToast("浏览器拒绝了通知权限，请在地址栏站点设置中放行", "warn");
    }
  });
  syncNotifyToggleBtn();

  function renderNoticeAudit(task) {
    const { snapshot } = getEffectiveSnapshot(task);
    const lines = new Set();
    for (const entry of desktopNotifyAuditLog.slice(0, 4)) lines.add(entry);
    const general = !isSnapshotStale() && notificationStates[snapshot?.stardust?.notification]?.[0];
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
        const role = roles.find(([id]) => id === roleId)?.[1]
          || (Object.hasOwn(optInRoles, roleId) ? optInRoles[roleId][0] : "执行端");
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
    noticeAudit?.replaceChildren(...(content.length ? content : [node("span", "暂无提醒")]));
  }

  let creatingPrTaskRef = "";

  function syncEvidenceTierPill(task, effSnap) {
    const titleRow = chatTaskTitle?.parentElement;
    if (!titleRow || typeof document.createElement !== "function") return;
    let pill = document.getElementById("chat-evidence-tier-pill");
    if (!pill) {
      pill = document.createElement("span");
      pill.id = "chat-evidence-tier-pill";
      pill.className = "evidence-tier-pill";
      pill.hidden = true;
      if (chatArchivedBadge && chatArchivedBadge.parentElement === titleRow) {
        titleRow.insertBefore(pill, chatArchivedBadge);
      } else {
        titleRow.append(pill);
      }
    }
    const ev = (task?.evidenceSummary && typeof task.evidenceSummary === "object")
      ? task.evidenceSummary
      : (effSnap?.task?.evidenceSummary && typeof effSnap.task.evidenceSummary === "object"
        ? effSnap.task.evidenceSummary
        : null);
    const level = ev?.level ? String(ev.level).trim().toUpperCase() : "";
    if (!level) {
      pill.hidden = true;
      pill.textContent = "";
      delete pill.dataset.level;
      pill.removeAttribute("title");
      return;
    }
    pill.dataset.level = level;
    pill.textContent = level;
    pill.title = String(ev.badge || `证据等级 ${level}`);
    pill.setAttribute("aria-label", `证据等级 ${level}`);
    pill.hidden = false;
  }

  function syncCreatePrButton(task, effSnap) {
    const actionsBar = chatDiffBtn?.parentElement || chatReacceptBtn?.parentElement;
    if (!actionsBar || typeof document.createElement !== "function") return;
    let prBtn = document.getElementById("chat-create-pr-btn");
    if (!prBtn) {
      prBtn = document.createElement("button");
      prBtn.id = "chat-create-pr-btn";
      prBtn.type = "button";
      prBtn.className = "button button-secondary";
      prBtn.dataset.action = "create-pr";
      prBtn.textContent = "创建 PR";
      prBtn.hidden = true;
      actionsBar.append(prBtn);
    }
    if (prBtn.dataset.bound !== "1") {
      prBtn.dataset.bound = "1";
      prBtn.addEventListener("click", async () => {
        if (creatingPrTaskRef) return;
        const curTask = findActiveTask();
        const taskRef = resolveTaskRef(curTask);
        if (!taskRef) return;
        creatingPrTaskRef = taskRef;
        prBtn.disabled = true;
        try {
          const res = await apiJson(
            `/api/tasks/${encodeURIComponent(taskRef)}/create-pr`,
            { method: "POST", body: { dryRun: false }, timeoutMs: 60000 },
          );
          if (res.ok && res.data?.ok !== false) {
            const prUrl = String(res.data?.url || res.data?.pr?.url || "").trim();
            const action = String(res.data?.action || res.data?.pr?.action || "").trim();
            const label = action === "updated" ? "PR 已更新" : "PR 创建成功";
            showToast(prUrl ? `${label}：${prUrl}` : label, "ok");
          } else {
            const errMsg = String(
              res.data?.error || res.data?.message || res.data?.code || "请检查 gh CLI 与分支状态",
            ).trim();
            showToast(`创建 PR 失败：${errMsg}`, "warn");
          }
        } catch (err) {
          showToast(`创建 PR 失败：${String(err?.message || err || "网络异常")}`, "warn");
        } finally {
          creatingPrTaskRef = "";
          prBtn.disabled = Boolean(creatingPrTaskRef);
        }
      });
    }
    const taskRef = resolveTaskRef(task);
    const taskStatus = String(task?.status || effSnap?.task?.status || "").trim().toLowerCase();
    const taskArtifactType = String(task?.artifactType || effSnap?.task?.artifactType || "code").trim().toLowerCase();
    const isCodeTask = taskArtifactType === "code";
    const prEligible = Boolean(
      task
      && !task.archived
      && taskRef
      && isCodeTask
      && (taskStatus === "accepted" || taskStatus === "ready_to_accept" || effSnap?.task?.collectReady === true),
    );
    prBtn.hidden = !prEligible;
    prBtn.disabled = Boolean(creatingPrTaskRef);
  }

  function renderActiveWorkspace() {
    const proj = findActiveProject();
    const task = findActiveTask();
    if (chatProjectTag) {
      chatProjectTag.textContent = (proj && !proj.folderDeleted) ? (proj.name || "") : "";
      chatProjectTag.title = chatProjectTag.textContent;
    }
    chatTaskTitle.textContent = displayTaskTitle(task);
    if (chatRenameBtn) chatRenameBtn.hidden = !task;
    if (chatReacceptBtn) {
      chatReacceptBtn.hidden = !reacceptableTaskRef(task);
      chatReacceptBtn.disabled = reacceptingTask;
    }
    if (chatCancelBtn) {
      chatCancelBtn.hidden = !cancellableTaskRef(task);
      chatCancelBtn.disabled = cancellingTask;
    }
    if (chatArchivedBadge) chatArchivedBadge.hidden = !task?.archived;
    syncReviewRunButtonState();
    if (draftModeHelp) draftModeHelp.hidden = !task?.hostModeError || Boolean(task.archived);
    const { snapshot: effSnap, isViewingLive: effIsViewingLive } = getEffectiveSnapshot(task);
    syncEvidenceTierPill(task, effSnap);
    syncCreatePrButton(task, effSnap);
    const effHasSnapshot = effIsViewingLive || Boolean(resolveTaskRef(task) && historicalSnapshots.has(resolveTaskRef(task)));
    const activePool = isActiveLiveSnapshotTask(task) ? effSnap?.task?.dispatchPool : null;
    const poolIsLiveRunning = Boolean(activePool?.mode === "dynamic_pool" && activePool.counts && !activePool.terminal && !isTerminalTaskStatus(task));
    const poolStatusLine = poolIsLiveRunning
      ? `动态任务池 · 已领 ${activePool.counts.claimed}/${activePool.counts.total} · 绿灯 ${activePool.counts.green} · 进行中 ${activePool.counts.running}`
        + (activePool.counts.red > 0 ? ` · 红灯 ${activePool.counts.red}` : "")
      : "";
    const originTag = task?.originDeployment ? task.originDeployment.replace(/^DEP-SIX-PROD-/, "") : "";
    status.textContent = task?.archived ? "已归档 · 取消归档后可继续对话"
      : originTag ? `历史版本（${originTag}）· 只读`
      : cliStartLabels[task?.cliStartState] || poolStatusLine || task?.statusNote || "";
    const snapLead = getSnapshotLeadRole(effSnap);
    const snapshotAgents = Array.isArray(effSnap?.agents)
      ? effSnap.agents.filter((a) => a?.id && a.id !== snapLead)
      : [];
    const isBoundBakeoff = effSnap?.task?.bakeoff?.enabled === true;
    const hasComparePlans = Boolean(task?.blueprint?.strategies?.length > 1) || (isActiveLiveSnapshotTask(task) && isBoundBakeoff);
    if (chatCompareBtn) {
      chatCompareBtn.hidden = Boolean(task?.archived) || !hasComparePlans;
    }
    if (chatBakeoffBtn) {
      chatBakeoffBtn.hidden = Boolean(task?.archived) || !(isActiveLiveSnapshotTask(task) && isBoundBakeoff && (snapshotAgents.length >= 2 || (diffRole?.options.length || 0) >= 2));
    }
    if (chatDiffBtn) chatDiffBtn.hidden = !(canLoadTaskDiff(task) && diffRole?.options.length);
    renderNoticeAudit(task);
    updateU1TopicAndStage(task, effSnap, effHasSnapshot);
    updateV5Pulse(task, effSnap, effHasSnapshot);
    renderTaskBriefPanel(task);
    renderTaskDecisionStrip(task);
    renderTaskChatHistory(task);
    renderKanban();
    updatePreview();
    syncNewCopyButton();
    draftControls();
    syncApprovalAlert();
    syncPolicyUI();
  }

  function syncApprovalAlert() {
    if (!approvalAlertBtn) return;
    const task = findActiveTask();
    const { snapshot } = getEffectiveSnapshot(task);
    const live = !isSnapshotStale();
    const pending = (live ? queueCounts?.pending : 0) || 0;
    const globalPendingCount = Array.isArray(globalPendingApprovals) && globalPendingApprovals.length > 0
      ? globalPendingApprovals.length
      : pending;
    const globalPendingSignal = globalPendingCount > 0 || (live && window.SANYUAN_SAMPLE?.stardust?.notification === "pending_approval");
    const taskOwnPending = taskHasPendingApproval(task, snapshot);
    const taskArtifactType = String(task?.artifactType || snapshot?.task?.artifactType || "code").trim().toLowerCase();
    const controlledOpFailedReadback = Boolean(
      task && !task.archived && task.kind === "live"
      && taskArtifactType === "controlled_op"
      && (!snapshot?.task?.id || resolveTaskRef(task) === snapshot.task.id)
      && (snapshot?.task?.status === "failed" || task.status === "failed")
    );
    const liveAccepted = task?.kind === "live" && snapshot?.task?.id === resolveTaskRef(task)
      && classifyTaskAcceptance(snapshot).historicalAccepted;
    const waitingLive = !task?.archived && (taskOwnPending || controlledOpFailedReadback || globalPendingSignal);
    const waitingDemoApproval = !task?.archived && task?.status === "approval" && Boolean(task.draft);
    approvalAlertBtn.hidden = !(waitingLive || waitingDemoApproval);
    if (approvalAlertLabel) {
      approvalAlertLabel.textContent = task?.pendingStrict
        ? "待确认开始"
        : taskOwnPending
          ? "待你确认"
          : controlledOpFailedReadback
            ? "登记回读核验"
            : (liveAccepted && globalPendingSignal
              ? "待确认新事项"
              : (globalPendingCount > 0 ? `待确认 (${globalPendingCount})` : "待你确认"));
    }
  }

  function closeApprovalModal({ userDismissed = false } = {}) {
    if (!approvalModal || approvalModal.hidden) return;
    if (userDismissed && modalMode === "high-il-pending" && modalAutoDismissKey) {
      markAutoModalDismissed(modalAutoDismissKey);
    }
    modalAutoDismissKey = "";
    approvalModal.classList.remove("is-open");
    modalGeneration += 1;
    modalStartRequestId = "";
    modalFinalTaskRef = "";
    modalArtifactType = "code";
    modalArtifactProjectId = "";
    modalReadbackOnly = false;
    modalOpenedAt = 0;
    if (approvalModalArtifactForm) {
      approvalModalArtifactForm.replaceChildren();
      approvalModalArtifactForm.hidden = true;
    }
    approvalModalFeedback.hidden = true;
    approvalModalFeedback.textContent = "";
    approvalModalFeedback.className = "approval-modal-feedback";
    const finish = () => { if (!approvalModal.classList.contains("is-open")) approvalModal.hidden = true; };
    if (reducedMotion.matches) finish();
    else window.setTimeout(finish, 180);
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
        if (historicalSnapshots.has(ref) || (taskObj && isTerminalTaskStatus(taskObj))) {
          historicalSnapshots.set(ref, freshSnap);
        }
        if (liveSnapshots.has(ref) || activeLiveTaskRefs.has(ref)) {
          liveSnapshots.set(ref, freshSnap);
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

  function openApprovalModal(mode, draftObj, targetTask) {
    hideGanttTooltip();
    setComposerModelPopoverOpen(false);
    if (!approvalModal) return;
    if (mode === "high-il-pending" && targetTask) {
      const tgtSnap = getEffectiveSnapshot(targetTask).snapshot;
      const tgtArtType = String(targetTask?.artifactType || tgtSnap?.task?.artifactType || "code").trim().toLowerCase() || "code";
      const isControlledOpReadback = tgtArtType === "controlled_op"
        && (tgtSnap?.task?.status === "failed" || targetTask?.status === "failed");
      if (!isControlledOpReadback && (isTaskAcceptedNow(targetTask, tgtSnap) || isTerminalTaskStatus(targetTask) || !taskHasPendingApproval(targetTask, tgtSnap))) {
        showToast("该任务当前无待确认事项", "info");
        return;
      }
    }
    modalMode = mode;
    modalGeneration += 1;
    modalStartRequestId = "";
    modalFinalTaskRef = "";
    modalArtifactType = "code";
    modalArtifactProjectId = "";
    modalReadbackOnly = false;
    modalOpenedAt = Date.now();
    if (approvalModalArtifactForm) {
      approvalModalArtifactForm.replaceChildren();
      approvalModalArtifactForm.hidden = true;
    }
    approvalModalConfirm.disabled = false;
    approvalModalConfirm.removeAttribute("title");
    approvalModalFeedback.hidden = true;
    approvalModalFeedback.textContent = "";
    approvalModalFeedback.className = "approval-modal-feedback";

    const effectiveTargetForSnap = targetTask || findActiveTask();
    const effSnapCtx = getEffectiveSnapshot(effectiveTargetForSnap);
    const snapshot = effSnapCtx.snapshot || window.SANYUAN_SAMPLE || {};
    modalAutoDismissKey = mode === "high-il-pending"
      ? computeAutoModalDismissKey(effectiveTargetForSnap, snapshot)
      : "";
    const directApproval = latestOpsCard?.capabilities?.approvalFocus?.wired !== true;
    const active = Array.isArray(snapshot.agents) ? snapshot.agents : [];
    const tierText = tierLabels[approvalTier || "auto"] || "常规自动 · 关键确认";
    approvalModalBadge.textContent = tierText;

    if (mode === "strict-dispatch" && draftObj) {
      strictPendingDraft = cloneDraftSnapshot(draftObj);
      strictPendingTask = targetTask || findActiveTask();
      const needsStrictGate = (approvalTier || "auto") === "strict";
      approvalModalTitle.textContent = "核对分工";
      approvalModalSummary.textContent = directApproval
        ? (needsStrictGate
          ? `核对「${draftObj.title}」的分工，提交后可直接在本机工作台批准起跑。`
          : `核对「${draftObj.title}」的分工，确认后将按当前蓝图立即开始执行。`)
        : `核对「${draftObj.title}」的分工。提交后由桌面确认窗批准起跑。`;
      renderModalPlanRows(draftObj.plan, targetTask?.blueprint?.executionModes);
      if (approvalModalBoundary) approvalModalBoundary.hidden = true;
      approvalModalDiff.hidden = true;
      approvalModalConfirm.textContent = directApproval
        ? (needsStrictGate ? "提交并等待批准" : "确认并开始执行")
        : "提交到确认窗";
    } else {
      strictPendingDraft = null;
      strictPendingTask = null;
      const effectiveTarget = effectiveTargetForSnap;
      const targetIsLiveSnapshot = effectiveTarget?.kind === "live"
        && (!snapshot.task?.id || resolveTaskRef(effectiveTarget) === snapshot.task.id);
      const taskAcceptance = targetIsLiveSnapshot ? classifyTaskAcceptance(snapshot) : null;
      if (taskAcceptance?.historicalAccepted) {
        approvalModalTitle.textContent = "人工窗有待确认的新事项";
        approvalModalSummary.textContent = "当前查看的任务已完成历史终验；仅检测到全局待审信号，无逐任务归属证据。请切换到桌面 Team up 确认窗核对新事项。";
        renderModalPlanRows({});
        if (approvalModalBoundary) approvalModalBoundary.hidden = false;
        approvalModalDiff.hidden = true;
        approvalModalConfirm.textContent = "去系统确认窗处理";
        if (directApproval) {
          approvalModalConfirm.disabled = true;
          approvalModalConfirm.title = "当前事项缺少任务标识，无法直接处理";
        }
      } else {
        approvalModalTitle.textContent = "需要你确认";
        const taskLabel = cleanText(effectiveTarget?.title || snapshot.task?.title, "当前协作任务");
        const startRequest = requests.get(effectiveTarget?.requestId);
        const isPendingDraft = (effectiveTarget?.kind !== "live" && startRequest?.state === "pending"
          && startRequest.task === effectiveTarget)
          || effectiveTarget?.cliStartState === "pending"
          || (targetIsLiveSnapshot && (snapshot.task?.status === "pending_approval" || snapshot.task?.startState === "pending"));
        if (isPendingDraft) {
          modalStartRequestId = effectiveTarget?.requestId
            || snapshot.task?.startRequestId
            || snapshot.task?.id
            || resolveTaskRef(effectiveTarget)
            || "";
        }
        const leadRole = getSnapshotLeadRole(snapshot);
        const workers = active.filter((a) => a.id !== leadRole);
        const allReturned = workers.length > 0 && workers.every((a) => (a.receipts || []).some((r) => r?.kind === "returned")
          || ["returned", "accepted"].includes(a.activity?.state));
        const readyToReview = !isPendingDraft && targetIsLiveSnapshot && (
          snapshot.task?.collectReady === true
          || snapshot.task?.status === "ready_to_accept"
          || (snapshot.task?.dispatchPool?.mode === "dynamic_pool"
            ? snapshot.task.historyVerification?.collectReady === true
            : allReturned)
        );
        const detectedArtifactType = String(effectiveTarget?.artifactType || snapshot.task?.artifactType || "code").trim().toLowerCase() || "code";
        const controlledOpFailedReadback = !isPendingDraft && !readyToReview && targetIsLiveSnapshot
          && detectedArtifactType === "controlled_op"
          && (snapshot.task?.status === "failed" || effectiveTarget?.status === "failed");
        if (readyToReview || controlledOpFailedReadback) {
          modalFinalTaskRef = snapshot.task?.id || resolveTaskRef(effectiveTarget) || "";
          modalArtifactType = detectedArtifactType;
          modalArtifactProjectId = authoritativeTaskProjectId(effectiveTarget, snapshot);
          modalReadbackOnly = controlledOpFailedReadback;
        }
        const isNonCodeAccept = (readyToReview && modalArtifactType !== "code") || controlledOpFailedReadback;
        const artifactLabels = { research: "资料调研", consult: "只读咨询", file: "文件交付", controlled_op: "受控操作" };
        if (controlledOpFailedReadback) {
          approvalModalTitle.textContent = "登记受控操作回读核验";
        } else if (isNonCodeAccept) {
          approvalModalTitle.textContent = `验收产物（${artifactLabels[modalArtifactType] || modalArtifactType}）`;
        }
        approvalModalSummary.textContent = isPendingDraft
          ? directApproval
            ? "该任务已提交，确认后将直接在本机工作台批准并开始执行："
            : "该草案已提交，请切换到桌面 Team up 确认窗批准后加入队列或开始执行："
          : controlledOpFailedReadback
            ? `「${taskLabel}」为受控操作任务且已失败。请逐卡核实外部状态后登记回读；仅「已确认未生效」并勾选已核验会解锁对应卡片的单次人工重试：`
            : readyToReview
              ? isNonCodeAccept
                ? `「${taskLabel}」已完成阶段交付，请按「${artifactLabels[modalArtifactType] || modalArtifactType}」标准核对证据并确认产物验收：`
                : directApproval
                  ? `「${taskLabel}」已完成阶段工作，请核对下方各成员产出后直接在本机工作台验收并合入代码：`
                  : `「${taskLabel}」已完成阶段工作，请核对下方各成员产出后再确认放行：`
              : `「${taskLabel}」当前有待确认事项，请核对任务状态后决定是否批准：`;
        const planSummary = effectiveTarget?.draft?.plan
          ? { ...effectiveTarget.draft.plan }
          : Object.fromEntries(active.map((a) => [a.id, humanDeliverable(a.id, a, a.receipts?.[a.receipts.length - 1], taskAcceptance, snapshot)]));
        const actualModes = targetIsLiveSnapshot ? Object.fromEntries(active.map((agent) => [agent.id, agent.executionMode])) : null;
        renderModalPlanRows(planSummary, actualModes || effectiveTarget?.blueprint?.executionModes);
        renderModalArtifactForm(isNonCodeAccept ? modalArtifactType : "code", effectiveTarget, snapshot, { readbackOnly: controlledOpFailedReadback });
        if (approvalModalBoundary) approvalModalBoundary.hidden = directApproval;
        approvalModalDiff.hidden = isNonCodeAccept || !diffRole?.options.length;
        approvalModalConfirm.textContent = directApproval && isPendingDraft
          ? "批准并开始执行"
          : directApproval && controlledOpFailedReadback
            ? "登记未生效回读"
            : directApproval && readyToReview
              ? (isNonCodeAccept ? "确认验收产物" : "验收并合入代码")
              : "去系统确认窗批准";
        if (directApproval && !modalStartRequestId && !modalFinalTaskRef) {
          approvalModalConfirm.disabled = true;
          approvalModalConfirm.title = "当前事项缺少可直接处理的任务标识";
        }
      }
    }

    approvalModal.hidden = false;
    approvalModal.classList.add("is-open");
    approvalModalConfirm.focus({ preventScroll: true });
  }

  approvalAlertBtn?.addEventListener("click", () => {
    const task = findActiveTask();
    if (task?.pendingStrict && task.draft) openApprovalModal("strict-dispatch", task.draft, task);
    else openApprovalModal("high-il-pending", null, task);
  });
  approvalModalClose?.addEventListener("click", () => closeApprovalModal({ userDismissed: true }));
  approvalModalLater?.addEventListener("click", () => closeApprovalModal({ userDismissed: true }));
  approvalModal?.addEventListener("click", (event) => {
    if (event.target === approvalModal) closeApprovalModal({ userDismissed: true });
  });
  approvalModalDiff?.addEventListener("click", () => {
    const firstNonCodex = [...(diffRole?.options || [])].map((o) => o.value).find(Boolean) || "dsh";
    closeApprovalModal();
    openDiffForRole(firstNonCodex);
  });
  approvalModalConfirm?.addEventListener("click", async () => {
    const directApproval = latestOpsCard?.capabilities?.approvalFocus?.wired !== true;
    trackUiEvent("ui", directApproval ? "approval_manage" : "approval_focus", {
      mode: modalMode === "strict-dispatch" ? "strict" : "high_il",
    });
    if (modalMode === "strict-dispatch" && strictPendingDraft) {
      const reviewedDraft = strictPendingDraft;
      const targetTask = strictPendingTask || findActiveTask();
      if (reviewedDraft.blueprintId && (!targetTask?.pendingStrict
          || targetTask.draft?.blueprintDigest !== reviewedDraft.blueprintDigest
          || targetTask.draft?.revision !== reviewedDraft.revision)) {
        closeApprovalModal();
        showToast("分工已变化，请重新核对", "warn");
        return;
      }
      strictPendingDraft = null;
      strictPendingTask = null;
      closeApprovalModal();
      await submitDraft(reviewedDraft, false, targetTask);
      return;
    }

    if (directApproval) {
      const action = modalStartRequestId ? "approve" : modalFinalTaskRef ? "accept" : "";
      const ref = modalStartRequestId || modalFinalTaskRef;
      if (!action || !ref) {
        showToast("请在桌面确认窗处理当前事项", "warn");
        return;
      }
      const manageGeneration = modalGeneration;
      approvalModalConfirm.disabled = true;
      let res;
      let isReadbackRegistration = false;
      let submittedReadbackState = "";
      if (action === "accept" && modalArtifactType && modalArtifactType !== "code") {
        if (modalArtifactType === "controlled_op") {
          const rbVerified = Boolean(document.getElementById("artifact-accept-readback-verified")?.checked);
          const rbState = String(
            document.getElementById("artifact-accept-readback-state")?.value
              || (modalReadbackOnly ? "confirmed_not_applied" : "confirmed"),
          ).trim();
          const rbSummary = String(document.getElementById("artifact-accept-readback-summary")?.value || "").trim();
          const cardSel = document.getElementById("artifact-accept-card-id");
          const selectedCardOpt = cardSel && cardSel.selectedIndex >= 0 ? cardSel.options[cardSel.selectedIndex] : null;
          const cardId = String(cardSel?.value || "").trim();
          const attemptNum = Number(selectedCardOpt?.dataset?.attempt || 0);
          const dispatchId = String(selectedCardOpt?.dataset?.dispatchId || "").trim();
          const expectedReadbackRev = Number(selectedCardOpt?.dataset?.readbackRev || 0);
          submittedReadbackState = rbState;
          if (!modalReadbackOnly && rbState === "confirmed") {
            const evidence = {
              readbackVerified: rbVerified,
              readbackState: "confirmed",
              outcome: "applied",
              readbackSummary: rbSummary,
              expectedReadbackRev,
              ...(cardId ? { cardId } : {}),
              ...(attemptNum > 0 ? { attempt: attemptNum } : {}),
              ...(dispatchId ? { dispatchId } : {}),
            };
            res = await apiJson(`/api/tasks/${encodeURIComponent(ref)}/artifact-accept`, {
              method: "POST",
              body: { projectId: modalArtifactProjectId, evidence },
            });
          } else {
            isReadbackRegistration = true;
            res = await apiJson(`/api/tasks/${encodeURIComponent(ref)}/readback`, {
              method: "POST",
              body: {
                projectId: modalArtifactProjectId,
                cardId,
                ...(attemptNum > 0 ? { attempt: attemptNum } : {}),
                ...(dispatchId ? { dispatchId } : {}),
                expectedReadbackRev,
                readbackVerified: rbVerified,
                readbackState: rbState,
                readbackSummary: rbSummary,
              },
            });
          }
        } else {
          const evidence = {};
          if (modalArtifactType === "research" || modalArtifactType === "consult") {
            evidence.conclusion = String(document.getElementById("artifact-accept-conclusion")?.value || "").trim();
            if (modalArtifactType === "research") {
              const rawCits = String(document.getElementById("artifact-accept-citations")?.value || "");
              evidence.citations = rawCits.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
            }
          } else if (modalArtifactType === "file") {
            const rawDelivs = String(document.getElementById("artifact-accept-deliverables")?.value || "");
            evidence.deliverables = rawDelivs.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
          }
          res = await apiJson(`/api/tasks/${encodeURIComponent(ref)}/artifact-accept`, {
            method: "POST",
            body: { projectId: modalArtifactProjectId, evidence },
          });
        }
      } else {
        res = await apiJson(`/api/tasks/${encodeURIComponent(ref)}/manage`, {
          method: "POST",
          body: { action },
        });
      }
      if (manageGeneration !== modalGeneration) return;
      approvalModalConfirm.disabled = false;
      if (res.ok) {
        if (action === "approve") {
          report(ref, { state: "committed", taskId: res.data?.taskRef || "", taskRef: res.data?.taskRef || "" });
          showToast("已批准，任务开始执行", "ok");
        } else if (isReadbackRegistration || res.data?.accepted === false) {
          const rbObj = res.data?.readback && typeof res.data.readback === "object" ? res.data.readback : null;
          const rbTask = findTaskByRef(ref);
          if (rbObj && rbObj.cardId) {
            const gk = `${rbObj.cardId}:${Number(rbObj.attempt || 0)}`;
            const singleMap = { [gk]: rbObj };
            if (rbTask) {
              rbTask._readbackGrants = mergeReadbackGrantsByRev([], rbTask._readbackGrants, singleMap);
              if (rbTask.artifactAcceptance && typeof rbTask.artifactAcceptance === "object") {
                rbTask.artifactAcceptance.readbackGrants = mergeReadbackGrantsByRev([], rbTask.artifactAcceptance.readbackGrants, singleMap);
              }
            }
            const hSnap = historicalSnapshots.get(ref);
            if (hSnap?.task) {
              hSnap.task.readbackGrants = mergeReadbackGrantsByRev([], hSnap.task.readbackGrants, singleMap);
            }
            const lSnap = liveSnapshots.get(ref);
            if (lSnap?.task) {
              lSnap.task.readbackGrants = mergeReadbackGrantsByRev([], lSnap.task.readbackGrants, singleMap);
            }
            if (window.SANYUAN_SAMPLE?.task?.id === ref) {
              window.SANYUAN_SAMPLE.task.readbackGrants = mergeReadbackGrantsByRev([], window.SANYUAN_SAMPLE.task.readbackGrants, singleMap);
            }
          }
          const partialNote = res.data?.verdict?.reasonZh;
          const grantUnlocked = Boolean(
            rbObj
            && rbObj.readbackVerified === true
            && rbObj.readbackState === "confirmed_not_applied"
            && rbObj.used !== true
          );
          showToast(
            partialNote
              || (grantUnlocked
                ? "已登记未生效回读（对应卡片的单次人工重试授权已就绪）"
                : submittedReadbackState === "confirmed_not_applied"
                  ? "已记录未生效回读（未勾选外部核验，未解锁重试授权）"
                  : submittedReadbackState === "confirmed"
                    ? "已登记当前卡片确认生效，仍有其他卡片待核验"
                    : "已登记回读状态（结果未知，未授权重试）"),
            "ok",
          );
        } else {
          clearDismissedAutoModalsForTask(ref);
          applyLiveTerminal(findTaskByRef(ref), "accepted");
          showToast(modalArtifactType !== "code" ? "已完成产物验收" : "已验收并合入代码", "ok");
        }
        closeApprovalModal();
        await loadProjects();
        if (isReadbackRegistration || res.data?.accepted === false) {
          const rbTask2 = findTaskByRef(ref);
          if (rbTask2) void loadTaskConclusions(rbTask2);
          void syncWorkbench();
        }
        if (action === "approve") await loadPendingDrafts();
        return;
      }
      if (res.data?.code === "readback_stale_version") {
        const rbTaskStale = findTaskByRef(ref);
        const freshSnapStale = await refreshTaskSnapshotAndGrants(ref, rbTaskStale);
        void syncWorkbench();
        if (manageGeneration === modalGeneration && modalArtifactType === "controlled_op" && rbTaskStale) {
          const effSnapAfter = freshSnapStale || getEffectiveSnapshot(rbTaskStale).snapshot || window.SANYUAN_SAMPLE || {};
          renderModalArtifactForm("controlled_op", rbTaskStale, effSnapAfter, { readbackOnly: modalReadbackOnly });
        }
      }
      if (res.data?.code === "review_blocker_requires_override") {
        const msg = res.data?.error || "只读对抗评审存在阻断项，请在右侧评审面板按意见转返工或人工复核放行。";
        closeApprovalModal();
        if (activeDrawer !== "review") setDrawer("review");
        if (reviewRunnerPanel) reviewRunnerPanel.open = true;
        showToast(msg, "warn");
        return;
      }
      const hint = res.data?.hint || res.data?.error || res.data?.message || (action === "approve" ? "批准未完成，请刷新任务状态后重试。" : "验收合入未完成，请核对任务状态后重试。");
      approvalModalFeedback.textContent = hint;
      approvalModalFeedback.className = "approval-modal-feedback is-warn";
      approvalModalFeedback.hidden = false;
      showToast(hint, "warn");
      return;
    }

    const focusGeneration = modalGeneration;
    approvalModalConfirm.disabled = true;
    const res = await apiJson("/api/approval/focus", {
      method: "POST",
      body: { title: "Team up · 人工确认" },
      timeoutMs: 5000,
    });
    if (focusGeneration !== modalGeneration) return;
    approvalModalConfirm.disabled = false;

    if (res.ok && res.data?.ok === true) {
      approvalModalFeedback.textContent = "已为你切到桌面的「Team up · 人工确认」确认窗，点击「批准」即可继续。";
      approvalModalFeedback.className = "approval-modal-feedback";
      approvalModalFeedback.hidden = false;
      return;
    }

    const hint = res.data?.hint || "请手动切换到桌面的「Team up · 人工确认」系统确认窗完成批准。";
    approvalModalFeedback.textContent = hint;
    approvalModalFeedback.className = "approval-modal-feedback is-warn";
    approvalModalFeedback.hidden = false;
    showToast(hint, "warn");
  });

  function renderPauseBanner() {
    if (!pauseBanner) return;
    if (!activePause || activePause.pauseActive !== true) {
      pauseBanner.replaceChildren();
      pauseBanner.hidden = true;
      return;
    }
    const head = node("div", "", "v4-pause-head");
    const roleLabel = activePause.pauseRoleName || "执行端";
    head.append(svgIcon("icon-alert-triangle"), node("strong", `已暂停派工 · ${roleLabel} 可能仍在写`));
    const reason = node("p", activePause.pauseReason || "缺少原生停写证据，试点保持写锁。", "v4-pause-reason");
    const next = node("p", activePause.pauseNextStep || "请到原窗口查看；看板只读，不自动接管或继续派工。", "v4-pause-next");
    pauseBanner.replaceChildren(head, reason, next);
    pauseBanner.hidden = false;
  }

  function renderConnectionBanner() {
    const meta = window.SANYUAN_WINDOW_META || {};
    const stale = isSnapshotStale();
    if (sseStatusPill) {
      if (eventsMode === "sse") {
        sseStatusPill.textContent = "实时流";
        sseStatusPill.className = "sse-status-pill is-live";
        sseStatusPill.hidden = false;
      } else if (eventsMode === "polling") {
        sseStatusPill.textContent = "轮询补齐";
        sseStatusPill.className = "sse-status-pill is-polling";
        sseStatusPill.hidden = false;
      } else if (stale) {
        sseStatusPill.textContent = "快照离线";
        sseStatusPill.className = "sse-status-pill is-offline";
        sseStatusPill.hidden = false;
      } else {
        sseStatusPill.hidden = true;
      }
    }
    if (!connBanner) return;
    if (stale) {
      const lastAt = meta.lastSuccessAt ? `（最后快照 ${meta.lastSuccessAt}）` : "";
      connBanner.replaceChildren(svgIcon("icon-alert-triangle"), node("span", `协调器连接暂时中断${lastAt}，已保留最近快照并继续尝试重连。`));
      connBanner.className = "v4-conn-banner is-warn";
      connBanner.hidden = false;
      return;
    }
    if (eventsMode === "polling") {
      connBanner.replaceChildren(svgIcon("icon-clock"), node("span", "实时推送暂不可用，已自动切换轮询补齐群聊进展。"));
      connBanner.className = "v4-conn-banner is-warn";
      connBanner.hidden = false;
      return;
    }
    connBanner.replaceChildren();
    connBanner.hidden = true;
  }

  function updateSessions(loaded = true) {
    const snapshot = window.SANYUAN_SAMPLE || {};
    const live = loaded && !isSnapshotStale();
    const rawPause = snapshot.task?.pause;
    if (live) {
      if (rawPause && rawPause.pauseActive === true) {
        activePause = rawPause;
        try { window.sessionStorage.setItem("teamup_v4_last_pause", JSON.stringify(rawPause)); } catch {}
      } else {
        activePause = null;
        try { window.sessionStorage.removeItem("teamup_v4_last_pause"); } catch {}
      }
    } else if (!activePause && rawPause && rawPause.pauseActive === true) {
      activePause = rawPause;
    }
    renderPauseBanner();
    renderConnectionBanner();

    const stardust = live ? snapshot.stardust : null;
    const notice = stateBadge(notificationStates, stardust?.notification);
    if (notification.textContent !== (notice?.textContent || "")) {
      notification.replaceChildren(...(notice ? [notice] : []));
    }
    notification.hidden = !notice;

    const snapPolicy = normalizePolicyKey(snapshot.approvalPolicy);
    if (live && snapPolicy) {
      confirmedPolicy = snapPolicy;
      if (pendingPolicy && pendingPolicy.policy === snapPolicy) {
        setPendingPolicy(null);
        approvalTier = snapPolicy;
        try { window.localStorage.setItem("teamup_v4_tier", approvalTier); } catch {}
        showToast("确认方式已生效：" + (tierLabels[snapPolicy] || snapPolicy), "ok");
      } else if (approvalTierTouched || !approvalTier) {
        approvalTier = snapPolicy;
        try { window.localStorage.setItem("teamup_v4_tier", approvalTier); } catch {}
      } else if (snapPolicy === "strict") {
        approvalTier = "strict";
        try { window.localStorage.setItem("teamup_v4_tier", approvalTier); } catch {}
      }
    } else if (!approvalTier) {
      approvalTier = snapPolicy || "turbo";
    }
    syncPolicyUI();

    if (pendingControlRole?.expiresAt && Date.now() >= pendingControlRole.expiresAt) {
      pendingControlRole = null;
    }
    const allowedLeadsNow = dynamicLeadRoles();
    const snapLeadRaw = String(snapshot?.pilot?.controlRole || snapshot?.controlRole || "").trim().toLowerCase();
    const snapLead = allowedLeadsNow.includes(snapLeadRaw) ? snapLeadRaw : "";
    let leadUiChanged = false;
    if (live && snapLead) {
      const prevConfirmedControlRole = confirmedControlRole;
      confirmedControlRole = snapLead;
      if (pendingControlRole && pendingControlRole.role === snapLead) {
        pendingControlRole = null;
        showToast("唯一主控已切换为：" + humanRoleName(snapLead), "ok");
      }
      if (currentLeadRole !== snapLead) {
        currentLeadRole = snapLead;
        leadUiChanged = true;
        try { window.localStorage.setItem("teamup_v4_lead_role", currentLeadRole); } catch {}
      }
      if (leadSelect && leadSelect.value !== snapLead) {
        leadSelect.value = snapLead;
        leadUiChanged = true;
      }
      if (opsLeadTargetSelect && prevConfirmedControlRole !== snapLead) {
        const altLead = allowedLeadsNow.find((r) => r !== snapLead) || allowedLeadsNow[0] || snapLead;
        opsLeadTargetSelect.value = altLead;
      }
    }

    const counts = live ? snapshot.taskQueue : null;
    queueCounts = live ? {
      pending: Number.isSafeInteger(counts?.pendingCount) && counts.pendingCount > 0 ? counts.pendingCount : 0,
      queued: Number.isSafeInteger(counts?.queuedCount) && counts.queuedCount > 0 ? counts.queuedCount : 0,
      observedAt: Date.now(),
    } : null;

    const pending = queueCounts?.pending || 0;
    const taskAcceptance = classifyTaskAcceptance(snapshot);
    primaryLiveTaskRef = typeof snapshot.task?.id === "string" ? snapshot.task.id : "";
    const activeTasksList = live && Array.isArray(snapshot.activeTasks) ? snapshot.activeTasks : [];
    const prevActiveRefs = new Set(activeLiveTaskRefs);
    activeLiveTaskRefs.clear();
    for (const entry of activeTasksList) {
      if (typeof entry?.taskRef === "string" && /^TASK-[A-F0-9]{8}$/.test(entry.taskRef)) {
        activeLiveTaskRefs.add(entry.taskRef);
      }
    }
    if (primaryLiveTaskRef && !taskAcceptance.isTerminal
        && !["已验收", "已取消", "已失败", "工单已结束 · 未验收"].includes(snapshot.task?.stage?.label || "")
        && !["accepted", "cancelled", "failed"].includes(snapshot.task?.status || "")) {
      activeLiveTaskRefs.add(primaryLiveTaskRef);
    }
    const departedRefs = live
      ? [...prevActiveRefs].filter((ref) => ref !== primaryLiveTaskRef && !activeLiveTaskRefs.has(ref))
      : [];
    if (primaryLiveTaskRef) {
      liveSnapshots.set(primaryLiveTaskRef, snapshot);
    }
    const seededDepartedRefs = new Set();
    for (const cachedRef of [...liveSnapshots.keys()]) {
      if (cachedRef !== primaryLiveTaskRef && !activeLiveTaskRefs.has(cachedRef)) {
        const prevLiveSnap = liveSnapshots.get(cachedRef);
        if (prevLiveSnap && !historicalSnapshots.has(cachedRef)) {
          cacheHistoricalSnapshot(cachedRef, prevLiveSnap);
          seededDepartedRefs.add(cachedRef);
        }
        liveSnapshots.delete(cachedRef);
      }
    }
    for (const departedRef of departedRefs) {
      const departedTask = findTaskByRef(departedRef);
      if (departedTask && (!isTerminalTaskStatus(departedTask) || !historicalSnapshots.has(departedRef) || seededDepartedRefs.has(departedRef))) {
        void loadHistoricalSnapshot(departedTask);
      }
    }
    globalRunningRoles = live && snapshot.runningRoles && typeof snapshot.runningRoles === "object"
      ? snapshot.runningRoles : {};
    globalPendingApprovals = live && Array.isArray(snapshot.pendingApprovals)
      ? snapshot.pendingApprovals : [];
    if (live && modalFinalTaskRef && modalFinalTaskRef === snapshot.task?.id && taskAcceptance.isTerminal) {
      closeApprovalModal();
    }
    // The desktop approval queue spans projects in this desktop session.
    if (live && window.SANYUAN_WINDOW_META?.online === true && counts?.pendingCount === 0
        && globalPendingApprovals.length === 0
        && stardust?.notification !== "pending_approval" && snapshot.notificationCard?.kind !== "pending_approval"
        && modalMode === "high-il-pending" && !approvalModal?.hidden
        && Date.parse(snapshot.snapshotAt || "") > modalOpenedAt) {
      lastAutoModalFingerprint = "";
      closeApprovalModal();
    }
    const primaryHasApproval = globalPendingApprovals.length > 0
      ? globalPendingApprovals.some((item) => item?.taskRef === primaryLiveTaskRef)
      : (
        pending > 0
        || stardust?.notification === "pending_approval"
        || snapshot.task?.collectReady === true
        || snapshot.task?.status === "ready_to_accept"
        || snapshot.task?.status === "pending_approval"
      );
    const waitingApproval = taskAcceptance.historicalAccepted ? false : primaryHasApproval;
    ensureLiveTaskSession(snapshot, waitingApproval, taskAcceptance, { isPrimary: true });
    for (const entry of activeTasksList) {
      if (entry?.taskRef && entry.taskRef !== primaryLiveTaskRef) {
        ensureActiveTaskStub(entry);
      }
    }
    initialSnapshotSeeded = true;
    const viewedForPoll = findActiveTask();
    const viewedRefForPoll = resolveTaskRef(viewedForPoll);
    if (live && viewedForPoll && viewedRefForPoll && viewedRefForPoll !== primaryLiveTaskRef
        && activeLiveTaskRefs.has(viewedRefForPoll)) {
      void loadHistoricalSnapshot(viewedForPoll);
    }

    const saved = Array.isArray(snapshot.bindingSessions) ? snapshot.bindingSessions : [];
    const active = Array.isArray(snapshot.agents) ? snapshot.agents : [];
    const quotaMap = liveQuotasOverride || stardust?.quota || {};
    let verifiedCount = 0;
    let addedSessionRow = false;
    const activeRolesNow = activeDisplayRoles([saved, active, quotaMap]);
    const activeRoleSet = new Set(activeRolesNow.map(([r]) => r));
    for (const [staleRole, staleEntry] of [...sessions.entries()]) {
      if (!activeRoleSet.has(staleRole)) {
        staleEntry.row?.remove?.();
        sessions.delete(staleRole);
        if (focusedRole === staleRole) focusedRole = "";
        addedSessionRow = true;
      }
    }
    for (const [role, roleName] of activeRolesNow) {
      const binding = saved.find((item) => item.id === role);
      const agent = active.find((item) => item.id === role);
      if (!sessions.has(role)) addedSessionRow = true;
      const { select, details } = ensureSessionRow(role, roleName);
      details.replaceChildren();
      select.dataset.state = agent?.activity?.state || binding?.state || "";
      if (binding?.state === "verified") verifiedCount += 1;
      const expiry = Date.parse(binding?.verifiedUntil || "");
      const bindingStatus = binding?.state === "verified" && expiry - Date.now() < 3600000 ? "expiring" : binding?.state;
      const label = node("span", bindingStatus === "expiring" ? "连接即将过期" :
        bindingStates[bindingStatus] || "未连接", "workbench-binding");
      label.dataset.state = bindingStatus || "";
      details.append(label);
      if (Number.isFinite(expiry)) {
        details.append(node("span", "有效至 " + new Date(expiry).toLocaleString("zh-CN", { hour12: false }), "workbench-session-meta"));
      }
      const runtime = stardust?.sessions?.[role];
      const sleepBadge = stateBadge(sleepStates, runtime?.sleep);
      if (sleepBadge) details.append(sleepBadge);
      const meters = quotaMeters(quotaMap?.[role]);
      if (meters) details.append(meters);
    }
    if (railSessionsBadge) {
      const badgeCount = verifiedCount || active.length;
      railSessionsBadge.textContent = badgeCount ? String(badgeCount) : "";
      railSessionsBadge.hidden = !badgeCount;
    }
    if (addedSessionRow) {
      applyFilter();
    }
    if (addedSessionRow || leadUiChanged) {
      updateComposerModelUi();
    }
    if (active.some((item) => item?.id === "zcode")) {
      syncOpsRebindZcodeOption(true);
    }

    const viewedTaskForDiff = findActiveTask();
    const viewedSnapCtx = getEffectiveSnapshot(viewedTaskForDiff);
    const diffSnap = viewedSnapCtx.snapshot || snapshot;
    updateDiff(diffSnap, Array.isArray(diffSnap.agents) ? diffSnap.agents : active);
    renderQuotaDashboard();
    renderSidebarTree();
    if (activeView === "task") renderActiveWorkspace();

    const viewedWaiting = taskHasPendingApproval(viewedTaskForDiff, diffSnap);
    const dismissKey = viewedWaiting ? computeAutoModalDismissKey(viewedTaskForDiff, diffSnap) : "";
    const fp = viewedWaiting
      ? (dismissKey || `${resolveTaskRef(viewedTaskForDiff) || snapshot.task?.id || ""}:${pending}:${stardust?.notification || ""}`)
      : "";
    if (
      live
      && viewedWaiting
      && fp
      && (!dismissKey || !dismissedAutoModalKeys.has(dismissKey))
      && lastAutoModalFingerprint !== fp
      && approvalModal?.hidden
    ) {
      lastAutoModalFingerprint = fp;
      openApprovalModal("high-il-pending", null, viewedTaskForDiff);
    }
  }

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

  function setDiffStatus(message = diffMessage) {
    diffMessage = message;
    const snapshot = getEffectiveSnapshot(findActiveTask()).snapshot || window.SANYUAN_SAMPLE;
    const role = diffRole.value;
    const agent = Array.isArray(snapshot?.agents) ? snapshot.agents.find((item) => item?.id === role) : null;
    const diagnosis = isActiveLiveSnapshotTask() && snapshot?.task?.id === shownTask
      ? blockReasonText(branchBlockReason(snapshot, agent))
      : "";
    diffStatus.textContent = [message, diagnosis].filter(Boolean).join(" · ");
  }

  function clearDiff(resetCard = true) {
    if (resetCard) activeDiffCardId = "";
    diffSequence += 1;
    diffFiles = [];
    diffTruncated = false;
    diffResults.replaceChildren();
    setDiffStatus("");
    diffLoad.disabled = !canLoadTaskDiff() || (!diffRole.value && !activeDiffCardId);
    split.disabled = true;
    unified.disabled = true;
  }

  function diffSide(lineNumber, content, tone) {
    const present = Number.isInteger(lineNumber) && lineNumber > 0;
    const cell = node("span", "", "diff-side " + (present ? tone : "diff-empty"));
    const codeEl = document.createElement("code");
    if (present && typeof content === "string") renderRedactedText(codeEl, content);
    cell.append(node("span", present ? String(lineNumber) : "", "diff-line-number"), codeEl);
    return cell;
  }

  function parseDiffLines(diff) {
    const rows = [];
    let oldNumber = 0;
    let newNumber = 0;
    for (const line of String(diff || "").split("\n")) {
      if (!line) continue;
      const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
      if (hunk) { oldNumber = Number(hunk[1]); newNumber = Number(hunk[2]); rows.push({ kind: "hunk", text: line }); continue; }
      if (line.startsWith("diff ") || line.startsWith("index ") || line.startsWith("--- ") || line.startsWith("+++ ")) continue;
      if (line.startsWith("\\")) { rows.push({ kind: "note", text: line }); continue; }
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

  function renderDiff() {
    const open = new Set([...diffResults.querySelectorAll("details[open]")].map((item) => item.dataset.path));
    const focused = document.activeElement?.tagName === "SUMMARY" && diffResults.contains(document.activeElement)
      ? document.activeElement.closest(".workbench-diff-file")?.dataset.path : null;
    const pendingTargetPath = diffPendingFilePath;
    diffResults.replaceChildren();
    for (const file of diffFiles) {
      const entry = node("details", "", "workbench-diff-file");
      const state = { added: "新增", modified: "修改", deleted: "删除" }[file.status];
      entry.dataset.path = file.path;
      const isPendingMatch = Boolean(pendingTargetPath && file.path === pendingTargetPath);
      entry.open = open.has(file.path) || diffFiles.length === 1 || isPendingMatch;
      if (isPendingMatch) {
        diffPendingFilePath = "";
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
            const sentProjectId = taskOwnerProjectId(activeTask) || activeProjectId;
            const cardId = activeDiffCardId;
            const role = diffRole.value;
            if (!taskRef || (!cardId && !role)) return;
            const seq = diffSequence;
            loadOneBtn.disabled = true;
            loadOneBtn.textContent = "加载中…";
            try {
              const q = new URLSearchParams({ task_ref: taskRef, mode: "readable", file: file.path });
              if (cardId) q.set("card", cardId);
              else q.set("role", role);
              const resp = await fetch("/api/diff?" + q, { cache: "no-store", signal: AbortSignal.timeout(8000) });
              if (seq !== diffSequence || !isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) return;
              const val = await resp.json();
              const matchTarget = cardId ? (val?.cardId === cardId) : (val?.role === role);
              if (!resp.ok || val?.ok !== true || val?.taskRef !== taskRef || !matchTarget
                  || !Array.isArray(val.files) || !val.files.length || val.files[0]?.path !== file.path) {
                loadOneBtn.textContent = "加载失败";
                loadOneBtn.disabled = false;
                return;
              }
              const updated = { ...val.files[0], _singleLoaded: true };
              diffFiles = diffFiles.map((item) => (item.path === file.path ? updated : item));
              diffPendingFilePath = file.path;
              renderDiff();
            } catch (_) {
              if (seq === diffSequence && isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) {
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
      } else if (diffMode === "split" && Array.isArray(file.rows) && file.rows.length) {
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
    split.disabled = !diffFiles.some((file) => file.rows?.length);
    unified.disabled = !diffFiles.length;
    split.setAttribute("aria-pressed", String(diffMode === "split" && !split.disabled));
    unified.setAttribute("aria-pressed", String(diffMode === "unified" || split.disabled));
  }

  split.addEventListener("click", () => { diffMode = "split"; renderDiff(); });
  unified.addEventListener("click", () => { diffMode = "unified"; renderDiff(); });

  function updateDiff(snapshot, active) {
    const task = snapshot.task?.id || "";
    const snapLead = getSnapshotLeadRole(snapshot);
    const attempts = new Map(active.map((item) => [item.id, item.assignment?.currentAttemptId || ""]));
    const participants = activeDisplayRoles([active]).filter(([role]) => role !== snapLead && attempts.has(role));
    const signature = participants.map(([role]) => role).join(",");
    const selected = diffRole.value;
    const reset = task !== shownTask || signature !== shownRoles || attempts.get(selected) !== shownAttempts.get(selected);
    shownAttempts = attempts;
    if (!reset) {
      setDiffStatus();
      return;
    }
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

  function openDiffForRole(roleId, cardId = "") {
    const safeRole = typeof roleId === "string" ? roleId : "";
    const safeCard = typeof cardId === "string" ? cardId.trim() : "";
    trackUiEvent("ui", "diff_open", { role: safeRole, ...(safeCard ? { card: safeCard } : {}) });
    if (!canLoadTaskDiff()) {
      activeDiffCardId = "";
      diffPendingFilePath = "";
      clearDiff();
      if (activeDrawer !== "review") setDrawer("review");
      setDiffStatus("当前为本地草案，暂无已保存改动。");
      return;
    }
    if (activeDrawer !== "review") setDrawer("review");
    const hasRoleOpt = [...diffRole.options].some((opt) => opt.value === safeRole);
    if (!hasRoleOpt && !safeCard) {
      diffPendingFilePath = "";
      diffRole.selectedIndex = -1;
      clearDiff(true);
      setDiffStatus("该成员暂无已保存改动。");
      return;
    }
    if (hasRoleOpt) diffRole.value = safeRole;
    else diffRole.selectedIndex = -1;
    activeDiffCardId = safeCard;
    clearDiff(false);
    if (!diffLoad.disabled) diffLoad.click();
  }

  diffRole.addEventListener("change", () => {
    clearDiff(true);
  });
  diffLoad.addEventListener("click", async () => {
    const activeTask = findActiveTask();
    if (!canLoadTaskDiff(activeTask)) {
      clearDiff(true);
      setDiffStatus("当前为本地草案，暂无已保存改动。");
      return;
    }
    const sentTaskId = activeTask.id;
    const sentProjectId = taskOwnerProjectId(activeTask) || activeProjectId;
    const taskRef = resolveTaskRef(activeTask);
    const role = diffRole.value;
    const cardId = activeDiffCardId;
    if (!taskRef || (!role && !cardId)) return;
    clearDiff(false);
    const sequence = diffSequence;
    diffLoad.disabled = true;
    setDiffStatus(cardId ? `正在读取卡片 ${cardId} 改动…` : "正在读取改动…");
    try {
      const readable = latestOpsCard?.capabilities?.readableDiff;
      const canReadSource = readable?.wired === true && readable.source !== "unwired_medium_il_readonly";
      const query = new URLSearchParams({ task_ref: taskRef });
      if (cardId) query.set("card", cardId);
      else query.set("role", role);
      if (canReadSource) query.set("mode", "readable");
      let response = await fetch("/api/diff?" + query, { cache: "no-store", signal: AbortSignal.timeout(8000) });
      if (sequence !== diffSequence || !isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) return;
      if (canReadSource && (response.status === 400 || response.status === 404)) {
        query.delete("mode");
        response = await fetch("/api/diff?" + query, { cache: "no-store", signal: AbortSignal.timeout(8000) });
        if (sequence !== diffSequence || !isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) return;
      }
      if (response.status === 404) { setDiffStatus("暂无已保存改动。"); return; }
      const value = await response.json();
      if (sequence !== diffSequence || !isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) return;
      if (response.status === 409 && value.code === "diff_card_selector_required") {
        const cardNames = Array.isArray(value.cards) ? value.cards.slice(0, 4).join("、") : "";
        setDiffStatus(cardNames
          ? `该成员交付了多张卡（${cardNames}），请直接点击对应卡片的「看改动」。`
          : "该成员交付了多张卡，请直接点击对应卡片的「看改动」。");
        return;
      }
      const matchTarget = cardId ? (value.cardId === cardId) : value.role === role;
      if (!response.ok || value.ok !== true || value.taskRef !== taskRef || !matchTarget || !Array.isArray(value.files)) {
        throw new Error("diff unavailable");
      }
      diffTruncated = Boolean(value.truncated);
      setDiffStatus(!value.files.length
        ? "暂无改动文件。"
        : diffTruncated
          ? "已加载安全预览（部分大文件或敏感结构已截断）"
          : "已加载改动预览");
      diffFiles = value.files.filter((file) => typeof file?.path === "string");
      renderDiff();
    } catch (_) {
      if (sequence === diffSequence && isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) {
        setDiffStatus("暂时无法读取改动。");
      }
    } finally {
      if (sequence === diffSequence && isCurrentlyViewing(sentProjectId, sentTaskId, taskRef)) {
        diffLoad.disabled = !canLoadTaskDiff() || (!diffRole.value && !activeDiffCardId);
      }
    }
  });

  function isTaskTerminalForReview(task) {
    if (!task) return true;
    if (task.archived || task.kind !== "live" || !resolveTaskRef(task)) return true;
    const snapStatus = String(getEffectiveSnapshot(task).snapshot?.task?.status || "").toLowerCase();
    if (snapStatus === "accepted" || snapStatus === "cancelled") return true;
    if (task.status === "done" || task.status === "cancelled") return true;
    return false;
  }

  function syncReviewRunButtonState() {
    if (!reviewRunBtn) return;
    const wired = latestOpsCard?.capabilities?.reviewCommittee?.wired !== false;
    const activeTask = findActiveTask();
    const blockedByState = !wired || Boolean(reviewInFlightTaskRef) || reviewActionInFlight || isTaskTerminalForReview(activeTask);
    reviewRunBtn.disabled = blockedByState;
    if (!wired) {
      reviewRunBtn.title = "当前版本未接入只读审查接口";
    } else if (activeTask && isTaskTerminalForReview(activeTask)) {
      reviewRunBtn.title = "已验收、已取消、归档或草案任务不支持发起新的审查";
    } else {
      reviewRunBtn.removeAttribute("title");
    }
  }

  function renderReviewResults() {
    syncReviewRunButtonState();
    if (!reviewResults || !reviewBlockerBanner) return;
    const activeTask = findActiveTask();
    const res = activeTask?.reviewResult || null;
    if (!res) {
      reviewBlockerBanner.replaceChildren();
      reviewBlockerBanner.hidden = true;
      reviewResults.replaceChildren();
      return;
    }

    const isAdvisory = res.advisoryOnly === true || res.reviewSource === "snapshot_state_rules" || res.independentReview === false;
    if (res.blocksRelease || res.verdict === "blocker") {
      const head = node("div", "", "review-blocker-head");
      head.append(svgIcon("icon-shield-alert"), node("span", isAdvisory ? "快照状态规则提示阻断，建议核查" : "发现阻断项，已阻止静默放行"));
      const msg = node("p", res.summary || "请先处理下方阻断问题，或到系统确认窗人工复核。");
      reviewBlockerBanner.replaceChildren(head, msg);
      reviewBlockerBanner.hidden = false;
    } else {
      reviewBlockerBanner.replaceChildren();
      reviewBlockerBanner.hidden = true;
    }

    const card = node("div", "", "review-summary-card");
    const head = node("div", "", "review-summary-head");
    const [rawVerdictText, verdictCls] = reviewVerdictLabels[res.verdict] || ["待核", "is-concern"];
    const verdictText = isAdvisory && res.verdict === "pass" ? "无状态告警（仅建议）" : rawVerdictText;
    const reviewHeading = isAdvisory
      ? "快照状态规则建议（非独立审查）"
      : (res.mode === "advisor" ? "单端顾问审查" : "多视角委员会审查");
    head.append(
      node("strong", reviewHeading),
      node("span", verdictText, "review-verdict-badge " + verdictCls),
    );
    card.append(head);
    if (res.summary) card.append(node("p", res.summary));

    const findings = Array.isArray(res.findings) ? res.findings : [];
    if (res.stale === true) {
      card.append(node("div", "提示：代码在本次审查后已有新提交，当前结论已过期，请重新发起审查。", "review-stale-note"));
    }
    if (findings.length) {
      const flist = node("div", "", "review-finding-list");
      for (const f of findings) {
        const sev = f.severity === "blocker" ? "blocker" : f.severity === "concern" ? "concern" : "info";
        const item = node("div", "", `review-finding-item is-${sev}`);
        const lensTxt = f.lensLabel || f.lens || "review";
        item.append(node("span", `${humanRoleName(f.role || "")} · ${lensTxt} · ${sev}`, "review-finding-meta"));
        if (f.file) {
          const locTxt = f.line ? `${f.file}:${f.line}` : f.file;
          item.append(node("span", locTxt, "review-finding-loc"));
        }
        item.append(node("span", f.summary || ""));
        if (f.suggestion) {
          item.append(node("span", `建议：${f.suggestion}`, "review-finding-suggestion"));
        }
        flist.append(item);
      }
      card.append(flist);
    }

    const reviewers = Array.isArray(res.reviewers) ? res.reviewers : [];
    if (reviewers.length) {
      const rlist = node("div", "", "review-reviewer-grid");
      for (const r of reviewers) {
        const row = node("div", "", "review-reviewer-row");
        const stText = isAdvisory
          ? (r.verdict === "pass" ? "规则建议无告警" : (reviewVerdictLabels[r.verdict]?.[0] || "存在建议项"))
          : (r.status === "completed" ? (reviewVerdictLabels[r.verdict]?.[0] || r.verdict)
            : r.status === "timed_out" ? "超时"
            : r.status === "error" ? "异常" : "无效输出");
        row.append(node("span", `${humanRoleName(r.role)}（${r.lensLabel || r.lens || "review"}）`), node("span", stText));
        rlist.append(row);
      }
      card.append(rlist);
    }

    const effSnap = activeTask ? getEffectiveSnapshot(activeTask).snapshot : null;
    const isOverriddenAccepted = Boolean(
      effSnap?.task?.mergeResult?.reviewBlockerOverridden === true
      && (isTerminalTaskStatus(activeTask) || effSnap?.task?.status === "accepted")
    );
    if (isOverriddenAccepted) {
      card.append(node("div", "已由人工复核放行合入（原评审记录仅作审计留痕）。", "review-stale-note"));
    }

    const displayedReviewId = String(res.reviewId || "");
    const displayedDiffFp = String(res.diffFingerprint || effSnap?.task?.diffFingerprint || "");
    const hasBoundIdentity = Boolean(displayedReviewId && displayedDiffFp);
    const taskBackendStatus = String(effSnap?.task?.status || "");
    const baseActionable = Boolean(
      activeTask
      && activeTask.kind === "live"
      && !activeTask.archived
      && res.stale !== true
      && !isAdvisory
      && hasBoundIdentity
      && !["accepted", "cancelled", "pending_approval"].includes(taskBackendStatus)
      && activeTask.status !== "done"
      && activeTask.status !== "cancelled"
    );
    const hasActionableFindings = findings.some((f) => f && (f.severity === "blocker" || f.severity === "concern"));
    const canRework = baseActionable && (hasActionableFindings || res.blocksRelease);
    const canOverrideAccept = baseActionable && res.blocksRelease === true
      && Boolean(reacceptableTaskRef(activeTask) || taskBackendStatus === "ready_to_accept");

    if (canRework || canOverrideAccept) {
      const actionsRow = node("div", "", "review-actions-row");
      const sentTask = activeTask;
      const sentTaskId = activeTask.id;
      const sentProjectId = taskOwnerProjectId(activeTask) || activeProjectId;
      const activeRef = resolveTaskRef(activeTask);
      let reworkBtn = null;
      let overrideBtn = null;
      const setActionsBusy = (busy) => {
        reviewActionInFlight = busy;
        if (reworkBtn) reworkBtn.disabled = busy;
        if (overrideBtn) overrideBtn.disabled = busy;
        syncReviewRunButtonState();
      };

      if (canRework) {
        reworkBtn = node("button", "按评审意见转返工", "button button-secondary");
        reworkBtn.type = "button";
        reworkBtn.disabled = reviewActionInFlight;
        reworkBtn.addEventListener("click", async () => {
          if (reviewActionInFlight) return;
          setActionsBusy(true);
          if (reviewStatus && isCurrentlyViewing(sentProjectId, sentTaskId, activeRef)) {
            reviewStatus.textContent = "正在按评审意见重新排队受影响卡片…";
          }
          try {
            const rw = await apiJson("/api/reviews/rework", {
              method: "POST",
              body: {
                task_ref: activeRef,
                expected_review_id: displayedReviewId,
                expected_diff_fingerprint: displayedDiffFp,
              },
              timeoutMs: 20000,
            });
            const stillViewing = isCurrentlyViewing(sentProjectId, sentTaskId, activeRef);
            if (rw.ok && rw.data?.ok) {
              sentTask.reviewResult = null;
              sentTask.status = "executing";
              const snapNow = getEffectiveSnapshot(sentTask).snapshot;
              if (snapNow?.task?.finalApproval) snapNow.task.finalApproval.canReapply = false;
              if (snapNow?.task) snapNow.task.status = "running";
              showToast(`已按评审意见转返工（${(rw.data.reworkedCards || []).join(", ")}）`, "ok");
              if (stillViewing && reviewStatus) reviewStatus.textContent = "已重新排队返工。";
              await syncWorkbench();
              if (stillViewing) {
                renderReviewResults();
                renderActiveWorkspace();
              }
            } else {
              const errMsg = rw.data?.error || rw.data?.message || "转返工失败，请检查任务状态";
              showToast(errMsg, "warn");
              if (stillViewing && reviewStatus) reviewStatus.textContent = errMsg;
            }
          } finally {
            setActionsBusy(false);
          }
        });
        actionsRow.append(reworkBtn);
      }
      if (canOverrideAccept) {
        overrideBtn = node("button", "人工复核放行合入", "button button-primary");
        overrideBtn.type = "button";
        overrideBtn.disabled = reviewActionInFlight;
        overrideBtn.addEventListener("click", async () => {
          if (reviewActionInFlight) return;
          setActionsBusy(true);
          if (reviewStatus && isCurrentlyViewing(sentProjectId, sentTaskId, activeRef)) {
            reviewStatus.textContent = "正在人工复核放行并合入代码…";
          }
          try {
            const acc = await apiJson(`/api/tasks/${encodeURIComponent(activeRef)}/manage`, {
              method: "POST",
              body: {
                action: "accept",
                overrideReviewBlocker: true,
                expectedReviewId: displayedReviewId,
                expectedDiffFingerprint: displayedDiffFp,
              },
              timeoutMs: 30000,
            });
            const stillViewing = isCurrentlyViewing(sentProjectId, sentTaskId, activeRef);
            if (acc.ok && acc.data?.ok) {
              applyLiveTerminal(sentTask, "accepted");
              const snapNow = getEffectiveSnapshot(sentTask).snapshot;
              const returnedMerge = acc.data.mergeResult && typeof acc.data.mergeResult === "object"
                ? acc.data.mergeResult
                : null;
              const overrideConfirmed = returnedMerge?.reviewBlockerOverridden === true;
              if (snapNow?.task) {
                snapNow.task.status = "accepted";
                if (returnedMerge) {
                  snapNow.task.mergeResult = returnedMerge;
                }
                if (snapNow.task.finalApproval) snapNow.task.finalApproval.canReapply = false;
              }
              showToast(overrideConfirmed ? "已人工复核放行并合入代码" : "任务已验收合入", "ok");
              if (stillViewing && reviewStatus) {
                reviewStatus.textContent = overrideConfirmed ? "已人工复核放行合入。" : "任务已验收合入。";
              }
              await loadProjects();
              if (stillViewing) {
                renderReviewResults();
                renderActiveWorkspace();
              }
            } else {
              const errMsg = acc.data?.error || acc.data?.message || "人工放行合入失败";
              showToast(errMsg, "warn");
              if (stillViewing && reviewStatus) reviewStatus.textContent = errMsg;
            }
          } finally {
            setActionsBusy(false);
          }
        });
        actionsRow.append(overrideBtn);
      }
      card.append(actionsRow);
    }

    reviewResults.replaceChildren(card);
  }

  reviewRunBtn?.addEventListener("click", async () => {
    if (latestOpsCard?.capabilities?.reviewCommittee?.wired === false) {
      if (reviewStatus) reviewStatus.textContent = "当前版本暂未接入独立审查引擎。";
      return;
    }
    if (reviewActionInFlight) return;
    const task = findActiveTask();
    const taskRef = resolveTaskRef(task);
    if (task?.archived) {
      if (reviewStatus) reviewStatus.textContent = "归档任务只能查看已有审查记录。";
      return;
    }
    if (!task || task.kind !== "live" || !taskRef) {
      if (reviewStatus) reviewStatus.textContent = "当前为本地草案，尚无已落账任务可供审查。";
      return;
    }
    if (isTaskTerminalForReview(task)) {
      if (reviewStatus) reviewStatus.textContent = "已验收或已取消的任务只能查看已有审查记录。";
      syncReviewRunButtonState();
      return;
    }
    const sentTask = task;
    const sentTaskId = task.id;
    const sentProjectId = taskOwnerProjectId(task) || activeProjectId;
    const sentTaskRef = taskRef;
    const mode = reviewModeSelect?.value || "committee";
    const reqSeq = ++reviewRequestSeq;
    reviewInFlightTaskRef = sentTaskRef;
    syncReviewRunButtonState();
    if (isCurrentlyViewing(sentProjectId, sentTaskId, sentTaskRef)) {
      const effStart = getEffectiveSnapshot(sentTask);
      updateU1TopicAndStage(sentTask, effStart.snapshot, Boolean(effStart.isViewingLive || historicalSnapshots.has(sentTaskRef)));
    }
    if (reviewStatus) {
      reviewStatus.textContent = mode === "advisor" ? "正在运行单端只读对抗审查…" : "正在并行运行多端只读对抗审查…";
    }
    const res = await apiJson("/api/reviews/run", {
      method: "POST",
      body: { task_ref: sentTaskRef, project_id: sentProjectId, mode },
      timeoutMs: Math.max(210000, (Number(reviewTimeoutSec || 180) + 30) * 1000),
    });
    if (reviewInFlightTaskRef === sentTaskRef) reviewInFlightTaskRef = "";
    if (reqSeq === reviewRequestSeq) {
      syncReviewRunButtonState();
    }
    const stillViewing = isCurrentlyViewing(sentProjectId, sentTaskId, sentTaskRef);
    if (stillViewing) {
      const effEnd = getEffectiveSnapshot(sentTask);
      updateU1TopicAndStage(sentTask, effEnd.snapshot, Boolean(effEnd.isViewingLive || historicalSnapshots.has(sentTaskRef)));
    }

    if (res.ok && res.data && (res.data.verdict || res.data.review?.verdict)) {
      const payload = res.data.review || res.data;
      if (payload.taskRef && payload.taskRef !== sentTaskRef) {
        if (stillViewing && reviewStatus) {
          reviewStatus.textContent = "返回审查结果与发出任务不一致，已忽略。";
        }
        return;
      }
      const isAdvisory = payload.advisoryOnly === true
        || res.data.advisoryOnly === true
        || payload.reviewSource === "snapshot_state_rules"
        || res.data.reviewSource === "snapshot_state_rules";
      sentTask.reviewResult = {
        ...payload,
        taskRef: payload.taskRef || sentTaskRef,
        advisoryOnly: isAdvisory,
        independentReview: !isAdvisory,
      };
      if (stillViewing) {
        if (reviewStatus) {
          reviewStatus.textContent = isAdvisory
            ? "已生成快照状态规则建议（非独立审查）"
            : (sentTask.reviewResult.blocksRelease ? "独立只读对抗审查发现阻断项" : "独立只读对抗审查已完成");
        }
        renderReviewResults();
        renderKanban();
      }
      return;
    }

    if (!stillViewing) return;
    const errCode = String(res.data?.code || "");
    const errText = res.data?.error || res.data?.message || "";
    if (errCode === "review_already_running") {
      if (reviewStatus) reviewStatus.textContent = "该任务已有只读审查正在运行，请稍候。";
      return;
    }
    if (errCode === "review_no_committed_changes") {
      if (reviewStatus) reviewStatus.textContent = "当前任务尚无已提交代码改动，待卡片完成后可审查。";
      return;
    }
    if (errCode === "review_no_verified_reviewer") {
      if (reviewStatus) reviewStatus.textContent = "当前无通过签名核验的只读评审端（需 Codex 或 Antigravity 就绪）。";
      return;
    }
    if (res.status === 409 || res.status === 503) {
      if (reviewStatus) reviewStatus.textContent = errText || "当前任务状态暂不可执行审查。";
      return;
    }
    if (res.unavailable) {
      if (reviewStatus) reviewStatus.textContent = "审查接口暂未启用或当前为离线预览模式。";
      return;
    }
    if (reviewStatus) reviewStatus.textContent = errText || "审查未能完成，请稍后重试。";
  });

  const cliTrustLabels = {
    pinned_sha256: "已固定 SHA-256",
    authenticode_publisher: "官方签名兼容",
    re_pinned_high_il: "已人工重新固定",
  };
  const cliHealthErrors = {
    binary_missing: "未找到 CLI 程序",
    pin_mismatch: "SHA-256 校验未通过",
    asar_pin_mismatch: "伴随文件 SHA-256 校验未通过",
    cli_untrusted_path: "安装路径校验未通过",
    cli_permission_denied: "无法读取 CLI 以完成校验",
    signature_invalid: "官方签名校验未通过",
    cli_incompatible_flags: "缺少 Team up 所需参数",
    sandbox_unhealthy: "宿主沙箱预检未通过（已自动摘除）",
  };

  function cliHealthLine(item) {
    const versionLabel = (value) => typeof value === "string"
      && /^v?[0-9]{1,5}(?:\.[0-9]{1,6}){1,3}(?:-(?:alpha|beta|rc)(?:\.[0-9]{1,4}){0,2})?$/.test(value)
      ? value : "";
    if (!item || typeof item !== "object") return "CLI · 待核验";
    const legacy = !Object.hasOwn(item, "status") && !Object.hasOwn(item, "trustMode");
    const trustedMode = legacy && item.pinVerified === true ? "pinned_sha256" : item.trustMode;
    const state = legacy && item.pinVerified === true ? "ready" : item.status;
    const approved = state === "ready" && !item.errorCode && Object.hasOwn(cliTrustLabels, trustedMode)
      && (trustedMode !== "pinned_sha256" || item.pinVerified === true);
    const review = state === "needs_review" && item.errorCode === "repin_required" && !trustedMode;
    const version = legacy && item.pinVerified !== true ? "" : versionLabel(item.version);
    const pinned = versionLabel(item.pinnedVersion) || (legacy && !version ? versionLabel(item.version) : "");
    const label = approved ? cliTrustLabels[trustedMode] : review ? "待确认信任"
      : Object.hasOwn(cliHealthErrors, item.errorCode) ? cliHealthErrors[item.errorCode] : "未通过核验";
    const versionInfo = review
      ? pinned && version && pinned !== version ? pinned + " → " + version
        : version || (pinned ? "已固定 " + pinned + " · 新版本未核实" : "")
      : version || (pinned ? "已固定 " + pinned : "");
    return ["CLI", versionInfo, label].filter(Boolean).join(" · ");
  }

  const cliRepinSending = new Set();

  async function requestCliRepin(role, button) {
    if (cliRepinSending.has(role)) return;
    cliRepinSending.add(role);
    button.disabled = true;
    try {
      const out = await apiJson("/api/ops/cli-repin", { method: "POST", body: { role } });
      const error = out.data?.code;
      const messages = {
        repin_runtime_unverified: "请先退出这个宿主的桌面端与 CLI，再申请确认。",
        repin_active_task: "该端还有在途任务，请在结案后申请。",
        repin_pending_task: "该端还有待审或排队任务，请先处理这些任务。",
        repin_write_locked: "该端的写入权限仍待核验，请先完成收权。",
        repin_unchanged: "伴随文件与已登记摘要一致。",
      };
      const message = out.ok && out.data?.requiresHighIl === true
        ? "已提交新版文件，请在 High IL 审批窗核对摘要。"
        : Object.hasOwn(messages, error) ? messages[error] : "暂未确认申请结果，请先查看审批队列。";
      if (opsStatusMsg) opsStatusMsg.textContent = message;
      showToast(message, out.ok ? "ok" : "warn");
    } finally {
      cliRepinSending.delete(role);
      button.disabled = false;
    }
  }

  function renderOpsCard(card) {
    if (!opsStatusCard) return;
    const providerSwitchWired = card?.capabilities?.providerSwitch?.wired !== false;
    const reviewCommitteeWired = card?.capabilities?.reviewCommittee?.wired !== false;
    syncReviewRunButtonState();
    const rebindRow = opsRebindRequestBtn?.closest(".ops-admin-row");
    if (rebindRow) rebindRow.hidden = !providerSwitchWired;
    if (!card || typeof card !== "object") {
      opsStatusCard.replaceChildren();
      if (typeof stopOpsUpgradePoll === "function") stopOpsUpgradePoll();
      return;
    }
    const overview = node("div", "", "ops-overview");
    const head = node("div", "", "ops-overview-head");
    const [ovLabel, ovCls] = opsOverallLabels[card.overallStatus] || [card.overallStatus || "未知", "is-action_required"];
    const opsHeadline = card.servicesVerified === false
      ? (card.servicesOk ? "快照通道在线（服务与锁待核验）" : "快照通道离线（服务待核验）")
      : (card.servicesOk ? "核心服务在线" : "服务异常");
    head.append(node("strong", opsHeadline), node("span", ovLabel, "ops-overall-badge " + ovCls));
    overview.append(head);
    if (card.deploymentId) overview.append(node("span", `部署标识：${card.deploymentId}`, "ops-meta-row"));
    if (card.recommendedAction && card.recommendedAction !== "none") {
      overview.append(node("span", `建议：${card.recommendedAction}`, "ops-host-action"));
    }

    const blocks = [overview];
    if (providerSwitchWired && Array.isArray(card.credentialHosts) && card.credentialHosts.length) {
      const credList = node("div", "", "ops-lock-list");
      credList.append(node("strong", "端侧接入与凭据"));
      for (const ch of card.credentialHosts) {
        if (!ch || typeof ch !== "object") continue;
        const cRow = node("div", "", "ops-cred-row");
        const cHead = node("div", "", "ops-cred-head");
        const titleWrap = node("span", "", "ops-cred-title");
        titleWrap.append(svgIcon("icon-key-round"), node("span", String(ch.label || ch.role || "Z-Code")));
        const chipText = ch.verified ? "已就绪" : (ch.errorCategory ? "需处理" : (ch.configured ? "待验证" : "未配置"));
        const chipTone = ch.verified ? "ok" : (ch.errorCategory ? "danger" : "warn");
        cHead.append(titleWrap, node("span", chipText, "kanban-chip is-" + chipTone));
        cRow.append(cHead);
        const detailLine = ch.verified
          ? `${ch.providerName || ch.providerId || "独立隔离配置"} · 模型 ${ch.modelId || "deepseek-v4.1-flash"}`
          : (ch.errorMessageZh || (ch.configured
            ? "已写入隔离配置，等待完成连通性验证"
            : (ch.desktopAvailable
              ? "检测到桌面已有配置，可一键单条导入到隔离目录"
              : "尚未接入，点击配置完成本地连通校验")));
        cRow.append(node("span", detailLine, "ops-host-reason"));
        const actRow = node("div", "", "ops-cred-actions");
        actRow.append(node("span", "密钥仅在本地原生窗口使用，不经工作台传输", "ops-host-action"));
        const btn = node("button", ch.verified ? "重新验证" : "配置连接", "button button-secondary");
        btn.type = "button";
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          const prevLabel = btn.textContent;
          btn.textContent = "正在打开…";
          const out = await apiJson("/api/ops/credential-dialog", {
            method: "POST",
            body: { role: String(ch.role || "zcode") },
          }).catch(() => ({ ok: false }));
          btn.disabled = false;
          btn.textContent = prevLabel;
          if (out.ok) {
            if (opsStatusMsg) opsStatusMsg.textContent = "已打开本地安全凭据配置窗，完成后请点「自检」刷新。";
          } else {
            if (opsStatusMsg) opsStatusMsg.textContent = "暂无法拉起本地配置窗，请确认桌面处于普通权限会话。";
          }
        });
        actRow.append(btn);
        cRow.append(actRow);
        credList.append(cRow);
      }
      blocks.push(credList);
    }
    if (card.probes && typeof card.probes === "object") {
      const probeList = node("div", "", "ops-lock-list");
      probeList.append(node("strong", "实测与待核验分项"));
      for (const [key, entry] of Object.entries(card.probes)) {
        if (!entry || typeof entry !== "object") continue;
        const item = node("div", "", "ops-lock-item");
        const stateText = entry.measured
          ? (entry.status === "verified" || entry.status === "clear" ? "已实测正常" : String(entry.status || "已实测"))
          : "待核验";
        item.append(
          node("strong", `${entry.label || key} · ${stateText}`),
          node("span", entry.note || "", "ops-host-reason"),
        );
        probeList.append(item);
      }
      blocks.push(probeList);
    }
    const hostList = node("div", "", "ops-host-list");
    const hostsMap = card.hosts && typeof card.hosts === "object" ? card.hosts : {};
    const cliHealth = card.cliHealth;
    const cliAgeMs = Date.now() - 1000 * cliHealth?.checkedAt;
    const cliRoles = cliHealth?.schema === "teamup.cli_health.v1" && cliHealth.deploymentId === card.deploymentId
      && typeof cliHealth.checkedAt === "number"
      && cliAgeMs >= 0 && cliAgeMs <= 180000 ? cliHealth.roles : null;
    syncOpsRebindZcodeOption(providerSwitchWired && Object.hasOwn(hostsMap, "zcode"));
    for (const [roleId, roleName] of activeDisplayRoles([hostsMap])) {
      const info = hostsMap[roleId];
      if (!info) continue;
      const [hLabel, hTone] = opsHostLabels[info.status] || [info.status || "未知", "muted"];
      const row = node("div", "", "ops-host-row");
      const hHead = node("div", "", "ops-host-head");
      hHead.append(node("strong", roleName), node("span", hLabel, "kanban-chip is-" + hTone));
      row.append(hHead);
      if (info.reason) row.append(node("span", info.reason, "ops-host-reason"));
      if ((roleId === "kimiwork" || roleId === "geminiweb") && info.mcp && typeof info.mcp === "object") {
        const activeWatchers = Number(info.mcp.activeWatchers ?? 0);
        const activeLeases = Number(info.mcp.activeLeases ?? 0);
        row.append(node(
          "span",
          info.mcp.mcpConnected
            ? `${roleId === "geminiweb" ? "远程 MCP 网关在线" : "MCP 看门狗在线"}（监听 ${activeWatchers} · 执行中 ${activeLeases}）`
            : (roleId === "geminiweb" ? "远程 MCP 网关待连接" : "MCP 看门狗待连接"),
          "ops-host-reason",
        ));
      }
      if (roleId !== "kimiwork" && roleId !== "geminiweb" && (info.status !== "missing" || cliRoles?.[roleId])) {
        row.append(node("span", cliHealthLine(cliRoles?.[roleId]), "ops-host-reason"));
      }
      const cli = cliRoles?.[roleId];
      if (providerSwitchWired && ["dsh", "zcode"].includes(roleId) && cli?.status === "needs_review" && cli.errorCode === "repin_required") {
        const confirm = node("button", "申请确认新版", "button button-secondary");
        confirm.type = "button";
        confirm.disabled = cliRepinSending.has(roleId);
        confirm.addEventListener("click", () => void requestCliRepin(roleId, confirm));
        row.append(confirm);
      }
      if (info.suggestedAction && info.suggestedAction !== "none") {
        row.append(node("span", info.suggestedAction, "ops-host-action"));
      }
      hostList.append(row);
    }
    blocks.push(hostList);
    const cliVersions = card.cliVersions && typeof card.cliVersions === "object" ? card.cliVersions : {};
    const outdatedClis = Object.entries(cliVersions)
      .filter(([, entry]) => entry && typeof entry === "object" && entry.status === "outdated");
    if (outdatedClis.length) {
      const versionList = node("div", "", "ops-lock-list cli-version-outdated");
      versionList.append(node("strong", "CLI 版本过旧"));
      for (const [roleId, entry] of outdatedClis) {
        const item = node("div", "", "ops-lock-item");
        item.append(
          node("strong", `${entry.role || roleId} · 当前 ${entry.detectedVersion || "未知"} · 最低 ${entry.minVersion || "未知"}`),
          node("span", `请升级：${entry.upgradeCommand || "安装最新兼容版本"}`, "ops-host-action host-mode-warning"),
        );
        versionList.append(item);
      }
      blocks.push(versionList);
    }
    if (card.diagnostics && typeof card.diagnostics === "object") {
      const diagnostics = card.diagnostics;
      const slowStats = diagnostics.slowOpStats && typeof diagnostics.slowOpStats === "object"
        ? diagnostics.slowOpStats : {};
      const slowCount = Object.values(slowStats).reduce((sum, entry) => sum + Number(entry?.count || 0), 0);
      const diagnosticsList = node("div", "", "ops-lock-list ops-diagnostics");
      diagnosticsList.append(node("strong", "只读诊断"));
      diagnosticsList.append(node(
        "span",
        `外部故障 ${Number(diagnostics.externalCount || 0)} · 内部故障 ${Number(diagnostics.internalCount || 0)} · 慢操作 ${slowCount}`,
        "ops-host-reason",
      ));
      const incidents = Array.isArray(diagnostics.incidents) ? diagnostics.incidents.slice(0, 3) : [];
      for (const incident of incidents) {
        if (!incident || typeof incident !== "object") continue;
        diagnosticsList.append(node(
          "span",
          `指纹 ${incident.fingerprint || "未知"} · ${incident.scope === "internal" ? "内部" : "外部"} · ${Number(incident.count || 0)} 次`,
          "ops-host-reason",
        ));
      }
      for (const [kind, entry] of Object.entries(slowStats).slice(0, 3)) {
        const p95Ms = Number.isFinite(entry?.p95Ms) ? entry.p95Ms.toFixed(1) : "0.0";
        const maxMs = Number.isFinite(entry?.maxMs) ? entry.maxMs.toFixed(1) : "0.0";
        diagnosticsList.append(node(
          "span",
          `${kind} · ${Number(entry?.count || 0)} 次 · p95 ${p95Ms} ms · 最大 ${maxMs} ms`,
          "ops-host-reason",
        ));
      }
      blocks.push(diagnosticsList);
    }
    if (card.capabilities && typeof card.capabilities === "object") {
      const capLabels = [
        ["cliAdapters", "CLI 插件注册表", (c) => {
          const builtin = Number(c.builtinCount || 0);
          const custom = Number(c.customCount || 0);
          const cfg = c.configPath ? ` · ${c.configPath}` : "";
          return `${c.wired ? `已接线（内置 ${builtin} · 自定义 ${custom}）` : "未接线"}${cfg}`;
        }],
        ["readableDiff", "可读 Diff", (c) => `${c.wired ? "已接线" : "未接线"} · ${c.source || "unknown"}`],
        ["approvalFocus", "High IL 审批窗聚焦", (c) => `${c.wired ? "受保护登记" : "仅手动切换"} · ${c.source || "unknown"}`],
        ["policyChange", "改档通道", (c) => c.wiredToCoordinator ? "协调器入队 · 桌面确认" : "当前未接入协调器"],
        ["reviewCommittee", "对抗评审会", (c) => {
          const rolesTxt = Array.isArray(c.verifiedRoles) && c.verifiedRoles.length ? c.verifiedRoles.join(" / ") : "待核验";
          return `${c.wired ? (c.ready ? `已就绪（${rolesTxt}）` : "已接线 · 待核验只读端") : "未接线"} · 只读`;
        }],
        ["declarativeVerifyHooks", "声明式验证钩子", (c) => `${c.wiredToProduction ? "已接线（仅无头 CLI 轨道 · 原生沿用旧钩子）" : "未接入生产"} · ${c.isolatedFromCoordinator ? "与协调器隔离" : ""}`],
        ["usageTelemetry", "本地断点埋点", (c) => `${c.wired ? "已采集" : "未启用"} · ${c.storage || "local_sqlite"}`],
        ["quotaTelemetry", "配额来源", (c) => `${c.wired ? "已采集" : "未接入"} · ${c.source || "unavailable"}`],
        ["notifySinks", "桌面通知", (c) => `${c.wired ? "浏览器后台提醒已接线" : "未接入"}`],
        ["leadDiscuss", "主控方案讨论", (c) => `${c.wired ? "已接线" : "未接线"} · ${c.localCliEnabled ? (c.pinnedCliReady ? "固定 pin 本机 CLI + 规则回退" : "待固定 pin（规则回退）") : (c.source || "rules_fallback")}`],
        ["workerSessionReuse", "Worker 会话复用", (c) => c.withinLeaseRework ? `单租约内自动返工复用（<= ${c.maxReworkTurns || 3} 轮 · >=${Math.round((c.contextResetThreshold || 0.7) * 100)}% 重置）· 跨尝试仅 a1` : "未启用"],
        ["bakeoffSynthesis", "只读比稿汇总", (c) => `${c.wired ? "已接线" : "未接线"} · ${c.localCliEnabled ? "本机主控+规则回退" : "规则汇总"}`],
        ["nativeVerifyHooks", "原生验证隔离", (c) => c.wired ? `${c.isolatedIdentity || "TeamUpVerifier"} · 独立低权` : "未配置"],
      ];
      const capList = node("div", "", "ops-lock-list");
      capList.append(node("strong", "运行态接线与真实来源"));
      for (const [key, title, fmt] of capLabels) {
        const entry = card.capabilities[key];
        if (!entry || typeof entry !== "object") continue;
        const item = node("div", "", "ops-lock-item");
        item.append(node("strong", title), node("span", fmt(entry), "ops-host-reason"));
        if (key === "cliAdapters" && entry.wired) {
          const cfgWarnings = Array.isArray(entry.configWarnings)
            ? entry.configWarnings.filter((w) => typeof w === "string" && w.trim())
            : (Array.isArray(hostsCatalog?.configWarnings)
              ? hostsCatalog.configWarnings.filter((w) => typeof w === "string" && w.trim())
              : []);
          if (cfgWarnings.length) {
            item.append(node("span", `配置告警：${cfgWarnings.join("；")}`, "host-mode-warning"));
          }
          const reloadBtn = node("button", "重载 CLI 注册表", "button button-secondary");
          reloadBtn.type = "button";
          reloadBtn.disabled = reloadingHostsCatalog;
          reloadBtn.addEventListener("click", async () => {
            reloadBtn.disabled = true;
            reloadBtn.textContent = "重载中…";
            let reloaded = null;
            try {
              reloaded = await loadHostsCatalog({ reload: true });
              await Promise.all([loadHostModes(), loadModelsCatalog(), loadOpsStatus()]);
              if (isQuotaPanelVisible()) renderQuotaDashboard();
              if (activeView === "task") renderActiveWorkspace();
            } finally {
              reloadBtn.disabled = false;
              reloadBtn.textContent = "重载 CLI 注册表";
            }
            if (reloaded) {
              const cnt = Array.isArray(reloaded.roles) ? reloaded.roles.length : (reloaded.hosts?.length || 0);
              const warns = Array.isArray(reloaded.configWarnings)
                ? reloaded.configWarnings.filter((w) => typeof w === "string" && w.trim())
                : [];
              if (warns.length) {
                showToast(`CLI 注册表已重载（${cnt} 个活跃端），存在 ${warns.length} 条配置告警：${warns[0]}`, "warn");
              } else {
                showToast(`CLI 注册表已重载（${cnt} 个活跃端）`, "ok");
              }
            } else {
              showToast("CLI 注册表重载失败", "warn");
            }
          });
          item.append(reloadBtn);
        }
        capList.append(item);
      }
      blocks.push(capList);
    }
    if (card.rewireSummary || card.upgradeStatus) {
      const p3List = node("div", "", "ops-lock-list");
      p3List.append(node("strong", "配置同步与升级状态"));
      if (card.rewireSummary) {
        const rs = card.rewireSummary;
        const rItem = node("div", "", "ops-lock-item");
        rItem.append(node("strong", "宿主配置同步"), node("span", `已同步 ${rs.synced ?? 0}/${rs.total ?? 6} · 漂移 ${rs.drifted ?? 0} · 缺失 ${rs.missing ?? 0}`, "ops-host-reason"));
        p3List.append(rItem);
      }
      if (card.upgradeStatus) {
        const us = card.upgradeStatus;
        const usText = formatUpgradeStatus(us);
        const uItem = node("div", "", "ops-lock-item");
        const uHead = node("div", "", "ops-host-head");
        uHead.append(node("strong", "版本升级状态"));
        if (card?.capabilities?.gracefulReload?.wired === true && us.state !== "reloading") {
          const isDrainCancel = us.state === "draining";
          const actionBtn = node("button", isDrainCancel ? "取消排空" : "优雅换版重启", "button button-secondary");
          actionBtn.type = "button";
          actionBtn.addEventListener("click", async () => {
            actionBtn.disabled = true;
            const out = await apiJson("/api/ops/drain", {
              method: "POST",
              body: isDrainCancel
                ? { action: "cancel" }
                : { action: "start", reload: true, reason: "workbench_ops" },
            });
            if (out.ok && out.data?.ok !== false) {
              const nextStatus = out.data && typeof out.data === "object" ? out.data : null;
              if (nextStatus) {
                const mergedUs = { ...(latestUpgradeStatus || {}), ...nextStatus };
                latestUpgradeStatus = mergedUs;
                if (latestOpsCard && typeof latestOpsCard === "object") {
                  latestOpsCard = {
                    ...latestOpsCard,
                    upgradeStatus: { ...(latestOpsCard.upgradeStatus || {}), ...mergedUs },
                  };
                  renderOpsCard(latestOpsCard);
                }
              }
              showToast(isDrainCancel ? "已取消排空，恢复认领新任务" : "已发起优雅换版重启", "ok");
              await loadOpsStatus();
            } else {
              actionBtn.disabled = false;
              showToast(out.data?.error || out.data?.code || "操作失败", "warn");
              if (out.status === 409) await loadOpsStatus();
            }
          });
          uHead.append(actionBtn);
        }
        uItem.append(uHead, node("span", usText, "ops-host-reason"));
        p3List.append(uItem);
      }
      blocks.push(p3List);
    }
    if (Array.isArray(card.lockHolders) && card.lockHolders.length) {
      const lockList = node("div", "", "ops-lock-list");
      lockList.append(node("strong", `占用锁进程（${card.lockHolders.length}）`));
      for (const lk of card.lockHolders) {
        const item = node("div", "", "ops-lock-item");
        item.append(
          node("strong", `${lk.component || "process"} · PID ${lk.pid ?? "?"}`),
          node("span", lk.commandLineRedacted || lk.name || "", "ops-host-reason"),
        );
        lockList.append(item);
      }
      blocks.push(lockList);
    }

    opsStatusCard.replaceChildren(...blocks);
    if (sidebarOpsPill) {
      sidebarOpsPill.textContent = ovLabel;
      sidebarOpsPill.className = "sidebar-ops-pill " + (card.overallStatus === "healthy" ? "is-healthy"
        : (card.overallStatus === "action_required" || card.overallStatus === "unverified") ? "is-warn" : "is-danger");
      sidebarOpsPill.hidden = false;
    }
    if (typeof scheduleOpsUpgradePoll === "function") scheduleOpsUpgradePoll();
  }

  const OPS_UPGRADE_POLL_INTERVAL_MS = 1500;
  const OPS_UPGRADE_POLL_WINDOW_MS = 120000;
  let opsUpgradePollTimer = null;
  let opsUpgradePollStartedAt = 0;
  let opsUpgradePollGeneration = 1;
  let opsUpgradePollInFlightGen = 0;

  function formatUpgradeStatus(us) {
    if (!us || typeof us !== "object") return "";
    if (us.state === "idle") {
      return `运行正常（v${us.version || ""}）${us.lastGood?.snapshotReady ? " · 回滚快照就绪" : ""}`;
    }
    if (us.state === "draining") {
      return `排空中（等待 ${us.active?.total ?? 0} 项在跑任务落盘）`;
    }
    if (us.state === "reloading") {
      return "正在原地换版重启…";
    }
    if (us.state === "rolled_back") {
      const rbReason = String(us.reason || "").trim();
      const rbVersion = us.lastRollback?.version || us.rolledBackToVersion || us.lastGood?.version || "";
      return `已自动回滚至稳定版 ${rbVersion}${rbReason ? `（${rbReason}）` : ""}`;
    }
    if (us.state === "failed") {
      return `换版失败：${us.reason || "请检查日志"}`;
    }
    return `${us.state || "idle"}${us.targetTag ? " · " + us.targetTag : ""}`;
  }

  function applyUpgradeStatusData(data) {
    if (!data || typeof data !== "object") return null;
    const merged = { ...(latestUpgradeStatus || {}), ...data };
    latestUpgradeStatus = merged;
    if (!latestOpsCard || typeof latestOpsCard !== "object") return null;
    latestOpsCard = {
      ...latestOpsCard,
      upgradeStatus: { ...(latestOpsCard.upgradeStatus || {}), ...merged },
    };
    renderOpsCard(latestOpsCard);
    return latestOpsCard;
  }

  function opsUpgradeInFlight(us) {
    return Boolean(us && (us.state === "draining" || us.state === "reloading"));
  }

  function opsUpgradeReloadInProgress(us) {
    return Boolean(us && (us.state === "reloading"
      || (us.state === "draining" && us.drain?.reload === true)));
  }

  function opsUpgradeCardVisible() {
    if (!opsStatusCard) return false;
    if (typeof opsDrawer !== "undefined" && opsDrawer && opsDrawer.hidden) return false;
    if (typeof activeDrawer !== "undefined" && activeDrawer && activeDrawer !== "ops") return false;
    return true;
  }

  function stopOpsUpgradePoll() {
    if (opsUpgradePollTimer !== null) {
      if (typeof window !== "undefined" && typeof window.clearTimeout === "function") {
        window.clearTimeout(opsUpgradePollTimer);
      }
      opsUpgradePollTimer = null;
    }
    opsUpgradePollStartedAt = 0;
    opsUpgradePollGeneration += 1;
  }

  function scheduleOpsUpgradePoll() {
    const us = latestOpsCard?.upgradeStatus || latestUpgradeStatus;
    if (!opsUpgradeInFlight(us) || !opsUpgradeCardVisible()) {
      stopOpsUpgradePoll();
      return;
    }
    if (typeof window === "undefined" || typeof window.setTimeout !== "function") return;
    const now = Date.now();
    if (!opsUpgradePollStartedAt) opsUpgradePollStartedAt = now;
    if (now - opsUpgradePollStartedAt >= OPS_UPGRADE_POLL_WINDOW_MS) {
      stopOpsUpgradePoll();
      return;
    }
    if (opsUpgradePollTimer !== null || opsUpgradePollInFlightGen === opsUpgradePollGeneration) return;
    const generation = opsUpgradePollGeneration;
    opsUpgradePollTimer = window.setTimeout(() => {
      opsUpgradePollTimer = null;
      void pollOpsUpgradeStatus(generation);
    }, OPS_UPGRADE_POLL_INTERVAL_MS);
  }

  function ensureOpsUpgradeReloadingView() {
    const base = latestOpsCard?.upgradeStatus || latestUpgradeStatus;
    if (!base || typeof base !== "object") return;
    if (base.state === "reloading") return;
    const reloading = { ...base, state: "reloading" };
    latestUpgradeStatus = { ...(latestUpgradeStatus || {}), ...reloading };
    if (latestOpsCard && typeof latestOpsCard === "object") {
      latestOpsCard = {
        ...latestOpsCard,
        upgradeStatus: { ...(latestOpsCard.upgradeStatus || {}), ...reloading },
      };
      renderOpsCard(latestOpsCard);
    }
  }

  async function pollOpsUpgradeStatus(generation) {
    if (generation !== opsUpgradePollGeneration) return;
    if (!opsUpgradeCardVisible()) {
      stopOpsUpgradePoll();
      return;
    }
    const current = latestOpsCard?.upgradeStatus || latestUpgradeStatus;
    if (!opsUpgradeInFlight(current)) {
      stopOpsUpgradePoll();
      return;
    }
    if (opsUpgradePollStartedAt
        && Date.now() - opsUpgradePollStartedAt >= OPS_UPGRADE_POLL_WINDOW_MS) {
      stopOpsUpgradePoll();
      return;
    }
    opsUpgradePollInFlightGen = generation;
    let res;
    try {
      res = await apiJson("/api/ops/upgrade-status");
    } catch (_err) {
      res = { ok: false, status: 0, unavailable: true, networkError: true, data: null };
    } finally {
      if (opsUpgradePollInFlightGen === generation) {
        opsUpgradePollInFlightGen = 0;
        if (generation !== opsUpgradePollGeneration) scheduleOpsUpgradePoll();
      }
    }
    if (generation !== opsUpgradePollGeneration) return;
    if (!opsUpgradeCardVisible()) {
      stopOpsUpgradePoll();
      return;
    }
    if (res && res.ok && res.data && typeof res.data === "object") {
      const next = res.data;
      applyUpgradeStatusData(next);
      if (opsUpgradeInFlight(next)) {
        scheduleOpsUpgradePoll();
        return;
      }
      stopOpsUpgradePoll();
      await loadOpsStatus();
      return;
    }
    if (opsUpgradeReloadInProgress(current)) {
      ensureOpsUpgradeReloadingView();
    }
    scheduleOpsUpgradePoll();
  }

  let latestRewireStatus = null;
  let latestUpgradeStatus = null;
  let opsStatusRead = 0;

  async function loadOpsStatus() {
    const seq = ++opsStatusRead;
    if (typeof loadLanAccess === "function") void loadLanAccess();
    if (opsStatusMsg) opsStatusMsg.textContent = "正在读取七端只读自检状态…";
    if (opsRefreshBtn) opsRefreshBtn.disabled = true;
    const [res, rewireRes, upgRes] = await Promise.all([
      apiJson("/api/ops/status"),
      apiJson("/api/ops/rewire-status").catch(() => ({ ok: false })),
      apiJson("/api/ops/upgrade-status").catch(() => ({ ok: false })),
    ]);
    if (seq !== opsStatusRead) return;
    if (opsRefreshBtn) opsRefreshBtn.disabled = false;
    if (res.networkError && opsUpgradeReloadInProgress(latestOpsCard?.upgradeStatus || latestUpgradeStatus)) {
      ensureOpsUpgradeReloadingView();
      if (opsStatusMsg) opsStatusMsg.textContent = "正在原地换版重启…";
      scheduleOpsUpgradePoll();
      return;
    }
    latestRewireStatus = rewireRes?.ok ? rewireRes.data : null;
    if (upgRes?.ok && upgRes.data && typeof upgRes.data === "object") {
      latestUpgradeStatus = upgRes.data;
    }

    if (res.ok) {
      const rawReviewTimeout = Number(res.data?.reviewTimeoutSec ?? res.data?.statusCard?.reviewTimeoutSec);
      if (Number.isFinite(rawReviewTimeout) && rawReviewTimeout >= 15) {
        reviewTimeoutSec = rawReviewTimeout;
      }
    }
    const card = res.data?.statusCard || res.data?.card || res.data;
    if (res.ok && card && card.hosts) {
      latestOpsCard = {
        ...card,
        ...(latestRewireStatus ? { rewireSummary: latestRewireStatus.summary } : {}),
        ...(latestUpgradeStatus ? { upgradeStatus: latestUpgradeStatus } : {}),
      };
      if (opsStatusMsg) opsStatusMsg.textContent = "已更新只读运行状态（敏感字段已脱敏）";
      renderOpsCard(latestOpsCard);
      afterV5OpsStatusLoaded();
      if (activeView === "quota") renderQuotaDashboard();
      else if (v5Layer2Open && v5Layer2Tab === "team") renderQuotaDashboard();
      return;
    }

    if (latestOpsCard?.cliHealth) {
      latestOpsCard = { ...latestOpsCard, cliHealth: null };
      renderOpsCard(latestOpsCard);
      if (activeView === "quota") renderQuotaDashboard();
      else if (v5Layer2Open && v5Layer2Tab === "team") renderQuotaDashboard();
    }
    if (res.unavailable) {
      if (opsStatusMsg) opsStatusMsg.textContent = "当前模式未连接运维自检接口（仅在线联调/生产环境可用）。";
      return;
    }
    if (opsStatusMsg) opsStatusMsg.textContent = "暂无法获取运行状态。";
  }

  let lanAccessState = null;
  let lanSelectedUrl = "";
  let lanAccessReadSeq = 0;
  let lanPinHighlightTimer = null;

  function lanAccessIsLocal() {
    return typeof remoteSessionActive === "undefined" || !remoteSessionActive;
  }

  function syncLanAccessVisibility() {
    const local = lanAccessIsLocal();
    if (opsLanAccessBox) opsLanAccessBox.hidden = !local;
    const lanCard = document.getElementById("v5-lan-card");
    if (lanCard) lanCard.hidden = !local;
  }

  function extractLanUrls(data) {
    const urls = [];
    const addUrl = (value) => {
      let text = "";
      if (typeof value === "string") {
        text = value.trim();
      } else if (value && typeof value === "object") {
        text = String(value.url || value.href || value.primaryUrl || value.address || value.host || "").trim();
      }
      if (!text) return;
      if (!/^https?:\/\//i.test(text)) {
        if (/^(?:\[[0-9a-f:]+\]|[a-z0-9.-]+)(?::\d+)?(?:\/.*)?$/i.test(text)) {
          text = "http://" + text;
        } else {
          return;
        }
      }
      if (!urls.includes(text)) urls.push(text);
    };
    if (!data || typeof data !== "object") return urls;
    addUrl(data.primaryUrl);
    addUrl(data.primary_url);
    for (const key of ["urls", "addresses", "lanUrls", "lan_urls", "interfaces", "candidates"]) {
      const list = data[key];
      if (Array.isArray(list)) {
        for (const item of list) addUrl(item);
      }
    }
    return urls;
  }

  function renderLanAccessState(rawState, opts = {}) {
    const box = opsLanAccessBox;
    if (!box) return;
    if (!lanAccessIsLocal()) {
      box.hidden = true;
      const lanCard = document.getElementById("v5-lan-card");
      if (lanCard) lanCard.hidden = true;
      return;
    }
    const lanCard = document.getElementById("v5-lan-card");
    if (lanCard) lanCard.hidden = false;
    box.hidden = false;
    const state = rawState && typeof rawState === "object" ? rawState : {};
    const enabled = Boolean(state.lanEnabled ?? state.lan_enabled);
    const primaryUrl = String(state.primaryUrl ?? state.primary_url ?? "").trim();
    const urls = extractLanUrls(state);
    if (primaryUrl && !urls.includes(primaryUrl)) urls.unshift(primaryUrl);
    const rawCount = Number(
      state.activeSessionCount ?? state.active_session_count ?? state.connectedCount ?? state.connected_count ?? 0
    );
    const sessionCount = Number.isFinite(rawCount) && rawCount > 0 ? Math.floor(rawCount) : 0;
    const needsReload = opts.needsReload === true
      || state.needsReload === true
      || state.needs_reload === true;

    if (opsLanToggleBtn) {
      opsLanToggleBtn.textContent = enabled ? "关闭局域网访问" : "开启局域网访问";
      opsLanToggleBtn.setAttribute("aria-pressed", enabled ? "true" : "false");
      opsLanToggleBtn.classList.toggle("is-active", enabled);
    }
    if (opsLanReloadBtn) {
      opsLanReloadBtn.hidden = !needsReload;
      opsLanReloadBtn.disabled = false;
    }

    if (opsLanAddressWrap && opsLanAddressSelect) {
      const multiple = urls.length > 1;
      opsLanAddressWrap.hidden = !multiple;
      if (multiple) {
        if (!lanSelectedUrl || !urls.includes(lanSelectedUrl)) {
          lanSelectedUrl = primaryUrl && urls.includes(primaryUrl) ? primaryUrl : urls[0];
        }
        const existing = Array.from(opsLanAddressSelect.options || []).map((opt) => String(opt.value || ""));
        const same = existing.length === urls.length && existing.every((value, index) => value === urls[index]);
        if (!same) {
          const options = [];
          for (const url of urls) {
            const option = document.createElement("option");
            option.value = url;
            option.textContent = url;
            options.push(option);
          }
          opsLanAddressSelect.replaceChildren(...options);
        }
        opsLanAddressSelect.value = lanSelectedUrl;
      } else {
        lanSelectedUrl = urls[0] || "";
      }
    } else {
      lanSelectedUrl = primaryUrl || urls[0] || "";
    }
    const activeUrl = lanSelectedUrl || primaryUrl || urls[0] || "";

    lanAccessState = {
      ...state,
      lanEnabled: enabled,
      primaryUrl,
      urls,
      needsReload,
      activeSessionCount: sessionCount,
    };

    if (opsLanUrlText) opsLanUrlText.textContent = activeUrl || (enabled ? "未检测到局域网地址" : "未开启");
    if (opsLanCopyBtn) opsLanCopyBtn.disabled = !activeUrl;

    if (opsLanQrBox) {
      if (enabled && activeUrl) {
        const qrApi = typeof window !== "undefined" ? window.TeamUpQrSvg : null;
        if (qrApi && typeof qrApi.renderSvg === "function") {
          try {
            const svg = window.TeamUpQrSvg.renderSvg(activeUrl, { size: 188, label: "手机扫码访问 Team Up" });
            opsLanQrBox.replaceChildren(svg);
            opsLanQrBox.hidden = false;
          } catch (_) {
            opsLanQrBox.replaceChildren();
            opsLanQrBox.hidden = true;
          }
        } else {
          opsLanQrBox.replaceChildren();
          opsLanQrBox.hidden = true;
        }
      } else {
        opsLanQrBox.replaceChildren();
        opsLanQrBox.hidden = true;
      }
    }

    if (opsLanSessionCount) opsLanSessionCount.textContent = String(sessionCount);
    if (opsLanRevokeBtn) opsLanRevokeBtn.disabled = sessionCount <= 0;
    if (opsLanStatusMsg) {
      if (typeof opts.status === "string") {
        opsLanStatusMsg.textContent = opts.status;
        if (opsLanStatusMsg.dataset) {
          opsLanStatusMsg.dataset.lanTransient = opts.status === "已保存，需重载生效" ? "1" : "0";
        }
      } else {
        const curMsg = String(opsLanStatusMsg.textContent || "").trim();
        const isTransient = !curMsg
          || (opsLanStatusMsg.dataset && opsLanStatusMsg.dataset.lanTransient === "1")
          || curMsg === "正在重载，等待新进程就绪…"
          || curMsg === "正在发起重载…"
          || curMsg === "读取局域网访问状态失败"
          || curMsg === "当前环境不支持局域网访问"
          || curMsg === "已保存，需重载生效"
          || curMsg === "已开启"
          || curMsg === "未开启";
        if (isTransient) {
          opsLanStatusMsg.textContent = needsReload ? "已保存，需重载生效" : (enabled ? "已开启" : "未开启");
          if (opsLanStatusMsg.dataset) opsLanStatusMsg.dataset.lanTransient = "1";
        }
      }
    }
  }

  async function loadLanAccess() {
    if (!opsLanAccessBox) return;
    if (!lanAccessIsLocal()) {
      opsLanAccessBox.hidden = true;
      return;
    }
    const seq = ++lanAccessReadSeq;
    const res = await apiJson("/api/ops/lan-access");
    if (seq !== lanAccessReadSeq) return;
    if (!lanAccessIsLocal()) {
      opsLanAccessBox.hidden = true;
      return;
    }
    if (!res.ok || !res.data || typeof res.data !== "object") {
      if (opsLanStatusMsg && !String(opsLanStatusMsg.textContent || "").trim()) {
        opsLanStatusMsg.textContent = res.unavailable ? "当前环境不支持局域网访问" : "读取局域网访问状态失败";
        if (opsLanStatusMsg.dataset) opsLanStatusMsg.dataset.lanTransient = "1";
      }
      return;
    }
    renderLanAccessState(res.data, {});
  }

  async function toggleLanAccess() {
    if (!opsLanAccessBox || !lanAccessIsLocal()) return;
    const current = Boolean(lanAccessState && lanAccessState.lanEnabled);
    const nextEnabled = !current;
    if (opsLanToggleBtn) opsLanToggleBtn.disabled = true;
    if (opsLanStatusMsg) opsLanStatusMsg.textContent = nextEnabled ? "正在开启局域网访问…" : "正在关闭局域网访问…";
    try {
      const res = await apiJson("/api/ops/remote-access", {
        method: "POST",
        body: { action: "configure", lanEnabled: !current },
      });
      if (!res.ok || !res.data || res.data.ok === false) {
        if (opsLanStatusMsg) {
          opsLanStatusMsg.textContent = String(res.data?.error || res.data?.message || "更新局域网访问失败");
        }
        return;
      }
      const data = res.data;
      const needsReload = data.needsReload === true || data.needs_reload === true;
      const enabled = typeof data.lanEnabled === "boolean"
        ? data.lanEnabled
        : (typeof data.lan_enabled === "boolean" ? data.lan_enabled : nextEnabled);
      const merged = {
        ...(lanAccessState && typeof lanAccessState === "object" ? lanAccessState : {}),
        ...data,
        lanEnabled: enabled,
      };
      renderLanAccessState(merged, {
        needsReload,
        status: needsReload ? "已保存，需重载生效" : (enabled ? "已开启局域网访问" : "已关闭局域网访问"),
      });
      if (!needsReload) void loadLanAccess();
    } catch (_) {
      if (opsLanStatusMsg) opsLanStatusMsg.textContent = "更新局域网访问失败";
    } finally {
      if (opsLanToggleBtn) opsLanToggleBtn.disabled = false;
    }
  }

  async function generateLanPin() {
    if (!opsLanAccessBox || !lanAccessIsLocal()) return;
    if (opsLanGenPinBtn) opsLanGenPinBtn.disabled = true;
    if (opsLanStatusMsg) opsLanStatusMsg.textContent = "正在生成新 PIN…";
    try {
      const res = await apiJson("/api/ops/remote-access", {
        method: "POST",
        body: { action: "generate_pin" },
      });
      if (!res.ok || !res.data || res.data.ok === false) {
        if (opsLanStatusMsg) {
          opsLanStatusMsg.textContent = String(res.data?.error || res.data?.message || "生成新 PIN 失败");
        }
        return;
      }
      const data = res.data;
      const pin = String(data.pin || data.generatedPin || data.pinValue || data.pairingPin || "").trim();
      if (pin && opsLanPin) {
        opsLanPin.textContent = pin;
        opsLanPin.classList.remove("is-placeholder");
        opsLanPin.classList.add("is-fresh", "is-highlight");
        if (lanPinHighlightTimer !== null) window.clearTimeout(lanPinHighlightTimer);
        lanPinHighlightTimer = window.setTimeout(() => {
          lanPinHighlightTimer = null;
          if (opsLanPin) opsLanPin.classList.remove("is-fresh", "is-highlight");
        }, 8000);
      }
      const merged = {
        ...(lanAccessState && typeof lanAccessState === "object" ? lanAccessState : {}),
        ...data,
        hasPin: true,
      };
      renderLanAccessState(merged, {
        status: pin ? "已生成新 PIN，仅显示一次" : "已生成新 PIN",
      });
    } catch (_) {
      if (opsLanStatusMsg) opsLanStatusMsg.textContent = "生成新 PIN 失败";
    } finally {
      if (opsLanGenPinBtn) opsLanGenPinBtn.disabled = false;
    }
  }

  async function revokeLanSessions() {
    if (!opsLanAccessBox || !lanAccessIsLocal()) return;
    if (opsLanRevokeBtn) opsLanRevokeBtn.disabled = true;
    if (opsLanStatusMsg) opsLanStatusMsg.textContent = "正在断开全部手机…";
    try {
      const res = await apiJson("/api/ops/remote-access", {
        method: "POST",
        body: { action: "revoke_all" },
      });
      if (!res.ok || !res.data || res.data.ok === false) {
        if (opsLanStatusMsg) {
          opsLanStatusMsg.textContent = String(res.data?.error || res.data?.message || "断开手机连接失败");
        }
        return;
      }
      const merged = {
        ...(lanAccessState && typeof lanAccessState === "object" ? lanAccessState : {}),
        ...res.data,
        activeSessionCount: 0,
      };
      renderLanAccessState(merged, { status: "已断开全部手机连接" });
      void loadLanAccess();
    } catch (_) {
      if (opsLanStatusMsg) opsLanStatusMsg.textContent = "断开手机连接失败";
    } finally {
      if (opsLanRevokeBtn) {
        opsLanRevokeBtn.disabled = !(lanAccessState && Number(lanAccessState.activeSessionCount) > 0);
      }
    }
  }

  async function reloadForLanBindChange() {
    if (!opsLanAccessBox || !lanAccessIsLocal()) return;
    if (opsLanReloadBtn) opsLanReloadBtn.disabled = true;
    if (opsLanStatusMsg) {
      opsLanStatusMsg.textContent = "正在发起重载…";
      if (opsLanStatusMsg.dataset) opsLanStatusMsg.dataset.lanTransient = "1";
    }
    try {
      const out = await apiJson("/api/ops/drain", {
        method: "POST",
        body: { action: "start", reload: true, reason: "lan_bind_change" },
      });
      if (!out.ok || !out.data || out.data.ok === false) {
        if (opsLanReloadBtn) opsLanReloadBtn.hidden = false;
        if (opsLanStatusMsg) {
          opsLanStatusMsg.textContent = String(out.data?.error || out.data?.message || "发起重载失败");
        }
        return;
      }
      const nextStatus = out.data && typeof out.data === "object" ? out.data : {};
      const mergedUs = {
        ...(latestUpgradeStatus || {}),
        ...nextStatus,
        state: nextStatus.state || "reloading",
      };
      latestUpgradeStatus = mergedUs;
      if (latestOpsCard && typeof latestOpsCard === "object") {
        latestOpsCard = {
          ...latestOpsCard,
          upgradeStatus: { ...(latestOpsCard.upgradeStatus || {}), ...mergedUs },
        };
        renderOpsCard(latestOpsCard);
      }
      if (opsLanReloadBtn) opsLanReloadBtn.hidden = true;
      if (opsLanStatusMsg) {
        opsLanStatusMsg.textContent = "正在重载，等待新进程就绪…";
        if (opsLanStatusMsg.dataset) opsLanStatusMsg.dataset.lanTransient = "1";
      }
      if (typeof scheduleOpsUpgradePoll === "function") scheduleOpsUpgradePoll();
    } catch (_) {
      if (opsLanReloadBtn) opsLanReloadBtn.hidden = false;
      if (opsLanStatusMsg) opsLanStatusMsg.textContent = "发起重载失败";
    } finally {
      if (opsLanReloadBtn) opsLanReloadBtn.disabled = false;
    }
  }

  async function copyLanAccessUrl() {
    const url = String(lanSelectedUrl || (lanAccessState && lanAccessState.primaryUrl) || "").trim();
    if (!url) return;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(url);
      } else {
        const proxy = document.createElement("textarea");
        proxy.value = url;
        proxy.setAttribute("readonly", "true");
        proxy.className = "ops-lan-copy-proxy";
        document.body.appendChild(proxy);
        proxy.select();
        const copied = typeof document.execCommand === "function" ? document.execCommand("copy") : false;
        proxy.remove();
        if (!copied) throw new Error("copy_failed");
      }
      if (opsLanStatusMsg) opsLanStatusMsg.textContent = "已复制访问地址";
    } catch (_) {
      if (opsLanStatusMsg) opsLanStatusMsg.textContent = "复制失败，请手动复制";
    }
  }

  async function loadApprovalHistory() {
    if (!approvalsHistoryList) return;
    if (approvalsStatusMsg) approvalsStatusMsg.textContent = "正在加载当前项目审批历史…";
    const outcome = approvalsFilterSelect?.value || "all";
    const projectId = activeProjectId || "proj-default";
    const url = `/api/approvals/history?limit=30&outcome=${encodeURIComponent(outcome)}&project_id=${encodeURIComponent(projectId)}`;
    const res = await apiJson(url);
    if (!res.ok || !res.data) {
      if (approvalsStatusMsg) {
        approvalsStatusMsg.textContent = res.unavailable ? "当前为离线只读视图，暂无本机历史接口。" : "暂无法读取审批历史。";
      }
      approvalsHistoryList.replaceChildren();
      return;
    }
    const items = Array.isArray(res.data.items) ? res.data.items : [];
    if (approvalsStatusMsg) approvalsStatusMsg.textContent = `当前项目共 ${res.data.total ?? items.length} 条记录（敏感字段已脱敏）`;
    if (!items.length) {
      const emptyEl = node("div", "暂无符合条件的审批记录", "approval-history-card");
      approvalsHistoryList.replaceChildren(emptyEl);
      return;
    }
    const cards = items.map((item) => {
      const card = node("div", "", "approval-history-card");
      const head = node("div", "", "approval-history-head");
      const tone = (item.outcome === "approved" || item.outcome === "used")
        ? "is-healthy"
        : item.outcome === "rejected" ? "is-danger" : "is-muted";
      head.append(
        node("strong", String(item.title || "")),
        node("span", String(item.outcome_label || item.outcome || ""), `kanban-chip ${tone}`),
      );
      const timeTxt = item.decided_at ? new Date(item.decided_at * 1000).toLocaleString("zh-CN") : "未知时间";
      const sub = node("div", `${item.kind_label || ""} · ${timeTxt}`, "approval-history-meta");
      const sum = node("div", String(item.summary || ""), "approval-history-meta");
      card.append(head, sub, sum);
      return card;
    });
    approvalsHistoryList.replaceChildren(...cards);
  }

  async function requestControllerSwitch() {
    if (!opsLeadTargetSelect || !opsAdminFeedback) return;
    const targetRole = String(opsLeadTargetSelect.value || "").trim().toLowerCase();
    opsAdminFeedback.textContent = "正在提交主控切换申请…";
    const res = await postAdminRequest("/api/lead/controller/request", {
      target_role: targetRole, project_id: activeProjectId || "proj-default",
    });
    if (res.networkError || res.status >= 500) {
      opsAdminFeedback.textContent = "主控切换申请结果待核对，可查看确认窗，或重试同一请求";
      return;
    }
    if (res.ok && res.data?.requestId) {
      if (res.data.state === "pending") {
        pendingControlRole = { role: targetRole, expiresAt: Date.now() + 600000 };
        opsAdminFeedback.textContent = `已入队切换主控至 ${targetRole}（单号 ${res.data.requestId}），请前往桌面确认窗批准。`;
      } else {
        pendingControlRole = null;
        opsAdminFeedback.textContent = `原申请 ${res.data.requestId} 已处理，请查看确认窗历史。`;
      }
      return;
    }
    opsAdminFeedback.textContent = `未受理：${res.data?.code || "请核对当前主控绑定与在途任务"}`;
  }

  function syncOpsRebindZcodeOption(hasZcode) {
    if (!opsRebindRoleSelect) return;
    const existing = opsRebindRoleSelect.querySelector('option[value="zcode"]');
    if (hasZcode) {
      if (!existing) {
        const opt = document.createElement("option");
        opt.value = "zcode";
        opt.textContent = "Z-Code";
        opsRebindRoleSelect.append(opt);
      }
    } else if (existing) {
      const wasSelected = String(opsRebindRoleSelect.value || "").trim().toLowerCase() === "zcode";
      existing.remove();
      if (wasSelected && opsRebindRoleSelect.options.length) {
        opsRebindRoleSelect.value = opsRebindRoleSelect.options[0].value;
      }
    }
    syncRebindRoleUi();
  }

  function syncRebindRoleUi() {
    if (!opsRebindRoleSelect) return;
    const isZcode = String(opsRebindRoleSelect.value || "").trim().toLowerCase() === "zcode";
    if (opsRebindTargetInput) {
      opsRebindTargetInput.disabled = isZcode;
      if (isZcode) opsRebindTargetInput.value = "";
      opsRebindTargetInput.placeholder = isZcode
        ? "Z-Code 为隔离凭据端，点右侧按钮打开安全配置窗"
        : "原生端填新会话 ID（手动端留空）";
    }
    if (opsRebindRequestBtn) {
      opsRebindRequestBtn.textContent = isZcode ? "配置/更换 Z-Code 凭据" : "申请换绑";
    }
  }

  async function requestSessionRebind() {
    if (!opsRebindRoleSelect || !opsAdminFeedback) return;
    if (latestOpsCard?.capabilities?.providerSwitch?.wired === false) {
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
    const targetId = String(opsRebindTargetInput?.value || "").trim();
    const body = { role, project_id: activeProjectId || "proj-default" };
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

  function renderAnalyticsSummary(summary, unitCostArg) {
    if (!analyticsContent || !summary || typeof summary !== "object") return;
    const k = summary.kpis || {};
    const fmtPct = (v) => (v === null || v === undefined ? "暂无样本" : `${Math.round(Number(v) * 100)}%`);
    const blocks = [];

    const kpiGrid = node("div", "", "analytics-kpi-grid");
    const hasCacheLedger = Boolean(summary.cacheLedger && typeof summary.cacheLedger === "object");
    const cl = hasCacheLedger ? summary.cacheLedger : {};
    const mc = cl.modelCache || {};
    const cacheMainText = hasCacheLedger ? (mc.displayText || "暂无调用记录") : "旧版数据暂缺";
    const cacheSubText = !hasCacheLedger
      ? "当前摘要未包含逐调用缓存账本字段"
      : mc.knownInputTokens > 0
        ? `已知缓存读 ${Number(mc.knownCacheReadTokens || 0).toLocaleString()} / 输入 ${Number(mc.knownInputTokens || 0).toLocaleString()} · 未知 ${Number(mc.unknownCalls || 0)} 次`
        : (mc.sessionSummaryNote || `缺报按未知不计零 · 未知 ${Number(mc.unknownCalls || 0)} 次`);
    const kpiCards = [
      ["真实缓存命中（逐调用）", cacheMainText, cacheSubText],
      ["会话连续性（前缀 / 续接）", `${fmtPct(k.prefixStabilityRate)} / ${fmtPct(k.sessionReuseRate)}`, `整单 ${k.completedTaskCount || 0} · 分支 ${k.handbackBranchCount ?? k.handbackReturnedCount ?? 0}`],
      ["讨论 → 派工", fmtPct(k.dispatchConversionRate), `${k.convertedDiscussCount ?? k.draftProposeCount ?? 0} / ${k.discussCount || 0} 会话`],
      ["验证门禁通过率", fmtPct(k.verifyPassRate), k.verifyTotalCount ? `共 ${k.verifyTotalCount} 次 · 拦截 ${k.verifyFailedCount || 0} 次` : "暂无验证样本"],
      ["主控耗时 P50 / P95", `${Math.round(Number(k.leadLatencyP50Ms || 0))} / ${Math.round(Number(k.leadLatencyP95Ms || 0))}ms`, `超时 ${k.leadTimeoutCount || 0} 次`],
    ];
    for (const [label, val, sub] of kpiCards) {
      const card = node("div", "", "analytics-kpi-card");
      card.append(
        node("span", label, "analytics-kpi-label"),
        node("span", val, "analytics-kpi-val"),
        node("span", sub, "analytics-kpi-label"),
      );
      kpiGrid.append(card);
    }
    blocks.push(kpiGrid);

    const ledgerSec = node("div", "", "analytics-section analytics-cache-ledger");
    ledgerSec.append(node("div", "真实缓存与协作开销账本", "analytics-section-title"));
    const cc = cl.collaborationCost || {};
    const ledgerBox = node("div", "", "analytics-cache-summary");
    if (!hasCacheLedger) {
      ledgerBox.append(node("div", "当前数据源未返回逐调用缓存账本（旧版服务或历史快照）。", "analytics-kpi-label"));
    } else {
      ledgerBox.append(
        node("div", `模型缓存口径：${cacheMainText}（未知调用绝不计入分母，亦不折算为 0）`),
        node("div", `编排转发字节：${Number(cc.totalForwardBytes || 0).toLocaleString()} B（仅传输字节，非 Token 亦非计费费用）`, "analytics-kpi-label"),
      );
      if (mc.sessionSummaryCalls > 0) {
        ledgerBox.append(node("div", `另有 ${mc.sessionSummaryCalls} 条「会话汇总，调用覆盖未知」记录，不拆分为虚假逐次调用。`, "analytics-kpi-label"));
      }
      if (Number(mc.unreportedDispatches || 0) > 0) {
        ledgerBox.append(node("div", `另有 ${Number(mc.unreportedDispatches)} 笔已执行派发缺少用量回执（整笔漏报），在补齐前不报单件合格交付成本。`, "analytics-kpi-label"));
      }
      const costCurrencies = cc.costByCurrency && typeof cc.costByCurrency === "object" ? Object.entries(cc.costByCurrency) : [];
      const costLine = costCurrencies.length
        ? `已知费用小计：${costCurrencies.map(([cur, amt]) => `${cur} ${amt}`).join(" · ")}（覆盖 ${Number(cc.costCoveredCalls || 0)} 次，缺报 ${Number(cc.costMissingCalls || 0)} 次）`
        : `已知费用小计：暂无（缺报 ${Number(cc.costMissingCalls || 0)} 次，不外推估算）`;
      ledgerBox.append(node("div", costLine, "analytics-kpi-label"));
      if (cl.scopeNote) {
        ledgerBox.append(node("div", String(cl.scopeNote), "analytics-kpi-label analytics-scope-note"));
      }
      if (cc.costPerQualifiedDelivery !== null && cc.costPerQualifiedDelivery !== undefined) {
        ledgerBox.append(node("div", `单件合格交付成本：${cc.costPerQualifiedDeliveryCurrency} ${cc.costPerQualifiedDelivery}（${Number(cc.qualifiedDeliveries || 0)} 件合格交付）`, "analytics-kpi-label"));
      }
    }
    const unitCost = (unitCostArg && typeof unitCostArg === "object")
      ? unitCostArg
      : (summary && summary.unitCost && typeof summary.unitCost === "object" ? summary.unitCost : null);
    if (unitCost) {
      const ucRow = node("div", "", "unit-cost-kpi-row");
      const rawPerAccepted = unitCost.unitCostPerAccepted;
      const perAcceptedText = rawPerAccepted === null || rawPerAccepted === undefined || !Number.isFinite(Number(rawPerAccepted))
        ? "—"
        : `${unitCost.currency ? `${unitCost.currency} ` : "$"}${Number(rawPerAccepted) >= 0.01 ? Number(rawPerAccepted).toFixed(2) : Number(rawPerAccepted).toFixed(4)}`;
      const rawAcceptedCount = unitCost.acceptedRunCount;
      const acceptedCountText = rawAcceptedCount === null || rawAcceptedCount === undefined || !Number.isFinite(Number(rawAcceptedCount))
        ? "—"
        : String(Number(rawAcceptedCount));
      const rawStrictHit = unitCost.cacheHitRate;
      const strictHitText = rawStrictHit === null || rawStrictHit === undefined || !Number.isFinite(Number(rawStrictHit))
        ? "—"
        : `${Math.round(Number(rawStrictHit) * 100)}%`;
      const ucItems = [
        ["单次验收成本", perAcceptedText],
        ["已验收任务", acceptedCountText],
        ["严格缓存命中率", strictHitText],
      ];
      for (const [ucLabel, ucVal] of ucItems) {
        const item = node("div", "", "unit-cost-kpi-item");
        item.append(
          node("span", ucLabel, "unit-cost-kpi-label"),
          node("strong", ucVal, "unit-cost-kpi-value"),
        );
        ucRow.append(item);
      }
      ledgerBox.append(ucRow);
    }
    ledgerSec.append(ledgerBox);

    const byPurpose = Array.isArray(cc.byPurpose) ? cc.byPurpose : [];
    if (byPurpose.length) {
      ledgerSec.append(node("div", "按用途核对", "analytics-cache-subhead"));
      const tbl = node("div", "", "analytics-cache-table");
      for (const row of byPurpose) {
        const hitStr = row.cacheHitRate === null || row.cacheHitRate === undefined ? "未知" : `${Math.round(Number(row.cacheHitRate) * 100)}%`;
        const elRow = node("div", "", "analytics-cache-row");
        elRow.append(
          node("strong", String(row.purpose || "")),
          node("span", `调用 ${Number(row.calls || 0)}（覆 ${Number(row.coveredCalls || 0)}/未知 ${Number(row.unknownCalls || 0)}）· 分子/分母 ${Number(row.knownCacheReadTokens || 0).toLocaleString()}/${Number(row.knownInputTokens || 0).toLocaleString()} · 命中 ${hitStr} · 转发 ${Number(row.forwardBytes || 0).toLocaleString()} B`, "analytics-kpi-label"),
        );
        tbl.append(elRow);
      }
      ledgerSec.append(tbl);
    }
    const byRole = Array.isArray(cc.byRole) ? cc.byRole : [];
    if (byRole.length) {
      ledgerSec.append(node("div", "按执行端核对", "analytics-cache-subhead"));
      const roleTbl = node("div", "", "analytics-cache-table analytics-cache-by-role");
      for (const row of byRole) {
        const hitStr = row.cacheHitRate === null || row.cacheHitRate === undefined ? "未知" : `${Math.round(Number(row.cacheHitRate) * 100)}%`;
        const elRow = node("div", "", "analytics-cache-row");
        elRow.append(
          node("strong", humanRoleName(String(row.role || ""))),
          node("span", `覆 ${Number(row.coveredCalls || 0)}/未知 ${Number(row.unknownCalls || 0)} · 读/入 ${Number(row.knownCacheReadTokens || 0).toLocaleString()}/${Number(row.knownInputTokens || 0).toLocaleString()} · 命中 ${hitStr} · 转发 ${Number(row.forwardBytes || 0).toLocaleString()} B`, "analytics-kpi-label"),
        );
        roleTbl.append(elRow);
      }
      ledgerSec.append(roleTbl);
    }
    const recentCalls = Array.isArray(cl.calls) ? cl.calls : [];
    if (recentCalls.length) {
      const det = document.createElement("details");
      det.className = "analytics-calls-details";
      const shownCount = Math.min(20, recentCalls.length);
      const summaryLabel = recentCalls.length > 20
        ? `最近调用明细（展示前 ${shownCount} / 共 ${recentCalls.length} 条 · 可核对单次分子/分母）`
        : `最近调用明细（共 ${recentCalls.length} 条 · 可核对单次分子/分母）`;
      det.append(node("summary", summaryLabel));
      const list = node("div", "", "analytics-calls-list");
      for (const c of recentCalls.slice(0, 20)) {
        const cRow = node("div", "", "analytics-cache-row");
        const reasonSuffix = c.unknownReason ? `（${c.unknownReason}）` : "";
        let tokStr;
        if (c.inputTokens === null || c.inputTokens === undefined) {
          tokStr = `未知（${c.unknownReason || "未上报"}）`;
        } else if (c.cacheReadTokens === null || c.cacheReadTokens === undefined) {
          tokStr = `读 未知 / 入 ${Number(c.inputTokens).toLocaleString()}${reasonSuffix}`;
        } else {
          tokStr = `读 ${Number(c.cacheReadTokens).toLocaleString()} / 入 ${Number(c.inputTokens).toLocaleString()}${reasonSuffix}`;
        }
        const costStr = c.costAmount !== null && c.costAmount !== undefined && c.costCurrency
          ? ` · ${c.costCurrency} ${c.costAmount}`
          : "";
        cRow.append(
          node("strong", `${humanRoleName(String(c.role || ""))} · ${String(c.purpose || "")} (${String(c.status || "")})`),
          node("span", `${tokStr} · 转发 ${Number(c.forwardBytes || 0).toLocaleString()} B${costStr}`, "analytics-kpi-label"),
        );
        list.append(cRow);
      }
      det.append(list);
      ledgerSec.append(det);
    }
    blocks.push(ledgerSec);

    const funnelSec = node("div", "", "analytics-section");
    funnelSec.append(node("div", "协作漏斗", "analytics-section-title"));
    const funnelRows = Array.isArray(summary.funnel) ? summary.funnel : [];
    for (const stage of funnelRows) {
      const row = node("div", "", "analytics-funnel-row");
      const track = node("div", "", "analytics-bar-track");
      const fill = node("div", "", "analytics-bar-fill");
      const pct = Math.max(0, Math.min(100, Math.round(Number(stage?.pct || 0))));
      fill.style.width = `${pct}%`;
      track.append(fill);
      row.append(
        node("span", String(stage?.label || stage?.key || "")),
        track,
        node(
          "span",
          `${Number(stage?.count || 0)} (${pct}%)${stage?.rawCount !== undefined && stage?.rawUnit ? ` · ${Number(stage.rawCount)} ${stage.rawUnit}` : ""}`,
          "analytics-kpi-label",
        ),
      );
      funnelSec.append(row);
    }
    blocks.push(funnelSec);

    const bpSec = node("div", "", "analytics-section");
    bpSec.append(node("div", "产品断点识别", "analytics-section-title"));
    const bps = Array.isArray(summary.breakpoints) ? summary.breakpoints : [];
    if (!bps.length) {
      bpSec.append(node("p", "当前时间窗内暂未触发异常断点。", "analytics-kpi-label"));
    } else {
      for (const bp of bps) {
        const sev = bp?.severity === "high" ? "is-high" : bp?.severity === "medium" ? "is-medium" : "";
        const card = node("div", "", "analytics-bp-card" + (sev ? ` ${sev}` : ""));
        const head = node("div", "", "analytics-bp-head");
        head.append(
          node("strong", String(bp?.title || bp?.code || "")),
          node("span", String(bp?.metric || ""), "analytics-kpi-label"),
        );
        card.append(head, node("span", String(bp?.recommendation || ""), "analytics-kpi-label"));
        bpSec.append(card);
      }
    }
    blocks.push(bpSec);

    const hostSec = node("div", "", "analytics-section");
    hostSec.append(node("div", "各端宿主稳定性", "analytics-section-title"));
    const hosts = Array.isArray(summary.hostReliability) ? summary.hostReliability : [];
    for (const hr of hosts) {
      const row = node("div", "", "analytics-host-row");
      const timeoutCount = Number(hr?.timeoutCount || 0);
      const stalledCount = Number(hr?.stallCount ?? hr?.stalledCount ?? 0);
      const execTimeoutCount = hr?.execTimeoutCount !== undefined && hr?.execTimeoutCount !== null
        ? Number(hr.execTimeoutCount)
        : Math.max(0, timeoutCount - stalledCount);
      const quotaCount = Number(hr?.quotaCount || 0);
      const timeoutText = stalledCount > 0 || (execTimeoutCount > 0 && execTimeoutCount !== timeoutCount)
        ? `超时 ${execTimeoutCount} · 静默 ${stalledCount}`
        : `超时 ${timeoutCount}`;
      const rawTopZh = typeof hr?.topReasonZh === "string" ? hr.topReasonZh.trim() : "";
      const topReason = (rawTopZh && rawTopZh !== hr?.topReason ? rawTopZh : "") || blockReasonText(hr?.topReason);
      const detailParts = [
        `总 ${Number(hr?.total || 0)}`,
        `阻断 ${Number(hr?.blockedCount || 0)}`,
        timeoutText,
        `复用 ${Number(hr?.reusedCount || 0)}`,
      ];
      if (quotaCount > 0) detailParts.push(`额度受限 ${quotaCount}`);
      if (topReason) detailParts.push(`主因 ${topReason}`);
      row.append(
        node("strong", humanRoleName(String(hr?.role || ""))),
        node("span", detailParts.join(" · "), "analytics-kpi-label"),
      );
      hostSec.append(row);
    }
    blocks.push(hostSec);

    analyticsContent.replaceChildren(...blocks);
  }

  async function loadAnalyticsSummary() {
    const seq = ++analyticsRequestSeq;
    const meterSeq = ++cacheMeterSeq;
    const rawHours = Number(analyticsWindowSelect?.value || 168);
    const windowHours = Math.max(1, Math.min(2160, Number.isFinite(rawHours) ? rawHours : 168));
    if (analyticsStatusMsg) analyticsStatusMsg.textContent = "正在汇总本地行为日志与断点指标…";
    if (analyticsRefreshBtn) analyticsRefreshBtn.disabled = true;
    let res;
    try {
      res = await apiJson(`/api/telemetry/summary?window_hours=${windowHours}`, { timeoutMs: 20000 });
    } finally {
      if (seq === analyticsRequestSeq && analyticsRefreshBtn) analyticsRefreshBtn.disabled = false;
    }
    if (seq !== analyticsRequestSeq) return;

    const summary = res.data?.summary;
    if (res.ok && summary && typeof summary === "object") {
      latestAnalyticsSummary = summary;
      latestAnalyticsUnitCost = res.data?.unitCost && typeof res.data.unitCost === "object"
        ? res.data.unitCost
        : (summary.unitCost && typeof summary.unitCost === "object" ? summary.unitCost : null);
      const hasBaseline = Boolean(summary.baselineAt);
      if (analyticsBaselineClearBtn) analyticsBaselineClearBtn.hidden = !hasBaseline;
      if (analyticsStatusMsg) {
        if (summary.baselineApplied && summary.baselineAt) {
          const dt = new Date(summary.baselineAt);
          const label = Number.isNaN(dt.getTime()) ? String(summary.baselineAt) : dt.toLocaleString("zh-CN", { hour12: false });
          analyticsStatusMsg.textContent = `已从基线 ${label} 起汇总（本地 SQLite）`;
        } else {
          analyticsStatusMsg.textContent = `已加载近 ${windowHours} 小时真实使用数据（本地 SQLite）`;
        }
      }
      renderAnalyticsSummary(latestAnalyticsSummary, latestAnalyticsUnitCost);
      if (meterSeq === cacheMeterSeq) {
        updateStageCacheMeter(latestAnalyticsSummary?.cacheLedger || null);
      }
      return;
    }
    if (res.timedOut) {
      if (analyticsStatusMsg) analyticsStatusMsg.textContent = "统计汇总超时，请点击刷新重试。";
      return;
    }
    if (res.unavailable) {
      if (analyticsStatusMsg) analyticsStatusMsg.textContent = "当前模式未连接统计接口（仅在线工作台服务可用）。";
      return;
    }
    if (analyticsStatusMsg) analyticsStatusMsg.textContent = "暂无法读取使用洞察数据。";
  }

  async function updateAnalyticsBaseline(action) {
    if (analyticsBaselineResetBtn) analyticsBaselineResetBtn.disabled = true;
    if (analyticsBaselineClearBtn) analyticsBaselineClearBtn.disabled = true;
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
      if (analyticsBaselineResetBtn) analyticsBaselineResetBtn.disabled = false;
      if (analyticsBaselineClearBtn) analyticsBaselineClearBtn.disabled = false;
    }
  }

  async function copyAnalyticsReport() {
    const rawHours = Number(analyticsWindowSelect?.value || 168);
    const windowHours = Math.max(1, Math.min(2160, Number.isFinite(rawHours) ? rawHours : 168));
    if (analyticsCopyBtn) analyticsCopyBtn.disabled = true;
    const res = await apiJson(`/api/telemetry/report?window_hours=${windowHours}`);
    if (analyticsCopyBtn) analyticsCopyBtn.disabled = false;
    const markdown = typeof res.data?.markdown === "string" ? res.data.markdown : "";
    if (!res.ok || !markdown) {
      if (analyticsStatusMsg) analyticsStatusMsg.textContent = "导出报告失败，请稍后重试。";
      return;
    }
    if (navigator?.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(markdown);
        if (analyticsStatusMsg) analyticsStatusMsg.textContent = "已复制 Markdown 断点分析报告";
        showToast("已复制 Markdown 断点分析报告", "ok");
        return;
      } catch (_) {
        // Fall through to status hint when clipboard API is blocked.
      }
    }
    if (analyticsStatusMsg) analyticsStatusMsg.textContent = "当前环境无法自动写入剪贴板，请通过报告接口读取 Markdown。";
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

  function autoRoutePlan(userText, suggestedPlan) {
    const plan = {};
    if (suggestedPlan && typeof suggestedPlan === "object" && !Array.isArray(suggestedPlan)) {
      for (const [roleId, text] of Object.entries(suggestedPlan)) {
        if (typeof text === "string" && text.trim()) plan[roleId] = cleanText(text, text.trim());
      }
    }
    if (!plan.codex) plan.codex = "汇总各方产出并做最终核验";
    if (Object.keys(plan).filter((r) => r !== "codex").length > 0) return plan;

    const q = String(userText || "");
    const needFe = /前端|页面|登录|界面|样式|看板|排版|文案|UI|UX|交互|组件|弹窗/i.test(q);
    const needBe = /后端|接口|API|限流|脚本|服务|单测|测试|验证|SQL|同步/i.test(q);
    if (needFe && needBe) {
      plan.kimicode = "负责界面布局与交互细节实现";
      plan.opencode = "负责核心逻辑核对与测试验证";
    } else if (needFe) {
      plan.kimicode = "负责页面视觉与交互优化";
      plan.dsh = "协助前端联调与边界自查";
    } else if (needBe) {
      plan.opencode = "负责服务端改动与单元测试";
    } else {
      plan.dsh = "推进主要事项并反馈阶段进展";
    }
    return plan;
  }

  function sanitizeTurnText(rawText, maxChars = 2400) {
    if (typeof rawText !== "string") return "";
    const norm = rawText.replace(/\r\n?/g, "\n").replace(/\t/g, "    ");
    let out = "";
    for (let i = 0; i < norm.length; i += 1) {
      const code = norm.charCodeAt(i);
      if (code === 0) continue;
      if (code < 0x20 && code !== 0x0a) continue;
      if (code === 0x7f || (code >= 0x80 && code <= 0x9f)) continue;
      if (code >= 0xd800 && code <= 0xdbff) {
        const next = norm.charCodeAt(i + 1);
        if (next >= 0xdc00 && next <= 0xdfff) {
          out += norm[i] + norm[i + 1];
          i += 1;
        }
        continue;
      }
      if (code >= 0xdc00 && code <= 0xdfff) continue;
      out += norm[i];
    }
    const trimmed = out.trim();
    if (trimmed.length > maxChars) {
      return trimmed.slice(0, Math.max(1, maxChars - 1)).trimEnd() + "…";
    }
    return trimmed;
  }

  function cloneDraftSnapshot(draftObj) {
    if (!draftObj || typeof draftObj !== "object") return null;
    const sortedPlan = {};
    for (const k of Object.keys(draftObj.plan || {}).sort()) {
      sortedPlan[k] = draftObj.plan[k];
    }
    const snap = {
      title: String(draftObj.title || "新建协作任务"),
      scope: String(draftObj.scope || ""),
      plan: sortedPlan,
    };
    if (draftObj.taskKind === "bakeoff" || draftObj.taskKind === "standard") {
      snap.taskKind = draftObj.taskKind;
    }
    if (draftObj.exclusivePaths && typeof draftObj.exclusivePaths === "object" && !Array.isArray(draftObj.exclusivePaths)) {
      const excl = {};
      for (const roleId of Object.keys(draftObj.exclusivePaths).sort()) {
        const rawPaths = draftObj.exclusivePaths[roleId];
        if (Array.isArray(rawPaths) && rawPaths.length) {
          const paths = rawPaths.map((p) => String(p));
          excl[roleId] = draftObj.blueprintId ? paths : paths.sort();
        }
      }
      if (Object.keys(excl).length) snap.exclusivePaths = excl;
    }
    if (typeof draftObj.artifactType === "string" && draftObj.artifactType.trim()) {
      snap.artifactType = draftObj.artifactType.trim().toLowerCase();
    }
    if (draftObj.artifactSpec && typeof draftObj.artifactSpec === "object" && !Array.isArray(draftObj.artifactSpec)) {
      snap.artifactSpec = JSON.parse(JSON.stringify(draftObj.artifactSpec));
    }
    if (Array.isArray(draftObj.decisions) && draftObj.decisions.length) {
      snap.decisions = JSON.parse(JSON.stringify(draftObj.decisions));
    }
    if (typeof draftObj.leadRole === "string" && draftObj.leadRole.trim()) {
      snap.leadRole = draftObj.leadRole.trim().toLowerCase();
    }
    if (typeof draftObj.blueprintDigest === "string" && draftObj.blueprintDigest.trim()) {
      snap.blueprintDigest = draftObj.blueprintDigest.trim().toLowerCase();
    }
    for (const field of ["baseCommit", "projectId", "blueprintId", "revision", "expectedRevision"]) {
      if (draftObj[field] !== undefined) snap[field] = draftObj[field];
    }
    for (const field of ["modelOverrides", "effortOverrides"]) {
      const source = draftObj[field];
      if (!source || typeof source !== "object" || Array.isArray(source)) continue;
      const cleaned = {};
      for (const roleId of Object.keys(source).sort()) {
        if (typeof source[roleId] === "string" && source[roleId].trim()) {
          cleaned[roleId] = source[roleId].trim();
        }
      }
      if (Object.keys(cleaned).length || (field === "modelOverrides" && draftObj.blueprintId)) snap[field] = cleaned;
    }
    if (draftObj.workflow && typeof draftObj.workflow === "object" && !Array.isArray(draftObj.workflow)) {
      snap.workflow = draftObj.workflow;
    }
    return snap;
  }

  function canonicalJson(val) {
    if (val === null || typeof val !== "object") return JSON.stringify(val);
    if (Array.isArray(val)) return "[" + val.map((item) => canonicalJson(item)).join(",") + "]";
    const keys = Object.keys(val).sort();
    return "{" + keys.map((k) => JSON.stringify(k) + ":" + canonicalJson(val[k])).join(",") + "}";
  }

  function stableDraftKey(sourceProjectId, sourceTaskId, draftObj) {
    return `${sourceProjectId || "proj-default"}::${sourceTaskId || ""}::${canonicalJson(cloneDraftSnapshot(draftObj) || draftObj)}`;
  }

  function syncDraftTaskState(requestEntry, state, position, taskId) {
    if (!requestEntry) return;
    const task = requestEntry.task;
    const routingEv = requestEntry.routingEvent || task?._routingEvent;
    const frozenDraft = requestEntry.draft || task?.draft;
    if (!task) return;
    task.cards = task.cards || {};
    const planRoles = Object.keys(frozenDraft?.plan || {});
    const isCustomProject = Boolean(requestEntry.sourceProjectId && requestEntry.sourceProjectId !== "proj-default");
    const queueNoteSuffix = isCustomProject ? "（正式任务已进入默认协调器队列）" : "";
    if (state === "queued") {
      const label = Number.isSafeInteger(position) && position > 0 ? "排队 #" + position : "排队中";
      task.status = "queued";
      task.statusNote = (Number.isSafeInteger(position) && position > 0
        ? `已加入队列（排队 #${position}），待前序任务结束后自动开始`
        : "已加入队列，待前序任务结束后自动开始") + queueNoteSuffix;
      if (routingEv) {
        routingEv.state = "queued";
        routingEv.queueLabel = label;
        routingEv.subtaskStates = Object.fromEntries(planRoles.map((roleId) => [roleId, "queued"]));
      }
      for (const roleId of planRoles) {
        task.cards[roleId] = { col: "backlog", statusKey: "pending", statusText: label, canDiff: false };
      }
      return;
    }
    if (state === "pending") {
      task.status = "approval";
      task.statusNote = "待在桌面确认窗批准后开始" + queueNoteSuffix;
      if (routingEv) {
        routingEv.state = "pending";
        routingEv.queueLabel = "";
        routingEv.subtaskStates = Object.fromEntries(planRoles.map((roleId) => [roleId, "pending"]));
      }
      for (const roleId of planRoles) {
        task.cards[roleId] = { col: "backlog", statusKey: "needs-verification", statusText: "待批准", canDiff: false };
      }
      return;
    }
    if (state === "committed") {
      task.status = "executing";
      task.liveTaskId = typeof taskId === "string" ? taskId : "";
      task.statusNote = (task.liveTaskId
        ? `任务已建立（${task.liveTaskId}），等待成员回报进展`
        : "任务已建立，等待成员回报进展") + queueNoteSuffix;
      if (routingEv) {
        routingEv.state = "committed";
        routingEv.queueLabel = "";
        routingEv.taskId = task.liveTaskId;
        routingEv.subtaskStates = Object.fromEntries(planRoles.map((roleId) => [roleId, "backlog"]));
      }
      for (const roleId of planRoles) {
        task.cards[roleId] = { col: "backlog", statusKey: "pending", statusText: "等待快照回报", canDiff: false };
      }
      return;
    }
    task.status = state === "cancelled" ? "cancelled" : "draft";
    task.statusNote = state === "cancelled" ? "起跑请求已终止" : state === "rejected"
      ? "草案未获批准，可调整后重新发送"
      : state === "expired"
        ? "草案已过期，请重新发送"
        : state === "stale"
          ? "代码基线已变化，请重新发送"
          : "未启动，可重新发送";
    if (routingEv) {
      routingEv.state = state;
      routingEv.queueLabel = "";
      routingEv.subtaskStates = Object.fromEntries(planRoles.map((roleId) => [roleId, "backlog"]));
    }
    for (const roleId of planRoles) {
      task.cards[roleId] = { col: "backlog", statusKey: "pending", statusText: "未启动", canDiff: false };
    }
  }

  async function requestSuggestion(messages, request) {
    const options = (body) => ({
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body), signal: AbortSignal.timeout(8000),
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

  function topicSlugHash(text) {
    let h = 2166136261;
    const raw = String(text || "bakeoff");
    for (let i = 0; i < raw.length; i += 1) {
      h ^= raw.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(16).padStart(8, "0");
  }

  function buildBakeoffDraftForRoles(ev, selectedRoles) {
    const lead = ev?.bakeoffDraft?.leadRole || ev?.leadRole || "codex";
    const rolesList = [...new Set((selectedRoles || []).filter((r) => typeof r === "string" && r && r !== lead))].sort();
    const baseTitle = cleanText(ev?.title, "多端独立比稿").replace(/^比稿[:：]\s*/, "");
    const title = ("比稿：" + baseTitle).slice(0, 60);
    const basePlan = ev?.bakeoffDraft?.plan && typeof ev.bakeoffDraft.plan === "object" ? ev.bakeoffDraft.plan : {};
    const basePaths = ev?.bakeoffDraft?.proposalPaths && typeof ev.bakeoffDraft.proposalPaths === "object"
      ? ev.bakeoffDraft.proposalPaths
      : (ev?.bakeoffDraft?.exclusivePaths && typeof ev.bakeoffDraft.exclusivePaths === "object" ? ev.bakeoffDraft.exclusivePaths : {});
    const hashSlug = ev?.bakeoffDraft?.topicHash || topicSlugHash(baseTitle || ev?.reply);
    const plan = {};
    const exclusivePaths = {};
    for (const rId of rolesList) {
      const baseRolePath = Array.isArray(basePaths[rId]) ? basePaths[rId][0] : basePaths[rId];
      const proposalPath = (typeof baseRolePath === "string" && baseRolePath.trim())
        ? baseRolePath.trim()
        : `docs/proposals/bakeoff-${hashSlug}-${rId}.md`;
      exclusivePaths[rId] = [proposalPath];
      if (typeof basePlan[rId] === "string" && basePlan[rId].trim()) {
        plan[rId] = basePlan[rId].trim();
      } else {
        plan[rId] = `独立完成「${title}」方案并写入 ${proposalPath}（涵盖目标、设计、权衡、风险与验证步骤），严禁修改其他成员的比稿文件。`;
      }
    }
    plan[lead] = "主控汇总各端独立比稿产出、对比权衡并提交人审";
    const origScope = cleanText(ev?.bakeoffDraft?.scope, "").trim();
    const rolesChanged = !(rolesList.length === (ev?.bakeoffDraft?.participants || []).length
      && rolesList.every((r) => (ev?.bakeoffDraft?.participants || []).includes(r)));
    const scope = origScope
      ? (rolesChanged ? `${origScope}（已调整参与端：${rolesList.join(", ")}）`.slice(0, 2400) : origScope)
      : `多端独立比稿（参与端：${rolesList.join(", ")}；方案隔离互不覆盖）`;
    return { title, scope, plan, taskKind: "bakeoff", exclusivePaths, leadRole: lead };
  }

  function resolveDiscussCardRoster(ev) {
    const lead = ev?.leadRole || ev?.bakeoffDraft?.leadRole || "codex";
    const selectableRoles = dynamicModeRoles().filter((r) => r !== lead);
    const normList = (arr) => [...new Set((Array.isArray(arr) ? arr : []).map((r) => String(r || "").trim().toLowerCase()).filter((r) => r && r !== lead))];

    const planDefault = ev?.dispatchDraft?.plan && typeof ev.dispatchDraft.plan === "object"
      ? normList(Object.keys(ev.dispatchDraft.plan))
      : [];
    const suggestedDefault = normList(ev?.suggestedRoles);
    const bakeoffDefault = normList(ev?.bakeoffDraft?.participants);

    let dispatchIntended = Array.isArray(ev?.dispatchIntendedRoles)
      ? normList(ev.dispatchIntendedRoles)
      : (ev?.userCustomizedRoles && Array.isArray(ev?.selectedRoles)
        ? normList(ev.selectedRoles)
        : (planDefault.length ? planDefault : (suggestedDefault.length ? suggestedDefault : normList(ev?.selectedRoles))));

    let bakeoffIntended = Array.isArray(ev?.bakeoffIntendedRoles)
      ? normList(ev.bakeoffIntendedRoles)
      : (ev?.userCustomizedRoles && Array.isArray(ev?.selectedRoles)
        ? normList(ev.selectedRoles)
        : (bakeoffDefault.length ? bakeoffDefault : [...dispatchIntended]));

    if (ev && typeof ev === "object") {
      if (!Array.isArray(ev.dispatchIntendedRoles)) ev.dispatchIntendedRoles = [...dispatchIntended];
      if (!Array.isArray(ev.bakeoffIntendedRoles)) ev.bakeoffIntendedRoles = [...bakeoffIntended];
    }

    const rostersDiverge = dispatchIntended.length !== bakeoffIntended.length
      || dispatchIntended.some((r) => !bakeoffIntended.includes(r));
    if (rostersDiverge && ev && typeof ev === "object") {
      ev.rostersSplit = true;
    }
    const rostersSplit = Boolean(ev?.rostersSplit) || rostersDiverge;
    let activeMode = ev?.activeRosterMode === "bakeoff" || ev?.activeRosterMode === "dispatch"
      ? ev.activeRosterMode
      : (ev?.mode === "bakeoff" && bakeoffIntended.length >= 2 ? "bakeoff" : "dispatch");
    if (ev && typeof ev === "object" && !ev.activeRosterMode) {
      ev.activeRosterMode = activeMode;
    }

    const split = (intended) => ({
      intended,
      active: intended.filter((r) => selectableRoles.includes(r)),
      missing: intended.filter((r) => !selectableRoles.includes(r)),
    });
    return {
      lead,
      selectableRoles,
      activeMode,
      rostersDiverge,
      rostersSplit,
      dispatch: split(dispatchIntended),
      bakeoff: split(bakeoffIntended),
    };
  }

  function setDiscussCardIntendedRoles(ev, targetMode, nextRoles) {
    if (!ev || typeof ev !== "object") return;
    const lead = ev.leadRole || ev.bakeoffDraft?.leadRole || "codex";
    const clean = [...new Set((Array.isArray(nextRoles) ? nextRoles : []).map((r) => String(r || "").trim().toLowerCase()).filter((r) => r && r !== lead))];
    const cur = resolveDiscussCardRoster(ev);
    ev.userCustomizedRoles = true;
    if (!cur.rostersSplit) {
      ev.dispatchIntendedRoles = [...clean];
      ev.bakeoffIntendedRoles = [...clean];
    } else if (targetMode === "bakeoff") {
      ev.bakeoffIntendedRoles = [...clean];
    } else {
      ev.dispatchIntendedRoles = [...clean];
    }
    ev.selectedRoles = [...clean];
  }

  function buildDispatchDraftForRoles(ev, selectedRoles) {
    const rolesList = [...new Set((selectedRoles || []).filter((r) => typeof r === "string" && r))];
    const baseTitle = cleanText(ev?.dispatchDraft?.title || ev?.title, "协作任务");
    const basePlan = ev?.dispatchDraft?.plan && typeof ev.dispatchDraft.plan === "object" ? ev.dispatchDraft.plan : {};
    const basePaths = ev?.dispatchDraft?.exclusivePaths && typeof ev.dispatchDraft.exclusivePaths === "object"
      ? ev.dispatchDraft.exclusivePaths
      : null;
    const partial = {};
    const exclusivePaths = {};
    for (const rId of rolesList) {
      partial[rId] = typeof basePlan[rId] === "string" && basePlan[rId].trim()
        ? basePlan[rId].trim()
        : `完成「${baseTitle}」中属于 ${humanRoleName(rId)} 的分工项`;
      if (basePaths && basePaths[rId]) {
        const pList = Array.isArray(basePaths[rId])
          ? basePaths[rId].filter((p) => typeof p === "string" && p.trim())
          : (typeof basePaths[rId] === "string" && basePaths[rId].trim() ? [basePaths[rId].trim()] : []);
        if (pList.length) exclusivePaths[rId] = pList;
      }
    }
    const lead = ev?.leadRole || "codex";
    if (lead === "antigravity") partial[lead] = "主控汇总各端交回并提交人审";
    return {
      title: baseTitle.slice(0, 60),
      scope: cleanText(ev?.dispatchDraft?.scope, ev?.reply || baseTitle).slice(0, 2400),
      plan: lead === "codex" ? autoRoutePlan(ev?.reply || baseTitle, partial) : partial,
      ...(Object.keys(exclusivePaths).length ? { exclusivePaths } : {}),
      leadRole: lead,
    };
  }

  async function launchDraftFromDiscussion(sourceTask, draftObj, forceNew = false, sourceEv = null) {
    if (sourceTask?.archived) return;
    if (submitting || suggesting || !draftObj) return;
    const cardDiscId = sourceEv?.discussionId || sourceEv?.discussionState?.discussionId || sourceTask?.discussionId || "_default";
    const discStateById = sourceTask?.discussionStates?.[cardDiscId] || null;
    const locked = Boolean(
      sourceEv?.discussionState?.dispatchLocked
      || (discStateById ? discStateById.dispatchLocked : sourceTask?.discussionState?.dispatchLocked)
    );
    const latestSeq = Number(discStateById?.stateSeq || sourceTask?.discussionState?.stateSeq || 0);
    const cardSeq = Number(sourceEv?.stateSeq || sourceEv?.discussionState?.stateSeq || 0);
    if (locked || (cardSeq > 0 && latestSeq > cardSeq)) return;
    const enabledLeads = dynamicLeadRoles();
    const draftLead = String(draftObj.leadRole || sourceEv?.leadRole || "").trim().toLowerCase();
    if (!enabledLeads.length || (draftLead && !enabledLeads.includes(draftLead))) {
      const msgText = `该讨论卡片的主控端（${humanRoleName(draftLead || "主控")}）已禁用，请重新发起讨论或切换启用主控端。`;
      if (status) status.textContent = msgText;
      showToast("该讨论卡片的主控端已禁用，请重新讨论", "warn");
      return;
    }
    if (sourceEv && typeof sourceEv === "object") {
      const rosterNow = resolveDiscussCardRoster(sourceEv);
      const targetKey = draftObj.taskKind === "bakeoff" ? "bakeoff" : "dispatch";
      const targetRoster = rosterNow[targetKey];
      if (targetRoster.missing.length > 0) {
        const msgText = `已选成员当前不可用（${targetRoster.missing.map((r) => humanRoleName(r)).join("、")}），请移除不可用成员后再发起。`;
        if (status) status.textContent = msgText;
        showToast("存在已禁用的成员，请重新确认名单", "warn");
        return;
      }
      if (draftObj.taskKind === "bakeoff" && targetRoster.active.length < 2) {
        if (status) status.textContent = "比稿至少需要 2 个可用成员。";
        return;
      }
      if (draftObj.taskKind !== "bakeoff" && targetRoster.active.length < 1) {
        if (status) status.textContent = "至少需要 1 个可用成员。";
        return;
      }
    }
    const frozenDraft = cloneDraftSnapshot(draftObj);
    if (!frozenDraft) return;
    trackUiEvent("draft", "launch", {
      role: "codex",
      meta: {
        taskKind: frozenDraft.taskKind === "bakeoff" ? "bakeoff" : "dispatch",
        roleCount: Object.keys(frozenDraft.plan || {}).length,
      },
    });
    const ownerProjectId = taskOwnerProjectId(sourceTask) || activeProjectId;
    const ownerProj = projects.find((p) => p.id === ownerProjectId) || projects[0];
    const draftFp = canonicalJson(frozenDraft);
    const existingChild = !forceNew && sourceTask?.id && ownerProj
      ? ownerProj.tasks.find((t) => (
        t.id !== sourceTask.id
        && t.sourceDiscussionTaskId === sourceTask.id
        && (t.sourceDiscussionId || "_default") === cardDiscId
        && t._draftFingerprint === draftFp
      ))
      : null;
    if (existingChild) {
      selectTask(ownerProjectId, existingChild.id);
      if (existingChild.pendingStrict) {
        openApprovalModal("strict-dispatch", frozenDraft, existingChild);
        return;
      }
      const existingState = existingChild.requestId ? requests.get(existingChild.requestId)?.state : "";
      if (existingChild.liveTaskId || ["pending", "queued", "committed"].includes(existingState)) {
        if (status) status.textContent = existingChild.statusNote || "已切换到该草案对应任务";
        return;
      }
      await submitDraft(frozenDraft, false, existingChild, existingChild._routingEvent);
      return;
    }
    const canReuseEmptySource = Boolean(
      sourceTask
      && sourceTask.kind !== "live"
      && !sourceTask.liveTaskId
      && !sourceTask.requestId
      && !sourceTask._hasSubmittedDraft
      && !sourceTask.draft
      && (!Array.isArray(sourceTask.draftTurns) || sourceTask.draftTurns.length === 0)
    );
    const targetTask = canReuseEmptySource
      ? sourceTask
      : createTaskInProject(ownerProjectId);
    if (!targetTask) return;
    targetTask.sourceDiscussionTaskId = sourceTask?.id || targetTask.id;
    targetTask.sourceDiscussionId = cardDiscId === "_default" ? "" : cardDiscId;
    targetTask.sourceDiscussionSeq = cardSeq > 0 ? cardSeq : 0;
    targetTask._draftFingerprint = draftFp;
    targetTask._hasSubmittedDraft = true;
    const sentProjectId = taskOwnerProjectId(targetTask) || activeProjectId;
    const sentTaskId = targetTask.id;
    targetTask.title = frozenDraft.title || targetTask.title;
    targetTask.draft = frozenDraft;
    const activeTier = approvalTier || "auto";
    const routingEvent = {
      kind: "routing",
      draft: frozenDraft,
      state: activeTier === "strict" ? "strict-wait" : "submitting",
      subtaskStates: Object.fromEntries(Object.keys(frozenDraft.plan).map((id) => [id, "backlog"])),
    };
    targetTask.events.push(routingEvent);
    targetTask._routingEvent = routingEvent;
    renderSidebarTree();
    if (isCurrentlyViewing(sentProjectId, sentTaskId)) {
      renderActiveWorkspace();
    }
    if (activeTier === "strict") {
      targetTask.status = "approval";
      targetTask.pendingStrict = true;
      targetTask.statusNote = "等待确认后开始";
      renderSidebarTree();
      if (isCurrentlyViewing(sentProjectId, sentTaskId)) {
        renderActiveWorkspace();
        openApprovalModal("strict-dispatch", frozenDraft, targetTask);
      }
      return;
    }
    targetTask.pendingStrict = false;
    await submitDraft(frozenDraft, Boolean(forceNew), targetTask, routingEvent);
  }

  function foldDiscussionState(prevState, userText) {
    const base = (prevState && typeof prevState === "object")
      ? {
        dispatchLocked: Boolean(prevState.dispatchLocked),
        constraints: Array.isArray(prevState.constraints) ? [...prevState.constraints] : [],
        pinnedGoal: String(prevState.pinnedGoal || ""),
      }
      : { dispatchLocked: false, constraints: [], pinnedGoal: "" };
    const msg = String(userText || "").trim();
    if (!msg) return base;
    if (!base.pinnedGoal) {
      const firstLine = sanitizeTurnText(msg.split(/\r?\n/)[0], 120);
      if (firstLine && !/^(?:好的|好|行|可以|确认|同意|就这么定|按?(?:方案\s*[A-Za-z0-9]+|第一个|第二个|前者|后者|上面)|continue|ok|yes)[。！!,.，\s]*$/i.test(firstLine)) {
        base.pinnedGoal = firstLine.slice(0, 120);
      }
    }
    const unlockPhraseRe = /(?:取消|解除|去掉|关闭)\s*(?:暂不派工|不派工|仅讨论|只比较|只讨论)(?:限制|锁定|锁)?/g;
    const noDispatchHints = ["不要派工", "别派工", "不派工", "先不要派", "先别派", "暂不派工", "暂不提交", "只比较", "只对比", "先比较", "先对比", "仅讨论", "只讨论", "只分析"];
    const unresolvedHints = ["还没定", "未定", "待确认", "不确定", "暂不派工", "先不派工", "先聊聊", "再讨论", "再看看", "先讨论"];
    const negatedDispatchRe = /(?:还|暂|暂时|目前|现在|先|仍|仍然|切|请)?(?:不|没|别|勿|未|并非|尚不|尚未|还不|切勿|禁止|严禁|暂停|暂缓|拒绝|无需|反对|不同意|不允许|不需要)(?:要|能|可以|得|准|宜|适合|建议|考虑|急着|准备|打算|应该|到|继续)?\s*(?:现在|立刻|马上|直接|正式|开始|进入|发起|安排|继续)?\s*(?:进行|开始|发起|进入)?\s*(?:派工|比稿|执行|提交)/g;
    const msgCondOrHesitateRe = /(?:如果|假如|假设|要是|虽然|即便|即使|哪怕|就算|还没定|未定|待确认|不确定|还没决定|再看看|再讨论|先聊聊|风险太大)/;
    const clauseNonAuthRe = /(?:是否|能否|能不能|可不可以|什么时候|何时|怎么|为什么|如果|假如|假设|要是|若|虽然|即便|即使|哪怕|就算|讨论一下|聊聊|评估一下|[?？]|(?:的话|吗|呢)\s*$)/;
    const clauseNegRe = /(?:不|没|别|勿|未|非|否|难|还不能|不能|不要|暂不|先不|并非|尚不能|尚未|还没|禁止|严禁|暂停|暂缓|拒绝|无需|反对|不同意|不允许|不需要)/;
    const affirmUnlockRe = /(?:(?:现在|可以|正式|立即|直接|确认|批准|同意|按此|定稿|开始|发起|进入)\s*(?:开始|发起|进入|正式)?(?:派工|比稿)(?!(?:的)?(?:分析|风险|评估|方案|成本|影响|可行性|问题|细节|情况|话))|(?:确认|批准|同意|立即|正式)\s*执行(?!(?:的)?(?:分析|风险|评估|方案|成本|影响|可行性|问题|细节|情况|话))|(?:确认|按|就按|采用|选定)\s*方案\s*[A-Za-z0-9]+[^\n。；;，,]{0,24}?(?:推进|执行|派工|比稿)(?!(?:的)?(?:分析|风险|评估|方案|成本|影响|可行性|问题|细节|情况|话)))/;
    const constraintMarkerRe = /要求|约束|禁止|必须|保留|严禁|不要|不得|不能|仅限|只允许/;

    const cleanedLock = msg.replace(unlockPhraseRe, " ");
    negatedDispatchRe.lastIndex = 0;
    if (noDispatchHints.some((tok) => cleanedLock.includes(tok)) || negatedDispatchRe.test(cleanedLock)) {
      base.dispatchLocked = true;
    } else if (base.dispatchLocked && !msgCondOrHesitateRe.test(cleanedLock) && !unresolvedHints.some((tok) => cleanedLock.includes(tok))) {
      for (const rawClause of msg.split(/[。！!;；，,\n]+/)) {
        const clause = rawClause.trim();
        if (!clause || clauseNonAuthRe.test(clause)) continue;
        unlockPhraseRe.lastIndex = 0;
        if (unlockPhraseRe.test(clause)) {
          unlockPhraseRe.lastIndex = 0;
          const rem = clause.replace(unlockPhraseRe, " ").trim();
          if (!rem || !clauseNegRe.test(rem)) {
            base.dispatchLocked = false;
            break;
          }
        }
        if (affirmUnlockRe.test(clause) && !clauseNegRe.test(clause)) {
          base.dispatchLocked = false;
          break;
        }
      }
    }

    for (const seg of msg.split(/[\n。；;，,]+/)) {
      let cl = seg.replace(/\s+/g, " ").trim().slice(0, 200);
      if (!cl) continue;
      for (const nd of noDispatchHints) cl = cl.split(nd).join(" ");
      negatedDispatchRe.lastIndex = 0;
      unlockPhraseRe.lastIndex = 0;
      cl = cl.replace(negatedDispatchRe, " ").replace(unlockPhraseRe, " ").replace(/\s+/g, " ").replace(/^[ ，,；;且并]+|[ ，,；;且并]+$/g, "");
      if (cl && constraintMarkerRe.test(cl) && !base.constraints.includes(cl) && base.constraints.length < 24) {
        base.constraints.push(cl);
      }
    }
    return base;
  }

  const EXPLICIT_READONLY_HOLD_RE = /(?:只读(?:检查|查看|审阅|审查|分析|巡检|排查|阅读)?|先别派工|不要派工|暂不派工|先不要派|先不派工|不要直接派|暂不提交|(?:是否|要不要|需不需要)(?:先)?(?:开启|发起|做|进行)?(?:多端)?比稿)/;
  const EXPLICIT_BLUEPRINT_INTENT_RE = /(?:直接生成(?:行动)?(?:方案|蓝图)|直接(?:按此)?拆单|重新生成(?:行动)?(?:方案|蓝图))/;
  const EXPLICIT_DISCUSS_INTENT_RE = /(?:先讨论|先聊聊|讨论一下|探讨一下|只讨论|仅讨论|先对齐方案|帮我评估一下|先分析方案|先比较(?:一下)?(?:方案|思路|架构|做法)|只比较(?:方案|思路|架构|做法)|先对比(?:一下)?(?:方案|思路|架构|做法)|只对比(?:方案|思路|架构|做法))/;
  const EXPLICIT_BAKEOFF_INTENT_RE = /(?:多端比稿|发起比稿|开启比稿|做个比稿|来个比稿|比稿一下|比稿方案|先比稿|多端对比方案)/;
  const CLAUSE_NEGATED_WRITE_RE = /(?:(?:不要|别|勿|禁止|切勿|严禁|不得|无需|不用|不需要|不(?:去|要|能|允许)?)(?:直接|立即|立刻|马上|现在)?(?:修改|改动|改写|改|写|编辑|提交|动|更新|删除|替换|执行|开工|开始|派工)|(?:只|仅)(?:看|查看|检查|审阅|审查|分析|阅读|排查))/;
  const CLAUSE_QUESTION_OR_UNCERTAIN_RE = /(?:是否|能否|能不能|可不可以|要不要|需不需要|有没有必要|值不值得|应不应该|还是|怎么|如何|为什么|如果|假如|假设|要是|若|建议|评估|判断|确认一下|[?？]|(?:吗|呢)[。！!；;，,\s]*$)/;
  const CLAUSE_AFFIRMATIVE_WRITE_RE = /(?:(?:只|仅)(?:修改|改动|改写|改|编辑|更新|替换)|修改|改动|改写|改一下|改成|改为|修复|修一下|新增|添加|补充|重构|实现|编写|写出|写一个|更新|删除|移除|替换|升级|优化|调整|创建|新建|补齐|加上|做个|做一个|开发|落地)/;
  const CLAUSE_INSPECT_ONLY_RE = /(?:检查|查看|看看|看一下|审阅|审查|分析|读一下|阅读|排查|巡检)/;

  function splitClausesPreservingEnd(rawText) {
    const matched = String(rawText || "").match(/[^。！？!?\n；;，,]+[。！？!?\n；;，,]*/g);
    return matched ? matched.map((s) => s.trim()).filter(Boolean) : [];
  }

  function hasAffirmativeWriteIntent(rawText) {
    const text = String(rawText || "").trim();
    if (!text || EXPLICIT_READONLY_HOLD_RE.test(text)) return false;
    const clauses = splitClausesPreservingEnd(text);
    if (clauses.some((c) => CLAUSE_QUESTION_OR_UNCERTAIN_RE.test(c))) return false;
    return clauses.some(
      (c) => !CLAUSE_NEGATED_WRITE_RE.test(c)
        && CLAUSE_AFFIRMATIVE_WRITE_RE.test(c),
    );
  }

  function resolveNaturalComposerRoute(rawText, { explicitMode = "dispatch", isLiveTask = false, activeTask = null } = {}) {
    const text = String(rawText || "").trim();
    if (explicitMode === "discuss" || explicitMode === "bakeoff") return explicitMode;
    if (isLiveTask) return "dispatch";
    const activeDiscId = activeTask?.discussionId || "";
    const isLockedDiscussion = Boolean(
      (activeDiscId && activeTask?.discussionStates?.[activeDiscId]?.dispatchLocked)
      || activeTask?.discussionState?.dispatchLocked,
    );
    if (isLockedDiscussion) return "discuss";
    if (EXPLICIT_READONLY_HOLD_RE.test(text)) return "discuss";
    if (EXPLICIT_BLUEPRINT_INTENT_RE.test(text)) return "dispatch";
    if (EXPLICIT_DISCUSS_INTENT_RE.test(text)) return "discuss";
    if (EXPLICIT_BAKEOFF_INTENT_RE.test(text)) return "bakeoff";
    const clauses = splitClausesPreservingEnd(text);
    const hasQuestion = clauses.some((c) => CLAUSE_QUESTION_OR_UNCERTAIN_RE.test(c));
    if (hasQuestion) return "discuss";
    const hasAffWrite = clauses.some(
      (c) => !CLAUSE_NEGATED_WRITE_RE.test(c)
        && CLAUSE_AFFIRMATIVE_WRITE_RE.test(c),
    );
    const hasNegWrite = clauses.some((c) => CLAUSE_NEGATED_WRITE_RE.test(c));
    const hasInspect = clauses.some((c) => CLAUSE_INSPECT_ONLY_RE.test(c));
    if (!hasAffWrite && (hasNegWrite || hasInspect)) return "discuss";
    const events = Array.isArray(activeTask?.events) ? activeTask.events : [];
    for (let i = events.length - 1; i >= 0; i -= 1) {
      const k = events[i]?.kind;
      if (k === "lead-discuss") return events[i]?.mode === "bakeoff" ? "bakeoff" : "discuss";
      if (k === "action-plan" || k === "routing") break;
    }
    return "dispatch";
  }

  async function retryLeadDiscussCard(task, degradedEv) {
    if (!task || !degradedEv) return;
    if (isReadOnlyTask() || submitting || suggesting) return;
    const evIdx = (task.events || []).indexOf(degradedEv);
    let retryText = sanitizeTurnText(degradedEv.retryPrompt || "", 2400);
    if (!retryText && evIdx > 0) {
      for (let i = evIdx - 1; i >= 0; i -= 1) {
        const prev = task.events[i];
        if (prev?.kind === "user" && typeof prev.text === "string" && prev.text.trim()) {
          retryText = sanitizeTurnText(prev.text, 2400);
          break;
        }
      }
    }
    if (!retryText && Array.isArray(task.draftTurns)) {
      const lastUser = [...task.draftTurns].reverse().find((t) => t && t.role === "user" && t.content);
      if (lastUser) retryText = sanitizeTurnText(lastUser.content, 2400);
    }
    if (!retryText) {
      showToast("未找到可重试的上一条提问", "warn");
      return;
    }

    // Rehydrate draftTurns from persisted events after page reload if empty,
    // and strip the failed rules_fallback assistant turn so it never poisons LLM context.
    if (!Array.isArray(task.draftTurns) || task.draftTurns.length === 0) {
      task.draftTurns = [];
      const limit = evIdx >= 0 ? evIdx : (task.events || []).length;
      for (let i = 0; i < limit; i += 1) {
        const item = task.events[i];
        if (item?.kind === "user" && item.text) {
          task.draftTurns.push({ role: "user", content: sanitizeTurnText(item.text, 2400) });
        } else if (item?.kind === "lead-discuss" && item.reply && item.source !== "rules_fallback") {
          task.draftTurns.push({ role: "assistant", content: sanitizeTurnText(item.reply, 2400) });
        }
      }
      if (!task.draftTurns.length || task.draftTurns[task.draftTurns.length - 1].role !== "user") {
        task.draftTurns.push({ role: "user", content: retryText });
      }
    } else {
      const lastTurn = task.draftTurns[task.draftTurns.length - 1];
      if (lastTurn && lastTurn.role === "assistant" && degradedEv.reply && lastTurn.content === sanitizeTurnText(degradedEv.reply, 2400)) {
        task.draftTurns.pop();
      }
      if (!task.draftTurns.length || task.draftTurns[task.draftTurns.length - 1].role !== "user") {
        task.draftTurns.push({ role: "user", content: retryText });
      }
    }

    const mode = degradedEv.mode === "bakeoff" ? "bakeoff" : "discuss";
    await executeLeadDiscussTurn(task, {
      sentUserText: retryText,
      mode,
      isRetry: true,
      replaceEvent: degradedEv,
      replacesEventId: degradedEv.eventId || "",
    });
  }

  async function executeLeadDiscussTurn(sentTask, opts) {
    const { sentUserText, mode, isRetry = false, replaceEvent = null, replacesEventId = "" } = opts;
    const enabledLeadsTop = dynamicLeadRoles();
    const effectiveLead = currentLeadRole && enabledLeadsTop.includes(currentLeadRole)
      ? currentLeadRole
      : (enabledLeadsTop[0] || "");
    if (!effectiveLead) {
      const msgText = "当前无已启用的主控端（Codex / Antigravity 均已禁用），请先启用主控端后再发起讨论。";
      if (sentTask) sentTask.statusNote = msgText;
      status.textContent = msgText;
      showToast("当前无已启用的主控端", "warn");
      return;
    }
    if (!sentTask.discussionId) {
      sentTask.discussionId = "disc-" + (crypto?.randomUUID ? crypto.randomUUID().slice(0, 12) : String(Date.now()) + "-" + String(sentTask.id || "t").replace(/[^A-Za-z0-9_-]/g, ""));
    }
    const sentTaskId = sentTask.id;
    const sentProjectId = taskOwnerProjectId(sentTask) || activeProjectId;
    const sentTaskRef = (sentTask.kind === "live" || sentTask.liveTaskId) ? resolveTaskRef(sentTask) : "";
    let priorDiscussionState = sentTask.discussionState && typeof sentTask.discussionState === "object"
      ? {
        dispatchLocked: Boolean(sentTask.discussionState.dispatchLocked),
        constraints: Array.isArray(sentTask.discussionState.constraints) ? [...sentTask.discussionState.constraints] : [],
        pinnedGoal: String(sentTask.discussionState.pinnedGoal || ""),
        stateSeq: sentTask.discussionState.stateSeq,
      }
      : null;
    if (!priorDiscussionState) {
      const priorUserTurns = (sentTask.draftTurns || [])
        .filter((t) => t && t.role === "user" && typeof t.content === "string")
        .map((t) => sanitizeTurnText(t.content, 2400))
        .filter(Boolean);
      if (priorUserTurns.length) {
        let folded = null;
        for (const pt of priorUserTurns) folded = foldDiscussionState(folded, pt);
        priorDiscussionState = folded;
      }
    }

    let pushedUserTurn = false;
    if (!isRetry) {
      sentTask.events.push({ kind: "user", text: sentUserText });
      sentTask.draftTurns.push({ role: "user", content: sentUserText });
      pushedUserTurn = true;
      const optimisticFold = foldDiscussionState(priorDiscussionState, sentUserText);
      if (optimisticFold.dispatchLocked || (optimisticFold.constraints?.length || 0) > (priorDiscussionState?.constraints?.length || 0)) {
        applyDiscussionStateToTask(sentTask, {
          dispatchLocked: Boolean(priorDiscussionState?.dispatchLocked || optimisticFold.dispatchLocked),
          constraints: optimisticFold.constraints,
          pinnedGoal: optimisticFold.pinnedGoal,
        }, { discussionId: sentTask.discussionId, optimistic: true });
      }
    }

    const normalizedTurns = (sentTask.draftTurns || [])
      .map((t) => ({ role: t.role, content: sanitizeTurnText(t.content, 2400) }))
      .filter((t) => t.content);
    const pinnedTurnRe = /要求|约束|禁止|必须|保留|严禁|不得|不能|不要|仅限|只允许|别派工|不派工|先不要派|先别派|暂不派工|暂不提交|只比较|只对比|先比较|先对比|仅讨论|只讨论|只分析|可以派工|开始派工|发起派工|按此派工|确认派工|批准派工|进入派工|正式派工|可以比稿|开始比稿|发起比稿|确认比稿|正式比稿|确认执行|立即执行|可以开始|定稿派工|解除暂不派工|取消暂不派工|去掉暂不派工限制|(?:确认|按|就按)\s*方案\s*[A-Za-z0-9]+.*?(?:推进|执行|派工|比稿)/;
    let context = [];
    if (normalizedTurns.length <= 12) {
      context = [...normalizedTurns];
    } else {
      const firstTurn = normalizedTurns[0];
      const middleTurns = normalizedTurns.slice(1, -10);
      const pinnedMiddle = [];
      const seenMid = new Set([firstTurn.content]);
      for (const t of middleTurns) {
        if (t.role === "user" && pinnedTurnRe.test(t.content) && !seenMid.has(t.content)) {
          seenMid.add(t.content);
          pinnedMiddle.push(t);
        }
      }
      const pinnedSlice = pinnedMiddle.slice(0, 5);
      const tailBudget = Math.max(2, 12 - 1 - pinnedSlice.length);
      const tailSlice = normalizedTurns.slice(1).slice(-tailBudget);
      context = [firstTurn, ...pinnedSlice, ...tailSlice];
    }
    while (context.length > 2 && new TextEncoder().encode(JSON.stringify({ messages: context })).length > 28672) {
      const dropAsst = context.findIndex((t, idx) => idx > 0 && idx < context.length - 1 && t.role === "assistant" && !pinnedTurnRe.test(t.content));
      if (dropAsst > 0) {
        context.splice(dropAsst, 1);
        continue;
      }
      const dropUser = context.findIndex((t, idx) => idx > 0 && idx < context.length - 1 && !pinnedTurnRe.test(t.content));
      context.splice(dropUser > 0 ? dropUser : 1, 1);
    }
    while (context.length > 1 && new TextEncoder().encode(JSON.stringify({ messages: context })).length > 28672) {
      context.splice(1, 1);
    }

    suggesting = true;
    draftControls();
    const initialStatus = mode === "bakeoff" ? "主控正在规划多端比稿…" : "主控正在思考讨论…";
    sentTask.statusNote = initialStatus;
    if (isCurrentlyViewing(sentProjectId, sentTaskId, sentTaskRef)) {
      status.textContent = initialStatus;
    }

    const streamAbort = new AbortController();
    const streamId = `stream-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
    const streamEv = {
      kind: "lead-discuss",
      streamId,
      streaming: true,
      streamStatus: `正在连接 ${humanRoleName(effectiveLead)} 主控…`,
      thinking: "",
      reply: "",
      source: "local_cli",
      controllerUsed: effectiveLead,
      leadRole: effectiveLead,
      mode,
      title: "",
      discussionId: sentTask.discussionId || "",
      stateSeq: 0,
      retryPrompt: sentUserText,
      userToggledThinking: false,
      thinkingOpen: true,
      warnings: [],
      onCancel: () => {
        streamAbort.abort("user_cancel");
      },
    };
    const replaceIdx = replaceEvent ? sentTask.events.indexOf(replaceEvent) : -1;
    if (replaceIdx >= 0) {
      sentTask.events.splice(replaceIdx, 1, streamEv);
    } else {
      sentTask.events.push(streamEv);
    }
    if (isCurrentlyViewing(sentProjectId, sentTaskId, sentTaskRef)) {
      renderActiveWorkspace();
    }

    const patchStreamDom = () => {
      if (!isCurrentlyViewing(sentProjectId, sentTaskId, sentTaskRef)) return;
      const liEl = history?.querySelector?.(`li[data-stream-id="${streamId}"]`);
      if (!liEl) return;
      const scrollHost = document.getElementById("workbench-stream");
      const nearBottom = Boolean(scrollHost && (scrollHost.scrollHeight - scrollHost.scrollTop - scrollHost.clientHeight < 120));
      const srcEl = liEl.querySelector(".lead-discuss-source");
      if (srcEl) srcEl.textContent = `本机主控 · ${humanRoleName(streamEv.controllerUsed || currentLeadRole)}`;
      const lblEl = liEl.querySelector(".chat-thought-label");
      if (lblEl) lblEl.textContent = streamEv.streamStatus || "思考中…";
      const thinkEl = liEl.querySelector(".chat-thought-body");
      if (thinkEl) thinkEl.textContent = streamEv.thinking || streamEv.streamStatus || "正在连接主控…";
      const repEl = liEl.querySelector(".lead-discuss-reply");
      if (repEl) repEl.textContent = streamEv.reply || "";
      if (nearBottom && scrollHost) {
        scrollHost.scrollTop = scrollHost.scrollHeight;
      }
    };

    const discussPayload = {
      messages: context,
      mode,
      lead_role: effectiveLead,
      project_id: sentProjectId,
      task_ref: sentTaskRef || undefined,
      discussion_id: sentTask.discussionId,
      replaces_event_id: replacesEventId || undefined,
      discussion_state: priorDiscussionState || undefined,
    };

    let discRes = null;
    let userCancelled = false;
    const streamTimeout = setTimeout(() => streamAbort.abort("timeout"), 125000);
    try {
      const resp = await fetch("/api/lead/discuss/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(discussPayload),
        signal: streamAbort.signal,
      });
      const ctype = String(resp.headers.get("content-type") || "").toLowerCase();
      if (resp.status === 404 || resp.status === 405 || resp.status === 501) {
        discRes = await apiJson("/api/lead/discuss", {
          method: "POST",
          body: discussPayload,
          timeoutMs: 120000,
          signal: streamAbort.signal,
        });
        if (streamAbort.signal.aborted && streamAbort.signal.reason !== "timeout") {
          userCancelled = true;
        }
      } else if (!resp.ok || !ctype.includes("text/event-stream") || !resp.body) {
        let errJson = null;
        try { errJson = await resp.json(); } catch {}
        discRes = { ok: false, status: resp.status, data: errJson };
      } else {
        const reader = resp.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let sseBuf = "";
        let doneData = null;
        let errData = null;
        const processSseBlock = (rawBlock) => {
          if (!rawBlock || !rawBlock.trim()) return;
          let evName = "message";
          const dataLines = [];
          for (const rawLine of rawBlock.split("\n")) {
            const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
            if (line.startsWith(":")) continue;
            if (line.startsWith("event:")) evName = line.slice(6).trim();
            else if (line.startsWith("data:")) {
              const after = line.slice(5);
              dataLines.push(after.startsWith(" ") ? after.slice(1) : after);
            }
          }
          if (!dataLines.length) return;
          let parsedEv = null;
          try { parsedEv = JSON.parse(dataLines.join("\n")); } catch { return; }
          if (evName === "started") {
            if (parsedEv.discussionId) streamEv.discussionId = parsedEv.discussionId;
            if (Number.isInteger(parsedEv.stateSeq) && parsedEv.stateSeq > 0) streamEv.stateSeq = parsedEv.stateSeq;
          } else if (evName === "status") {
            if (parsedEv.controller) streamEv.controllerUsed = parsedEv.controller;
            if (parsedEv.message) {
              streamEv.streamStatus = parsedEv.message;
              sentTask.statusNote = parsedEv.message;
              if (isCurrentlyViewing(sentProjectId, sentTaskId, sentTaskRef)) status.textContent = parsedEv.message;
            }
            patchStreamDom();
          } else if (evName === "thinking_delta") {
            if (parsedEv.controller) streamEv.controllerUsed = parsedEv.controller;
            streamEv.streamStatus = "正在思考…";
            if (typeof parsedEv.delta === "string") streamEv.thinking += parsedEv.delta;
            patchStreamDom();
          } else if (evName === "reply_delta") {
            if (parsedEv.controller) streamEv.controllerUsed = parsedEv.controller;
            streamEv.streamStatus = "正在生成回复…";
            if (typeof parsedEv.delta === "string") streamEv.reply += parsedEv.delta;
            patchStreamDom();
          } else if (evName === "reset") {
            streamEv.thinking = "";
            streamEv.reply = "";
            if (parsedEv.warning) {
              streamEv.streamStatus = parsedEv.warning;
              sentTask.statusNote = parsedEv.warning;
            }
            patchStreamDom();
          } else if (evName === "done") {
            doneData = parsedEv;
          } else if (evName === "error") {
            errData = parsedEv;
          }
        };

        const drainSseBlocks = (flushAll) => {
          const sepRe = /\r?\n\r?\n/;
          let m = sepRe.exec(sseBuf);
          while (m) {
            const rawBlock = sseBuf.slice(0, m.index);
            sseBuf = sseBuf.slice(m.index + m[0].length);
            processSseBlock(rawBlock);
            m = sepRe.exec(sseBuf);
          }
          if (flushAll && sseBuf.trim()) {
            const rem = sseBuf;
            sseBuf = "";
            processSseBlock(rem);
          }
        };

        while (true) {
          const { value, done } = await reader.read();
          if (done) {
            sseBuf += decoder.decode();
            drainSseBlocks(true);
            break;
          }
          sseBuf += decoder.decode(value, { stream: true });
          drainSseBlocks(false);
        }
        if (doneData && doneData.ok) {
          discRes = { ok: true, status: 200, data: doneData };
        } else {
          discRes = { ok: false, status: 500, data: errData || doneData };
        }
      }
    } catch (_err) {
      if (streamAbort.signal.aborted && streamAbort.signal.reason !== "timeout") {
        userCancelled = true;
      }
      discRes = { ok: false, status: 0, data: null };
    } finally {
      clearTimeout(streamTimeout);
    }

    suggesting = false;
    draftControls();
    const stillViewing = isCurrentlyViewing(sentProjectId, sentTaskId, sentTaskRef);
    const placeholderIdx = sentTask.events.indexOf(streamEv);
    const disc = discRes?.data?.discussion;
    if (!userCancelled && discRes?.ok && disc && typeof disc.reply === "string") {
      const evtId = discRes.data?.event?.id;
      const evScope = sentTaskRef || sentTask.id;
      const alreadyRendered = Boolean(evtId && seenChatEventIds.has(`${sentTask.id}::${evScope}::${evtId}`));
      markPostEventSeen(discRes.data?.event);
      if (evtId) {
        seenChatEventIds.add(`${sentTask.id}::${evScope}::${evtId}`);
      }
      sentTask.draftTurns.push({ role: "assistant", content: sanitizeTurnText(disc.reply, 2400) });
      const incomingDiscState = (disc.discussionState && typeof disc.discussionState === "object")
        ? disc.discussionState
        : foldDiscussionState(priorDiscussionState, sentUserText);
      const responseStateSeq = Number.isInteger(incomingDiscState.stateSeq) && incomingDiscState.stateSeq > 0
        ? incomingDiscState.stateSeq
        : 0;
      const appliedDiscState = applyDiscussionStateToTask(sentTask, incomingDiscState, {
        discussionId: incomingDiscState.discussionId || sentTask.discussionId,
        stateSeq: responseStateSeq,
        eventSeq: Number.isInteger(discRes.data?.event?.seq) ? discRes.data.event.seq : 0,
      }) || incomingDiscState;
      const latestAppliedSeq = Number.isInteger(appliedDiscState.stateSeq) ? appliedDiscState.stateSeq : 0;
      const isStaleResponse = Boolean(responseStateSeq > 0 && latestAppliedSeq > responseStateSeq);
      const cardBlocked = Boolean(appliedDiscState.dispatchLocked || incomingDiscState.dispatchLocked || isStaleResponse);
      if (sentTask.title === "新任务" && disc.title) sentTask.title = disc.title;
      if (alreadyRendered) {
        if (placeholderIdx >= 0) sentTask.events.splice(placeholderIdx, 1);
      } else {
        const planRoles = disc.dispatchDraft?.plan && typeof disc.dispatchDraft.plan === "object"
          ? Object.keys(disc.dispatchDraft.plan).filter((r) => typeof r === "string" && r && r !== disc.leadRole)
          : [];
        const suggested = planRoles.length
          ? planRoles
          : (Array.isArray(disc.suggestedRoles)
            ? disc.suggestedRoles.filter((r) => typeof r === "string" && r && r !== disc.leadRole)
            : []);
        const bakeoffInit = Array.isArray(disc.bakeoffDraft?.participants)
          ? disc.bakeoffDraft.participants.filter((r) => typeof r === "string" && r && r !== disc.leadRole)
          : [];
        const initMode = ((disc.mode || mode) === "bakeoff" && bakeoffInit.length >= 2) ? "bakeoff" : "dispatch";
        const initVisible = initMode === "bakeoff" ? bakeoffInit : suggested;
        const finalEvObj = {
          kind: "lead-discuss",
          eventId: String(evtId || ""),
          reply: disc.reply,
          thinking: typeof disc.thinking === "string" ? disc.thinking : (streamEv.thinking || ""),
          thinkingOpen: Boolean(streamEv.userToggledThinking && streamEv.thinkingOpen),
          retryPrompt: sentUserText,
          source: disc.source || "rules_fallback",
          controllerUsed: disc.controllerUsed || "rules",
          leadRole: disc.bakeoffDraft?.leadRole || disc.leadRole || "codex",
          mode: disc.mode || mode,
          title: disc.title || "",
          discussionId: incomingDiscState.discussionId || appliedDiscState.discussionId || sentTask.discussionId || "",
          stateSeq: responseStateSeq,
          suggestedRoles: suggested,
          selectedRoles: [...initVisible],
          dispatchIntendedRoles: [...suggested],
          bakeoffIntendedRoles: bakeoffInit.length ? [...bakeoffInit] : [...suggested],
          activeRosterMode: initMode,
          userCustomizedRoles: false,
          bakeoffSuggested: Boolean(disc.bakeoffSuggested) && !cardBlocked,
          readyToDispatch: Boolean(disc.readyToDispatch) && !cardBlocked,
          discussionState: { ...incomingDiscState, stateSeq: responseStateSeq },
          warnings: Array.isArray(disc.warnings) ? disc.warnings : [],
          bakeoffDraft: cardBlocked ? null : (disc.bakeoffDraft || null),
          dispatchDraft: cardBlocked ? null : (disc.dispatchDraft || null),
        };
        if (placeholderIdx >= 0) sentTask.events.splice(placeholderIdx, 1, finalEvObj);
        else sentTask.events.push(finalEvObj);
      }
      sentTask.statusNote = disc.readyToDispatch === false
        ? "主控已整理待确认点，请补充目标或约束后再发起派工"
        : mode === "bakeoff"
          ? "已生成多端比稿方案，可调整成员后点击「发起比稿」"
          : "主控已回复，可继续讨论或点击「发起比稿」/「按此派工」";
      renderSidebarTree();
      if (stillViewing) {
        status.textContent = sentTask.statusNote;
        renderActiveWorkspace();
      }
      return;
    }

    // Roll back unanswered user turn on cancel/error (when non-retry) and restore degraded card on retry failure
    if (pushedUserTurn && sentTask.draftTurns.length) {
      const tailTurn = sentTask.draftTurns[sentTask.draftTurns.length - 1];
      if (tailTurn && tailTurn.role === "user" && tailTurn.content === sentUserText) {
        sentTask.draftTurns.pop();
      }
    }
    if (placeholderIdx >= 0) {
      if (isRetry && replaceEvent) sentTask.events.splice(placeholderIdx, 1, replaceEvent);
      else sentTask.events.splice(placeholderIdx, 1);
    }
    sentTask.statusNote = userCancelled
      ? "已停止本次主控生成。"
      : (discRes?.data?.error || "主控讨论请求失败，请稍后重试。");
    if (stillViewing) {
      status.textContent = sentTask.statusNote;
      renderActiveWorkspace();
    }
  }

  async function handleChatSend() {
    if (isReadOnlyTask()) return;
    if (submitting || suggesting) return;
    const rawText = message.value.trim();
    if (!rawText) { message.focus(); return; }

    const activeTaskBeforeSend = findActiveTask();
    const isLiveBeforeSend = Boolean(
      activeTaskBeforeSend
      && (activeTaskBeforeSend.kind === "live" || activeTaskBeforeSend.liveTaskId)
      && resolveTaskRef(activeTaskBeforeSend),
    );
    const mode = resolveNaturalComposerRoute(rawText, {
      explicitMode: composerModeSelect?.value || "dispatch",
      isLiveTask: isLiveBeforeSend,
      activeTask: activeTaskBeforeSend,
    });
    if (mode === "discuss" || mode === "bakeoff") {
      if (!dynamicLeadRoles().length) {
        const msgText = "当前无已启用的主控端（Codex / Antigravity 均已禁用），请先启用主控端后再发起讨论。";
        status.textContent = msgText;
        showToast("当前无已启用的主控端", "warn");
        return;
      }
      let discTask = findActiveTask();
      const prevStaleId = !discTask ? activeTaskId : "";
      if (!discTask) {
        if (prevStaleId) taskDraftInputs.delete(prevStaleId);
        discTask = createTaskInProject(activeProjectId);
        if (!discTask) return;
      }
      if (discTask.kind === "draft" && !discTask.liveTaskId) {
        discTask.pendingStrict = false;
        if (discTask.status === "approval") discTask.status = "draft";
        for (const ev of (discTask.events || [])) {
          if (ev?.kind === "action-plan") ev.superseded = true;
        }
      }
      const sentUserText = sanitizeTurnText(rawText, 2400);
      if (!sentUserText) { message.focus(); return; }
      if (message.value.trim() === rawText) {
        message.value = "";
        taskDraftInputs.delete(discTask.id);
      }
      await executeLeadDiscussTurn(discTask, { sentUserText, mode });
      return;
    }

    let targetTask = findActiveTask();
    const liveTaskRef = (targetTask?.kind === "live" || targetTask?.liveTaskId)
      ? resolveTaskRef(targetTask)
      : "";
    if ((targetTask?.kind === "live" || targetTask?.liveTaskId) && liveTaskRef) {
      const sentTask = targetTask;
      const sentTaskId = sentTask.id;
      const sentTaskRef = liveTaskRef;
      const sentProjectId = taskOwnerProjectId(sentTask) || activeProjectId;
      const sentText = rawText;
      // Let the server perform authoritative longest-prefix @mention resolution (handles multi-word "@Kimi Code" & CJK "@codex请检查").
      const followupRes = await apiJson(`/api/tasks/${encodeURIComponent(sentTaskRef)}/messages`, {
        method: "POST",
        body: {
          project_id: sentProjectId,
          sender_role: "user",
          msg_kind: "user_followup",
          body: sentText,
        },
      });
      const stillViewing = isCurrentlyViewing(sentProjectId, sentTaskId, sentTaskRef);
      if (followupRes.ok) {
        if (stillViewing && message.value.trim() === sentText) {
          message.value = "";
        }
        if ((taskDraftInputs.get(sentTaskId) || "").trim() === sentText) {
          taskDraftInputs.delete(sentTaskId);
        }
        const saved = followupRes.data?.message || followupRes.data;
        const evtId = followupRes.data?.event?.id;
        const alreadyRendered = Boolean(evtId && seenChatEventIds.has(`${sentTask.id}::${sentTaskRef}::${evtId}`));
        if (!alreadyRendered) {
          if (saved) {
            ingestChatRecord(sentTask, saved);
          } else {
            sentTask.events.push({
              kind: "user",
              text: sentText,
              localNote: true,
              deliveryState: "local_note",
              deliveryReason: "local_workbench_note",
            });
          }
        }
        if (saved && (saved.messageId ?? saved.id) !== undefined && (saved.messageId ?? saved.id) !== null) {
          seenPostEventIds.add("msg:" + String(saved.messageId ?? saved.id));
        }
        markPostEventSeen(followupRes.data?.event);
        const receiptInfo = formatDeliveryReceipt({
          recipientRole: saved?.recipientRole || "",
          deliveryState: saved?.deliveryState || "local_note",
          deliveryReason: saved?.deliveryReason || "",
          localNote: (saved?.deliveryState || "local_note") === "local_note",
        });
        sentTask.statusNote = receiptInfo ? receiptInfo.text : "已保存为本地备注（未派发宿主）";
        if (stillViewing) {
          status.textContent = sentTask.statusNote;
          renderActiveWorkspace();
        }
        return;
      }
      if (!followupRes.unavailable) {
        sentTask.statusNote = "本地备注保存失败，请稍后重试。";
        if (stillViewing) status.textContent = sentTask.statusNote;
        return;
      }
      if (!stillViewing) return;
      if (!dynamicLeadRoles().length) {
        status.textContent = "当前无已启用的主控端（Codex / Antigravity 均已禁用），请先启用主控端后再试。";
        showToast("当前无已启用的主控端", "warn");
        return;
      }
      // If /api/tasks/<ref>/messages is not wired yet, start an isolated draft task as before.
      taskDraftInputs.delete(sentTaskId);
      if (message.value.trim() === sentText) message.value = "";
      const fallbackDraft = createTaskInProject(sentProjectId);
      if (!fallbackDraft) return;
      targetTask = fallbackDraft;
    } else if (!targetTask) {
      if (!dynamicLeadRoles().length) {
        status.textContent = "当前无已启用的主控端（Codex / Antigravity 均已禁用），请先启用主控端后再试。";
        showToast("当前无已启用的主控端", "warn");
        return;
      }
      targetTask = createTaskInProject(activeProjectId);
      if (!targetTask) return;
    }

    const enabledLeadsForBp = dynamicLeadRoles();
    const effectiveBpLead = currentLeadRole && enabledLeadsForBp.includes(currentLeadRole)
      ? currentLeadRole
      : (enabledLeadsForBp[0] || "");
    if (!effectiveBpLead) {
      status.textContent = "当前无已启用的主控端（Codex / Antigravity 均已禁用），请先启用主控端后再试。";
      showToast("当前无已启用的主控端", "warn");
      return;
    }

    const sentDraftTask = targetTask;
    const sentDraftTaskId = sentDraftTask.id;
    const sentDraftProjectId = taskOwnerProjectId(sentDraftTask) || activeProjectId;
    sentDraftTask.events.push({ kind: "user", text: rawText });
    sentDraftTask.draftTurns.push({ role: "user", content: rawText });
    message.value = "";
    taskDraftInputs.delete(sentDraftTaskId);
    renderActiveWorkspace();

    const context = sentDraftTask.draftTurns.slice(-11);
    while (context.length > 1 && new TextEncoder().encode(JSON.stringify({ messages: context })).length > 32768) {
      context.splice(0, 2);
    }

    suggesting = true;
    draftControls();
    status.textContent = "主控正在思考拆单…";

    const selectedArtifactType = String(composerArtifactTypeSelect?.value || "code").trim().toLowerCase() || "code";
    let composed = null;
    let thinkingSteps = null;
    let plannerHeadline = "";

    if (selectedArtifactType !== "code") {
      const artifactTitleMap = { research: "资料调研", consult: "只读咨询", file: "文件交付", controlled_op: "受控操作" };
      const allRoles = dynamicModeRoles();
      const isRoleReady = (r) => {
        const hostSt = latestOpsCard?.hosts?.[r]?.status || latestOpsCard?.cliRoles?.[r]?.status || "";
        if (hostSt) return hostSt === "ready";
        const catEntry = hostsCatalogById.get(r);
        if (catEntry && typeof catEntry.status === "string" && catEntry.status) return catEntry.status === "ready";
        return true;
      };
      const readyNonLead = allRoles.filter((r) => r !== effectiveBpLead && isRoleReady(r));
      const readyAny = allRoles.filter((r) => isRoleReady(r));
      const fallbackNonLead = allRoles.filter((r) => r !== effectiveBpLead);
      const chosenWorker = readyNonLead[0] || readyAny[0] || fallbackNonLead[0] || effectiveBpLead;
      const nonCodePlan = { [chosenWorker]: rawText };
      if (chosenWorker !== effectiveBpLead) {
        nonCodePlan[effectiveBpLead] = "统筹复核与最终产物验收";
      }
      composed = {
        title: rawText.split(/[\n。！？!?]/)[0].trim().slice(0, 40) || `新建${artifactTitleMap[selectedArtifactType] || "非代码"}任务`,
        scope: rawText,
        plan: nonCodePlan,
        artifactType: selectedArtifactType,
        leadRole: effectiveBpLead,
        projectId: sentDraftProjectId,
      };
      thinkingSteps = [
        `交付类型：${artifactTitleMap[selectedArtifactType] || selectedArtifactType}（无需绑定 Git 仓库）`,
        `主控（${humanRoleName(effectiveBpLead)}）已分配执行角色并按该类型验收标准建单`,
      ];
      plannerHeadline = `已规划「${artifactTitleMap[selectedArtifactType] || selectedArtifactType}」任务`;
    } else {
      const bpRes = await apiJson("/api/lead/blueprint", {
        method: "POST",
        body: {
          prompt: rawText,
          project_id: sentDraftProjectId,
          lead_role: effectiveBpLead,
        },
        timeoutMs: 10000,
      });
      const bp = bpRes.ok && bpRes.data ? (bpRes.data.blueprint || bpRes.data) : null;
      if (bp && bp.blueprintId && bp.plan && typeof bp.plan === "object") {
        for (const ev of (sentDraftTask.events || [])) {
          if (ev?.kind === "action-plan") ev.superseded = true;
        }
        sentDraftTask.blueprint = bp;
        composed = {
          title: cleanText(bp.title, rawText.split(/[\n。！？!?]/)[0].trim().slice(0, 40)),
          scope: String(bp.prompt || rawText || bp.scope).trim(),
          plan: { ...bp.plan },
          exclusivePaths: { ...(bp.exclusivePaths || {}) },
          pathsResolved: Boolean(bp.pathsResolved),
          leadRole: bp.leadRole || currentLeadRole,
          projectId: bp.projectId,
          baseCommit: bp.baseCommit,
          blueprintId: bp.blueprintId,
          revision: bp.revision,
          expectedRevision: bp.revision,
          blueprintDigest: bp.blueprintDigest,
          modelOverrides: { ...(bp.modelOverrides || {}) },
          effortOverrides: { ...(bp.effortOverrides || {}) },
          workflow: {
            complexityTier: bp.complexityTier || "L1",
            strategyId: bp.strategyId || "multi",
            gates: { ...(bp.gates || {}) },
            maxReviewRounds: bp.maxReviewRounds || 2,
          },
        };
        thinkingSteps = [
          `主控（${humanRoleName(bp.leadRole || currentLeadRole)}）已完成勘察，复杂度 ${bp.complexityTier || "L1"}`,
          `已制定 ${Object.keys(bp.plan).length} 方协同分工与四闸门确认节奏`,
        ];
        plannerHeadline = `${humanRoleName(bp.leadRole || currentLeadRole)} 已生成行动方案`;
      }

      if (!composed && bpRes.status !== 404 && bpRes.status !== 501) {
        suggesting = false;
        draftControls();
        const errDetail = typeof bpRes.data?.error === "string" && bpRes.data.error.trim()
          ? bpRes.data.error.trim()
          : (typeof bpRes.data?.code === "string" && bpRes.data.code.trim() ? bpRes.data.code.trim() : "");
        sentDraftTask.statusNote = (bpRes.status >= 400 && bpRes.status < 500 && errDetail)
          ? `蓝图生成受阻：${errDetail}`
          : "蓝图未能登记，草案尚未提交。请检查连接后重试。";
        if (isCurrentlyViewing(sentDraftProjectId, sentDraftTaskId, "")) status.textContent = sentDraftTask.statusNote;
        return;
      }
    }
    if (!composed) {
      const leadRes = await apiJson("/api/lead/plan", {
        method: "POST",
        body: {
          prompt: rawText,
          project_id: sentDraftProjectId,
          previous_plan: sentDraftTask.leadPlan || undefined,
          pinned_roles: [...(sentDraftTask.pinnedRoles || [])],
          messages: context,
        },
        timeoutMs: 10000,
      });

      const lp = leadRes.data?.plan && Array.isArray(leadRes.data.plan.subtasks)
        ? leadRes.data.plan
        : (leadRes.data && Array.isArray(leadRes.data.subtasks) ? leadRes.data : null);
      if (leadRes.ok && lp) {
        sentDraftTask.leadPlan = lp;
        if (Array.isArray(leadRes.data?.events)) {
          const draftScope = resolveTaskRef(sentDraftTask) || sentDraftTask.id;
          for (const ev of leadRes.data.events) {
            markPostEventSeen(ev);
            if (ev?.id) seenChatEventIds.add(`${sentDraftTask.id}::${draftScope}::${ev.id}`);
          }
        }
        const planMap = {};
        const quotaNotes = [];
        for (const sub of lp.subtasks) {
          if (!sub?.role || !sub?.deliverable) continue;
          planMap[sub.role] = sub.deliverable;
          if (sub.quotaNote) {
            quotaNotes.push(`${humanRoleName(sub.role)}：${sub.quotaNote}`);
          }
        }
        composed = {
          title: cleanText(lp.title, rawText.split(/[\n。！？!?]/)[0].trim().slice(0, 40)),
          scope: String(lp.scope || rawText).trim(),
          plan: autoRoutePlan(rawText, planMap),
        };
        thinkingSteps = [
          lp.thinkingSummary || `主控（${lp.plannerUsed || "lead"}）已完成拆单`,
          ...(Array.isArray(lp.warnings) ? lp.warnings : []),
          ...quotaNotes,
        ].filter(Boolean);
        plannerHeadline = `主控已拆解需求并路由至 ${Object.keys(composed.plan).length} 位成员`;
      }
    }

    if (!composed) {
      try {
        const response = await requestSuggestion(context, rawText);
        if (response.ok) {
          const value = await response.json();
          if (value.ok === true && typeof value.title === "string") {
            composed = {
              title: cleanText(value.title, rawText.split(/[\n。！？!?]/)[0].trim().slice(0, 40)),
              scope: (value.scope || rawText).trim(),
              plan: autoRoutePlan(rawText, value.plan),
            };
          }
        }
      } catch (_) {
        // Fallback cleanly when chat endpoint is offline.
      }
    }

    if (!composed) {
      composed = {
        title: rawText.split(/[\n。！？!?]/)[0].trim().slice(0, 40) || "新建协作任务",
        scope: rawText,
        plan: autoRoutePlan(rawText, {}),
      };
    }

    sentDraftTask.draftTurns.push({ role: "assistant", content: `已整理「${composed.title}」分工。` });
    if (sentDraftTask.title === "新任务" || sentDraftTask.leadPlan || sentDraftTask.blueprint) sentDraftTask.title = composed.title;
    sentDraftTask.draft = composed;

    const activeTier = approvalTier || "auto";
    // Blueprint execution always binds to explicit user confirmation ("确认分工") rather than prose adverbs.
    const needsPlanReview = activeTier === "strict" || Boolean(composed.blueprintId);
    const stepsToShow = thinkingSteps && thinkingSteps.length ? thinkingSteps : buildLeadReasoning(rawText, composed.plan);
    const workerCount = Object.keys(composed.plan).length;
    sentDraftTask.events.push({
      kind: "lead-thinking",
      done: true,
      headline: plannerHeadline || `主控已拆解需求并路由至 ${workerCount} 位成员`,
      steps: stepsToShow,
      open: false,
    });

    if (sentDraftTask.blueprint) {
      sentDraftTask.events.push({
        kind: "action-plan",
        blueprint: sentDraftTask.blueprint,
        draft: composed,
      });
    }

    const routingEvent = {
      kind: "routing",
      draft: composed,
      state: needsPlanReview ? "strict-wait" : "submitting",
      subtaskStates: Object.fromEntries(Object.keys(composed.plan).map((id) => [id, "backlog"])),
    };
    sentDraftTask.events.push(routingEvent);
    sentDraftTask._routingEvent = routingEvent;

    suggesting = false;
    draftControls();
    renderSidebarTree();
    if (isCurrentlyViewing(sentDraftProjectId, sentDraftTaskId)) {
      renderActiveWorkspace();
    }

    if (needsPlanReview) {
      sentDraftTask.status = "approval";
      sentDraftTask.pendingStrict = true;
      sentDraftTask.statusNote = activeTier === "strict"
        ? "请核对分工后提交审批"
        : "主控已生成行动方案，可调整分工后点击「确认分工」";
      renderSidebarTree();
      if (isCurrentlyViewing(sentDraftProjectId, sentDraftTaskId)) {
        renderActiveWorkspace();
        if (activeTier === "strict") openApprovalModal("strict-dispatch", composed, sentDraftTask);
      }
      return;
    }

    sentDraftTask.pendingStrict = false;
    await submitDraft(composed, false, sentDraftTask);
  }

  message.addEventListener("keydown", (event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === "Enter" && !event.isComposing && event.keyCode !== 229 && (event.ctrlKey || event.metaKey || !event.shiftKey)) {
      event.preventDefault();
      form.requestSubmit();
    }
  });

  function draftControls() {
    const readonly = isReadOnlyTask();
    message.readOnly = readonly;
    action.disabled = readonly || submitting || suggesting;
    newCopy.disabled = readonly || submitting || suggesting;
    if (composerMentionBtn) composerMentionBtn.disabled = readonly || submitting || suggesting;
    if (composerModeSelect) composerModeSelect.disabled = readonly || submitting || suggesting;
    if (chatBakeoffBtn) chatBakeoffBtn.disabled = submitting || suggesting;
  }

  function syncNewCopyButton() {
    const task = findActiveTask();
    const draft = cloneDraftSnapshot(task?.draft);
    if (task?.archived || !draft?.title || draft?.blueprintId) { newCopy.hidden = true; return; }
    const sourceProjId = task ? (taskOwnerProjectId(task) || activeProjectId) : activeProjectId;
    const dedupeKey = stableDraftKey(sourceProjId, task?.id || "", draft);
    const previous = [...requests.entries()].reverse().find(([, entry]) => entry.dedupeKey === dedupeKey);
    newCopy.hidden = !(previous && ["queued", "committed"].includes(previous[1].state));
  }

  function report(id, value) {
    const request = requests.get(id);
    if (!request) return;
    request.state = value.state;
    request.position = value.state === "queued" && Number.isSafeInteger(value.position) && value.position > 0 ? value.position : null;
    if (typeof value.taskId === "string" && value.taskId) {
      request.taskId = value.taskId;
    }
    request.observedAt = Date.now();
    if (modalStartRequestId === id && ["queued", "committed", "rejected", "expired", "stale", "cancelled"].includes(value.state)) {
      closeApprovalModal();
    }
    const task = request.task;
    if (!task || task.requestId !== id) return;
    syncDraftTaskState(request, value.state, request.position, value.taskId);
    if (value.state === "committed") {
      if (value.taskAccepted === true || value.taskCancelled === true || value.taskFailure) {
        task.status = value.taskAccepted === true ? "done" : (value.taskFailure ? "failed" : "cancelled");
        task.statusNote = value.taskAccepted === true ? "任务已验收，可查看实时记录"
          : (value.taskFailure ? "工单已结束 · 未验收" : "任务已取消");
        task.cards = {};
      }
      if (typeof value.taskRef === "string" && /^TASK-[0-9A-F]{8}$/.test(value.taskRef)) {
        request.taskRef = value.taskRef;
        if (findActiveTask() === task && window.SANYUAN_SAMPLE?.task?.id === value.taskRef) updateSessions();
      }
    }
    if (value.state === "pending" && (!approvalModal || approvalModal.hidden || !approvalModal.classList.contains("is-open"))) {
      openApprovalModal("high-il-pending", null, task || findActiveTask());
    }
    if (["rejected", "expired", "stale", "cancelled"].includes(value.state)) requests.delete(id);

    renderSidebarTree();
    renderActiveWorkspace();
    draftControls();
  }

  async function submitDraft(draftObj, forceNew, targetTask, routingEventArg) {
    if (submitting || suggesting) return;
    const task = targetTask || findActiveTask();
    if (task?.archived) return;
    if (task) task.hostModeError = false;
    if (draftModeHelp) draftModeHelp.hidden = true;
    const rawDraft = draftObj || task?.draft;
    const frozenDraft = cloneDraftSnapshot(rawDraft);
    const sentProjectId = task ? (taskOwnerProjectId(task) || activeProjectId) : activeProjectId;
    const sentTaskId = task?.id || "";
    const viewingAtReturn = () => !task || isCurrentlyViewing(sentProjectId, sentTaskId, resolveTaskRef(task));
    const activeLeadKey = frozenDraft?.leadRole || "codex";
    const isNonCodeDraft = Boolean(frozenDraft?.artifactType && frozenDraft.artifactType !== "code");
    const planCount = Object.keys(frozenDraft?.plan || {}).length;
    if (!frozenDraft?.title || !frozenDraft?.scope || (!isNonCodeDraft && (!frozenDraft?.plan?.[activeLeadKey] || planCount < 2)) || (isNonCodeDraft && planCount < 1)) {
      if (viewingAtReturn()) status.textContent = "请简单说明想要做什么。";
      return;
    }
    const body = JSON.stringify(frozenDraft);
    const dedupeKey = stableDraftKey(sentProjectId, sentTaskId, frozenDraft);
    const previous = forceNew ? null : [...requests.entries()].reverse().find(([, entry]) => entry.dedupeKey === dedupeKey);
    const requestId = previous?.[0] || "start-" + crypto.randomUUID().replaceAll("-", "");
    if (requests.size >= maxTrackedDrafts && !previous) {
      const terminal = [...requests].find(([, entry]) => !outstanding.has(entry.state));
      requests.delete(terminal?.[0] || requests.keys().next().value);
    }
    const routingEvent = routingEventArg || previous?.[1]?.routingEvent || task?._routingEvent || null;
    requests.set(requestId, {
      requestId,
      body,
      dedupeKey,
      state: previous?.[1]?.state || "",
      task,
      draft: frozenDraft,
      blueprintJson: task?.blueprint?.blueprintDigest === frozenDraft.blueprintDigest
        && frozenDraft.blueprintDigest ? JSON.stringify(task.blueprint) : "",
      routingEvent,
      sourceProjectId: sentProjectId,
      sourceTaskId: sentTaskId,
      taskId: previous?.[1]?.taskId || "",
    });
    if (task) {
      task.requestId = requestId;
      task._hasSubmittedDraft = true;
    }
    currentRequest = requestId;
    submitting = true;
    draftControls();
    if (task) task.pendingStrict = false;
    if (task) task.statusNote = forceNew ? "正在再次安排该任务…" : "正在安排执行…";
    if (viewingAtReturn()) status.textContent = task?.statusNote || "";
    try {
      const postHeaders = { "Content-Type": "application/json" };
      const discRef = String(task?.sourceDiscussionId || "").trim();
      const lockScope = String(task?.discussionId || "").trim();
      if (/^[A-Za-z0-9_.:-]{1,64}$/.test(discRef)) {
        postHeaders["X-TeamUp-Discussion-Id"] = discRef;
      }
      if (/^[A-Za-z0-9_.:-]{1,64}$/.test(lockScope) && lockScope !== discRef) {
        postHeaders["X-TeamUp-Discussion-Scope"] = lockScope;
      }
      const discSeq = Number(task?.sourceDiscussionSeq || 0);
      if (Number.isInteger(discSeq) && discSeq > 0 && discRef) {
        postHeaders["X-TeamUp-Discussion-Seq"] = String(discSeq);
      }
      const wirePlan = { ...(frozenDraft.plan || {}) };
      const implicitCodexLead = !frozenDraft.blueprintId && !frozenDraft.leadRole;
      if (implicitCodexLead && !wirePlan.codex) {
        wirePlan.codex = "统筹复核、集成验证与独立终验";
      }
      const wireDraft = {
        title: frozenDraft.title,
        scope: frozenDraft.scope,
        plan: wirePlan,
      };
      if (frozenDraft.baseCommit) wireDraft.baseCommit = frozenDraft.baseCommit;
      if (frozenDraft.leadRole) wireDraft.leadRole = frozenDraft.leadRole;
      else if (implicitCodexLead) wireDraft.leadRole = "codex";
      if (frozenDraft.projectId || sentProjectId && sentProjectId !== "proj-default") {
        wireDraft.projectId = frozenDraft.projectId || sentProjectId;
      }
      if (frozenDraft.taskKind) wireDraft.taskKind = frozenDraft.taskKind;
      if (frozenDraft.artifactType && frozenDraft.artifactType !== "code") {
        wireDraft.artifactType = frozenDraft.artifactType;
      }
      wireDraft.approvalMode = normalizePolicyKey(approvalTier) || "turbo";
      if (frozenDraft.artifactSpec && typeof frozenDraft.artifactSpec === "object") {
        wireDraft.artifactSpec = frozenDraft.artifactSpec;
      }
      if (Array.isArray(frozenDraft.decisions) && frozenDraft.decisions.length) {
        wireDraft.decisions = frozenDraft.decisions;
      }
      if (frozenDraft.exclusivePaths) {
        const ep = { ...frozenDraft.exclusivePaths };
        if (!frozenDraft.blueprintId && !frozenDraft.leadRole && wireDraft.taskKind !== "bakeoff") delete ep.codex;
        if (Object.keys(ep).length) wireDraft.exclusivePaths = ep;
      }
      if (frozenDraft.blueprintId) {
        for (const field of ["projectId", "blueprintId", "revision", "expectedRevision", "blueprintDigest",
                             "leadRole", "modelOverrides", "effortOverrides", "workflow"]) {
          if (frozenDraft[field] !== undefined) wireDraft[field] = frozenDraft[field];
        }
      }
      const response = await fetch("/api/drafts/propose", {
        method: "POST", headers: postHeaders,
        body: JSON.stringify({ request_id: requestId, ...wireDraft }),
        signal: AbortSignal.timeout(10000),
      });
      const value = await response.json();
      if (!response.ok || value.ok !== true) {
        if (response.status >= 400 && response.status < 500 && frozenDraft.blueprintId) {
          restoreBlueprintReview(requests.get(requestId));
        }
        const modeError = {
          cli_execution_unavailable: "所选成员的 CLI 未就绪。请检查执行方式后更新方案。",
          desktop_execution_unavailable: "所选成员的桌面端未连接。请先换绑或切回 CLI，再更新方案。",
          bad_execution_mode: "方案的执行方式需要重新确认。",
        };
        if (task) {
          const det = value.details && typeof value.details === "object" ? value.details : {};
          const cPaths = Array.isArray(det.conflictingPaths) ? det.conflictingPaths.slice(0, 3).join("、") : "";
          const cRefs = Array.isArray(det.conflictingTaskRefs) ? det.conflictingTaskRefs.slice(0, 2).join("、") : "";
          task.hostModeError = Object.hasOwn(modeError, value.code);
          task.statusNote = task.hostModeError ? modeError[value.code]
            : value.code === "active_write_paths_conflict"
              ? `写域与进行中任务冲突（${[cPaths, cRefs].filter(Boolean).join(" / ") || "路径重叠"}），请调整路径。`
            : value.code === "cli_write_paths_overlap"
              ? `同一方案内写域重叠（${cPaths || "路径重复"}），请拆分目录。`
            : value.code === "max_active_tasks_reached"
              ? `并发活跃任务已达上限（${det.activeTaskCount ?? 4}/${det.maxActiveTasks ?? 4}），请等当前任务收尾。`
            : value.code === "desktop_role_busy"
              ? `桌面端 ${humanRoleName(det.busyRole || "")} 已有任务占用（${det.conflictRef || ""}），请调整分工或切回 CLI。`
            : (value.code === "task_paused" || value.code === "unconfirmed_write_lock")
              ? "当前有任务暂停或写锁待核，暂不能起跑。"
            : value.code === "discussion_dispatch_locked"
              ? "当前讨论已锁定暂不派工，请先在讨论中解除限制后再提交。"
            : value.code === "discussion_state_stale"
              ? "讨论已有更新的约束或轮次，请基于最新讨论回复重新发起派工。"
            : value.code === "bakeoff_write_paths_overlap"
              ? "比稿各参与端的提案路径存在重叠，请使用独立路径。"
            : value.code === "invalid_workspace_repo"
              ? "当前项目未绑定有效的 Git 仓库，请先切换或创建已绑定仓库的项目。"
            : value.code === "blueprint_missing_base_commit"
              ? "该蓝图未绑定有效 Git 基线，请重新生成行动方案后再提交。"
            : value.code === "worktree_base_mismatch"
              ? "项目代码 HEAD 已变化，请重新生成行动方案后再提交。"
            : value.code === "blueprint_already_submitted"
              ? "该蓝图已提交，无法重复使用。"
            : value.code === "controller_binding_required" ? "请在人工确认窗切换到草案所选主控。"
            : value.code === "blueprint_revision_conflict" ? "蓝图已有更新，请重新核对后提交。"
            : "暂时没能加入队列，请稍后重试。";
        }
        if (viewingAtReturn()) {
          status.textContent = task?.statusNote || "";
          if (draftModeHelp) draftModeHelp.hidden = !task?.hostModeError;
        }
      } else {
        report(requestId, value);
      }
    } catch (_) {
      if (task) task.statusNote = "网络波动，正在重新确认状态。";
      if (viewingAtReturn()) status.textContent = "网络波动，正在重新确认状态。";
    } finally {
      submitting = false;
      draftControls();
      syncNewCopyButton();
      renderSidebarTree();
      if (task?.pendingStrict && viewingAtReturn()) renderActiveWorkspace();
    }
  }

  function restoreBlueprintReview(entry) {
    const task = entry?.task;
    if (task?.requestId !== entry?.requestId || !entry?.draft?.blueprintId
        || task?.draft?.blueprintDigest !== entry.draft.blueprintDigest) return;
    entry.state = "unsubmitted";
    task.pendingStrict = true;
    task.status = "approval";
    if (entry.routingEvent) entry.routingEvent.state = "strict-wait";
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!isReadOnlyTask()) void handleChatSend();
  });
  newCopy.addEventListener("click", () => {
    const task = findActiveTask();
    if (task?.draft?.blueprintId) return;
    if (task?.sourceDiscussionTaskId) {
      const ownerProj = projects.find((p) => p.id === (taskOwnerProjectId(task) || activeProjectId)) || projects[0];
      const sourceTask = ownerProj?.tasks?.find((t) => t.id === task.sourceDiscussionTaskId) || null;
      if (sourceTask && task.draft) {
        const draftLead = String(task.draft.leadRole || "codex").trim().toLowerCase();
        const planObj = task.draft.plan && typeof task.draft.plan === "object" ? task.draft.plan : {};
        const rerunIntended = [...new Set(
          Object.keys(planObj)
            .map((r) => String(r || "").trim().toLowerCase())
            .filter((r) => r && r !== draftLead)
        )];
        void launchDraftFromDiscussion(sourceTask, task.draft, true, {
          discussionId: task.sourceDiscussionId,
          stateSeq: task.sourceDiscussionSeq,
          leadRole: draftLead,
          dispatchIntendedRoles: task.draft.taskKind === "bakeoff" ? [] : [...rerunIntended],
          bakeoffIntendedRoles: task.draft.taskKind === "bakeoff" ? [...rerunIntended] : [],
        });
        return;
      }
    }
    void submitDraft(task?.draft, true, task);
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
          if (response.ok && value.ok === true) {
            tracked.notFoundCount = 0;
            if (value.state === "submitting" || value.inFlight === true) {
              tracked.state = "submitting";
            } else {
              report(id, value);
            }
          } else if (
            response.status === 404
            && (value.code === "task_draft_not_found" || value.code === "draft_not_found")
            && (tracked.state === "" || tracked.state === "submitting")
          ) {
            tracked.notFoundCount = (tracked.notFoundCount || 0) + 1;
            if (tracked.notFoundCount >= 2) {
              tracked.state = "unsubmitted";
              restoreBlueprintReview(tracked);
              renderSidebarTree();
              if (tracked.task?.pendingStrict && isCurrentlyViewing(tracked.sourceProjectId, tracked.sourceTaskId)) {
                tracked.task.statusNote = "草案未保存，请核对分工后重新提交。";
                renderActiveWorkspace();
              }
            }
          }
        } catch (_) {
          // Retry on next poll without resubmitting.
        }
      }));
    } finally {
      readingDrafts = false;
    }
  }

  let workbenchSyncRunning = false;
  let workbenchSyncPending = false;

  async function syncWorkbench() {
    workbenchSyncPending = true;
    if (workbenchSyncRunning) return;
    workbenchSyncRunning = true;
    try {
      while (workbenchSyncPending) {
        workbenchSyncPending = false;
        await loadProjects();
        const active = findActiveTask();
        await Promise.all([active ? loadTaskMessages(active) : null, loadHostsCatalog(), loadModelsCatalog(), loadHostModes()]);
        if (isQuotaPanelVisible()) void refreshQuotasApi();
      }
    } finally {
      workbenchSyncRunning = false;
    }
  }

  function handleLiveChatEvent(ev, { advanceCursor = false, batchOpsStatus = false } = {}) {
    if (!ev || typeof ev !== "object") return;
    if (advanceCursor && Number.isInteger(ev.seq) && ev.seq > lastEventSeq) {
      lastEventSeq = ev.seq;
    }
    if (ev.kind === "workbench_sync") {
      scheduleSyncWorkbench();
      return;
    }
    if (ev.kind === "approval_decided") {
      const evId = typeof ev.id === "string" && ev.id ? ev.id : "";
      if (evId && seenPostEventIds.has(evId)) return;
      if (evId) seenPostEventIds.add(evId);
      const outcome = String(ev.meta?.outcome || "").toLowerCase();
      const approved = outcome === "approved" || outcome === "used";
      const replyText = String(ev.text || "").trim() || (approved ? "人工审批已通过" : "人工审批未通过");
      const approvalKind = String(ev.meta?.approvalKind || "");
      showToast(replyText, approved ? "ok" : "warn");
      if (batchOpsStatus) pendingOpsStatusRefresh = true;
      else void loadOpsStatus();
      void loadPendingDrafts();
      if (approvalKind === "provider_switch") void refreshQuotasApi(false);
      if (approvalKind === "switch_lead" || approvalKind === "policy") void syncWorkbench();
      const evTid = typeof ev.taskId === "string" ? ev.taskId : "";
      const evPid = typeof ev.projectId === "string" ? ev.projectId : "";
      let target = (evTid && evTid !== "TASK-00000000")
        ? (findTaskByRef(evTid, evPid) || findTaskByRef(evTid))
        : null;
      if (!target) {
        const isGlobalApproval = ["policy", "switch_lead", "provider_switch", "rebind_session"].includes(approvalKind);
        const active = findActiveTask();
        if ((isGlobalApproval || activeLiveTaskRefs.size <= 1) && active && !active.archived
            && (!evPid || taskOwnerProjectId(active) === evPid)) {
          target = active;
        }
      }
      if (target && !target.archived && Array.isArray(target.events)) {
        if (!evId || !target.events.some((e) => e._approvalEventId === evId)) {
          target.events.push({
            kind: "lead-summary",
            actionKind: "approval-receipt",
            _approvalEventId: evId,
            approved,
            statusLabel: String(ev.meta?.outcomeLabel || (approved ? "已批准" : "已拒绝")),
            text: replyText,
          });
          if (activeView === "task" && findActiveTask() === target) {
            renderActiveWorkspace();
          }
        }
      }
      return;
    }
    if (ev.kind === "user_followup" && ev.meta?.source === "cli_agent") return;
    const evTaskId = typeof ev.taskId === "string" ? ev.taskId : "";
    const evProjectId = typeof ev.projectId === "string" ? ev.projectId : "";
    if (ev.meta?.subkind === "lead_discuss_state" && evTaskId === "TASK-00000000") {
      applyDiscussionSnapshots([{ ...ev.meta, projectId: evProjectId, taskId: "" }]);
      return;
    }
    if (ev.meta?.subkind === "lead_discuss_deleted" && evTaskId === "TASK-00000000") {
      const delDiscId = String(ev.meta?.discussionId || "").trim();
      if (delDiscId) {
        markDraftDiscussionDeleted(evProjectId, delDiscId);
        const proj = evProjectId ? projects.find((p) => p.id === evProjectId) : null;
        if (proj) {
          const beforeLen = proj.tasks.length;
          proj.tasks = proj.tasks.filter((t) => !(t.kind === "draft" && t.discussionId === delDiscId));
          if (proj.tasks.length !== beforeLen) renderSidebarTree();
        }
      }
      return;
    }
    if (ev.meta?.subkind === "lead_discuss" && evTaskId === "TASK-00000000") {
      const evDiscId = String(ev.meta?.discussionId || ev.meta?.discussionState?.discussionId || "").trim();
      const proj = evProjectId ? projects.find((p) => p.id === evProjectId) : null;
      if (!proj || !evDiscId || isDraftDiscussionDeleted(evProjectId, evDiscId)) return;
      let draftTask = proj.tasks.find((t) => t.discussionId === evDiscId) || null;
      let createdDraft = false;
      if (!draftTask) {
        draftTask = buildDraftTask(proj.id);
        draftTask.id = "draft-" + evDiscId;
        draftTask.discussionId = evDiscId;
        draftTask.originProjectId = proj.id;
        draftTask.title = cleanText(ev.meta?.title, "新任务");
        if (ev.ts) {
          draftTask.createdAt = ev.ts;
          draftTask.lastActivityAt = ev.ts;
        }
        proj.tasks.unshift(draftTask);
        createdDraft = true;
      } else if (ev.ts && parseActivityTs(ev.ts) > parseActivityTs(draftTask.lastActivityAt)) {
        draftTask.lastActivityAt = ev.ts;
      }
      const prevTitle = draftTask.title;
      const changed = ingestChatRecord(draftTask, ev);
      if (createdDraft || draftTask.title !== prevTitle) {
        renderSidebarTree();
      }
      if (changed && activeView === "task" && findActiveTask() === draftTask) {
        renderActiveWorkspace();
      }
      return;
    }
    let targetTask = null;
    if (evTaskId) {
      if (evProjectId) {
        targetTask = findTaskByRef(evTaskId, evProjectId);
        if (!targetTask) {
          const candidate = findTaskByRef(evTaskId);
          const candOwner = candidate ? authoritativeTaskProjectId(candidate, getEffectiveSnapshot(candidate).snapshot) : "";
          if (candidate && (!candOwner || candOwner === evProjectId)) targetTask = candidate;
        }
      } else {
        targetTask = findTaskByRef(evTaskId);
      }
    }
    if (!targetTask && !evTaskId) {
      const proj = evProjectId ? projects.find((p) => p.id === evProjectId) : findActiveProject();
      targetTask = proj?.tasks.find((t) => t.kind === "live") || null;
    }
    if (!targetTask) return;
    if (evProjectId && targetTask.kind !== "live") {
      const ownerId = taskOwnerProjectId(targetTask);
      if (ownerId && ownerId !== evProjectId) return;
    }
    const evKindCheck = ev.kind || ev.msg_kind || "";
    const evMetaCheck = ev.meta && typeof ev.meta === "object" ? ev.meta : {};
    if (evKindCheck === "artifact_accepted") {
      if (!evTaskId || resolveTaskRef(targetTask) !== evTaskId) return;
      clearDismissedAutoModalsForTask(evTaskId);
      const markAcceptedLocal = (snap) => {
        if (!snap?.task) return;
        snap.task.status = "accepted";
        snap.task.collectReady = false;
        snap.task.stage = { ...(snap.task.stage || {}), label: "已验收", phase: "accepted" };
        snap.task.finalApproval = { ...(snap.task.finalApproval || {}), state: "approved" };
        snap.task.historyVerification = {
          ...(snap.task.historyVerification || {}),
          historicalAccepted: true,
          current: snap.task.historyVerification?.current === "needs_verification" ? "needs_verification" : "accepted",
        };
      };
      if (!applyLiveTerminal(targetTask, "accepted", "已验收")) {
        targetTask.status = "done";
        targetTask.confirmedTerminal = "done";
        targetTask.acceptanceState = "accepted_verified";
        targetTask.statusNote = "已验收";
      }
      const hS = historicalSnapshots.get(evTaskId);
      const lS = liveSnapshots.get(evTaskId);
      const pS = window.SANYUAN_SAMPLE?.task?.id === evTaskId ? window.SANYUAN_SAMPLE : null;
      markAcceptedLocal(hS);
      markAcceptedLocal(lS);
      markAcceptedLocal(pS);
      const seedSnap = hS || lS || pS;
      if (seedSnap) {
        if (!historicalSnapshots.has(evTaskId)) {
          cacheHistoricalSnapshot(evTaskId, seedSnap);
        }
        if (seedSnap?.task?.dispatchPool?.mode === "dynamic_pool") {
          syncDynamicPoolChatEvents(targetTask, seedSnap, seedSnap.task.dispatchPool, classifyTaskAcceptance(seedSnap));
        }
      }
      activeLiveTaskRefs.delete(evTaskId);
      liveSnapshots.delete(evTaskId);
      globalPendingApprovals = Array.isArray(globalPendingApprovals)
        ? globalPendingApprovals.filter((item) => item?.taskRef !== evTaskId)
        : [];
      if (modalFinalTaskRef && modalFinalTaskRef === evTaskId) {
        closeApprovalModal();
      }
      renderSidebarTree();
      if (activeView === "task" && findActiveTask() === targetTask) {
        renderActiveWorkspace();
      }
      void loadHistoricalSnapshot(targetTask, { allowPrimary: true });
      void loadTaskConclusions(targetTask);
      void refreshStageCacheMeter();
      return;
    }
    if (ingestChatRecord(targetTask, ev) && activeView === "task" && findActiveTask() === targetTask) {
      renderActiveWorkspace();
    }
    const evTextLen = String(ev.text ?? ev.body ?? "").length;
    const evMsgId = evMetaCheck.messageId ?? evMetaCheck.msgId ?? null;
    if (evKindCheck === "controlled_op_readback" || evKindCheck === "readback_recorded") {
      const rbCid = String(evMetaCheck.cardId || "").trim();
      const rbAtt = Number(evMetaCheck.attempt || 0);
      const rbRevEv = Number(evMetaCheck.readbackRev || 0);
      if (rbCid && rbAtt > 0 && rbRevEv > 0) {
        const gk = `${rbCid}:${rbAtt}`;
        const synthGrant = {
          cardId: rbCid,
          attempt: rbAtt,
          dispatchId: String(evMetaCheck.dispatchId || ""),
          readbackState: String(evMetaCheck.readbackState || ""),
          readbackVerified: evMetaCheck.readbackVerified === true,
          readbackRev: rbRevEv,
          used: false,
          recordedAt: String(ev.ts || ""),
        };
        const sm = { [gk]: synthGrant };
        targetTask._readbackGrants = mergeReadbackGrantsByRev([], targetTask._readbackGrants, sm);
        if (evTaskId) {
          const hS = historicalSnapshots.get(evTaskId);
          if (hS?.task) hS.task.readbackGrants = mergeReadbackGrantsByRev([], hS.task.readbackGrants, sm);
          const lS = liveSnapshots.get(evTaskId);
          if (lS?.task) lS.task.readbackGrants = mergeReadbackGrantsByRev([], lS.task.readbackGrants, sm);
          if (window.SANYUAN_SAMPLE?.task?.id === evTaskId) {
            window.SANYUAN_SAMPLE.task.readbackGrants = mergeReadbackGrantsByRev([], window.SANYUAN_SAMPLE.task.readbackGrants, sm);
          }
        }
      }
      void loadTaskConclusions(targetTask);
    }
    if ((evKindCheck === "user_followup" || evKindCheck === "user") && !ev._replayed
        && (evMetaCheck.truncated === true || evTextLen >= 400)) {
      const rewindTo = Number.isInteger(evMsgId) && evMsgId > 0
        ? Math.min(targetTask.messageCursor || 0, evMsgId - 1)
        : 0;
      targetTask.messageCursor = Math.max(0, rewindTo);
      void loadTaskMessages(targetTask);
    }
  }

  function stopEventTimers() {
    if (eventPollTimer) { window.clearTimeout(eventPollTimer); eventPollTimer = null; }
    if (eventReconnectTimer) { window.clearTimeout(eventReconnectTimer); eventReconnectTimer = null; }
    if (workbenchSyncDebounceTimer) { window.clearTimeout(workbenchSyncDebounceTimer); workbenchSyncDebounceTimer = null; }
  }

  const SSE_RECOVERY_BACKOFF_MS = [3000, 6000, 12000, 20000];
  let sseRecoveryBackoffIndex = 0;
  let lastSseActivityAt = Date.now();
  let sseConnectStartedAt = 0;
  let sseOpenedAt = 0;
  let sseFastReconnectUsed = false;
  let workbenchSyncDebounceTimer = null;
  let sseWatchdogTimer = null;

  function noteSseActivity() {
    lastSseActivityAt = Date.now();
  }

  function nextSseRecoveryBackoffMs() {
    const delay = SSE_RECOVERY_BACKOFF_MS[Math.min(sseRecoveryBackoffIndex, SSE_RECOVERY_BACKOFF_MS.length - 1)];
    sseRecoveryBackoffIndex = Math.min(sseRecoveryBackoffIndex + 1, SSE_RECOVERY_BACKOFF_MS.length - 1);
    return delay;
  }

  function scheduleSyncWorkbench() {
    if (workbenchSyncDebounceTimer) window.clearTimeout(workbenchSyncDebounceTimer);
    workbenchSyncDebounceTimer = window.setTimeout(() => {
      workbenchSyncDebounceTimer = null;
      if (remoteSessionActive && !remoteSessionAuthenticated) return;
      void syncWorkbench();
    }, 250);
  }

  function handleSseForegroundResume() {
    if (eventsMode === "disabled" || !bootAuthVerified) return;
    if (remoteSessionActive && !remoteSessionAuthenticated) return;
    const idleTooLong = Date.now() - lastSseActivityAt > 35000;
    if (eventsMode !== "sse" || !isEventStreamAlive() || idleTooLong) {
      connectEventStream();
      scheduleSyncWorkbench();
    }
  }

  if (typeof window.setInterval === "function") {
    sseWatchdogTimer = window.setInterval(() => {
      if (eventsMode === "disabled" || !bootAuthVerified) return;
      if (remoteSessionActive && !remoteSessionAuthenticated) return;
      if (eventsMode === "sse" && !document.hidden && Date.now() - lastSseActivityAt > 45000) {
        connectEventStream();
      }
    }, 15000);
  }
  if (typeof document.addEventListener === "function") {
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) return;
      handleSseForegroundResume();
    });
  }
  if (typeof window.addEventListener === "function") {
    window.addEventListener("online", () => {
      handleSseForegroundResume();
    });
  }

  function deliverSseEvent(ev) {
    handleLiveChatEvent(ev, { advanceCursor: true });
  }

  function flushSseWatermark(expectedGen) {
    const syncGen = (typeof expectedGen === "number") ? expectedGen : eventStreamGen;
    if (syncGen !== eventStreamGen) return null;
    if (!sseGate || typeof sseGate.commitHistoryWatermark !== "function") return null;
    const result = sseGate.commitHistoryWatermark(lastEventSeq, deliverSseEvent);
    if (result && Number.isInteger(result.watermark) && result.watermark > lastEventSeq) {
      lastEventSeq = result.watermark;
    }
    if (result?.overflow === true && eventsMode !== "disabled" && !sseOverflowResyncInFlight) {
      sseOverflowResyncInFlight = true;
      // Re-enter buffering mode BEFORE starting overflow recovery so live SSE events
      // arriving mid-recovery cannot deliver out-of-order or advance the history cursor.
      if (typeof sseGate.beginSync === "function") {
        sseGate.beginSync();
      }
      try {
        void pollEventsOnce(syncGen, {
          startCursor: lastEventSeq,
          commitWatermarkOnComplete: true,
          isOverflowRecovery: true,
        })
          .catch(() => ({ ok: false, incompletePagination: true, reachedCursor: lastEventSeq }))
          .finally(() => {
            if (syncGen === eventStreamGen) sseOverflowResyncInFlight = false;
          });
        void syncWorkbench();
      } catch (_) {
        sseOverflowResyncInFlight = false;
      }
    }
    return result;
  }

  function applyDiscussionSnapshots(states) {
    if (!Array.isArray(states)) return;
    let activeChanged = false;
    for (const ds of states) {
      if (!ds?.discussionState || !ds.projectId || !ds.discussionId) continue;
      const target = ds.taskId
        ? (findTaskByRef(ds.taskId, ds.projectId) || findTaskByRef(ds.taskId))
        : projects.find((p) => p.id === ds.projectId)?.tasks.find((task) => task.discussionId === ds.discussionId);
      if (target) {
        applyDiscussionStateToTask(target, ds.discussionState, {
          discussionId: ds.discussionId,
          stateSeq: ds.stateSeq,
        });
        activeChanged ||= target === findActiveTask();
      }
    }
    if (activeChanged && activeView === "task") renderActiveWorkspace();
  }

  async function pollEventsOnce(expectedGen, opts = {}) {
    if (eventsMode === "disabled") {
      return { ok: false, incompletePagination: false, reachedCursor: lastEventSeq };
    }
    const pollGen = (typeof expectedGen === "number") ? expectedGen : eventStreamGen;
    if ((remoteSessionActive && !remoteSessionAuthenticated) || pollGen !== eventStreamGen) {
      return { ok: false, incompletePagination: false, reachedCursor: lastEventSeq };
    }
    const commitWatermarkOnComplete = opts?.commitWatermarkOnComplete === true;
    let historyCursor = Number.isInteger(opts?.startCursor) ? opts.startCursor : lastEventSeq;
    let pages = 0;
    let incompletePagination = false;
    let fetchFailed = false;
    try {
      while (pages < 20 && eventsMode !== "disabled") {
        pages += 1;
        const prevCursor = historyCursor;
        const res = await apiJson("/api/events?since=" + encodeURIComponent(String(historyCursor)));
        if ((remoteSessionActive && !remoteSessionAuthenticated) || pollGen !== eventStreamGen) {
          return { ok: false, incompletePagination: false, reachedCursor: historyCursor };
        }
        if (res.unavailable && !res.networkError) {
          fetchFailed = true;
          break;
        }
        if (!res.ok || !res.data) {
          fetchFailed = true;
          break;
        }
        if (res.data.serverEpoch && syncServerEpoch(res.data.serverEpoch)) {
          if (pollGen !== eventStreamGen) {
            return { ok: false, incompletePagination: false, reachedCursor: historyCursor };
          }
          if (isEventStreamAlive()) {
            return { ok: false, incompletePagination: false, reachedCursor: lastEventSeq };
          }
          if (eventSource) {
            connectEventStream();
            return { ok: false, incompletePagination: false, reachedCursor: lastEventSeq };
          }
          historyCursor = lastEventSeq;
          continue;
        }
        if (pollGen !== eventStreamGen) {
          return { ok: false, incompletePagination: false, reachedCursor: historyCursor };
        }
        const latestSeqRaw = res.data.latestSeq ?? res.data.latest_seq;
        if (Number.isInteger(latestSeqRaw) && latestSeqRaw < historyCursor) {
          lastEventSeq = 0;
          historyCursor = 0;
          seenPostEventIds.clear();
          if (typeof sseGate !== "undefined" && sseGate && typeof sseGate.resetForEpochChange === "function") {
            sseGate.resetForEpochChange();
          }
          const active = findActiveTask();
          if (active && active.kind === "live") void loadTaskMessages(active);
          if (isEventStreamAlive()) {
            connectEventStream();
            return { ok: false, incompletePagination: false, reachedCursor: 0 };
          }
          continue;
        }
        const list = Array.isArray(res.data.events) ? res.data.events : Array.isArray(res.data) ? res.data : [];
        let maxDeliveredSeqInPage = 0;
        for (const ev of list) {
          if (Number.isInteger(ev?.seq) && ev.seq > maxDeliveredSeqInPage) maxDeliveredSeqInPage = ev.seq;
          handleLiveChatEvent(ev, { advanceCursor: true, batchOpsStatus: true });
        }
        if (pollGen !== eventStreamGen) {
          return { ok: false, incompletePagination: false, reachedCursor: historyCursor };
        }
        applyDiscussionSnapshots(res.data.discussionStates);
        if (pollGen !== eventStreamGen) {
          return { ok: false, incompletePagination: false, reachedCursor: historyCursor };
        }
        const hasMore = (res.data.hasMore ?? res.data.has_more) === true;
        const latestSeq = res.data.latestSeq ?? res.data.latest_seq;
        const maxPageSeq = maxDeliveredSeqInPage > 0 ? maxDeliveredSeqInPage : historyCursor;
        let pageCursor = Number.isInteger(res.data.cursor) ? res.data.cursor : maxPageSeq;
        if (maxDeliveredSeqInPage > 0) {
          pageCursor = Math.min(pageCursor, maxDeliveredSeqInPage);
        }
        if (list.length > 0 && pageCursor > historyCursor) {
          historyCursor = pageCursor;
        } else if (maxDeliveredSeqInPage > historyCursor) {
          historyCursor = maxDeliveredSeqInPage;
        }
        if (historyCursor > lastEventSeq) {
          lastEventSeq = historyCursor;
        }
        const fellBehind = res.data.fellBehind ?? res.data.fell_behind;
        if (fellBehind) {
          void syncWorkbench();
        }
        const behindLatest = Number.isInteger(latestSeq) && historyCursor < latestSeq && list.length > 0;
        const needsMore = hasMore || behindLatest;
        if (!needsMore) {
          incompletePagination = false;
          break;
        }
        if (historyCursor <= prevCursor) {
          incompletePagination = true;
          break;
        }
        incompletePagination = true;
      }
    } finally {
      if (pollGen === eventStreamGen) {
        if (pendingOpsStatusRefresh) {
          pendingOpsStatusRefresh = false;
          void loadOpsStatus();
        }
        if (eventsMode === "polling" && !fetchFailed && !incompletePagination) {
          flushSseWatermark(pollGen);
        }
      }
    }
    if ((remoteSessionActive && !remoteSessionAuthenticated) || pollGen !== eventStreamGen) {
      return { ok: false, incompletePagination: false, reachedCursor: historyCursor };
    }
    const completedCleanly = !fetchFailed && !incompletePagination;
    if (completedCleanly) sseRecoveryBackoffIndex = 0;
    if (opts?.isOverflowRecovery === true && completedCleanly) {
      sseOverflowResyncInFlight = false;
    }
    if (commitWatermarkOnComplete && completedCleanly) {
      flushSseWatermark(pollGen);
    }
    if ((remoteSessionActive && !remoteSessionAuthenticated) || pollGen !== eventStreamGen) {
      return { ok: false, incompletePagination: false, reachedCursor: historyCursor };
    }
    if (eventsMode === "polling") {
      const retryDelay = incompletePagination ? 50 : (fetchFailed ? nextSseRecoveryBackoffMs() : 3000);
      eventPollTimer = window.setTimeout(
        () => void pollEventsOnce(
          pollGen,
          incompletePagination ? { startCursor: historyCursor, commitWatermarkOnComplete } : {}
        ),
        retryDelay
      );
    } else if ((incompletePagination || fetchFailed) && eventsMode !== "disabled") {
      const retryDelay = incompletePagination ? 50 : nextSseRecoveryBackoffMs();
      eventPollTimer = window.setTimeout(
        () => {
          if ((remoteSessionActive && !remoteSessionAuthenticated) || pollGen !== eventStreamGen) return;
          if (fetchFailed && !incompletePagination && !isEventStreamAlive() && typeof window.EventSource === "function") {
            connectEventStream();
          } else {
            void pollEventsOnce(pollGen, {
              startCursor: historyCursor,
              commitWatermarkOnComplete,
              isOverflowRecovery: opts?.isOverflowRecovery === true,
            });
          }
        },
        retryDelay
      );
    }
    return { ok: !fetchFailed, incompletePagination, reachedCursor: historyCursor };
  }

  function startPollingFallback() {
    if (eventsMode === "disabled") return;
    if (remoteSessionActive && !remoteSessionAuthenticated) return;
    eventsMode = "polling";
    eventStreamGen += 1;
    renderConnectionBanner();
    stopEventTimers();
    void pollEventsOnce(eventStreamGen);
    const reconnectDelay = 15000 * Math.max(1, sseRecoveryBackoffIndex);
    eventReconnectTimer = window.setTimeout(() => {
      if (remoteSessionActive && !remoteSessionAuthenticated) return;
      if (eventsMode === "polling") connectEventStream();
    }, reconnectDelay);
  }

  function connectEventStream() {
    if (remoteSessionActive && !remoteSessionAuthenticated) return;
    eventStreamGen += 1;
    sseOverflowResyncInFlight = false;
    const syncGen = eventStreamGen;
    if (typeof window.EventSource !== "function" || eventsMode === "disabled") {
      return;
    }
    if (eventSource) {
      try { eventSource.close(); } catch {}
      eventSource = null;
    }
    stopEventTimers();
    sseConnectStartedAt = Date.now();
    sseOpenedAt = 0;
    noteSseActivity();
    if (typeof sseGate !== "undefined" && sseGate && typeof sseGate.beginSync === "function") {
      sseGate.beginSync();
    }
    const url = "/api/events?stream=1" + (lastEventSeq > 0 ? "&since=" + encodeURIComponent(String(lastEventSeq)) : "");
    try {
      const es = new window.EventSource(url);
      eventSource = es;
      es.onopen = () => {
        if (eventSource !== es) return;
        eventsMode = "sse";
        sseOpenedAt = Date.now();
        sseFastReconnectUsed = false;
        sseRecoveryBackoffIndex = 0;
        noteSseActivity();
        if (eventReconnectTimer) { window.clearTimeout(eventReconnectTimer); eventReconnectTimer = null; }
        if (!(typeof sseGate !== "undefined" && sseGate && sseGate.syncing) && eventPollTimer) {
          window.clearTimeout(eventPollTimer);
          eventPollTimer = null;
        }
        renderConnectionBanner();
      };
      const onPayload = (msgEvent) => {
        noteSseActivity();
        try {
          const parsed = JSON.parse(msgEvent.data);
          const deliver = (ev) => handleLiveChatEvent(ev, { advanceCursor: true });
          if (typeof sseGate !== "undefined" && sseGate && typeof sseGate.onSseEvent === "function") {
            sseGate.onSseEvent(parsed, deliver);
          } else {
            deliver(parsed);
          }
        } catch (_) {}
      };
      es.onmessage = onPayload;
      es.addEventListener("keepalive", () => {
        noteSseActivity();
      });
      es.addEventListener("server_epoch", (msgEvent) => {
        noteSseActivity();
        try {
          const parsed = JSON.parse(msgEvent.data);
          if (parsed?.serverEpoch) syncServerEpoch(parsed.serverEpoch);
        } catch (_) {}
      });
      es.addEventListener("discussion_states", (msgEvent) => {
        noteSseActivity();
        try { applyDiscussionSnapshots(JSON.parse(msgEvent.data)); } catch (_) {}
      });
      for (const kind of sseEventKinds) {
        es.addEventListener(kind, onPayload);
      }
      void pollEventsOnce(syncGen, { startCursor: lastEventSeq, commitWatermarkOnComplete: true }).catch(() => {});
      es.onerror = () => {
        if (eventSource !== es) return;
        try { es.close(); } catch {}
        eventSource = null;
        const connectedSince = sseOpenedAt || sseConnectStartedAt;
        if (!sseFastReconnectUsed && connectedSince > 0 && Date.now() - connectedSince > 240000) {
          sseFastReconnectUsed = true;
          if (eventReconnectTimer) { window.clearTimeout(eventReconnectTimer); eventReconnectTimer = null; }
          eventReconnectTimer = window.setTimeout(() => {
            eventReconnectTimer = null;
            if (remoteSessionActive && !remoteSessionAuthenticated) return;
            connectEventStream();
          }, 500);
          renderConnectionBanner();
          return;
        }
        startPollingFallback();
      };
    } catch (_) {
      startPollingFallback();
    }
  }

  let snapshotPollTimer = null;
  let remoteSessionActive = false;
  let remoteSessionAuthenticated = true;
  let remoteAuthEpoch = 0;
  let bootAuthVerified = false;

  function poll() {
    const pollEpoch = remoteAuthEpoch;
    if (remoteSessionActive && !remoteSessionAuthenticated) {
      if (snapshotPollTimer) window.clearTimeout(snapshotPollTimer);
      snapshotPollTimer = null;
      return;
    }
    const script = document.createElement("script");
    const finish = (loaded) => {
      script.remove();
      if (pollEpoch !== remoteAuthEpoch || (remoteSessionActive && !remoteSessionAuthenticated)) return;
      snapshotFetchFailed = !loaded;
      updateSessions(loaded);
      if (loaded) window.dispatchEvent(new Event("teamup:snapshot"));
      applyFilter();
      if (remoteSessionActive && !remoteSessionAuthenticated) {
        snapshotPollTimer = null;
        return;
      }
      void readDraftStatus();
      void loadPendingDrafts();
      if (typeof isQuotaPanelVisible === "function" ? isQuotaPanelVisible() : activeView === "quota") {
        void refreshQuotasApi();
      }
      if (remoteSessionActive && !remoteSessionAuthenticated) {
        snapshotPollTimer = null;
        return;
      }
      if (typeof findActiveTask === "function" && typeof loadTaskMessages === "function") {
        const activeTaskForSync = findActiveTask();
        if (activeTaskForSync) {
          const primaryTaskRef = String(window.SANYUAN_SAMPLE?.task?.id || window.SANYUAN_SAMPLE?.task?.taskRef || "");
          const activeTaskRef = String(activeTaskForSync.taskRef || activeTaskForSync.liveTaskId || activeTaskForSync.id || "");
          const activeTaskStatus = String(activeTaskForSync.status || "").toLowerCase();
          if (activeTaskRef && activeTaskRef !== primaryTaskRef
              && ["executing", "running", "queued", "pending", "waiting", "approval", "verifying", "retrying"].includes(activeTaskStatus)
              && !activeTaskForSync.__pollMessagesLoading) {
            activeTaskForSync.__pollMessagesLoading = true;
            Promise.resolve(loadTaskMessages(activeTaskForSync)).catch(() => {}).finally(() => {
              activeTaskForSync.__pollMessagesLoading = false;
            });
          }
        }
      }
      if (snapshotPollTimer) window.clearTimeout(snapshotPollTimer);
      snapshotPollTimer = window.setTimeout(poll, 8000);
    };
    script.onload = () => finish(true);
    script.onerror = () => finish(false);
    script.src = "/snapshot.js?refresh=" + Date.now();
    document.head.append(script);
  }

  function isMotionReduced() {
    return Boolean(
      v5ReducedMotion
      || reducedMotion?.matches
      || document.body?.classList?.contains?.("v5-reduced-motion")
    );
  }

  function animateV5Directional(el, dir, distance = 12, duration = 210) {
    if (!el || isMotionReduced() || typeof el.animate !== "function") return;
    try {
      el.animate(
        [
          { opacity: 0.2, transform: `translate3d(${Math.round(dir || 1) * distance}px, 0, 0)` },
          { opacity: 1, transform: "translate3d(0, 0, 0)" },
        ],
        { duration, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
      );
    } catch (_) {}
  }

  function ensureV5RailActivePill() {
    if (!railActivePillEl) railActivePillEl = document.getElementById("rail-active-pill");
    if (!railActivePillEl && typeof document.createElement === "function") {
      railActivePillEl = node("div", "", "rail-active-pill");
      railActivePillEl.id = "rail-active-pill";
      railActivePillEl.setAttribute("aria-hidden", "true");
    }
    return railActivePillEl;
  }

  function positionV5RailActivePill() {
    const pill = ensureV5RailActivePill();
    if (!pill || !projectTree) return;
    let active = null;
    try {
      active = Array.from(projectTree.querySelectorAll(".task-nav-item") || []).find((el) => el.classList?.contains("is-active")) || null;
    } catch (_) { active = null; }
    const collapsed = active && typeof active.closest === "function" ? active.closest(".project-group.is-collapsed") : null;
    const rect = active && typeof active.getBoundingClientRect === "function" ? active.getBoundingClientRect() : null;
    const treeRect = typeof projectTree.getBoundingClientRect === "function" ? projectTree.getBoundingClientRect() : null;
    const h = Number(rect?.height || active?.offsetHeight || 0);
    if (!active || collapsed || !rect || h <= 0) {
      pill.classList.remove("is-visible");
      return;
    }
    const top = rect.top - Number(treeRect?.top || 0);
    pill.style.setProperty("height", h.toFixed(1) + "px");
    pill.style.setProperty("transform", `translate3d(0, ${top.toFixed(1)}px, 0)`);
    pill.classList.add("is-visible");
  }

  function positionThumbInSwitch(switchEl, thumbEl, activeBtn) {
    if (!switchEl || !thumbEl || !activeBtn) return;
    const rect = typeof activeBtn.getBoundingClientRect === "function" ? activeBtn.getBoundingClientRect() : null;
    const swRect = typeof switchEl.getBoundingClientRect === "function" ? switchEl.getBoundingClientRect() : null;
    const w = Number(rect?.width || activeBtn.offsetWidth || 0);
    const h = Number(rect?.height || activeBtn.offsetHeight || 32);
    if (w <= 0) {
      thumbEl.classList.remove("is-ready");
      return;
    }
    const x = rect ? rect.left - Number(swRect?.left || 0) : Number(activeBtn.offsetLeft || 0);
    const y = rect ? rect.top - Number(swRect?.top || 0) : Number(activeBtn.offsetTop || 0);
    thumbEl.style.setProperty("--u1-seg-x", x.toFixed(1) + "px");
    thumbEl.style.setProperty("--u1-seg-y", y.toFixed(1) + "px");
    thumbEl.style.setProperty("--u1-seg-w", w.toFixed(1) + "px");
    thumbEl.style.setProperty("--u1-seg-h", h.toFixed(1) + "px");
    thumbEl.classList.add("is-ready");
  }

  function positionV5BoardThumb() {
    const switchEl = document.getElementById("board-view-switch");
    const thumbEl = document.getElementById("board-seg-thumb");
    const activeBtn = boardViewButtons.find((b) => b.classList?.contains("is-active")) || boardViewButtons[0] || null;
    positionThumbInSwitch(switchEl, thumbEl, activeBtn);
  }

  function positionV5Layer2Thumb() {
    const switchEl = document.getElementById("v5-layer2-tabs");
    const thumbEl = document.getElementById("v5-layer2-thumb");
    const activeBtn = document.getElementById("v5-tab-" + v5Layer2Tab);
    positionThumbInSwitch(switchEl, thumbEl, activeBtn);
  }

  function mountV5RealPanels() {
    const pairs = [
      ["v5-slot-sessions", sessionsDrawer],
      ["v5-slot-quota", quotaView],
      ["v5-slot-analytics", analyticsDrawer],
      ["v5-slot-archive", archiveDrawer],
      ["v5-slot-approvals", approvalsDrawer],
      ["v5-slot-ops", opsDrawer],
      ["v5-slot-lan", opsLanAccessBox],
    ];
    for (const [slotId, panel] of pairs) {
      const slot = document.getElementById(slotId);
      if (!slot || !panel || slot === panel || typeof slot.append !== "function") continue;
      if (panel.parentNode !== slot) {
        try { slot.append(panel); } catch (_) {}
      }
      if (panel.classList?.contains?.("workbench-drawer")) panel.classList.add("v5-hosted-panel");
    }
    syncLanAccessVisibility();
  }

  function setV5PanelHidden(el, hide) {
    if (!el) return;
    const timer = drawerTimers.get(el);
    if (timer) {
      window.clearTimeout(timer);
      drawerTimers.delete(el);
    }
    if (el.classList?.contains?.("workbench-drawer")) el.classList.toggle("is-open", !hide);
    el.hidden = Boolean(hide);
  }

  function syncV5Layer2HostedControls() {
    const hosted = Boolean(v5Layer2Open);
    const controls = [
      quotaBackBtn,
      quotaSidebarExpand,
      sessionsDrawerClose,
      opsDrawerClose,
      analyticsDrawerClose,
      approvalsDrawerClose,
      archiveDrawerClose,
    ];
    for (const el of controls) {
      if (el) el.hidden = hosted;
    }
    if (!hosted && typeof syncSidebarExpandVisibility === "function") syncSidebarExpandVisibility();
  }

  function syncV5Layer2PanelsVisibility() {
    const ownership = [
      [sessionsDrawer, "team"],
      [quotaView, "team"],
      [analyticsDrawer, "cache"],
      [archiveDrawer, "tasks"],
      [approvalsDrawer, "tasks"],
      [opsDrawer, "system"],
    ];
    for (const [el, ownerTab] of ownership) {
      setV5PanelHidden(el, !(v5Layer2Open && v5Layer2Tab === ownerTab));
    }
    stageCacheMeter?.setAttribute("aria-expanded", String(v5Layer2Open && v5Layer2Tab === "cache"));
    syncV5Layer2HostedControls();
  }

  function setV5TriggerExpanded(el, expanded, active = expanded) {
    if (!el) return;
    el.setAttribute("aria-expanded", String(Boolean(expanded)));
    el.classList?.toggle("is-active", Boolean(active));
  }

  function syncV5Layer2TriggerStates() {
    setV5TriggerExpanded(railSessions, v5Layer2Open && v5Layer2Tab === "team");
    setV5TriggerExpanded(navAnalyticsBtn, v5Layer2Open && v5Layer2Tab === "cache");
    setV5TriggerExpanded(navOpsBtn, v5Layer2Open && v5Layer2Tab === "system");
    setV5TriggerExpanded(navApprovalsBtn, v5Layer2Open && v5Layer2Tab === "tasks");
    setV5TriggerExpanded(navArchivedBtn, v5Layer2Open && v5Layer2Tab === "tasks");
    setV5TriggerExpanded(document.getElementById("v5-tasks-entry"), v5Layer2Open, v5Layer2Open && v5Layer2Tab === "tasks");
    setV5TriggerExpanded(document.getElementById("v5-settings-entry"), v5Layer2Open, v5Layer2Open && v5Layer2Tab !== "tasks");
  }

  function openV5Layer2(tab, opts = {}) {
    setComposerModelPopoverOpen(false);
    const nextTab = V5_LAYER2_TABS.includes(tab) ? tab : "team";
    const prevTab = v5Layer2Tab;
    const tabChanged = !v5Layer2Open || prevTab !== nextTab;
    const dir = V5_LAYER2_TABS.indexOf(nextTab) >= V5_LAYER2_TABS.indexOf(prevTab) ? 1 : -1;
    mountV5RealPanels();

    if (activeDrawer && !Object.hasOwn(V5_DRAWER_TO_TAB, activeDrawer)) {
      v5Layer2SuppressSync = true;
      try { setDrawer("", { keepOpen: true }); } finally { v5Layer2SuppressSync = false; }
    }

    v5Layer2Open = true;
    v5Layer2Tab = nextTab;
    const sheet = document.getElementById("v5-layer2-sheet");
    const backdrop = document.getElementById("v5-layer2-backdrop");
    if (sheet) {
      sheet.hidden = false;
      sheet.setAttribute("aria-hidden", "false");
      sheet.classList.add("is-open");
    }
    if (backdrop) {
      backdrop.hidden = false;
      backdrop.classList.add("is-open");
    }
    shell?.classList?.add("has-v5-sheet");

    for (const t of V5_LAYER2_TABS) {
      const btn = document.getElementById("v5-tab-" + t);
      if (btn) {
        const on = t === nextTab;
        btn.classList.toggle("is-active", on);
        btn.setAttribute("aria-selected", String(on));
        btn.tabIndex = on ? 0 : -1;
      }
      const pane = document.getElementById("v5-pane-" + t);
      if (pane) pane.hidden = t !== nextTab;
    }
    syncV5Layer2PanelsVisibility();
    syncV5Layer2TriggerStates();
    positionV5Layer2Thumb();
    if (typeof window.requestAnimationFrame === "function") {
      try { window.requestAnimationFrame(() => positionV5Layer2Thumb()); } catch (_) {}
    }

    if (tabChanged) {
      animateV5Directional(document.getElementById("v5-pane-" + nextTab), dir, 16, 230);
    }

    if (nextTab === "team") {
      if (!hostModesLoading) void loadHostModes();
      void loadHostsCatalog();
      renderQuotaDashboard();
      void triggerAutoQuotaRefresh({ minIntervalMs: 3000 });
      if (typeof syncQuotaAutoRefreshTimer === "function") syncQuotaAutoRefreshTimer();
    } else if (nextTab === "cache") {
      void loadAnalyticsSummary();
    } else if (nextTab === "tasks") {
      renderV5TasksActiveList();
      renderV5ArchivedProjectsList();
      renderArchiveDrawer();
      void loadApprovalHistory();
      void loadProjects();
    } else if (nextTab === "connect") {
      renderV5FeishuStatus();
      void loadOpsStatus();
    } else if (nextTab === "system") {
      renderV5Diagnostics();
      void loadOpsStatus();
    }
    syncV5RailCounts();
  }

  function closeV5Layer2(opts = {}) {
    if (!v5Layer2Open) return;
    v5Layer2Open = false;
    if (typeof stopOpsUpgradePoll === "function") stopOpsUpgradePoll();
    for (const el of [sessionsDrawer, analyticsDrawer, archiveDrawer, approvalsDrawer, opsDrawer]) {
      setV5PanelHidden(el, true);
    }
    if (quotaView && (opts.keepQuotaView || activeView !== "quota")) quotaView.hidden = true;
    if (activeDrawer && Object.hasOwn(V5_DRAWER_TO_TAB, activeDrawer) && !opts.keepDrawer) {
      activeDrawer = "";
    }
    const sheet = document.getElementById("v5-layer2-sheet");
    const backdrop = document.getElementById("v5-layer2-backdrop");
    if (sheet) {
      sheet.classList.remove("is-open");
      sheet.setAttribute("aria-hidden", "true");
      sheet.hidden = true;
    }
    if (backdrop) {
      backdrop.classList.remove("is-open");
      backdrop.hidden = true;
    }
    shell?.classList?.remove("has-v5-sheet");
    syncV5Layer2HostedControls();
    syncV5Layer2TriggerStates();
    const mobileTab = shell?.getAttribute?.("data-mobile-tab") || "";
    if (mobileTab === "approvals" || mobileTab === "ops") {
      shell?.setAttribute?.("data-mobile-tab", "chat");
      const mobileNav = document.getElementById("mobile-bottom-nav");
      if (mobileNav && typeof mobileNav.querySelectorAll === "function") {
        for (const btn of mobileNav.querySelectorAll("[data-mobile-tab]")) {
          const isActive = btn.getAttribute("data-mobile-tab") === "chat";
          btn.classList?.toggle("is-active", isActive);
          btn.setAttribute("aria-selected", isActive ? "true" : "false");
        }
      }
    }
    if (activeView === "quota" && !opts.keepQuotaView) {
      v5Layer2SuppressSync = true;
      try { setActiveView("task"); } finally { v5Layer2SuppressSync = false; }
    }
    if (typeof syncQuotaAutoRefreshTimer === "function") syncQuotaAutoRefreshTimer();
  }

  function syncV5RailCounts() {
    const countEl = document.getElementById("v5-tasks-count");
    let activeCount = 0;
    let archivedCount = 0;
    for (const proj of projects || []) {
      if (proj.folderDeleted) continue;
      for (const t of proj.tasks || []) {
        if (t.archived) archivedCount += 1;
        else if (!proj.archived) activeCount += 1;
      }
    }
    if (countEl && countEl.textContent !== String(activeCount)) countEl.textContent = String(activeCount);
    if (sidebarArchiveCount) sidebarArchiveCount.textContent = String(archivedCount);
    syncV5HubStatus();
  }

  function renderV5ArchivedProjectsList() {
    const listEl = document.getElementById("v5-archived-projects-list");
    const countEl = document.getElementById("v5-archived-projects-count");
    const archived = (projects || [])
      .filter((proj) => proj.archived && !proj.folderDeleted)
      .sort((a, b) => projectActivityTs(b) - projectActivityTs(a));
    if (countEl) countEl.textContent = String(archived.length);
    if (!listEl) return;
    if (!archived.length) {
      listEl.replaceChildren(node("p", "暂无已归档项目", "chat-msg-meta"));
      return;
    }
    const rows = archived.map((proj) => {
      const row = node("div", "", "drawer-row-card v5-task-row");
      const main = node("div", "", "v5-task-main");
      const sessionCount = (proj.tasks || []).length;
      main.append(
        node("strong", proj.name || proj.id),
        node("span", `${proj.workspacePath || "未设置工作区"} · ${sessionCount} 个会话`, "chat-msg-meta"),
      );
      const actions = node("div", "", "drawer-row-controls");
      const busy = activeProjectArchiveActions.has(proj.id);
      const restoreBtn = node("button", "恢复", "button button-secondary");
      restoreBtn.type = "button";
      restoreBtn.disabled = busy;
      restoreBtn.addEventListener("click", () => {
        void unarchiveProjectFolder(proj);
      });
      const deleteBtn = node("button", "删除", "button button-secondary");
      deleteBtn.type = "button";
      deleteBtn.disabled = busy;
      deleteBtn.addEventListener("click", () => {
        void deleteProjectFolder(proj);
      });
      actions.append(restoreBtn, deleteBtn);
      row.append(main, actions);
      return row;
    });
    listEl.replaceChildren(...rows);
  }

  function renderV5TasksActiveList() {
    const listEl = document.getElementById("v5-tasks-active-list");
    if (!listEl) return;
    const rows = [];
    for (const proj of projects || []) {
      if (proj.folderDeleted || proj.archived) continue;
      for (const task of proj.tasks || []) {
        if (!task.archived) rows.push({ project: proj, task });
      }
    }
    rows.sort((a, b) => taskActivityTs(b.task) - taskActivityTs(a.task));
    if (!rows.length) {
      listEl.replaceChildren(node("p", "当前没有进行中的任务", "chat-msg-meta"));
      return;
    }
    const cards = rows.slice(0, 60).map(({ project, task }) => {
      const row = node("div", "", "drawer-row-card v5-task-row");
      const main = node("button", "", "v5-task-main");
      main.type = "button";
      main.append(
        node("strong", displayTaskTitle(task)),
        node("span", `${project.name || project.id} · ${task.statusNote || task.status || "进行中"}`, "chat-msg-meta"),
      );
      main.addEventListener("click", () => {
        closeV5Layer2({ keepDrawer: true, keepQuotaView: true });
        selectTask(project.id, task.id);
      });
      const actions = node("div", "", "drawer-row-controls");
      const renameBtn = node("button", "重命名", "button button-secondary");
      renameBtn.type = "button";
      renameBtn.addEventListener("click", () => openTaskRename(project, task));
      const archBtn = node("button", "归档", "button button-secondary");
      archBtn.type = "button";
      const protectedTask = isProtectedActiveLiveTask(task);
      archBtn.disabled = protectedTask;
      if (protectedTask) archBtn.title = "运行中主任务不可归档";
      archBtn.addEventListener("click", () => {
        void manageTaskSession(project, task, "archive");
      });
      actions.append(renameBtn, archBtn);
      row.append(main, actions);
      return row;
    });
    listEl.replaceChildren(...cards);
  }

  function getV5PreferredRoles() {
    try {
      const raw = window.localStorage.getItem("teamup_v5_pinned_roles");
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed.map((r) => String(r || "").trim().toLowerCase()).filter(Boolean) : [];
    } catch {
      return [];
    }
  }

  function getV5HostReadiness() {
    const statusText = (st) => {
      if (st === "ready") return "就绪";
      if (st === "needs_attention") return "待处理";
      if (st === "missing") return "未配置";
      if (st === "disabled") return "已停用";
      if (st === "unverified") return "待核验";
      return st || "状态读取中";
    };
    const opsHosts = latestOpsCard?.hosts;
    if (opsHosts && typeof opsHosts === "object" && Object.keys(opsHosts).length > 0) {
      const entries = Object.entries(opsHosts).map(([id, info]) => {
        const st = String(info?.status || "unknown");
        return { id, label: humanRoleName(id), status: st, statusLabel: statusText(st), ready: st === "ready" };
      });
      return { known: true, readyCount: entries.filter((e) => e.ready).length, entries };
    }
    if (Array.isArray(hostsCatalog?.hosts) && hostsCatalog.hosts.length > 0) {
      const entries = hostsCatalog.hosts
        .filter((h) => h && h.id)
        .map((h) => {
          const st = String(h.status || (h.enabled === false ? "disabled" : "unknown"));
          return {
            id: String(h.id),
            label: humanRoleName(String(h.id), h.label || h.name),
            status: st,
            statusLabel: statusText(st),
            ready: st === "ready",
          };
        });
      return { known: true, readyCount: entries.filter((e) => e.ready).length, entries };
    }
    return {
      known: false,
      readyCount: 0,
      entries: roles.map(([id, name]) => ({ id, label: name, status: "unknown", statusLabel: "状态读取中", ready: false })),
    };
  }

  function syncV5HubStatus() {
    const el = document.getElementById("v5-hub-status");
    if (!el) return;
    const r = getV5HostReadiness();
    el.hidden = !r.known;
    if (r.known) el.textContent = `${r.readyCount} 可用`;
  }

  function renderV5FeishuStatus() {
    const body = document.getElementById("v5-feishu-body");
    if (!body) return;
    const fs = latestOpsCard?.capabilities?.feishuBot;
    if (!fs || typeof fs !== "object") {
      body.replaceChildren(node("p", "暂未读取到飞书连接状态，点击右上角「刷新」重试。", "chat-msg-meta"));
      return;
    }
    const st = String(fs.state || "").trim().toLowerCase();
    const rawConnectedStates = ["started", "running", "connected", "online", "ok", "ready"];
    const stateLabel = !fs.enabled
      ? "已关闭"
      : rawConnectedStates.includes(st)
        ? "已连接"
        : st === "disabled" || st === "stopped"
          ? "已停止"
          : st === "starting"
            ? "连接中"
            : st === "dependency_missing"
              ? "缺少依赖"
              : st === "failed" || st === "error"
                ? "连接异常"
                : String(fs.state || "").trim() || "待核验";
    const wrap = node("div", "", "v5-tasks-list");
    const row = node("div", "", "v5-pane-bar");
    row.append(
      node("strong", "连接状态", "v5-pane-caption"),
      node("span", String(stateLabel), `kanban-chip ${fs.enabled && stateLabel === "已连接" ? "is-healthy" : "is-muted"}`),
    );
    const details = node("p", `应用凭证：${fs.configured ? "已配置" : "未配置"} · 安全白名单：${fs.whitelistConfigured ? "已设置" : "未设置"}`, "chat-msg-meta");
    wrap.append(row, details);
    const humanStateDetails = {
      started: "已启动",
      running: "运行中",
      connected: "已连接",
      online: "在线",
      ok: "正常",
      ready: "就绪",
      stopped: "已停止",
      disabled: "已关闭",
      disabled_by_config: "已在配置中关闭",
      missing_credentials: "尚未配置飞书应用凭证",
      dependency_missing: "缺少飞书 SDK 依赖",
      transport_failed: "飞书长连接通道异常",
      start_failed: "飞书机器人启动失败",
      starting: "正在建立飞书连接",
    };
    const rawDetail = fs.detail == null ? "" : String(fs.detail).trim();
    const detailToken = rawDetail.toLowerCase();
    const isRedundantConnected = stateLabel === "已连接" && rawConnectedStates.includes(detailToken);
    const isRedundantStopped = (stateLabel === "已停止" || stateLabel === "已关闭") && ["stopped", "disabled"].includes(detailToken);
    if (rawDetail && !isRedundantConnected && !isRedundantStopped) {
      const detailText = Object.hasOwn(humanStateDetails, detailToken) ? humanStateDetails[detailToken] : rawDetail;
      wrap.append(node("p", detailText, "chat-msg-meta"));
    }
    if (!fs.configured) wrap.append(node("p", "在服务端配置飞书应用凭证后，机器人会自动连接并推送待办与结果。", "chat-msg-meta"));
    body.replaceChildren(wrap);
  }

  function renderV5Diagnostics() {
    const body = document.getElementById("v5-diag-body");
    if (!body) return;
    const card = latestOpsCard || {};
    const capCount = card.capabilities && typeof card.capabilities === "object" ? Object.keys(card.capabilities).length : 0;
    const activeCount = Array.isArray(card.activeTasks) ? card.activeTasks.length : null;
    const overall = opsOverallLabels[card.overall]?.[0] || card.overall || card.status || "待自检";
    const hostText = typeof location !== "undefined" ? String(location.host || "") : "";
    const lines = [
      `服务地址：${hostText || "本机服务"}`,
      `运行自检：${overall}`,
      `已接入能力：${capCount} 项`,
      `进行中任务：${activeCount === null ? "待读取" : activeCount + " 个"}`,
      `部署标识：${card.deploymentId || "—"}`,
    ];
    body.replaceChildren(...lines.map((t) => node("div", t)));
  }

  function updateV5OnboardStatus() {
    const statusEl = document.getElementById("v5-onboard-status");
    const confirmBtn = document.getElementById("v5-onboard-confirm");
    const r = getV5HostReadiness();
    if (confirmBtn) confirmBtn.disabled = v5OnboardSelected.size === 0;
    if (!statusEl) return;
    if (!v5OnboardSelected.size) {
      statusEl.textContent = "至少勾选 1 位助手；若稍后配置，可点「稍后设置」。";
    } else if (r.known && r.readyCount === 0) {
      statusEl.textContent = `已选 ${v5OnboardSelected.size} 位偏好，当前成员尚未就绪，可先去「成员与额度」检查连接。`;
    } else {
      statusEl.textContent = `已选 ${v5OnboardSelected.size} 位优先助手，其余按任务复杂度自动安排。`;
    }
  }

  function renderV5OnboardingList() {
    const list = document.getElementById("v5-onboard-list");
    if (!list) return;
    const r = getV5HostReadiness();
    const rows = r.entries.map((entry) => {
      const row = node("div", "", "v5-onboard-row glass-sheen");
      const main = node("div", "", "v5-onboard-row-main");
      main.append(
        node("span", entry.label, "v5-onboard-row-title"),
        node("span", entry.ready ? "可立即参与任务" : entry.statusLabel, "v5-onboard-row-meta"),
      );
      const sw = node("button", "", "v5-switch");
      sw.type = "button";
      sw.setAttribute("role", "switch");
      sw.setAttribute("aria-label", "优先使用 " + entry.label);
      sw.setAttribute("aria-checked", String(v5OnboardSelected.has(entry.id)));
      sw.append(node("span", "", "v5-switch-knob"));
      sw.addEventListener("click", () => {
        if (v5OnboardSelected.has(entry.id)) v5OnboardSelected.delete(entry.id);
        else v5OnboardSelected.add(entry.id);
        sw.setAttribute("aria-checked", String(v5OnboardSelected.has(entry.id)));
        updateV5OnboardStatus();
      });
      row.append(main, sw);
      return row;
    });
    list.replaceChildren(...rows);
    updateV5OnboardStatus();
  }

  function openV5Onboarding(manual = false) {
    const modal = document.getElementById("v5-onboard-modal");
    if (!modal) return;
    const saved = getV5PreferredRoles();
    const r = getV5HostReadiness();
    if (saved.length) v5OnboardSelected = new Set(saved);
    else v5OnboardSelected = new Set(r.entries.filter((e) => e.ready || !r.known).map((e) => e.id));
    if (manual) v5OnboardAutoShown = true;
    renderV5OnboardingList();
    modal.hidden = false;
    modal.classList.add("is-open");
    v5OnboardOpen = true;
  }

  function closeV5Onboarding(saveSelection = false) {
    const modal = document.getElementById("v5-onboard-modal");
    if (!v5OnboardOpen && modal?.hidden) return false;
    if (saveSelection) {
      const list = Array.from(v5OnboardSelected);
      try { window.localStorage.setItem("teamup_v5_pinned_roles", JSON.stringify(list)); } catch {}
      const t = findActiveTask();
      if (t && t.kind !== "live" && !t._hasSubmittedDraft) t.pinnedRoles = new Set(list);
      showToast(list.length ? `已记住 ${list.length} 位优先助手，新任务将自动推进` : "已交由系统自动安排助手", "ok");
    }
    try { window.localStorage.setItem("teamup_v5_onboard_seen", "1"); } catch {}
    v5OnboardOpen = false;
    if (modal) {
      modal.classList.remove("is-open");
      modal.hidden = true;
    }
    return true;
  }

  function maybeAutoOpenV5Onboarding() {
    if (v5OnboardOpen || v5OnboardAutoShown) return;
    try { if (window.localStorage.getItem("teamup_v5_onboard_seen")) return; } catch {}
    const r = getV5HostReadiness();
    if (!r.known || r.readyCount > 0) return;
    if (approvalModal && !approvalModal.hidden) return;
    const authOverlay = document.getElementById("remote-auth-overlay");
    if (authOverlay && !authOverlay.hidden) return;
    v5OnboardAutoShown = true;
    openV5Onboarding(false);
  }

  function afterV5OpsStatusLoaded() {
    syncV5HubStatus();
    if (v5Layer2Open && v5Layer2Tab === "connect") renderV5FeishuStatus();
    if (v5Layer2Open && v5Layer2Tab === "system") renderV5Diagnostics();
    maybeAutoOpenV5Onboarding();
  }

  function setV5TextSmooth(el, text) {
    if (!el) return;
    const next = String(text || "");
    if (el.dataset?.v5RawText === next && (next === "" || el.textContent !== "")) return;
    if (el.dataset) el.dataset.v5RawText = next;
    if (el.textContent === next) return;
    el.textContent = next;
    if (!isMotionReduced() && typeof el.animate === "function") {
      try {
        el.animate(
          [{ opacity: 0.3, transform: "translate3d(0, 3px, 0)" }, { opacity: 1, transform: "translate3d(0, 0, 0)" }],
          { duration: 180, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
        );
      } catch (_) {}
    }
  }

  function updateV5Pulse(task, effSnap, hasSnapshotView) {
    const wrap = document.getElementById("v5-pulse-wrap");
    if (!wrap) return;
    const fileEl = document.getElementById("v5-pulse-file");
    const diffEl = document.getElementById("v5-pulse-diff");
    const metaEl = document.getElementById("v5-pulse-meta");
    const snapTask = hasSnapshotView ? effSnap?.task : null;
    const st = String(snapTask?.status || task?.status || "").toLowerCase();
    const poolCards = Array.isArray(snapTask?.dispatchPool?.cards) ? snapTask.dispatchPool.cards : [];
    const runningStatuses = new Set(["executing", "running", "verifying", "retrying", "rescuing"]);
    const runningCards = poolCards.filter((c) => runningStatuses.has(String(c?.status || "").toLowerCase()));
    const taskRunning = runningCards.length > 0 || ["running", "executing", "queued"].includes(st);
    const isAccepted = Boolean(hasSnapshotView) && (st === "accepted" || task?.confirmedTerminal === "done" || task?.status === "done");
    const isFailed = Boolean(hasSnapshotView) && (st === "failed" || task?.confirmedTerminal === "failed" || task?.status === "failed");

    wrap.classList.remove("is-live", "is-done", "is-warn");
    if (taskRunning) {
      const c = runningCards[0] || poolCards[0] || null;
      const lp = c?.liveProgress && typeof c.liveProgress === "object" ? c.liveProgress : {};
      const rawPaths = Array.isArray(lp.changedPaths) && lp.changedPaths.length
        ? lp.changedPaths
        : Array.isArray(c?.delivery?.changedFiles) ? c.delivery.changedFiles : [];
      const paths = rawPaths.map((p) => (typeof p === "string" ? p : String(p?.path || ""))).filter(Boolean);
      const fileText = String(lp.filePath || lp.currentFile || paths[paths.length - 1] || c?.title || task?.title || "正在准备执行环境");
      const ds = lp.diffStats || c?.delivery?.diffStats || null;
      const ins = Number(ds?.insertions ?? lp?.insertions);
      const del = Number(ds?.deletions ?? lp?.deletions);
      const hasLineStats = Boolean(ds) || Number.isFinite(ins) || Number.isFinite(del);
      const diffText = hasLineStats
        ? `+${Number.isFinite(ins) ? ins : 0}  -${Number.isFinite(del) ? del : 0}`
        : paths.length ? `${paths.length} 个文件` : "";
      const phaseKey = String(lp.phase || "").trim().toLowerCase();
      const phaseLabel = LIVE_PHASE_LABELS[phaseKey] || String(lp.currentAction || "").trim();
      const elapsed = formatElapsedSec(lp.elapsedSec);
      const roleLabel = c?.assignedRole ? humanRoleName(c.assignedRole) : "";
      const metaParts = [roleLabel, phaseLabel, elapsed ? `已运行 ${elapsed}` : "", runningCards.length > 1 ? `${runningCards.length} 项并行` : ""].filter(Boolean);
      wrap.hidden = false;
      wrap.classList.add("is-live");
      wrap.classList.toggle("is-visible", !wrap.hidden);
      setV5TextSmooth(fileEl, fileText);
      if (fileEl) fileEl.title = fileText;
      setV5TextSmooth(diffEl, diffText);
      setV5TextSmooth(metaEl, metaParts.join(" · "));
      return;
    }
    if (isAccepted) {
      const doneCard = [...poolCards].reverse().find((item) => item?.delivery) || null;
      const delivery = doneCard?.delivery || null;
      const changed = Array.isArray(delivery?.changedFiles) ? delivery.changedFiles : [];
      const fileText = changed.length
        ? String(changed[changed.length - 1]?.path || changed[changed.length - 1] || displayTaskTitle(task))
        : displayTaskTitle(task) || "任务成果";
      const diffText = delivery ? formatDeliveryDiffStats(delivery) : "";
      wrap.hidden = false;
      wrap.classList.add("is-done");
      wrap.classList.toggle("is-visible", !wrap.hidden);
      setV5TextSmooth(fileEl, fileText);
      if (fileEl) fileEl.title = fileText;
      setV5TextSmooth(diffEl, diffText);
      setV5TextSmooth(metaEl, (approvalTier || "turbo") === "turbo" ? "已自动完成验收 · 成果已就绪" : "已完成验收 · 成果已就绪");
      return;
    }
    if (isFailed || task?.status === "approval" || task?.pendingStrict) {
      wrap.hidden = false;
      wrap.classList.add("is-warn");
      wrap.classList.toggle("is-visible", !wrap.hidden);
      setV5TextSmooth(fileEl, isFailed ? "执行受阻，需要处理" : "等待你确认后继续");
      setV5TextSmooth(diffEl, "");
      setV5TextSmooth(metaEl, String(task?.statusNote || (isFailed ? "点击查看详情" : "待拍板")).slice(0, 60));
      return;
    }
    wrap.hidden = true;
    wrap.classList.toggle("is-visible", !wrap.hidden);
  }

  function syncV5ReducedMotionUi() {
    document.body?.classList?.toggle("v5-reduced-motion", v5ReducedMotion);
    if (document.documentElement && typeof document.documentElement.setAttribute === "function") {
      document.documentElement.setAttribute("data-reduced-motion", v5ReducedMotion ? "true" : "false");
    }
  }

  function initV5WorkbenchShell() {
    syncV5ReducedMotionUi();
    mountV5RealPanels();
    ensureV5RailActivePill();
    positionV5RailActivePill();
    positionV5BoardThumb();
    positionV5Layer2Thumb();
    syncV5RailCounts();

    const rmSwitch = document.getElementById("v5-reduced-motion-toggle");
    if (rmSwitch) {
      rmSwitch.setAttribute("aria-checked", String(v5ReducedMotion));
      rmSwitch.addEventListener("click", () => {
        v5ReducedMotion = !v5ReducedMotion;
        try { window.localStorage.setItem("teamup_v5_reduced_motion", v5ReducedMotion ? "1" : "0"); } catch {}
        rmSwitch.setAttribute("aria-checked", String(v5ReducedMotion));
        syncV5ReducedMotionUi();
      });
    }

    document.getElementById("v5-tasks-entry")?.addEventListener("click", () => openV5Layer2("tasks"));
    document.getElementById("v5-settings-entry")?.addEventListener("click", () => openV5Layer2("team"));
    document.getElementById("v5-layer2-close")?.addEventListener("click", () => closeV5Layer2());
    document.getElementById("v5-layer2-backdrop")?.addEventListener("click", () => closeV5Layer2());
    for (const t of V5_LAYER2_TABS) {
      const btn = document.getElementById("v5-tab-" + t);
      if (!btn) continue;
      btn.addEventListener("click", () => openV5Layer2(t));
      btn.addEventListener("keydown", (ev) => {
        const idx = V5_LAYER2_TABS.indexOf(t);
        let nextIdx = -1;
        if (ev.key === "ArrowRight") nextIdx = (idx + 1) % V5_LAYER2_TABS.length;
        else if (ev.key === "ArrowLeft") nextIdx = (idx - 1 + V5_LAYER2_TABS.length) % V5_LAYER2_TABS.length;
        else if (ev.key === "Home") nextIdx = 0;
        else if (ev.key === "End") nextIdx = V5_LAYER2_TABS.length - 1;
        if (nextIdx < 0) return;
        ev.preventDefault();
        openV5Layer2(V5_LAYER2_TABS[nextIdx]);
        document.getElementById("v5-tab-" + V5_LAYER2_TABS[nextIdx])?.focus?.();
      });
    }

    document.getElementById("v5-team-refresh-btn")?.addEventListener("click", () => {
      void loadHostsCatalog();
      void loadHostModes();
      void loadModelsCatalog();
      void refreshQuotaByRequest();
    });
    document.getElementById("v5-reopen-onboard-btn")?.addEventListener("click", () => openV5Onboarding(true));
    document.getElementById("v5-tasks-new-project")?.addEventListener("click", () => openProjectModal());
    document.getElementById("v5-feishu-refresh-btn")?.addEventListener("click", () => void loadOpsStatus());
    document.getElementById("v5-diag-details")?.addEventListener("toggle", (ev) => {
      if (ev.currentTarget?.open || ev.target?.open) renderV5Diagnostics();
    });

    document.getElementById("v5-onboard-close")?.addEventListener("click", () => closeV5Onboarding(false));
    document.getElementById("v5-onboard-later")?.addEventListener("click", () => closeV5Onboarding(false));
    document.getElementById("v5-onboard-confirm")?.addEventListener("click", () => closeV5Onboarding(true));
    document.getElementById("v5-onboard-modal")?.addEventListener("click", (ev) => {
      if (ev.target === ev.currentTarget) closeV5Onboarding(false);
    });

    window.addEventListener("resize", () => {
      positionV5BoardThumb();
      positionV5Layer2Thumb();
      positionV5RailActivePill();
    });

    if (window.matchMedia && window.matchMedia("(hover: hover) and (pointer: fine)").matches) {
      let sheenRaf = 0;
      let pendingSheenMove = null;
      const flushSheenMove = () => {
        sheenRaf = 0;
        const pending = pendingSheenMove;
        pendingSheenMove = null;
        const target = pending?.target || null;
        if (!target || isMotionReduced()) return;
        const r = target.getBoundingClientRect();
        if (!r.width) return;
        target.style.setProperty("--mx", (pending.clientX - r.left).toFixed(1) + "px");
        target.style.setProperty("--my", (pending.clientY - r.top).toFixed(1) + "px");
      };
      document.addEventListener("pointermove", (ev) => {
        const target = ev.target && typeof ev.target.closest === "function" ? ev.target.closest(".glass-sheen") : null;
        if (!target || isMotionReduced()) return;
        pendingSheenMove = { target, clientX: ev.clientX, clientY: ev.clientY };
        if (sheenRaf) return;
        if (typeof window.requestAnimationFrame === "function") {
          sheenRaf = window.requestAnimationFrame(flushSheenMove);
        } else {
          flushSheenMove();
        }
      }, { passive: true });
    }

    maybeAutoOpenV5Onboarding();
  }

  function initMobilePwaAndRemoteAuth() {
    const bootLoader = document.getElementById("v5-boot-loader");
    let bootReleased = false;
    let bootSafetyTimer = null;
    const setBootStage = (stage) => {
      if (!bootLoader) return;
      if (bootLoader.dataset) bootLoader.dataset.bootStage = stage;
      else if (typeof bootLoader.setAttribute === "function") bootLoader.setAttribute("data-boot-stage", stage);
    };
    const hideBootLoaderNow = () => {
      if (!bootLoader) return;
      bootLoader.hidden = true;
      if (typeof bootLoader.setAttribute === "function") bootLoader.setAttribute("aria-hidden", "true");
    };
    const finishBootLoader = (immediate = false) => {
      if (bootReleased) return;
      bootReleased = true;
      if (bootSafetyTimer !== null) {
        try { window.clearTimeout(bootSafetyTimer); } catch (_) {}
        bootSafetyTimer = null;
      }
      if (typeof earlyBootGuard !== "undefined" && earlyBootGuard) {
        earlyBootGuard.released = true;
        if (earlyBootGuard.timer !== null) {
          try { window.clearTimeout(earlyBootGuard.timer); } catch (_) {}
          earlyBootGuard.timer = null;
        }
        if (earlyBootGuard.onError) {
          if (typeof window.removeEventListener === "function") {
            try { window.removeEventListener("error", earlyBootGuard.onError); } catch (_) {}
          }
          earlyBootGuard.onError = null;
        }
      }
      if (!bootLoader) return;
      setBootStage("ready");
      if (bootLoader.dataset) bootLoader.dataset.bootReady = "true";
      if (typeof bootLoader.setAttribute === "function") bootLoader.setAttribute("data-boot-ready", "true");
      if (immediate || typeof window.setTimeout !== "function") {
        hideBootLoaderNow();
      } else {
        window.setTimeout(hideBootLoaderNow, 340);
      }
    };
    if (bootLoader) {
      bootLoader.hidden = false;
      setBootStage("scripts");
      if (typeof window.setTimeout === "function") {
        bootSafetyTimer = window.setTimeout(() => finishBootLoader(true), 6000);
      }
    }

    // 1) Safe Service Worker registration (HTTPS or loopback only), deferred until primary boot load finishes.
    const registerServiceWorkerSafely = () => {
      try {
        const host = String(window.location && window.location.hostname || "");
        const proto = String(window.location && window.location.protocol || "");
        const safeOrigin = proto === "https:" || host === "127.0.0.1" || host === "localhost" || host === "[::1]" || host === "::1";
        if (safeOrigin && "serviceWorker" in navigator && typeof navigator.serviceWorker.register === "function") {
          navigator.serviceWorker.register("/sw.js").catch(() => {});
        }
      } catch (_) {}
    };

    // 2) Mobile bottom 4-tab navigation (chat / board / approvals / ops).
    const workbenchRoot = document.getElementById("teamup-workbench");
    const mobileNav = document.getElementById("mobile-bottom-nav");
    const setMobileTab = (tabName) => {
      const next = ["chat", "board", "approvals", "ops"].includes(tabName) ? tabName : "chat";
      if (workbenchRoot) {
        workbenchRoot.setAttribute("data-mobile-tab", next);
      }
      if (mobileNav) {
        const btns = mobileNav.querySelectorAll("[data-mobile-tab]");
        for (const btn of btns) {
          const isActive = btn.getAttribute("data-mobile-tab") === next;
          btn.classList.toggle("is-active", isActive);
          btn.setAttribute("aria-selected", isActive ? "true" : "false");
        }
      }
      if (next === "approvals") {
        setDrawer("approvals", { keepOpen: true });
      } else if (next === "ops") {
        setDrawer("ops", { keepOpen: true });
      } else {
        if (typeof setActiveView === "function" && typeof activeView !== "undefined" && activeView === "quota") {
          setActiveView("task");
        }
        setDrawer("");
      }
    };
    if (workbenchRoot && !workbenchRoot.getAttribute("data-mobile-tab")) {
      workbenchRoot.setAttribute("data-mobile-tab", "chat");
    }
    if (mobileNav) {
      mobileNav.addEventListener("click", (ev) => {
        const target = ev.target && typeof ev.target.closest === "function"
          ? ev.target.closest("[data-mobile-tab]")
          : null;
        if (!target) return;
        setMobileTab(target.getAttribute("data-mobile-tab") || "chat");
      });
    }

    // 3) Remote access PIN pairing & logout handling.
    const overlay = document.getElementById("remote-auth-overlay");
    const authForm = document.getElementById("remote-auth-form");
    const pinInput = document.getElementById("remote-auth-pin");
    const authErr = document.getElementById("remote-auth-error");
    const authSubmit = document.getElementById("remote-auth-submit");
    const logoutBtn = document.getElementById("remote-auth-logout-btn");
    let remoteAuthenticated = false;
    let pinLockoutUntilMs = 0;
    let protectedBootStarted = false;

    const getRequestedTaskRef = () => {
      try {
        const search = String(window.location && window.location.search || "");
        if (!search) return "";
        const params = new URLSearchParams(search);
        const raw = String(params.get("task") || "").trim();
        return /^TASK-[A-Za-z0-9_-]+$/.test(raw) ? raw : "";
      } catch (_) {
        return "";
      }
    };
    let pendingDeepLinkTaskRef = getRequestedTaskRef();
    const trySelectDeepLinkTask = () => {
      if (!pendingDeepLinkTaskRef) return false;
      const target = typeof findTaskByRef === "function" ? findTaskByRef(pendingDeepLinkTaskRef) : null;
      if (!target) return false;
      const ownerProj = Array.isArray(projects)
        ? projects.find((p) => Array.isArray(p.tasks) && p.tasks.includes(target))
        : null;
      const projectId = (ownerProj && ownerProj.id) || target.projectId || activeProjectId;
      pendingDeepLinkTaskRef = "";
      if (typeof selectTask === "function") {
        selectTask(projectId, target.id);
      }
      return true;
    };

    const startProtectedBootSync = () => {
      if (protectedBootStarted) return;
      protectedBootStarted = true;
      bootAuthVerified = true;
      const bootEpoch = remoteAuthEpoch;
      void loadProjects().finally(() => {
        finishBootLoader(false);
        trySelectDeepLinkTask();
        if (bootEpoch === remoteAuthEpoch && (!overlay || overlay.hidden)) {
          connectEventStream();
          registerServiceWorkerSafely();
          void refreshQuotasApi();
          void loadHostsCatalog();
          if (typeof loadModelsCatalog === "function") void loadModelsCatalog();
          if (typeof loadHostModes === "function") void loadHostModes();
          if (typeof loadPendingDrafts === "function") void loadPendingDrafts();
          void loadOpsStatus();
          if (typeof refreshStageCacheMeter === "function") void refreshStageCacheMeter();
          if (snapshotPollTimer) {
            window.clearTimeout(snapshotPollTimer);
          }
          snapshotPollTimer = window.setTimeout(poll, 8000);
        }
      });
    };

    const showAuthOverlay = (msg) => {
      const lockoutActive = pinLockoutUntilMs > Date.now() && Boolean(authErr && String(authErr.textContent || "").trim());
      const keepExistingMsg = Boolean(
        lockoutActive || (!msg && overlay && !overlay.hidden && authErr && String(authErr.textContent || "").trim())
      );
      if (overlay) overlay.hidden = false;
      finishBootLoader(true);
      if (logoutBtn) logoutBtn.hidden = true;
      if (authErr && !keepExistingMsg) authErr.textContent = msg ? String(msg) : "";
      if (pinInput && typeof pinInput.focus === "function") {
        try { pinInput.focus(); } catch (_) {}
      }
    };
    const hideAuthOverlay = (isRemoteAuthenticated) => {
      pinLockoutUntilMs = 0;
      remoteAuthenticated = Boolean(isRemoteAuthenticated);
      remoteSessionAuthenticated = true;
      bootAuthVerified = true;
      if (overlay) overlay.hidden = true;
      if (authErr) authErr.textContent = "";
      if (pinInput) pinInput.value = "";
      if (logoutBtn) logoutBtn.hidden = !isRemoteAuthenticated;
    };

    const checkRemoteAuthStatus = async () => {
      if (typeof window.fetch !== "function") return;
      try {
        const res = await window.fetch("/api/auth/status", { credentials: "same-origin" });
        if (!res.ok) return;
        const data = await res.json().catch(() => null);
        if (!data || typeof data !== "object") return;
        const isRemote = Boolean(data.remote || data.isRemote);
        const authed = Boolean(data.authenticated);
        remoteSessionActive = isRemote;
        if (typeof syncLanAccessVisibility === "function") syncLanAccessVisibility();
        if (isRemote && !authed) {
          remoteAuthenticated = false;
          remoteSessionAuthenticated = false;
          const alreadyVisibleWithMsg = Boolean(
            overlay && !overlay.hidden && authErr && String(authErr.textContent || "").trim()
          );
          const lockoutActive = pinLockoutUntilMs > Date.now();
          if (!alreadyVisibleWithMsg && !lockoutActive) {
            showAuthOverlay("");
          }
          return { isRemote: true, authenticated: false };
        } else {
          hideAuthOverlay(isRemote && authed);
          return { isRemote, authenticated: true };
        }
      } catch (_) {
        // Static sandbox without backend: fail silently.
      }
    };

    const teardownRemoteSessionSync = () => {
      remoteAuthenticated = false;
      remoteSessionAuthenticated = false;
      bootAuthVerified = false;
      remoteAuthEpoch += 1;
      if (typeof eventStreamGen === "number") {
        eventStreamGen += 1;
      }
      if (typeof eventsMode !== "undefined" && eventsMode !== "disabled") {
        eventsMode = "idle";
      }
      if (snapshotPollTimer) {
        window.clearTimeout(snapshotPollTimer);
        snapshotPollTimer = null;
      }
      if (typeof quotaAutoRefreshTimer !== "undefined" && quotaAutoRefreshTimer !== null) {
        window.clearInterval(quotaAutoRefreshTimer);
        quotaAutoRefreshTimer = null;
      }
      if (eventSource) {
        try { eventSource.close(); } catch (_) {}
        eventSource = null;
      }
      if (typeof stopEventTimers === "function") stopEventTimers();
    };

    if (typeof window.fetch === "function" && !window.__teamupRemoteAuthFetchPatched) {
      const origFetch = window.fetch.bind(window);
      window.__teamupRemoteAuthFetchPatched = true;
      window.fetch = async (input, init) => {
        const reqEpoch = remoteAuthEpoch;
        const reqWasAuthed = remoteAuthenticated;
        const res = await origFetch(input, init);
        if (res && res.status === 401) {
          try {
            const payload = await res.clone().json();
            if (payload && (payload.code === "remote_auth_required" || payload.error === "remote_auth_required")) {
              if (reqEpoch === remoteAuthEpoch && (!remoteAuthenticated || reqWasAuthed)) {
                teardownRemoteSessionSync();
                showAuthOverlay(reqWasAuthed ? "远端会话已失效或未认证，请重新输入配对 PIN。" : "");
              }
            }
          } catch (_) {}
        }
        return res;
      };
    }

    if (authForm) {
      authForm.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        const pin = pinInput ? String(pinInput.value || "").trim() : "";
        if (!pin) {
          if (authErr) authErr.textContent = "请输入配对 PIN。";
          return;
        }
        if (authSubmit) authSubmit.disabled = true;
        if (authErr) authErr.textContent = "";
        try {
          const res = await window.fetch("/api/auth/pair", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ pin }),
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) {
            const errCode = String(data.code || data.error || "");
            let errText = "";
            if (errCode === "pin_locked_out") {
              const retrySec = Number(data.retryAfter ?? data.retry_after);
              const lockSec = Number.isFinite(retrySec) && retrySec > 0 ? retrySec : 60;
              pinLockoutUntilMs = Date.now() + lockSec * 1000;
              errText = Number.isFinite(retrySec) && retrySec > 0
                ? `配对 PIN 连续输错次数过多，已锁定，请在 ${Math.ceil(retrySec)} 秒后重试。`
                : "配对 PIN 连续输错次数过多，已暂时锁定，请稍后重试。";
            } else if (errCode === "pin_not_configured") {
              errText = "服务端尚未配置配对 PIN，请先在本机完成 PIN 初始化。";
            } else {
              errText = String(data.message || data.error || "配对 PIN 校验失败");
            }
            if (authErr) authErr.textContent = errText;
            return;
          }
          hideAuthOverlay(true);
          protectedBootStarted = true;
          const pairEpoch = ++remoteAuthEpoch;
          void loadProjects().finally(() => {
            finishBootLoader(false);
            trySelectDeepLinkTask();
            if (pairEpoch === remoteAuthEpoch && (!overlay || overlay.hidden)) {
              connectEventStream();
              registerServiceWorkerSafely();
              void loadOpsStatus();
              void refreshQuotasApi();
              void loadHostsCatalog();
              if (typeof loadModelsCatalog === "function") void loadModelsCatalog();
              if (typeof loadHostModes === "function") void loadHostModes();
              if (typeof loadPendingDrafts === "function") void loadPendingDrafts();
              if (typeof refreshStageCacheMeter === "function") void refreshStageCacheMeter();
              if (snapshotPollTimer) {
                window.clearTimeout(snapshotPollTimer);
              }
              snapshotPollTimer = window.setTimeout(poll, 8000);
            }
          });
        } catch (_) {
          if (authErr) authErr.textContent = "网络异常，请稍后重试。";
        } finally {
          if (authSubmit) authSubmit.disabled = false;
        }
      });
    }

    if (logoutBtn) {
      logoutBtn.addEventListener("click", async () => {
        const showLogoutError = (msg) => {
          if (typeof showToast === "function") {
            showToast(msg, "error");
            return;
          }
          const toastEl = document.getElementById("v4-toast");
          if (toastEl) {
            toastEl.textContent = msg;
            toastEl.hidden = false;
          } else if (authErr) {
            authErr.textContent = msg;
          }
        };
        try {
          const res = await window.fetch("/api/auth/logout", {
            method: "POST",
            credentials: "same-origin",
          });
          if (!res || !res.ok) {
            const data = res ? await res.json().catch(() => ({})) : {};
            showLogoutError(String(data.message || data.error || "注销远端会话失败，请稍后重试。"));
            return;
          }
          teardownRemoteSessionSync();
          showAuthOverlay("已注销当前远端会话，如需继续请重新配对。");
        } catch (_) {
          showLogoutError("网络异常，注销远端会话失败，请稍后重试。");
        }
      });
    }

    void checkRemoteAuthStatus().then((authState) => {
      if (!authState || !authState.isRemote || authState.authenticated) {
        startProtectedBootSync();
      }
    });
  }

  initMobilePwaAndRemoteAuth();
  updateSessions();
  applyFilter();
  initV5WorkbenchShell();
})();
