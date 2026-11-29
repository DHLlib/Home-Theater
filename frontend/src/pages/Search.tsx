import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useVideosInfinite } from "../hooks/useVideos";
import VideoCard from "../components/VideoCard";
import VirtualGrid from "../components/VirtualGrid";
import { useIsMobile } from "../hooks/useViewport";
import type { AggregatedVideo } from "../types";

function videoKey(item: AggregatedVideo): string {
  return item.id != null ? `v-${item.id}` : `${item.title}-${item.year ?? "null"}`;
}

export default function Search() {
  const navigate = useNavigate();
  const isMobile = useIsMobile();
  const [wd, setWd] = useState("");
  const [submittedWd, setSubmittedWd] = useState("");
  const sentinelRef = useRef<HTMLDivElement>(null);

  const {
    data,
    isLoading,
    isFetchingNextPage,
    hasNextPage,
    fetchNextPage,
    error,
  } = useVideosInfinite(
    { wd: submittedWd },
    { enabled: submittedWd.trim().length > 0 }
  );

  const videos = useMemo(() => data?.pages.flat() ?? [], [data]);

  const handleSearch = (e: React.FormEvent) => {
    e.preventDefault();
    const q = wd.trim();
    setSubmittedWd(q);
  };

  const hasSearched = submittedWd.length > 0;

  const renderItem = useCallback(
    (item: AggregatedVideo, options: { priority: boolean }) => (
      <VideoCard
        item={item}
        isMobile={isMobile}
        priority={options.priority}
      />
    ),
    [isMobile]
  );

  useEffect(() => {
    const el = sentinelRef.current;
    if (!el || !hasSearched || !hasNextPage || isLoading) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries[0].isIntersecting && !isFetchingNextPage) {
          void fetchNextPage();
        }
      },
      { rootMargin: "300px" }
    );
    observer.observe(el);
    return () => observer.disconnect();
  }, [fetchNextPage, hasNextPage, hasSearched, isFetchingNextPage, isLoading]);

  return (
    <div style={{ paddingBottom: isMobile ? 16 : 0 }}>
      <button
        className="btn"
        onClick={() => navigate("/")}
        style={{ alignSelf: "flex-start", padding: "4px 12px", fontSize: 13, marginBottom: 8 }}
        aria-label="返回首页"
      >
        ← 返回
      </button>
      <form
        onSubmit={handleSearch}
        className="row search-page"
        style={{
          marginBottom: 16,
          flexDirection: isMobile ? "column" : "row",
          alignItems: isMobile ? "stretch" : "center",
        }}
      >
        <input
          type="text"
          value={wd}
          onChange={(e) => setWd(e.target.value)}
          placeholder="输入关键字搜索..."
          style={{
            flex: 1,
            width: isMobile ? "100%" : undefined,
            padding: "8px 12px",
            borderRadius: 4,
            border: "1px solid var(--glass-border-bright)",
            background: "var(--glass-border)",
            color: "var(--text-primary)",
            minHeight: isMobile ? 44 : undefined,
          }}
        />
        <button
          type="submit"
          className="btn btn-primary"
          disabled={isLoading}
          style={{ width: isMobile ? "100%" : undefined, minHeight: isMobile ? 44 : undefined }}
        >
          {isLoading ? "搜索中..." : "搜索"}
        </button>
      </form>

      {error && (
        <div
          style={{
            padding: 12,
            background: "rgba(255,0,0,0.08)",
            border: "1px solid var(--danger)",
            borderRadius: 4,
            marginBottom: 12,
            fontSize: 13,
            color: "var(--danger)",
          }}
        >
          {error instanceof Error ? error.message : "搜索失败"}
        </div>
      )}

      {!isLoading && hasSearched && videos.length === 0 && !error && (
        <div className="empty" style={{ padding: 40 }}>
          未找到相关视频
        </div>
      )}

      <VirtualGrid
        items={videos}
        itemKey={videoKey}
        renderItem={renderItem}
        minItemWidth={isMobile ? 130 : 190}
        gap={isMobile ? 12 : 24}
        overscan={isMobile ? 1 : 0}
      />

      <div ref={sentinelRef} style={{ height: 1 }} />

      {hasSearched && hasNextPage && (
        <div style={{ textAlign: "center", padding: 20 }}>
          <button
            className="btn"
            onClick={() => fetchNextPage()}
            disabled={isFetchingNextPage}
          >
            {isFetchingNextPage ? "加载中..." : "加载更多"}
          </button>
        </div>
      )}
    </div>
  );
}
