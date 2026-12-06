"""下载 API 性能改造专项回归：不依赖事件循环线程做文件 I/O。"""
from __future__ import annotations

import os
import threading
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.api import downloads as downloads_api
from app.constants import DOWNLOAD_BATCH_MAX_EPISODES
from app.models import DownloadTask, Site
from app.schemas import DownloadBatchCreate


def _episode(index: int) -> dict:
    return {
        "episode_index": index,
        "episode_name": f"第 {index} 集",
        "url": f"https://media.example.com/{index}.mp4",
        "suffix": "mp4",
    }


def _batch_payload(episode_count: int) -> dict:
    return {
        "site_id": 1,
        "original_id": "video-1",
        "title": "批量测试",
        "episodes": [_episode(index) for index in range(episode_count)],
    }


def test_download_batch_rejects_501_episodes():
    with pytest.raises(ValidationError) as caught:
        DownloadBatchCreate(**_batch_payload(501))
    assert any(error["type"] == "too_long" for error in caught.value.errors())


def test_download_batch_allows_500_and_preserves_empty_list():
    assert DOWNLOAD_BATCH_MAX_EPISODES == 500
    maximum = DownloadBatchCreate(**_batch_payload(500))
    empty = DownloadBatchCreate(**_batch_payload(0))
    assert len(maximum.episodes) == 500
    assert empty.episodes == []


async def test_delete_download_file_io_uses_worker_thread(tmp_path, monkeypatch):
    media_path = tmp_path / "video.m3u8"
    media_path.write_text("#EXTM3U", encoding="utf-8")
    ts_dir = tmp_path / ".ts_7"
    ts_dir.mkdir()
    (ts_dir / "segment.ts").write_bytes(b"segment")

    task = SimpleNamespace(id=7, file_path=str(media_path))

    class FakeSession:
        def __init__(self):
            self.deleted = None
            self.commit_count = 0

        async def get(self, model, task_id):
            assert task_id == 7
            return task

        async def delete(self, value):
            self.deleted = value

        async def commit(self):
            self.commit_count += 1

    db = FakeSession()
    main_thread = threading.get_ident()
    io_threads: list[tuple[str, int]] = []

    for name in ("exists", "is_file", "is_dir", "unlink"):
        original = getattr(downloads_api.Path, name)

        def recording_method(self, *args, __name=name, __original=original, **kwargs):
            io_threads.append((__name, threading.get_ident()))
            return __original(self, *args, **kwargs)

        monkeypatch.setattr(downloads_api.Path, name, recording_method)

    original_rmtree = downloads_api.shutil.rmtree

    def recording_rmtree(path, *args, **kwargs):
        io_threads.append(("rmtree", threading.get_ident()))
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(downloads_api.shutil, "rmtree", recording_rmtree)
    monkeypatch.setattr(downloads_api, "request_stop", lambda task_id: None)
    events = []

    async def capture_event(channel, event):
        events.append((channel, event.type, event.payload))

    monkeypatch.setattr(downloads_api.notify_sender, "send", capture_event)

    response = await downloads_api.delete_download(7, delete_file=True, db=db)

    assert response == {"ok": True, "file_deleted": True, "file_error": None}
    assert db.deleted is task
    assert db.commit_count == 1
    assert not os.path.exists(media_path)
    assert not os.path.exists(ts_dir)
    assert events == [
        ("download_events", "download_status", {"task_id": 7, "status": "deleted"})
    ]
    assert {name for name, _thread_id in io_threads} >= {
        "exists",
        "is_file",
        "is_dir",
        "unlink",
        "rmtree",
    }
    assert io_threads
    assert all(thread_id != main_thread for _name, thread_id in io_threads)


