import { useMemo, type ReactNode } from "react";
import type {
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
  stateLabel,
  triggerLabel,
} from "./ops";

interface OpsRailProps {
  jobs: MaintenanceJob[];
  sites: SiteMaintenanceStatus[];
  activeJobs: MaintenanceJob[];
  channel?: MaintenanceChannelSummary;
  queue?: { active: number; running: number; waiting: number; queued: number };
  jobsLoading: boolean;
  jobsError: boolean;
  cancellingId: string | null;
  onCancel: (job: MaintenanceJob) => void;
  onOpenTasks: () => void;
  onOpenSite: (siteId: number) => void;
  onFilterAttention: () => void;
  footer?: ReactNode;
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
  onOpenTasks,
}: Pick<
  OpsRailProps,
  | "jobs"
  | "sites"
  | "channel"
  | "queue"
  | "cancellingId"
  | "onCancel"
  | "onOpenTasks"
> & { loading: boolean; error: boolean }) {
  const active = jobs.filter(isActiveJob);
  const job = active[0];
  const queueActive = queue?.active ?? 0;
  const runningWithoutDetail = !job && !loading && !error && queueActive > 0;
  const site =
    job?.site_id != null
      ? sites.find((item) => item.site_id === job.site_id)
      : undefined;
  const target =
    job?.kind === "site.bootstrap"
      ? "新站批次"
      : site?.site_name ??
        (job?.site_id != null ? `站点 ${job.site_id}` : "全部站点");
  const title = error
    ? "任务记录加载失败"
    : loading
      ? "正在读取任务状态…"
      : !job && queueActive > 0
        ? `有 ${queueActive} 个任务正在运行`
        : job
          ? `${kindLabel(job.kind)} · ${target}`
          : "当前没有活动任务";
  const total = job?.progress_total || 0;
  const done = job?.progress_completed || 0;
  const percent = total > 0 ? Math.min(100, (done / total) * 100) : 0;
  const waiting = queue ? (queue.waiting ?? 0) + (queue.queued ?? 0) : 0;

  return (
    <section
      className={`ops-panel ops-run${job || runningWithoutDetail ? " is-active" : ""}`}
      aria-labelledby="ops-run-title"
    >
      <header className="ops-panel-head">
        <h2 id="ops-run-title">当前运行</h2>
        <span className={`ops-run-state${job ? " is-active" : ""}`}>
          {error
            ? "不可用"
            : loading
              ? "加载中"
              : job
                ? stateLabel(job.state)
                : queueActive > 0
                  ? "运行中"
                  : "空闲"}
        </span>
      </header>
      <div className="ops-run-body">
        <p className="ops-run-title" aria-live="polite">
          {title}
        </p>
        {total > 0 && (
          <div
            className="ops-run-track"
            role="progressbar"
            aria-label="任务进度"
            aria-valuemin={0}
            aria-valuemax={total}
            aria-valuenow={done}
            aria-valuetext={`${done} / ${total}`}
          >
            <i style={{ width: `${percent}%` }} />
          </div>
        )}
        <dl className="ops-run-facts">
          <div>
            <dt>通道</dt>
            <dd>{channel ? `${channel.active}/${channel.limit}` : "—"}</dd>
          </div>
          <div>
            <dt>进度</dt>
            <dd>{total > 0 ? `${done}/${total}` : "扫描中"}</dd>
          </div>
          <div>
            <dt>触发</dt>
            <dd>{job ? triggerLabel(job.trigger) : "—"}</dd>
          </div>
          <div>
            <dt>发起</dt>
            <dd>{job ? formatShortTime(job.created_at) : "—"}</dd>
          </div>
        </dl>
        <div className="ops-run-actions">
          {job ? (
            <button
              type="button"
              className="ops-btn"
              disabled={cancellingId === job.id || job.cancel_requested}
              onClick={() => onCancel(job)}
            >
              {cancellingId === job.id || job.cancel_requested ? "取消中…" : "取消任务"}
            </button>
          ) : (
            <button
              type="button"
              className="ops-link"
              onClick={onOpenTasks}
            >
              查看任务 →
            </button>
          )}
          <span className="ops-run-queue">
            {waiting > 0 ? `排队 ${waiting}` : "队列空闲"}
            {active.length > 1 ? ` · 另 ${active.length - 1} 项` : ""}
          </span>
        </div>
      </div>
    </section>
  );
}

