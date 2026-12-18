"""资源站富文本简介的纯文本清洗。

资源站的 vod_content/vod_blurb 经常包含 HTML 标签、&nbsp; 等实体，甚至整段
被转义成 &lt;p&gt;……&lt;/p&gt;。入库前统一转成纯文本，避免 API、数据库、
日志和下游客户端继续携带标记。
"""
from __future__ import annotations

import html
import re

_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TAG_RE = re.compile(
    r"</?[A-Za-z][^>]*>|<![^>]*>|<\?[^>]*\?>",
    re.DOTALL,
)
_ENTITY_OR_TAG_RE = re.compile(
    r"</?[A-Za-z][^>]*>|&(?:[A-Za-z][A-Za-z0-9]+|#[0-9]+|#x[0-9A-Fa-f]+);"
)
_WHITESPACE_RE = re.compile(r"\s+")

_MAX_UNESCAPE_PASSES = 4


def clean_html_text(raw: str | None) -> str | None:
    """把 HTML 片段转成单行纯文本；空值/空文本返回 None。

    每轮先解 HTML 实体再去标签，以处理被转义成文本的 HTML；最多迭代 4 轮，
    避免异常输入导致循环。文本内正常的 ``<`` 与文本混排不会被误当作标签。
    """
    if raw is None:
        return None
    text = str(raw)
    if not text.strip():
        return None
    for _ in range(_MAX_UNESCAPE_PASSES):
        updated = html.unescape(text)
        updated = _SCRIPT_STYLE_RE.sub(" ", updated)
        updated = _COMMENT_RE.sub(" ", updated)
        updated = _TAG_RE.sub(" ", updated)
        if updated == text:
            break
        text = updated
        if not _ENTITY_OR_TAG_RE.search(text):
            break
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text or None
