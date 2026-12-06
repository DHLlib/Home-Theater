import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import Player from "../Player";
import type { Episode } from "../../types";

type SourceStub = {
  site_id: number;
  original_id: string;
  site_name: string;
  episode_count: number;
  suffix: string;
};

const episodesMock = vi.hoisted(() => vi.fn());

const sourcesState = vi.hoisted(() => ({
  value: {
    data: { sources: [] as SourceStub[] },
    isError: false,
    refetch: vi.fn(),
  },
}));

vi.mock("../../api/play", () => ({
  getEpisodes: episodesMock,
  sendPlaybackHeartbeat: vi.fn().mockResolvedValue(undefined),
  startEnhancement: vi.fn(),
  stopEnhancement: vi.fn().mockResolvedValue(undefined),
}));

vi.mock("../../api/settings", () => ({
  getStreamAccel: vi.fn().mockResolvedValue({ enabled: false }),
}));

vi.mock("../../api/progress", () => ({
  getProgress: vi.fn().mockResolvedValue(null),
  upsertProgress: vi.fn().mockResolvedValue({}),
}));

vi.mock("../../utils/cache", () => ({
  getCachedEpisodes: vi.fn().mockResolvedValue(null),
  setCachedEpisodes: vi.fn(),
}));

vi.mock("../../hooks/usePlaySources", () => ({
  usePlaySources: () => sourcesState.value,
}));

vi.mock("../../hooks/usePlaybackFeatures", () => ({
  usePlaybackFeatures: () => ({
    data: {
      media_analysis: true,
      playback_guard: true,
      enhancement: false,
      enhancement_available: false,
      algorithm: "Lanczos + Unsharp",
      target_height: 1080,
    },
  }),
  useUpdatePlaybackFeatures: () => ({
    mutate: vi.fn(),
    isPending: false,
  }),
}));

vi.mock("../../hooks/useFullscreen", () => ({
  useFullscreen: () => ({
    isFullscreen: false,
    isFakeLandscape: false,
    isSimulatedFullscreen: false,
    toggleFullscreen: vi.fn(),
  }),
}));

vi.mock("../../hooks/useViewport", () => ({
  useIsMobile: () => false,
}));

vi.mock("../../utils/playbackTelemetry", () => ({
  createPlaybackId: vi.fn(() => "test-id"),
  flushPlaybackEvents: vi.fn(),
  queuePlaybackEvent: vi.fn(),
}));

vi.mock("../../components/VideoPlayer", async () => {
  const React = await import("react");
  return {
    default: React.forwardRef(
      (props: { onSwitchSource?: () => void }, ref) => {
        React.useImperativeHandle(ref, () => ({
          seekTo: vi.fn(),
          getCurrentTime: () => 0,
          getDuration: () => 0,
          play: vi.fn(),
          pause: vi.fn(),
          togglePlay: () => true,
          getPaused: () => true,
        }));
        return (
          <button
            data-testid="video-player"
            onClick={() => props.onSwitchSource?.()}
          >
            player
          </button>
        );
      }
    ),
  };
});

function episode(name: string, index = 0): Episode {
  return {
    ep_name: name,
    url: `https://example.test/${index}.m3u8`,
    suffix: "ffm3u8",
    index,
  };
}

function renderPlayer(state?: { episodes?: Episode[] }) {
  return render(
    <MemoryRouter
      initialEntries={[
        {
          pathname: "/player",
          search: "?site_id=1&original_id=ep-1&title=示例作品&ep=0",
          state,
        },
      ]}
    >
      <Routes>
        <Route path="/player" element={<Player />} />
      </Routes>
    </MemoryRouter>
  );
}

async function openSidebar() {
  await userEvent.click(screen.getByRole("button", { name: "展开选集" }));
}

describe("Player 集数与来源加载失败", () => {
  beforeEach(() => {
    episodesMock.mockReset();
    sourcesState.value = {
      data: { sources: [] },
      isError: false,
      refetch: vi.fn(),
    };
  });

  it("集数加载失败时显示明确文案，并提供可用的重试", async () => {
    episodesMock.mockRejectedValueOnce(new Error("network down"));
    episodesMock.mockResolvedValueOnce([episode("第2集")]);

    renderPlayer();

    expect(await screen.findByText("集数加载失败")).toBeInTheDocument();
    expect(screen.queryByText("加载中...")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "重试" }));

    await waitFor(() => expect(episodesMock).toHaveBeenCalledTimes(2));
    expect(await screen.findByText(/第2集/)).toBeInTheDocument();
  });

  it("返回空数组时显示没有播放地址，而不是一直加载中", async () => {
    episodesMock.mockResolvedValueOnce([]);

    renderPlayer();

    expect(
      await screen.findByText("该来源没有播放地址")
    ).toBeInTheDocument();
    expect(screen.queryByText("加载中...")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重试" })).toBeInTheDocument();
  });

  it("选集面板在加载失败时显示错误与重试", async () => {
    episodesMock.mockRejectedValueOnce(new Error("network down"));

    renderPlayer();

    await screen.findByText("集数加载失败");
    await openSidebar();

    // 底栏与选集面板都应展示错误态，而不是留白
    expect(screen.getAllByText("集数加载失败").length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByRole("button", { name: "重试" }).length).toBeGreaterThan(
      0
    );
  });

  it("来源列表加载失败时面板显示错误并可重试，换源入口保留", async () => {
    const refetch = vi.fn();
    episodesMock.mockResolvedValue([episode("第1集")]);
    sourcesState.value = {
      data: { sources: [] },
      isError: true,
      refetch,
    };

    renderPlayer();
    await screen.findByText(/第1集/);
    await openSidebar();

    await userEvent.click(screen.getByRole("button", { name: /换源/ }));

    expect(screen.getByText("来源列表加载失败")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "重试" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("来源为空且未失败时显示暂无可用来源", async () => {
    episodesMock.mockResolvedValue([episode("第1集")]);

    renderPlayer();
    await screen.findByText(/第1集/);

    // 播放器内置的换源入口打开来源面板
    await userEvent.click(screen.getByTestId("video-player"));
    await openSidebar();

    expect(await screen.findByText("暂无可用来源")).toBeInTheDocument();
    expect(screen.queryByText("来源列表加载失败")).not.toBeInTheDocument();
  });

  it("传入集数时直接使用，正常路径不再请求接口", async () => {
    episodesMock.mockResolvedValue([episode("网络集")]);

    renderPlayer({ episodes: [episode("传入集")] });

    expect(await screen.findByText(/传入集/)).toBeInTheDocument();
    expect(episodesMock).not.toHaveBeenCalled();
  });
});
