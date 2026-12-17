"""按站点手动挂载的核心行为。"""
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, text

from app.api import category_settings
from app.api.system_categories import (
    delete_system_category,
    update_system_category,
)
from app.db import get_db
from app.models import CategoryLinkJob
from app.services.catalog.category_link_queue import enqueue_job, process_next_job
from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    Site,
    SiteCategoryLink,
    SiteRemoteCategory,
    SystemCategory,
    VideoCategory,
    _utcnow,
)
from app.schemas import SystemCategoryUpdate
from app.services.catalog import category_links
from app.services.catalog.video_category_projection import recompute_video_categories


async def _site(db, site_id=1, enabled=True):
    site = Site(
        id=site_id,
        name=f"site-{site_id}",
        base_url=f"http://site{site_id}.test",
        enabled=enabled,
        sort=site_id,
    )
    db.add(site)
    await db.flush()
    return site


async def _categories(db):
    parent = SystemCategory(id=10, parent_id=None, name="电影", enabled=True)
    action = SystemCategory(id=11, parent_id=10, name="动作片", enabled=True, sort=1)
    scifi = SystemCategory(id=12, parent_id=10, name="科幻片", enabled=True, sort=2)
    db.add_all([parent, action, scifi])
    await db.flush()
    return parent, action, scifi


async def _remotes(db, site_id=1):
    rows = [
        SiteRemoteCategory(
            site_id=site_id,
            remote_id="6",
            name="动作片",
            parent_name="电影",
            sort=1,
            last_seen_at=_utcnow(),
        ),
        SiteRemoteCategory(
            site_id=site_id,
            remote_id="7",
            name="科幻片",
            parent_name="电影",
            sort=2,
            last_seen_at=_utcnow(),
        ),
    ]
    db.add_all(rows)
    await db.flush()


async def _video(db, title, sources):
    video = AggregatedVideoV3(
        title=title,
        year=2024,
        norm_title=title.lower(),
        latest_updated_at="2024-01-01 00:00:00",
        source_count=len(sources),
    )
    db.add(video)
    await db.flush()
    remote_rows = await db.execute(
        select(
            SiteRemoteCategory.id,
            SiteRemoteCategory.site_id,
            SiteRemoteCategory.remote_id,
        )
    )
    remote_id_map = {
        (site_id, remote_id): remote_pk
        for remote_pk, site_id, remote_id in remote_rows.all()
    }
    for site_id, type_id, type_name in sources:
        db.add(
            AggregatedSource(
                aggregated_video_id=video.id,
                site_id=site_id,
                original_id=f"{title}-{type_id}",
                site_name=f"site-{site_id}",
                type_name=type_name,
                type_id=type_id,
                remote_category_id=remote_id_map.get((site_id, str(type_id))),
                updated_at="2024-01-01 00:00:00",
            )
        )
    await db.flush()
    return video


async def _video_category_name(db, video_id: int) -> str | None:
    return (
        await db.execute(
            select(SystemCategory.name)
            .join(VideoCategory, VideoCategory.category_id == SystemCategory.id)
            .where(VideoCategory.video_id == video_id)
        )
    ).scalar_one_or_none()


@pytest.mark.asyncio
async def test_attach_and_detach_recompute_video(db_session):
    await _site(db_session)
    _parent, action, _scifi = await _categories(db_session)
    await _remotes(db_session)
    video = await _video(db_session, "动作大片", [(1, 6, "动作片")])
    await db_session.commit()

    touched = await category_links.attach_links(
        db_session,
        [{"site_id": 1, "remote_id": "6", "system_category_id": action.id}],
    )
    await db_session.commit()
    affected = await category_links.attach_affected_videos(db_session, touched)
    await db_session.commit()
    await db_session.refresh(video)

    assert affected == 1
    assert await _video_category_name(db_session, video.id) == "动作片"

    touched = await category_links.detach_links(
        db_session, [{"site_id": 1, "remote_id": "6"}]
    )
    await db_session.commit()
    await category_links.attach_affected_videos(db_session, touched)
    await db_session.commit()
    await db_session.refresh(video)
    assert await _video_category_name(db_session, video.id) is None


