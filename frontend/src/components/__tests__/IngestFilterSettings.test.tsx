import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import IngestFilterSettings from "../IngestFilterSettings";

const mocks = vi.hoisted(() => ({
  getIngestFilter: vi.fn(),
  setIngestFilter: vi.fn(),
  purgeIngestFilter: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));

vi.mock("../../api/settings", () => ({
  getIngestFilter: mocks.getIngestFilter,
  setIngestFilter: mocks.setIngestFilter,
  purgeIngestFilter: mocks.purgeIngestFilter,
}));

vi.mock("../../utils/toast", () => ({
  toastSuccess: mocks.toastSuccess,
  toastError: mocks.toastError,
}));

const initial = {
  enabled: false,
  keywords: [],
  match_type_name: true,
  defaults: ["影视解说", "电影解说"],
  max_keywords: 30,
};

describe("采集过滤设置", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.getIngestFilter.mockResolvedValue(initial);
    mocks.setIngestFilter.mockImplementation(async (payload: any) => payload);
    mocks.purgeIngestFilter.mockResolvedValue({
      deleted: 0,
      titles: 0,
      truncated: false,
      refreshed: true,
    });
  });

  it("添加关键词并启用后按完整规则保存", async () => {
    render(<IngestFilterSettings />);

    const input = await screen.findByLabelText("新增拦截关键词");
    await userEvent.type(input, "影视解说{Enter}");
    expect(screen.getByText("影视解说")).toBeTruthy();

    fireEvent.click(screen.getByLabelText("启用采集过滤"));
    await userEvent.click(screen.getByRole("button", { name: "保存规则" }));

    await waitFor(() => {
      expect(mocks.setIngestFilter).toHaveBeenCalledWith({
        enabled: true,
        keywords: ["影视解说"],
        match_type_name: true,
      });
    });
  });

  it("启用但没有关键词时不提交并提示", async () => {
    render(<IngestFilterSettings />);

    await screen.findByLabelText("新增拦截关键词");
    fireEvent.click(screen.getByLabelText("启用采集过滤"));
    await userEvent.click(screen.getByRole("button", { name: "保存规则" }));

    expect(mocks.setIngestFilter).not.toHaveBeenCalled();
    expect(mocks.toastError).toHaveBeenCalledWith("启用前请至少添加一个关键词");
  });

  it("规则未启用时禁用清理按钮", async () => {
    render(<IngestFilterSettings />);

    const purgeButton = await screen.findByRole("button", {
      name: "清理已入库条目",
    });
    expect((purgeButton as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("先保存并启用规则后才能清理")).toBeTruthy();
  });

  it("已启用规则时点击清理会调用接口", async () => {
    mocks.getIngestFilter.mockResolvedValue({
      ...initial,
      enabled: true,
      keywords: ["影视解说"],
    });
    mocks.purgeIngestFilter.mockResolvedValue({
      deleted: 12,
      titles: 5,
      truncated: false,
      refreshed: true,
    });

    render(<IngestFilterSettings />);

    const purgeButton = await screen.findByRole("button", {
      name: "清理已入库条目",
    });
    await waitFor(() => expect((purgeButton as HTMLButtonElement).disabled).toBe(false));
    await userEvent.click(purgeButton);

    await waitFor(() => expect(mocks.purgeIngestFilter).toHaveBeenCalledTimes(1));
    expect(mocks.toastSuccess).toHaveBeenCalledWith("已清理 12 条");
  });
});
