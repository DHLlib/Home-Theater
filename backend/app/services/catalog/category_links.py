"""按站点的纯手动分类挂载。

一个 (site_id, remote_id) 只能挂到一个小类；一个小类可以挂多个站点、多个
远程类名。远程分类快照只用于界面展示和爬虫范围，挂载关系本身独立存在。

视频级分类由 video_category_projection 按整数远程分类 ID 投票并写入稀疏投影。
"""
from __future__ import annotations

import json

from sqlalchemy import delete, exists, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Site,
    SiteCategoryLink,
    SiteRemoteCategory,
    SystemCategory,
    _utcnow,
)
from app.services.catalog.video_category_projection import (
    rebuild_all,
    recompute_for_site_remotes,
)

async def backfill_video_categories(db: AsyncSession) -> int:
    """全量重建后重建视频分类投影。"""
    return await rebuild_all(db)


_CATEGORY_OVERVIEW_SQL = text(
    """
    WITH video_counts AS (
        SELECT category_id, count(*) AS videos
        FROM video_categories
        GROUP BY category_id
    ),
    remote_counts AS (
        SELECT system_category_id, count(*) AS remotes
        FROM site_category_links
        GROUP BY system_category_id
    ),
    latest_seen AS (
        SELECT site_id, max(last_seen_at) AS seen_at
        FROM site_remote_categories
        GROUP BY site_id
    ),
    category_rows AS (
        SELECT c.id,
               c.parent_id,
               c.name,
               c.sort,
               c.enabled,
               COALESCE(vc.videos, 0) AS videos,
               COALESCE(rc.remotes, 0) AS remotes
        FROM system_categories c
        LEFT JOIN video_counts vc ON vc.category_id = c.id
        LEFT JOIN remote_counts rc ON rc.system_category_id = c.id
    )
    SELECT COALESCE(
               json_agg(cr ORDER BY cr.sort, cr.id),
               '[]'::json
           ) AS categories,
           (SELECT count(*)
            FROM site_remote_categories rc
            JOIN latest_seen ls
              ON ls.site_id = rc.site_id
             AND ls.seen_at = rc.last_seen_at
            LEFT JOIN site_category_links l
              ON l.site_id = rc.site_id
             AND l.remote_id = rc.remote_id
            WHERE l.id IS NULL
           ) AS unmapped_remotes,
           (SELECT count(*) FROM aggregated_videos)
             - (SELECT COALESCE(SUM(videos), 0) FROM video_counts)
             AS uncategorized_videos,
           (SELECT COALESCE(SUM(remotes), 0) FROM remote_counts)
             AS linked_remotes,
           (SELECT count(*) FROM sites) AS sites
    FROM category_rows cr
    """
)


def _overview_summary(row) -> dict:
    return {
        "unmapped_remotes": int(row["unmapped_remotes"] or 0),
        "uncategorized_videos": int(row["uncategorized_videos"] or 0),
        "linked_remotes": int(row["linked_remotes"] or 0),
        "sites": int(row["sites"] or 0),
    }


async def category_overview_data(db: AsyncSession) -> tuple[list[dict], dict]:
    """一次查询返回分类计数和 summary；不做跨请求缓存或会话状态传递。"""
    row = (
        await db.execute(_CATEGORY_OVERVIEW_SQL)
    ).mappings().one()
    raw_categories = row["categories"]
    if isinstance(raw_categories, str):
        raw_categories = json.loads(raw_categories)
    categories = [
        {
            "id": int(item["id"]),
            "parent_id": (
                int(item["parent_id"]) if item["parent_id"] is not None else None
            ),
            "name": item["name"],
            "sort": int(item["sort"]),
            "enabled": bool(item["enabled"]),
            "videos": int(item["videos"] or 0),
            "remotes": int(item["remotes"] or 0),
        }
        for item in (raw_categories or [])
    ]
    return categories, _overview_summary(row)


