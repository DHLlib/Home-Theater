"""按 TMDB 元数据计算相关作品（探索页的星座图数据源）。

相关性 = 关键词 / 类型 / 同合集 / 资源站本地标签的**加权余弦**：
关键词和本地标签权重取全库 IDF，`based on novel or book` 这类泛标签直接不进向量，
避免无关作品被连在一起。分数落在 0–1，同合集再加 0.35 的固定加成。
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections import Counter

from sqlalchemy import ARRAY, Text, cast, func, or_, select, text
from sqlalchemy.orm import noload

from app.constants import (
    RELATION_STATS_REFRESH_SECONDS,
    TMDB_SKIP_TYPE_KEYWORDS,
)
from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    VideoCache,
    VideoMetaExternal,
)
from app.services.catalog.aggregator import normalize_title
from app.services.enrichment.service import work_key

PROVIDER = "tmdb"
logger = logging.getLogger(__name__)
CANDIDATE_LIMIT = 400
GENRE_FACTOR = 2.0 / 3.0
COLLECTION_BONUS = 0.35
MIN_SIMILARITY = 0.08
IDF_FLOOR = 0.05
LOCAL_TAG_FACTOR = 0.8
LOCAL_TAG_LIMIT = 8
LOCAL_TAG_MIN_DF = 8
LOCAL_TAG_DF_RATIO = 0.05
ACTOR_FACTOR = 0.45
DIRECTOR_FACTOR = 0.7
PEOPLE_IDF_CAP = 4.0
DIRECTOR_BONUS = 0.15
STATS_TTL_SECONDS = 6 * 3600

PEOPLE_PLACEHOLDERS = {
    "暂无",
    "内详",
    "未知",
    "不详",
    "无",
    "主演",
    "演员",
    "导演",
    "等",
    "其他",
    "其它",
    "群星",
    "多人",
}

# 解说、预告、花絮这类不是独立作品，作为「相关」没有意义
NON_WORK_MARKERS = ("解说", "预告片", "花絮", "幕后", "特辑", "片段")

# 这些关键词描述的是「改编来源 / 系列位置 / 家庭关系」，不是题材，
# 不能用来判断两部片是否相关。
NOISE_KEYWORDS = {
    "based on novel or book",
    "based on manga",
    "based on comic",
    "based on video game",
    "based on true story",
    "based on tv series",
    "based on play",
    "based on book",
    "sequel",
    "prequel",
    "remake",
    "aftercreditsstinger",
    "duringcreditsstinger",
    "woman director",
    "independent film",
    "father son relationship",
    "mother daughter relationship",
    "brother sister relationship",
    "husband wife relationship",
    "family relationships",
    "sibling relationship",
    "grandfather grandson relationship",
    "parent child relationship",
}

# 剧集类型在 zh-CN 下常返回英文，统一归一到中文后再比较
GENRE_ALIASES = {
    "Sci-Fi & Fantasy": "科幻",
    "Science Fiction": "科幻",
    "Action & Adventure": "动作",
    "Mystery": "悬疑",
    "Drama": "剧情",
    "Comedy": "喜剧",
    "Crime": "犯罪",
    "Thriller": "惊悚",
    "Horror": "恐怖",
    "Romance": "爱情",
    "Documentary": "纪录片",
    "Animation": "动画",
    "Family": "家庭",
    "War": "战争",
    "Western": "西部",
    "History": "历史",
    "Music": "音乐",
    "TV Movie": "电视电影",
    "Fantasy": "奇幻",
    "Adventure": "冒险",
    "Action": "动作",
    "Kids": "儿童",
    "Reality": "真人秀",
    "Talk": "脱口秀",
    "News": "新闻",
    "Soap": "肥皂剧",
}

_keyword_stats_cache: dict[str, tuple[float, dict[str, int], int]] = {}
_genre_stats_cache: dict[str, tuple[float, dict[str, int], int]] = {}
_local_tag_stats_cache: dict[str, tuple[float, dict[str, int], int]] = {}
_people_stats_cache: dict[str, tuple[float, dict[str, int], dict[str, int], int, int]] = {}
_keyword_stats_lock = asyncio.Lock()
_genre_stats_lock = asyncio.Lock()
_local_tag_stats_lock = asyncio.Lock()
_people_stats_lock = asyncio.Lock()


def normalize_genre(name: str) -> str:
    return GENRE_ALIASES.get(name, name)


def _idf(df: int, total: int) -> float:
    return max(IDF_FLOOR, math.log((total + 1) / (df + 1)))


def _feature_vector(
    meta: VideoMetaExternal,
    *,
    keyword_df: dict[str, int],
    keyword_total: int,
    genre_df: dict[str, int],
    genre_total: int,
    noise_ceiling: int,
    local_tag_weights: dict[str, float] | None = None,
    people_weights: dict[str, float] | None = None,
) -> dict[str, float]:
    """把作品表示成稀疏加权向量：关键词用 IDF，类型乘以固定比例，本地标签固定权重。

    泛标签直接不进向量（既不参与点积，也不放大模长），避免「关键词多就赢」。
    """
    vector: dict[str, float] = {}
    for word in meta.keywords or []:
        if word in NOISE_KEYWORDS:
            continue
        df = keyword_df.get(word, 0)
        if df > noise_ceiling:
            continue
        vector[f"k:{word}"] = _idf(df, keyword_total)
    for name in {normalize_genre(item) for item in (meta.genres or [])}:
        vector[f"g:{name}"] = _idf(genre_df.get(name, 0), genre_total) * GENRE_FACTOR
    for tag, weight in (local_tag_weights or {}).items():
        vector[f"t:{tag}"] = weight
    for key, weight in (people_weights or {}).items():
        vector[key] = weight
    return vector


def _cosine(seed: dict[str, float], candidate: dict[str, float]) -> float:
    if not seed or not candidate:
        return 0.0
    dot = sum(weight * candidate[key] for key, weight in seed.items() if key in candidate)
    if dot <= 0:
        return 0.0
    seed_norm = math.sqrt(sum(weight * weight for weight in seed.values()))
    candidate_norm = math.sqrt(sum(weight * weight for weight in candidate.values()))
    if seed_norm <= 0 or candidate_norm <= 0:
        return 0.0
    return dot / (seed_norm * candidate_norm)


async def _keyword_stats(
    db, *, force: bool = False
) -> tuple[dict[str, int], int]:
    cached = _keyword_stats_cache.get(PROVIDER)
    if cached and not force and time.monotonic() - cached[0] < STATS_TTL_SECONDS:
        return cached[1], cached[2]
    async with _keyword_stats_lock:
        cached = _keyword_stats_cache.get(PROVIDER)
        if cached and not force and time.monotonic() - cached[0] < STATS_TTL_SECONDS:
            return cached[1], cached[2]
        rows = (
            await db.execute(
                text(
                    "SELECT kw, count(*) FROM video_meta_external, "
                    "unnest(keywords) AS kw WHERE provider = :provider GROUP BY kw"
                ),
                {"provider": PROVIDER},
            )
        ).all()
        total = (
            await db.scalar(
                select(func.count())
                .select_from(VideoMetaExternal)
                .where(
                    VideoMetaExternal.provider == PROVIDER,
                    func.cardinality(VideoMetaExternal.keywords) > 0,
                )
            )
            or 1
        )
        stats = {row[0]: row[1] for row in rows}
        _keyword_stats_cache[PROVIDER] = (time.monotonic(), stats, total)
        return stats, total


async def _genre_stats(
    db, *, force: bool = False
) -> tuple[dict[str, int], int]:
    cached = _genre_stats_cache.get(PROVIDER)
    if cached and not force and time.monotonic() - cached[0] < STATS_TTL_SECONDS:
        return cached[1], cached[2]
    async with _genre_stats_lock:
        cached = _genre_stats_cache.get(PROVIDER)
        if cached and not force and time.monotonic() - cached[0] < STATS_TTL_SECONDS:
            return cached[1], cached[2]
        rows = (
            await db.execute(
                text(
                    "SELECT g, count(*) FROM video_meta_external, "
                    "unnest(genres) AS g WHERE provider = :provider GROUP BY g"
                ),
                {"provider": PROVIDER},
            )
        ).all()
        total = (
            await db.scalar(
                select(func.count())
                .select_from(VideoMetaExternal)
                .where(
                    VideoMetaExternal.provider == PROVIDER,
                    func.cardinality(VideoMetaExternal.genres) > 0,
                )
            )
            or 1
        )
        stats = {row[0]: row[1] for row in rows}
        _genre_stats_cache[PROVIDER] = (time.monotonic(), stats, total)
        return stats, total


async def _local_tag_stats(
    db, *, force: bool = False
) -> tuple[dict[str, int], int]:
    cached = _local_tag_stats_cache.get(PROVIDER)
    if cached and not force and time.monotonic() - cached[0] < STATS_TTL_SECONDS:
        return cached[1], cached[2]
    async with _local_tag_stats_lock:
        cached = _local_tag_stats_cache.get(PROVIDER)
        if cached and not force and time.monotonic() - cached[0] < STATS_TTL_SECONDS:
            return cached[1], cached[2]
        rows = (
            await db.execute(
                text(
                    "SELECT tag, count(*) FROM video_cache, unnest(tags) AS tag "
                    "WHERE tags IS NOT NULL GROUP BY tag"
                )
            )
        ).all()
        total = (
            await db.scalar(
                select(func.count())
                .select_from(VideoCache)
                .where(VideoCache.tags.isnot(None))
            )
            or 1
        )
        stats = {row[0]: row[1] for row in rows}
        _local_tag_stats_cache[PROVIDER] = (time.monotonic(), stats, total)
        return stats, total


async def _local_tags_by_video(db, video_ids: list[int]) -> dict[int, list[str]]:
    """按作品汇总资源站标签：跨来源计票，过滤片名碎片和长尾噪声。"""
    if not video_ids:
        return {}
    tag_df, _tag_total = await _local_tag_stats(db)
    rows = (
        await db.execute(
            text(
                "SELECT s.aggregated_video_id, s.type_name, c.tags, v.title "
                "FROM aggregated_sources s "
                "JOIN video_cache c "
                "  ON c.site_id = s.site_id AND c.original_id = s.original_id "
                "JOIN aggregated_videos v ON v.id = s.aggregated_video_id "
                "WHERE s.aggregated_video_id = ANY(:ids) AND c.tags IS NOT NULL"
            ),
            {"ids": video_ids},
        )
    ).all()
    counts: dict[int, Counter[str]] = {}
    for video_id, type_name, tags, title in rows:
        if type_name and any(keyword in type_name for keyword in TMDB_SKIP_TYPE_KEYWORDS):
            continue
        for tag in tags or []:
            if tag_df.get(tag, 0) < LOCAL_TAG_MIN_DF:
                continue
            if title and tag in title:
                continue
            counts.setdefault(video_id, Counter())[tag] += 1
    return {
        video_id: [tag for tag, _ in counter.most_common(LOCAL_TAG_LIMIT)]
        for video_id, counter in counts.items()
    }


def _clean_people(raw: str | None, limit: int) -> list[str]:
    """资源站的演员/导演串清洗：只保留有中文的名字，过滤占位符和职位词。"""
    if not raw:
        return []
    names: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,，、/|;；]", raw):
        name = re.sub(r"\s+", "", part)
        if not name or name in PEOPLE_PLACEHOLDERS:
            continue
        if len(name) < 2 or len(name) > 20:
            continue
        if not re.search(r"[\u4e00-\u9fff]", name):
            continue
        if any(marker in name for marker in ("饰", "配音", "主演", "演员")):
            continue
        if name in seen:
            continue
        seen.add(name)
        names.append(name)
        if len(names) >= limit:
            break
    return names


async def _people_stats(
    db,
    *,
    force: bool = False,
) -> tuple[dict[str, int], dict[str, int], int, int]:
    cached = _people_stats_cache.get(PROVIDER)
    if cached and not force and time.monotonic() - cached[0] < STATS_TTL_SECONDS:
        return cached[1], cached[2], cached[3], cached[4]
    async with _people_stats_lock:
        cached = _people_stats_cache.get(PROVIDER)
        if cached and not force and time.monotonic() - cached[0] < STATS_TTL_SECONDS:
            return cached[1], cached[2], cached[3], cached[4]
        rows = (
            await db.execute(
                text(
                    "SELECT kind, btrim(name) AS name, count(*) FROM ("
                    "  SELECT 'a' AS kind, "
                    "    regexp_split_to_table(actors, '[,，、/|;；]') AS name "
                    "  FROM video_cache WHERE actors IS NOT NULL AND actors <> '' "
                    "  UNION ALL "
                    "  SELECT 'd', regexp_split_to_table(director, '[,，、/|;；]') "
                    "  FROM video_cache WHERE director IS NOT NULL AND director <> ''"
                    ") t WHERE btrim(name) <> '' GROUP BY kind, name"
                )
            )
        ).all()
        actor_df: dict[str, int] = {}
        director_df: dict[str, int] = {}
        for kind, name, count in rows:
            target = actor_df if kind == "a" else director_df
            target[name] = count
        actor_total = (
            await db.scalar(
                select(func.count())
                .select_from(VideoCache)
                .where(VideoCache.actors.isnot(None), VideoCache.actors != "")
            )
            or 1
        )
        director_total = (
            await db.scalar(
                select(func.count())
                .select_from(VideoCache)
                .where(VideoCache.director.isnot(None), VideoCache.director != "")
            )
            or 1
        )
        _people_stats_cache[PROVIDER] = (
            time.monotonic(),
            actor_df,
            director_df,
            actor_total,
            director_total,
        )
        return actor_df, director_df, actor_total, director_total


def _people_weights(
    people: dict[str, list[str]],
    actor_df: dict[str, int],
    director_df: dict[str, int],
    actor_total: int,
    director_total: int,
) -> dict[str, float]:
    weights: dict[str, float] = {}
    for name in people.get("directors", []):
        idf = min(
            PEOPLE_IDF_CAP,
            _idf(director_df.get(name, 0), director_total),
        )
        weights[f"d:{name}"] = idf * DIRECTOR_FACTOR
    for name in people.get("actors", []):
        idf = min(PEOPLE_IDF_CAP, _idf(actor_df.get(name, 0), actor_total))
        weights[f"a:{name}"] = idf * ACTOR_FACTOR
    return weights


async def _local_people_by_video(
    db, video_ids: list[int]
) -> dict[int, dict[str, list[str]]]:
    """按作品汇总来源里的导演/演员（跨来源计票，过滤占位符）。"""
    if not video_ids:
        return {}
    rows = (
        await db.execute(
            text(
                "SELECT s.aggregated_video_id, s.type_name, c.actors, c.director "
                "FROM aggregated_sources s "
                "JOIN video_cache c "
                "  ON c.site_id = s.site_id AND c.original_id = s.original_id "
                "WHERE s.aggregated_video_id = ANY(:ids)"
            ),
            {"ids": video_ids},
        )
    ).all()
    actor_counts: dict[int, Counter[str]] = {}
    director_counts: dict[int, Counter[str]] = {}
    for video_id, type_name, actors, director in rows:
        if type_name and any(keyword in type_name for keyword in TMDB_SKIP_TYPE_KEYWORDS):
            continue
        for name in _clean_people(actors, 20):
            actor_counts.setdefault(video_id, Counter())[name] += 1
        for name in _clean_people(director, 5):
            director_counts.setdefault(video_id, Counter())[name] += 1
    result: dict[int, dict[str, list[str]]] = {}
    for video_id in video_ids:
        result[video_id] = {
            "actors": [
                name for name, _ in actor_counts.get(video_id, Counter()).most_common(12)
            ],
            "directors": [
                name
                for name, _ in director_counts.get(video_id, Counter()).most_common(3)
            ],
        }
    return result


async def _local_facts_by_video(db, video_ids: list[int]) -> dict[int, dict[str, str]]:
    """聚合来源里的导演/演员/地区，供探索页卡片复用详情信息。"""
    if not video_ids:
        return {}
    rows = (
        await db.execute(
            text(
                "SELECT s.aggregated_video_id, s.type_name, "
                "       c.director, c.actors, c.area "
                "FROM aggregated_sources s "
                "JOIN video_cache c "
                "  ON c.site_id = s.site_id AND c.original_id = s.original_id "
                "WHERE s.aggregated_video_id = ANY(:ids)"
            ),
            {"ids": video_ids},
        )
    ).all()
    directors: dict[int, Counter[str]] = {}
    actors: dict[int, Counter[str]] = {}
    areas: dict[int, Counter[str]] = {}
    for video_id, type_name, director, actor_text, area in rows:
        if type_name and any(keyword in type_name for keyword in TMDB_SKIP_TYPE_KEYWORDS):
            continue
        if director:
            directors.setdefault(video_id, Counter())[director.strip()] += 1
        if actor_text:
            actors.setdefault(video_id, Counter())[actor_text.strip()] += 1
        if area:
            areas.setdefault(video_id, Counter())[area.strip()] += 1
    facts: dict[int, dict[str, str]] = {}
    for video_id in video_ids:
        facts[video_id] = {
            "director": directors[video_id].most_common(1)[0][0]
            if video_id in directors
            else "",
            "actors": actors[video_id].most_common(1)[0][0]
            if video_id in actors
            else "",
            "area": areas[video_id].most_common(1)[0][0]
            if video_id in areas
            else "",
        }
    return facts


async def _sources_for_video(db, video_id: int) -> list[dict]:
    rows = (
        await db.execute(
            select(AggregatedSource).where(
                AggregatedSource.aggregated_video_id == video_id
            )
        )
    ).scalars().all()
    return [
        {
            "site_id": row.site_id,
            "original_id": row.original_id,
            "site_name": row.site_name,
        }
        for row in rows
    ]


def _seed_payload(
    video: AggregatedVideoV3,
    meta: VideoMetaExternal | None,
    local_tags: list[str] | None = None,
    facts: dict[str, str] | None = None,
    sources: list[dict] | None = None,
) -> dict:
    facts = facts or {}
    return {
        "id": video.id,
        "title": video.title,
        "year": video.year,
        "poster_url": video.poster_url,
        "source_count": video.source_count,
        "matched": meta is not None,
        "media_type": meta.media_type if meta else None,
        "genres": [normalize_genre(name) for name in (meta.genres or [])]
        if meta
        else [],
        "keywords": [
            word
            for word in (meta.keywords or [])
            if word not in NOISE_KEYWORDS
        ][:12]
        if meta
        else [],
        "local_tags": local_tags or [],
        "director": facts.get("director") or None,
        "actors": facts.get("actors") or None,
        "area": facts.get("area") or None,
        "sources": sources or [],
        "intro": (meta.intro or None) if meta else None,
        "collection": meta.collection_name if meta else None,
    }


async def meta_for_video(db, video_id: int) -> dict:
    """单部作品的 TMDB 标签 + 资源站本地标签（详情卡片展示用）。"""
    video = await db.get(
        AggregatedVideoV3, video_id, options=[noload(AggregatedVideoV3.sources_rel)]
    )
    if video is None:
        raise LookupError(video_id)
    return await _meta_payload(db, video)


async def _resolve_video_by_work(db, title: str, year: int | None):
    """按稳定键（归一化标题 + 年份）找聚合行。

    `aggregated_videos.id` 会随增量刷新和全量重建变化（受影响分组是删旧插新），
    前端缓存的卡片 id 很容易过期。详情页这类跨请求场景要用标题+年份定位。
    """
    norm = normalize_title(title)
    if not norm:
        return None
    base = (
        select(AggregatedVideoV3)
        .where(AggregatedVideoV3.norm_title == norm)
        .options(noload(AggregatedVideoV3.sources_rel))
        .order_by(AggregatedVideoV3.source_count.desc())
        .limit(1)
    )
    if year is not None:
        row = (
            await db.execute(base.where(AggregatedVideoV3.year == year))
        ).scalar_one_or_none()
        if row is not None:
            return row
    # 资源站年份经常对不上，退一步只按标题取来源最多的那一行
    return (await db.execute(base)).scalar_one_or_none()


async def meta_for_work(db, title: str, year: int | None) -> dict:
    """按标题 + 年份取作品元信息，供详情卡片使用（不依赖聚合行 id）。"""
    video = await _resolve_video_by_work(db, title, year)
    if video is None:
        raise LookupError(title)
    return await _meta_payload(db, video)


async def _meta_payload(db, video: AggregatedVideoV3) -> dict:
    video_id = video.id
    key = work_key(video.norm_title, video.year)
    meta = await db.scalar(
        select(VideoMetaExternal).where(
            VideoMetaExternal.provider == PROVIDER,
            VideoMetaExternal.work_key == key,
        )
    )
    tags = await _local_tags_by_video(db, [video_id])
    facts = await _local_facts_by_video(db, [video_id])
    sources = await _sources_for_video(db, video_id)
    return _seed_payload(
        video,
        meta,
        tags.get(video_id, []),
        facts.get(video_id),
        sources,
    )


def _score(
    meta: VideoMetaExternal,
    keywords: set[str],
    genres: set[str],
    collection_id: int | None,
    *,
    similarity: float,
    shared_tags: list[str],
    specific_tag_count: int,
    shared_director_count: int,
    shared_cast_count: int,
    people_labels: list[str],
    keyword_df: dict[str, int],
    keyword_total: int,
    genre_df: dict[str, int],
    genre_total: int,
) -> tuple[float, list[str], list[str], list[str], list[str], bool] | None:
    """返回 (相似度, 展示关键词, 展示类型, 展示标签, 展示人物, 同合集)。"""
    candidate_keywords = set(meta.keywords or [])
    shared_keywords = sorted(keywords.intersection(candidate_keywords))
    candidate_genres = {normalize_genre(name) for name in (meta.genres or [])}
    shared_genres = sorted(genres.intersection(candidate_genres))

    # 出现频率超过全库 8% 的关键词视为噪声（based on novel 之类），只参与展示
    noise_ceiling = max(200, int(keyword_total * 0.08))
    signal_keywords = [
        word
        for word in shared_keywords
        if word not in NOISE_KEYWORDS and keyword_df.get(word, 0) <= noise_ceiling
    ]
    same_collection = collection_id is not None and meta.collection_id == collection_id

    # 高信号关键词：出现频率不超过全库 3%
    specific_ceiling = max(50, int(keyword_total * 0.03))
    specific_keywords = [
        word
        for word in shared_keywords
        if word not in NOISE_KEYWORDS and keyword_df.get(word, 0) <= specific_ceiling
    ]

    qualified = (
        same_collection
        or shared_director_count > 0
        or shared_cast_count >= 2
        or (
            shared_cast_count >= 1
            and (bool(shared_genres) or bool(shared_tags))
        )
        or len(specific_keywords) >= 2
        or (
            bool(specific_keywords)
            and (bool(shared_genres) or bool(shared_tags))
        )
        or specific_tag_count >= 2
        or (specific_tag_count >= 1 and bool(shared_genres))
    )
    if not qualified or similarity < MIN_SIMILARITY:
        return None

    score = min(
        1.0,
        similarity
        + (COLLECTION_BONUS if same_collection else 0.0)
        + (DIRECTOR_BONUS if shared_director_count > 0 else 0.0),
    )
    display_keywords = sorted(
        signal_keywords, key=lambda word: keyword_df.get(word, 0)
    )[:4]
    return (
        score,
        display_keywords,
        shared_genres[:3],
        shared_tags[:4],
        people_labels[:4],
        same_collection,
    )


async def _recall_by_tags(
    db,
    seed_id: int,
    tags: list[str],
    media_type: str | None,
    limit: int,
) -> list[VideoMetaExternal]:
    """用本地标签召回候选：只在种子有「足够稀有」的标签时才走这条。"""
    if not tags:
        return []
    rows = (
        await db.execute(
            text(
                "SELECT DISTINCT v.norm_title, v.year "
                "FROM aggregated_videos v "
                "JOIN aggregated_sources s ON s.aggregated_video_id = v.id "
                "JOIN video_cache c "
                "  ON c.site_id = s.site_id AND c.original_id = s.original_id "
                "WHERE c.tags && CAST(:tags AS text[]) AND v.id <> :seed_id "
                "LIMIT :limit"
            ),
            {"tags": tags, "seed_id": seed_id, "limit": limit},
        )
    ).all()
    keys = [work_key(norm, year) for norm, year in rows]
    if not keys:
        return []
    conditions = [
        VideoMetaExternal.provider == PROVIDER,
        VideoMetaExternal.work_key.in_(keys),
    ]
    if media_type in ("movie", "tv"):
        conditions.append(VideoMetaExternal.media_type == media_type)
    return (
        await db.execute(
            select(VideoMetaExternal)
            .where(*conditions)
            .order_by(VideoMetaExternal.popularity.desc().nullslast())
            .limit(limit)
        )
    ).scalars().all()


def _tmdb_people(meta: VideoMetaExternal) -> dict:
    cast_ids = list(meta.cast_ids or [])
    director_ids = list(meta.director_ids or [])
    names: dict[str, str] = {}
    for ids, names_list in (
        (cast_ids, meta.cast_names or []),
        (director_ids, meta.director_names or []),
    ):
        for index, person_id in enumerate(ids):
            if person_id not in names and index < len(names_list):
                names[person_id] = names_list[index]
    return {
        "cast_ids": cast_ids,
        "director_ids": director_ids,
        "names": names,
    }


def _tmdb_people_weights(people: dict) -> dict[str, float]:
    weights: dict[str, float] = {}
    for person_id in people.get("director_ids", []):
        weights[f"td:{person_id}"] = 1.2
    for person_id in people.get("cast_ids", []):
        weights[f"tc:{person_id}"] = 0.6
    return weights


async def _recall_by_people_ids(
    db,
    seed_key: str,
    seed_external_id: str,
    cast_ids: list[str],
    director_ids: list[str],
    media_type: str | None,
    limit: int,
) -> list[VideoMetaExternal]:
    """用 TMDB person ID 召回候选；ID 不受中英文名影响。

    同一部作品的国语/粤语/加长版在库里是多个聚合版本，优先按 external_id
    召回，避免它们被演员召回的数量上限挤掉。

    拆成三条各自能走索引的查询再合并：把 external_id / cast_ids / director_ids
    写成一条 OR 时，规划器只能对 12 万行做并行全表扫描（实测 374ms）；拆开后
    external_id 走 btree、两个数组条件各走 GIN，合计约 85ms。
    """
    base = [VideoMetaExternal.provider == PROVIDER, VideoMetaExternal.work_key != seed_key]
    if media_type in ("movie", "tv"):
        base.append(VideoMetaExternal.media_type == media_type)

    async def _fetch(extra, *, by_popularity: bool) -> list[VideoMetaExternal]:
        query = select(VideoMetaExternal).where(*base, *extra)
        if by_popularity:
            query = query.order_by(VideoMetaExternal.popularity.desc().nullslast())
        return (await db.execute(query.limit(limit))).scalars().all()

    ordered: dict[str, VideoMetaExternal] = {}
    if seed_external_id:
        for row in await _fetch(
            [VideoMetaExternal.external_id == seed_external_id], by_popularity=False
        ):
            ordered.setdefault(row.work_key, row)
    if cast_ids:
        for row in await _fetch(
            [
                VideoMetaExternal.cast_ids.op("&&")(
                    cast(list(cast_ids), ARRAY(Text))
                )
            ],
            by_popularity=True,
        ):
            ordered.setdefault(row.work_key, row)
    if director_ids:
        for row in await _fetch(
            [
                VideoMetaExternal.director_ids.op("&&")(
                    cast(list(director_ids), ARRAY(Text))
                )
            ],
            by_popularity=True,
        ):
            ordered.setdefault(row.work_key, row)
    return list(ordered.values())[:limit]


async def _recall_by_people(
    db,
    seed_id: int,
    directors: list[str],
    actors: list[str],
    media_type: str | None,
    limit: int,
) -> list[VideoMetaExternal]:
    """用导演/演员召回候选（trigram 索引），让「同影人」能真正连边。"""
    names = directors[:1] + actors[:2]
    if not names:
        return []
    patterns = [f"%{name}%" for name in names]
    rows = (
        await db.execute(
            text(
                "SELECT DISTINCT v.norm_title, v.year "
                "FROM aggregated_videos v "
                "JOIN aggregated_sources s ON s.aggregated_video_id = v.id "
                "JOIN video_cache c "
                "  ON c.site_id = s.site_id AND c.original_id = s.original_id "
                "WHERE s.aggregated_video_id <> :seed_id "
                "  AND (c.director ILIKE ANY(:patterns) "
                "       OR c.actors ILIKE ANY(:patterns)) "
                "LIMIT :limit"
            ),
            {"patterns": patterns, "seed_id": seed_id, "limit": limit},
        )
    ).all()
    keys = [work_key(norm, year) for norm, year in rows]
    if not keys:
        return []
    conditions = [
        VideoMetaExternal.provider == PROVIDER,
        VideoMetaExternal.work_key.in_(keys),
    ]
    if media_type in ("movie", "tv"):
        conditions.append(VideoMetaExternal.media_type == media_type)
    return (
        await db.execute(
            select(VideoMetaExternal)
            .where(*conditions)
            .order_by(VideoMetaExternal.popularity.desc().nullslast())
            .limit(limit)
        )
    ).scalars().all()


async def related_for_video(db, video_id: int, limit: int = 12) -> dict:
    """返回种子作品 + 最多 limit 个相关作品。"""
    video = await db.get(
        AggregatedVideoV3, video_id, options=[noload(AggregatedVideoV3.sources_rel)]
    )
    if video is None:
        raise LookupError(video_id)

    key = work_key(video.norm_title, video.year)
    meta = await db.scalar(
        select(VideoMetaExternal).where(
            VideoMetaExternal.provider == PROVIDER,
            VideoMetaExternal.work_key == key,
        )
    )
    facts = (await _local_facts_by_video(db, [video.id])).get(video.id, {})
    sources = await _sources_for_video(db, video.id)
    seed = _seed_payload(video, meta, facts=facts, sources=sources)
    if meta is None:
        return {"seed": seed, "nodes": []}

    keywords = set(meta.keywords or [])
    genres = {normalize_genre(name) for name in (meta.genres or [])}
    collection_id = meta.collection_id

    keyword_df, keyword_total = await _keyword_stats(db)
    genre_df, genre_total = await _genre_stats(db)
    local_tag_df, local_tag_total = await _local_tag_stats(db)
    seed_tags = (await _local_tags_by_video(db, [video.id])).get(video.id, [])
    seed["local_tags"] = seed_tags
    tag_specific_ceiling = max(20, int(local_tag_total * LOCAL_TAG_DF_RATIO))
    seed_specific_tags = [
        tag for tag in seed_tags if local_tag_df.get(tag, 0) <= tag_specific_ceiling
    ]
    seed_tag_weights = {
        tag: _idf(local_tag_df.get(tag, 0), local_tag_total) * LOCAL_TAG_FACTOR
        for tag in seed_tags
    }
    seed_tmdb_people = _tmdb_people(meta)
    use_tmdb_people = bool(
        seed_tmdb_people["cast_ids"] or seed_tmdb_people["director_ids"]
    )
    seed_people: dict[str, list[str]] = {"actors": [], "directors": []}
    if use_tmdb_people:
        seed_people_weights = _tmdb_people_weights(seed_tmdb_people)
        actor_df: dict[str, int] = {}
        director_df: dict[str, int] = {}
        actor_total = 1
        director_total = 1
    else:
        actor_df, director_df, actor_total, director_total = await _people_stats(db)
        seed_people = (await _local_people_by_video(db, [video.id])).get(
            video.id, {"actors": [], "directors": []}
        )
        seed_people_weights = _people_weights(
            seed_people, actor_df, director_df, actor_total, director_total
        )

    # 候选只用足够稀有的关键词去召回：泛标签召回的是全库热度榜，没有意义
    recall_ceiling = max(200, int(keyword_total * 0.08))
    seed_vector = _feature_vector(
        meta,
        keyword_df=keyword_df,
        keyword_total=keyword_total,
        genre_df=genre_df,
        genre_total=genre_total,
        noise_ceiling=recall_ceiling,
        local_tag_weights=seed_tag_weights,
        people_weights=seed_people_weights,
    )
    if not seed_vector and collection_id is None:
        return {"seed": seed, "nodes": []}
    recall_keywords = [
        word
        for word in keywords
        if word not in NOISE_KEYWORDS and keyword_df.get(word, 0) <= recall_ceiling
    ]
    conditions = []
    if recall_keywords:
        conditions.append(VideoMetaExternal.keywords.op("&&")(recall_keywords))
    if collection_id is not None:
        conditions.append(VideoMetaExternal.collection_id == collection_id)

    keyword_candidates: list[VideoMetaExternal] = []
    if conditions:
        keyword_candidates = (
            await db.execute(
                select(VideoMetaExternal)
                .where(
                    VideoMetaExternal.provider == PROVIDER,
                    VideoMetaExternal.work_key != key,
                    *(
                        [VideoMetaExternal.media_type == meta.media_type]
                        if meta.media_type in ("movie", "tv")
                        else []
                    ),
                    *(
                        [VideoMetaExternal.external_id != meta.external_id]
                        if meta.external_id
                        else []
                    ),
                    or_(*conditions),
                )
                .order_by(VideoMetaExternal.popularity.desc().nullslast())
                .limit(CANDIDATE_LIMIT)
            )
        ).scalars().all()

    # 关键词召回已经够用时不再走标签召回：标签召回要扫全库标签，成本更高。
    tag_candidates: list[VideoMetaExternal] = []
    if not keyword_candidates:
        tag_candidates = await _recall_by_tags(
            db, video.id, seed_specific_tags, meta.media_type, CANDIDATE_LIMIT
        )
    people_candidates: list[VideoMetaExternal] = []
    if use_tmdb_people:
        people_candidates = await _recall_by_people_ids(
            db,
            key,
            meta.external_id,
            seed_tmdb_people["cast_ids"],
            seed_tmdb_people["director_ids"],
            meta.media_type,
            CANDIDATE_LIMIT,
        )
    elif seed_people["actors"] or seed_people["directors"]:
        people_candidates = await _recall_by_people(
            db,
            video.id,
            seed_people["directors"],
            seed_people["actors"],
            meta.media_type,
            CANDIDATE_LIMIT,
        )
    merged: dict[str, VideoMetaExternal] = {
        candidate.work_key: candidate
        for candidate in keyword_candidates + tag_candidates + people_candidates
    }
    candidates = list(merged.values())
    if not candidates:
        return {"seed": seed, "nodes": []}

    # 候选对应的聚合行：用 norm_title 索引取，再在 Python 里按 work_key 精确匹配。
    # 以前是反过来用 concat(...) 拼 work_key 走 IN，但那个写法与表达式索引
    # ix_agg_work_key_expr 的 ((norm_title || chr(31)) || COALESCE(year::text,''))
    # 对不上，规划器只能全表扫描 40 万行（实测 700ms，占该接口三分之一）。
    candidate_keys = [candidate.work_key for candidate in candidates]
    candidate_key_set = set(candidate_keys)
    candidate_titles = {key.split("\x1f", 1)[0] for key in candidate_keys}
    candidate_rows: list[AggregatedVideoV3] = []
    if candidate_titles:
        fetched = (
            await db.execute(
                select(AggregatedVideoV3)
                .where(AggregatedVideoV3.norm_title.in_(candidate_titles))
                # sources_rel 是 lazy="selectin"：不关掉会把上千个候选的全部来源一起
                # 捞回来（约 9000 个 ORM 对象，实测 +300ms），这里只用标题和年份。
                .options(noload(AggregatedVideoV3.sources_rel))
            )
        ).scalars().all()
        candidate_rows = [
            row for row in fetched if work_key(row.norm_title, row.year) in candidate_key_set
        ]
    rows_by_key = {
        work_key(row.norm_title, row.year): row for row in candidate_rows
    }
    tags_by_video = (
        await _local_tags_by_video(db, [row.id for row in candidate_rows])
        if seed_tags
        else {}
    )
    people_by_video = (
        await _local_people_by_video(db, [row.id for row in candidate_rows])
        if (
            not use_tmdb_people
            and (seed_people["actors"] or seed_people["directors"])
        )
        else {}
    )

    tag_specific_ceiling = max(20, int(local_tag_total * LOCAL_TAG_DF_RATIO))
    scored: list[
        tuple[
            float,
            float,
            VideoMetaExternal,
            list[str],
            list[str],
            list[str],
            list[str],
            bool,
        ]
    ] = []
    for candidate in candidates:
        row = rows_by_key.get(candidate.work_key)
        if row is None:
            continue
        if any(marker in row.title for marker in NON_WORK_MARKERS):
            continue
        candidate_tags = tags_by_video.get(row.id, [])
        candidate_tag_weights = {
            tag: _idf(local_tag_df.get(tag, 0), local_tag_total) * LOCAL_TAG_FACTOR
            for tag in candidate_tags
        }
        candidate_people = people_by_video.get(
            row.id, {"actors": [], "directors": []}
        )
        if use_tmdb_people:
            candidate_tmdb = _tmdb_people(candidate)
            candidate_people_weights = _tmdb_people_weights(candidate_tmdb)
            shared_director_ids = sorted(
                set(seed_tmdb_people["director_ids"]).intersection(
                    candidate_tmdb["director_ids"]
                )
            )
            shared_cast_ids = sorted(
                set(seed_tmdb_people["cast_ids"]).intersection(
                    candidate_tmdb["cast_ids"]
                )
            )
            name_map = {
                **seed_tmdb_people["names"],
                **candidate_tmdb["names"],
            }
            people_labels = [
                f"导演 {name_map.get(person_id, person_id)}"
                for person_id in shared_director_ids[:2]
            ] + [
                f"演员 {name_map.get(person_id, person_id)}"
                for person_id in shared_cast_ids[:2]
            ]
            shared_director_count = len(shared_director_ids)
            shared_cast_count = len(shared_cast_ids)
        else:
            candidate_people_weights = _people_weights(
                candidate_people,
                actor_df,
                director_df,
                actor_total,
                director_total,
            )
            shared_directors = sorted(
                set(seed_people["directors"]).intersection(
                    candidate_people["directors"]
                )
            )
            shared_actors = sorted(
                set(seed_people["actors"]).intersection(
                    candidate_people["actors"]
                )
            )
            people_labels = [
                f"导演 {name}" for name in shared_directors[:2]
            ] + [f"演员 {name}" for name in shared_actors[:2]]
            shared_director_count = len(shared_directors)
            shared_cast_count = len(shared_actors)
        candidate_vector = _feature_vector(
            candidate,
            keyword_df=keyword_df,
            keyword_total=keyword_total,
            genre_df=genre_df,
            genre_total=genre_total,
            noise_ceiling=recall_ceiling,
            local_tag_weights=candidate_tag_weights,
            people_weights=candidate_people_weights,
        )
        similarity = _cosine(seed_vector, candidate_vector)
        shared_tags = sorted(set(seed_tags).intersection(candidate_tags))
        specific_tag_count = sum(
            1
            for tag in shared_tags
            if local_tag_df.get(tag, 0) <= tag_specific_ceiling
        )
        result = _score(
            candidate,
            keywords,
            genres,
            collection_id,
            similarity=similarity,
            shared_tags=shared_tags,
            specific_tag_count=specific_tag_count,
            shared_director_count=shared_director_count,
            shared_cast_count=shared_cast_count,
            people_labels=people_labels,
            keyword_df=keyword_df,
            keyword_total=keyword_total,
            genre_df=genre_df,
            genre_total=genre_total,
        )
        if result is None:
            continue
        (
            score,
            shared_keywords,
            shared_genres,
            shared_tags,
            shared_people,
            same_collection,
        ) = result
        scored.append(
            (
                score,
                float(candidate.popularity or 0.0),
                candidate,
                shared_keywords,
                shared_genres,
                shared_tags,
                shared_people,
                same_collection,
            )
        )

    scored.sort(key=lambda item: (-item[0], -item[1]))
    # 同一部 TMDB 作品在库里可能有多个聚合版本（国语版/解说/预告片），
    # 按 external_id 去重，只保留分数最高的那条，避免图里出现重复节点。
    picked: list[
        tuple[
            float,
            float,
            VideoMetaExternal,
            list[str],
            list[str],
            list[str],
            list[str],
            bool,
        ]
    ] = []
    seen_external: set[str] = set()
    for item in scored:
        external_id = item[2].external_id
        if external_id in seen_external:
            continue
        seen_external.add(external_id)
        picked.append(item)
        if len(picked) >= limit:
            break
    if not picked:
        return {"seed": seed, "nodes": []}

    nodes = []
    for (
        score,
        _popularity,
        candidate,
        shared_keywords,
        shared_genres,
        shared_tags,
        shared_people,
        same_collection,
    ) in picked:
        row = rows_by_key.get(candidate.work_key)
        if row is None:
            continue
        nodes.append(
            {
                "id": row.id,
                "title": row.title,
                "year": row.year,
                "poster_url": row.poster_url,
                "source_count": row.source_count,
                "score": round(score, 3),
                "media_type": candidate.media_type,
                "shared_keywords": shared_keywords,
                "shared_genres": shared_genres,
                "shared_tags": shared_tags,
                "shared_people": shared_people,
                "same_collection": same_collection,
                "genres": [
                    normalize_genre(name) for name in (candidate.genres or [])[:4]
                ],
            }
        )
    return {"seed": seed, "nodes": nodes}

async def warm_stats(*, force: bool = False) -> None:
    """后台预热词频统计，避免探索页首个请求等待全库聚合。"""
    from app.db import async_session_factory

    try:
        async with async_session_factory() as db:
            await _keyword_stats(db, force=force)
            await _genre_stats(db, force=force)
            await _local_tag_stats(db, force=force)
            await _people_stats(db, force=force)
        logger.info("相关性词频统计已%s", "刷新" if force else "预热")
    except Exception:
        logger.warning("相关性词频统计预热失败", exc_info=True)


async def stats_refresh_loop(
    interval_seconds: int = RELATION_STATS_REFRESH_SECONDS,
) -> None:
    """周期刷新词频统计；TTL 未到也强制重算，避免下一个请求冷启动。"""
    while True:
        await asyncio.sleep(interval_seconds)
        await warm_stats(force=True)
