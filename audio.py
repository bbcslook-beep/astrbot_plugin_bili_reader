"""Isolated FFmpeg slicing followed by the configured AstrBot STT provider."""

from __future__ import annotations

import asyncio
import math
import shutil
import subprocess
import sys
import tempfile
import wave
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from .models import ReaderError, Segment, Transcript, VideoInfo


class AudioTranscriber:
    def __init__(
        self,
        data_dir: Path,
        client: Any,
        stt_callback: Callable[[Path, str], Awaitable[str]],
    ):
        self.data_dir = Path(data_dir)
        self.client = client
        self.stt_callback = stt_callback
        self._lock = asyncio.Lock()
        self._processes: set[asyncio.subprocess.Process] = set()
        self._closed = False

    @staticmethod
    async def _stop_process(process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            with suppress(ProcessLookupError, OSError):
                process.kill()
        with suppress(ProcessLookupError, OSError):
            await process.communicate()

    async def aclose(self) -> None:
        self._closed = True
        await asyncio.gather(
            *(self._stop_process(process) for process in tuple(self._processes)),
            return_exceptions=True,
        )

    async def _run_ffmpeg(self, command: list[str], timeout: float) -> None:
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
            raise ReaderError(
                "ffmpeg_start_failed", "无法启动 FFmpeg，请检查运行环境中的可执行文件。"
            ) from exc
        self._processes.add(process)
        try:
            try:
                await asyncio.wait_for(process.communicate(), timeout=timeout)
            except asyncio.CancelledError:
                await self._stop_process(process)
                raise
            except TimeoutError as exc:
                await self._stop_process(process)
                raise ReaderError("ffmpeg_timeout", "音频切片超时，本次处理已停止。") from exc
            if process.returncode != 0:
                raise ReaderError("ffmpeg_failed", "音频解码或切片失败，未生成可转写的音频。")
        finally:
            self._processes.discard(process)

    @staticmethod
    def _duration(path: Path) -> float:
        try:
            with wave.open(str(path), "rb") as stream:
                if (
                    stream.getnchannels() != 1
                    or stream.getframerate() != 16000
                    or stream.getsampwidth() != 2
                ):
                    raise ValueError("unexpected PCM format")
                duration = stream.getnframes() / stream.getframerate()
        except (OSError, EOFError, wave.Error, ValueError) as exc:
            raise ReaderError("invalid_audio_chunk", "FFmpeg 生成的音频切片无效。") from exc
        if not math.isfinite(duration) or duration <= 0:
            raise ReaderError("empty_audio_chunk", "音频切片没有有效声音数据。")
        return duration

    async def transcribe(self, info: VideoInfo, settings: dict, umo: str = "") -> Transcript:
        async with self._lock:
            if self._closed:
                raise ReaderError("asr_closed", "转写服务已停止，请重新加载插件。")
            if not settings.get("asr_enabled", True):
                raise ReaderError("asr_disabled", "此视频没有字幕，且尚未开启音频转写。")
            if settings.get("asr_backend", "astrbot") != "astrbot":
                raise ReaderError(
                    "unsupported_asr_backend",
                    "请在 AstrBot 配置 STT 服务，再在插件设置中选择本地 Whisper 或云端服务。",
                )
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise ReaderError(
                    "ffmpeg_missing",
                    "此视频没有可用字幕；音频转写需要在 AstrBot 运行环境中安装 FFmpeg。",
                )
            if not callable(self.stt_callback):
                raise ReaderError("stt_not_configured", "尚未配置可用的 AstrBot 语音识别服务。")
            duration = float(info.duration)
            max_duration = int(settings.get("max_video_minutes", 60)) * 60
            if not math.isfinite(duration) or duration <= 0:
                raise ReaderError("invalid_duration", "未获取到视频时长，无法安全切分音频。")
            if duration > max_duration:
                raise ReaderError("video_too_long", "此视频时长超过设置的转写上限。")
            chunk_seconds = max(30, min(600, int(settings.get("chunk_seconds", 180))))
            max_bytes = max(1, int(settings.get("max_audio_mb", 100))) * 1024 * 1024
            request_timeout = max(10, min(180, int(settings.get("request_timeout", 45))))
            temp_root = self.data_dir / "audio_tmp"
            temp_root.mkdir(parents=True, exist_ok=True)
            try:
                with tempfile.TemporaryDirectory(prefix="read-", dir=temp_root) as temporary:
                    root = Path(temporary)
                    source = root / "source.audio"
                    try:
                        await asyncio.wait_for(
                            self.client.download_audio(info, source, max_bytes),
                            timeout=max(60, request_timeout * 4),
                        )
                    except TimeoutError as exc:
                        raise ReaderError(
                            "audio_download_timeout", "音频下载超时，本次处理已停止。"
                        ) from exc
                    if not source.is_file() or source.stat().st_size == 0:
                        raise ReaderError("audio_download_empty", "未下载到有效音频。")
                    if source.stat().st_size > max_bytes:
                        raise ReaderError("audio_too_large", "音频大小超过设置的下载上限。")
                    chunks = root / "chunks"
                    chunks.mkdir()
                    command = [
                        ffmpeg,
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-i",
                        str(source),
                        "-t",
                        str(max_duration + 1),
                        "-map",
                        "0:a:0",
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        "16000",
                        "-c:a",
                        "pcm_s16le",
                        "-f",
                        "segment",
                        "-segment_time",
                        str(chunk_seconds),
                        "-reset_timestamps",
                        "1",
                        str(chunks / "chunk-%04d.wav"),
                    ]
                    await self._run_ffmpeg(command, timeout=max(60, min(900, duration + 30)))
                    if self._closed:
                        raise ReaderError("asr_closed", "转写服务已停止。")
                    files = sorted(chunks.glob("chunk-*.wav"))
                    if not files or len(files) > math.ceil(max_duration / chunk_seconds) + 1:
                        raise ReaderError(
                            "audio_chunks_invalid", "音频切片数量异常，本次处理已停止。"
                        )
                    # Validate the whole decoded track before uploading any chunk.
                    # A successful decoder can still have received only a preview.
                    chunk_durations = [self._duration(path) for path in files]
                    decoded_duration = sum(chunk_durations)
                    if (
                        any(value > chunk_seconds + 2 for value in chunk_durations)
                        or decoded_duration > max_duration + 2
                    ):
                        raise ReaderError(
                            "audio_chunks_invalid", "音频切片时长异常，本次处理已停止。"
                        )
                    tolerance = max(2.0, min(10.0, duration * 0.02))
                    if abs(decoded_duration - duration) > tolerance:
                        raise ReaderError(
                            "incomplete_audio",
                            "音频时长与当前分P不一致，可能只取得试看或不完整音频；本次未上传语音识别。",
                        )
                    segments: list[Segment] = []
                    elapsed = 0.0
                    for path, chunk_duration in zip(files, chunk_durations, strict=True):
                        if self._closed:
                            raise ReaderError("asr_closed", "转写服务已停止。")
                        try:
                            text = await asyncio.wait_for(
                                self.stt_callback(path, umo), timeout=max(60, request_timeout * 4)
                            )
                        except asyncio.CancelledError:
                            raise
                        except ReaderError:
                            raise
                        except TimeoutError as exc:
                            raise ReaderError(
                                "stt_timeout", "语音识别服务响应超时，未保存不完整的转写结果。"
                            ) from exc
                        except Exception as exc:
                            raise ReaderError(
                                "stt_failed", "语音识别失败，请检查所选 STT 服务和凭证。"
                            ) from exc
                        if not isinstance(text, str):
                            raise ReaderError("stt_invalid_result", "语音识别服务未返回有效文本。")
                        text = text.strip()
                        if text:
                            segments.append(
                                Segment(
                                    start=round(elapsed, 3),
                                    end=round(elapsed + chunk_duration, 3),
                                    text=text,
                                )
                            )
                        elapsed += chunk_duration
                    if not segments:
                        raise ReaderError("asr_empty", "语音识别未得到有效文本，视频可能没有语音。")
                    return Transcript(
                        source="astrbot_stt",
                        language="",
                        segments=segments,
                        complete=True,
                        note="时间范围对应音频切片，切片内不提供逐字时间戳。",
                    )
            except asyncio.CancelledError:
                raise
