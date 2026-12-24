(function () {
  "use strict";

  const WORKBENCH_URL = "http://127.0.0.1:8766/";
  const MAX_POLL_ATTEMPTS = 24;
  const POLL_INTERVAL_MS = 650;
  const DEFAULT_BOOT_TITLE = "工作台正在准备中";

  const statusTextEl = document.getElementById("status-text");
  const detailTextEl = document.getElementById("detail-text");
  const bootTrackEl = document.getElementById("boot-track");
  const bootBarEl = document.getElementById("boot-bar");
  const recoveryPanelEl = document.getElementById("recovery-panel");
  const retryBtn = document.getElementById("retry-btn");
  const restartBtn = document.getElementById("restart-btn");
  const doctorBtn = document.getElementById("doctor-btn");
  const doctorPanelEl = document.getElementById("doctor-panel");
  const doctorListEl = document.getElementById("doctor-list");

  let pollTimer = null;
  let attempts = 0;
  let pollGeneration = 0;
  let currentProgress = 0.12;

  function clampProgress(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) {
      return currentProgress;
    }
    if (num < 0.08) {
      return 0.08;
    }
    if (num > 1) {
      return 1;
    }
    return num;
  }

  function setProgress(ratio, forceReset) {
    const next = clampProgress(ratio);
    currentProgress = forceReset ? next : Math.max(currentProgress, next);
    if (bootBarEl) {
      bootBarEl.style.transform = "scaleX(" + currentProgress.toFixed(3) + ")";
    }
    if (bootTrackEl) {
      bootTrackEl.setAttribute("aria-valuenow", String(Math.round(currentProgress * 100)));
    }
  }

  function setBootStalled(stalled) {
    if (bootBarEl) {
      bootBarEl.classList.toggle("is-stalled", Boolean(stalled));
    }
  }

  function setRecoveryVisible(visible) {
    if (!recoveryPanelEl) {
      return;
    }
    if (visible) {
      recoveryPanelEl.hidden = false;
      window.requestAnimationFrame(function () {
        recoveryPanelEl.classList.add("is-visible");
      });
    } else {
      recoveryPanelEl.classList.remove("is-visible");
      recoveryPanelEl.hidden = true;
      if (doctorPanelEl) {
        doctorPanelEl.classList.add("hidden");
      }
    }
  }

  function setStatus(title, detail, active) {
    if (statusTextEl && typeof title === "string") {
      statusTextEl.textContent = title;
    }
    if (detailTextEl && typeof detail === "string") {
      detailTextEl.textContent = detail;
    }
    setBootStalled(!active);
  }

  function cancelActivePoll() {
    pollGeneration += 1;
    if (pollTimer) {
      window.clearTimeout(pollTimer);
      pollTimer = null;
    }
    return pollGeneration;
  }

  function invokeTauri(command) {
    const tauriCore = window.__TAURI__ && window.__TAURI__.core;
    if (tauriCore && typeof tauriCore.invoke === "function") {
      return tauriCore.invoke(command);
    }
    return Promise.reject(new Error("Tauri IPC unavailable"));
  }

  function enterWorkbench(targetUrl) {
    setProgress(1, false);
    setBootStalled(false);
    document.body.setAttribute("data-boot-ready", "true");
    window.location.replace(targetUrl || WORKBENCH_URL);
  }

  function renderDoctorReport(report) {
    if (!doctorPanelEl || !doctorListEl) {
      return;
    }
    setRecoveryVisible(true);
    doctorPanelEl.classList.remove("hidden");
    while (doctorListEl.firstChild) {
      doctorListEl.removeChild(doctorListEl.firstChild);
    }

    const checks = Array.isArray(report && report.checks) ? report.checks : [];
    if (checks.length === 0) {
      const empty = document.createElement("li");
      empty.className = "doctor-item";
      empty.textContent = "未返回诊断检查项。";
      doctorListEl.appendChild(empty);
      return;
    }

    checks.forEach(function (item) {
      const li = document.createElement("li");
      li.className = "doctor-item";

      const left = document.createElement("div");
      const name = document.createElement("div");
      name.className = "doctor-item-name";
      name.textContent = String(item.name || "check");

      const detail = document.createElement("div");
      detail.className = "doctor-item-detail";
      detail.textContent = String(item.detail || "");

      left.appendChild(name);
      left.appendChild(detail);

      const pill = document.createElement("span");
      const status = String(item.status || (item.ok ? "ok" : "error")).toLowerCase();
      pill.className = "pill " + (status === "ok" ? "ok" : status === "warn" ? "warn" : "err");
      pill.textContent = status.toUpperCase();

      li.appendChild(left);
      li.appendChild(pill);
      doctorListEl.appendChild(li);
    });
  }

  function runDoctor() {
    const gen = cancelActivePoll();
    setRecoveryVisible(true);
    setStatus("正在执行 Doctor 自检…", "正在检查 Python、Git、本地端口 8766 与 Agent CLI 状态。", true);
    return invokeTauri("run_doctor")
      .then(function (report) {
        if (gen !== pollGeneration) {
          return;
        }
        renderDoctorReport(report);
        const summary = report && report.summary ? report.summary : "自检已完成。";
        setStatus("Doctor 自检完成", summary, false);
      })
      .catch(function (err) {
        if (gen !== pollGeneration) {
          return;
        }
        renderDoctorReport({
          checks: [
            {
              name: "Engine Endpoint",
              ok: false,
              status: "error",
              detail: WORKBENCH_URL + " 无法验证（" + String(err && err.message ? err.message : err) + "）"
            }
          ]
        });
        setStatus("未能连接到本地 Team Up 引擎", "请确认 teamupd 已启动，或点击「重新连接」重试。", false);
      });
  }

  function probeOnce(gen) {
    if (gen !== pollGeneration) {
      return;
    }
    attempts += 1;
    const smoothRatio = 0.14 + 0.76 * (1 - Math.exp(-attempts * 0.22));
    setProgress(smoothRatio, false);
    setStatus(
      DEFAULT_BOOT_TITLE,
      "正在检测本地引擎（第 " + attempts + "/" + MAX_POLL_ATTEMPTS + " 次）",
      true
    );

    invokeTauri("sidecar_status")
      .then(function (status) {
        if (gen !== pollGeneration) {
          return;
        }
        if (status && status.healthy) {
          const targetUrl = status.url || WORKBENCH_URL;
          enterWorkbench(targetUrl);
          return;
        }
        const reason = status && status.last_error ? status.last_error : "waiting for local teamupd on port 8766";
        scheduleNextPoll(gen, reason);
      })
      .catch(function (err) {
        if (gen !== pollGeneration) {
          return;
        }
        scheduleNextPoll(gen, err && err.message ? err.message : "IPC probe failed");
      });
  }

  function scheduleNextPoll(gen, reason) {
    if (gen !== pollGeneration) {
      return;
    }
    if (attempts >= MAX_POLL_ATTEMPTS) {
      setRecoveryVisible(true);
      setStatus("未能连接到本地 Team Up 引擎", "最近状态：" + reason, false);
      runDoctor();
      return;
    }
    pollTimer = window.setTimeout(function () {
      probeOnce(gen);
    }, POLL_INTERVAL_MS);
  }

  function startPolling() {
    const gen = cancelActivePoll();
    attempts = 0;
    document.body.removeAttribute("data-boot-ready");
    setRecoveryVisible(false);
    setProgress(0.12, true);
    setStatus(DEFAULT_BOOT_TITLE, "", true);
    probeOnce(gen);
  }

  if (retryBtn) {
    retryBtn.addEventListener("click", function () {
      startPolling();
    });
  }

  if (doctorBtn) {
    doctorBtn.addEventListener("click", function () {
      runDoctor();
    });
  }

  if (restartBtn) {
    restartBtn.addEventListener("click", function () {
      const gen = cancelActivePoll();
      setStatus("正在重启本地引擎…", "已通过桌面宿主请求重启 sidecar。", true);
      setProgress(0.24, true);
      invokeTauri("restart_sidecar")
        .then(function (status) {
          if (gen !== pollGeneration) {
            return;
          }
          if (status && status.healthy) {
            const targetUrl = status.url || WORKBENCH_URL;
            enterWorkbench(targetUrl);
            return;
          }
          startPolling();
        })
        .catch(function (err) {
          if (gen !== pollGeneration) {
            return;
          }
          setRecoveryVisible(true);
          setStatus("重启引擎失败", String(err && err.message ? err.message : err), false);
          runDoctor();
        });
    });
  }

  window.addEventListener("hashchange", function () {
    if (window.location.hash === "#doctor") {
      runDoctor();
    }
  });

  if (window.location.hash === "#doctor") {
    runDoctor();
  } else {
    startPolling();
  }
})();
