(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const form = $("remote-auth-form"), pinInput = $("remote-auth-pin");
  const authErr = $("remote-auth-error"), btn = $("remote-auth-submit");
  const req = typeof window.fetch === "function" ? window.fetch.bind(window) : fetch.bind(null);
  const setErr = (t) => { if (authErr) authErr.textContent = t; };
  let busy = false;

  const check = async () => {
    try {
      const res = await req("/api/auth/status", { method: "GET", credentials: "same-origin" });
      if (!res.ok) return;
      const d = await res.json().catch(() => null);
      if (!d || typeof d !== "object") return;
      if (d.authenticated === true || (!d.isRemote && !d.remote)) window.location.reload();
      else if (d.lockedOut === true) setErr("PIN 已锁定，请稍后重试。");
    } catch (_) {}
  };

  if (form && typeof form.addEventListener === "function") {
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      if (busy) return;
      const pin = pinInput ? String(pinInput.value || "").trim() : "";
      if (!pin) { setErr("请输入配对 PIN。"); return; }
      busy = true;
      if (btn) btn.disabled = true;
      setErr("");
      try {
        const res = await req("/api/auth/pair", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pin }),
        });
        const d = await res.json().catch(() => ({}));
        if (res.status === 200 || res.ok) { window.location.reload(); return; }
        const code = String((d && (d.code || d.reason || d.error)) || "");
        if (code === "pin_locked_out") {
          const sec = Number(d.retryAfter);
          setErr(Number.isFinite(sec) && sec > 0 ? "PIN 已锁定，请在 " + Math.ceil(sec) + " 秒后重试。" : "PIN 已暂时锁定。");
        } else if (code === "pin_not_configured") {
          setErr("服务端未配置配对 PIN，请先在本机初始化。");
        } else if (res.status === 401 || code === "invalid_pin") {
          setErr("配对 PIN 错误，请重新输入。");
        } else {
          setErr("配对失败（" + (res.status || 0) + "），请重试。");
        }
      } catch (_) {
        setErr("网络异常，请重试。");
      } finally {
        busy = false;
        if (btn) btn.disabled = false;
      }
    });
  }
  void check();
})();
