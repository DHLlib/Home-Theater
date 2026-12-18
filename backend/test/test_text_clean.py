"""HTML 简介清洗测试。"""
from app.services.shared.text_clean import clean_html_text


def test_clean_html_text_strips_tags_and_entities():
    assert (
        clean_html_text("<p>你好&nbsp;世界&nbsp;&#39;测试&#39;</p>")
        == "你好 世界 '测试'"
    )
    assert clean_html_text("<br>第一段<br/>第二段") == "第一段 第二段"
    assert clean_html_text("普通简介") == "普通简介"


def test_clean_html_text_handles_escaped_html_and_scripts():
    assert clean_html_text("&lt;p&gt;转义&lt;/p&gt;说明") == "转义 说明"
    assert (
        clean_html_text("<script>alert('x')</script><!-- c -->正文")
        == "正文"
    )
    assert clean_html_text("   <p> </p>  &nbsp; ") is None
    assert clean_html_text(None) is None


def test_clean_html_text_trims_truncated_fragments():
    assert clean_html_text("正文</span&a") == "正文"
    assert clean_html_text("正文</s") == "正文"
    assert clean_html_text("正文<br") == "正文"
    assert clean_html_text("正文 &am") == "正文"
    assert clean_html_text("正文 &a") == "正文"
    assert clean_html_text("正文 &amp") == "正文 &"
    assert clean_html_text("简介&am;nbs;") == "简介"


def test_clean_html_text_keeps_legitimate_ampersands_and_angle_brackets():
    assert clean_html_text("R&D") == "R&D"
    assert clean_html_text("DemainFilms&BlackBirdFilms") == (
        "DemainFilms&BlackBirdFilms"
    )
    assert clean_html_text("Rae&LarryWilmore;executive") == (
        "Rae&LarryWilmore;executive"
    )
    assert clean_html_text("Blu-ray&DVD;第7卷") == "Blu-ray&DVD;第7卷"
    assert clean_html_text("作品<变鬼>") == "作品<变鬼>"
