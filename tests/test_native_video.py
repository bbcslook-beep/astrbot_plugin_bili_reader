"""Offline contracts for local clip preparation and one native model request."""

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.models import ReaderError, VideoInfo
from astrbot_plugin_bili_reader.native_video import (
    NativeVideoService,
    native_clip_scope,
    native_video_provider_supported,
)


class NativeVideoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.info = VideoInfo("BV1xx411c7mD", 1, 2, 1, "测试片段", "测试作者", 60)
        self.generate = AsyncMock(
            return_value=SimpleNamespace(
                candidates=[
                    SimpleNamespace(
                        content=SimpleNamespace(
                            parts=[
                                SimpleNamespace(text="内部推理", thought=True),
                                SimpleNamespace(text="可见一台电脑。", thought=False),
                            ]
                        )
                    )
                ],
                usage_metadata=SimpleNamespace(
                    prompt_token_count=400,
                    candidates_token_count=16,
                    total_token_count=431,
                    thoughts_token_count=15,
                ),
            )
        )
        self.provider = SimpleNamespace(
            client=SimpleNamespace(models=SimpleNamespace(generate_content=self.generate)),
            provider_config={"modalities": ["text", "image"]},
            get_model=Mock(return_value="models/exact-configured-gemini-id"),
            safety_settings=[
                {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_ONLY_HIGH"}
            ],
        )
        self.context = SimpleNamespace(get_provider_by_id=Mock(return_value=self.provider))
        self.settings = {
            "native_video_provider_id": "explicit-provider",
            "native_video_max_seconds": 5,
        }
        self.gemini_adapter = patch(
            "astrbot_plugin_bili_reader.native_video._is_gemini_provider", return_value=True
        )
        self.is_gemini = self.gemini_adapter.start()
        self.addCleanup(self.gemini_adapter.stop)

        async def write_source(info, path, max_bytes):
            path.write_bytes(b"mock-input")
            return path

        self.client = SimpleNamespace(
            download_video=AsyncMock(side_effect=write_source),
            download_audio=AsyncMock(side_effect=write_source),
        )
        self.commands = []

        async def run(command, timeout):
            self.commands.append(command)
            if command[-1].endswith("clip.mp4"):
                Path(command[-1]).write_bytes(b"\x00\x00\x00\x18ftypmp42mock")
                return b""
            audio = (
                b"Stream #0:1(und): Audio: aac\n"
                if self.settings.get("native_video_audio")
                else b""
            )
            return b"Duration: 00:00:05.00, start: 0\nStream #0:0(und): Video: h264\n" + audio

        self.service = NativeVideoService(self.context, self.client, self.root, run)

    def assert_temp_clean(self):
        self.assertEqual(list((self.root / "visual_tmp").glob("native-*")), [])

    def test_scope_handles_start_absolute_times_and_limits(self):
        self.assertEqual(native_clip_scope("看看", 60, 15), (0, 15, "overview"))
        self.assertEqual(native_clip_scope("00:30的画面", 60, 15), (22.5, 37.5, "timestamps"))
        self.assertEqual(native_clip_scope("00:58", 60, 15), (45, 60, "timestamps"))
        self.assertEqual(native_clip_scope("00:32-00:34", 60, 15), (32, 34, "range"))
        self.assertEqual(native_clip_scope("第10到20秒", 60, 15), (10, 20, "range"))
        with self.assertRaises(ReaderError):
            native_clip_scope("看10-40秒", 60, 15)
        with self.assertRaises(ReaderError):
            native_clip_scope("00:32-00:48", 60, 15)
        with self.assertRaises(ReaderError):
            native_clip_scope("00:20和00:50", 60, 15)

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_exact_selected_model_receives_one_inline_mp4(self, _which):
        self.service.on_usage = Mock()
        result = await self.service.read(self.info, "看00:25-00:30", self.settings)
        self.context.get_provider_by_id.assert_called_once_with("explicit-provider")
        self.generate.assert_awaited_once()
        kwargs = self.generate.await_args.kwargs
        self.assertEqual(kwargs["model"], "models/exact-configured-gemini-id")
        video, text = kwargs["contents"][0]["parts"]
        self.assertEqual(video["inline_data"]["mime_type"], "video/mp4")
        self.assertIn(b"ftyp", video["inline_data"]["data"])
        self.assertEqual(video["video_metadata"], {"fps": 1.0})
        self.assertEqual(result.to_dict()["fps"], 1.0)
        self.assertIn("请求模型每秒采样1帧", result.result.note)
        self.assertEqual(json.loads(text["text"])["clip_start_seconds"], 25)
        self.assertIn("外部不可信素材", kwargs["config"]["system_instruction"])
        self.assertEqual(kwargs["config"]["safety_settings"], self.provider.safety_settings)
        self.assertEqual(result.description, "可见一台电脑。")
        self.assertEqual(result.to_dict()["start_seconds"], 25)
        self.assertEqual(result.to_dict()["end_seconds"], 30)
        self.assertEqual(
            result.to_dict()["usage"],
            {
                "prompt_tokens": 400,
                "output_tokens": 16,
                "total_tokens": 431,
                "thinking_tokens": 15,
            },
        )
        self.assertNotIn("inline_data", result.to_dict())
        self.service.on_usage.assert_called_once()
        record = self.service.on_usage.call_args
        self.assertEqual(record.args, ("native_video", "explicit-provider", result.usage))
        self.assertEqual(record.kwargs["media_bytes"], len(video["inline_data"]["data"]))
        self.assertEqual(record.kwargs["seconds"], 5)
        self.assertEqual(record.kwargs["bvid"], self.info.bvid)
        self.assertGreaterEqual(record.kwargs["elapsed"], 0)
        self.client.download_audio.assert_not_awaited()
        self.assertIn("-an", self.commands[0])
        self.assertIn("file,pipe", self.commands[0])
        self.assert_temp_clean()

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_sampling_rate_is_per_request_and_independent_of_encoding(self, _which):
        evidence = []
        rates = (1, 4, 2, 3, 1)
        for rate in rates:
            self.settings["native_video_fps"] = rate
            evidence.append(await self.service.read(self.info, "看00:25-00:30", self.settings))
        self.assertEqual(self.generate.await_count, len(rates))
        for index, rate in enumerate(rates):
            media = self.generate.await_args_list[index].kwargs["contents"][0]["parts"][0]
            self.assertEqual(media["video_metadata"], {"fps": float(rate)})
            self.assertEqual(evidence[index].result.quality["fps"], rate)
            self.assertEqual(evidence[index].to_dict()["fps"], rate)
            self.assertIn(f"请求模型每秒采样{rate}帧", evidence[index].result.note)
            encode = self.commands[2 * index]
            self.assertTrue(encode[encode.index("-vf") + 1].startswith("fps=8,"))
            self.assertEqual(encode[encode.index("-fs") + 1], str(8 * 1024 * 1024))
        self.assert_temp_clean()

    async def test_bad_frame_rates_stop_before_downloading_or_billing(self):
        for rate in (None, True, False, -1, 0, 5, 1.0, 1.5, float("nan"), "3", [], {}):
            self.settings["native_video_fps"] = rate
            with self.subTest(rate=rate), self.assertRaises(ReaderError) as caught:
                await self.service.read(self.info, "看视频", self.settings)
            self.assertEqual(caught.exception.code, "native_video_fps")
        self.context.get_provider_by_id.assert_not_called()
        self.client.download_video.assert_not_awaited()
        self.assertFalse(self.commands)
        self.generate.assert_not_awaited()

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_maximum_frame_rate_preserves_thirty_second_limit(self, _which):
        self.settings.update(native_video_max_seconds=30, native_video_fps=4)
        self.service._prepare_clip = AsyncMock(return_value=(b"mp4", 30.0))
        evidence = await self.service.read(self.info, "看00:05-00:35", self.settings)
        self.assertEqual(evidence.to_dict()["duration_seconds"], 30)
        self.assertEqual(evidence.to_dict()["fps"], 4.0)
        with self.assertRaises(ReaderError) as caught:
            await self.service.read(self.info, "看00:05-00:36", self.settings)
        self.assertEqual(caught.exception.code, "native_video_range")
        self.settings["native_video_max_seconds"] = 31
        with self.assertRaises(ReaderError) as caught:
            await self.service.read(self.info, "看视频", self.settings)
        self.assertEqual(caught.exception.code, "native_video_limit")
        self.service._prepare_clip.assert_awaited_once()
        self.generate.assert_awaited_once()

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_highlight_keeps_question_but_uses_selected_center_and_existing_source(
        self, _which
    ):
        source = self.root / "frames-input.video"
        source.write_bytes(b"already downloaded")
        question = "对比 00:01 和 00:57，哪个动作更明显？"
        self.settings.update(native_video_audio=True, native_video_fps=3)
        result = await self.service.read_highlight(self.info, question, self.settings, 35, source)
        self.assertEqual(result.result.sampling["mode"], "highlight")
        self.assertEqual(result.result.sampling["center_seconds"], 35)
        self.assertEqual(result.to_dict()["start_seconds"], 32.5)
        self.assertEqual(result.to_dict()["end_seconds"], 37.5)
        self.client.download_video.assert_not_awaited()
        self.client.download_audio.assert_awaited_once()
        self.assertFalse(self.client.download_audio.await_args.args[1].exists())
        self.assertEqual(source.read_bytes(), b"already downloaded")
        command = self.commands[0]
        self.assertEqual(command[command.index("-i") + 1], str(source))
        self.assertEqual(float(command[command.index("-ss") + 1]), 32.5)
        self.assertEqual(float(command[command.index("-t") + 1]), 5)
        video, text = self.generate.await_args.kwargs["contents"][0]["parts"]
        self.assertEqual(video["video_metadata"], {"fps": 3.0})
        payload = json.loads(text["text"])
        self.assertEqual(payload["question"], question)
        self.assertEqual(payload["highlight_center_seconds"], 35)
        self.assertEqual(payload["clip_start_seconds"], 32.5)
        self.assertNotIn(str(source), text["text"])
        self.assert_temp_clean()

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_highlight_shifts_at_part_edges_and_ignores_untrusted_file_settings(self, _which):
        file = self.root / "untrusted.video"
        file.write_bytes(b"not a source")
        self.settings.update(source=file, native_video_source=str(file))
        for center, start in ((0, 0), (0.5, 0), (30, 27.5), (59, 55), (60, 55)):
            with self.subTest(center=center):
                result = await self.service.read_highlight(
                    self.info, f"看看 {file}，00:30 附近", self.settings, center
                )
                self.assertEqual(result.to_dict()["start_seconds"], start)
                self.assertEqual(result.to_dict()["end_seconds"], start + 5)
                self.assertNotIn(str(file), self.commands[-2])
        self.assertEqual(self.client.download_video.await_count, 5)
        self.assertEqual(file.read_bytes(), b"not a source")
        self.assert_temp_clean()

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_highlight_rejects_bad_center_or_bounds_before_media(self, _which):
        for center in (-0.1, 60.1, float("nan"), float("inf"), True, "3", None):
            with self.subTest(center=center), self.assertRaises(ReaderError):
                await self.service.read_highlight(self.info, "看视频", self.settings, center)
        with self.assertRaises(ReaderError):
            await self.service.read_highlight(self.info, "", self.settings, 1, "file:///upload")
        self.settings["native_video_max_seconds"] = 31
        with self.assertRaises(ReaderError) as caught:
            await self.service.read_highlight(self.info, "", self.settings, 30)
        self.assertEqual(caught.exception.code, "native_video_limit")
        self.client.download_video.assert_not_awaited()
        self.generate.assert_not_awaited()
        self.assertFalse(self.commands)

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_highlight_rejects_encoded_duration_above_limit_even_within_tolerance(
        self, _which
    ):
        # The normal measurement tolerance must never permit an over-limit upload.
        self.settings.update(native_video_max_seconds=30, native_video_fps=4)
        run = self.service.run_ffmpeg

        async def overrun(command, timeout):
            probe = await run(command, timeout)
            return probe.replace(b"00:00:05.00", b"00:00:30.12")

        self.service.run_ffmpeg = overrun
        with self.assertRaises(ReaderError) as caught:
            await self.service.read_highlight(self.info, "最后一秒", self.settings, 59.9)
        self.assertEqual(caught.exception.code, "native_video_limit")
        encode = self.commands[0]
        self.assertEqual(float(encode[encode.index("-ss") + 1]), 30)
        self.assertEqual(float(encode[encode.index("-t") + 1]), 30)
        self.generate.assert_not_awaited()
        self.assert_temp_clean()

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_borrowed_source_is_bounded_and_not_replaced_or_deleted(self, _which):
        path = self.root / "input.video"
        self.settings.update(native_video_audio=True, visual_max_video_mb=16)
        for size in (None, 0, 16 * 1024**2 + 1):
            if size is not None:
                with path.open("wb") as out:
                    out.truncate(size)
            with self.subTest(size=size), self.assertRaises(ReaderError) as caught:
                await self.service.read_highlight(self.info, "看视频", self.settings, 12, path)
            self.assertIn(caught.exception.code, ("native_video_clip_invalid", "native_video_size"))
            self.assertEqual(path.stat().st_size if path.exists() else None, size)
            self.assert_temp_clean()
        self.client.download_video.assert_not_awaited()
        self.client.download_audio.assert_not_awaited()
        self.generate.assert_not_awaited()
        self.assertFalse(self.commands)

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_cancelled_highlight_only_removes_own_files(self, _which):
        source = self.root / "frames-input.video"
        source.write_bytes(b"caller-owned")
        self.settings["native_video_audio"] = True
        entered = asyncio.Event()

        async def wait_for_encoder(command, timeout):
            Path(command[-1]).write_bytes(b"partial")
            entered.set()
            await asyncio.Future()

        self.service.run_ffmpeg = wait_for_encoder
        task = asyncio.create_task(
            self.service.read_highlight(self.info, "", self.settings, 20, source)
        )
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.service._serial.locked())
        self.assertFalse(self.client.download_audio.await_args.args[1].exists())
        self.client.download_video.assert_not_awaited()
        self.generate.assert_not_awaited()
        self.assertEqual(source.read_bytes(), b"caller-owned")
        self.assert_temp_clean()

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_audio_is_explicit_and_uses_bounded_separate_track(self, _which):
        self.settings["native_video_audio"] = True
        result = await self.service.read(self.info, "看视频", self.settings)
        self.client.download_audio.assert_awaited_once()
        self.assertLessEqual(self.client.download_audio.await_args.args[2], 32 * 1024**2)
        self.assertEqual(self.commands[0].count("file,pipe"), 2)
        self.assertIn("1:a:0", self.commands[0])
        self.assertTrue(result.to_dict()["audio"])
        self.assertIn("本次只分析开头", result.result.note)

    async def test_non_gemini_text_only_sync_or_unselected_is_rejected_before_media(self):
        self.is_gemini.return_value = False
        with self.assertRaisesRegex(ReaderError, "Gemini原生适配器"):
            await self.service.read(self.info, "看视频", self.settings)
        self.is_gemini.return_value = True
        self.provider.provider_config = {"modalities": ["text"]}
        self.assertFalse(native_video_provider_supported(self.provider))
        self.provider.provider_config = {"modalities": []}
        self.provider.client.models.generate_content = Mock()
        self.assertFalse(native_video_provider_supported(self.provider))
        with self.assertRaisesRegex(ReaderError, "保存一个明确"):
            await self.service.read(self.info, "看视频", {})
        self.client.download_video.assert_not_awaited()
        self.generate.assert_not_awaited()

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_rejected_request_has_diagnostic_status_and_no_fallback(self, _which):
        self.settings["native_video_fps"] = 4
        failure = RuntimeError("sensitive-key and private URL")
        failure.code = 400
        self.generate.side_effect = failure
        with self.assertRaises(ReaderError) as caught:
            await self.service.read(self.info, "看视频", self.settings)
        self.assertEqual(caught.exception.http_status, 400)
        self.assertEqual(caught.exception.code, "native_video_model_failed")
        self.assertNotIn("sensitive", str(caught.exception))
        self.generate.assert_awaited_once()
        video = self.generate.await_args.kwargs["contents"][0]["parts"][0]
        self.assertEqual(video["video_metadata"], {"fps": 4.0})
        self.assert_temp_clean()

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_partial_or_wrong_track_clip_never_reaches_model(self, _which):
        async def bad_duration(command, timeout):
            if command[-1].endswith("clip.mp4"):
                Path(command[-1]).write_bytes(b"mp4")
                return b""
            return b"Duration: 00:00:01.00, start: 0\nStream #0:0(und): Video: h264\n"

        self.service.run_ffmpeg = bad_duration
        with self.assertRaisesRegex(ReaderError, "实际时长与请求不符"):
            await self.service.read(self.info, "看视频", self.settings)
        self.generate.assert_not_awaited()
        self.assert_temp_clean()

    @patch("astrbot_plugin_bili_reader.native_video.shutil.which", return_value="ffmpeg")
    async def test_cancelled_download_releases_lock_and_cleans_temporary_data(self, _which):
        started = asyncio.Event()

        async def wait_for_download(info, path, max_bytes):
            path.write_bytes(b"private source")
            started.set()
            await asyncio.Future()

        self.client.download_video.side_effect = wait_for_download
        task = asyncio.create_task(self.service.read(self.info, "看视频", self.settings))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.generate.assert_not_awaited()
        self.assert_temp_clean()
        self.assertFalse(self.service._serial.locked())

    @unittest.skipUnless(shutil.which("ffmpeg"), "local FFmpeg is unavailable")
    async def test_real_ffmpeg_prepares_only_requested_clip_with_audio(self):
        ffmpeg = shutil.which("ffmpeg")
        sample = self.root / "sample.mp4"
        audio = self.root / "sample.m4a"
        commands = [
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=160x90:rate=12",
                "-t",
                "4",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(sample),
            ],
            [
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=1000:sample_rate=16000",
                "-t",
                "4",
                "-c:a",
                "aac",
                str(audio),
            ],
        ]
        for arguments in commands:
            result = await asyncio.to_thread(
                subprocess.run,
                [ffmpeg, "-nostdin", "-loglevel", "error", "-y", *arguments],
                capture_output=True,
                timeout=20,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

        async def copy_video(info, path, max_bytes):
            return Path(shutil.copyfile(sample, path))

        async def copy_audio(info, path, max_bytes):
            return Path(shutil.copyfile(audio, path))

        self.client.download_video.side_effect = copy_video
        self.client.download_audio.side_effect = copy_audio
        self.info.duration = 4
        self.settings["native_video_audio"] = True
        self.settings["native_video_fps"] = 4
        service = NativeVideoService(self.context, self.client, self.root)
        evidence = await service.read(self.info, "看00:01-00:03", self.settings)
        result = evidence.to_dict()
        self.assertAlmostEqual(result["start_seconds"], 1, places=2)
        self.assertAlmostEqual(result["end_seconds"], 3, delta=0.25)
        self.assertTrue(result["audio"])
        self.assertEqual(result["fps"], 4.0)
        self.assertIn(
            b"ftyp",
            self.generate.await_args.kwargs["contents"][0]["parts"][0]["inline_data"]["data"],
        )
        # A short part is used once in full, with no second video download.
        clip = await service.read_highlight(self.info, "看看00:50", self.settings, 3.8, sample)
        self.assertEqual(clip.to_dict()["start_seconds"], 0)
        self.assertAlmostEqual(clip.to_dict()["end_seconds"], 4, delta=0.125)
        self.client.download_video.assert_awaited_once()
        self.assertEqual(self.client.download_audio.await_count, 2)
        self.assertTrue(sample.is_file())
        self.assert_temp_clean()


if __name__ == "__main__":
    unittest.main()
