"""语义检索结果解析为现有聚合卡片。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.constants import EMBEDDING_MAX_RESULTS
from app.models import AggregatedVideoV3
from app.schemas import AggregatedListResponse, AggregatedVideo, SourceRef
from app.services.catalog.video_query import enrich_poster_urls, hidden_keep_clauses
from app.services.embedding.runtime import SemanticHit, embedding_search_ready, semantic_hits

_WORK_KEY_SEP = "\x1f"


def _key_of_row(row: AggregatedVideoV3) -> str:
    return f"{row.norm_title}{_WORK_KEY_SEP}{row.year if row.year is not None else ''}"


async def _cards_for_hits(
    db, hits: list[SemanticHit]
) -> list[AggregatedVideo]:
    if not hits:
        return []
    titles = {
        hit.work_key.split(_WORK_KEY_SEP, 1)[0]
        for hit in hits
        if hit.work_key
    }
    if not titles:
        return []
    result = await db.execute(
        select(AggregatedVideoV3)
        .where(
            AggregatedVideoV3.norm_title.in_(titles),
            *hidden_keep_clauses(AggregatedVideoV3.id),
        )
        .options(selectinload(AggregatedVideoV3.sources_rel))
    )
    rows_by_key = {_key_of_row(row): row for row in result.scalars().all()}
    items: list[AggregatedVideo] = []
    seen_ids: set[int] = set()
    for hit in hits:
        row = rows_by_key.get(hit.work_key)
        if row is None or row.id in seen_ids:
            continue
        sources = [
            SourceRef(
                site_id=source.site_id,
                site_name=source.site_name,
                original_id=source.original_id,
                type=source.type_name,
                type_id=source.type_id,
                category=None,
                remarks=source.remarks,
                updated_at=source.updated_at,
            )
            for source in row.sources_rel
        ]
        if not sources:
            continue
        seen_ids.add(row.id)
        items.append(
            AggregatedVideo(
                id=row.id,
                title=row.title,
                year=row.year,
                poster_url=row.poster_url,
                sources=sources,
                source_count=len(sources),
            )
        )
    return items


async def semantic_search_page(
    db,
    query: str,
    *,
    page: int = 1,
    per_page: int = 20,
) -> AggregatedListResponse | None:
    """返回一页语义结果；标题检索完全无结果时由搜索 API 调用。"""
    if not embedding_search_ready():
        return None
    page = max(1, int(page or 1))
    per_page = max(1, int(per_page or 20))
    offset = (page - 1) * per_page
    if offset >= EMBEDDING_MAX_RESULTS:
        return None
    needed = min(EMBEDDING_MAX_RESULTS, offset + per_page)
    hits = await semantic_hits(query, limit=needed)
    page_hits = hits[offset:needed]
    if not page_hits:
        return None
    items = await _cards_for_hits(db, page_hits)
    if not items:
        return None
    await enrich_poster_urls(db, items)
    return AggregatedListResponse(items=items, failed_sources=[])