function ActivityPanel({
  jobs,
  sites,
  loading,
  error,
  onOpenTasks,
}: Pick<OpsRailProps, "jobs" | "sites" | "onOpenTasks"> & {
  loading: boolean;
  error: boolean;
}) {
  const nameById = useMemo(
    () => new Map(sites.map((site) => [site.site_id, site.site_name])),
    [sites]
  );
  const active = useMemo(
    () =>
      jobs
        .filter(isActiveJob)
        .sort(
          (a, b) =>
            new Date(a.created_at).getTime() - new Date(b.created_at).getTime()
        ),
    [jobs]
  );
  const today = useMemo(() => {
    const now = new Date();
    return jobs.filter((job) => {
      const created = new Date(job.created_at);
      return (
        created.getFullYear() === now.getFullYear() &&
        created.getMonth() === now.getMonth() &&
        created.getDate() === now.getDate()
      );
    }).length;
  }, [jobs]);

  return (
    <section className="ops-panel" aria-labelledby="ops-activity-title">
      <header className="ops-panel-head">
        <h2 id="ops-activity-title">活动任务</h2>
        <span className="ops-panel-count">{active.length}</span>
      </header>
      <div className="ops-panel-body">
        {error ? (
          <p className="ops-panel-empty">任务记录加载失败</p>
        ) : loading ? (
          <p className="ops-panel-empty">正在加载…</p>
        ) : active.length === 0 ? (
          <p className="ops-panel-empty">没有排队或运行中的任务</p>
        ) : (
          <ul className="ops-rail-list">
            {active.slice(0, 4).map((job) => (
              <li className="ops-rail-row" key={job.id}>
                <span className="ops-rail-row-main">
                  <b>{kindLabel(job.kind)}</b>
                  <span className="ops-rail-row-target">
                    {job.site_id != null
                      ? nameById.get(job.site_id) ?? `站点 ${job.site_id}`
                      : "全部站点"}
                  </span>
                </span>
                <span className="ops-rail-row-meta">
                  {stateLabel(job.state)}
                  {job.progress_total
                    ? ` · ${job.progress_completed ?? 0}/${job.progress_total}`
                    : ""}
                </span>
              </li>
            ))}
            {active.length > 4 && (
              <li className="ops-rail-row is-plain">
                <span className="ops-rail-row-meta">另 {active.length - 4} 项</span>
              </li>
            )}
          </ul>
        )}
      </div>
      <footer className="ops-panel-foot">
        <span>今日 {formatNumber(today)} 条</span>
        <button type="button" className="ops-link" onClick={onOpenTasks}>
          全部任务 →
        </button>
      </footer>
    </section>
  );
}

function RecentPanel({
  jobs,
  sites,
  loading,
  error,
  onOpenSite,
  onFilterAttention,
}: Pick<
  OpsRailProps,
  "jobs" | "sites" | "onOpenSite" | "onFilterAttention"
> & { loading: boolean; error: boolean }) {
  const events = useMemo(() => {
    type Event = {
      id: string;
      title: string;
      status: string;
      detail: string;
      time: string;
      siteId?: number;
      priority?: number;
      tone?: "bad" | "warn" | "ok";
    };
    const nameById = new Map(sites.map((site) => [site.site_id, site.site_name]));
    const jobEvents: Event[] = jobs.map((job) => ({
      id: job.id,
      title: kindLabel(job.kind),
      status: stateLabel(job.state),
      detail:
        (job.site_id != null
          ? nameById.get(job.site_id) ?? `站点 ${job.site_id}`
          : job.kind === "site.bootstrap"
            ? "新站批次"
            : "全部站点") +
        (jobBrief(job) ? ` · ${jobBrief(job)}` : ""),
      time: job.created_at,
    }));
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
        siteId: site.site_id,
        priority: upstream + (tone === "bad" ? 1000 : 0),
        tone: "bad",
      });
    }
    const strongest = siteEvents
      .toSorted((a, b) => (b.priority ?? 0) - (a.priority ?? 0))
      .slice(0, 2);
    const pool = strongest.length
      ? [...jobEvents.slice(0, 3), ...strongest]
      : jobEvents.slice(0, 5);
    return pool
      .toSorted((a, b) => new Date(b.time).getTime() - new Date(a.time).getTime())
      .slice(0, 6);
  }, [jobs, sites]);

  return (
    <section className="ops-panel ops-panel-fill" aria-labelledby="ops-recent-title">
      <header className="ops-panel-head">
        <h2 id="ops-recent-title">最近变更</h2>
        <button type="button" className="ops-link" onClick={onFilterAttention}>
          需关注
        </button>
      </header>
      <div className="ops-panel-body is-scroll">
        {error ? (
          <p className="ops-panel-empty">任务记录加载失败</p>
        ) : loading ? (
          <p className="ops-panel-empty">正在加载…</p>
        ) : events.length === 0 ? (
          <p className="ops-panel-empty">还没有任务记录</p>
        ) : (
          <ol className="ops-rail-list">
            {events.map((event, index) => (
              <li
                className={`ops-rail-event${event.tone === "bad" ? " is-bad" : ""}${
                  index === 0 ? " is-latest" : ""
                }`}
                key={event.id}
              >
                <div className="ops-rail-event-top">
                  {event.siteId != null ? (
                    <button
                      type="button"
                      className="ops-rail-event-link"
                      onClick={() => onOpenSite(event.siteId as number)}
                    >
                      {event.title}
                    </button>
                  ) : (
                    <strong>{event.title}</strong>
                  )}
                  <span className="ops-rail-event-status">{event.status}</span>
                </div>
                <p className="ops-rail-event-detail">{event.detail}</p>
                <time dateTime={event.time || undefined}>
                  {index === 0 ? "最新 · " : ""}
                  {formatShortTime(event.time)}
                </time>
              </li>
            ))}
          </ol>
        )}
      </div>
    </section>
  );
}

export default function OpsRail(props: OpsRailProps) {
  return (
    <aside className="ops-rail" aria-label="运行状态">
      <CurrentRun
        jobs={props.jobs}
        sites={props.sites}
        channel={props.channel}
        queue={props.queue}
        loading={props.jobsLoading}
        error={props.jobsError}
        cancellingId={props.cancellingId}
        onCancel={props.onCancel}
        onOpenTasks={props.onOpenTasks}
      />
      <ActivityPanel
        jobs={props.jobs}
        sites={props.sites}
        loading={props.jobsLoading}
        error={props.jobsError}
        onOpenTasks={props.onOpenTasks}
      />
      <RecentPanel
        jobs={props.jobs}
        sites={props.sites}
        loading={props.jobsLoading}
        error={props.jobsError}
        onOpenSite={props.onOpenSite}
        onFilterAttention={props.onFilterAttention}
      />
      {props.footer}
    </aside>
  );
}
