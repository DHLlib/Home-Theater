import { useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useDetailQuery } from "../../hooks/useVideos";
import {
  mergeSourceQuality,
  orderSourcesByQuality,
  playSourceKey,
  useAutoMediaAnalysis,
  usePlaySources,
} from "../../hooks/usePlaySources";
import { usePlaybackFeatures } from "../../hooks/usePlaybackFeatures";
import {
  toggleFavorite,
  getFavoriteStatus,
} from "../../api/favorites";
import { getDownloadRoot } from "../../api/settings";
import { createDownloadBatch } from "../../api/downloads";
import { toastError, toastSuccess } from "../../utils/toast";
import { HeartIcon, PlayIcon } from "../../components/icons";
import EpisodeList from "../../components/EpisodeList";
import SourcePicker from "../../components/SourcePicker";
import SourceBadges from "../../components/SourceBadges";
import MobileEpisodeSheet from "./MobileEpisodeSheet";
import PosterImage from "../../components/PosterImage";
import PosterEmpty from "../../components/PosterEmpty";
import { cleanIntro, describeDetailError, describeSourceError } from "../../components/DetailContent";
import { displayYear } from "../../utils/year";
import type {
  AggregatedVideo,
  DownloadBatchItem,
  SourceDetail,
  SourceRef,
} from "../../types";

interface DetailState {
  title: string;
  year: number | null;
  sources: SourceRef[];
  poster_url: string | null;
}

function sourceKey(s: SourceDetail | SourceRef): string {
  return `${s.site_id}-${s.original_id}`;
}

const sourceStateStyle: CSSProperties = {
  marginTop: 16,
  padding: "14px 16px",
  display: "flex",
  flexDirection: "column",
  alignItems: "flex-start",
  gap: 8,
  border: "1px solid var(--border)",
  borderRadius: 12,
  background: "var(--bg-surface)",
  color: "var(--text-secondary)",
  fontSize: 13,
};

const sourceStateTitleStyle: CSSProperties = {
  color: "var(--text-primary)",
  fontSize: 14,
  fontWeight: 600,
};

const retryButtonStyle: CSSProperties = {
  minHeight: 44,
  minWidth: 88,
};

const failedListStyle: CSSProperties = {
  margin: 0,
  paddingLeft: 18,
  display: "grid",
  gap: 4,
  lineHeight: 1.5,
};

function failedSourceLabel(siteName: string | null | undefined, siteId: number) {
  return siteName?.trim() || `站点 #${siteId}`;
}

function pickPoster(
  item: Partial<AggregatedVideo>,
  detail?: SourceDetail
): string | undefined {
  if (item.poster_url) return item.poster_url;
  if (detail?.poster_url) return detail.poster_url;
  if (item.poster_urls && item.poster_urls.length > 0) {
    return item.poster_urls.find((u) => u?.trim()) || item.poster_urls[0];
  }
  return undefined;
}

function ChevronIcon({ open }: { open: boolean }) {
  return (
    <svg
      width={18}
      height={18}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={2}
      strokeLinecap="round"
      strokeLinejoin="round"
      style={{
        transform: open ? "rotate(180deg)" : "rotate(0deg)",
        transition: "transform var(--dur-base) var(--ease-out)",
      }}
      aria-hidden="true"
    >
      <polyline points="6 9 12 15 18 9" />
    </svg>
  );
}

