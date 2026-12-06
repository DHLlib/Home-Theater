import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import CategorySettings from "../CategorySettings";
import type {
  CategoryLinkJob,
  CategoryOverview,
  RemoteCategoryItem,
} from "../../../api/category-settings";

const mocks = vi.hoisted(() => ({
  attachCategoryLinks: vi.fn(),
  detachCategoryLinks: vi.fn(),
  getCategoryLinkJob: vi.fn(),
  getCategoryOverview: vi.fn(),
  getCategoryRemotes: vi.fn(),
  refreshRemoteCategories: vi.fn(),
  invalidateCategoryQueries: vi.fn(),
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
}));

vi.mock("../../../api/category-settings", () => ({
  attachCategoryLinks: mocks.attachCategoryLinks,
  detachCategoryLinks: mocks.detachCategoryLinks,
  getCategoryLinkJob: mocks.getCategoryLinkJob,
  getCategoryOverview: mocks.getCategoryOverview,
  getCategoryRemotes: mocks.getCategoryRemotes,
  refreshRemoteCategories: mocks.refreshRemoteCategories,
}));

vi.mock("../../../hooks/useCategories", () => ({
  invalidateCategoryQueries: mocks.invalidateCategoryQueries,
}));

vi.mock("../../../utils/toast", () => ({
  toastError: mocks.toastError,
  toastSuccess: mocks.toastSuccess,
}));

function makeRemote(
  remoteId: string,
  name: string,
  attached = true
): RemoteCategoryItem {
  return {
    site_id: 1,
    site_name: "测试站",
    site_enabled: true,
    remote_id: remoteId,
    name,
    parent_remote_id: "1",
    parent_name: "电影",
    sort: Number(remoteId),
    last_seen_at: "2026-12-06T00:00:00",
    stale: false,
    attached_category_id: attached ? 2 : null,
    attached_category_name: attached ? "动作片" : null,
    sources: 10,
    samples: [],
  };
}

function makeOverview(remotes: RemoteCategoryItem[]): CategoryOverview {
  const linked = remotes.filter((item) => item.attached_category_id != null).length;
  return {
    categories: [
      {
        id: 1,
        parent_id: null,
        name: "电影",
        sort: 0,
        enabled: true,
        videos: 1,
        remotes: linked,
        children: [
          {
            id: 2,
            parent_id: 1,
            name: "动作片",
            sort: 0,
            enabled: true,
            videos: 1,
            remotes: linked,
            children: [],
          },
        ],
      },
    ],
    summary: {
      unmapped_remotes: remotes.length - linked,
      uncategorized_videos: 0,
      linked_remotes: linked,
      sites: 1,
    },
  };
}

