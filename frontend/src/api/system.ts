import { get } from "./client";
import type { EnrichmentStats } from "../types";

export const getEnrichmentStats = () =>
  get<EnrichmentStats>("/api/system/enrichment/stats", 10000);