@pytest.mark.asyncio
async def test_vote_uses_site_links_and_sort_tiebreak(db_session):
    await _site(db_session)
    _parent, action, scifi = await _categories(db_session)
    await _remotes(db_session)
    video = await _video(
        db_session, "多来源", [(1, 6, "动作片"), (1, 7, "科幻片")]
    )
    await db_session.commit()

    await category_links.attach_links(
        db_session,
        [
            {"site_id": 1, "remote_id": "6", "system_category_id": action.id},
            {"site_id": 1, "remote_id": "7", "system_category_id": scifi.id},
        ],
    )
    await db_session.commit()
    await recompute_video_categories(db_session, [video.id])
    assert await _video_category_name(db_session, video.id) == "动作片"

    # 再加一个来源指向科幻片，SQL 投票结果应反超。
    remote_7_id = await db_session.scalar(
        select(SiteRemoteCategory.id).where(
            SiteRemoteCategory.site_id == 1,
            SiteRemoteCategory.remote_id == "7",
        )
    )
    db_session.add(
        AggregatedSource(
            aggregated_video_id=video.id,
            site_id=1,
            original_id="多来源-7-extra",
            site_name="site-1",
            type_name="科幻片",
            type_id=7,
            remote_category_id=remote_7_id,
            updated_at="2024-01-01 00:00:00",
        )
    )
    await db_session.flush()
    await recompute_video_categories(db_session, [video.id])
    assert await _video_category_name(db_session, video.id) == "科幻片"


@pytest.mark.asyncio
async def test_recompute_skips_unchanged_rows_but_refreshes_sort_time(db_session):
    await _site(db_session)
    _parent, action, _scifi = await _categories(db_session)
    await _remotes(db_session)
    video = await _video(db_session, "动作大片", [(1, 6, "动作片")])
    await category_links.attach_links(
        db_session,
        [{"site_id": 1, "remote_id": "6", "system_category_id": action.id}],
    )
    await db_session.commit()
    await recompute_video_categories(db_session, [video.id])
    await db_session.commit()

    async def projection_version():
        return (
            await db_session.execute(
                text(
                    "SELECT xmin::text, updated_at, latest_updated_at "
                    "FROM video_categories WHERE video_id = :video_id"
                ),
                {"video_id": video.id},
            )
        ).one()

    before = await projection_version()
    await recompute_video_categories(db_session, [video.id])
    await db_session.commit()
    assert await projection_version() == before

    video.latest_updated_at = "2024-02-01 00:00:00"
    await db_session.flush()
    await recompute_video_categories(db_session, [video.id])
    await db_session.commit()
    after = await projection_version()
    assert after.latest_updated_at != before.latest_updated_at
    assert after.xmin != before.xmin
    assert await _video_category_name(db_session, video.id) == "动作片"


@pytest.mark.asyncio
async def test_attach_rejects_big_category_and_moves_existing(db_session):
    await _site(db_session)
    parent, action, scifi = await _categories(db_session)
    await _remotes(db_session)
    await db_session.commit()

    with pytest.raises(ValueError):
        await category_links.attach_links(
            db_session,
            [{"site_id": 1, "remote_id": "6", "system_category_id": parent.id}],
        )

    await category_links.attach_links(
        db_session,
        [{"site_id": 1, "remote_id": "6", "system_category_id": action.id}],
    )
    await db_session.commit()
    await category_links.attach_links(
        db_session,
        [{"site_id": 1, "remote_id": "6", "system_category_id": scifi.id}],
    )
    await db_session.commit()
    link = (
        await db_session.execute(
            select(SiteCategoryLink).where(
                SiteCategoryLink.site_id == 1,
                SiteCategoryLink.remote_id == "6",
            )
        )
    ).scalar_one()
    assert link.system_category_id == scifi.id
    assert await db_session.scalar(
        select(func.count()).select_from(
            SiteCategoryLink
        )
    ) == 1


@pytest.mark.asyncio
async def test_delete_category_sets_videos_null_without_revote(db_session):
    await _site(db_session)
    _parent, action, _scifi = await _categories(db_session)
    await _remotes(db_session)
    video = await _video(db_session, "动作大片", [(1, 6, "动作片")])
    await db_session.commit()
    await category_links.attach_links(
        db_session,
        [{"site_id": 1, "remote_id": "6", "system_category_id": action.id}],
    )
    await db_session.commit()
    await category_links.attach_affected_videos(
        db_session, [(1, "6")]
    )
    await db_session.commit()

    result = await delete_system_category(action.id, db_session)
    await db_session.commit()
    await db_session.refresh(video)
    assert result["links_removed"] == 1
    assert result["videos_reset"] == 1
    assert await _video_category_name(db_session, video.id) is None


