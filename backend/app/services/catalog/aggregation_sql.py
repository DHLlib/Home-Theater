"""聚合视频/来源写入 SQL 的共享模板。

全量影子重建与按 dirty 标题的增量刷新共用同一组 CTE，确保标题选取、
年份回填和来源回连的语义完全一致。调用方只负责传入目标表与标题过滤条件。
"""
from __future__ import annotations

_INSERT_VIDEOS_SQL = """
INSERT INTO {target}
    (title, year, poster_url, norm_title, latest_updated_at, source_count, cached_at)
WITH
norm AS (
    SELECT
        vc.title COLLATE "C" AS title,
        vc.year,
        vc.poster_url,
        vc.site_id,
        vc.original_id,
        vc.type_name,
        vc.type_id,
        vc.remarks,
        vc.source_updated_at,
        COALESCE(vc.norm_title, '') COLLATE "C" AS norm_title
    FROM video_cache vc
    WHERE {filter_sql}
),
year_freq AS (
    SELECT
        norm_title,
        year,
        COUNT(*) AS freq,
        ROW_NUMBER() OVER (
            PARTITION BY norm_title
            ORDER BY COUNT(*) DESC, year DESC
        ) AS rn
    FROM norm
    WHERE year IS NOT NULL
    GROUP BY norm_title, year
),
best_year AS (
    SELECT norm_title, year AS best_year
    FROM year_freq
    WHERE rn = 1
),
merged AS (
    SELECT
        n.title,
        COALESCE(n.year, byw.best_year) AS year,
        n.poster_url,
        n.norm_title,
        n.source_updated_at
    FROM norm n
    LEFT JOIN best_year byw ON byw.norm_title = n.norm_title
),
title_stats AS (
    SELECT
        norm_title,
        year,
        title,
        COUNT(*) AS freq,
        MAX(poster_url) AS poster_url,
        MAX(source_updated_at) AS latest_updated_at,
        (title ~ :non_work_title_re) AS non_work
    FROM merged
    GROUP BY norm_title, year, title
),
combined AS (
    SELECT
        (array_agg(
            title
            ORDER BY non_work, freq DESC, length(title), title
        ))[1] AS title,
        year,
        norm_title,
        MAX(poster_url) AS poster_url,
        MAX(latest_updated_at) AS latest_updated_at,
        SUM(freq) AS source_count
    FROM title_stats
    GROUP BY norm_title, year
)
SELECT
    title,
    year,
    poster_url,
    norm_title,
    latest_updated_at,
    source_count,
    :cached_at AS cached_at
FROM combined
"""


_INSERT_SOURCES_SQL = """
INSERT INTO {target}
    (aggregated_video_id, site_id, original_id, site_name, type_name, type_id,
     remote_category_id, remarks, updated_at)
WITH
year_freq AS (
    SELECT
        COALESCE(vc.norm_title, '') COLLATE "C" AS norm_title,
        vc.year,
        COUNT(*) AS freq,
        ROW_NUMBER() OVER (
            PARTITION BY COALESCE(vc.norm_title, '') COLLATE "C"
            ORDER BY COUNT(*) DESC, vc.year DESC
        ) AS rn
    FROM video_cache vc
    WHERE vc.year IS NOT NULL AND ({filter_sql})
    GROUP BY COALESCE(vc.norm_title, '') COLLATE "C", vc.year
),
best_year AS (
    SELECT norm_title, year AS best_year
    FROM year_freq
    WHERE rn = 1
),
source_rows AS (
    SELECT
        vc.site_id,
        vc.original_id,
        vc.type_name,
        vc.type_id,
        vc.remarks,
        vc.source_updated_at,
        COALESCE(vc.norm_title, '') COLLATE "C" AS norm_title,
        COALESCE(vc.year, byw.best_year) AS year
    FROM video_cache vc
    LEFT JOIN best_year byw
        ON byw.norm_title = COALESCE(vc.norm_title, '') COLLATE "C"
    WHERE {filter_sql}
)
SELECT
    av.id,
    sr.site_id,
    sr.original_id,
    s.name,
    sr.type_name,
    sr.type_id,
    rc.id AS remote_category_id,
    sr.remarks,
    sr.source_updated_at
FROM source_rows sr
JOIN {videos_table} av
    ON av.norm_title COLLATE "C" = sr.norm_title
   AND COALESCE(av.year, -1) = COALESCE(sr.year, -1)
JOIN sites s ON s.id = sr.site_id
LEFT JOIN site_remote_categories rc
    ON rc.site_id = sr.site_id
   AND rc.remote_id = sr.type_id::text
"""


def build_videos_insert_sql(*, target: str, filter_sql: str) -> str:
    return _INSERT_VIDEOS_SQL.format(target=target, filter_sql=filter_sql)


def build_sources_insert_sql(
    *, target: str, videos_table: str, filter_sql: str
) -> str:
    return _INSERT_SOURCES_SQL.format(
        target=target, videos_table=videos_table, filter_sql=filter_sql
    )
