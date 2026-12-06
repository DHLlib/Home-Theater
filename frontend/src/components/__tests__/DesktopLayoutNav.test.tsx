import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryRouter,
  RouterProvider,
  useLocation,
} from "react-router-dom";
import Layout from "../Layout";
import Home from "../../pages/Home";

vi.mock("../../api/favorites", () => ({
  getFavoriteStatus: vi.fn(() =>
    Promise.resolve({ favorited: false, id: null })
  ),
  toggleFavorite: vi.fn(() => Promise.resolve({ favorited: true, id: 1 })),
}));

const categories = [
  {
    id: 1,
    parent_id: null,
    name: "电影",
    sort: 1,
    enabled: true,
    children: [
      { id: 11, parent_id: 1, name: "动作片", sort: 1, enabled: true, children: [] },
      { id: 12, parent_id: 1, name: "喜剧片", sort: 2, enabled: true, children: [] },
    ],
  },
  {
    id: 2,
    parent_id: null,
    name: "连续剧",
    sort: 2,
    enabled: true,
    children: [],
  },
  {
    id: 3,
    parent_id: null,
    name: "体育",
    sort: 3,
    enabled: true,
    children: [],
  },
];

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function mockFetch() {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = input.toString();
    if (url.includes("/api/system-categories")) return jsonResponse(categories);
    if (url.includes("/api/sites")) {
      return jsonResponse([{ id: 1, name: "测试站", enabled: true, sort: 1 }]);
    }
    if (url.includes("/api/videos/home-sections")) {
      return jsonResponse({ sections: [{ category: "电影", items: [] }] });
    }
    if (url.includes("/api/videos/categories/stats")) {
      return jsonResponse({ counts: { 电影: 1 }, uncategorized: 0, total: 1 });
    }
    if (url.includes("/api/videos/crawler/status")) {
      return jsonResponse({ running: false, site_status: {} });
    }
    if (url.includes("/api/videos?")) {
      return jsonResponse({ items: [] });
    }
    return jsonResponse({}, 404);
  });
}

function LocationProbe() {
  const location = useLocation();
  return (
    <span data-testid="location">{location.pathname + location.search}</span>
  );
}

function renderApp(initialEntry = "/") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const router = createMemoryRouter(
    [
      {
        path: "/",
        element: <Layout />,
        children: [
          {
            index: true,
            element: (
              <>
                <LocationProbe />
                <Home />
              </>
            ),
          },
          { path: "settings", element: <div>设置页</div> },
          { path: "downloads", element: <div>下载页</div> },
          { path: "favorites", element: <div>收藏页</div> },
          { path: "progress", element: <div>最近页</div> },
          { path: "ops", element: <div>运维页</div> },
        ],
      },
    ],
    { initialEntries: [initialEntry] }
  );
  return render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>
  );
}

describe("DesktopLayout 顶栏", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", mockFetch());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("单行展示品牌、分类与次要入口", async () => {
    renderApp();

    expect(screen.getByLabelText("Home Theater 首页")).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "电影" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "连续剧" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "体育" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "首页" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "收藏" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "最近" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "运维" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "下载" })).toHaveAttribute(
      "href",
      "/downloads"
    );
    expect(screen.getByRole("link", { name: "设置" })).toHaveAttribute(
      "href",
      "/settings"
    );
    // 页内不再有第二行分类锚点
    expect(
      screen.queryByRole("navigation", { name: "首页分类" })
    ).not.toBeInTheDocument();
  });

  it("点击分类进入筛选页，悬停展开子分类", async () => {
    const user = userEvent.setup();
    renderApp();

    const movie = await screen.findByRole("button", { name: "电影" });
    await user.hover(movie);
    expect(await screen.findByRole("menuitem", { name: "动作片" })).toBeInTheDocument();

    await user.click(screen.getByRole("menuitem", { name: "喜剧片" }));
    await waitFor(() => {
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/?category=%E5%96%9C%E5%89%A7%E7%89%87"
      );
    });
  });

  it("设置收进右侧图标，不再占用导航文字位", async () => {
    renderApp();

    const settings = screen.getByRole("link", { name: "设置" });
    expect(settings).toHaveClass("nav-icon-btn");
  });

  it("Ctrl+K 聚焦顶栏搜索", async () => {
    renderApp();

    const search = screen.getByRole("searchbox", { name: "搜索" });
    expect(search).not.toHaveFocus();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(search).toHaveFocus();
  });

  it("输入后出现清除按钮，点击清空并保持焦点", async () => {
    const user = userEvent.setup();
    renderApp();

    const search = screen.getByRole("searchbox", { name: "搜索" });
    await user.type(search, "测试");
    await user.click(screen.getByRole("button", { name: "清除搜索" }));

    expect(search).toHaveValue("");
    expect(search).toHaveFocus();
  });

  it("搜索提交后进入首页并带上关键词", async () => {
    const user = userEvent.setup();
    renderApp();

    const search = screen.getByRole("searchbox", { name: "搜索" });
    await user.type(search, "测试片");
    fireEvent.submit(search.closest("form")!);

    await waitFor(() => {
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/?wd=%E6%B5%8B%E8%AF%95%E7%89%87"
      );
    });
  });
});
