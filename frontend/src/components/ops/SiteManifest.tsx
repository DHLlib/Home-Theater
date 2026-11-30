import type { MaintenanceJob, SiteMaintenanceStatus } from "../../types";
import {
  activeJobFor,
  formatNumber,
  formatShortTime,
  healthOf,
  nextCheckText,
  stateLabel,
} from "./ops";

interface SiteManifestProps {
  sites: SiteMaintenanceStatus[];
  jobs: MaintenanceJob[];
  onOpen: (siteId: number) => void;
}

export default function SiteManifest({ sites, jobs, onOpen }: SiteManifestProps) {
  return (
    <div className="ops-manifest-wrap">
      <table className="ops-manifest" aria-label="采集站清单">
        <thead>
          <tr>
            <th>采集站</th>
            <th>健康</th>
            <th className="is-num">待补全</th>
            <th className="is-num">上游失败</th>
            <th className="is-num is-secondary">收录量</th>
            <th className="is-secondary">最近活动</th>
          </tr>
        </thead>
        <tbody>
          {sites.map((site) => {
            const health = healthOf(site);
            const job = activeJobFor(site.site_id, jobs);
            const pending = site.pending_detail ?? site.without_detail ?? 0;
            const upstream = site.upstream_failed ?? 0;
            const status = job ? stateLabel(job.state) : health.text;
            return (
              <tr key={site.site_id}>
                <td>
                  <button
                    type="button"
                    className="ops-manifest-site"
                    onClick={() => onOpen(site.site_id)}
                    title={health.error ?? undefined}
                  >
                    <span>{site.site_name}</span>
                    <small>{site.enabled ? "已启用" : "已禁用"}</small>
                  </button>
                </td>
                <td>
                  <span
                    className={`ops-manifest-status is-${job ? "active" : health.tone}`}
                    title={health.error ?? undefined}
                  >
                    {status}
                  </span>
                </td>
                <td className={`is-num${pending > 0 ? " is-attention" : ""}`}>
                  {pending > 0 ? formatNumber(pending) : "—"}
                </td>
                <td className={`is-num${upstream > 0 ? " is-error" : ""}`}>
                  {upstream > 0 ? formatNumber(upstream) : "—"}
                </td>
                <td className="is-num is-secondary">{formatNumber(site.total)}</td>
                <td className="is-secondary">
                  {job
                    ? stateLabel(job.state)
                    : site.last_crawl_at
                      ? formatShortTime(site.last_crawl_at)
                      : "无记录"}
                  <small>{job ? "" : nextCheckText(site.next_check_at)}</small>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
