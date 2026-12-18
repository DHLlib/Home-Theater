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
