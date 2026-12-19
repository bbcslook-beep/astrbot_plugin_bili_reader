"""QQ-only shortcuts and optional motion routing without changing the host persona."""

from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict

from .models import ReaderError
from .native_video import native_clip_scope

_MOTION = re.compile(
    r"动作|运镜|连招|先后|舞步|转场|移动轨迹|镜头顺序|怎么跳|如何操作|操作过程|剪辑节奏|原生视频|连续画面|慢动作|先.{1,20}再"
)
_DETAIL = re.compile(
    r"ocr|文字|识字|写着|小字|细节|截图|抽帧|逐帧|看图|字幕里|只看图|"
    r"(?:请勿|禁止|不要|不许|(?<![识分辨告鉴区])别|不准|不必|无需|不用|不需要|(?<!能)不能|不想|不允许|不希望)"
    r"[^，。！？\n]{0,12}(?:视频|片段|原片|短片|mp4|剪辑|上传|发送|外传|提交)|"
    r"(?:视频|片段|原片|短片|mp4|剪辑).{0,5}(?:请勿|禁止|不要|不许|别|不准|不必|无需|不用|不需要|(?<!能)不能)"
    r".{0,4}(?:发|传|提交)|(?:don't|do not|never|no)\s+(?:send|upload|share|video|clips?)",
    re.I,
)


def prefer_clip(info, question, settings):
    """Use only a bounded requested interval or an entire short video in conversation."""
    if not (
        settings.get("native_video_auto")
        and settings.get("native_video_provider_id")
        and settings.get("visual_auto_enabled")
        and settings.get("visual_enabled")
    ):
        return False
    if _DETAIL.search(question) or not (
        _MOTION.search(question) or re.search(r"舞蹈|混剪|卡点|连续动作|跳舞|滑板|体操", info.title)
    ):
        return False
    limit = settings["native_video_max_seconds"]
    try:
        _, _, mode = native_clip_scope(question, info.duration, limit)
    except ReaderError:
        return False
    return mode != "overview" or info.duration <= limit


def prefer_highlight(info, question, settings):
    """Only explicit motion questions may extend a long overview with one MP4."""
    if not (
        settings.get("native_video_highlight")
        and settings.get("native_video_auto")
        and settings.get("native_video_provider_id")
        and settings.get("visual_auto_enabled")
        and settings.get("visual_enabled")
        and settings.get("visual_sampling") == "adaptive"
        and settings.get("visual_source") == "video"
        and info.duration > settings["native_video_max_seconds"]
        and re.search(
            r"动作(?!片)|运镜|连招|舞步|转场|移动轨迹|镜头顺序|怎么跳|操作过程|剪辑节奏|慢动作|连续画面",
            question,
        )
        and not _DETAIL.search(question)
        and not re.search(
            r"不要|不用|别看|只看|不许|禁止|无需|不必|不准|不传|不发|不想|不允许|不希望|勿传",
            question,
        )
    ):
        return False
    try:
        _, _, mode = native_clip_scope(
            question, info.duration, settings["native_video_max_seconds"]
        )
    except ReaderError:
        return False
    return mode == "overview"


def acknowledgement(settings, defaults, position):
    custom = settings.get("ack_messages", "").splitlines()
    choices = custom or defaults
    line = choices[position % len(choices)]
    return line.replace("{name}" if custom else "逆夏夏", settings["ack_name"])


def compare_question(text):
    return bool(
        re.search(
            r"对比|比较|有啥区别|有什么区别|异同|哪个更|哪(?:个|条)好|区别在哪|有什么不同|共同点",
            text,
        )
        and re.search(
            r"(?:这|那|刚才|刚发|前面|最近|上面|前后|之前)(?:的)?(?:两|2|俩)(?:条|部|段|支|片|期|视频|分[Pp])"
            r"|(?:两|2|俩)(?:个|条|部|段|支|期)?(?:视频|片子|分[Pp])"
            r"|(?:前一|上一|上个|上条|前面|刚才|这|那)(?:个|条|部|段)?视频.{0,10}(?:和|跟|与|相比|对比|比较)"
            r"|(?:对比|比较).{0,6}(?:视频|分[Pp])|[Pp]\d+.{0,5}[Pp]\d+",
            text,
        )
    )


class ChatSearch:
    """An explicit, short-lived result list, isolated by conversation and sender."""

    def __init__(self, client):
        self.client = client
        self.results = OrderedDict()
        self.running = {}

    @property
    def busy(self):
        return bool(self.running)

    async def reset(self):
        tasks = list(self.running.values())
        self.results.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def command(self, text, key):
        match = re.fullmatch(r"[/／]?[Bb]站\s*(搜(?:索)?|读|帮助)(?:\s+(.+))?", text.strip())
        if not match:
            return None
        operation, arg = match[1], (match[2] or "").strip()
        if operation == "帮助" or not arg:
            return (
                "用「B站搜 关键词」查找视频，再用「B站读 2」阅读列表第 2 条。结果保留 10 分钟。",
                "",
            )
        if operation == "读":
            last, rows = self.results.get(key, (0, []))
            if time.monotonic() - last > 600 or not rows:
                return "请先用「B站搜 关键词」在当前会话搜索。", ""
            if not re.fullmatch("[1-5]", arg) or int(arg) > len(rows):
                return "请填写搜索结果中的序号。", ""
            return "", rows[int(arg) - 1]["bvid"]
        if len(arg) > 80:
            return "搜索关键词最多 80 字。", ""
        if key in self.running or len(self.running) >= 3:
            return "搜索正在进行，请稍后再试。", ""
        last, _ = self.results.get(key, (float("-inf"), []))
        if time.monotonic() - last < 8:
            return "请稍等几秒再搜索。", ""
        self.results.pop(key, None)
        task = asyncio.create_task(self.client.search_videos(arg, 30, 5, "totalrank"))
        self.running[key] = task
        try:
            rows = await asyncio.wait_for(task, 30)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return "", ""
        except Exception:
            return "暂时无法搜索，请稍后重试。", ""
        finally:
            self.running.pop(key, None)
        rows = [row for row in rows if re.fullmatch(r"BV[A-Za-z0-9]{10}", row.get("bvid", ""))][:5]
        self.results[key] = (time.monotonic(), rows)
        if len(self.results) > 200:
            self.results.popitem(last=False)
        if not rows:
            return "最近 30 天没有找到匹配的视频。", ""
        lines = ["最近 30 天的搜索结果"]
        for index, row in enumerate(rows, 1):
            title = " ".join(str(row.get("title", "")).split())[:64]
            author = " ".join(str(row.get("author", "")).split())[:25]
            lines.append(
                f"{index}. {title} · {author}\nhttps://www.bilibili.com/video/{row['bvid']}"
            )
        lines.append("发送「B站读 1」阅读对应视频，列表保留 10 分钟。")
        return "\n".join(lines), ""
