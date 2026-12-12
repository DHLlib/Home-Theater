"""TMDB 匹配用的标题清洗与打分。

纯函数，不碰网络和数据库，便于单测。这里的规则只服务“后台补全”，
不参与聚合去重（聚合键必须保守，见 docs 讨论）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

# 标题尾部/括号里的噪声标记；出现这些词时可以整段丢掉
JUNK_TOKENS = (
    "国语", "粤语", "普通话", "中字", "中文字幕", "双语", "无字", "原声",
    "hd", "bd", "4k", "1080p", "720p", "高清", "超清", "蓝光", "dvd",
    "tc", "hdtv", "web", "完结", "全集", "抢先版", "枪版",
    "影视解说", "电影解说", "解说", "预告片", "预告", "花絮", "彩蛋",
    "速看", "混剪", "自压", "无删减", "完整版",
)

# 发布版本后缀：整段丢掉，避免「加长彩蛋版」把片名拖偏
EDITION_RE = re.compile(
    r"(?:加长彩蛋版|加长版|彩蛋版|导演剪辑版|未删减版|完整版|"
    r"国配版|国语版|粤语版|原声版|中字版|高清版|蓝光版|"
    r"重制版|修复版|纪念版|加长|彩蛋)\s*$",
    re.IGNORECASE,
)
FULL_BRACKET_RE = re.compile(r"^[\(（\[【](.{1,80})[\)）\]】]$")

# 括号里只放元数据（年份/地区/上下部/语言/画质）时，整个括号可以丢
BRACKET_META_RE = re.compile(
    r"^(?:"
    r"(?:19|20)\d{2}\s*年?|"
    r"(?:韩版|日版|美版|港版|台版|泰版|英版|法版|印版|俄版|"
    r"国产|大陆|香港|台湾|韩国|日本|美国|英国|法国)|"
    r"(?:上|下|上集|下集|上篇|下篇|前篇|后篇)|"
    r"第\s*[0-9一二三四五六七八九十]+\s*[季部]|"
    r"(?:国语|粤语|原声|中字|双语|英语|日语|韩语|中英|"
    r"HD|BD|4K|1080P|720P|高清|超清|蓝光|"
    r"完整版|未删减|加长版|彩蛋版|导演剪辑版|重制版|修复版)"
    r")$",
    re.IGNORECASE,
)
PART_RE = re.compile(
    r"[\(（]\s*(上|下|上集|下集|上篇|下篇|前篇|后篇|"
    r"第\s*[0-9一二三四五六七八九十]+\s*[季部])\s*[\)）]"
    r"|(第\s*[0-9一二三四五六七八九十]+\s*[季部])"
)
CN_DIGITS = "零一二三四五六七八九"

# 模糊兜底阈值：只在前面的精确/别名匹配都失败后使用
FUZZY_MIN_SIMILARITY = 0.45
FUZZY_MIN_SIMILARITY_YEAR_DRIFT = 0.65
FUZZY_MIN_SIMILARITY_NO_YEAR = 0.90
FUZZY_MIN_SIMILARITY_UNCONTAINED = 0.85
FUZZY_MIN_CONFIDENCE = 0.55
PART_DIGITS_RE = re.compile(r"第\s*\d+\s*[季部]")
DIGITS_RE = re.compile(r"\d+")

# 解说、预告、花絮是独立视频，不是原片，不能拿去和 TMDB 正片匹配
NON_WORK_TITLE_PATTERN = (
    r"影视解说|电影解说|预告片|花絮|速看|混剪|"
    r"[【\[\(（]解说[】\]\)）]|解说\s*$"
)
NON_WORK_TITLE_RE = re.compile(NON_WORK_TITLE_PATTERN)


def is_non_work_title(title: str) -> bool:
    return bool(NON_WORK_TITLE_RE.search(title or ""))

BRACKET_RE = re.compile(r"[\(（\[【]([^\)）\]】]{1,24})[\)）\]】]")
EXPLAIN_RE = re.compile(r"[\[\(【（]?\s*(影视解说|电影解说|解说|预告片|花絮|速看)\s*[\]\)】）]?")
EPISODE_RE = re.compile(r"(?:更新至|第)\s*\d+\s*(?:集|话|期)|全\s*\d+\s*集")
TAIL_RE = re.compile(r"(?:" + "|".join(JUNK_TOKENS) + r")\s*$", re.IGNORECASE)
# 只用于生成“搜索用”变体，绝不用于聚合去重：第二季和第一季是两部不同的剧
SEASON_RE = re.compile(r"\s*第\s*[0-9一二三四五六七八九十]+\s*[季部]\s*$")
REGION_PREFIX_RE = re.compile(r"^(?:日版|泰版|美版|韩版|港版|台版|新版|国产)\s*")
YEAR_TAIL_RE = re.compile(r"\s*(?:19|20)\d{2}\s*$")

SEP = " -_·:：,，.。|/\\"


@dataclass(frozen=True)
class Query:
    """搜索词 + 是否来自“第N季/第N部”标题。

    季数条目的本地年份通常是“这一季”的年份，而 TMDB 的剧集年份是整部剧
    首播年；带 season 标记的查询在打分时会放宽年份约束。
    """

    text: str
    season: bool = False


def clean_title(raw: str) -> str:
    """去掉画质/语言/解说/集数噪声，保留片名主体。"""
    s = (raw or "").strip()
    if not s:
        return ""
    # 【整部片名】这种包法先脱壳，不能因为里面出现「彩蛋」就把整段丢掉
    full = FULL_BRACKET_RE.match(s)
    if full:
        s = full.group(1).strip()

    def _drop_junk_bracket(match: re.Match[str]) -> str:
        inner = match.group(1).casefold()
        if (
            any(tok in inner for tok in JUNK_TOKENS)
            or EDITION_RE.search(inner)
            or BRACKET_META_RE.fullmatch(inner)
        ):
            return " "
        return match.group(0)

    s = BRACKET_RE.sub(_drop_junk_bracket, s)
    s = EXPLAIN_RE.sub(" ", s)
    s = EPISODE_RE.sub(" ", s)
    previous = None
    while previous != s:
        previous = s
        s = EDITION_RE.sub("", s.strip())
        s = TAIL_RE.sub("", s.strip())
    return s.strip(SEP).strip()


def _extract_part(raw: str) -> str:
    match = PART_RE.search(raw or "")
    if not match:
        return ""
    return re.sub(r"\s+", "", match.group(1) or match.group(2) or "")


def _cn_part(part: str) -> str:
    match = re.fullmatch(r"第(\d+)([季部])", part)
    if not match:
        return ""
    number = int(match.group(1))
    if number >= len(CN_DIGITS):
        return ""
    return f"第{CN_DIGITS[number]}{match.group(2)}"


def _script_variants(base: str) -> list[str]:
    """中英混排时拆成纯中文、纯英文两个查询。"""
    if not re.search(r"[\u4e00-\u9fff]", base):
        return []
    if not re.search(r"[A-Za-z]{3,}", base):
        return []
    latin = " ".join(re.findall(r"[A-Za-z][A-Za-z0-9'&.\-]*", base)).strip()
    cjk = re.sub(r"[A-Za-z][A-Za-z0-9'&.\-]*", " ", base)
    cjk = re.sub(r"\s+", " ", cjk).strip().strip(SEP)
    variants: list[str] = []
    if len(cjk) >= 2:
        variants.append(cjk)
    if len(latin) >= 3:
        variants.append(latin)
    return variants


def query_variants(raw: str) -> list[str]:
    """生成搜索变体：主标题 → 分部 → 去季/部 → 去冒号副标题 → 中英拆分 → 去地区/年份。"""
    base = clean_title(raw)
    if not base:
        return []
    out: list[str] = [base]

    part = _extract_part(raw)
    if part and not base.endswith(part):
        for candidate in (
            f"{base} {part}",
            f"{base}（{part}）",
            f"{base}{part}",
        ):
            if candidate not in out:
                out.append(candidate)
        cn_part = _cn_part(part)
        if cn_part:
            for candidate in (f"{base} {cn_part}", f"{base}（{cn_part}）"):
                if candidate not in out:
                    out.append(candidate)

    stripped = SEASON_RE.sub("", base).strip()
    if stripped and stripped not in out:
        out.append(stripped)
    for item in list(out):
        for sep in ("：", ":"):
            if sep not in item:
                continue
            prefix = item.split(sep, 1)[0].strip()
            if len(prefix) >= 2 and prefix not in out:
                out.append(prefix)
    for item in list(out):
        for variant in _script_variants(item):
            if variant not in out:
                out.append(variant)
        for sep in ("|", "｜", "/", "／"):
            if sep not in item:
                continue
            for piece in item.split(sep):
                piece = piece.strip()
                if len(piece) >= 2 and piece not in out:
                    out.append(piece)
    for item in list(out):
        prefixed = REGION_PREFIX_RE.sub("", item).strip()
        if prefixed and prefixed not in out:
            out.append(prefixed)
        no_year = YEAR_TAIL_RE.sub("", item).strip()
        if no_year and no_year not in out:
            out.append(no_year)
    return out


def normalize(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").casefold())


def candidate_titles(item: dict) -> list[str]:
    names = {
        item.get("title"), item.get("original_title"),
        item.get("name"), item.get("original_name"),
    }
    return [name for name in names if name]


def candidate_year(item: dict) -> int | None:
    raw = item.get("release_date") or item.get("first_air_date") or ""
    return int(raw[:4]) if raw[:4].isdigit() else None


@dataclass(frozen=True)
class Candidate:
    item: dict
    media_type: str
    rank: int
    confidence: float
    similarity: float
    year: int | None


def score_candidate(
    item: dict, media_type: str, rank: int, query_norm: str, year: int | None
) -> Candidate:
    titles = candidate_titles(item)
    similarity = 0.0
    for name in titles:
        similarity = max(
            similarity, SequenceMatcher(None, query_norm, normalize(name)).ratio()
        )
    item_year = candidate_year(item)
    if year is not None and item_year is not None:
        delta = abs(year - item_year)
        year_score = 1.0 if delta == 0 else 0.6 if delta == 1 else 0.1
    else:
        year_score = 0.35
    rank_score = 1.0 if rank == 0 else 0.7 if rank == 1 else 0.45
    confidence = 0.45 * similarity + 0.40 * year_score + 0.15 * rank_score
    return Candidate(
        item=item,
        media_type=media_type,
        rank=rank,
        confidence=round(confidence, 3),
        similarity=round(similarity, 3),
        year=item_year,
    )


def pick_best(candidates: list[Candidate]) -> Candidate | None:
    if not candidates:
        return None
    return max(candidates, key=lambda c: (c.confidence, c.similarity))


def acceptance(
    candidate: Candidate, year: int | None, *, season: bool = False
) -> tuple[bool, bool]:
    """返回 (直接接受, 需要别名校验)。

    别名校验针对“TMDB 搜索已经用别名命中、但返回标题与查询不同”的情况
    （例：自由广场 → 方形）。只有排名第一且年份完全一致才值得多花一次请求。

    season=True 时（标题带 第N季/第N部），剧集年份按首播年算，与本地季年份
    天然不一致，因此只要求标题接近或走别名校验。
    """
    if season and candidate.media_type == "tv" and candidate.rank == 0:
        if candidate.similarity >= 0.85:
            return True, False
        return False, True

    if year is None or candidate.year is None:
        return (candidate.rank == 0 and candidate.similarity >= 0.90), False
    if candidate.year == year:
        if candidate.similarity >= 0.55 and candidate.confidence >= 0.72:
            return True, False
        if candidate.rank == 0:
            return False, True
        return False, False
    # 年份不同：只有标题几乎完全一致才接受（容忍源站年份写错一年）
    return (
        candidate.rank == 0
        and candidate.similarity >= 0.90
        and candidate.confidence >= 0.80
    ), False


def _standalone_digits(text: str) -> set[str]:
    cleaned = PART_DIGITS_RE.sub("", text or "")
    return set(DIGITS_RE.findall(cleaned))


def fuzzy_acceptance(candidate: Candidate, year: int | None, query: str) -> bool:
    """低相似度兜底：排名第一、年份接近、序号一致，才允许模糊命中。

    序号校验用于区分续集：查询里的「4」不能匹配到候选里的「3」；
    「第2部/第二季」这种分部数字不算序号，先剔除再比较。
    """
    if candidate.rank != 0:
        return False
    query_norm = normalize(query)
    if len(query_norm) < 4:
        return False
    best_title = ""
    best_similarity = 0.0
    for title in candidate_titles(candidate.item):
        similarity = SequenceMatcher(
            None, query_norm, normalize(title)
        ).ratio()
        if similarity > best_similarity:
            best_similarity = similarity
            best_title = title
    if not best_title or best_similarity < FUZZY_MIN_SIMILARITY:
        return False
    query_digits = _standalone_digits(query)
    title_digits = _standalone_digits(best_title)
    if query_digits != title_digits and (query_digits or title_digits):
        return False
    title_norm = normalize(best_title)
    shorter = min(len(query_norm), len(title_norm))
    contained = shorter >= 3 and (
        query_norm in title_norm or title_norm in query_norm
    )
    if contained:
        min_similarity = FUZZY_MIN_SIMILARITY
    else:
        min_similarity = FUZZY_MIN_SIMILARITY_UNCONTAINED
    if best_similarity < min_similarity:
        return False
    if year is None or candidate.year is None:
        return best_similarity >= FUZZY_MIN_SIMILARITY_NO_YEAR
    delta = abs(year - candidate.year)
    if delta == 0:
        return best_similarity >= min_similarity
    if delta == 1:
        return best_similarity >= (
            FUZZY_MIN_SIMILARITY_YEAR_DRIFT
            if contained
            else FUZZY_MIN_SIMILARITY_UNCONTAINED
        )
    return False


def matches_alias(titles: list[str], query: str) -> bool:
    """别名列表里是否有与查询等价的标题（归一化后相等或包含）。"""
    query_norm = normalize(query)
    if len(query_norm) < 3:
        return False
    for title in titles:
        title_norm = normalize(title)
        if not title_norm:
            continue
        if title_norm == query_norm:
            return True
        shorter = min(len(title_norm), len(query_norm))
        longer = max(len(title_norm), len(query_norm))
        if shorter >= 4 and longer - shorter <= 6 and (
            query_norm in title_norm or title_norm in query_norm
        ):
            return True
    return False


def build_queries(titles: list[str], limit: int) -> list[Query]:
    """把多个来源标题展开成去重后的搜索词列表（带季数标记）。"""
    queries: list[Query] = []
    index: dict[str, int] = {}
    for title in titles:
        season = bool(SEASON_RE.search(clean_title(title)))
        for variant in query_variants(title):
            position = index.get(variant)
            if position is not None:
                if season and not queries[position].season:
                    queries[position] = Query(variant, True)
                continue
            if len(queries) >= limit:
                return queries
            index[variant] = len(queries)
            queries.append(Query(variant, season))
    return queries
