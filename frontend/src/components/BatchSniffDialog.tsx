import { useEffect, useMemo, useRef, useState } from "react";
import { batchAdd, batchCheck } from "../api/sites";
import { MAX_BATCH_SNIFF, parseBatchSites } from "../utils/batchSniff";
import { toastError, toastSuccess } from "../utils/toast";
import type { BatchCheckResult } from "../types";

interface BatchSniffDialogProps {
  open: boolean;
  onClose: () => void;
  onAdded?: () => void;
}

const cellStyle: React.CSSProperties = {
  padding: "9px 10px",
  borderBottom: "1px solid var(--glass-border)",
  verticalAlign: "middle",
};

const headCellStyle: React.CSSProperties = {
  ...cellStyle,
  position: "sticky",
  top: 0,
  zIndex: 1,
  background: "var(--bg-elevated)",
  color: "var(--text-secondary)",
  fontSize: 11.5,
  fontWeight: 600,
  textAlign: "left",
  whiteSpace: "nowrap",
};

function statusOf(result: BatchCheckResult): {
  label: string;
  color: string;
  detail: string;
} {
  if (result.exists) {
    return { label: "已存在", color: "var(--warning)", detail: "该 URL 已在站点列表中" };
  }
  if (result.ok) {
    return { label: "可用", color: "var(--success)", detail: "" };
  }
  return {
    label: "不可用",
    color: "var(--danger)",
    detail: result.error || "探测失败",
  };
}

