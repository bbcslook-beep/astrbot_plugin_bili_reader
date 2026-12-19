"""Observe actual frame content, time coverage and cache behavior on local MP4s."""

from __future__ import annotations

import base64
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from test_visual import Client

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.models import ReaderError, VideoInfo
from astrbot_plugin_bili_reader.visual import VisualService

FFMPEG = shutil.which("ffmpeg")
COLORS = [(0, 0, 0), (255, 255, 255), (255, 0, 0), (0, 0, 255)]


def fixture(path: Path, *, cuts: bool) -> bytes:
    """Four ten-second color cards or a single static card, all at 8 fps."""
    command = [
        FFMPEG,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=black:s=320x180:r=8:d=40",
    ]
    if cuts:
        command.extend(
            [
                "-vf",
                ",".join(
                    f"drawbox=x=0:y=0:w=iw:h=ih:c={color}:t=fill:enable='gte(t,{second})'"
                    for second, color in ((10, "white"), (20, "red"), (30, "blue"))
                ),
            ]
        )
    result = subprocess.run(
        [*command, "-an", "-c:v", "libx264", "-threads", "1", "-g", "16", str(path)],
        capture_output=True,
        timeout=20,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    if result.returncode:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return path.read_bytes()


@unittest.skipUnless(FFMPEG, "local FFmpeg is unavailable")
class AdaptiveCaptureTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as temp:
            cls.changing = fixture(Path(temp) / "cuts.mp4", cuts=True)
            cls.static = fixture(Path(temp) / "static.mp4", cuts=False)

    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = Client()
        self.client.video = self.changing
        self.info = VideoInfo("BV1xx411c7mD", 1, 101, 2, "色卡", "测试", 40, pages=3)
        self.service = VisualService(self.root, self.client)
        self.settings = {
            "visual_sampling": "adaptive",
            "visual_source": "video",
            "visual_frame_width": 640,
            "visual_frames_per_minute": 24,
            "visual_max_frames": 240,
        }

    async def asyncTearDown(self):
        await self.service.aclose()
        self.assert_clean()

    def assert_clean(self):
        self.assertFalse(self.service.busy)
        self.assertFalse(list((self.root / "visual_tmp").glob("*")))
        for _, path, _ in self.client.video_calls:
            self.assertFalse(path.exists())

    async def capture(self, question="画面有哪些变化？", **patches):
        result = await self.service.capture(self.info, question, {**self.settings, **patches})
        self.assert_clean()
        self.assertEqual(result.sampling["requested_mode"], "adaptive")
        self.assertEqual(result.sampling["actual_count"], len(result.frames))
        self.assertTrue(result.frames)
        self.assertEqual(result.quality["requested_source"], "video")
        self.assertEqual(result.quality["actual_source"], result.source)
        self.assertEqual(result.quality["max_edge"], 640)
        self.assertLessEqual(sum(len(f.image_url) for f in result.frames), 12 * 1024**2)
        return result

    def check_video(self, result, *, static=False):
        """Verify the reported PTS against decoded pixels, not just frame counts."""
        self.assertEqual(result.source, "video")
        self.assertFalse(result.quality["fallback"])
        self.assertEqual(result.quality["fallback_reason"], "")
        seen = set()
        previous = -1
        for frame in result.frames:
            self.assertGreater(frame.timestamp, previous)
            previous = frame.timestamp
            self.assertTrue(0 <= frame.timestamp < self.info.duration)
            self.assertAlmostEqual(frame.timestamp, frame.requested_timestamp, delta=0.126)
            self.assertEqual(frame.source, "video")
            header, data = frame.image_url.split(",", 1)
            self.assertEqual(header, f"data:{frame.mime_type};base64")
            blob = base64.b64decode(data, validate=True)
            self.assertEqual(frame.byte_size, len(blob))
            self.assertEqual((frame.width, frame.height), (320, 180))
            card = 0 if static else int(frame.timestamp // 10)
            with Image.open(io.BytesIO(blob)) as image:
                self.assertEqual(image.size, (frame.width, frame.height))
                with image.convert("RGB") as rgb:
                    actual = rgb.getpixel((160, 90))
            for value, expected in zip(actual, COLORS[card], strict=True):
                self.assertAlmostEqual(value, expected, delta=8)
            seen.add(card)
        return seen

    async def test_overview_covers_changes_downloads_once_and_caches_with_quality(self):
        result = await self.capture()
        self.assertFalse(result.cache_hit)
        self.assertEqual(self.check_video(result), {0, 1, 2, 3})
        sampling = result.sampling
        self.assertEqual(sampling["actual_mode"], "adaptive", result.note)
        self.assertEqual(sampling["mode"], "overview")
        self.assertGreater(sampling["segment_count"], 0)
        self.assertGreater(sampling["refined_count"], 0)
        self.assertLessEqual(len(result.frames), sampling["wanted_count"])
        cached = await self.capture()
        self.assertTrue(cached.cache_hit)
        self.assertEqual(
            (cached.frames, cached.sampling, cached.quality),
            (result.frames, result.sampling, result.quality),
        )
        self.assertEqual(len(self.client.video_calls), 1)
        self.assertEqual(self.client.video_calls[0][0].cid, self.info.cid)
        self.assertFalse(self.client.snapshot_calls)

    async def test_static_overview_saves_frames_without_losing_end_of_timeline(self):
        self.client.video = self.static
        result = await self.capture()
        sampling = result.sampling
        self.assertEqual(sampling["actual_mode"], "adaptive", result.note)
        self.assertGreater(sampling["saved_count"], 0)
        self.assertLess(len(result.frames), sampling["wanted_count"])
        self.assertEqual(self.check_video(result, static=True), {0})
        self.assertLess(result.frames[0].timestamp, 10)
        self.assertGreater(result.frames[-1].timestamp, 30)
        self.assertEqual(len(self.client.video_calls), 1)
        self.assertFalse(self.client.snapshot_calls)

    async def test_long_range_uses_absolute_times_after_a_nonzero_start(self):
        result = await self.capture("看第6到38秒的画面")
        sampling = result.sampling
        self.assertEqual(sampling["mode"], "range")
        self.assertFalse(sampling["focus"])
        self.assertEqual(sampling["actual_mode"], "adaptive", result.note)
        self.assertEqual((sampling["scope_start"], sampling["scope_end"]), (6, 38))
        self.assertTrue(all(6 <= frame.timestamp <= 38 for frame in result.frames))
        self.assertEqual(self.check_video(result), {0, 1, 2, 3})
        self.assertEqual(len(self.client.video_calls), 1)

    async def test_thirty_second_focus_respects_rate_and_call_cap(self):
        question = "看00:05-00:35的画面"
        result = await self.capture(question, visual_frames_per_minute=4)
        self.assertTrue(result.sampling["focus"])
        self.assertEqual(len(result.frames), 30)
        self.assertEqual(result.sampling["effective_frames_per_minute"], 60)
        self.assertEqual(self.check_video(result), {0, 1, 2, 3})
        self.assertTrue(all(5 <= f.timestamp <= 35 for f in result.frames))
        self.assertEqual(len(self.client.video_calls), 1)
        reduced = await self.capture(question, visual_frames_per_minute=4, visual_max_frames=4)
        self.assertFalse(reduced.cache_hit)
        self.assertTrue(reduced.sampling["limit_applied"])
        self.assertEqual(len(reduced.frames), 4)
        self.assertEqual(self.check_video(reduced), {0, 1, 2, 3})
        self.assertEqual(len(self.client.video_calls), 2)

    async def test_single_timestamp_keeps_exact_frame_without_crossing_parts(self):
        question = "识别00:23.375画面中的文字"
        result = await self.capture(question)
        self.assertEqual(result.sampling["actual_mode"], "timestamps")
        self.assertEqual(len(result.frames), 1)
        self.assertEqual(self.check_video(result), {2})
        self.assertAlmostEqual(result.frames[0].timestamp, 23.375, places=3)
        self.assertEqual(result.frames[0].mime_type, "image/png")
        self.assertTrue((await self.capture(question)).cache_hit)
        self.assertEqual(len(self.client.video_calls), 1)
        self.info = replace(self.info, cid=202, page=3)
        self.client.video = self.static
        other = await self.capture(question)
        self.assertFalse(other.cache_hit)
        self.assertEqual(self.check_video(other, static=True), {0})
        self.assertEqual(len(self.client.video_calls), 2)

    async def test_failed_analysis_uses_same_local_file_and_retries_on_next_request(self):
        with patch(
            "astrbot_plugin_bili_reader.visual.adaptive_points",
            side_effect=ValueError("private diagnostics"),
        ):
            fallback = await self.capture(visual_max_frames=4)
        self.assertEqual(fallback.sampling["actual_mode"], "uniform")
        self.assertTrue(fallback.sampling["fallback_reason"])
        self.assertNotIn("private diagnostics", fallback.note)
        self.assertEqual(self.check_video(fallback), {0, 1, 2, 3})
        self.assertEqual(len(self.client.video_calls), 1)
        self.assertFalse(self.client.snapshot_calls)
        recovered = await self.capture(visual_max_frames=4)
        self.assertFalse(recovered.cache_hit)
        self.assertEqual(recovered.sampling["actual_mode"], "adaptive", recovered.note)
        self.assertEqual(len(self.client.video_calls), 2)

    async def test_broken_video_falls_back_to_storyboard_but_does_not_poison_cache(self):
        self.client.video = b"broken stream"
        fallback = await self.capture(visual_max_frames=4)
        self.assertEqual(fallback.source, "storyboard")
        self.assertTrue(fallback.quality["fallback"])
        self.assertTrue(fallback.quality["fallback_reason"])
        self.assertEqual(fallback.sampling["actual_mode"], "uniform")
        self.assertEqual(len(self.client.video_calls), 1)
        self.assertEqual(len(self.client.snapshot_calls), 1)
        self.client.video = self.changing
        recovered = await self.capture(visual_max_frames=4)
        self.assertFalse(recovered.cache_hit)
        self.assertEqual(recovered.source, "video")
        self.assertEqual(len(self.client.video_calls), 2)

    async def test_unreadable_media_and_empty_storyboard_leave_no_partial_files(self):
        self.client.video = b"broken stream"
        self.client.snapshot = {}
        with self.assertRaises(ReaderError):
            await self.capture()
        self.assert_clean()
        self.assertEqual(len(self.client.video_calls), 1)
        self.assertEqual(len(self.client.snapshot_calls), 1)
