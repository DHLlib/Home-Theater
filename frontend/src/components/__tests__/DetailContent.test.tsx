import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, renderHook, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import DetailContent, { cleanIntro } from "../DetailContent";
import { queryKeys as actualQueryKeys } from "../../hooks/useVideos";
import type { AggregatedVideo, SourceDetail } from "../../types";

const mocks = vi.hoisted(() => ({
  useDetailQuery: vi.fn(),
  refetch: vi.fn(),
  getDetail: vi.fn(),
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  getWorkMeta: vi.fn(),
}));

vi.mock("../../hooks/useVideos", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../hooks/useVideos")>();
  return { ...actual, useDetailQuery: mocks.useDetailQuery };
});

vi.mock("../../api/videos", () => ({
  getDetail: mocks.getDetail,
  getRecommendedVideos: vi.fn(),
  getCrawlerStatus: vi.fn(),
  listVideos: vi.fn(),
  searchVideos: vi.fn(),
}));

describe("cleanIntro", () => {
  it("去掉普通 HTML 标签并解码实体", () => {
    expect(cleanIntro("<p>你好&nbsp;世界&nbsp;&#39;测试&#39;</p>")).toBe(
      "你好 世界 '测试'",
    );
  });

  it("清掉转义后的 HTML 标签", () => {
    expect(cleanIntro("&lt;p&gt;转义&lt;/p&gt;说明")).toBe("转义 说明");
  });
});

vi.mock("../../api/settings", () => ({ getDownloadRoot: vi.fn() }));
vi.mock("../../api/downloads", () => ({ createDownloadBatch: vi.fn() }));
vi.mock("../../api/play", () => ({ getEpisodes: vi.fn() }));
vi.mock("../../api/discovery", () => ({ getWorkMeta: mocks.getWorkMeta }));

vi.mock("../../hooks/usePlaybackFeatures", () => ({
  usePlaybackFeatures: () => ({ data: { media_analysis: true } }),
}));

vi.mock("../../hooks/useFavorites", () => ({
  useFavorites: () => ({ isFavorite: () => false, toggleFavorite: vi.fn() }),
}));

vi.mock("../../hooks/usePlaySources", () => ({
  usePlaySources: () => ({ data: { sources: [] } }),
  useAutoMediaAnalysis: () => ({ analyzing: false }),
  orderSourcesByQuality: (sources: SourceDetail[]) => sources,
  mergeSourceQuality: (sources: unknown[]) => sources,
  playSourceKey: (source: { site_id: number; original_id: string }) =>
    `${source.site_id}:${source.original_id}`,
}));

vi.mock("../../utils/toast", () => ({
  toastError: mocks.toastError,
  toastSuccess: mocks.toastSuccess,
}));

vi.mock("../PosterImage", () => ({ default: () => <div data-testid="poster" /> }));
vi.mock("../PosterEmpty", () => ({ default: () => <div /> }));
vi.mock("../SourcePicker", () => ({ default: () => null }));
vi.mock("../EpisodeList", () => ({ default: () => <div data-testid="episodes" /> }));
vi.mock("../SourceBadges", () => ({ default: () => null }));

const item: AggregatedVideo = {
  id: 40242,
  title: "007之八爪女 Octopussy",
  year: null,
  poster_url: null,
  poster_urls: [],
  sources: [{ site_id: 25, original_id: "130956", site_name: "🎬猫眼资源" }],
};

const sourceDetail: SourceDetail = {
  site_id: 25,
  site_name: "🎬猫眼资源",
  original_id: "130956",
  title: "007之八爪女 Octopussy",
  year: null,
  type_name: "动作片",
  episodes: [{ ep_name: "正片", url: "https://example.com/a.m3u8", suffix: "ffm3u8", index: 0 }],
};

