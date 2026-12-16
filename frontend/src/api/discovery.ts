import { get, getSilent } from "./client";
import type { DiscoveryRelated, DiscoverySeed } from "../types";

export const getRelatedVideos = (
  videoId: number,
  limit = 12,
  signal?: AbortSignal
) =>
  getSilent<DiscoveryRelated>(
    `/api/discovery/related/${videoId}?limit=${limit}`,
    15000,
    signal
  );

export const getVideoMeta = (videoId: number, signal?: AbortSignal) =>
  get<DiscoverySeed>(`/api/discovery/meta/${videoId}`, 10000, signal);

/**
 * 按标题 + 年份取作品元信息。
 *
 * 聚合行 id 会随增量刷新变化，详情卡片这类跨请求场景用稳定键，避免缓存里的
 * 旧 id 打回 404；附属信息失败不弹 toast。
 */
export const getWorkMeta = (
  title: string,
  year?: number | null,
  signal?: AbortSignal
) => {
  const params = new URLSearchParams({ title });
  if (year != null) params.set("year", String(year));
  return getSilent<DiscoverySeed>(
    `/api/discovery/meta?${params.toString()}`,
    10000,
    signal
  );
};
