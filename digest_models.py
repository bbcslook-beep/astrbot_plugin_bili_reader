"""Validated subscription settings shared by the scheduler and dashboard."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SUBSCRIPTION_DEFAULTS: dict[str, Any] = {
    "name": "我的B站日报",
    "enabled": False,
    "keywords": [],
    "targets": [],
    "time": "09:00",
    "timezone": "Asia/Shanghai",
    "weekdays": [1, 2, 3, 4, 5, 6, 7],  # ISO weekdays in the subscription timezone.
    "lookback_days": 3,
    "candidate_limit": 8,
    "max_items": 3,
    "min_score": 70,
    "criteria": "内容具体、有信息量，优先保留能提供新知识或实用方法的视频。",
    "writing_style": "",
    "report_format": "full",
    "include_keywords": [],
    "exclude_keywords": [],
    "allow_asr": False,
    "allow_visual": False,
    "max_video_minutes": 30,
    "dedupe_days": 14,
}


def validate_subscription(
    patch: dict[str, Any], base: dict[str, Any] | None = None
) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise ValueError("订阅配置必须是对象。")
    result = deepcopy(SUBSCRIPTION_DEFAULTS)
    if base:
        result.update({key: value for key, value in base.items() if key in result})
    if "id" in patch:
        identity = patch["id"]
        if not isinstance(identity, str) or (
            identity and not re.fullmatch(r"[0-9a-f]{32}", identity)
        ):
            raise ValueError("订阅编号无效。")
        result["id"] = identity
    elif base and base.get("id"):
        result["id"] = base["id"]
    for key, value in patch.items():
        if key == "id":
            continue
        if key not in SUBSCRIPTION_DEFAULTS:
            raise ValueError(f"未知订阅字段：{key}")
        default = SUBSCRIPTION_DEFAULTS[key]
        if key == "weekdays":
            if (
                not isinstance(value, list)
                or not 1 <= len(value) <= 7
                or any(type(day) is not int or not 1 <= day <= 7 for day in value)
                or len(set(value)) != len(value)
            ):
                raise ValueError("请至少选择一天，周一至周日对应 1 至 7，不能重复。")
            value = sorted(value)
        elif isinstance(default, bool):
            if type(value) is not bool:
                raise ValueError(f"{key} 必须是开关。")
        elif isinstance(default, list):
            bound = 10 if key in {"keywords", "targets"} else 20
            max_length = 250 if key == "targets" else 80
            if not isinstance(value, list) or len(value) > bound:
                raise ValueError(f"{key} 必须是最多{bound}项的列表。")
            if any(not isinstance(item, str) or len(item) > max_length for item in value):
                raise ValueError(f"{key} 中有无效或过长的文本。")
            value = list(dict.fromkeys(item.strip() for item in value if item.strip()))
            if any(any(ord(char) < 32 for char in item) for item in value):
                raise ValueError(f"{key} 中不能包含控制字符。")
        elif isinstance(default, int):
            ranges = {
                "lookback_days": (1, 30),
                "candidate_limit": (1, 30),
                "max_items": (1, 10),
                "min_score": (0, 100),
                "max_video_minutes": (1, 240),
                "dedupe_days": (1, 180),
            }
            low, high = ranges[key]
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{key} 必须是{low}–{high}的整数。")
        elif not isinstance(value, str):
            raise ValueError(f"{key} 必须是文本。")
        else:
            value = value.strip()
            if key == "report_format" and value not in {"full", "brief"}:
                raise ValueError("日报详略必须为 full 或 brief。")
            max_length = {"criteria": 2000, "writing_style": 500}.get(key, 100)
            if len(value) > max_length or (key == "name" and not value):
                raise ValueError(f"{key} 为空或超出长度上限。")
        result[key] = value
    if not result["keywords"]:
        raise ValueError("请至少填写一个搜索关键词。")
    if result["enabled"] and not result["targets"]:
        raise ValueError("启用定时日报前请至少选择一个投递会话。")
    if result["max_items"] > result["candidate_limit"]:
        raise ValueError("推荐条数不能超过候选视频数。")
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", result["time"]):
        raise ValueError("日报时间必须是24小时制HH:MM。")
    try:
        ZoneInfo(result["timezone"])
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise ValueError("时区无效，请使用Asia/Shanghai等标准时区。") from None
    return result