function makeJob(
  id: string,
  action: CategoryLinkJob["action"],
  overrides: Partial<CategoryLinkJob> = {}
): CategoryLinkJob {
  return {
    id,
    action,
    label: action === "detach" ? "分类解绑" : "动作片",
    state: "queued",
    affected_videos: 0,
    error: null,
    created_at: null,
    started_at: null,
    finished_at: null,
    ...overrides,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

function renderSettings(remotes: RemoteCategoryItem[]) {
  mocks.getCategoryOverview.mockResolvedValue(makeOverview(remotes));
  mocks.getCategoryRemotes.mockResolvedValue({ items: remotes });
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <CategorySettings />
    </QueryClientProvider>
  );
}

async function expandAttached() {
  const toggle = await screen.findByRole("button", { name: /已挂载/ });
  await userEvent.click(toggle);
}

beforeEach(() => {
  vi.resetAllMocks();
  Object.defineProperty(Element.prototype, "scrollTo", {
    configurable: true,
    writable: true,
    value: vi.fn(),
  });
});

describe("CategorySettings 分类任务队列", () => {
  it("单条解绑乐观更新，入队后结束 busy，完成后才提示并刷新", async () => {
    const remote = makeRemote("6", "动作");
    const job = makeJob("detach-one", "detach");
    const status = deferred<CategoryLinkJob>();
    mocks.detachCategoryLinks.mockResolvedValue(job);
    mocks.getCategoryLinkJob.mockReturnValue(status.promise);
    renderSettings([remote]);
    await expandAttached();

    await userEvent.click(screen.getByRole("button", { name: "解除" }));

    expect(await screen.findByText("还没有挂载远程分类")).toBeInTheDocument();
    await waitFor(() =>
      expect(mocks.detachCategoryLinks).toHaveBeenCalledWith([
        { site_id: 1, remote_id: "6" },
      ])
    );
    expect(await screen.findByRole("status")).toHaveTextContent("后端队列 1 项");
    await waitFor(() =>
      expect(screen.getByRole("switch", { name: "已启用" })).toBeEnabled()
    );
    expect(mocks.toastSuccess).not.toHaveBeenCalled();
    expect(mocks.invalidateCategoryQueries).not.toHaveBeenCalled();
    expect(mocks.getCategoryOverview).toHaveBeenCalledTimes(1);

    await act(async () => {
      status.resolve(
        makeJob("detach-one", "detach", {
          state: "done",
          affected_videos: 8,
        })
      );
      await Promise.resolve();
    });

    await waitFor(() =>
      expect(mocks.toastSuccess).toHaveBeenCalledWith(
        "「动作」解除挂载完成 · 重算 8 个视频"
      )
    );
    await waitFor(() =>
      expect(mocks.getCategoryOverview).toHaveBeenCalledTimes(2)
    );
    expect(mocks.invalidateCategoryQueries).toHaveBeenCalledTimes(1);
  });

  it("批量解绑只提交一个任务，并使用解除挂载完成文案", async () => {
    const remotes = [makeRemote("6", "动作"), makeRemote("7", "科幻")];
    mocks.detachCategoryLinks.mockResolvedValue(
      makeJob("detach-batch", "detach")
    );
    mocks.getCategoryLinkJob.mockResolvedValue(
      makeJob("detach-batch", "detach", {
        state: "done",
        affected_videos: 12,
      })
    );
    renderSettings(remotes);
    await expandAttached();

    await userEvent.click(
      screen.getByRole("checkbox", { name: "选择 测试站 动作" })
    );
    await userEvent.click(
      screen.getByRole("checkbox", { name: "选择 测试站 科幻" })
    );
    await userEvent.click(screen.getByRole("button", { name: "解除挂载" }));

    await waitFor(() =>
      expect(mocks.detachCategoryLinks).toHaveBeenCalledWith([
        { site_id: 1, remote_id: "6" },
        { site_id: 1, remote_id: "7" },
      ])
    );
    expect(mocks.detachCategoryLinks).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(mocks.toastSuccess).toHaveBeenCalledWith(
        "「2 个远程分类」解除挂载完成 · 重算 12 个视频"
      )
    );
    expect(mocks.getCategoryLinkJob).toHaveBeenCalledWith("detach-batch");
    await waitFor(() =>
      expect(mocks.getCategoryOverview).toHaveBeenCalledTimes(2)
    );
  });

  it("解绑后台失败时显示解除挂载失败并恢复服务端数据", async () => {
    mocks.detachCategoryLinks.mockResolvedValue(
      makeJob("detach-failed", "detach")
    );
    mocks.getCategoryLinkJob.mockResolvedValue(
      makeJob("detach-failed", "detach", {
        state: "failed",
        error: "重算失败",
      })
    );
    renderSettings([makeRemote("6", "动作")]);
    await expandAttached();

    await userEvent.click(screen.getByRole("button", { name: "解除" }));

    await waitFor(() =>
      expect(mocks.toastError).toHaveBeenCalledWith(
        "解除挂载「动作」失败：重算失败"
      )
    );
    expect(mocks.toastSuccess).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(mocks.getCategoryRemotes).toHaveBeenCalledTimes(2)
    );
    expect(await screen.findByRole("button", { name: "解除" })).toBeInTheDocument();
  });

  it("解绑入队失败时不创建轮询任务，并回滚乐观状态", async () => {
    mocks.detachCategoryLinks.mockRejectedValue(new Error("入队失败"));
    renderSettings([makeRemote("6", "动作")]);
    await expandAttached();

    await userEvent.click(screen.getByRole("button", { name: "解除" }));

    await waitFor(() =>
      expect(mocks.getCategoryRemotes).toHaveBeenCalledTimes(2)
    );
    expect(await screen.findByRole("button", { name: "解除" })).toBeInTheDocument();
    expect(mocks.getCategoryLinkJob).not.toHaveBeenCalled();
    expect(mocks.toastSuccess).not.toHaveBeenCalled();
    expect(mocks.invalidateCategoryQueries).not.toHaveBeenCalled();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("原有挂载任务仍使用挂载完成文案", async () => {
    mocks.attachCategoryLinks.mockResolvedValue(makeJob("attach-one", "attach"));
    mocks.getCategoryLinkJob.mockResolvedValue(
      makeJob("attach-one", "attach", {
        state: "done",
        affected_videos: 3,
      })
    );
    renderSettings([makeRemote("6", "动作", false)]);

    await userEvent.click(await screen.findByText("动作"));
    await userEvent.click(
      screen.getByRole("button", { name: "挂载到「动作片」" })
    );

    await waitFor(() =>
      expect(mocks.attachCategoryLinks).toHaveBeenCalledWith(
        [{ site_id: 1, remote_id: "6", system_category_id: 2 }],
        "动作片"
      )
    );
    await waitFor(() =>
      expect(mocks.toastSuccess).toHaveBeenCalledWith(
        "「动作片」挂载完成 · 重算 3 个视频"
      )
    );
    expect(mocks.toastError).not.toHaveBeenCalled();
  });
});
