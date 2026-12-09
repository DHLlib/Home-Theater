import { useMemo, type ReactNode } from "react";
import type {
  CrawlerStatsResponse,
  MaintenanceChannelSummary,
  MaintenanceJob,
  SiteMaintenanceStatus,
} from "../../types";
import {
  formatNumber,
  formatShortTime,
  healthOf,
  isActiveJob,
  jobBrief,
  kindLabel,
  sortSites,
  stateLabel,
  triggerLabel,
} from "./ops";

interface OpsOverviewProps {
  stats?: CrawlerStatsResponse | null;
  sites: SiteMaintenanceStatus[];
  jobs: MaintenanceJob[];
  activeJobs: MaintenanceJob[];
  channel?: MaintenanceChannelSummary;
  sitesLoading: boolean;
  sitesError: boolean;
  jobsLoading: boolean;
  jobsError: boolean;
  queue?: { active: number; running: number; waiting: number; queued: number };
  cancellingId: string | null;
  siteActions: ReactNode;
  onOpenSite: (siteId: number) => void;
  onShowSites: () => void;
  onShowAttention: () => void;
  onShowDisabled: () => void;
  onShowTasks: () => void;
  onCancel: (job: MaintenanceJob) => void;
}

function CurrentRun({
  jobs,
  sites,
  channel,
  queue,
  loading,
  error,
  cancellingId,
  onCancel,
  onShowTasks,
}: Pick<
  OpsOverviewProps,
  "jobs" | "sites" | "channel" | "queue" | "cancellingId" | "onCancel" | "onShowTasks"
> & { jobs: MaintenanceJob[]; loading: boolean; error: boolean }) {
  const active = jobs.filter(isActiveJob);
  const job = active[0];
  const queueActive = queue?.active ?? 0;
  const runningWithoutDetail = !job && !loading && !error && queueActive > 0;
  const site = job?.site_id != null
    ? sites.find((item) => item.site_id === job.site_id)
    : undefined;
  const title = error
    ? "任务记录加载失败"
    : loading
    ? "正在读取任务状态…"
    : !job && queueActive > 0
      ? `有 ${queueActive} 个任务正在运行`
      : job
      ? `${kindLabel(job.kind)} · ${
          job.kind === "site.bootstrap"
            ? "新站批次"
            : site?.site_name ?? (job.site_id != null ? `站点 ${job.site_id}` : "全部站点")
        }`
      : "当前没有活动任务";
  const total = job?.progress_total || 0;
  const done = job?.progress_completed || 0;
  const progress = total > 0 ? `${done} / ${total}` : null;
  const percent = total > 0 ? Math.min(100, (done / total) * 100) : 0;
  const running =
    job?.state === "running" && total > 0 ? "opsDeterminate" : "opsIndeterminate";

  return (
    <section
      className={`ops-current${job || runningWithoutDetail ? " is-active" : ""}`}
      aria-labelledby="ops-current-title"
      aria-live="polite"
    >
      <div className="ops-current-main">
        <h2 id="ops-current-title">{title}</h2>
        <p>
          {error
            ? "暂时无法获取任务状态，可刷新后重试"
            : loading
            ? "正在读取活动任务与通道状态"
            : !job && queueActive > 0
              ? "任务详情正在刷新，可进入任务页查看"
            : job?.wait_reason ||
              (job?.state === "running"
                ? "任务正在执行，状态会自动更新"
                : job?.state === "queued"
                  ? "任务已排队，等待空闲通道"
                  : job?.state === "waiting"
                    ? "等待资源释放后自动继续"
                    : "可以发起补全、刮削或清理")}
        </p>
        {job && job.state === "running" && (
          <div
            className={`ops-current-track is-${running}`}
            role="progressbar"
            aria-label="任务进度"
            aria-valuemin={0}
            aria-valuemax={total > 0 ? total : undefined}
            aria-valuenow={total > 0 ? done : undefined}
            aria-valuetext={progress ?? "扫描中"}
          >
            <i style={total > 0 ? { width: `${percent}%` } : undefined} />
          </div>
        )}
      </div>
      <dl className="ops-current-facts">
        <div>
          <dt>{channel ? "采集通道" : "活动任务"}</dt>
          <dd>{channel ? `${channel.active}/${channel.limit}` : active.length}</dd>
        </div>
        <div>
          <dt>触发方式</dt>
          <dd>{job ? triggerLabel(job.trigger) : "—"}</dd>
        </div>
        <div>
          <dt>开始时间</dt>
          <dd>{job ? formatShortTime(job.created_at) : "—"}</dd>
        </div>
      </dl>
      <div className="ops-current-actions">
        <span className="ops-current-state">
          {error
            ? "不可用"
            : loading
              ? "加载中"
              : job
                ? stateLabel(job.state)
                : queueActive > 0
                  ? "运行中"
                  : "空闲"}
          {progress ? ` · ${progress}` : ""}
        </span>
        {!loading && !error && job ? (
          <button
            type="button"
            className="btn ops-current-cancel"
            disabled={cancellingId === job.id || job.cancel_requested}
            onClick={() => onCancel(job)}
          >
            {cancellingId === job.id || job.cancel_requested ? "取消中…" : "取消任务"}
          </button>
        ) : null}
        {active.length > 1 && (
          <button type="button" className="ops-current-more" onClick={onShowTasks}>
            另 {active.length - 1} 项
          </button>
        )}
        {!job && queueActive > 0 && (
          <button type="button" className="ops-current-more" onClick={onShowTasks}>
            查看任务
          </button>
        )}
      </div>
    </section>
  );
}

