"""聚合组标题选取：解说/预告版不能顶掉片名。

历史 bug：重建 SQL 用 ``MAX(title)`` 选组标题，而 ``片名【影视解说】`` 在字典序上
恒大于 ``片名``，于是 2 个解说源把 18 个正片源的片名顶掉，列表里只剩「解说版」。
"""

from collections import Counter
from types import SimpleNamespace

from sqlalchemy import select

from app.models import AggregatedVideoV3, Site, VideoCache
from app.services.catalog.aggregator import (
    _aggregate_records,
    _rebuild_aggregated_tables_pg,
    incrementally_update_aggregated_tables,
    pick_group_title,
)

FILM = "大决战之辽沈战役"
EXPLAIN = "大决战之辽沈战役【影视解说】"


def _record(title: str, original_id: str, year: int | None = None) -> SimpleNamespace:
    """`_aggregate_records` 只读取这些属性，不需要真的落库。"""
    return SimpleNamespace(
        title=title,
        year=year,
        poster_url=None,
        site_id=1,
        original_id=original_id,
        type_name="战争片",
        type_id=6,
        remarks="正片",
        source_updated_at="2026-01-01 00:00:00",
    )


def _cache_row(original_id: str, title: str) -> VideoCache:
    return VideoCache(
        site_id=1,
        original_id=original_id,
        title=title,
        norm_title=FILM,
        year=None,
        type_id=6,
        type_name="战争片",
        remarks="正片",
    )


# ------------------------------------------------------------------
# 选标题规则本身
# ------------------------------------------------------------------


def test_pick_group_title_prefers_feature_over_commentary():
    assert pick_group_title(Counter({EXPLAIN: 2, FILM: 18})) == FILM


def test_pick_group_title_keeps_commentary_when_it_is_all_we_have():
    # 全站只有解说源的片子，标题就该是解说版
    assert pick_group_title(Counter({EXPLAIN: 3})) == EXPLAIN


def test_pick_group_title_breaks_tie_by_shorter_title():
    assert pick_group_title(Counter({FILM: 1, EXPLAIN: 1})) == FILM


def test_pick_group_title_handles_empty_counter():
    assert pick_group_title(Counter()) == ""


# ------------------------------------------------------------------
# 增量 / 内存聚合路径
# ------------------------------------------------------------------


def test_aggregate_records_title_is_independent_of_input_order():
    rows = [_record(FILM, f"film-{i}") for i in range(3)]
    rows += [_record(EXPLAIN, f"explain-{i}") for i in range(2)]

    forward = _aggregate_records(rows)
    backward = _aggregate_records(list(reversed(rows)))

    assert len(forward) == len(backward) == 1
    assert forward[0][2]["title"] == FILM
    assert backward[0][2]["title"] == FILM


def test_aggregate_records_merges_null_year_bucket_without_losing_title_count():
    # 2 条无年份正片 + 1 条有年份解说：并入 1991 后仍要选片名
    rows = [
        _record(FILM, "film-a", year=None),
        _record(FILM, "film-b", year=None),
        _record(EXPLAIN, "explain-a", year=1991),
    ]

    grouped = _aggregate_records(rows)

    assert len(grouped) == 1
    norm_title, year, item, _ = grouped[0]
    assert norm_title == FILM
    assert year == 1991
    assert item["title"] == FILM
    assert len(item["sources"]) == 3


# ------------------------------------------------------------------
# 全量重建路径（SQL）
# ------------------------------------------------------------------


async def test_full_rebuild_uses_feature_title_as_group_title(db_session):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    db_session.add_all(
        [_cache_row(f"film-{i}", FILM) for i in range(3)]
        + [_cache_row(f"explain-{i}", EXPLAIN) for i in range(2)]
    )
    await db_session.commit()

    await _rebuild_aggregated_tables_pg(db_session)

    videos = (await db_session.execute(select(AggregatedVideoV3))).scalars().all()
    assert len(videos) == 1
    assert videos[0].title == FILM
    assert videos[0].source_count == 5


async def test_full_rebuild_picks_feature_title_when_year_is_null(db_session):
    """整组都没有年份时（year 为 NULL）也要能选出片名。"""
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    db_session.add_all(
        [_cache_row(f"film-{i}", FILM) for i in range(2)]
        + [_cache_row("explain-0", EXPLAIN)]
    )
    await db_session.commit()

    await _rebuild_aggregated_tables_pg(db_session)

    videos = (await db_session.execute(select(AggregatedVideoV3))).scalars().all()
    assert len(videos) == 1
    assert videos[0].year is None
    assert videos[0].title == FILM


# ------------------------------------------------------------------
# 增量路径（落库）
# ------------------------------------------------------------------


async def test_incremental_aggregate_uses_feature_title(db_session):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    db_session.add_all(
        [_cache_row(f"film-{i}", FILM) for i in range(3)]
        + [_cache_row(f"explain-{i}", EXPLAIN) for i in range(2)]
    )
    await db_session.commit()

    assert await incrementally_update_aggregated_tables(db_session, {FILM}) is True

    video = (
        await db_session.execute(
            select(AggregatedVideoV3).where(AggregatedVideoV3.norm_title == FILM)
        )
    ).scalar_one()
    assert video.title == FILM
    assert video.source_count == 5
