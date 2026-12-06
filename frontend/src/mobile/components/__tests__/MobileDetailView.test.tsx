import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import MobileDetailView from "../MobileDetailView";
import type { AggregatedVideo, SourceDetail } from "../../../types";

const mocks = vi.hoisted(() => ({
  useDetailQuery: vi.fn(),
  refetch: vi.fn(),
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  getFavoriteStatus: vi.fn(),
  toggleFavorite: vi.fn(),
  getDownloadRoot: vi.fn(),
  createDownloadBatch: vi.fn(),
}));

vi.mock("../../../hooks/useVideos", () => ({
  useDetailQuery: mocks.useDetailQuery,
}));

vi.mock("../../../hooks/usePlaySources", () => ({
  usePlaySources: () => ({ data: { sources: [] } }),
  useAutoMediaAnalysis: () => ({ analyzing: false }),
  orderSourcesByQuality: (sources: SourceDetail[]) => sources,
  mergeSourceQuality: (sources: unknown[]) => sources,
  playSourceKey: (source: { site_id: number; original_id: string }) =>
    `${source.site_id}:${source.original_id}`,
}));

vi.mock("../../../hooks/usePlaybackFeatures", () => ({
  usePlaybackFeatures: () => ({ data: { media_analysis: false } }),
}));

vi.mock("../../../api/favorites", () => ({
  toggleFavorite: mocks.toggleFavorite,
  getFavoriteStatus: mocks.getFavoriteStatus,
}));

vi.mock("../../../api/settings", () => ({
  getDownloadRoot: mocks.getDownloadRoot,
}));

vi.mock("../../../api/downloads", () => ({
  createDownloadBatch: mocks.createDownloadBatch,
}));

vi.mock("../../../utils/toast", () => ({
  toastError: mocks.toastError,
  toastSuccess: mocks.toastSuccess,
}));

vi.mock("../../../components/PosterImage", () => ({
  default: () => <div data-testid="poster" />,
}));
vi.mock("../../../components/PosterEmpty", () => ({
  default: () => <div />,
}));
vi.mock("../../../components/EpisodeList", () => ({
  default: () => <div data-testid="episodes" />,
}));
vi.mock("../../../components/SourceBadges", () => ({
  default: () => null,
}));

// 选源浮层在测试里用最后一个来源直接确认，便于覆盖 onConfirmSource 分支。
vi.mock("../../../components/SourcePicker", () => ({
  default: (props: {
    open: boolean;
    sources: AggregatedVideo["sources"];
    onConfirm: (source: AggregatedVideo["sources"][number]) => void;
  }) =>
    props.open ? (
      <button
        type="button"
        onClick={() => props.onConfirm(props.sources[props.sources.length - 1])}
      >
        确认最后一个来源
      </button>
    ) : null,
}));

vi.mock("../../components/MobileEpisodeSheet", () => ({
  default: (props: { source: SourceDetail | null }) =>
    props.source ? (
      <div data-testid="episode-sheet">{props.source.site_name}</div>
    ) : null,
}));

const sourceA: SourceDetail = {
  site_id: 25,
  site_name: "🎬猫眼资源",
  original_id: "130956",
  title: "007之八爪女 Octopussy",
  year: null,
  type_name: "动作片",
  episodes: [
    { ep_name: "正片", url: "https://example.com/a.m3u8", suffix: "ffm3u8", index: 0 },
  ],
};

const sourceRefA = {
  site_id: 25,
  site_name: "🎬猫眼资源",
  original_id: "130956",
};

const sourceRefB = {
  site_id: 3,
  site_name: "牛牛资源",
  original_id: "13080",
};

const itemState = {
  title: "007之八爪女 Octopussy",
  year: null,
  poster_url: null,
  sources: [sourceRefA, sourceRefB],
};

function detailState(overrides: Record<string, unknown>) {
  return {
    data: undefined,
    isLoading: false,
    isError: false,
    error: null,
    isFetching: false,
    refetch: mocks.refetch,
    ...overrides,
  };
}

