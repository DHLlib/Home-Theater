import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import Explore from "../Explore";
import { getRelatedVideos } from "../../api/discovery";
import { searchVideos } from "../../api/videos";
import type { DiscoveryRelated } from "../../types";

vi.mock("../../api/videos", () => ({
  searchVideos: vi.fn(),
}));

vi.mock("../../api/discovery", () => ({
  getRelatedVideos: vi.fn(),
}));

vi.mock("../../components/DetailContent", () => ({
  default: ({ item }: { item: { title: string } }) => <h2>{item.title}</h2>,
}));

const RELATED: DiscoveryRelated = {
  seed: {
    id: 1,
    title: "沙丘2",
    year: 2024,
    poster_url: null,
    source_count: 4,
    matched: true,
    genres: ["科幻", "冒险"],
    keywords: ["desert"],
    collection: "沙丘",
  },
  nodes: [
    {
      id: 2,
      title: "沙丘",
      year: 2021,
      poster_url: null,
      source_count: 3,
      score: 13,
      shared_keywords: ["desert"],
      shared_genres: ["科幻"],
      same_collection: true,
      genres: ["科幻"],
    },
    {
      id: 3,
      title: "流浪地球",
      year: 2019,
      poster_url: null,
      source_count: 2,
      score: 7,
      shared_keywords: ["space"],
      shared_genres: ["科幻", "冒险"],
      same_collection: false,
      genres: ["科幻"],
    },
  ],
};

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/explore" element={<Explore />} />
      </Routes>
    </MemoryRouter>
  );
}

describe("Explore 探索页", () => {
  beforeEach(() => {
    vi.mocked(getRelatedVideos).mockResolvedValue(RELATED);
    vi.mocked(searchVideos).mockResolvedValue({ items: [] });
  });

  it("带 video 参数时加载中心作品和关联数量", async () => {
    renderAt("/explore?video=1");

    expect(
      await screen.findByRole("heading", { name: /沙丘2/ })
    ).toBeInTheDocument();
    expect(
      await screen.findByText(/已连出 2 部相关作品/)
    ).toBeInTheDocument();
    expect(getRelatedVideos).toHaveBeenCalledWith(
      1,
      20,
      expect.any(AbortSignal)
    );
  });

  it("详情卡支持折叠与展开", async () => {
    renderAt("/explore?video=1");
    expect(await screen.findByText(/已连出 2 部相关作品/)).toBeInTheDocument();
    const card = document.querySelector(".explore-card");

    fireEvent.click(screen.getByRole("button", { name: "折叠详情卡" }));
    expect(card?.className).toContain("is-collapsed");

    fireEvent.click(screen.getByRole("button", { name: "展开详情卡" }));
    expect(card?.className).not.toContain("is-collapsed");
  });

  it("没有中心作品时显示搜索引导", () => {
    renderAt("/explore");

    expect(
      screen.getByRole("heading", { name: /从一部片出发/ })
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "沙丘" })).toBeInTheDocument();
  });

  it("搜索结果点击后切换中心作品", async () => {
    vi.mocked(searchVideos).mockResolvedValue({
      items: [
        {
          id: 7,
          title: "星际穿越",
          year: 2014,
          poster_url: null,
          sources: [],
        },
      ],
    });
    renderAt("/explore");

    fireEvent.change(screen.getByLabelText("搜索影片"), {
      target: { value: "星际" },
    });

    const result = await screen.findByRole("option", { name: /星际穿越/ });
    fireEvent.click(result);

    await waitFor(() => {
      expect(getRelatedVideos).toHaveBeenCalledWith(
        7,
        20,
        expect.any(AbortSignal)
      );
    });
  });
});
