/* Zero-build SSE watermark seam for the Team Up workbench.
 *
 * Protocol:
 *   1) Subscription is opened first and `beginSync()` buffers live events.
 *   2) History is fetched to obtain the authoritative cursor/watermark H.
 *   3) `commitHistoryWatermark(H, deliver)` advances the monotonic watermark,
 *      drops buffered duplicates (seq <= H), and drains real new events in
 *      sequence order without losing frames.
 */
(function attachSseWatermark(root) {
  "use strict";

  function normalizeMaxBuffer(value) {
    const parsed = Number(value);
    if (!Number.isFinite(parsed) || parsed <= 0) return 500;
    return Math.floor(parsed);
  }

  function eventIdOf(ev) {
    if (!ev || typeof ev !== "object") return "";
    const raw = ev.id ?? ev.eventId ?? ev.event_id;
    if (typeof raw === "string") return raw.trim();
    if (typeof raw === "number" && Number.isFinite(raw)) return String(raw);
    return "";
  }

  function hasIntegerSeq(ev) {
    return Boolean(ev && typeof ev === "object" && Number.isInteger(ev.seq));
  }

  function createSseWatermarkGate(options) {
    const opts = options && typeof options === "object" ? options : {};
    const maxBuffer = normalizeMaxBuffer(opts.maxBuffer === undefined ? 500 : opts.maxBuffer);
    let watermark = 0;
    let syncing = false;
    let overflow = false;
    let buffer = [];
    const seenIds = new Set();

    function markSeen(key) {
      if (!key) return;
      seenIds.add(key);
    }

    function deliverDirect(ev, deliver) {
      if (!ev || typeof ev !== "object") return false;
      if (hasIntegerSeq(ev)) {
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
    }

    function beginSync() {
      syncing = true;
      overflow = false;
      buffer = [];
    }

    function onSseEvent(ev, deliver) {
      if (!ev || typeof ev !== "object") return;
      if (syncing) {
        buffer.push(ev);
        if (buffer.length > maxBuffer) overflow = true;
        return;
      }
      deliverDirect(ev, deliver);
    }

    function commitHistoryWatermark(historySeq, deliver) {
      if (Number.isInteger(historySeq) && historySeq > watermark) {
        watermark = historySeq;
      }
      syncing = false;
      const buffered = buffer;
      buffer = [];
      let droppedCount = 0;
      let drainedCount = 0;

      const candidates = [];
      for (const ev of buffered) {
        if (!ev || typeof ev !== "object") {
          droppedCount += 1;
          continue;
        }
        if (hasIntegerSeq(ev)) {
          if (ev.seq <= watermark) {
            droppedCount += 1;
            continue;
          }
          candidates.push(ev);
          continue;
        }
        const key = eventIdOf(ev);
        if (key && seenIds.has(key)) {
          droppedCount += 1;
          continue;
        }
        candidates.push(ev);
      }

      const allSequenced = candidates.length > 0 && candidates.every(hasIntegerSeq);
      if (allSequenced) {
        candidates.sort((a, b) => a.seq - b.seq);
      }

      for (const ev of candidates) {
        if (hasIntegerSeq(ev)) {
          if (ev.seq <= watermark) {
            droppedCount += 1;
            continue;
          }
          watermark = ev.seq;
          markSeen(eventIdOf(ev));
          drainedCount += 1;
          if (typeof deliver === "function") deliver(ev);
          continue;
        }
        const key = eventIdOf(ev);
        if (key && seenIds.has(key)) {
          droppedCount += 1;
          continue;
        }
        markSeen(key);
        drainedCount += 1;
        if (typeof deliver === "function") deliver(ev);
      }

      return { watermark, drainedCount, droppedCount, overflow };
    }

    function resetForEpochChange() {
      watermark = 0;
      buffer = [];
      seenIds.clear();
      syncing = false;
      overflow = false;
    }

    return {
      get syncing() { return syncing; },
      get watermark() { return watermark; },
      get overflow() { return overflow; },
      get buffer() { return buffer; },
      get seenIds() { return seenIds; },
      get maxBuffer() { return maxBuffer; },
      beginSync,
      onSseEvent,
      commitHistoryWatermark,
      resetForEpochChange,
    };
  }

  const api = {
    createSseWatermarkGate,
    normalizeMaxBuffer,
  };

  if (root && typeof root === "object") {
    root.TeamUpSseWatermark = api;
    if (typeof root.window !== "undefined" && root.window && root.window !== root) {
      try {
        root.window.TeamUpSseWatermark = api;
      } catch (_) {}
    }
  }
  if (typeof module !== "undefined" && module.exports) {
    try {
      module.exports = api;
    } catch (_) {}
  }
})(
  typeof globalThis !== "undefined"
    ? globalThis
    : (typeof window !== "undefined" ? window : this)
);
