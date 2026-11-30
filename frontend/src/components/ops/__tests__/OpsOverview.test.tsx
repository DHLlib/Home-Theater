import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import OpsOverview from "../OpsOverview";
import type {
  MaintenanceJob,
  SiteMaintenanceStatus,
} from "../../../types";

const sites: SiteMaintenanceStatus[] = [
  {
    site_id: 1,
    site_name: "360资源",
    enabled: true,
    health: { last_probe_ok: true, last_probe_latency_ms: 971 },
    last_crawl_at: "2026-11-30T14:00:00Z",
    total: 100,
    with_detail: 100,
    without_detail: 0,
    pending_detail: 0,
    upstream_failed: 0,
    next_check_at: null,
    last_check_status: null,
    active_job_ids: ["job-1"],
  },
  {
    site_id: 2,
    site_name: "大奶子",
    enabled: true,
    health: { last_probe_ok: false, last_probe_error: "连接失败" },
    last_crawl_at: "2026-11-30T13:00:00Z",
    total: 200,
    with_detail: 24,
    without_detail: 176,
    pending_detail: 0,
    upstream_failed: 176,
    next_check_at: null,
    last_check_status: null,
    active_job_ids: [],
  },
];

const activeJob: MaintenanceJob = {
  id: "job-1",
  kind: "crawl.incremental",
  state: "running",
  trigger: "scheduled",
  site_id: 1,
  cancel_requested: false,
  progress_completed: 0,
  progress_total: 0,
  details: {},
  error: null,
  created_at: "2026-11-30T14:49:00Z",
  started_at: "2026-11-30T14:49:00Z",
  finished_at: null,
};

function renderOverview(
  overrides: Partial<Parameters<typeof OpsOverview>[0]> = {}
) {
  const props: Parameters<typeof OpsOverview>[0] = {
    stats: {
      total: 300,
      by_site: [],
      with_detail: 124,
      without_detail: 176,
      pending_detail: 0,
      upstream_failed: 176,
      disabled_without_detail: 187,
      aggregated_count: 100,
      last_updated_at: null,
      history: [],
      computed_at: null,
    },
    sites,
    jobs: [activeJob],
    activeJobs: [activeJob],
    channel: {
      limit: 8,
      active: 1,
      waiting: 0,
      active_labels: {},
      waiting_by_priority: {},
    },
    sitesLoading: false,
    sitesError: false,
    jobsLoading: false,
    jobsError: false,
    cancellingId: null,
    siteActions: <button type="button">批量检测</button>,
    onOpenSite: vi.fn(),
    onShowSites: vi.fn(),
    onShowAttention: vi.fn(),
    onShowDisabled: vi.fn(),
    onShowTasks: vi.fn(),
    onCancel: vi.fn(),
    ...overrides,
  };
  render(<OpsOverview {...props} />);
  return props;
}

describe("OpsOverview", () => {
  it("展示当前任务、异常站点与最近记录", () => {
    renderOverview();
    expect(screen.getByRole("heading", { name: "增量刮削 · 360资源" })).toBeInTheDocument();
    expect(screen.getAllByText("运行中", { exact: false }).length).toBeGreaterThan(0);
    expect(screen.getAllByText("大奶子").length).toBeGreaterThan(0);
    expect(screen.getAllByText("176").length).toBeGreaterThan(0);
    expect(screen.getByText(/最新记录 ·/)).toBeInTheDocument();
    expect(screen.getAllByText(/22:49/).length).toBeGreaterThan(0);
    expect(screen.getByText("采集通道")).toBeInTheDocument();
    expect(screen.getByText("1/8")).toBeInTheDocument();
  });

  it("站点与最近任务入口可操作", () => {
    const props = renderOverview();
    fireEvent.click(screen.getAllByRole("button", { name: "大奶子" })[0]);
    expect(props.onOpenSite).toHaveBeenCalledWith(2);
    fireEvent.click(screen.getByRole("button", { name: "任务记录" }));
    expect(props.onShowTasks).toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "取消任务" }));
    expect(props.onCancel).toHaveBeenCalledWith(activeJob);
  });

  it("任务列表短暂为空但队列仍有活动任务时不显示空闲", () => {
    const props = renderOverview({
      jobs: [],
      activeJobs: [],
      queue: { active: 2, running: 2, waiting: 0, queued: 0 },
    });
    expect(
      screen.getByRole("heading", { name: "有 2 个任务正在运行" })
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "查看任务" }));
    expect(props.onShowTasks).toHaveBeenCalled();
  });

  it("无活动任务时使用明确空态", () => {
    renderOverview({ jobs: [], activeJobs: [] });
    expect(screen.getByRole("heading", { name: "当前没有活动任务" })).toBeInTheDocument();
    expect(screen.getByText("空闲")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "取消任务" })).not.toBeInTheDocument();
  });
});
