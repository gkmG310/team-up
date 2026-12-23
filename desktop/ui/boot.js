(function () {
  "use strict";

  const WORKBENCH_URL = "http://127.0.0.1:8766/";
  const MAX_POLL_ATTEMPTS = 24;
  const POLL_INTERVAL_MS = 650;

  const spinnerEl = document.getElementById("spinner");
  const statusTextEl = document.getElementById("status-text");
  const detailTextEl = document.getElementById("detail-text");
  const retryBtn = document.getElementById("retry-btn");
  const restartBtn = document.getElementById("restart-btn");
  const doctorBtn = document.getElementById("doctor-btn");
  const doctorPanelEl = document.getElementById("doctor-panel");
  const doctorListEl = document.getElementById("doctor-list");

  let pollTimer = null;
  let attempts = 0;
  let pollGeneration = 0;

  function setStatus(title, detail, spinning) {
    if (statusTextEl) {
      statusTextEl.textContent = title;
    }
    if (detailTextEl) {
      detailTextEl.textContent = detail;
    }
    if (spinnerEl) {
      spinnerEl.classList.toggle("hidden", !spinning);
    }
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

  function renderDoctorReport(report) {
    if (!doctorPanelEl || !doctorListEl) {
      return;
    }
    doctorPanelEl.classList.remove("hidden");
    while (doctorListEl.firstChild) {
      doctorListEl.removeChild(doctorListEl.firstChild);
    }

    const checks = Array.isArray(report && report.checks) ? report.checks : [];
    if (checks.length === 0) {
      const empty = document.createElement("li");
      empty.className = "doctor-item";
      empty.textContent = "No diagnostic checks returned.";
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
    setStatus("Running Doctor self-check...", "Inspecting Python, Git, local port 8766, and agent CLIs.", true);
    return invokeTauri("run_doctor")
      .then(function (report) {
        if (gen !== pollGeneration) {
          return;
        }
        renderDoctorReport(report);
        const summary = report && report.summary ? report.summary : "Self-check complete.";
        setStatus("Doctor self-check finished", summary, false);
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
              detail: WORKBENCH_URL + " could not be verified (" + String(err && err.message ? err.message : err) + ")"
            }
          ]
        });
        setStatus("Local Team Up engine did not respond", "Start teamupd or click Retry Connection.", false);
      });
  }

  function probeOnce(gen) {
    if (gen !== pollGeneration) {
      return;
    }
    attempts += 1;
    setStatus(
      "Starting local Team Up workbench...",
      "Checking local engine via Tauri IPC (attempt " + attempts + "/" + MAX_POLL_ATTEMPTS + ")",
      true
    );

    invokeTauri("sidecar_status")
      .then(function (status) {
        if (gen !== pollGeneration) {
          return;
        }
        if (status && status.healthy) {
          const targetUrl = status.url || WORKBENCH_URL;
          setStatus("Team Up engine is ready", "Opening workbench at " + targetUrl, false);
          window.location.replace(targetUrl);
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
      setStatus("Could not reach local Team Up engine", "Last status: " + reason, false);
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
      setStatus("Restarting local Team Up engine...", "Requesting sidecar restart via Rust host.", true);
      invokeTauri("restart_sidecar")
        .then(function (status) {
          if (gen !== pollGeneration) {
            return;
          }
          if (status && status.healthy) {
            const targetUrl = status.url || WORKBENCH_URL;
            setStatus("Team Up engine restarted", "Opening workbench at " + targetUrl, false);
            window.location.replace(targetUrl);
            return;
          }
          startPolling();
        })
        .catch(function (err) {
          if (gen !== pollGeneration) {
            return;
          }
          setStatus("Restart failed", String(err && err.message ? err.message : err), false);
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
