import { toastError } from "../utils/toast";

export class ApiError extends Error {
  constructor(public status: number, public detail: string) {
    super(detail);
  }
}

const DEFAULT_TIMEOUT = 30000;

async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  timeoutMs?: number,
  signal?: AbortSignal,
  silent = false
): Promise<T> {
  const effectiveTimeout = timeoutMs ?? DEFAULT_TIMEOUT;
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | null = null;
  let timedOut = false;
  const onExternalAbort = () => controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener("abort", onExternalAbort, { once: true });
  }
  if (effectiveTimeout > 0) {
    timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, effectiveTimeout);
  }
  const opts: RequestInit = { method, headers: {}, signal: controller.signal };
  if (body) {
    opts.headers = { "Content-Type": "application/json" };
    opts.body = JSON.stringify(body);
  }
  try {
    const resp = await fetch(path, opts);
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      // 后端有两种错误格式：{detail: "..."} 与统一错误体 {code, message, details}
      const detail =
        typeof data.detail === "string"
          ? data.detail
          : typeof data.message === "string"
            ? data.message
            : data.msg || JSON.stringify(data.detail || data);
      const err = new ApiError(resp.status, detail || `${resp.status} error`);
      if (!silent) toastError(err.detail);
      throw err;
    }
    return resp.json();
  } catch (err) {
    if (err instanceof ApiError) {
      throw err;
    }
    // Query 切换主动取消时不要弹「请求超时」；只有内部 timeout 才提示。
    if (signal?.aborted) {
      throw err;
    }
    const isAbort = err instanceof DOMException && err.name === "AbortError";
    const isNetwork = err instanceof TypeError;
    if (isAbort) {
      if (timedOut && !silent) {
        toastError("请求超时，请检查后端服务是否响应");
      }
    } else if (isNetwork) {
      if (!silent) {
        toastError("无法连接到后端服务，请先启动后端（./start-dev.ps1 或 cd backend && uvicorn ...）");
      }
    } else if (!silent) {
      toastError("请求异常，请稍后重试");
    }
    throw err;
  } finally {
    if (timer) clearTimeout(timer);
    signal?.removeEventListener("abort", onExternalAbort);
  }
}

export const get = <T>(path: string, timeoutMs?: number, signal?: AbortSignal) =>
  request<T>("GET", path, undefined, timeoutMs, signal);
/** 附属请求用：失败只返回 None 语义，不弹 toast（例如详情页的 TMDB 补充信息）。 */
export const getSilent = <T>(
  path: string,
  timeoutMs?: number,
  signal?: AbortSignal
) => request<T>("GET", path, undefined, timeoutMs, signal, true);
export const post = <T>(path: string, body?: unknown, timeoutMs?: number) =>
  request<T>("POST", path, body, timeoutMs);
export const put = <T>(path: string, body?: unknown, timeoutMs?: number) =>
  request<T>("PUT", path, body, timeoutMs);
export const patch = <T>(path: string, body?: unknown, timeoutMs?: number) =>
  request<T>("PATCH", path, body, timeoutMs);
export const del = <T>(path: string, timeoutMs?: number) => request<T>("DELETE", path, undefined, timeoutMs);
export const delWithBody = <T>(path: string, body?: unknown, timeoutMs?: number) =>
  request<T>("DELETE", path, body, timeoutMs);
