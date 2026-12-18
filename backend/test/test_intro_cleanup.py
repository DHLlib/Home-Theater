"""历史 intro HTML 一次性清洗服务测试。"""
from app.models import Site, VideoCache
from conftest import async_session_factory
from scripts.clean_intro_html import clean_stored_intros, count_intro_markup


async def test_clean_stored_intros_removes_tags_and_updates_only_markup(db_session):
    db_session.add(Site(id=1, name="intro-site", base_url="https://intro.test"))
    html_row = VideoCache(
        site_id=1,
        original_id="html",
        title="HTML 简介",
        norm_title="HTML 简介",
        intro="<p>你好&nbsp;世界&nbsp;&#39;测试&#39;</p>",
    )
    escaped_row = VideoCache(
        site_id=1,
        original_id="escaped",
        title="转义 HTML",
        norm_title="转义 HTML",
        intro="&lt;p&gt;转义&lt;/p&gt;",
    )
    plain_row = VideoCache(
        site_id=1,
        original_id="plain",
        title="纯文本",
        norm_title="纯文本",
        intro="普通简介",
    )
    empty_row = VideoCache(
        site_id=1,
        original_id="empty",
        title="空简介",
        norm_title="空简介",
        intro="<p>&nbsp;</p>",
    )
    db_session.add_all([html_row, escaped_row, plain_row, empty_row])
    await db_session.commit()

    counts = await count_intro_markup(db_factory=async_session_factory)
    assert counts["video_cache"] == 3

    stats = await clean_stored_intros(
        batch_size=2, db_factory=async_session_factory
    )
    assert stats["video_cache"] == {"processed": 3, "changed": 3}

    await db_session.refresh(html_row)
    await db_session.refresh(escaped_row)
    await db_session.refresh(plain_row)
    await db_session.refresh(empty_row)
    assert html_row.intro == "你好 世界 '测试'"
    assert escaped_row.intro == "转义"
    assert plain_row.intro == "普通简介"
    assert empty_row.intro is None

    counts_after = await count_intro_markup(db_factory=async_session_factory)
    assert counts_after["video_cache"] == 0