export default function MobileDetailView() {
  const location = useLocation();
  const navigate = useNavigate();
  const state = (location.state as DetailState | null) || {
    title: "",
    year: null,
    sources: [],
    poster_url: null,
  };

  const item: AggregatedVideo = useMemo(
    () => ({
      title: state.title || "",
      year: state.year ?? null,
      poster_url: state.poster_url ?? null,
      sources: state.sources || [],
    }),
    [state]
  );

  const {
    data: detailResp,
    isLoading,
    isError,
    error,
    refetch,
  } = useDetailQuery(item.title, item.year, item.sources);
  const detail = detailResp?.sources ?? [];
  const failedSources = detailResp?.failed_sources ?? [];
  const { data: playSourceResponse } = usePlaySources(item.title, item.year);
  const { data: playbackFeatures } = usePlaybackFeatures();
  const analysisAllowed = playbackFeatures?.media_analysis ?? true;
  const playSources = useMemo(
    () => playSourceResponse?.sources ?? [],
    [playSourceResponse]
  );
  const sortedDetail = useMemo(
    () => orderSourcesByQuality(detail, playSources),
    [detail, playSources]
  );
  const playSourceByKey = useMemo(
    () => new Map(playSources.map((source) => [playSourceKey(source), source])),
    [playSources]
  );
  const pickerSources = useMemo(
    () => mergeSourceQuality(item.sources, playSources),
    [item.sources, playSources]
  );

  const detailReady = !isLoading && detail.length > 0;
  const analysis = useAutoMediaAnalysis(
    item.title,
    item.year,
    analysisAllowed && detailReady
  );

  const [expandedSources, setExpandedSources] = useState<Set<string>>(new Set());
  const [isFavorited, setIsFavorited] = useState(false);
  const [downloadingKey, setDownloadingKey] = useState<string | null>(null);
  const [pickerOpen, setPickerOpen] = useState(false);
  // 已完成「显式选源」、等待用户选集的那个来源；null 表示选集抽屉关闭
  const [episodePickerSource, setEpisodePickerSource] =
    useState<SourceDetail | null>(null);
  const isMountedRef = useRef(true);

  useEffect(() => {
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (sortedDetail.length === 0) return;
    setExpandedSources((current) => {
      if (current.size > 0) return current;
      return new Set([sourceKey(sortedDetail[0])]);
    });
  }, [sortedDetail]);

  useEffect(() => {
    let cancelled = false;
    getFavoriteStatus(item.title, item.year).then((res) => {
      if (!cancelled) setIsFavorited(res.favorited);
    });
    return () => {
      cancelled = true;
    };
  }, [item.title, item.year]);

  const toggleSource = (key: string) => {
    setExpandedSources((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const buildPlayerUrl = (
    siteId: number,
    originalId: string,
    epIndex: number
  ) => {
    const yearParam = item.year != null ? `&year=${item.year}` : "";
    return `/player?site_id=${siteId}&original_id=${encodeURIComponent(
      originalId
    )}&ep=${epIndex}&title=${encodeURIComponent(item.title)}${yearParam}`;
  };

  const handlePlayFirst = () => {
    // 硬契约：不允许自动挑源。这里只打开选源浮层，由用户显式点选。
    if (detail.length === 0) {
      toastError("暂无可播放来源");
      return;
    }
    setPickerOpen(true);
  };

  const onConfirmSource = (source: SourceRef) => {
    setPickerOpen(false);
    const d = detail.find(
      (s) =>
        s.site_id === source.site_id && s.original_id === source.original_id
    );
    if (!d) {
      // 详情尚未就绪（整体失败、该来源失败或仍在加载）：不能误报“没有集数”
      toastError("详情尚未加载，请重试");
      return;
    }
    if (d.episodes.length === 0) {
      toastError("该源暂无可用集数");
      return;
    }
    // 硬契约的第二段：选完源不直接播，先让用户显式选集。
    setEpisodePickerSource(d);
  };

  const closeEpisodePicker = () => {
    // 取消（关闭 / 点遮罩 / Esc / 下滑）只回到详情页，不触发播放
    setEpisodePickerSource(null);
  };

  const handlePlayEpisode = (s: SourceDetail, index: number) => {
    navigate(buildPlayerUrl(s.site_id, s.original_id, index), {
      state: { episodes: s.episodes },
    });
  };

  const handlePickEpisodeInSheet = (s: SourceDetail, index: number) => {
    setEpisodePickerSource(null);
    handlePlayEpisode(s, index);
  };

  const handleFavorite = () => {
    toggleFavorite({
      title: item.title,
      year: item.year,
      poster_url: item.poster_url || detail[0]?.poster_url || undefined,
      sources: item.sources,
    })
      .then((res) => {
        setIsFavorited(res.favorited);
        toastSuccess(res.favorited ? "已收藏" : "已取消收藏");
      })
      .catch(() => toastError("收藏操作失败"));
  };

  const handleDownloadSource = async (s: SourceDetail) => {
    if (s.episodes.length === 0) {
      toastError("该源暂无可用集数");
      return;
    }
    const root = await getDownloadRoot();
    if (!root) {
      toastError("请先配置下载根目录");
      navigate("/me/settings");
      return;
    }
    const key = sourceKey(s);
    setDownloadingKey(key);
    try {
      const episodes: DownloadBatchItem[] = s.episodes.map((ep) => ({
        episode_index: ep.index,
        episode_name: ep.ep_name,
        url: ep.url,
        suffix: ep.suffix,
      }));
      const result = await createDownloadBatch({
        site_id: s.site_id,
        original_id: s.original_id,
        title: item.title,
        year: item.year,
        episodes,
      });
      const parts: string[] = [];
      if (result.created.length) parts.push(`新建 ${result.created.length} 个`);
      if (result.skipped.length) parts.push(`跳过 ${result.skipped.length} 个`);
      if (result.recreated.length)
        parts.push(`重建 ${result.recreated.length} 个`);
      toastSuccess(parts.length > 0 ? parts.join("，") : "下载任务处理完成");
    } catch {
      // client.ts 已 toast
    } finally {
      if (isMountedRef.current) setDownloadingKey(null);
    }
  };

  const poster = pickPoster(item, detail[0]);
  const firstSource = sortedDetail.find((d) => d.episodes.length > 0);

  const sourceSubtitle = (s: SourceRef): string | undefined => {
    const d = detail.find(
      (x) => x.site_id === s.site_id && x.original_id === s.original_id
    );
    const parts: string[] = [];
    if (d) parts.push(`${d.episodes.length} 集`);
    if (s.type) parts.push(s.type);
    if (s.remarks) parts.push(s.remarks);
    return parts.length > 0 ? parts.join(" · ") : undefined;
  };

  // 无 state 直开 /detail 时没有标题：给出非法入口提示，不渲染空标题空态。
  // 守卫必须放在所有 hooks 之后，保持 hooks 调用顺序稳定。
  if (!item.title.trim()) {
    return (
      <div className="mobile-detail">
        <div className="mobile-empty" style={{ padding: 40 }}>
          <div className="mobile-empty-title">非法入口，请从首页进入。</div>
        </div>
      </div>
    );
  }

  return (
    <div className="mobile-detail">
      <header className="mobile-detail-header">
        <button
          className="mobile-back-btn"
          aria-label="返回"
          onClick={() => {
            if (window.history.length > 1) navigate(-1);
            else navigate("/");
          }}
        >
          <svg
            width="20"
            height="20"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth={2.5}
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            <polyline points="15 18 9 12 15 6" />
          </svg>
        </button>
        <h1 className="mobile-detail-title" title={item.title}>
          {item.title}
        </h1>
      </header>

      <div className="mobile-detail-body">
        <div className="mobile-detail-meta">
          <div className="mobile-detail-poster">
            <PosterImage
              title={item.title}
              year={item.year}
              posterUrl={poster}
              posterUrls={item.poster_urls}
              alt={item.title}
              loading="eager"
              style={{ width: "100%", height: "100%", objectFit: "cover" }}
              placeholder={<PosterEmpty />}
            />
          </div>
          <div className="mobile-detail-info">
            <h2 className="dc-title">{item.title}</h2>
            <div className="dc-meta tnum">
              {[
                item.year != null
                  ? String(displayYear(item.year) ?? "") || null
                  : null,
                detail[0]?.area ?? null,
                detail[0]?.type_name ?? null,
                item.sources.length > 0 ? `${item.sources.length} 个来源` : null,
              ]
                .filter(Boolean)
                .map((label, i) => (
                  <span key={`${label}-${i}`}>
                    {i > 0 && <i aria-hidden="true">·</i>}
                    {label}
                  </span>
                ))}
            </div>
            {(detail[0]?.director || detail[0]?.actors) && (
              <div className="dc-credits">
                {detail[0]?.director && <span>导演 {detail[0].director}</span>}
                {detail[0]?.actors && <span>演员 {detail[0].actors}</span>}
              </div>
            )}
          </div>
        </div>

        <div className="dc-actions dc-actions-page">
          <button
            type="button"
            className="dc-btn dc-btn-primary"
            disabled={!firstSource || isLoading}
            onClick={handlePlayFirst}
          >
            <PlayIcon size={15} />
            立即播放
          </button>
          <button
            type="button"
            className={`dc-btn dc-btn-fav${isFavorited ? " is-on" : ""}`}
            onClick={handleFavorite}
            aria-pressed={isFavorited}
          >
            <HeartIcon
              size={15}
              style={{ fill: isFavorited ? "currentColor" : "none" }}
            />
            {isFavorited ? "已收藏" : "收藏"}
          </button>
          <button
            type="button"
            className="dc-btn"
            onClick={() => navigate("/downloads")}
          >
            查看下载
          </button>
        </div>

        {detail[0]?.intro && (
          <div className="mobile-detail-desc">{cleanIntro(detail[0].intro)}</div>
        )}

        {isLoading && detail.length === 0 && (
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              gap: 10,
              padding: "32px 0",
              color: "var(--text-secondary)",
              fontSize: 13,
            }}
          >
            <div className="spinner" style={{ width: 18, height: 18 }} />
            正在加载源信息...
          </div>
        )}

        {/* 详情整体失败：与“确实没有来源”区分，并给出可读原因与重试。 */}
        {!isLoading && detail.length === 0 && isError && (
          <div style={sourceStateStyle} role="alert">
            <div style={sourceStateTitleStyle}>源信息加载失败</div>
            <div>{describeDetailError(error)}</div>
            <button
              type="button"
              className="dc-btn"
              style={retryButtonStyle}
              onClick={() => void refetch()}
            >
              重试
            </button>
          </div>
        )}

        {/* 请求本身成功、但所有来源都失败：列出站点与原因。 */}
        {!isLoading && detail.length === 0 && !isError && failedSources.length > 0 && (
          <div style={sourceStateStyle} role="alert">
            <div style={sourceStateTitleStyle}>源信息暂不可用</div>
            <ul style={failedListStyle}>
              {failedSources.map((failed) => (
                <li key={`${failed.site_id}-${failed.error ?? "unknown"}`}>
                  {failedSourceLabel(failed.site_name, failed.site_id)}：
                  {describeSourceError(failed.error)}
                </li>
              ))}
            </ul>
            <button
              type="button"
              className="dc-btn"
              style={retryButtonStyle}
              onClick={() => void refetch()}
            >
              重试
            </button>
          </div>
        )}

        {/* 只有请求成功且确实没有来源时才说“暂无可用源信息”。 */}
        {!isLoading &&
          detail.length === 0 &&
          !isError &&
          failedSources.length === 0 && (
            <div className="mobile-empty" style={{ padding: 40 }}>
              <div className="mobile-empty-title">暂无可用源信息</div>
            </div>
          )}

        {/* 部分来源失败：保留可用来源列表，同时在顶部给出提示。 */}
        {detail.length > 0 && failedSources.length > 0 && (
          <div style={sourceStateStyle}>
            <div style={sourceStateTitleStyle}>部分来源加载失败</div>
            <ul style={failedListStyle}>
              {failedSources.map((failed) => (
                <li key={`${failed.site_id}-${failed.error ?? "unknown"}`}>
                  {failedSourceLabel(failed.site_name, failed.site_id)}：
                  {describeSourceError(failed.error)}
                </li>
              ))}
            </ul>
            <button
              type="button"
              className="dc-btn"
              style={retryButtonStyle}
              onClick={() => void refetch()}
            >
              重试
            </button>
          </div>
        )}

        {detail.length > 0 && (
          <section className="dc-sources">
            <div className="dc-sources-head">
              <h3>来源</h3>
              <span className="dc-sources-count tnum">{detail.length} 个</span>
              <span className="dc-sources-hint">选一个来源，展开选集</span>
              {(analysis.analyzing || !analysisAllowed) && (
                <span className="dc-source-analysis-status" role="status">
                  {analysisAllowed ? "正在自动分析画质…" : "自动分析已关闭"}
                </span>
              )}
            </div>
            <div className="source-list">
              {sortedDetail.map((s) => {
                const key = sourceKey(s);
                const quality = playSourceByKey.get(playSourceKey(s));
                const expanded = expandedSources.has(key);
                return (
                  <div
                    key={key}
                    className={`source-block${expanded ? " expanded" : ""}`}
                  >
                    <button
                      type="button"
                      className="source-header"
                      onClick={() => toggleSource(key)}
                      aria-expanded={expanded}
                    >
                      <span className="source-name-block">
                        <span className="row" style={{ alignItems: "center", gap: 8 }}>
                          <span>{s.site_name || `站点 #${s.site_id}`}</span>
                          <SourceBadges source={quality ?? s} />
                          {s.type_name && (
                            <span className="source-type">{s.type_name}</span>
                          )}
                        </span>
                        {quality?.media?.description && (
                          <span className="source-quality tnum">
                            {quality.media.description}
                          </span>
                        )}
                        {quality?.recommendation_reason && (
                          <span className="source-quality tnum">
                            {quality.recommendation_reason}
                          </span>
                        )}
                      </span>
                      <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
                        <span className="source-ep-count tnum">
                          {s.episodes.length} 集
                        </span>
                        <ChevronIcon open={expanded} />
                      </span>
                    </button>
                    {expanded && (
                      <div className="source-body">
                        <EpisodeList
                          episodes={s.episodes}
                          onPick={(index) => handlePlayEpisode(s, index)}
                        />
                        {s.episodes.length > 0 && (
                          <button
                            type="button"
                            className="dc-btn source-download-all"
                            disabled={downloadingKey === key}
                            onClick={() => handleDownloadSource(s)}
                          >
                            {downloadingKey === key
                              ? "创建下载中…"
                              : `下载全部（${s.episodes.length} 集）`}
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </section>
        )}
      </div>

      <SourcePicker
        open={pickerOpen}
        sources={pickerSources}
        title="选择播放源"
        onCancel={() => setPickerOpen(false)}
        onConfirm={onConfirmSource}
        formatSubtitle={sourceSubtitle}
      />

      <MobileEpisodeSheet
        source={episodePickerSource}
        onClose={closeEpisodePicker}
        onPick={handlePickEpisodeInSheet}
      />
    </div>
  );
}