async def category_counts(db: AsyncSession) -> list[dict]:
    """独立读取分类计数；概览 API 应使用 category_overview_data 合并查询。"""
    categories, _summary = await category_overview_data(db)
    return categories


async def category_summary(db: AsyncSession) -> dict:
    """独立读取汇总；概览 API 应使用 category_overview_data 合并查询。"""
    _categories, summary = await category_overview_data(db)
    return summary


async def _sample_titles(
    db: AsyncSession, site_id: int, remote_ids: list[str], per_name: int = 3
) -> dict[str, list[str]]:
    # 按远程分类的 type_id 走 (site_id, type_id) 索引；旧的 type_name 匹配会
    # 对每个类名扫一遍该站全部来源，站点多时列表要 3-4 秒。
    numeric_ids = [str(rid) for rid in remote_ids if str(rid).isdigit()]
    if not numeric_ids:
        return {}
    rows = (
        await db.execute(
            text(
                """
                SELECT n.remote_id, v.title
                FROM unnest(CAST(:remote_ids AS text[])) AS n(remote_id)
                CROSS JOIN LATERAL (
                    SELECT av.title
                    FROM aggregated_sources s
                    JOIN aggregated_videos av ON av.id = s.aggregated_video_id
                    WHERE s.site_id = :site_id
                      AND s.type_id = CAST(n.remote_id AS integer)
                    ORDER BY s.id DESC
                    LIMIT :per_name
                ) v
                """
            ),
            {
                "remote_ids": numeric_ids,
                "site_id": site_id,
                "per_name": per_name,
            },
        )
    ).all()
    out: dict[str, list[str]] = {}
    for remote_id, title in rows:
        out.setdefault(str(remote_id), []).append(title)
    return out


async def list_remote_categories(db: AsyncSession) -> list[dict]:
    """所有站点的远程分类快照 + 挂载状态 + 来源/视频计数 + 样例标题。"""
    rows = (
        await db.execute(
            select(
                SiteRemoteCategory,
                Site.name.label("site_name"),
                Site.enabled.label("site_enabled"),
                SiteCategoryLink.system_category_id,
                SystemCategory.name.label("category_name"),
            )
            .join(Site, Site.id == SiteRemoteCategory.site_id)
            .outerjoin(
                SiteCategoryLink,
                (SiteCategoryLink.site_id == SiteRemoteCategory.site_id)
                & (SiteCategoryLink.remote_id == SiteRemoteCategory.remote_id),
            )
            .outerjoin(SystemCategory, SystemCategory.id == SiteCategoryLink.system_category_id)
            .order_by(
                Site.sort,
                Site.id,
                SiteRemoteCategory.parent_name,
                SiteRemoteCategory.sort,
                SiteRemoteCategory.name,
            )
        )
    ).all()

    latest_rows = (
        await db.execute(
            select(
                SiteRemoteCategory.site_id,
                func.max(SiteRemoteCategory.last_seen_at),
            ).group_by(SiteRemoteCategory.site_id)
        )
    ).all()
    latest = {site_id: seen for site_id, seen in latest_rows}

    # 样例标题只对小型快照按需查；远程分类多时逐个类别做 LATERAL 查询会拖到
    # 数秒。大列表直接返回空 samples，由前端展示「—」。
    samples_by_site: dict[int, dict[str, list[str]]] = {}
    if len(rows) <= 200:
        sample_ids_by_site: dict[int, list[str]] = {}
        for remote, _site_name, _site_enabled, _category_id, _category_name in rows:
            sample_ids_by_site.setdefault(remote.site_id, []).append(remote.remote_id)
        for site_id, remote_ids in sample_ids_by_site.items():
            samples_by_site[site_id] = await _sample_titles(db, site_id, remote_ids)

    items: list[dict] = []
    for remote, site_name, site_enabled, category_id, category_name in rows:
        sources = int(remote.source_count or 0)
        samples = samples_by_site.get(remote.site_id, {}).get(remote.remote_id, [])
        items.append(
            {
                "site_id": remote.site_id,
                "site_name": site_name,
                "site_enabled": site_enabled,
                "remote_id": remote.remote_id,
                "name": remote.name,
                "parent_remote_id": remote.parent_remote_id,
                "parent_name": remote.parent_name,
                "sort": remote.sort,
                "last_seen_at": remote.last_seen_at,
                "stale": remote.last_seen_at != latest.get(remote.site_id),
                "attached_category_id": category_id,
                "attached_category_name": category_name,
                "sources": sources,
                "samples": samples,
            }
        )
    return items


