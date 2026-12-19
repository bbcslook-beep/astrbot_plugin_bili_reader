"""Validated plugin-owned settings, shared by the dashboard and chat runtime."""

from __future__ import annotations

from typing import Any

from .taste import normalize_seeds

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "group_ids": [],
    "private_enabled": True,
    "trigger_mode": "auto",
    "ack_enabled": True,
    "ack_name": "逆夏夏",
    "ack_messages": "",
    "multi_share": False,
    "chat_search": False,
    "agent_tools": False,
    "memory_enabled": False,
    "interest_enabled": False,
    "interest_seeds": "",
    "impression_enabled": False,
    "impression_daily_limit": 8,
    "memory_days": 90,
    "embedding_provider_id": "",
    "rerank_provider_id": "",
    "chat_guidance": "",
    "chat_provider_id": "",
    "stt_provider_id": "",
    "visual_enabled": True,
    "visual_auto_enabled": True,
    "visual_mode": "direct",
    "visual_layout": "frames",
    "visual_source": "video",
    "visual_sampling": "uniform",
    "native_video_auto": False,
    "native_video_highlight": False,
    "vision_provider_id": "",
    "native_video_provider_id": "",
    "native_video_max_seconds": 15,
    "native_video_fps": 1,
    "native_video_audio": False,
    "visual_frames_per_minute": 4,
    "visual_max_frames": 24,
    "visual_frame_width": 1920,
    "visual_max_video_mb": 128,
    "asr_enabled": True,
    "asr_backend": "astrbot",
    "max_video_minutes": 60,
    "max_audio_mb": 100,
    "chunk_seconds": 180,
    "cache_hours": 168,
    "context_minutes": 120,
    "max_queue": 12,
    "reply_chars": 1800,
    "chunk_chars": 7000,
    "request_timeout": 45,
}


def validate_settings(patch: dict[str, Any], base: dict[str, Any] | None = None) -> dict[str, Any]:
    result = dict(DEFAULTS)
    if base:
        result.update({key: value for key, value in base.items() if key in DEFAULTS})
    adaptive = patch.get("visual_sampling", result["visual_sampling"]) == "adaptive"
    for key, value in patch.items():
        if key not in DEFAULTS:
            raise ValueError(f"未知设置项：{key}")
        if isinstance(DEFAULTS[key], bool):
            if type(value) is not bool:
                raise ValueError(f"{key} 必须是开关")
        elif key == "interest_seeds":
            value = normalize_seeds(value)
        elif key == "group_ids":
            if not isinstance(value, list) or len(value) > 200:
                raise ValueError("群列表必须是数组，最多200个群")
            value = list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))
            if any(not item.isdecimal() or len(item) > 20 for item in value):
                raise ValueError("群号必须是数字")
        elif isinstance(DEFAULTS[key], int):
            bounds = {
                "max_video_minutes": (1, 240),
                "max_audio_mb": (10, 300),
                "chunk_seconds": (30, 600),
                "cache_hours": (1, 720),
                "memory_days": (7, 365),
                "impression_daily_limit": (1, 50),
                "context_minutes": (1, 1440),
                "max_queue": (1, 50),
                "reply_chars": (300, 5000),
                "chunk_chars": (2000, 12000),
                "request_timeout": (10, 180),
                "visual_frames_per_minute": (1, 60 if adaptive else 12),
                "visual_max_frames": (1, 240 if adaptive else 64),
                "visual_frame_width": (320, 1920),
                "visual_max_video_mb": (16, 512),
                "native_video_max_seconds": (5, 30),
                "native_video_fps": (1, 4),
            }
            low, high = bounds[key]
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{key} 必须是 {low}–{high} 的整数")
        elif key in {"ack_messages", "chat_guidance", "ack_name"}:
            maximum = {"ack_name": 32, "ack_messages": 1000, "chat_guidance": 1500}[key]
            if not isinstance(value, str) or len(value) > maximum:
                raise ValueError(f"{key} 最多 {maximum} 个字符")
            value = value.strip()
            if key == "ack_name" and (not value or len(value.splitlines()) != 1):
                raise ValueError("回执称呼需要填写一行文字")
            if key == "ack_messages":
                lines = [line.strip() for line in value.splitlines() if line.strip()]
                if len(lines) > 10 or any(len(line) > 120 for line in lines):
                    raise ValueError("最多设置10句回执，每句最多120字")
                value = "\n".join(lines)
        elif not isinstance(value, str) or len(value) > 200:
            raise ValueError(f"{key} 必须是短文本")
        if key == "trigger_mode" and value not in {"auto", "mention"}:
            raise ValueError("触发方式无效")
        if key == "asr_backend" and value != "astrbot":
            raise ValueError("转写方式无效")
        if key == "visual_mode" and value not in {"direct", "describe"}:
            raise ValueError("画面理解方式无效")
        if key == "visual_layout" and value not in {"frames", "sheet"}:
            raise ValueError("画面提交方式无效")
        if key == "visual_source" and value not in {"video", "storyboard"}:
            raise ValueError("画面来源无效")
        if key == "visual_sampling" and value not in {"uniform", "scene", "adaptive"}:
            raise ValueError("采样方式无效")
        result[key] = value
    if not adaptive:
        # A partial update can switch modes without sending the old larger limits.
        result["visual_frames_per_minute"] = min(result["visual_frames_per_minute"], 12)
        result["visual_max_frames"] = min(result["visual_max_frames"], 64)
    return result
