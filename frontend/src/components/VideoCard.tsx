import React, { useCallback } from "react";
import { motion } from "framer-motion";
import { useLocation, useNavigate } from "react-router-dom";
import { toastError, toastSuccess } from "../utils/toast";
import { displayYear } from "../utils/year";
import { useFavorites } from "../hooks/useFavorites";
import PosterImage from "./PosterImage";
import PosterEmpty from "./PosterEmpty";
import { posterLayoutId } from "./DetailContent";
import { HeartIcon, PlayIcon } from "./icons";
import type { AggregatedVideo } from "../types";
import "./VideoCard.css";

export interface VideoCardProps {
  item: AggregatedVideo;
  width?: number;
  showOverlay?: boolean;
  /**
   * 是否参与「卡片 → 详情弹窗」的共享元素动画。
   * 同一部片同时出现在推荐横条与网格时 layoutId 会重复，framer-motion
   * 会把其中一张卡留在 opacity:0，所以横条这类重复场景要关掉。
   */
  sharedLayout?: boolean;
  /** 由列表父组件传入，避免每张卡各自订阅 matchMedia。 */
  isMobile?: boolean;
  /** 首屏第一排图片优先下载。 */
  priority?: boolean;
}

function VideoCard({
  item,
  width,
  showOverlay = true,
  sharedLayout = true,
  isMobile = false,
  priority = false,
}: VideoCardProps) {
  const navigate = useNavigate();
  const location = useLocation();
  const { isFavorite, toggleFavorite } = useFavorites();
  const favorited = isFavorite(item.title, item.year);

  // 打开详情弹窗：停在当前 pathname，仅加 detail=1 标记触发 DetailModalHost，
  // 完整 item（含 sources）走 navigation state，避免塞进 URL。
  // 这是一次 push，浏览器/移动端后退键天然 = 关闭弹窗。
  const openDetail = () => {
    const params = new URLSearchParams(location.search);
    params.set("detail", "1");
    navigate(
      { search: `?${params.toString()}` },
      { state: { detailItem: item } }
    );
  };

  const handleFavorite = useCallback(
    (e: React.MouseEvent) => {
      e.stopPropagation();
      toggleFavorite({
        title: item.title,
        year: item.year,
        poster_url: item.poster_url || undefined,
        sources: item.sources,
      })
        .then((favoritedNow) => {
          toastSuccess(favoritedNow ? "已收藏" : "已取消收藏");
        })
        .catch(() => {
          toastError("收藏操作失败");
        });
    },
    [item.title, item.year, item.poster_url, item.sources, toggleFavorite]
  );

  const sourceCount = item.sources.length;
  const shownYear = displayYear(item.year);

  return (
    <article
      className="video-card"
      role="button"
      tabIndex={0}
      aria-label={`${item.title}${item.year ? ` (${item.year})` : ""}`}
      style={width ? { width } : undefined}
      onClick={openDetail}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          openDetail();
        }
      }}
    >
      <div className="vc-poster">
        <motion.div
          layoutId={
            sharedLayout ? posterLayoutId(item.title, item.year) : undefined
          }
          className="vc-poster-media"
        >
          <PosterImage
            title={item.title}
            year={item.year}
            posterUrl={item.poster_url}
            posterUrls={item.poster_urls}
            alt={item.title}
            loading={priority ? "eager" : "lazy"}
            priority={priority}
            placeholder={<PosterEmpty />}
          />
        </motion.div>

        <div className="vc-scrim" aria-hidden="true" />

        {showOverlay && !isMobile && (
          <div className="vc-actions">
            <button
              type="button"
              className="vc-play"
              onClick={(e) => {
                e.stopPropagation();
                openDetail();
              }}
              aria-label={`选择 ${item.title} 的来源`}
            >
              <PlayIcon size={13} />
              选择来源
            </button>
            <button
              type="button"
              className={`vc-fav${favorited ? " is-on" : ""}`}
              onClick={handleFavorite}
              aria-label={`${favorited ? "取消收藏" : "收藏"} ${item.title}`}
              aria-pressed={favorited}
            >
              <HeartIcon
                size={15}
                style={{ fill: favorited ? "currentColor" : "none" }}
              />
            </button>
          </div>
        )}
      </div>

      <div className="vc-caption">
        <h3 className="vc-title" title={item.title}>
          {item.title}
        </h3>
        <p className="vc-meta tnum">
          {shownYear != null && <span>{shownYear}</span>}
          {shownYear != null && sourceCount > 0 && (
            <i aria-hidden="true">·</i>
          )}
          {sourceCount > 0 && <span>{sourceCount} 个来源</span>}
        </p>
      </div>
    </article>
  );
}

export default React.memo(VideoCard);