async def refresh_remote_source_counts(
    db: AsyncSession, site_ids: list[int] | None = None
) -> int:
    """Refresh the denormalized source_count read model for remote categories."""
    site_filter = ""
    subquery_site_filter = ""
    params: dict = {}
    if site_ids:
        params["site_ids"] = sorted({int(site_id) for site_id in site_ids})
        site_filter = "AND rc.site_id = ANY(CAST(:site_ids AS integer[]))"
        subquery_site_filter = "AND site_id = ANY(CAST(:site_ids AS integer[]))"
    await db.execute(
        text(
            f"""
            UPDATE site_remote_categories rc
            SET source_count = 0
            WHERE TRUE {site_filter}
            """
        ),
        params,
    )
    result = await db.execute(
        text(
            f"""
            UPDATE site_remote_categories rc
            SET source_count = c.cnt
            FROM (
                SELECT site_id, type_id, count(*) AS cnt
                FROM aggregated_sources
                WHERE type_id IS NOT NULL
                  {subquery_site_filter}
                GROUP BY site_id, type_id
            ) c
            WHERE rc.site_id = c.site_id
              AND rc.remote_id = c.type_id::text
              {site_filter}
            """
        ),
        params,
    )
    return int(result.rowcount or 0)


async def refresh_site_remote_categories(db: AsyncSession, site: Site) -> dict:
    """拉取 ac=list 并 upsert 远程分类快照；不删除仍被挂载的旧行。"""
    from app.services.sources.source_client import SourceClient

    async with SourceClient(
        site_id=site.id, base_url=site.base_url, name=site.name
    ) as client:
        data = await client._get({"ac": "list"})
    class_list = data.get("class", [])
    if not isinstance(class_list, list):
        raise ValueError("资源站未返回 class 分类列表")

    parents: dict[str, str] = {}
    for raw in class_list:
        if not isinstance(raw, dict):
            continue
        type_pid = raw.get("type_pid")
        if type_pid in (0, "0"):
            parent_id = str(raw.get("type_id") or raw.get("id") or "")
            parent_name = str(raw.get("type_name") or raw.get("name") or "")
            if parent_id:
                parents[parent_id] = parent_name

    now = _utcnow()
    existing_rows = (
        await db.execute(
            select(SiteRemoteCategory).where(SiteRemoteCategory.site_id == site.id)
        )
    ).scalars().all()
    existing = {row.remote_id: row for row in existing_rows}
    added = updated = 0
    seen_ids: set[str] = set()
    for index, raw in enumerate(class_list):
        if not isinstance(raw, dict):
            continue
        type_pid = raw.get("type_pid")
        if type_pid in (0, "0"):
            continue
        remote_id = str(raw.get("type_id") or raw.get("id") or "")
        name = str(raw.get("type_name") or raw.get("name") or "").strip()
        if not remote_id or not name:
            continue
        parent_remote_id = str(type_pid) if type_pid is not None else None
        parent_name = parents.get(parent_remote_id or "")
        seen_ids.add(remote_id)
        row = existing.get(remote_id)
        if row is None:
            db.add(
                SiteRemoteCategory(
                    site_id=site.id,
                    remote_id=remote_id,
                    name=name,
                    parent_remote_id=parent_remote_id,
                    parent_name=parent_name,
                    sort=index,
                    last_seen_at=now,
                )
            )
            added += 1
        else:
            row.name = name
            row.parent_remote_id = parent_remote_id
            row.parent_name = parent_name
            row.sort = index
            row.last_seen_at = now
            updated += 1

    # 本次未返回、且没有被挂载的旧行没有展示价值；直接清掉。
    if existing_rows:
        await db.execute(
            delete(SiteRemoteCategory).where(
                SiteRemoteCategory.site_id == site.id,
                SiteRemoteCategory.remote_id.notin_(list(seen_ids)),
                ~exists(
                    select(SiteCategoryLink.id).where(
                        SiteCategoryLink.site_id == SiteRemoteCategory.site_id,
                        SiteCategoryLink.remote_id == SiteRemoteCategory.remote_id,
                    )
                ),
            )
        )
    await db.commit()
    return {"added": added, "updated": updated, "total": len(seen_ids)}


