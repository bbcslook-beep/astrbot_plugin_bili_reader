"""Derive one reader's current preferences from one memory scope, without retaining a second copy."""

from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict
from typing import NamedTuple

_HALF_LIFE = 30 * 86400
_MAX_TERMS = 18
# Treat each source field independently. Never learn the tail of a stripped URL or contact.
_UNSAFE = re.compile(
    r"@|://|www\.|b23\.tv|(?:[a-z0-9-]+\.)+(?:com|cn|net|org|tv|io|me|xyz|invalid|"
    r"co|site|dev|link|vip|cc|tech|test|app|top|info|blog|ai|cloud)(?![a-z])"
    r"|(?:\d[\s()._-]*){5}|BV[a-z0-9]{10}|(?<![a-z])(?:QQ|UID|WX|VX)(?![a-z])"
    r"|微信|加群|群号|电话|邮箱|联系|加微|加V|wxid|wechat|\[CQ:|[<>]"
    r"|[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ud800-\udfff]",
    re.I,
)
_NOISE = set(
    "视频 分享 一起 一个 今天 这期 本期 大家 你们 我们 作者 测试 开始 内容 系列 合集 作品 "
    "喜欢 感谢 关注 点赞 投币 收藏 三连 弹幕 评论 下集 上集 朋友 最新 一下 自己 更多 原创 "
    "实测 真的 终于 就是 这里 知道 直接 精彩 未知 暂无 没有 其他 生活记录 哔哩哔哩 "
    "教程 教学 评测 入门 公开课 上篇 下篇 学习 课程 第一 这条 这个 来看 主页 "
    "and the for with how from this video part bilibili to of in on is at".split()
)
_BREAK = re.compile(
    r"什么|怎么|如何|为什么|可以|你知道吗|到底|入门|讲解|科普|教程|教学|揭秘|解析|实战|详解|"
    r"一分钟|分钟|带你|一起看|看看|体验|完整|第一期|合集|视频|分享|系列|上集|下集|"
    r"看完|我们|大家|今天|喜欢|你就|知道|本期|这期|关注|点赞|收藏|投币|三连|[的与了是吗]"
)
_HAN = re.compile(r"[\u3400-\u9fff]{2,}")
_LATIN = re.compile(r"[a-z](?:\+\+|#)|[a-z][a-z0-9]+(?:[.-][a-z0-9]+)*|[0-9]{1,2}[a-z]+", re.I)


def _text(value, limit):
    if not isinstance(value, str) or len(value) > limit:
        return ""
    value = unicodedata.normalize("NFKC", value)
    if len(value) > limit or _UNSAFE.search(value):
        return ""
    return " ".join(value.split())


def normalize_seeds(value: str) -> str:
    """Return one topic per line, retaining the first spelling of equivalent labels."""
    if not isinstance(value, str) or len(value) > 1000:
        raise ValueError("请填写最多 10 个兴趣词。")
    labels = {}
    for raw in re.split(r"[\r\n,，、]", value):
        if not raw.strip():
            continue
        label = _text(raw.strip(), 24)
        if not label or not any(c.isalpha() for c in label):
            raise ValueError("兴趣词须为 1 至 24 字的文字，请移除链接、联系方式或纯数字。")
        labels.setdefault(label.casefold(), label)
    if len(labels) > 10:
        raise ValueError("最多填写 10 个不同的兴趣词。")
    return "\n".join(labels.values())


def _useful(label):
    return (
        2 <= len(label) <= 24
        and label.casefold() not in _NOISE
        and not re.fullmatch(r"(?:第?[一二三四五六七八九十百零\d]+[期集课部章]?|p\d+)", label, re.I)
        and any(c.isalpha() for c in label)
    )


class _Part(NamedTuple):
    video: str
    weight: float
    topic_weight: float
    title: str
    author: str
    topics: tuple[str, ...]


