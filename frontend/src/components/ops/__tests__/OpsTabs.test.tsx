import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import OpsTabs from "../OpsTabs";

describe("OpsTabs", () => {
  it("使用标准 tab 语义并支持方向键", () => {
    const onChange = vi.fn();
    render(<OpsTabs value="overview" onChange={onChange} />);
    const tabs = screen.getAllByRole("tab");
    expect(tabs).toHaveLength(4);
    expect(screen.getByRole("tab", { name: "总览" })).toHaveAttribute(
      "aria-selected",
      "true"
    );
    fireEvent.keyDown(screen.getByRole("tablist"), { key: "ArrowRight" });
    expect(onChange).toHaveBeenCalledWith("sites");
    fireEvent.keyDown(screen.getByRole("tablist"), { key: "End" });
    expect(onChange).toHaveBeenCalledWith("logs");
  });

  it("点击切换栏目", () => {
    const onChange = vi.fn();
    render(<OpsTabs value="overview" onChange={onChange} />);
    fireEvent.click(screen.getByRole("tab", { name: "任务" }));
    expect(onChange).toHaveBeenCalledWith("tasks");
  });
});
