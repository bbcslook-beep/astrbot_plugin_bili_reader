"""CID-specific video frames, with explicitly marked storyboard fallback.

The storyboard timestamp/index and nearest-tile approach follows the MIT
dsh-bili-scroll bili_frames design. This implementation uses this plugin's
restricted transport and current-P metadata instead of its MCP runtime.
"""

from __future__ import annotations

import asyncio
import base64
import io
import math
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import warnings
from collections import OrderedDict
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from .models import ReaderError, VideoInfo

_MAX_IMAGE_BYTES = 2 * 1024 * 1024
_MAX_PIXELS = 32_000_000
_CACHE_ENTRIES = 24
_CACHE_BYTES = 32 * 1024 * 1024
_PAYLOAD_BYTES = 12 * 1024 * 1024


@dataclass(frozen=True)
class VisualFrame:
    timestamp: float
    image_url: str
    requested_timestamp: float | None = None
    source: str = "storyboard"
    width: int = 0
    height: int = 0
    mime_type: str = ""
    byte_size: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class VisualResult:
    frames: list[VisualFrame] = field(default_factory=list)
    cache_hit: bool = False
    source: str = "storyboard"
    note: str = ""
    sampling: dict = field(default_factory=dict)
    quality: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def sampling_plan(
    question: str, duration: float, maximum: int, *, frames_per_minute: int | None = None
) -> tuple[list[float], dict]:
    """Plan the requested scope; a per-call cap reduces density over the whole scope."""
    if not math.isfinite(duration) or duration <= 0:
        raise ReaderError("visual_duration", "无法确认当前分P时长，暂时不能抽帧。")
    if type(maximum) is not int or not 1 <= maximum <= 64:
        raise ReaderError("visual_limit", "单次画面总上限必须是1至64帧。")
    if frames_per_minute is not None and (
        type(frames_per_minute) is not int or not 1 <= frames_per_minute <= 12
    ):
        raise ReaderError("visual_limit", "每分钟目标采样数量必须是1至12帧。")
    text = str(question)[:4000]
    tokens = []
    masked = list(text)

    def append_token(match, value):
        tokens.append((match.start(), match.end(), value))

    for match in re.finditer(
        r"(?<![\d:])(-?)(?:(\d{1,2}):)?(\d{1,3}):(\d{2}(?:\.\d{1,3})?)(?![\d:])", text
    ):
        sign, hours, minutes, seconds = match.groups()
        if float(seconds) >= 60 or (hours and int(minutes) >= 60):
            raise ReaderError("visual_time", "画面时间格式无效，请使用时:分:秒。")
        value = int(hours or 0) * 3600 + int(minutes) * 60 + float(seconds)
        append_token(match, -value if sign else value)
        masked[match.start() : match.end()] = " " * (match.end() - match.start())
    remainder = "".join(masked)
    for match in re.finditer(
        r"(?<![\d.])(-?\d+(?:\.\d+)?)\s*分(?:钟)?(?:\s*(\d+(?:\.\d+)?)\s*秒)?", remainder
    ):
        sign = -1 if match[1].startswith("-") else 1
        append_token(match, float(match[1]) * 60 + sign * float(match[2] or 0))
        masked[match.start() : match.end()] = " " * (match.end() - match.start())
    remainder = "".join(masked)
    for match in re.finditer(
        r"(?<![\d.])(-?\d+(?:\.\d+)?)\s*(?:秒|seconds?\b|s\b)", remainder, re.IGNORECASE
    ):
        append_token(match, float(match[1]))
    tokens.sort()
    for index, (start, end, value) in enumerate(tokens):
        if index and text[start] == "-" and not text[tokens[index - 1][1] : start].strip():
            # Normalize after every format has been scanned, including 30秒-01:30.
            tokens[index] = (start + 1, end, abs(value))
    times = [item[2] for item in tokens]
    if any(not math.isfinite(value) or value < 0 or value > duration for value in times):
        raise ReaderError("visual_time", "请求的画面时间超出了当前分P范围。")
    ranges = [
        (left[2], right[2])
        for left, right in zip(tokens, tokens[1:], strict=False)
        if re.fullmatch(r"\s*(?:-|–|—|~|～|到|至)\s*", text[left[1] : right[0]])
    ]
    start, end, mode = 0.0, float(duration), "overview"
    if ranges:
        if len(ranges) != 1 or len(tokens) != 2:
            raise ReaderError("visual_range", "一次请指定一个连续画面时间范围。")
        start, end = ranges[0]
        if start >= end:
            raise ReaderError("visual_range", "画面时间范围的起点必须早于终点。")
        mode = "range"
    elif times:
        if any(value >= duration for value in times):
            raise ReaderError("visual_time", "请求的画面时间超出了当前分P范围。")
        requested = sorted(set(times))
        start, end, mode = min(requested), max(requested), "timestamps"
        if len(requested) == 1 and re.search(r"附近|前后|around|near", text, re.IGNORECASE):
            point = requested[0]
            requested = [point] + [
                value for value in (point - 1, point + 1) if 0 <= value < duration
            ]
            start, end = min(requested), max(requested)
        wanted = len(requested)
        chosen = requested[:maximum]
        rounded = [round(value, 3) for value in chosen]
        if len(set(rounded)) == len(chosen) and all(
            0 <= actual < duration and (actual > 0 or original == 0)
            for original, actual in zip(chosen, rounded, strict=True)
        ):
            planned = sorted(rounded)
        else:
            # Millisecond formatting must not move a valid tiny timestamp to zero,
            # over the part boundary, or merge distinct explicit requests.
            planned = sorted(chosen)
    if mode != "timestamps":
        wanted = (
            max(1, math.ceil((end - start) / 60 * frames_per_minute))
            if frames_per_minute
            else maximum
        )
        count = min(wanted, maximum)
        raw_points = [start + (end - start) * (index + 1) / (count + 1) for index in range(count)]
        rounded = [round(value, 3) for value in raw_points]
        if len(set(rounded)) == count and all(start < value < end for value in rounded):
            planned = rounded
        else:
            planned = sorted({value for value in raw_points if start <= value < end}) or [start]
    return planned, {
        "mode": mode,
        "requested_density": frames_per_minute,
        "scope_start": start,
        "scope_end": end,
        "wanted_count": wanted,
        "planned_count": len(planned),
        "actual_count": 0,
        "limit_applied": wanted > len(planned),
        "effective_frames_per_minute": None,
        "payload_limited": False,
    }


