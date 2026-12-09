import type { CrawlerStatsResponse } from "../../types";
import { formatNumber } from "./ops";

interface StatBarProps {
  stats?: CrawlerStatsResponse | null;
  loading: boolean;
  error: boolean;
  onRetry: () => void;
}

interface StatItem {
  key: string;
  label: string;
  value: number;
  tone: "" | "is-warn" | "is-danger";
}

/**
 * 采集统计是数据摘要，不是一组 KPI 卡：按「收录 / 质量 / 异常」三段分栏，
 * 段名只在窄屏掉行后承担分隔作用，宽屏靠段间留白与竖线。
 */
export default function StatBar({ stats, loading, error, onRetry }: StatBarProps) {
  if (error) {
    return (
      <section className="ops-stat-line ops-stat-error" role="alert">
        <strong>统计加载失败</strong>
        <span>暂时没有返回采集统计</span>
        <button type="button" className="ops-text-btn" onClick={onRetry}>
          重试
        </button>
      </section>
    );
  }

  const busy = loading || !stats;
  const pending = stats?.pending_detail ?? stats?.without_detail ?? 0;
  const upstream = stats?.upstream_failed ?? 0;

  const groups: { id: string; label: string; items: StatItem[] }[] = [
    {
      id: "library",
      label: "收录",
      items: [
        { key: "total", label: "已收录", value: stats?.total ?? 0, tone: "" },
        { key: "detail", label: "已补全", value: stats?.with_detail ?? 0, tone: "" },
      ],
    },
    {
      id: "quality",
      label: "质量",
      items: [
        { key: "aggregated", label: "已聚合", value: stats?.aggregated_count ?? 0, tone: "" },
        { key: "pending", label: "待补全", value: pending, tone: pending > 0 ? "is-warn" : "" },
      ],
    },
    {
      id: "trouble",
      label: "异常",
      items: [
        { key: "upstream", label: "上游失败", value: upstream, tone: upstream > 0 ? "is-danger" : "" },
        {
          key: "disabled",
          label: "禁用遗留",
          value: stats?.disabled_without_detail ?? 0,
          tone: "",
        },
      ],
    },
  ];

  return (
    <section
      className="ops-stat-line"
      aria-label="采集统计"
      aria-busy={busy || undefined}
    >
      {groups.map((group) => (
        <div className="ops-stat-group" key={group.id}>
          <span className="ops-stat-group-label">{group.label}</span>
          {group.items.map((item) =>
            busy ? (
              <div className="ops-stat-item" key={item.key}>
                <span className="ops-stat-label">{item.label}</span>
                <span className="ops-skeleton ops-stat-skeleton" />
              </div>
            ) : (
              <div className={`ops-stat-item ${item.tone}`.trim()} key={item.key}>
                <span className="ops-stat-label">{item.label}</span>
                <strong className="ops-stat-value">{formatNumber(item.value)}</strong>
              </div>
            )
          )}
        </div>
      ))}
    </section>
  );
}
