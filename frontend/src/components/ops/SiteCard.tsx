import type { MaintenanceJob, SiteMaintenanceStatus } from "../../types";
import {
  cardMeta,
  formatNumber,
  healthOf,
  progressPercent,
  rateText,
} from "./ops";

interface SiteCardProps {
  site: SiteMaintenanceStatus;
  job?: MaintenanceJob;
  deleting?: boolean;
  /** 删除任务的实时状态（如「等待其他任务结束：crawl.full」） */
  deletingMessage?: string;
  onOpen: () => void;
}

export default function SiteCard({
  site,
  job,
  deleting = false,
  deletingMessage,
  onOpen,
}: SiteCardProps) {
  const health = healthOf(site);
  const meta = cardMeta(site, job);
  const disabled = !site.enabled;
  const disabledMissing = site.disabled_without_detail || 0;
  const totalMissing = disabled ? disabledMissing : site.without_detail || 0;
  const pending = disabled ? 0 : site.pending_detail ?? site.without_detail ?? 0;
  const upstream = disabled ? 0 : site.upstream_failed ?? 0;
  return (
    <article
      className={`ops-card${deleting ? " is-deleting" : ""}`}
      aria-busy={deleting || undefined}
    >
      <button
        type="button"
        className="ops-card-open"
        aria-label={`打开 ${site.site_name} 的站点运维`}
        onClick={onOpen}
        disabled={deleting}
      />
      <div className="ops-card-content">
        <div className="ops-card-top">
          <span className={`ops-dot is-${health.tone}`} />
          <span className="ops-card-name">{site.site_name}</span>
          <span
            className={`ops-health is-${health.tone}`}
            title={health.error ?? ""}
          >
            {health.text}
          </span>
        </div>
        <div className="ops-card-mid">
          <span className="ops-pending">
            {disabled ? "禁用遗留" : "待补全"}{" "}
            <b className={pending > 0 ? "is-danger" : ""}>
              {formatNumber(disabled ? disabledMissing : pending)}
            </b>
            {!disabled && upstream > 0 && (
              <span className="ops-upstream">上游失败 {formatNumber(upstream)}</span>
            )}
            <span className="ops-pending-total">
              / {formatNumber(site.total)}
            </span>
          </span>
          <span className="ops-rate">
            {rateText(site.total, site.with_detail, totalMissing)}
          </span>
        </div>
        <div className="ops-progress">
          <i style={{ width: `${progressPercent(site.total, site.with_detail)}%` }} />
        </div>
        <div className={`ops-card-meta${meta.active ? " is-active" : ""}`}>
          {deleting ? deletingMessage || "删除中…" : meta.text}
        </div>
      </div>
    </article>
  );
}