export default function BatchSniffDialog({
  open,
  onClose,
  onAdded,
}: BatchSniffDialogProps) {
  const [batchJson, setBatchJson] = useState("");
  const [results, setResults] = useState<BatchCheckResult[] | null>(null);
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [checking, setChecking] = useState(false);
  const [adding, setAdding] = useState(false);
  const [skippedCount, setSkippedCount] = useState(0);
  const [error, setError] = useState("");
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    if (open) {
      setBatchJson("");
      setResults(null);
      setSelected(new Set());
      setChecking(false);
      setAdding(false);
      setSkippedCount(0);
      setError("");
      setTimeout(() => textareaRef.current?.focus(), 50);
    }
  }, [open]);

  const eligibleIndexes = useMemo(
    () =>
      (results ?? [])
        .map((result, index) => ({ result, index }))
        .filter(({ result }) => result.ok && !result.exists)
        .map(({ index }) => index),
    [results]
  );

  const allEligibleSelected =
    eligibleIndexes.length > 0 && eligibleIndexes.every((index) => selected.has(index));

  if (!open) return null;

  const handleCheck = () => {
    let parsed;
    try {
      parsed = parseBatchSites(batchJson);
    } catch (err) {
      setError(err instanceof Error ? err.message : "解析失败");
      return;
    }
    setError("");
    setSkippedCount(parsed.skipped);
    setChecking(true);
    setResults(null);
    batchCheck(parsed.items)
      .then((response) => {
        setResults(response.results);
        setSelected(
          new Set(
            response.results
              .map((result, index) => ({ result, index }))
              .filter(({ result }) => result.ok && !result.exists)
              .map(({ index }) => index)
          )
        );
      })
      .catch((err) => {
        setError("检测失败：" + (err?.message || "未知错误"));
      })
      .finally(() => setChecking(false));
  };

  const toggleAllEligible = () => {
    setSelected(
      allEligibleSelected ? new Set() : new Set(eligibleIndexes)
    );
  };

  const handleAdd = () => {
    if (!results || selected.size === 0) return;
    const items = results
      .filter((_, index) => selected.has(index))
      .map(({ name, url }) => ({ name, url }));
    setAdding(true);
    setError("");
    batchAdd(items)
      .then((response) => {
        if (response.added === 0) {
          toastError(
            response.results.find((result) => !result.ok)?.error ||
              "没有添加任何站点"
          );
          return;
        }
        const skipped = response.skipped;
        toastSuccess(
          `已添加 ${response.added} 个站点${skipped ? `，跳过 ${skipped} 个` : ""}`
        );
        onAdded?.();
        onClose();
      })
      .catch((err) => {
        toastError("添加失败：" + (err?.message || "未知错误"));
      })
      .finally(() => setAdding(false));
  };

  const failedCount = (results ?? []).filter((r) => !r.exists && !r.ok).length;
  const existsCount = (results ?? []).filter((r) => r.exists).length;
  const availableCount = eligibleIndexes.length;

  return (
    <div
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 2000,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: 16,
        background: "rgba(0,0,0,0.7)",
        backdropFilter: "blur(4px)",
      }}
      onClick={onClose}
      role="presentation"
    >
      <div
        role="dialog"
        aria-modal="true"
        style={{
          width: "100%",
          maxWidth: results ? 980 : 560,
          maxHeight: "88vh",
          borderRadius: 12,
          border: "1px solid var(--glass-border-bright)",
          background: "var(--bg-elevated)",
          boxShadow: "0 20px 60px rgba(0,0,0,0.6)",
          display: "flex",
          flexDirection: "column",
          overflow: "hidden",
          animation: "confirmDialogIn 0.2s ease",
        }}
        onClick={(event) => event.stopPropagation()}
      >
        <style>{`
          @keyframes confirmDialogIn {
            from { opacity: 0; transform: scale(0.96) translateY(8px); }
            to { opacity: 1; transform: scale(1) translateY(0); }
          }
        `}</style>

        <div
          style={{
            padding: "20px 24px",
            borderBottom: "1px solid var(--glass-border)",
          }}
        >
          <h3
            style={{
              margin: 0,
              fontSize: 17,
              fontWeight: 600,
              color: "var(--text-primary)",
            }}
          >
            {results ? "批量嗅探结果" : "批量嗅探站点"}
          </h3>
          <p
            style={{
              margin: "6px 0 0",
              fontSize: 12,
              color: "var(--text-secondary)",
            }}
          >
            {results ? (
              <>
                共 {results.length} 个 · 可用 {availableCount} 个 · 已存在 {existsCount} 个 ·
                不可用 {failedCount} 个
                {skippedCount > 0 ? ` · 已忽略 ${skippedCount} 条无效项` : ""}
              </>
            ) : (
              <>
                支持 TVBox 配置（api_site 对象）或站点数组（api / url 字段），最多{" "}
                {MAX_BATCH_SNIFF} 条。检测只做可达性测试，不会添加站点。
              </>
            )}
          </p>
        </div>

        <div
          className="col"
          style={{
            gap: 12,
            padding: "16px 24px",
            overflowY: "auto",
            flex: 1,
            minHeight: 0,
          }}
        >
          {!results && (
            <>
              <textarea
                ref={textareaRef}
                value={batchJson}
                onChange={(event) => setBatchJson(event.target.value)}
                placeholder={`{\n  "api_site": {\n    "example.com": {\n      "name": "示例站点",\n      "api": "https://example.com/api.php/provide/vod"\n    }\n  }\n}`}
                style={{
                  width: "100%",
                  minHeight: 220,
                  padding: "10px 12px",
                  borderRadius: 6,
                  border: "1px solid var(--glass-border)",
                  background: "var(--bg)",
                  color: "var(--text-primary)",
                  fontSize: 13,
                  fontFamily: "monospace",
                  outline: "none",
                  resize: "vertical",
                }}
              />
              {error && (
                <div style={{ fontSize: 12, color: "var(--danger)" }}>{error}</div>
              )}
            </>
          )}

          {results && (
            <>
              <div
                className="row"
                style={{
                  gap: 10,
                  justifyContent: "space-between",
                  alignItems: "center",
                }}
              >
                <button
                  type="button"
                  onClick={toggleAllEligible}
                  disabled={availableCount === 0 || adding}
                  style={{
                    padding: 0,
                    border: 0,
                    background: "transparent",
                    color: availableCount === 0 ? "var(--text-muted)" : "var(--text-secondary)",
                    fontSize: 12,
                    cursor: availableCount === 0 || adding ? "default" : "pointer",
                  }}
                >
                  {allEligibleSelected ? "取消全选可用项" : "全选可用项"}
                </button>
                <span style={{ fontSize: 12, color: "var(--text-muted)" }}>
                  已选 {selected.size} 个
                </span>
              </div>

              <div
                style={{
                  overflow: "auto",
                  border: "1px solid var(--glass-border)",
                  borderRadius: 8,
                  maxHeight: "48vh",
                }}
              >
                <table
                  style={{
                    width: "100%",
                    minWidth: 760,
                    borderCollapse: "collapse",
                    fontSize: 12.5,
                  }}
                >
                  <thead>
                    <tr>
                      <th style={{ ...headCellStyle, width: 34 }} />
                      <th style={headCellStyle}>名称</th>
                      <th style={headCellStyle}>URL</th>
                      <th style={headCellStyle}>状态</th>
                      <th style={{ ...headCellStyle, width: 90 }}>响应时间</th>
                    </tr>
                  </thead>
                  <tbody>
                    {results.map((result, index) => {
                      const status = statusOf(result);
                      const disabled = !result.ok || result.exists;
                      return (
                        <tr key={`${result.url}-${index}`}>
                          <td style={cellStyle}>
                            <input
                              type="checkbox"
                              checked={selected.has(index)}
                              disabled={disabled || adding}
                              onChange={() => {
                                setSelected((prev) => {
                                  const next = new Set(prev);
                                  if (next.has(index)) next.delete(index);
                                  else next.add(index);
                                  return next;
                                });
                              }}
                              aria-label={`选择 ${result.name}`}
                            />
                          </td>
                          <td style={{ ...cellStyle, maxWidth: 180 }}>
                            <span
                              title={result.name}
                              style={{
                                display: "block",
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                              }}
                            >
                              {result.name}
                            </span>
                          </td>
                          <td style={{ ...cellStyle, maxWidth: 390 }}>
                            <span
                              title={result.url}
                              style={{
                                display: "block",
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                                color: "var(--text-secondary)",
                                fontFamily: "monospace",
                                fontSize: 11.5,
                              }}
                            >
                              {result.url}
                            </span>
                          </td>
                          <td style={{ ...cellStyle, color: status.color }}>
                            <span title={status.detail}>{status.label}</span>
                          </td>
                          <td style={{ ...cellStyle, color: "var(--text-secondary)" }}>
                            {!result.exists && result.latency_ms != null
                              ? `${result.latency_ms} ms`
                              : "—"}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </>
          )}

          {results && error && (
            <div style={{ fontSize: 12, color: "var(--danger)" }}>{error}</div>
          )}
        </div>

        <div
          className="row"
          style={{
            gap: 10,
            justifyContent: "flex-end",
            padding: "14px 24px",
            borderTop: "1px solid var(--glass-border)",
            flexShrink: 0,
          }}
        >
          {results ? (
            <>
              <button
                type="button"
                className="btn"
                onClick={() => {
                  setResults(null);
                  setSelected(new Set());
                  setError("");
                }}
                disabled={adding}
                style={{ minHeight: 38, fontSize: 13 }}
              >
                返回修改
              </button>
              <button
                type="button"
                className="btn"
                onClick={onClose}
                disabled={adding}
                style={{ minHeight: 38, fontSize: 13 }}
              >
                取消
              </button>
              <button
                type="button"
                className="btn btn-primary"
                onClick={handleAdd}
                disabled={adding || selected.size === 0}
                style={{ minHeight: 38, fontSize: 13 }}
              >
                {adding ? "添加中..." : `添加选中的 ${selected.size} 个`}
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                className="btn"
                onClick={onClose}
                style={{ minHeight: 38, fontSize: 13 }}
              >
                关闭
              </button>
              <button
                type="button"
                className="btn btn-primary"
                onClick={handleCheck}
                disabled={checking}
                style={{ minHeight: 38, fontSize: 13 }}
              >
                {checking ? "检测中..." : "开始检测"}
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
