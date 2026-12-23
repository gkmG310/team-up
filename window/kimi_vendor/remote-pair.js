(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const form = $("remote-auth-form"), pinEl = $("remote-auth-pin");
  const errEl = $("remote-auth-error"), btn = $("remote-auth-submit");
  const req = typeof window.fetch === "function" ? window.fetch.bind(window) : fetch.bind(null);
  const setErr = (t) => { if (errEl) errEl.textContent = t; };
  const go = () => {
    const l = window.location;
    if (l && l.pathname === "/remote-pair.html" && typeof l.replace === "function") l.replace("/" + (l.search || ""));
    else if (l && typeof l.reload === "function") l.reload();
  };
  let busy = false;

  const check = async () => {
    try {
      const r = await req("/api/auth/status", { method: "GET", credentials: "same-origin" });
      if (!r.ok) return;
      const d = await r.json().catch(() => null);
      if (!d || typeof d !== "object") return;
      if (d.authenticated === true || (!d.isRemote && !d.remote)) go();
      else if (d.lockedOut === true) setErr("PIN 已锁定，请稍后重试。");
    } catch (_) {}
  };

  if (form && typeof form.addEventListener === "function") {
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      if (busy) return;
      const pin = pinEl ? String(pinEl.value || "").trim() : "";
      if (!pin) { setErr("请输入配对 PIN。"); return; }
      busy = true;
      if (btn) btn.disabled = true;
      setErr("");
      try {
        const r = await req("/api/auth/pair", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pin }),
        });
        const d = await r.json().catch(() => ({}));
        if (r.status === 200 || r.ok) { go(); return; }
        const c = String((d && (d.code || d.reason || d.error)) || "");
        if (c === "pin_locked_out") {
          const s = Number(d.retryAfter);
          setErr(Number.isFinite(s) && s > 0 ? "PIN 已锁定，请 " + Math.ceil(s) + " 秒后重试。" : "PIN 已暂时锁定。");
        } else if (c === "pin_not_configured") setErr("服务端未配置配对 PIN。");
        else if (r.status === 401 || c === "invalid_pin") setErr("配对 PIN 错误，请重试。");
        else setErr("配对失败（" + (r.status || 0) + "），请重试。");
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
