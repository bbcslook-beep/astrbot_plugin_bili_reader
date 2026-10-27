"""Validated plugin-owned settings, shared by the dashboard and chat runtime."""

from __future__ import annotations

from typing import Any

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "group_ids": [],
    "private_enabled": True,
    "trigger_mode": "auto",
    "chat_provider_id": "",
    "stt_provider_id": "",
    "visual_enabled": True,
    "visual_auto_enabled": True,
    "visual_mode": "direct",
    "visual_source": "video",
    "vision_provider_id": "",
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
    for key, value in patch.items():
        if key not in DEFAULTS:
            raise ValueError(f"未知设置项：{key}")
        if isinstance(DEFAULTS[key], bool):
            if type(value) is not bool:
                raise ValueError(f"{key} 必须是开关")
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
                "context_minutes": (1, 1440),
                "max_queue": (1, 50),
                "reply_chars": (300, 5000),
                "chunk_chars": (2000, 12000),
                "request_timeout": (10, 180),
                "visual_frames_per_minute": (1, 12),
                "visual_max_frames": (1, 64),
                "visual_frame_width": (320, 1920),
                "visual_max_video_mb": (16, 512),
            }
            low, high = bounds[key]
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{key} 必须是 {low}–{high} 的整数")
        elif not isinstance(value, str) or len(value) > 200:
            raise ValueError(f"{key} 必须是短文本")
        if key == "trigger_mode" and value not in {"auto", "mention"}:
            raise ValueError("触发方式无效")
        if key == "asr_backend" and value != "astrbot":
            raise ValueError("转写方式无效")
        if key == "visual_mode" and value not in {"direct", "describe"}:
            raise ValueError("画面理解方式无效")
        if key == "visual_source" and value not in {"video", "storyboard"}:
            raise ValueError("画面来源无效")
        result[key] = value
    return result