def _part(row, now):
    video = str(row.get("key") or row.get("bvid") or "").partition(":")[0]
    updated = row.get("updated_at", now)
    if not video or not isinstance(updated, (int, float)) or not math.isfinite(updated):
        return None
    written = row.get("written_at") or updated
    if not isinstance(written, (int, float)) or not math.isfinite(written):
        written = updated
    topics = row.get("topics")
    topics = topics[:5] if isinstance(topics, list) else []
    title = _text(row.get("title"), 256)[:128] + "\n" + _text(row.get("part_title"), 160)[:80]
    return _Part(
        video,
        0.5 ** (max(0, now - updated) / _HALF_LIFE),
        0.5 ** (max(0, now - written) / _HALF_LIFE),
        title,
        _text(row.get("author"), 24),
        tuple(label for t in topics if _useful(label := _text(t, 24))),
    )


def _vote(votes, video, strength):
    votes[video] = max(votes.get(video, 0), strength)


def _phrases(parts):
    """Keep the longest repeated phrases with the same set of supporting BV IDs."""
    runs = [(run, p) for p in parts for run in _HAN.findall(_BREAK.sub(" ", p.title))]
    previous, phrases = {}, {}
    # Extend only a prefix seen in two different videos. The lookahead at length
    # 11 also discards arbitrary fragments of longer repeated boilerplate.
    for size in range(2, 12):
        supports = defaultdict(dict)
        for run, part in runs:
            for i in range(len(run) - size + 1):
                term = run[i : i + size]
                if size == 2 or term[:-1] in previous:
                    _vote(supports[term], part.video, 0.55 * part.weight)
        shared = {term: votes for term, votes in supports.items() if len(votes) > 1}
        if not shared:
            break
        for term, votes in shared.items():
            for sub in (term[1:], term[:-1]):
                if sub in previous and len(previous[sub]) == len(votes):
                    phrases.pop(sub, None)
        if size <= 10:
            phrases.update(shared)
        previous = shared
    return phrases


def profile(videos, seeds: str, *, now: float) -> list[dict]:
    """Recompute from live memory. Removing a video removes its influence immediately."""
    parts = [p for row in videos if (p := _part(row, now))]
    names = {s.casefold(): s for s in normalize_seeds(seeds).splitlines()}
    pinned = set(names)
    topics = defaultdict(set)
    evidence = defaultdict(dict)
    # Cap direct recommendations per BV even for a multi-part course with many notes.
    for part in sorted(parts, key=lambda p: (-p.topic_weight, p.video, p.topics)):
        for label in part.topics:
            key = label.casefold()
            if len(topics[part.video]) < 3 or key in pinned:
                topics[part.video].add(key)
                names.setdefault(key, label)
                _vote(evidence[key], part.video, 2 * part.topic_weight)
    explicit = set(names)
    for part in parts:
        title = part.title.casefold()
        for key in explicit:
            if key in title:
                _vote(evidence[key], part.video, 0.55 * part.weight)
        for word in _LATIN.findall(part.title):
            if _useful(word):
                names.setdefault(word.casefold(), word)
                _vote(evidence[word.casefold()], part.video, 0.55 * part.weight)
        if _useful(part.author):
            key = part.author.casefold()
            names.setdefault(key, part.author)
            _vote(evidence[key], part.video, 0.35 * part.weight)
    for word, votes in _phrases(parts).items():
        if _useful(word):
            names.setdefault(word, word)
            for video, weight in votes.items():
                _vote(evidence[word], video, weight)

    ranked = []
    for key, label in names.items():
        votes = evidence[key]
        if key not in explicit and len(votes) < 2:
            continue
        boost = 8 if key in pinned else 0
        score = boost + 3 * math.log2(1 + math.fsum(votes.values()))
        ranked.append(
            {
                "term": label,
                "score": round(min(12.0, max(1.0, score)), 2),
                "count": len(votes),
                "seed": key in pinned,
            }
        )

    ranked.sort(key=lambda r: (-r["score"], not r["seed"], -r["count"], -len(r["term"]), r["term"]))
    # Reserve room for all manual topics regardless of their relative rank.
    selected = []
    room = _MAX_TERMS - len(pinned)
    for item in ranked:
        if not item["seed"]:
            if not room:
                continue
            room -= 1
        selected.append(item)
    return selected
