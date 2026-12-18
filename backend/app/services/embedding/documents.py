"""把 TMDB 元数据和简介整理成 search document。"""

from __future__ import annotations

import re
from typing import Any

from app.constants import (
    EMBEDDING_INTRO_MAX_CHARS,
    EMBEDDING_INTRO_MIN_CHARS,
    EMBEDDING_INTRO_PLACEHOLDERS,
    EMBEDDING_MAX_CAST,
    EMBEDDING_MAX_DIRECTORS,
    EMBEDDING_MAX_GENRES,
    EMBEDDING_MAX_KEYWORDS,
)
from app.services.shared.text_clean import clean_html_text

_STATUS_PLACEHOLDERS = EMBEDDING_INTRO_PLACEHOLDERS
_PLACEHOLDER_RE = re.compile(
    "|".join(
        re.escape(token)
        for token in sorted(_STATUS_PLACEHOLDERS, key=len, reverse=True)
    )
)


def clean_search_intro(raw: str | None) -> str:
    """来源站简介进入向量前的质量过滤。

    非空、非占位、去掉 HTML/占位词后仍有足够正文才保留。不修改数据库；
    只用清洗后的文本生成向量。
    """
    text = clean_html_text(raw) or ""
    if not text:
        return ""
    text = re.sub(r"\s+", " ", text).strip()
    placeholder_hits = sum(1 for _ in _PLACEHOLDER_RE.finditer(text))
    if placeholder_hits >= 2:
        return ""
    if placeholder_hits:
        text = _PLACEHOLDER_RE.sub(" ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < EMBEDDING_INTRO_MIN_CHARS:
            return ""
    if len(text) < EMBEDDING_INTRO_MIN_CHARS:
        return ""
    return text[:EMBEDDING_INTRO_MAX_CHARS]


def _join(values: Any, limit: int) -> str:
    if not values:
        return ""
    return "、".join(str(value).strip() for value in values[:limit] if str(value).strip())


def build_search_document(
    *,
    title: str,
    original_title: str | None,
    year: int | None,
    media_type: str | None,
    genres: list[str] | None,
    keywords: list[str] | None,
    intro: str | None,
    director_names: list[str] | None,
    cast_names: list[str] | None,
) -> str:
    """生成检索文档。字段顺序与评估时的文档保持一致。"""
    title = (title or "").strip()
    original = (original_title or "").strip()
    header_parts = [title]
    if original and original.casefold() != title.casefold():
        header_parts.append(original)
    if year:
        header_parts.append(f"({year})")
    header = " ".join(part for part in header_parts if part)

    media_type_label = "电影" if media_type == "movie" else "剧集"
    parts = [media_type_label]
    genre_text = _join(genres, EMBEDDING_MAX_GENRES)
    if genre_text:
        parts.append(f"类型：{genre_text}")
    keyword_text = _join(keywords, EMBEDDING_MAX_KEYWORDS)
    if keyword_text:
        parts.append(f"关键词：{keyword_text}")
    if intro:
        parts.append(f"简介：{intro.strip()[:EMBEDDING_INTRO_MAX_CHARS]}")
    director_text = _join(director_names, EMBEDDING_MAX_DIRECTORS)
    if director_text:
        parts.append(f"导演：{director_text}")
    cast_text = _join(cast_names, EMBEDDING_MAX_CAST)
    if cast_text:
        parts.append(f"主演：{cast_text}")
    return header + " " + " ".join(parts)
