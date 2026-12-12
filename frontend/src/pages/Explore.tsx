import { useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { searchVideos } from "../api/videos";
import { getRelatedVideos } from "../api/discovery";
import ConstellationGraph from "../components/explore/ConstellationGraph";
import { ChevronDownIcon } from "../components/icons";
import { formatNumber } from "../components/ops/ops";
import PosterImage from "../components/PosterImage";
import type { AggregatedVideo, DiscoveryRelated } from "../types";
import "./Explore.css";

const EXAMPLES = ["沙丘", "流浪地球", "请回答1988"];

export default function Explore() {
  const [searchParams, setSearchParams] = useSearchParams();
  const seedId = Number(searchParams.get("video")) || null;
  const [cardCollapsed, setCardCollapsed] = useState(false);

  const [query, setQuery] = useState("");
  const [results, setResults] = useState<AggregatedVideo[]>([]);
  const [searching, setSearching] = useState(false);
  const [related, setRelated] = useState<DiscoveryRelated | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [history, setHistory] = useState<number[]>([]);
  const searchRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    const wd = query.trim();
    if (!wd) {
      setResults([]);
      setSearching(false);
      return;
    }
    const controller = new AbortController();
    setSearching(true);
    const timer = window.setTimeout(() => {
      searchVideos({ wd, pg: 1 }, controller.signal)
        .then((response) => setResults(response.items.slice(0, 8)))
        .catch(() => {
          if (!controller.signal.aborted) setResults([]);
        })
        .finally(() => {
          if (!controller.signal.aborted) setSearching(false);
        });
    }, 220);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [query]);

  useEffect(() => {
    if (!seedId) {
      setRelated(null);
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    getRelatedVideos(seedId, 20, controller.signal)
      .then((data) => setRelated(data))
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : "加载失败");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [seedId]);

  const openSeed = (id: number) => {
    if (seedId && seedId !== id) {
      setHistory((current) => [...current, seedId]);
    }
    setSearchParams({ video: String(id) });
    setQuery("");
    setResults([]);
  };

  const goBack = () => {
    setHistory((current) => {
      const next = [...current];
      const previous = next.pop();
      if (previous) {
        setSearchParams({ video: String(previous) });
      }
      return next;
    });
  };

  const seed = related?.seed ?? null;
  const nodes = useMemo(() => related?.nodes ?? [], [related]);

  return (
    <div className="explore-page">
      <div className="explore-topbar">
        <div className="explore-search">
          <button
            type="button"
            className="explore-back"
            aria-label="返回上一个作品"
            disabled={history.length === 0}
            onClick={goBack}
          >
            ←
          </button>
          <input
            ref={searchRef}
            type="search"
            className="explore-input"
            placeholder="搜索一部影片，看看它和谁相连…"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            aria-label="搜索影片"
          />
          {searching && <span className="explore-searching">搜索中…</span>}
          {query.trim() && (
            <div className="explore-results" role="listbox" aria-label="搜索结果">
              {results.length === 0 && !searching ? (
                <div className="explore-no-result">没有找到「{query.trim()}」</div>
              ) : (
                results.map((item) => (
                  <button
                    key={`${item.title}-${item.year ?? ""}`}
                    type="button"
                    role="option"
                    aria-selected={false}
                    className="explore-result"
                    onClick={() => {
                      if (item.id != null) openSeed(item.id);
                    }}
                  >
                    <span className="explore-result-poster">
                      <PosterImage
                        title={item.title}
                        year={item.year}
                        posterUrl={item.poster_url}
                        posterUrls={item.poster_urls}
                        alt={item.title}
                        loading="lazy"
                      />
                    </span>
                    <span className="explore-result-text">
                      <strong>{item.title}</strong>
                      <span>
                        {item.year ?? "年份未知"} · {item.sources.length} 个来源
                      </span>
                    </span>
                  </button>
                ))
              )}
            </div>
          )}
        </div>
      </div>

      {!seedId && (
        <div className="explore-empty">
          <p className="explore-empty-kicker">TMDB · KNOWLEDGE GRAPH</p>
          <h1>从一部片出发，看看它和谁相连</h1>
          <p>
            相关性来自共享的关键词、类型和同系列合集。点任意节点继续展开，
            拖动节点可以整理布局。
          </p>
          <div className="explore-examples">
            {EXAMPLES.map((example) => (
              <button
                key={example}
                type="button"
                className="explore-example"
                onClick={() => {
                  setQuery(example);
                  searchRef.current?.focus();
                }}
              >
                {example}
              </button>
            ))}
          </div>
        </div>
      )}

      {seedId && (
        <div className="explore-stage">
          {related && (
            <ConstellationGraph
              seed={related.seed}
              nodes={nodes}
              onSelect={openSeed}
              busy={loading}
            />
          )}

          {!related && loading && (
            <div className="explore-loading">正在计算相关性…</div>
          )}

          {error && (
            <div className="explore-error" role="alert">
              <strong>关联数据加载失败</strong>
              <span>{error}</span>
              <button
                type="button"
                onClick={() => setSearchParams({ video: String(seedId) })}
              >
                重试
              </button>
            </div>
          )}

          {seed && (
            <aside className={`explore-card${cardCollapsed ? " is-collapsed" : ""}`}>
              <button
                type="button"
                className="explore-card-toggle"
                aria-label={cardCollapsed ? "展开详情卡" : "折叠详情卡"}
                aria-expanded={!cardCollapsed}
                onClick={() => setCardCollapsed((value) => !value)}
              >
                <ChevronDownIcon />
              </button>
              <p className="explore-card-kicker">当前中心</p>
              <div className="explore-card-head">
                <div className="explore-card-poster">
                  <PosterImage
                    title={seed.title}
                    year={seed.year}
                    posterUrl={seed.poster_url}
                    alt={seed.title}
                    loading="lazy"
                    style={{ width: "100%" }}
                    placeholder={<div className="explore-card-poster-empty" />}
                  />
                </div>
                <div className="explore-card-heading">
                  <h2>
                    {seed.title}
                    {seed.year ? <span>{seed.year}</span> : null}
                  </h2>
                  <p className="explore-card-meta">
                    {formatNumber(seed.source_count)} 个来源
                    {seed.media_type === "movie"
                      ? " · 电影"
                      : seed.media_type === "tv"
                        ? " · 剧集"
                        : ""}
                    {seed.collection ? ` · 合集《${seed.collection}》` : ""}
                  </p>
                </div>
              </div>
              {(seed.director || seed.actors) && (
                <p className="explore-card-credits">
                  {seed.director ? <span>导演 {seed.director}</span> : null}
                  {seed.actors ? <span>演员 {seed.actors}</span> : null}
                </p>
              )}
              {seed.genres.length > 0 && (
                <p className="explore-card-tags">
                  {seed.genres.map((genre) => (
                    <span key={genre}>{genre}</span>
                  ))}
                </p>
              )}
              {seed.intro && (
                <p className="explore-card-intro">{seed.intro}</p>
              )}
              {!seed.matched ? (
                <p className="explore-card-note">
                  这部片还没有 TMDB 元数据，等后台补全完成后再看看。
                </p>
              ) : nodes.length === 0 ? (
                <p className="explore-card-note">
                  暂时没有找到足够相关的作品（关键词和类型都太少见）。
                </p>
              ) : (
                <p className="explore-card-note">
                  已连出 {formatNumber(nodes.length)} 部相关作品，点击节点继续探索。
                </p>
              )}
            </aside>
          )}

          {seed && nodes.length > 0 && (
            <p className="explore-legend">
              拖动节点整理布局 · 点击节点换中心 · 连线 = 共享关键词 / 类型 / 合集
            </p>
          )}
        </div>
      )}
    </div>
  );
}
