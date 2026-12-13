"""全量重建后 source_count 与来源表一致。

视频表与来源表是两条独立 INSERT，都读 video_cache。READ COMMITTED 下每条语句
各取一个新快照，重建窗口里爬虫写入的行会被来源语句看到、却不在视频语句的统计
里，产出 source_count 与实际来源数不一致的聚合行（2026-12-13 重建实测 1 行）。
重建收尾必须用 aggregated_sources 的事实回填 source_count。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AggregatedSource, AggregatedVideoV3, Site, VideoCache
from app.services.catalog.aggregator import _rebuild_aggregated_tables_pg
from conftest import async_session_factory

TITLE = "竞态片"


def _cache_row(original_id: str) -> VideoCache:
    return VideoCache(
        site_id=1,
        original_id=original_id,
        title=TITLE,
        norm_title=TITLE,
        year=2026,
        type_id=6,
        type_name="剧情片",
        remarks="正片",
    )


async def _video_and_sources(db_session) -> tuple[AggregatedVideoV3, list[AggregatedSource]]:
    video = (
        await db_session.execute(
            select(AggregatedVideoV3).where(AggregatedVideoV3.norm_title == TITLE)
        )
    ).scalar_one()
    sources = (
        await db_session.execute(
            select(AggregatedSource).where(
                AggregatedSource.aggregated_video_id == video.id
            )
        )
    ).scalars().all()
    return video, sources


async def test_rebuild_source_count_matches_sources(db_session):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    db_session.add_all([_cache_row(f"v{i}") for i in range(3)])
    await db_session.commit()

    await _rebuild_aggregated_tables_pg(db_session)

    video, sources = await _video_and_sources(db_session)
    source_count = video.source_count
    await db_session.rollback()

    assert len(sources) == 3
    assert source_count == 3


async def test_rebuild_reconciles_rows_committed_between_the_two_inserts(
    db_session, monkeypatch
):
    """两条 INSERT 之间别的会话写入 video_cache，source_count 仍须等于来源数。"""
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    db_session.add_all([_cache_row("v1"), _cache_row("v2")])
    await db_session.commit()

    original_execute = AsyncSession.execute
    injected = {"done": False}

    async def _patched_execute(session, statement, *args, **kwargs):
        sql = str(getattr(statement, "text", statement))
        if (
            session is db_session
            and not injected["done"]
            and "INSERT INTO aggregated_sources" in sql
        ):
            injected["done"] = True
            async with async_session_factory() as rival:
                rival.add(_cache_row("v3"))
                await rival.commit()
        return await original_execute(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", _patched_execute)
    await _rebuild_aggregated_tables_pg(db_session, commit=False)

    video, sources = await _video_and_sources(db_session)
    # rollback 会让 ORM 实例过期，属性必须在回滚前取出来，否则触发同步惰性加载
    source_count = video.source_count
    source_len = len(sources)
    await db_session.rollback()

    assert injected["done"] is True
    assert source_len == 3
    assert source_count == source_len