async def test_batch_create_preserves_behavior_with_bounded_db_roundtrips(
    db_session, tmp_path, monkeypatch
):
    db_session.add(Site(id=1, name="站点", base_url="https://site.example.com"))
    await db_session.flush()
    active = DownloadTask(
        title="批量测试",
        episode_index=0,
        episode_name="第 0 集",
        source_site_id=1,
        source_video_id="video-1",
        url="https://media.example.com/0.mp4",
        suffix="mp4",
        file_path=str(tmp_path / "done.mp4"),
        status="done",
        downloaded_bytes=100,
        downloaded_segments=4,
    )
    paused = DownloadTask(
        title="批量测试",
        episode_index=1,
        episode_name="第 1 集",
        source_site_id=1,
        source_video_id="video-1",
        url="https://media.example.com/old-1.mp4",
        suffix="mp4",
        file_path=str(tmp_path / "paused.mp4"),
        status="paused",
        downloaded_bytes=50,
        downloaded_segments=2,
    )
    db_session.add_all([active, paused])
    await db_session.commit()
    active_id = active.id
    paused_id = paused.id

    # 最后一项故意重复第 2 集：原逻辑会跳过刚创建的新任务。
    request = DownloadBatchCreate(
        site_id=1,
        original_id="video-1",
        title="批量测试",
        episodes=[_episode(0), _episode(1), _episode(2), _episode(2)],
    )
    events = []
    commit_calls = []

    async def capture_event(channel, event):
        # 原有通知契约：每任务一个 queued 事件，且仍在 commit 前发送。
        assert not commit_calls
        events.append((channel, event.type, event.payload))

    monkeypatch.setattr(downloads_api.notify_sender, "send", capture_event)
    original_execute = db_session.execute
    original_flush = db_session.flush
    original_commit = db_session.commit
    select_count = 0
    flush_count = 0

    async def counted_execute(statement, *args, **kwargs):
        nonlocal select_count
        if str(statement).lstrip().upper().startswith("SELECT"):
            select_count += 1
        return await original_execute(statement, *args, **kwargs)

    async def counted_flush(*args, **kwargs):
        nonlocal flush_count
        flush_count += 1
        return await original_flush(*args, **kwargs)

    async def counted_commit():
        commit_calls.append(True)
        return await original_commit()

    async def unexpected_refresh(*args, **kwargs):
        raise AssertionError("批量创建不应逐集 refresh")

    monkeypatch.setattr(db_session, "execute", counted_execute)
    monkeypatch.setattr(db_session, "flush", counted_flush)
    monkeypatch.setattr(db_session, "commit", counted_commit)
    monkeypatch.setattr(db_session, "refresh", unexpected_refresh)

    result = await downloads_api._do_create_batch(request, db_session, str(tmp_path))

    assert select_count == 1
    assert flush_count == 1
    assert commit_calls == [True]
    assert result.recreated != [paused_id]
    assert result.created != []
    assert result.skipped == [active_id, result.created[0]]

    tasks = (
        await db_session.execute(
            select(DownloadTask).order_by(
                DownloadTask.episode_index, DownloadTask.created_at
            )
        )
    ).scalars().all()
    assert len(tasks) == 3
    assert paused_id not in {task.id for task in tasks}
    by_episode = {task.episode_index: task for task in tasks}
    assert by_episode[0].status == "done"
    assert by_episode[0].downloaded_bytes == 100
    assert by_episode[0].downloaded_segments == 4
    assert by_episode[1].status == "queued"
    assert by_episode[1].url == "https://media.example.com/1.mp4"
    assert by_episode[2].status == "queued"
    for episode_index in (1, 2):
        assert by_episode[episode_index].downloaded_bytes == 0
        assert by_episode[episode_index].downloaded_segments == 0
        assert by_episode[episode_index].total_bytes is None
        assert by_episode[episode_index].total_segments is None

    assert [event[2]["task_id"] for event in events] == [
        result.recreated[0],
        result.created[0],
    ]
    assert all(event[0] == "download_events" for event in events)
    assert all(event[1] == "download_status" for event in events)
    assert all(event[2]["status"] == "queued" for event in events)
