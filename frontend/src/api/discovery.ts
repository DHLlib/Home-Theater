import { get } from "./client";
import type { DiscoveryRelated, DiscoverySeed } from "../types";

export const getRelatedVideos = (
  videoId: number,
  limit = 12,
  signal?: AbortSignal
) =>
  get<DiscoveryRelated>(
    `/api/discovery/related/${videoId}?limit=${limit}`,
    15000,
    signal
  );

export const getVideoMeta = (videoId: number, signal?: AbortSignal) =>
  get<DiscoverySeed>(`/api/discovery/meta/${videoId}`, 10000, signal);
