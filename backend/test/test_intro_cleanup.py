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
    truncated_tag_row = VideoCache(
        site_id=1,
        original_id="truncated-tag",
        title="截断标签",
        norm_title="截断标签",
        intro="正文</span&a",
    )
    truncated_entity_row = VideoCache(
        site_id=1,
        original_id="truncated-entity",
        title="截断实体",
        norm_title="截断实体",
        intro="正文 &am",
    )
    malformed_entity_row = VideoCache(
        site_id=1,
        original_id="malformed-entity",
        title="畸形实体",
        norm_title="畸形实体",
        intro="简介&am;nbs;",
    )
    legit_amp_row = VideoCache(
        site_id=1,
        original_id="legit-amp",
        title="正常符号",
        norm_title="正常符号",
        intro="R&D",
    )
    db_session.add_all(
        [
            html_row,
            escaped_row,
            plain_row,
            empty_row,
            truncated_tag_row,
            truncated_entity_row,
            malformed_entity_row,
            legit_amp_row,
        ]
    )
    await db_session.commit()

    counts = await count_intro_markup(db_factory=async_session_factory)
    assert counts["video_cache"] == 6

    stats = await clean_stored_intros(
        batch_size=2, db_factory=async_session_factory
    )
    assert stats["video_cache"] == {"processed": 7, "changed": 6}

    await db_session.refresh(html_row)
    await db_session.refresh(escaped_row)
    await db_session.refresh(plain_row)
    await db_session.refresh(empty_row)
    await db_session.refresh(truncated_tag_row)
    await db_session.refresh(truncated_entity_row)
    await db_session.refresh(malformed_entity_row)
    await db_session.refresh(legit_amp_row)
    assert html_row.intro == "你好 世界 '测试'"
    assert escaped_row.intro == "转义"
    assert plain_row.intro == "普通简介"
    assert empty_row.intro is None
    assert truncated_tag_row.intro == "正文"
    assert truncated_entity_row.intro == "正文"
    assert malformed_entity_row.intro == "简介"
    assert legit_amp_row.intro == "R&D"

    counts_after = await count_intro_markup(db_factory=async_session_factory)
    assert counts_after["video_cache"] == 0
