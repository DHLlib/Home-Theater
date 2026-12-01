import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { listSystemCategories } from "../api/system-categories";
import { getCategoryStats } from "../api/category-stats";

export const categoryQueryKeys = {
  system: ["systemCategories"] as const,
  stats: ["categoryStats"] as const,
};

/** 系统分类与统计全站共用同一份 Query，避免侧栏和分类栏各拉一次。 */
export function useSystemCategoriesQuery(enabled = true) {
  return useQuery({
    queryKey: categoryQueryKeys.system,
    queryFn: listSystemCategories,
    staleTime: 5 * 60 * 1000,
    enabled,
  });
}

export function useCategoryStatsQuery(enabled = true) {
  return useQuery({
    queryKey: categoryQueryKeys.stats,
    queryFn: getCategoryStats,
    staleTime: 60 * 1000,
    enabled,
  });
}

/** 分类结构或挂载关系变更后，主动刷新首页分类栏与统计。 */
export function invalidateCategoryQueries(queryClient: QueryClient) {
  void queryClient.invalidateQueries({ queryKey: categoryQueryKeys.system });
  void queryClient.invalidateQueries({ queryKey: categoryQueryKeys.stats });
  // 分类启停会改变视频可见性，必须让列表/搜索/推荐/首页分区立即重新取数。
  void queryClient.invalidateQueries({ queryKey: ["videos"] });
  void queryClient.invalidateQueries({ queryKey: ["recommendedVideos"] });
  void queryClient.invalidateQueries({ queryKey: ["homeSections"] });
}

export function useInvalidateCategoryQueries() {
  const queryClient = useQueryClient();
  return () => invalidateCategoryQueries(queryClient);
}
