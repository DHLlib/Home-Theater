import { render, screen, waitFor } from "@testing-library/react";
import { fireEvent } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { FavoritesProvider } from "../useFavorites";
import VideoCard from "../../components/VideoCard";
import type { AggregatedVideo } from "../../types";

const api = vi.hoisted(() => ({
  listFavorites: vi.fn(),
  toggleFavorite: vi.fn(),
  removeFavorite: vi.fn(),
}));

vi.mock("../../api/favorites", () => ({
  listFavorites: api.listFavorites,
  toggleFavorite: api.toggleFavorite,
  removeFavorite: api.removeFavorite,
  getFavoriteStatus: vi.fn(),
}));

const a: AggregatedVideo = {
  id: 1,
  title: "收藏测试 A",
  year: 2026,
  poster_url: null,
  sources: [{ site_id: 1, original_id: "a" }],
};
const b: AggregatedVideo = {
  id: 2,
  title: "收藏测试 B",
  year: 2026,
  poster_url: null,
  sources: [{ site_id: 1, original_id: "b" }],
};

function renderCards() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <FavoritesProvider>
        <MemoryRouter>
          <VideoCard item={a} isMobile={false} />
          <VideoCard item={b} isMobile={false} />
        </MemoryRouter>
      </FavoritesProvider>
    </QueryClientProvider>
  );
}

describe("FavoritesProvider", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.listFavorites.mockResolvedValue([
      {
        id: 10,
        title: a.title,
        year: a.year,
        poster_url: null,
        sources: a.sources,
        created_at: "2026-01-01T00:00:00Z",
      },
    ]);
    api.toggleFavorite.mockResolvedValue({ favorited: true, id: 11 });
  });

  it("多张卡片只发一次收藏列表请求，并共享收藏状态", async () => {
    renderCards();

    await waitFor(() => {
      expect(screen.getByLabelText(`取消收藏 ${a.title}`)).toBeInTheDocument();
    });
    expect(api.listFavorites).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText(`收藏 ${b.title}`)).toBeInTheDocument();
  });

  it("收藏成功后同片卡片即时更新", async () => {
    renderCards();
    await waitFor(() => {
      expect(screen.getByLabelText(`收藏 ${b.title}`)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByLabelText(`收藏 ${b.title}`));

    await waitFor(() => {
      expect(screen.getByLabelText(`取消收藏 ${b.title}`)).toBeInTheDocument();
    });
    expect(api.toggleFavorite).toHaveBeenCalledTimes(1);
  });
});
