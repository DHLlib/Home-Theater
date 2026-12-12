"""资源站标签清洗：把 vod_tag / vod_class 规范成可用的中文标签。"""

from __future__ import annotations

import re

# 常见「X片」归一到题材名
GENRE_FIX = {
    "动作片": "动作",
    "喜剧片": "喜剧",
    "科幻片": "科幻",
    "爱情片": "爱情",
    "剧情片": "剧情",
    "恐怖片": "恐怖",
    "战争片": "战争",
    "动画片": "动画",
    "奇幻片": "奇幻",
    "冒险片": "冒险",
    "悬疑片": "悬疑",
    "犯罪片": "犯罪",
    "惊悚片": "惊悚",
    "武侠片": "武侠",
    "古装片": "古装",
    "家庭片": "家庭",
    "运动片": "运动",
    "音乐片": "音乐",
    "历史片": "历史",
    "传记片": "传记",
    "歌舞片": "歌舞",
    "西部片": "西部",
    "灾难片": "灾难",
    "同性片": "同性",
}

DROP_PATTERN = re.compile(
    r"^(?:"
    r"\d+"
    r"|HD|BD|TC|TS|4K|1080P|720P|高清|超清|蓝光|国语|粤语|英语|中字|字幕"
    r"|完结|全集|抢先版?|HDTV|DVD|未删减|完整版|免费|在线观看"
    r"|更新至.*|第\d+集|全\d+集"
    r")$",
    re.IGNORECASE,
)

# 这些是站点分类，不是题材标签
DROP_CATEGORIES = {
    "电影",
    "电视剧",
    "动漫",
    "综艺",
    "纪录片",
    "国产剧",
    "港剧",
    "台剧",
    "韩剧",
    "美剧",
    "日剧",
    "泰剧",
    "海外剧",
    "内地剧",
    "大陆剧",
    "香港剧",
    "台湾剧",
    "欧美剧",
    "日韩剧",
    "短剧",
    "微短剧",
    "爽文短",
    "爽文",
    "内地",
    "香港",
    "台湾",
    "韩国",
    "泰国",
    "日本",
    "美国",
    "欧美",
    "英国",
    "法国",
    "印度",
    "中国大陆",
    "中国",
    "大陆",
    "国产",
    "其他",
    "国产动漫",
    "日本动漫",
    "欧美动漫",
    "港台动漫",
    "海外动漫",
    "大陆综艺",
    "港台综艺",
    "日韩综艺",
    "欧美综艺",
}

SPLIT_PATTERN = re.compile(r"[,，、/|;；\s]+")


def clean_tags(*values: str | None, limit: int = 12) -> list[str]:
    """合并多个原始字段，去噪、归一、去重，最多保留 limit 个。"""
    tags: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not value:
            continue
        for part in SPLIT_PATTERN.split(value):
            tag = part.strip().strip("\"'“”‘’")
            if not tag or tag in DROP_CATEGORIES or DROP_PATTERN.match(tag):
                continue
            if len(tag) > 12:
                continue
            tag = GENRE_FIX.get(tag, tag)
            if tag in seen:
                continue
            seen.add(tag)
            tags.append(tag)
            if len(tags) >= limit:
                return tags
    return tags