def frame_plan(
    question: str, duration: float, maximum: int, *, frames_per_minute: int | None = None
) -> list[float]:
    """Retain legacy fixed-count calls; capture always supplies a density."""
    return sampling_plan(question, duration, maximum, frames_per_minute=frames_per_minute)[0]


def _append_frame(frames: list[VisualFrame], frame: VisualFrame) -> bool:
    """Keep a bounded payload and temporal coverage instead of discarding the tail."""
    frames.append(frame)
    limited = False
    while sum(len(item.image_url) for item in frames) > _PAYLOAD_BYTES:
        limited = True
        if len(frames) == 1:
            raise ReaderError("visual_payload", "单帧画面超过本轮图片总大小上限。")
        candidates = range(1, len(frames) - 1) if len(frames) > 2 else range(len(frames))
        index = min(
            candidates,
            key=lambda index: (
                (
                    frames[min(index + 1, len(frames) - 1)].timestamp
                    - frames[max(0, index - 1)].timestamp
                )
                / max(1, len(frames[index].image_url))
            ),
        )
        frames.pop(index)
    return limited


def snapshot_entries(data: dict, duration: float) -> list[tuple[float, int]]:
    """Keep tile indices intact and distinguish second/millisecond index variants."""
    raw = data.get("index")
    if not isinstance(raw, list) or len(raw) > 20000:
        return []
    parsed = []
    for index, item in enumerate(raw):
        value = item.get("timestamp") if isinstance(item, dict) else item
        try:
            value = float(value)
        except (ValueError, TypeError):
            continue
        if math.isfinite(value) and value >= 0:
            parsed.append((value, index))
    scale = 1000 if parsed and max(item[0] for item in parsed) > duration * 1.5 else 1
    return [(value / scale, index) for value, index in parsed if value / scale <= duration]