async def attach_links(
    db: AsyncSession,
    items: list[dict],
) -> list[tuple[int, str]]:
    """批量挂载；同一 (site_id, remote_id) 已存在时改指，返回受影响键。"""
    if not items:
        return []
    category_ids = {int(item["system_category_id"]) for item in items}
    categories = (
        await db.execute(
            select(SystemCategory).where(SystemCategory.id.in_(category_ids))
        )
    ).scalars().all()
    by_id = {cat.id: cat for cat in categories}
    for category_id in category_ids:
        category = by_id.get(category_id)
        if category is None:
            raise ValueError(f"系统分类 {category_id} 不存在")
        if category.parent_id is None:
            raise ValueError("只能挂到小类，不能挂到大类")

    remote_by_key = {
        (row.site_id, row.remote_id): row
        for row in (
            await db.execute(
                select(SiteRemoteCategory).where(
                    SiteRemoteCategory.site_id.in_({int(i["site_id"]) for i in items})
                )
            )
        ).scalars().all()
    }

    values = []
    touched: list[tuple[int, str]] = []
    for item in items:
        site_id = int(item["site_id"])
        remote_id = str(item["remote_id"])
        category_id = int(item["system_category_id"])
        remote = remote_by_key.get((site_id, remote_id))
        values.append(
            {
                "site_id": site_id,
                "remote_id": remote_id,
                "remote_name": remote.name if remote is not None else None,
                "remote_category_id": remote.id if remote is not None else None,
                "system_category_id": category_id,
            }
        )
        touched.append((site_id, remote_id))
    stmt = pg_insert(SiteCategoryLink).values(values)
    stmt = stmt.on_conflict_do_update(
        index_elements=["site_id", "remote_id"],
        set_={
            "system_category_id": stmt.excluded.system_category_id,
            "remote_name": stmt.excluded.remote_name,
            "remote_category_id": stmt.excluded.remote_category_id,
        },
    )
    await db.execute(stmt)
    await db.flush()
    return touched


async def detach_links(db: AsyncSession, items: list[dict]) -> list[tuple[int, str]]:
    touched: list[tuple[int, str]] = []
    for item in items:
        site_id = int(item["site_id"])
        remote_id = str(item["remote_id"])
        result = await db.execute(
            delete(SiteCategoryLink).where(
                SiteCategoryLink.site_id == site_id,
                SiteCategoryLink.remote_id == remote_id,
            )
        )
        if result.rowcount:
            touched.append((site_id, remote_id))
    await db.flush()
    return touched


async def attach_affected_videos(db: AsyncSession, touched: list[tuple[int, str]]) -> int:
    """按站点分组重算受影响视频。"""
    by_site: dict[int, list[str]] = {}
    for site_id, remote_id in touched:
        by_site.setdefault(site_id, []).append(remote_id)
    total = 0
    for site_id, remote_ids in by_site.items():
        total += await recompute_for_site_remotes(db, site_id, remote_ids)
    return total