function renderMobileDetail(state: object | null = itemState) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const entry = state
    ? { pathname: "/detail", state }
    : { pathname: "/detail" };
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[entry]}>
        <MobileDetailView />
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe("MobileDetailView 详情空态与失败态", () => {
  beforeEach(() => {
    mocks.useDetailQuery.mockReset();
    mocks.refetch.mockReset();
    mocks.toastError.mockReset();
    mocks.toastSuccess.mockReset();
    mocks.getFavoriteStatus.mockReset();
    // 收藏状态永不 resolve：避免测试里出现额外状态更新。
    mocks.getFavoriteStatus.mockReturnValue(new Promise(() => {}));
  });

  it("请求失败时显示失败原因与重试，点击重试触发 refetch", async () => {
    mocks.useDetailQuery.mockReturnValue(
      detailState({ isError: true, error: new Error("Request timed out") })
    );
    renderMobileDetail();

    expect(await screen.findByText("源信息加载失败")).toBeInTheDocument();
    expect(screen.getByText("请求超时，资源站响应较慢")).toBeInTheDocument();
    expect(screen.queryByText("暂无可用源信息")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "重试" }));
    expect(mocks.refetch).toHaveBeenCalledTimes(1);
  });

  it("来源全部失败时列出站点与原因，而不是显示暂无可用源信息", async () => {
    mocks.useDetailQuery.mockReturnValue(
      detailState({
        data: {
          title: "007之八爪女 Octopussy",
          year: null,
          sources: [],
          failed_sources: [
            { site_id: 25, site_name: "🎬猫眼资源", error: "timeout" },
          ],
        },
      })
    );
    renderMobileDetail();

    expect(await screen.findByText("源信息暂不可用")).toBeInTheDocument();
    expect(screen.getByText(/🎬猫眼资源/)).toBeInTheDocument();
    expect(screen.getByText(/请求超时/)).toBeInTheDocument();
    expect(screen.queryByText("暂无可用源信息")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重试" })).toBeInTheDocument();
  });

  it("部分来源失败时保留可用来源并给出失败提示", async () => {
    mocks.useDetailQuery.mockReturnValue(
      detailState({
        data: {
          title: "007之八爪女 Octopussy",
          year: null,
          sources: [sourceA],
          failed_sources: [
            { site_id: 3, site_name: "牛牛资源", error: "empty detail response" },
          ],
        },
      })
    );
    renderMobileDetail();

    expect(await screen.findByText("部分来源加载失败")).toBeInTheDocument();
    expect(screen.getByText(/牛牛资源/)).toBeInTheDocument();
    expect(screen.getByText(/资源站返回空详情/)).toBeInTheDocument();
    expect(screen.getByText(/🎬猫眼资源/)).toBeInTheDocument();
    expect(screen.getByText("1 集")).toBeInTheDocument();
  });

  it("请求成功且确实没有来源时才显示暂无可用源信息", async () => {
    mocks.useDetailQuery.mockReturnValue(
      detailState({
        data: { title: "007之八爪女 Octopussy", year: null, sources: [] },
      })
    );
    renderMobileDetail();

    expect(await screen.findByText("暂无可用源信息")).toBeInTheDocument();
    expect(screen.queryByText("源信息加载失败")).not.toBeInTheDocument();
    expect(screen.queryByText("源信息暂不可用")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重试" })).not.toBeInTheDocument();
  });

  it("无 state 直开且标题为空时显示非法入口提示", async () => {
    mocks.useDetailQuery.mockReturnValue(detailState({}));
    renderMobileDetail(null);

    expect(
      await screen.findByText("非法入口，请从首页进入。")
    ).toBeInTheDocument();
    expect(screen.queryByText("暂无可用源信息")).not.toBeInTheDocument();
    expect(screen.queryByText("正在加载源信息...")).not.toBeInTheDocument();
    expect(mocks.useDetailQuery).toHaveBeenCalledWith("", null, []);
  });

  it("正常来源不回归：展示来源与集数，选源后进入选集抽屉", async () => {
    mocks.useDetailQuery.mockReturnValue(
      detailState({
        data: {
          title: "007之八爪女 Octopussy",
          year: null,
          sources: [sourceA],
        },
      })
    );
    renderMobileDetail({ ...itemState, sources: [sourceRefA] });

    expect(await screen.findByText(/🎬猫眼资源/)).toBeInTheDocument();
    expect(screen.getByText("1 集")).toBeInTheDocument();
    expect(screen.queryByText("源信息加载失败")).not.toBeInTheDocument();
    expect(screen.queryByText("暂无可用源信息")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "立即播放" }));
    await userEvent.click(
      screen.getByRole("button", { name: "确认最后一个来源" })
    );
    expect(await screen.findByTestId("episode-sheet")).toHaveTextContent(
      "🎬猫眼资源"
    );
  });

  it("选源时详情里没有该来源，提示详情尚未加载而不是误报没有集数", async () => {
    mocks.useDetailQuery.mockReturnValue(
      detailState({
        data: {
          title: "007之八爪女 Octopussy",
          year: null,
          sources: [sourceA],
          failed_sources: [
            { site_id: 3, site_name: "牛牛资源", error: "timeout" },
          ],
        },
      })
    );
    renderMobileDetail();

    await userEvent.click(await screen.findByRole("button", { name: "立即播放" }));
    await userEvent.click(
      screen.getByRole("button", { name: "确认最后一个来源" })
    );

    await waitFor(() =>
      expect(mocks.toastError).toHaveBeenCalledWith("详情尚未加载，请重试")
    );
    expect(mocks.toastError).not.toHaveBeenCalledWith("该源暂无可用集数");
  });
});
