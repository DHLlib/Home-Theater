import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import OpsRail from "../OpsRail";
import type { MaintenanceJob, SiteMaintenanceStatus } from "../../../types";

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
  progress_completed: 2,
  progress_total: 8,
  details: {},
  error: null,
  created_at: "2026-11-30T14:49:00Z",
  started_at: "2026-11-30T14:49:00Z",
  finished_at: null,
};

function renderRail(overrides: Partial<Parameters<typeof OpsRail>[0]> = {}) {
  const props: Parameters<typeof OpsRail>[0] = {
    jobs: [activeJob],
    sites,
    activeJobs: [activeJob],
    channel: {
      limit: 8,
      active: 1,
      waiting: 0,
      active_labels: {},
      waiting_by_priority: {},
    },
    jobsLoading: false,
    jobsError: false,
    cancellingId: null,
    onCancel: vi.fn(),
    onOpenTasks: vi.fn(),
    onOpenSite: vi.fn(),
    onFilterAttention: vi.fn(),
    ...overrides,
  };
  render(<OpsRail {...props} />);
  return props;
}

describe("OpsRail", () => {
  it("当前运行显示任务、通道与进度，并可取消", () => {
    const props = renderRail();
    expect(screen.getByText("增量刮削 · 360资源")).toBeInTheDocument();
    expect(screen.getAllByText("运行中").length).toBeGreaterThan(0);
    expect(screen.getByText("1/8")).toBeInTheDocument();
    expect(screen.getByText("2/8")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "取消任务" }));
    expect(props.onCancel).toHaveBeenCalledWith(activeJob);
  });

  it("活动任务与最近变更都通向完整记录", () => {
    const props = renderRail();
    fireEvent.click(screen.getByRole("button", { name: "全部任务 →" }));
    expect(props.onOpenTasks).toHaveBeenCalled();
    expect(screen.getByText(/最新 ·/)).toBeInTheDocument();
    expect(screen.getAllByText("大奶子").length).toBeGreaterThan(0);
  });

  it("任务列表为空但队列仍有活动任务时不显示空闲", () => {
    renderRail({
      jobs: [],
      activeJobs: [],
      queue: { active: 2, running: 2, waiting: 0, queued: 0 },
    });
    expect(
      screen.getByText("有 2 个任务正在运行")
    ).toBeInTheDocument();
    expect(screen.queryByText("空闲")).not.toBeInTheDocument();
  });

  it("无活动任务时给出明确空态", () => {
    renderRail({ jobs: [], activeJobs: [], sites: [] });
    expect(screen.getByText("当前没有活动任务")).toBeInTheDocument();
    expect(screen.getByText("空闲")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "取消任务" })).not.toBeInTheDocument();
    expect(screen.getByText("没有排队或运行中的任务")).toBeInTheDocument();
    expect(screen.getByText("还没有任务记录")).toBeInTheDocument();
  });
});