function queryState(overrides: Record<string, unknown>) {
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

function renderDetail() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <DetailContent item={item} variant="modal" />
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe("DetailContent 详情空态与失败态", () => {
  beforeEach(() => {
    mocks.useDetailQuery.mockReset();
    mocks.refetch.mockReset();
    mocks.getDetail.mockReset();
    mocks.getWorkMeta.mockReset();
    mocks.getWorkMeta.mockResolvedValue(null);
  });

  it("请求失败时显示失败文案与重试，并触发 refetch", async () => {
    mocks.useDetailQuery.mockReturnValue(
      queryState({ isError: true, error: new Error("Request timed out") })
    );
    renderDetail();

    expect(screen.getByText("源信息加载失败")).toBeInTheDocument();
    expect(screen.getByText("请求超时，资源站响应较慢")).toBeInTheDocument();
    expect(screen.queryByText("暂无可用源信息")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "重试" }));
    expect(mocks.refetch).toHaveBeenCalledTimes(1);
  });

  it("sources 为空但有 failed_sources 时列出来源站点与原因", () => {
    mocks.useDetailQuery.mockReturnValue(
      queryState({
        data: {
          title: item.title,
          year: null,
          sources: [],
          failed_sources: [
            { site_id: 25, site_name: "🎬猫眼资源", error: "timeout" },
          ],
        },
      })
    );
    renderDetail();

    expect(screen.getByText("源信息暂不可用")).toBeInTheDocument();
    expect(screen.getByText(/🎬猫眼资源/)).toBeInTheDocument();
    expect(screen.getByText(/请求超时/)).toBeInTheDocument();
    expect(screen.queryByText("暂无可用源信息")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重试" })).toBeInTheDocument();
  });

  it("既无来源也无失败记录时才显示暂无可用源信息", () => {
    mocks.useDetailQuery.mockReturnValue(
      queryState({
        data: { title: item.title, year: null, sources: [] },
      })
    );
    renderDetail();

    expect(screen.getByText("暂无可用源信息")).toBeInTheDocument();
    expect(screen.queryByText("源信息加载失败")).not.toBeInTheDocument();
    expect(screen.queryByText("源信息暂不可用")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重试" })).not.toBeInTheDocument();
  });

  it("有来源时不显示错误态，并保留来源与集数", () => {
    mocks.useDetailQuery.mockReturnValue(
      queryState({
        data: {
          title: item.title,
          year: null,
          system_category: "动作片",
          sources: [sourceDetail],
        },
      })
    );
    renderDetail();

    expect(screen.getByText(/🎬猫眼资源/)).toBeInTheDocument();
    expect(screen.getByText("1 集")).toBeInTheDocument();
    expect(screen.queryByText("源信息加载失败")).not.toBeInTheDocument();
    expect(screen.queryByText("暂无可用源信息")).not.toBeInTheDocument();
  });

  it("部分来源失败时在正常来源上方给出提示", () => {
    mocks.useDetailQuery.mockReturnValue(
      queryState({
        data: {
          title: item.title,
          year: null,
          sources: [sourceDetail],
          failed_sources: [
            { site_id: 3, site_name: "牛牛资源", error: "empty detail response" },
          ],
        },
      })
    );
    renderDetail();

    expect(screen.getByText("部分来源加载失败")).toBeInTheDocument();
    expect(screen.getByText(/牛牛资源/)).toBeInTheDocument();
    expect(screen.getByText(/资源站返回空详情/)).toBeInTheDocument();
    expect(screen.getByText(/🎬猫眼资源/)).toBeInTheDocument();
  });
  it("展示 TMDB 类型、关键词与合集标签", async () => {
    mocks.useDetailQuery.mockReturnValue(
      queryState({ data: { title: item.title, year: null, sources: [] } })
    );
    mocks.getWorkMeta.mockResolvedValue({
      id: 40242,
      title: item.title,
      year: null,
      poster_url: null,
      source_count: 1,
      matched: true,
      media_type: "movie",
      genres: ["动作", "冒险"],
      keywords: [
        "spy",
        "cold war",
        "james bond",
        "british secret service",
        "kgb",
        "soviet union",
        "octopus",
        "tentacle",
        "circus",
      ],
      local_tags: ["古装"],
      collection: "007",
    });

    renderDetail();

    expect(await screen.findByText("动作")).toBeInTheDocument();
    expect(screen.getByText("spy")).toBeInTheDocument();
    expect(screen.getByText("古装")).toBeInTheDocument();
    expect(screen.getByText("合集《007》")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "+1" })).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "+1" }));
    expect(screen.getByText("circus")).toBeInTheDocument();
  });
  it("本地没有简介时回退到 TMDB 简介", async () => {
    mocks.useDetailQuery.mockReturnValue(
      queryState({ data: { title: item.title, year: null, sources: [sourceDetail] } })
    );
    mocks.getWorkMeta.mockResolvedValue({
      id: 40242,
      title: item.title,
      year: null,
      poster_url: null,
      source_count: 1,
      matched: true,
      media_type: "movie",
      genres: [],
      keywords: [],
      collection: null,
      intro: "这是 TMDB 的简介。",
    });

    renderDetail();

    expect(await screen.findByText("这是 TMDB 的简介。")).toBeInTheDocument();
    expect(screen.getByText("简介来自 TMDB")).toBeInTheDocument();
  });
  it("TMDB 简介优先于本地简介", async () => {
    mocks.useDetailQuery.mockReturnValue(
      queryState({
        data: {
          title: item.title,
          year: null,
          sources: [{ ...sourceDetail, intro: "本地简介" }],
        },
      })
    );
    mocks.getWorkMeta.mockResolvedValue({
      id: 40242,
      title: item.title,
      year: null,
      poster_url: null,
      source_count: 1,
      matched: true,
      media_type: "movie",
      genres: [],
      keywords: [],
      collection: null,
      intro: "TMDB 简介",
    });

    renderDetail();

    expect(await screen.findByText("TMDB 简介")).toBeInTheDocument();
    expect(screen.getByText("简介来自 TMDB")).toBeInTheDocument();
    expect(screen.queryByText("本地简介")).not.toBeInTheDocument();
  });
});

describe("useDetailQuery 请求条件与缓存键", () => {
  it("sources 为空时仍按 title 发起请求", async () => {
    const actual = await vi.importActual<typeof import("../../hooks/useVideos")>(
      "../../hooks/useVideos"
    );
    mocks.getDetail.mockResolvedValue({ title: "007之八爪女 Octopussy", year: null, sources: [] });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );

    renderHook(
      () => actual.useDetailQuery("007之八爪女 Octopussy", null, []),
      { wrapper }
    );

    await waitFor(() => expect(mocks.getDetail).toHaveBeenCalledTimes(1));
    expect(mocks.getDetail).toHaveBeenCalledWith({
      title: "007之八爪女 Octopussy",
      year: null,
      sources: [],
    });
  });

  it("queryKey 按来源指纹区分，避免复用错误状态", () => {
    const first = actualQueryKeys.detail("t", null, "1:a|25:b");
    const second = actualQueryKeys.detail("t", null, "1:a");
    expect(first).not.toEqual(second);
    expect(first[3]).toBe("1:a|25:b");
  });
});
