"""按 TMDB 元数据计算相关作品（探索页的星座图数据源）。"""

from __future__ import annotations

from sqlalchemy import String, cast, func, or_, select

from app.models import AggregatedVideoV3, VideoMetaExternal
from app.services.enrichment.service import work_key

PROVIDER = "tmdb"
CANDIDATE_LIMIT = 400
KEYWORD_WEIGHT = 3
GENRE_WEIGHT = 2
COLLECTION_WEIGHT = 5


def _aggregated_work_key():
    """aggregated_videos 侧反向拼出 work_key，与补全表对齐。"""
    return func.concat(
        AggregatedVideoV3.norm_title,
        chr(31),
        func.coalesce(cast(AggregatedVideoV3.year, String), ""),
    )


def _seed_payload(video: AggregatedVideoV3, meta: VideoMetaExternal | None) -> dict:
    return {
        "id": video.id,
        "title": video.title,
        "year": video.year,
        "poster_url": video.poster_url,
        "source_count": video.source_count,
        "matched": meta is not None,
        "genres": list(meta.genres or []) if meta else [],
        "keywords": list(meta.keywords or [])[:12] if meta else [],
        "collection": meta.collection_name if meta else None,
    }


def _score(
    meta: VideoMetaExternal, keywords: set[str], genres: set[str], collection_id: int | None
) -> tuple[float, list[str], list[str], bool]:
    shared_keywords = sorted(keywords.intersection(meta.keywords or []))
    shared_genres = sorted(genres.intersection(meta.genres or []))
    same_collection = (
        collection_id is not None and meta.collection_id == collection_id
    )
    score = (
        KEYWORD_WEIGHT * len(shared_keywords)
        + GENRE_WEIGHT * len(shared_genres)
        + (COLLECTION_WEIGHT if same_collection else 0)
    )
    return score, shared_keywords, shared_genres, same_collection


async def related_for_video(db, video_id: int, limit: int = 12) -> dict:
    """返回种子作品 + 最多 limit 个相关作品。

    相关性来自共享关键词 / 类型 / 同一合集；只连有 TMDB 元数据的作品。
    """
    video = await db.get(AggregatedVideoV3, video_id)
    if video is None:
        raise LookupError(video_id)

    key = work_key(video.norm_title, video.year)
    meta = await db.scalar(
        select(VideoMetaExternal).where(
            VideoMetaExternal.provider == PROVIDER,
            VideoMetaExternal.work_key == key,
        )
    )
    seed = _seed_payload(video, meta)
    if meta is None:
        return {"seed": seed, "nodes": []}

    keywords = set(meta.keywords or [])
    genres = set(meta.genres or [])
    collection_id = meta.collection_id
    if not keywords and not genres and collection_id is None:
        return {"seed": seed, "nodes": []}

    conditions = []
    if keywords:
        conditions.append(VideoMetaExternal.keywords.op("&&")(list(keywords)))
    if genres:
        conditions.append(VideoMetaExternal.genres.op("&&")(list(genres)))
    if collection_id is not None:
        conditions.append(VideoMetaExternal.collection_id == collection_id)

    candidates = (
        await db.execute(
            select(VideoMetaExternal)
            .where(
                VideoMetaExternal.provider == PROVIDER,
                VideoMetaExternal.work_key != key,
                or_(*conditions),
            )
            .order_by(VideoMetaExternal.popularity.desc().nullslast())
            .limit(CANDIDATE_LIMIT)
        )
    ).scalars().all()

    scored: list[tuple[float, float, VideoMetaExternal, list[str], list[str], bool]] = []
    for candidate in candidates:
        score, shared_keywords, shared_genres, same_collection = _score(
            candidate, keywords, genres, collection_id
        )
        # 仅共享一个泛类型（剧情/爱情）的边太弱，至少要有更强信号
        if not shared_keywords and not same_collection and len(shared_genres) < 2:
            continue
        scored.append(
            (
                score,
                float(candidate.popularity or 0.0),
                candidate,
                shared_keywords,
                shared_genres,
                same_collection,
            )
        )

    scored.sort(key=lambda item: (-item[0], -item[1]))
    picked = scored[:limit]
    if not picked:
        return {"seed": seed, "nodes": []}

    picked_keys = [item[2].work_key for item in picked]
    rows = (
        await db.execute(
            select(AggregatedVideoV3).where(
                _aggregated_work_key().in_(picked_keys)
            )
        )
    ).scalars().all()
    by_key = {
        work_key(row.norm_title, row.year): row for row in rows
    }

    nodes = []
    for score, _popularity, candidate, shared_keywords, shared_genres, same_collection in picked:
        row = by_key.get(candidate.work_key)
        if row is None:
            continue
        nodes.append(
            {
                "id": row.id,
                "title": row.title,
                "year": row.year,
                "poster_url": row.poster_url,
                "source_count": row.source_count,
                "score": round(score, 1),
                "shared_keywords": shared_keywords[:4],
                "shared_genres": shared_genres[:3],
                "same_collection": same_collection,
                "genres": list(candidate.genres or [])[:4],
            }
        )
    return {"seed": seed, "nodes": nodes}
