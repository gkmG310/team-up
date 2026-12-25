/* Team Up v0.8.4 Safe Service Worker (static shell only; /api/* & /events are strictly network-only). */
"use strict";

const CACHE_NAME = "teamup-static-shell-v092-r2";
const STATIC_SHELL_PATHS = new Set([
  "/",
  "/index.html",
  "/styles.css",
  "/mobile.css",
  "/manifest.json",
  "/public-projection.js",
  "/dsh-adapter.js",
  "/qr-svg.js",
  "/app.js",
  "/workbench-catalog.js",
  "/workbench-sse.js",
  "/workbench-blueprint.js",
  "/workbench-gantt.js",
  "/workbench-diff.js",
  "/workbench-chat-views.js",
  "/workbench-ops-quota.js",
  "/i18n.js",
  "/locales/zh-CN.js",
  "/locales/en.js",
  "/locales/ja.js",
  "/locales/ko.js",
  "/locales/es.js",
  "/locales/de.js",
  "/window-status.js",
  "/workbench.js"
]);

function isNetworkOnlyPath(pathname) {
  if (!pathname) return true;
  if (pathname.startsWith("/api/")) return true;
  if (pathname === "/events" || pathname.startsWith("/events/")) return true;
  if (pathname === "/snapshot.js") return true;
  return false;
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) =>
      Promise.all(
        Array.from(STATIC_SHELL_PATHS).map((path) =>
          cache.add(path).catch(() => undefined)
        )
      )
    ).catch(() => undefined)
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((key) => key !== CACHE_NAME)
          .map((key) => caches.delete(key))
      )
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (!req || req.method !== "GET") return;

  let url;
  try {
    url = new URL(req.url);
  } catch (_) {
    return;
  }

  if (url.origin !== self.location.origin) return;

  /* Strictly bypass cache for all API endpoints and SSE event streams (network-only). */
  if (isNetworkOnlyPath(url.pathname)) {
    event.respondWith(fetch(req));
    return;
  }

  if (!STATIC_SHELL_PATHS.has(url.pathname)) {
    return;
  }

  const cacheKey = url.pathname;
  event.respondWith(
    fetch(req)
      .then((res) => {
        if (res && res.status === 200 && res.type === "basic" && !res.redirected) {
          const clone = res.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(cacheKey, clone)).catch(() => undefined);
        }
        return res;
      })
      .catch(() => caches.match(cacheKey))
  );
});
