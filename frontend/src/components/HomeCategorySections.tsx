import { useId, useMemo, type ReactNode } from "react";
import type { AggregatedVideo, HomeSection } from "../types";
import "./HomeCategorySections.css";

export interface HomeCategorySectionsProps {
  sections: HomeSection[];
  isLoading: boolean;
  isError: boolean;
  onRetry: () => void;
  onViewAll: (category: string) => void;
  renderItem: (
    item: AggregatedVideo,
    options?: { priority?: boolean }
  ) => ReactNode;
  /** 首屏第一排优先加载；默认 4 张。 */
  priorityCount?: number;
}

function itemKey(item: AggregatedVideo, index: number): string {
  if (item.id != null) return `id-${item.id}`;
  const source = item.sources[0];
  if (source) return `source-${source.site_id}-${source.original_id}`;
  return `video-${item.title}-${item.year ?? "unknown"}-${index}`;
}

function HomeCategorySections({
  sections,
  isLoading,
  isError,
  onRetry,
  onViewAll,
  renderItem,
  priorityCount = 4,
}: HomeCategorySectionsProps) {
  const rootId = `${useId().replace(/:/g, "")}-home-sections`;
  const visibleSections = useMemo(
    () => sections.filter((section) => section.items.length > 0),
    [sections]
  );

  if (isLoading && visibleSections.length === 0) {
    return (
      <div
        className="home-category-sections"
        aria-busy="true"
        aria-label="正在加载分类视频"
      >
        <div className="home-category-sections__items home-category-sections__skeletons">
          {Array.from({ length: 8 }, (_, index) => (
            <div className="home-category-sections__item" key={index}>
              <div className="skeleton home-category-sections__skeleton-poster" />
              <div className="skeleton home-category-sections__skeleton-title" />
              <div className="skeleton home-category-sections__skeleton-meta" />
            </div>
          ))}
        </div>
      </div>
    );
  }

  if (isError && visibleSections.length === 0) {
    return (
      <div className="home-category-sections">
        <div className="home-category-sections__status" role="alert">
          <p>分类视频加载失败，请稍后重试。</p>
          <button type="button" className="btn" onClick={onRetry}>
            重试
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="home-category-sections" id={rootId}>
      <div className="home-category-sections__content">
        {visibleSections.length === 0 && (
          <div className="home-category-sections__status">
            <p>还没有已挂载的分类内容。到「设置 → 分类设置」把站点远程分类挂到小类后再来看。</p>
          </div>
        )}
        {visibleSections.map((section, index) => {
          const sectionId = `${rootId}-section-${index}`;
          const headingId = `${sectionId}-heading`;
          return (
            <section
              className="home-category-sections__section"
              id={sectionId}
              aria-labelledby={headingId}
              key={section.category}
            >
              <div className="home-category-sections__header">
                <div className="home-category-sections__heading-group">
                  <h2 className="home-category-sections__heading" id={headingId}>
                    {section.category}
                  </h2>
                  <span className="home-category-sections__count">
                    最新 {section.items.length} 部
                  </span>
                </div>
                <button
                  type="button"
                  className="home-category-sections__view-all"
                  aria-label={`查看全部${section.category}`}
                  onClick={() => onViewAll(section.category)}
                >
                  查看全部
                  <svg
                    width="16"
                    height="16"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.8"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                  >
                    <path d="m9 18 6-6-6-6" />
                  </svg>
                </button>
              </div>
              <div
                className="home-category-sections__items"
                role="list"
                aria-label={`${section.category}最新视频`}
                tabIndex={0}
              >
                {section.items.map((item, itemIndex) => (
                  <div
                    className="home-category-sections__item"
                    role="listitem"
                    key={itemKey(item, itemIndex)}
                  >
                    {renderItem(item, {
                      priority: index === 0 && itemIndex < priorityCount,
                    })}
                  </div>
                ))}
              </div>
            </section>
          );
        })}
      </div>
    </div>
  );
}

export default HomeCategorySections;
