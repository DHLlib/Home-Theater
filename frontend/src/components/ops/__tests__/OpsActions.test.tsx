import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import StatBar from "../StatBar";
import { CleanupAction } from "../OpsActions";
import type { CrawlerStatsResponse } from "../../../types";

const stats: CrawlerStatsResponse = {
  total: 1627619,
  by_site: [],
  with_detail: 1626570,
  without_detail: 0,
  pending_detail: 0,
  upstream_failed: 768,
  disabled_without_detail: 281,
  aggregated_count: 407111,
  last_updated_at: null,
  history: [],
  computed_at: null,
};

describe("StatBar", () => {
  it("按收录、质量、异常三段展示统计，异常数带危险色", () => {
    const { container } = render(
      <StatBar stats={stats} loading={false} error={false} onRetry={vi.fn()} />
    );
    expect(screen.getByText("已收录")).toBeInTheDocument();
    expect(screen.getByText("1,627,619")).toBeInTheDocument();
    expect(screen.getByText("0")).toBeInTheDocument();
    expect(screen.getByText("768").closest(".ops-stat-item")).toHaveClass("is-danger");
    expect(container.querySelectorAll(".ops-stat-group")).toHaveLength(3);
  });

  it("加载时保留同样的六格骨架并标记 busy", () => {
    const { container } = render(
      <StatBar stats={undefined} loading error={false} onRetry={vi.fn()} />
    );
    expect(container.querySelectorAll(".ops-stat-item")).toHaveLength(6);
    expect(container.querySelector(".ops-stat-line")).toHaveAttribute(
      "aria-busy",
      "true"
    );
  });

  it("失败时在同一行内提供重试", () => {
    const onRetry = vi.fn();
    render(<StatBar stats={undefined} loading={false} error onRetry={onRetry} />);
    fireEvent.click(screen.getByRole("button", { name: "重试" }));
    expect(onRetry).toHaveBeenCalled();
  });
});

describe("CleanupAction", () => {
  it("速度档位收在弹出层里，选择后回传并保持展开", () => {
    const onSpeedChange = vi.fn();
    render(
      <CleanupAction
        speed="eco"
        onSpeedChange={onSpeedChange}
        busy={false}
        disabled={false}
        onStart={vi.fn()}
      />
    );
    expect(screen.queryByRole("radiogroup")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "清理速度 省流" }));
    fireEvent.click(screen.getByRole("radio", { name: "快速" }));
    expect(onSpeedChange).toHaveBeenCalledWith("fast");
  });

  it("启动清理回调与禁用态生效", () => {
    const onStart = vi.fn();
    const { rerender } = render(
      <CleanupAction
        speed="normal"
        onSpeedChange={vi.fn()}
        busy={false}
        disabled={false}
        onStart={onStart}
      />
    );
    fireEvent.click(screen.getByRole("button", { name: "清理失效资源" }));
    expect(onStart).toHaveBeenCalled();
    rerender(
      <CleanupAction
        speed="normal"
        onSpeedChange={vi.fn()}
        busy
        disabled={false}
        onStart={onStart}
      />
    );
    expect(screen.getByRole("button", { name: "清理进行中…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "清理速度 标准" })).toBeDisabled();
  });
});