@pytest.mark.asyncio
async def test_rename_keeps_link_and_repoints_video(db_session):
    await _site(db_session)
    _parent, action, _scifi = await _categories(db_session)
    await _remotes(db_session)
    video = await _video(db_session, "动作大片", [(1, 6, "动作片")])
    await db_session.commit()
    await category_links.attach_links(
        db_session,
        [{"site_id": 1, "remote_id": "6", "system_category_id": action.id}],
    )
    await db_session.commit()
    await category_links.attach_affected_videos(db_session, [(1, "6")])
    await db_session.commit()

    await update_system_category(
        action.id, SystemCategoryUpdate(name="武打片"), db_session
    )
    await db_session.commit()
    await db_session.refresh(video)
    link = (
        await db_session.execute(
            select(SiteCategoryLink).where(
                SiteCategoryLink.site_id == 1,
                SiteCategoryLink.remote_id == "6",
            )
        )
    ).scalar_one()
    assert await _video_category_name(db_session, video.id) == "武打片"
    assert link.system_category_id == action.id


@pytest.mark.asyncio
async def test_refresh_snapshot_uses_ac_list(db_session, monkeypatch):
    site = await _site(db_session)
    await db_session.commit()

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def _get(self, params):
            return {
                "class": [
                    {"type_id": 1, "type_pid": 0, "type_name": "电影"},
                    {"type_id": 6, "type_pid": 1, "type_name": "动作片"},
                    {"type_id": 7, "type_pid": 1, "type_name": "科幻片"},
                ]
            }

    monkeypatch.setattr(
        "app.services.sources.source_client.SourceClient", FakeClient
    )
    stats = await category_links.refresh_site_remote_categories(db_session, site)
    assert stats["total"] == 2
    rows = (
        await db_session.execute(
            select(SiteRemoteCategory).where(
                SiteRemoteCategory.site_id == site.id
            )
        )
    ).scalars().all()
    assert {row.remote_id for row in rows} == {"6", "7"}
    assert all(row.parent_name == "电影" for row in rows)


@pytest.mark.asyncio
async def test_async_queue_marks_invalid_big_category_failed(db_session):
    await _site(db_session)
    parent, _action, _scifi = await _categories(db_session)
    await db_session.commit()

    job = await enqueue_job(
        db_session,
        action="attach",
        items=[{"site_id": 1, "remote_id": "6", "system_category_id": parent.id}],
        label="非法挂载",
    )
    assert job.state == "queued"
    assert await process_next_job(db_session) is True

    refreshed = await db_session.get(CategoryLinkJob, job.id)
    assert refreshed is not None
    assert refreshed.state == "failed"
    assert "小类" in (refreshed.error or "")
    links = (
        await db_session.execute(select(SiteCategoryLink))
    ).scalars().all()
    assert links == []


@pytest.mark.asyncio
async def test_detach_recovery_recomputes_requested_keys_after_partial_delete(db_session):
    await _site(db_session)
    _parent, action, _scifi = await _categories(db_session)
    await _remotes(db_session)
    video = await _video(db_session, "动作大片", [(1, 6, "动作片")])
    await category_links.attach_links(
        db_session,
        [{"site_id": 1, "remote_id": "6", "system_category_id": action.id}],
    )
    await db_session.commit()
    await category_links.attach_affected_videos(db_session, [(1, "6")])
    await db_session.commit()

    # 模拟旧版本在关系删除 commit 后、投影重算前崩溃的状态。
    await category_links.detach_links(db_session, [{"site_id": 1, "remote_id": "6"}])
    await db_session.commit()
    job = await enqueue_job(
        db_session,
        action="detach",
        items=[{"site_id": 1, "remote_id": "6"}],
        label="动作片",
    )
    assert await process_next_job(db_session) is True
    assert await _video_category_name(db_session, video.id) is None
    assert (await db_session.get(CategoryLinkJob, job.id)).state == "done"


@pytest.mark.asyncio
async def test_detach_rolls_back_relationship_when_projection_fails(
    db_session, monkeypatch
):
    await _site(db_session)
    _parent, action, _scifi = await _categories(db_session)
    await _remotes(db_session)
    video = await _video(db_session, "动作大片", [(1, 6, "动作片")])
    await category_links.attach_links(
        db_session,
        [{"site_id": 1, "remote_id": "6", "system_category_id": action.id}],
    )
    await db_session.commit()
    await category_links.attach_affected_videos(db_session, [(1, "6")])
    await db_session.commit()
    video_id = video.id

    async def fail_projection(*args):
        raise RuntimeError("projection failed")

    monkeypatch.setattr(
        "app.services.catalog.category_link_queue.attach_affected_videos",
        fail_projection,
    )
    job = await enqueue_job(
        db_session,
        action="detach",
        items=[{"site_id": 1, "remote_id": "6"}],
        label="动作片",
    )
    assert await process_next_job(db_session) is True
    assert await db_session.scalar(
        select(func.count()).select_from(SiteCategoryLink)
    ) == 1
    assert await _video_category_name(db_session, video_id) == "动作片"
    assert (await db_session.get(CategoryLinkJob, job.id)).state == "failed"


