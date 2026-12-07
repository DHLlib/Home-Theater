import type { EnrichmentStats } from "../../types";
import { formatNumber } from "./ops";

const REASON_LABEL: Record<string, string> = {
  no_match: "未找到",
  skipped: "分类跳过",
};

interface EnrichmentPanelProps {
  stats?: EnrichmentStats | null;
  loading: boolean;
  error: boolean;
  onRetry: () => void;
}

export default function EnrichmentPanel({
  stats,
  loading,
  error,
  onRetry,
}: EnrichmentPanelProps) {
  if (error) {
    return (
      <section className="ops-enrich" aria-label="元数据补全">
        <div className="ops-enrich-head">
          <h2>元数据补全</h2>
        </div>
        <p className="ops-enrich-note is-danger">
          状态加载失败
          <button type="button" className="ops-text-btn" onClick={onRetry}>
            重试
          </button>
        </p>
      </section>
    );
  }

  if (loading || !stats) {
    return (
      <section className="ops-enrich" aria-busy="true" aria-label="元数据补全">
        <div className="ops-enrich-head">
          <h2>元数据补全</h2>
          <span className="ops-enrich-state">读取中…</span>
        </div>
      </section>
    );
  }

  const { db, session } = stats;
  const state = stats.auth_failed
    ? { text: "密钥无效，已停用", tone: "is-danger" }
    : !stats.enabled
      ? { text: "未配置密钥", tone: "" }
      : stats.circuit_open
        ? {
            text: `熔断中 · 约 ${Math.ceil(stats.circuit_remaining_seconds / 60)} 分钟`,
            tone: "is-warn",
          }
        : stats.worker_running
          ? { text: "运行中", tone: "" }
          : { text: "未运行", tone: "is-warn" };

  const reasons = Object.entries(db.miss_by_reason)
    .map(([key, value]) => `${REASON_LABEL[key] ?? key} ${formatNumber(value)}`)
    .join(" · ");

  return (
    <section className="ops-enrich" aria-labelledby="ops-enrich-title">
      <div className="ops-enrich-head">
        <h2 id="ops-enrich-title">元数据补全</h2>
        <span className={`ops-enrich-state ${state.tone}`}>{state.text}</span>
      </div>

      <dl className="ops-enrich-facts">
        <div>
          <dt>已匹配</dt>
          <dd>{formatNumber(db.matched_total)}</dd>
        </div>
        <div>
          <dt>近 24 小时</dt>
          <dd>{formatNumber(db.matched_24h)}</dd>
        </div>
        <div>
          <dt>未命中</dt>
          <dd>{formatNumber(db.miss_total)}</dd>
        </div>
        <div>
          <dt>队列 / 等待</dt>
          <dd>
            {formatNumber(stats.queue_size)} / {formatNumber(stats.pending)}
          </dd>
        </div>
      </dl>

      <p className="ops-enrich-note">
        本次运行：命中 {formatNumber(session.matched)} · 未命中{" "}
        {formatNumber(session.missed)} · 跳过 {formatNumber(session.skipped)} ·
        异常 {formatNumber(session.errors)}
        {db.avg_confidence != null && (
          <> · 平均置信度 {db.avg_confidence.toFixed(2)}</>
        )}
      </p>

      {reasons && <p className="ops-enrich-note">未命中原因：{reasons}</p>}

      {db.last_matched_at && (
        <p className="ops-enrich-note">
          最近成功：
          {new Date(`${db.last_matched_at}Z`).toLocaleString("zh-CN")}
        </p>
      )}

      {stats.auth_failed && (
        <p className="ops-enrich-note is-danger">
          密钥无效或已撤销，更新 TMDB_API_KEY 后重启服务。
        </p>
      )}

      {!stats.enabled && (
        <p className="ops-enrich-note">未配置 TMDB_API_KEY，补全不会启动。</p>
      )}
    </section>
  );
}
