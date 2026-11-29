/**
 * 轻量运行时性能观测：只采集 LCP / CLS / INP，开发环境或 ?perf=1 时打印。
 * 不引入第三方分析 SDK，也不发网络请求。
 */

type LayoutShiftEntry = PerformanceEntry & {
  value?: number;
  hadRecentInput?: boolean;
};

type EventTimingEntry = PerformanceEntry & { duration?: number };

let started = false;

export function initPerfObservers() {
  if (started || typeof window === "undefined") return;
  const params = new URLSearchParams(window.location.search);
  const isDev = (import.meta as { env?: { DEV?: boolean } }).env?.DEV === true;
  if (!isDev && !params.has("perf")) return;
  if (typeof PerformanceObserver === "undefined") return;
  started = true;

  const metrics = { lcp: 0, cls: 0, inp: 0 };
  const observe = (type: string, callback: (entry: PerformanceEntry) => void) => {
    try {
      if (
        PerformanceObserver.supportedEntryTypes &&
        !PerformanceObserver.supportedEntryTypes.includes(type)
      ) {
        return;
      }
      const observer = new PerformanceObserver((list) => {
        for (const entry of list.getEntries()) callback(entry);
      });
      observer.observe({ type, buffered: true } as PerformanceObserverInit);
    } catch {
      // 老浏览器不支持某个 entry 类型时静默跳过
    }
  };

  observe("largest-contentful-paint", (entry) => {
    metrics.lcp = Math.round(entry.startTime);
  });
  observe("layout-shift", (entry) => {
    const shift = entry as LayoutShiftEntry;
    if (!shift.hadRecentInput) metrics.cls += shift.value ?? 0;
  });
  observe("event", (entry) => {
    const timing = entry as EventTimingEntry;
    metrics.inp = Math.max(metrics.inp, Math.round(timing.duration ?? 0));
  });

  const report = () => {
    console.info(
      `[perf] LCP=${metrics.lcp}ms CLS=${metrics.cls.toFixed(3)} INP=${metrics.inp}ms`
    );
  };
  window.addEventListener("pagehide", report, { once: true });
  document.addEventListener(
    "visibilitychange",
    () => {
      if (document.visibilityState === "hidden") report();
    },
    { once: true }
  );
}