@pytest.mark.asyncio
async def test_category_settings_api_overview_attach_and_detach(db_session):
    await _site(db_session)
    _parent, action, _scifi = await _categories(db_session)
    await _remotes(db_session)
    video = await _video(db_session, "动作大片", [(1, 6, "动作片")])
    await db_session.commit()

    app = FastAPI()
    app.include_router(category_settings.router, prefix="/api")

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        overview = await client.get("/api/category-settings/overview")
        assert overview.status_code == 200
        payload = overview.json()
        assert payload["categories"][0]["name"] == "电影"
        assert payload["categories"][0]["children"][0]["name"] == "动作片"
        assert payload["summary"]["sites"] == 1

        remotes = await client.get("/api/category-settings/remotes")
        assert remotes.status_code == 200
        items = remotes.json()["items"]
        assert len(items) == 2
        assert items[0]["attached_category_id"] is None

        linked = await client.post(
            "/api/category-settings/links",
            json={
                "items": [
                    {"site_id": 1, "remote_id": "6", "system_category_id": action.id}
                ],
                "label": "动作片",
            },
        )
        assert linked.status_code == 202, linked.text
        job = linked.json()
        assert job["state"] == "queued"
        assert job["label"] == "动作片"
        job_id = job["id"]

        assert await process_next_job(db_session) is True
        await db_session.refresh(video)
        assert await _video_category_name(db_session, video.id) == "动作片"

        job_status = await client.get(f"/api/category-settings/jobs/{job_id}")
        assert job_status.status_code == 200
        assert job_status.json()["state"] == "done"
        assert job_status.json()["affected_videos"] == 1

        after = (await client.get("/api/category-settings/remotes")).json()["items"]
        assert next(item for item in after if item["remote_id"] == "6")[
            "attached_category_id"
        ] == action.id

        detached = await client.request(
            "DELETE",
            "/api/category-settings/links",
            json={"items": [{"site_id": 1, "remote_id": "6"}]},
        )
        assert detached.status_code == 202, detached.text
        detach_job = detached.json()
        assert detach_job["action"] == "detach"
        assert detach_job["state"] == "queued"
        # HTTP 只入队：worker 执行前，关系和投影都保持原状。
        assert await db_session.scalar(
            select(func.count()).select_from(SiteCategoryLink)
        ) == 1
        assert await _video_category_name(db_session, video.id) == "动作片"

        assert await process_next_job(db_session) is True
        detach_status = await client.get(
            f"/api/category-settings/jobs/{detach_job['id']}"
        )
        assert detach_status.json()["state"] == "done"
        assert detach_status.json()["affected_videos"] == 1
        assert await db_session.scalar(
            select(func.count()).select_from(SiteCategoryLink)
        ) == 0
        await db_session.refresh(video)
        assert await _video_category_name(db_session, video.id) is None


async def test_refresh_remote_source_counts_filters_by_site(db_session):
    await _site(db_session, 1)
    await _site(db_session, 2)
    db_session.add(
        AggregatedVideoV3(
            id=1,
            title="片",
            norm_title="片",
            year=2024,
            source_count=2,
        )
    )
    db_session.add_all(
        [
            AggregatedSource(
                aggregated_video_id=1,
                site_id=1,
                original_id="a",
                type_id=5,
            ),
            AggregatedSource(
                aggregated_video_id=1,
                site_id=2,
                original_id="b",
                type_id=6,
            ),
            SiteRemoteCategory(
                site_id=1,
                remote_id="5",
                name="动作",
                source_count=99,
            ),
            SiteRemoteCategory(
                site_id=2,
                remote_id="6",
                name="喜剧",
                source_count=99,
            ),
        ]
    )
    await db_session.commit()

    await category_links.refresh_remote_source_counts(db_session, [1])
    await db_session.commit()
    counts = {
        (row.site_id, row.remote_id): row.source_count
        for row in (
            await db_session.execute(select(SiteRemoteCategory))
        ).scalars().all()
    }
    assert counts[(1, "5")] == 1
    # 只刷新站点 1；站点 2 暂未被触碰
    assert counts[(2, "6")] == 99

    await category_links.refresh_remote_source_counts(db_session)
    await db_session.commit()
    counts = {
        (row.site_id, row.remote_id): row.source_count
        for row in (
            await db_session.execute(select(SiteRemoteCategory))
        ).scalars().all()
    }
    assert counts[(1, "5")] == 1
    assert counts[(2, "6")] == 1