class VisualService:
    def __init__(self, data_dir: Path, client: Any, logger: Any = None):
        self.data_dir = Path(data_dir)
        self.client = client
        self.logger = logger
        self._lock = asyncio.Lock()
        self._closed = False
        self._tasks: set[asyncio.Task] = set()
        self._processes: set[asyncio.subprocess.Process] = set()
        self._cache: OrderedDict[tuple, tuple[float, VisualResult, int]] = OrderedDict()
        self._generation = 0

    @property
    def busy(self) -> bool:
        return bool(self._tasks)

    def clear_cache(self) -> None:
        self._cache.clear()
        self._generation += 1

    @staticmethod
    async def _stop_process(process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            with suppress(ProcessLookupError, OSError):
                process.kill()
        with suppress(ProcessLookupError, OSError):
            await process.communicate()

    async def aclose(self) -> None:
        self._closed = True
        self.clear_cache()
        tasks = [task for task in self._tasks if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(
            *(self._stop_process(process) for process in tuple(self._processes)),
            return_exceptions=True,
        )

    def _cached(self, key: tuple, ttl: float) -> VisualResult | None:
        now = time.time()
        for cache_key, (created, _, _) in list(self._cache.items()):
            if now - created >= ttl:
                self._cache.pop(cache_key, None)
        entry = self._cache.get(key)
        if not entry:
            return None
        self._cache.move_to_end(key)
        return replace(
            entry[1],
            frames=list(entry[1].frames),
            sampling=dict(entry[1].sampling),
            quality=dict(entry[1].quality),
            cache_hit=True,
        )

    def _remember(self, key: tuple, result: VisualResult, generation: int) -> None:
        size = sum(len(frame.image_url) for frame in result.frames)
        if (
            size > _CACHE_BYTES
            or self._closed
            or generation != self._generation
            or result.quality.get("fallback")
        ):
            return
        self._cache[key] = (
            time.time(),
            replace(
                result,
                frames=list(result.frames),
                sampling=dict(result.sampling),
                quality=dict(result.quality),
            ),
            size,
        )
        self._cache.move_to_end(key)
        while (
            len(self._cache) > _CACHE_ENTRIES
            or sum(item[2] for item in self._cache.values()) > _CACHE_BYTES
        ):
            self._cache.popitem(last=False)

    async def capture(self, info: VideoInfo, question: str, settings: dict) -> VisualResult:
        if len(self._tasks) >= settings.get("max_queue", 12):
            raise ReaderError("visual_queue_full", "画面读取队列已满，请稍后重试。")
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            async with self._lock:
                if self._closed:
                    raise ReaderError("visual_closed", "画面服务已停止，请重新加载插件。")
                if not settings.get("visual_enabled", True):
                    raise ReaderError("visual_disabled", "尚未开启按需看画面。")
                maximum = settings.get("visual_max_frames", 24)
                density = settings.get("visual_frames_per_minute", 4)
                width = settings.get("visual_frame_width", 1920)
                max_mb = settings.get("visual_max_video_mb", 128)
                source = settings.get("visual_source", "video")
                if source not in {"video", "storyboard"}:
                    raise ReaderError("visual_source", "画面来源必须是视频解码或故事板预览。")
                if type(width) is not int or not 320 <= width <= 1920:
                    raise ReaderError("visual_limit", "画面尺寸必须是320至1920。")
                if type(max_mb) is not int or not 16 <= max_mb <= 512:
                    raise ReaderError("visual_limit", "画面视频下载上限必须是16至512MB。")
                if info.duration > settings.get("max_video_minutes", 60) * 60:
                    raise ReaderError("visual_too_long", "当前分P超过配置的视频时长上限。")
                plan, sampling = sampling_plan(
                    question, float(info.duration), maximum, frames_per_minute=density
                )
                method_settings = {**settings, "_visual_sampling": sampling}
                key = (
                    2,
                    info.key,
                    tuple(plan),
                    maximum,
                    tuple(sampling.items()),
                    width,
                    source,
                    max_mb,
                )
                cached = self._cached(key, settings.get("cache_hours", 168) * 3600)
                if cached:
                    return cached
                generation = self._generation
                first_error = None
                methods = (
                    (self._video_frames, self._storyboard)
                    if source == "video"
                    else (self._storyboard, self._video_frames)
                )
                result = None
                for method in methods:
                    try:
                        result = await method(info, plan, width, max_mb, method_settings)
                        break
                    except ReaderError as exc:
                        first_error = first_error or exc
                if result is None:
                    raise first_error
                fallback = result.source != source
                if fallback:
                    # Safe, bounded diagnostic; no signed URL, credentials or raw decoder output.
                    reason = first_error.message if first_error else "首选画面来源不可用。"
                    label = (
                        "低分辨率故事板预览" if result.source == "storyboard" else "实际视频解码"
                    )
                    result.note = f"首选来源未完成：{reason}已改用{label}。" + result.note
                result.quality = {
                    "version": 2,
                    "requested_source": source,
                    "actual_source": result.source,
                    "fallback": fallback,
                    "fallback_reason": first_error.code if fallback and first_error else "",
                    "encoding": "lossless_png_or_jpeg95_444",
                    "max_edge": width,
                }
                sampling["actual_count"] = len(result.frames)
                sampling["payload_limited"] = bool(result.sampling.get("payload_limited"))
                sampling["limit_applied"] = sampling["limit_applied"] or sampling["payload_limited"]
                span = sampling["scope_end"] - sampling["scope_start"]
                if sampling["mode"] != "timestamps":
                    sampling["effective_frames_per_minute"] = round(
                        len(result.frames) * 60 / span, 3
                    )
                result.sampling = sampling
                result.note += (
                    f"配置目标每分钟{density}帧；本轮希望{sampling['wanted_count']}帧，"
                    f"单次总上限{maximum}帧，计划{len(plan)}帧，实际返回{len(result.frames)}帧。"
                )
                if sampling["mode"] == "timestamps":
                    result.note += "本轮按明确时间点采样，不按全片时长扩展。"
                else:
                    result.note += (
                        f"覆盖范围{sampling['scope_start']:g}至{sampling['scope_end']:g}秒，"
                        f"实际有效密度约每分钟{sampling['effective_frames_per_minute']:g}帧。"
                    )
                if sampling["payload_limited"]:
                    result.note += "图片总大小受12MiB上限约束，已按时间覆盖缩减。"
                result.note += (
                    "单次上限、故事板重复合并或图片大小限制可能降低实际密度，不是全片逐帧OCR。"
                )
                if self.logger:
                    self.logger.info(
                        "Visual frames: video=%s source=%s fallback=%s reason=%s frames=%s",
                        info.key,
                        result.source,
                        fallback,
                        result.quality["fallback_reason"],
                        [f"{f.width}x{f.height}/{f.byte_size}B" for f in result.frames],
                    )
                self._remember(key, result, generation)
                return result
        finally:
            self._tasks.discard(task)

    @staticmethod
    def _open_image(raw: bytes) -> Image.Image:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                image = Image.open(io.BytesIO(raw))
                if (
                    image.format not in {"JPEG", "PNG", "WEBP"}
                    or image.width * image.height > _MAX_PIXELS
                ):
                    raise ValueError("unexpected image")
                image.load()
                return image
        except (
            UnidentifiedImageError,
            OSError,
            ValueError,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
        ) as exc:
            raise ReaderError("invalid_visual_image", "画面图片无效或尺寸过大。") from exc

    @staticmethod
    def _image_url(image: Image.Image, width: int) -> str:
        with image.convert("RGB") as converted:
            converted.thumbnail((width, width), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            # UI text and sharp edges survive lossless PNG. Photo/noise-heavy frames
            # can be too large; retain pixels/chroma with high-quality JPEG instead.
            converted.save(output, format="PNG")
            mime = "image/png"
            if output.tell() > _MAX_IMAGE_BYTES:
                output = io.BytesIO()
                converted.save(output, format="JPEG", quality=95, subsampling=0)
                mime = "image/jpeg"
        if output.tell() > _MAX_IMAGE_BYTES:
            raise ReaderError(
                "visual_image_too_large", "清晰画面超过单帧2MiB上限，请适当调低画面最长边。"
            )
        return f"data:{mime};base64," + base64.b64encode(output.getvalue()).decode("ascii")

    def _frame(
        self, image: Image.Image, width: int, actual: float, target: float, source: str
    ) -> VisualFrame:
        url = self._image_url(image, width)
        header, encoded = url.split(",", 1)
        raw = base64.b64decode(encoded)
        with Image.open(io.BytesIO(raw)) as output:
            dimensions = output.size
        return VisualFrame(
            round(actual, 3),
            url,
            target,
            source,
            dimensions[0],
            dimensions[1],
            header[5:].split(";", 1)[0],
            len(raw),
        )

    async def _storyboard(
        self, info: VideoInfo, plan: list[float], width: int, _max_mb: int, _settings: dict
    ) -> VisualResult:
        snapshot = await self.client.get_snapshot(info)
        entries = snapshot_entries(snapshot, info.duration)
        if not entries and isinstance(snapshot.get("pvdata"), str) and snapshot["pvdata"]:
            raw = await self.client.download_snapshot_asset(snapshot["pvdata"], 40000)
            if raw and len(raw) % 2 == 0:
                entries = [
                    (float(value), index)
                    for index, value in enumerate(struct.unpack(f">{len(raw) // 2}H", raw))
                    if value <= info.duration
                ]
        sheets = snapshot.get("image")
        if not entries or not isinstance(sheets, list) or not 1 <= len(sheets) <= 256:
            raise ReaderError("snapshot_unavailable", "这个分P暂时没有可用的画面故事板。")
        try:
            tile_w = int(snapshot.get("img_x_size") or 480)
            tile_h = int(snapshot.get("img_y_size") or 270)
            if not 16 <= tile_w <= 2048 or not 16 <= tile_h <= 2048:
                raise ValueError
        except (ValueError, TypeError):
            raise ReaderError("invalid_snapshot", "B站故事板尺寸信息无效。") from None
        scope = _settings.get("_visual_sampling", {})
        if scope.get("mode") == "range":
            entries = [
                entry for entry in entries if scope["scope_start"] <= entry[0] <= scope["scope_end"]
            ]
            if not entries:
                raise ReaderError("snapshot_range", "故事板没有所请求时间范围内的画面。")
        current_index, current_image = -1, None

        async def sheet(index: int) -> Image.Image:
            nonlocal current_index, current_image
            if index != current_index:
                if current_image is not None:
                    current_image.close()
                    current_index, current_image = -1, None
                if not 0 <= index < len(sheets) or not isinstance(sheets[index], str):
                    raise ReaderError("invalid_snapshot", "B站故事板缺少请求的画面。")
                raw = await self.client.download_snapshot_asset(sheets[index], 12 * 1024 * 1024)
                current_image = await asyncio.to_thread(self._open_image, raw)
                current_index = index
            return current_image

        try:
            first = await sheet(0)
            capacity = (first.width // tile_w) * (first.height // tile_h)
            if not 1 <= capacity <= 1024:
                raise ReaderError("invalid_snapshot", "B站故事板图片与尺寸信息不匹配。")
            frames, seen, payload_limited = [], set(), False
            for target in plan:
                actual, tile = min(entries, key=lambda item: abs(item[0] - target))
                if tile in seen:
                    continue
                seen.add(tile)
                image = await sheet(tile // capacity)
                columns, rows = image.width // tile_w, image.height // tile_h
                position = tile % capacity
                if columns * rows != capacity or not 0 <= position < capacity:
                    raise ReaderError("invalid_snapshot", "B站故事板网格不完整。")
                left, top = (position % columns) * tile_w, (position // columns) * tile_h
                with image.crop((left, top, left + tile_w, top + tile_h)) as crop:
                    frame = await asyncio.to_thread(
                        self._frame, crop, width, actual, target, "storyboard"
                    )
                payload_limited |= _append_frame(frames, frame)
            return VisualResult(
                frames=frames,
                source="storyboard",
                note="B站故事板近似采样，时间以实际timestamp为准；这是低清预览图，小字可能无法识别，也不代表连续观看全片。",
                sampling={"payload_limited": payload_limited},
            )
        finally:
            if current_image is not None:
                current_image.close()

    async def _run_ffmpeg(self, command: list[str], timeout: float) -> bytes:
        options: dict[str, Any] = {}
        if sys.platform == "win32":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                **options,
            )
        except (OSError, ValueError) as exc:
            raise ReaderError("visual_ffmpeg_start", "无法启动FFmpeg进行画面抽帧。") from exc
        self._processes.add(process)

        async def collect() -> bytes:
            result = bytearray()
            while chunk := await process.stderr.read(16384):
                result.extend(chunk)
                if len(result) > 128 * 1024:
                    raise ReaderError(
                        "visual_ffmpeg_output", "视频解码返回异常过多信息，已停止抽帧。"
                    )
            await process.wait()
            return bytes(result)

        try:
            try:
                stderr = await asyncio.wait_for(collect(), timeout)
            except asyncio.CancelledError:
                await self._stop_process(process)
                raise
            except TimeoutError as exc:
                await self._stop_process(process)
                raise ReaderError(
                    "visual_ffmpeg_timeout", "画面抽帧超时，本次处理已停止。"
                ) from exc
            except ReaderError:
                await self._stop_process(process)
                raise
            if process.returncode != 0:
                raise ReaderError("visual_ffmpeg_failed", "视频画面解码失败，无法生成请求的帧。")
            return stderr[-65536:]
        finally:
            self._processes.discard(process)

    async def _video_frames(
        self, info: VideoInfo, plan: list[float], width: int, max_mb: int, settings: dict
    ) -> VisualResult:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ReaderError(
                "visual_ffmpeg_missing", "高清或精确时间抽帧需要在AstrBot环境安装FFmpeg。"
            )
        root = self.data_dir / "visual_tmp"
        root.mkdir(parents=True, exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(prefix="frames-", dir=root) as temporary:
                temporary = Path(temporary)
                source = temporary / "source.video"
                max_bytes = max_mb * 1024 * 1024
                async with asyncio.timeout(
                    max(60, min(180, settings.get("request_timeout", 45) * 4))
                ):
                    await self.client.download_video(info, source, max_bytes)
                if not source.is_file() or source.stat().st_size == 0:
                    raise ReaderError("visual_video_empty", "没有下载到可用的视频画面。")
                if source.stat().st_size > max_bytes:
                    raise ReaderError("video_too_large", "视频画面超过下载大小上限。")
                frames, payload_limited = [], False
                for index, target in enumerate(plan):
                    output = temporary / f"frame-{index:02d}.png"
                    command = [
                        ffmpeg,
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "info",
                        "-y",
                        "-copyts",
                        "-ss",
                        str(target),
                        "-protocol_whitelist",
                        "file,pipe",
                        "-i",
                        str(source),
                        "-map",
                        "0:v:0",
                        "-frames:v",
                        "1",
                        "-an",
                        "-sn",
                        "-dn",
                        "-vf",
                        f"scale='min({width},iw)':'min({width},ih)':force_original_aspect_ratio=decrease,showinfo",
                        "-c:v",
                        "png",
                        "-threads",
                        "1",
                        str(output),
                    ]
                    stderr = await self._run_ffmpeg(command, timeout=45)
                    matches = re.findall(rb"pts_time:([0-9eE+.-]+)", stderr)
                    if (
                        not output.is_file()
                        or not matches
                        or output.stat().st_size > 16 * 1024 * 1024
                    ):
                        raise ReaderError("visual_frame_missing", "未取得请求时间的真实画面帧。")
                    actual = float(matches[0])
                    if (
                        not math.isfinite(actual)
                        or actual < 0
                        or actual > info.duration + 1
                        or abs(actual - target) > 3
                    ):
                        raise ReaderError(
                            "visual_frame_time", "抽帧时间与请求不匹配，未使用不确定画面。"
                        )
                    scope = settings.get("_visual_sampling", {})
                    if (
                        scope.get("mode") == "range"
                        and not scope["scope_start"] <= actual <= scope["scope_end"]
                    ):
                        raise ReaderError("visual_frame_time", "解码画面超出请求时间范围。")
                    image = await asyncio.to_thread(self._open_image, output.read_bytes())
                    try:
                        frame = await asyncio.to_thread(
                            self._frame, image, width, actual, target, "video"
                        )
                    finally:
                        image.close()
                        output.unlink(missing_ok=True)
                    payload_limited |= _append_frame(frames, frame)
                return VisualResult(
                    frames=frames,
                    source="video",
                    note="按指定时间抽取的少量真实视频帧；时间来自解码帧PTS，不代表连续观看全片。",
                    sampling={"payload_limited": payload_limited},
                )
        except TimeoutError as exc:
            raise ReaderError("visual_download_timeout", "画面视频下载超时。") from exc
