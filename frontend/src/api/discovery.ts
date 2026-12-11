import { get } from "./client";
import type { DiscoveryRelated } from "../types";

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
