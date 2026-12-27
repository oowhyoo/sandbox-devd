(() => {
  'use strict';
  if (window.top !== window || window.__GAUTO_PERF_MAIN_INSTALLED__) return;
  window.__GAUTO_PERF_MAIN_INSTALLED__ = true;

  const nativeRaf = window.requestAnimationFrame.bind(window);
  const nativeCaf = window.cancelAnimationFrame.bind(window);
  const FRAME_MS = 250;
  const queue = new Map();
  let nextId = 1000000;
  let timer = null;

  function isLowPower() {
    return document.documentElement?.dataset?.gautoLowPower === '1';
  }

  function flush() {
    timer = null;
    const batch = Array.from(queue.entries());
    queue.clear();
    const ts = performance.now();
    for (const [, cb] of batch) {
      try {
        cb(ts);
      } catch (err) {
        setTimeout(() => { throw err; }, 0);
      }
    }
  }

  window.requestAnimationFrame = function throttledRaf(cb) {
    if (typeof cb !== 'function' || !isLowPower()) return nativeRaf(cb);
    const id = ++nextId;
    queue.set(id, cb);
    if (!timer) timer = setTimeout(flush, FRAME_MS);
    return id;
  };

  window.cancelAnimationFrame = function throttledCaf(id) {
    if (queue.delete(id)) {
      if (queue.size === 0 && timer) {
        clearTimeout(timer);
        timer = null;
      }
      return;
    }
    nativeCaf(id);
  };
})();
