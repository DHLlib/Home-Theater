import type { CrawlerStatsResponse } from "../../types";
import { formatNumber } from "./ops";

interface StatBarProps {
  stats?: CrawlerStatsResponse | null;
  loading: boolean;
  error: boolean;
  onRetry: () => void;
}

export default function StatBar({ stats, loading, error, onRetry }: StatBarProps) {
  if (error) {
    return (
      <div className="ops-stat-error" role="alert">
        <strong>统计加载失败</strong>
        <span>暂时没有返回采集统计</span>
        <button type="button" className="ops-text-btn" onClick={onRetry}>
          重试
        </button>
      </div>
    );
  }
  if (loading || !stats) {
    return (
      <section className="ops-stat-line" aria-busy="true" aria-label="采集统计">
        {[0, 1, 2, 3, 4, 5].map((item) => (
          <div className="ops-stat-item" key={item}>
            <div className="ops-skeleton ops-skeleton-line" style={{ width: 52 }} />
            <div className="ops-skeleton ops-skeleton-line" style={{ width: 86 }} />
          </div>
        ))}
      </section>
    );
  }

  const items = [
    { key: "total", label: "已收录", value: stats.total, tone: "" },
    { key: "detail", label: "已补全", value: stats.with_detail, tone: "" },
    {
      key: "pending",
      label: "待补全",
      value: stats.pending_detail ?? stats.without_detail,
      tone: (stats.pending_detail ?? stats.without_detail) > 0 ? "is-warn" : "",
    },
    {
      key: "upstream",
      label: "上游失败",
      value: stats.upstream_failed ?? 0,
      tone: (stats.upstream_failed ?? 0) > 0 ? "is-danger" : "",
    },
    { key: "aggregated", label: "已聚合", value: stats.aggregated_count, tone: "" },
    {
      key: "disabled",
      label: "禁用遗留",
      value: stats.disabled_without_detail ?? 0,
      tone: "",
    },
  ];

  return (
    <section className="ops-stat-line" aria-label="采集统计">
      {items.map((item) => (
        <div className={`ops-stat-item ${item.tone}`} key={item.key}>
          <span className="ops-stat-label">{item.label}</span>
          <strong className="ops-stat-value">{formatNumber(item.value)}</strong>
        </div>
      ))}
    </section>
  );
}