export default function OpsOverview({
  stats,
  sites,
  jobs,
  activeJobs,
  channel,
  sitesLoading,
  sitesError,
  jobsLoading,
  jobsError,
  queue,
  cancellingId,
  siteActions,
  onOpenSite,
  onShowSites,
  onShowAttention,
  onShowDisabled,
  onShowTasks,
  onCancel,
}: OpsOverviewProps) {
  const nameById = useMemo(
    () => new Map(sites.map((site) => [site.site_id, site.site_name])),
    [sites]
  );
  const attention = useMemo(
    () =>
      sortSites(
        sites.filter((site) => {
          if (!site.enabled) return false;
          if (activeJobs.some((job) => job.site_id === site.site_id)) return false;
          const pending = site.pending_detail ?? site.without_detail ?? 0;
          const upstream = site.upstream_failed ?? 0;
          return (
            healthOf(site).tone === "bad" ||
            !site.last_crawl_at ||
            pending > 0 ||
            upstream > 0
          );
        }),
        "attention",
        []
      ),
    [activeJobs, sites]
  );
  const sitePreview = useMemo(
    () => sortSites(sites, "attention", jobs).slice(0, 5),
    [jobs, sites]
  );
  const recentEvents = useMemo(() => {
    type Event = {
      id: string;
      title: string;
      status: string;
      detail: string;
      time: string;
      priority?: number;
    };
    const jobEvents: Event[] = jobs.map((job) => {
      const name =
        job.site_id != null
          ? nameById.get(job.site_id) ?? `站点 ${job.site_id}`
          : job.kind === "site.bootstrap"
            ? "新站批次"
            : "全部站点";
      const brief = jobBrief(job);
      return {
        id: job.id,
        title: kindLabel(job.kind),
        status: stateLabel(job.state),
        detail: `${name}${brief ? ` · ${brief}` : ""}`,
        time: job.created_at,
      };
    });
    const siteEvents: Event[] = [];
    for (const site of sites) {
      const health = (site.health ?? {}) as {
        last_probe_at?: string;
        last_probe_error?: string | null;
      };
      const tone = healthOf(site).tone;
      const upstream = site.upstream_failed ?? 0;
      if (tone !== "bad" && upstream === 0) continue;
      siteEvents.push({
        id: `site-${site.site_id}`,
        title: site.site_name,
        status: tone === "bad" ? "异常" : "上游失败",
        detail:
          health.last_probe_error ||
          (upstream > 0 ? `上游失败 ${formatNumber(upstream)}` : "状态需要处理"),
        time: health.last_probe_at || site.last_crawl_at || "",
        priority: upstream + (tone === "bad" ? 1000 : 0),
      });
    }
    // 给真实站点异常保留两个位置，避免被密集的定时任务全部挤掉。
    const strongestSites = siteEvents
      .toSorted((a, b) => (b.priority ?? 0) - (a.priority ?? 0))
      .slice(0, 2);
    const pool = strongestSites.length
      ? [...jobEvents.slice(0, 3), ...strongestSites]
      : jobEvents.slice(0, 5);
    return pool
      .toSorted(
        (a, b) =>
          new Date(b.time).getTime() - new Date(a.time).getTime()
      )
      .slice(0, 5);
  }, [jobs, nameById, sites]);
  const disabledMissing = stats?.disabled_without_detail ?? 0;
  const activeSiteCount = Math.max(
    sites.filter((site) =>
      activeJobs.some((job) => job.site_id === site.site_id)
    ).length,
    queue?.active ?? 0
  );
  const disabledCount = sites.filter((site) => !site.enabled).length;

  return (
    <div className="ops-overview" id="ops-panel-overview" role="tabpanel" aria-labelledby="ops-tab-overview">
      <CurrentRun
        jobs={jobs}
        sites={sites}
        channel={channel}
        loading={jobsLoading}
        error={jobsError}
        queue={queue}
        cancellingId={cancellingId}
        onCancel={onCancel}
        onShowTasks={onShowTasks}
      />

      <div className="ops-overview-grid">
        <section className="ops-work-panel" aria-labelledby="ops-attention-title">
          <div className="ops-work-panel-head">
            <h2 id="ops-attention-title">需要处理</h2>
            <span>{attention.length + (disabledMissing > 0 ? 1 : 0)} 项</span>
          </div>
          <div className="ops-attention-list">
            {sitesError ? (
              <div className="ops-work-empty">站点状态加载失败，请刷新后重试</div>
            ) : sitesLoading ? (
              [0, 1, 2].map((item) => (
                <div className="ops-skeleton ops-skeleton-line" key={item} />
              ))
            ) : (
              <>
                {attention.slice(0, 4).map((site) => {
                  const health = healthOf(site);
                  const job = activeJobs.find((item) => item.site_id === site.site_id);
                  const upstream = site.upstream_failed ?? 0;
                  const pending = site.pending_detail ?? site.without_detail ?? 0;
                  const detail = job
                    ? `${kindLabel(job.kind)} · ${stateLabel(job.state)}`
                    : health.tone === "bad"
                      ? upstream > 0
                        ? `上游失败 ${formatNumber(upstream)} · 等待源站恢复`
                        : health.error || "最近一次探测失败"
                      : !site.last_crawl_at
                        ? "尚无刮削记录"
                        : `待补全 ${formatNumber(pending)}${upstream > 0 ? ` · 上游失败 ${formatNumber(upstream)}` : ""}`;
                  return (
                    <button
                      type="button"
                      className="ops-attention-item"
                      key={site.site_id}
                      onClick={() => onOpenSite(site.site_id)}
                    >
                      <span className="ops-attention-name">{site.site_name}</span>
                      <span className={`ops-attention-status is-${health.tone}`}>
                        {job ? stateLabel(job.state) : health.text}
                      </span>
                      <span className="ops-attention-detail">{detail}</span>
                    </button>
                  );
                })}
                {disabledMissing > 0 && (
                  <button type="button" className="ops-attention-item" onClick={onShowDisabled}>
                    <span className="ops-attention-name">禁用站点遗留</span>
                    <span className="ops-attention-status is-muted">{formatNumber(disabledMissing)}</span>
                    <span className="ops-attention-detail">不参与补全，可在站点管理中处理</span>
                  </button>
                )}
                {attention.length === 0 && disabledMissing === 0 && (
                  <div className="ops-work-empty">当前没有需要处理的异常</div>
                )}
              </>
            )}
          </div>
          <div className="ops-work-panel-foot">
            <span>
              采集站 {sites.length} · 任务中 {activeSiteCount} · 已禁用 {disabledCount}
              {attention.length > 4 ? ` · 另 ${attention.length - 4} 项` : ""}
            </span>
            <button type="button" className="ops-inline-link" onClick={onShowAttention}>
              查看需关注
            </button>
          </div>
        </section>

        <section className="ops-work-panel ops-site-preview" aria-labelledby="ops-site-preview-title">
          <div className="ops-work-panel-head">
            <h2 id="ops-site-preview-title">采集站概况</h2>
            <button type="button" className="ops-inline-link" onClick={onShowSites}>
              全部 {sites.length}
            </button>
          </div>
          <div className="ops-site-table-wrap">
            <table className="ops-site-table">
              <thead>
                <tr>
                  <th>站点</th>
                  <th>状态</th>
                  <th className="is-num">待补全</th>
                  <th className="is-num">上游失败</th>
                </tr>
              </thead>
              <tbody>
                {sitesLoading
                  ? [0, 1, 2].map((row) => (
                      <tr key={row}>
                        <td colSpan={4}>
                          <div
                            className="ops-skeleton ops-skeleton-line"
                            style={{ width: "72%" }}
                          />
                        </td>
                      </tr>
                    ))
                  : sitePreview.map((site) => {
                  const health = healthOf(site);
                  const pending = site.pending_detail ?? site.without_detail ?? 0;
                  const upstream = site.upstream_failed ?? 0;
                  return (
                    <tr key={site.site_id}>
                      <td>
                        <button
                          type="button"
                          className="ops-overview-site-link"
                          onClick={() => onOpenSite(site.site_id)}
                        >
                          {site.site_name}
                        </button>
                      </td>
                      <td>
                        <span className={`ops-table-status is-${health.tone}`} title={health.error ?? undefined}>
                          {health.text}
                        </span>
                      </td>
                      <td className={`is-num${pending > 0 ? " is-attention" : ""}`}>
                        {pending > 0 ? formatNumber(pending) : "—"}
                      </td>
                      <td className={`is-num${upstream > 0 ? " is-error" : ""}`}>
                        {upstream > 0 ? formatNumber(upstream) : "—"}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {sitesError && (
              <div className="ops-work-empty">站点状态加载失败，请刷新后重试</div>
            )}
            {!sitesLoading && !sitesError && sites.length === 0 && (
              <div className="ops-work-empty">添加采集站后，这里会显示健康与补全状态</div>
            )}
          </div>
          <div className="ops-site-preview-actions">{siteActions}</div>
        </section>

        <section className="ops-work-panel" aria-labelledby="ops-recent-title">
          <div className="ops-work-panel-head">
            <h2 id="ops-recent-title">最近变更</h2>
            <button type="button" className="ops-inline-link" onClick={onShowTasks}>
              任务记录
            </button>
          </div>
          {jobsLoading ? (
            <div className="ops-work-empty">正在加载任务记录…</div>
          ) : jobsError ? (
            <div className="ops-work-empty">任务记录加载失败，可刷新后重试</div>
          ) : recentEvents.length > 0 ? (
            <ol className="ops-recent-list">
              {recentEvents.map((event, index) => (
                <li key={event.id} className={index === 0 ? "is-latest" : undefined}>
                  <div className="ops-recent-title">
                    <strong>{event.title}</strong>
                    <span>{event.status}</span>
                  </div>
                  <p>{event.detail}</p>
                  <time dateTime={event.time || undefined}>
                    {index === 0 ? "最新记录 · " : ""}
                    {formatShortTime(event.time)}
                  </time>
                </li>
              ))}
            </ol>
          ) : (
            <div className="ops-work-empty">还没有任务记录</div>
          )}
        </section>
      </div>
    </div>
  );
}
