// 只读窗口在线/断连状态与自动刷新。无需手动刷新。
(function () {
  "use strict";
  var meta = window.SANYUAN_WINDOW_META || {};
  var sample = window.SANYUAN_SAMPLE;
  var lastSnapshotText = sample ? JSON.stringify(sample) : "";
  var lastSuccessAt = meta.lastSuccessAt || "";
  var badge = null;
  var bootLoader = document.getElementById("v5-boot-loader");
  if (bootLoader) {
    bootLoader.hidden = true;
    bootLoader.setAttribute("data-boot-ready", "true");
    if (bootLoader.dataset) bootLoader.dataset.bootReady = "true";
  }

  function formatTime(value) {
    if (!value) return "未记录";
    var date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    return date.toLocaleTimeString("zh-CN", { hour12: false });
  }

  function ensureBadge() {
    if (badge && badge.isConnected) return badge;
    var host = document.querySelector(".header-actions");
    if (!host) return null;
    badge = document.createElement("span");
    badge.id = "window-health";
    badge.className = "status-badge";
    badge.setAttribute("role", "status");
    host.insertBefore(badge, host.firstChild);
    return badge;
  }

  function update(online, last) {
    if (last) lastSuccessAt = last;
    var node = ensureBadge();
    if (!node) return;
    node.className = "status-badge " + (online ? "status-delivered" : "status-needs-verification");
    node.textContent = online
      ? "在线 · 最后成功 " + formatTime(lastSuccessAt)
      : "离线 · 缓存最后成功 " + formatTime(lastSuccessAt);
  }

  update(Boolean(meta.online), lastSuccessAt);

  async function poll() {
    try {
      var response = await fetch("/api/board/snapshot?ts=" + Date.now(), { cache: "no-store" });
      var payload = await response.json();
      if (!response.ok || !payload.ok) {
        update(false, payload.lastSuccessAt || lastSuccessAt);
        return;
      }
      update(payload.online === true && payload.stale !== true,
             payload.lastSuccessAt || lastSuccessAt);
      var nextText = payload.snapshot ? JSON.stringify(payload.snapshot) : "";
      if (nextText && nextText !== lastSnapshotText) {
        window.location.reload();
      }
    } catch (_) {
      update(false, lastSuccessAt);
    }
  }

  window.setInterval(poll, 2000);
})();
