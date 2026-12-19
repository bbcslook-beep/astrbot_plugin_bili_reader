"""Offline visual extraction: no accounts, paid models or remote media requests."""

import asyncio
import base64
import io
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.models import ReaderError, VideoInfo
from astrbot_plugin_bili_reader.visual import (
    VisualFrame,
    VisualService,
    frame_plan,
    sampling_plan,
    snapshot_entries,
)


def image_bytes(size=(640, 360)):
    image = Image.new("RGB", size, "red")
    draw = ImageDraw.Draw(image)
    draw.rectangle((320, 0, 639, 179), fill="green")
    draw.rectangle((0, 180, 319, 359), fill="blue")
    draw.rectangle((320, 180, 639, 359), fill="white")
    output = io.BytesIO()
    image.save(output, format="JPEG")
    return output.getvalue()


class Client:
    def __init__(self):
        self.snapshot_calls = []
        self.asset_calls = []
        self.video_calls = []
        self.snapshot = {
            "index": [0, 10, 20, 30],
            "image": ["https://i.hdslb.com/sheet.jpg"],
            "img_x_size": 320,
            "img_y_size": 180,
        }
        self.assets = {"https://i.hdslb.com/sheet.jpg": image_bytes()}
        self.video = b"local-video-placeholder"

    async def get_snapshot(self, info):
        self.snapshot_calls.append(info)
        return self.snapshot

    async def download_snapshot_asset(self, url, max_bytes):
        self.asset_calls.append((url, max_bytes))
        return self.assets[url]

    async def download_video(self, info, destination, max_bytes):
        self.video_calls.append((info, destination, max_bytes))
        destination.write_bytes(self.video)
        return destination


class VisualPlanTests(unittest.TestCase):
    def test_shared_chinese_unit_applies_to_both_range_endpoints(self):
        for question, limits in (
            ("第10到20秒", (10, 20)),
            ("看10-20秒", (10, 20)),
            ("看看第10.5至第20.5秒", (10.5, 20.5)),
            ("第1～2分钟", (60, 120)),
            ("0:15-45秒", (15, 45)),
            ("00：10－00：20", (10, 20)),
        ):
            with self.subTest(question=question):
                _, sampling = sampling_plan(question, 120, 4)
                self.assertEqual(sampling["mode"], "range")
                self.assertEqual((sampling["scope_start"], sampling["scope_end"]), limits)
        for question in ("20-10秒", "-10到20秒", "10至41秒"):
            with self.subTest(question=question), self.assertRaises(ReaderError):
                sampling_plan(question, 40, 4)

    def test_time_plan_distinguishes_request_seconds_and_uniform_overview(self):
        self.assertEqual(frame_plan("看画面", 40, 4), [8, 16, 24, 32])
        self.assertEqual(frame_plan("00:12和第28秒屏幕上写了什么", 40, 4), [12, 28])
        self.assertEqual(frame_plan("看00:12附近", 40, 4), [11, 12, 13])
        self.assertEqual(frame_plan("01:02:03处", 4000, 4), [3723])
        self.assertEqual(frame_plan("看2分30秒画面", 4000, 4), [150])

    def test_out_of_part_and_negative_time_are_rejected(self):
        for question in ("40秒的画面", "00:41", "-10秒", "-00:01", "00:99", "-2分30秒"):
            with self.subTest(question=question), self.assertRaises(ReaderError):
                frame_plan(question, 40, 4)

    def test_timestamp_normalization_preserves_long_videos_and_tile_positions(self):
        self.assertEqual(
            snapshot_entries({"index": [0, 10000, 20000]}, 40), [(0, 0), (10, 1), (20, 2)]
        )
        self.assertEqual(
            snapshot_entries({"index": [0, "bad", 22163]}, 23000), [(0, 0), (22163, 2)]
        )
        self.assertEqual(
            snapshot_entries({"index": [float("nan"), float("inf"), -1, 10]}, 40), [(10, 3)]
        )

    def test_density_tracks_half_minute_one_minute_ten_minutes_and_one_hour(self):
        for duration, wanted, count in ((30, 2, 2), (60, 4, 4), (600, 40, 24), (3600, 240, 24)):
            with self.subTest(duration=duration):
                plan, sampling = sampling_plan("看画面", duration, 24, frames_per_minute=4)
                self.assertEqual(sampling["wanted_count"], wanted)
                self.assertEqual(sampling["planned_count"], count)
                self.assertEqual(len(plan), count)
                self.assertEqual(sampling["limit_applied"], wanted > 24)
                self.assertGreater(plan[-1], duration * 0.6)
                self.assertLess(plan[0], duration * 0.4)

    def test_explicit_timestamp_does_not_expand_with_whole_video_density(self):
        self.assertEqual(frame_plan("看00:12", 3600, 64, frames_per_minute=12), [12])
        self.assertEqual(frame_plan("看00:12.500", 3600, 64, frames_per_minute=12), [12.5])
        plan, sampling = sampling_plan("看00:12附近", 3600, 1, frames_per_minute=12)
        self.assertEqual(plan, [12])
        self.assertEqual(sampling["mode"], "timestamps")
        self.assertEqual(sampling["wanted_count"], 3)
        self.assertTrue(sampling["limit_applied"])
        self.assertIsNone(sampling["effective_frames_per_minute"])

    def test_explicit_range_uses_its_own_length_and_covers_it_uniformly(self):
        for separator in ("-", "到", "至", " – "):
            plan, sampling = sampling_plan(
                f"看00:30{separator}01:30画面", 600, 24, frames_per_minute=4
            )
            self.assertEqual(plan, [42, 54, 66, 78])
            self.assertEqual(sampling["mode"], "range")
            self.assertEqual((sampling["scope_start"], sampling["scope_end"]), (30, 90))
            self.assertEqual(sampling["wanted_count"], 4)
        plan, sampling = sampling_plan("看00:30-10:00", 600, 3, frames_per_minute=4)
        self.assertEqual(len(plan), 3)
        self.assertGreater(plan[-1], 450)
        self.assertEqual(sampling["scope_end"], 600)
        self.assertTrue(sampling["limit_applied"])

    def test_density_limits_and_invalid_or_cross_part_ranges_fail_before_sampling(self):
        for question in ("00:30-00:10", "00:20到00:20", "00:30至00:41", "00:10-00:20-00:30"):
            with self.subTest(question=question), self.assertRaises(ReaderError):
                sampling_plan(question, 40, 24, frames_per_minute=4)
        for density in (0, 13, True, 4.5):
            with self.subTest(density=density), self.assertRaises(ReaderError):
                sampling_plan("看画面", 40, 24, frames_per_minute=density)
        with self.assertRaises(ReaderError):
            sampling_plan("看画面", 40, 65, frames_per_minute=4)

    def test_mixed_unit_ranges_normalize_minus_after_all_timestamp_formats_are_scanned(self):
        for question in ("30秒-01:30", "00:30-90秒", "0分30秒-01:30", "00:30至1分30秒"):
            with self.subTest(question=question):
                plan, sampling = sampling_plan(question, 120, 24, frames_per_minute=4)
                self.assertEqual(plan, [42, 54, 66, 78])
                self.assertEqual(sampling["mode"], "range")
        with self.assertRaises(ReaderError):
            sampling_plan("30秒和-01:30", 120, 24, frames_per_minute=4)

    def test_short_scope_rounding_keeps_every_timestamp_before_scope_end(self):
        plan = frame_plan("看画面", 0.0001, 64)
        self.assertEqual(len(plan), len(set(plan)))
        self.assertTrue(all(0 <= value < 0.0001 for value in plan))
        plan = frame_plan("00:00.001-00:00.002", 0.002, 24, frames_per_minute=4)
        self.assertTrue(all(0.001 <= value < 0.002 for value in plan))
        self.assertEqual(frame_plan("0.00009秒", 0.0001, 24, frames_per_minute=4), [0.00009])
        self.assertEqual(
            frame_plan("0.00001秒和0.00009秒", 0.0001, 24, frames_per_minute=4),
            [0.00001, 0.00009],
        )


class VisualTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.client = Client()
        self.service = VisualService(self.root, self.client)
        self.info = VideoInfo("BV1xx411c7mD", 170001, 456, 2, "测试", "作者", 40, pages=3)

    async def asyncTearDown(self):
        await self.service.aclose()
        self.temporary.cleanup()

    async def capture_storyboard(self, info, question, settings):
        return await self.service.capture(
            info, question, {**settings, "visual_source": "storyboard"}
        )

    def assert_clean(self):
        root = self.root / "visual_tmp"
        self.assertFalse(root.exists() and list(root.iterdir()))

    def dense_storyboard(self, duration, gap=10):
        times = list(range(0, duration, gap))
        urls = [f"https://i.hdslb.com/sheet-{index}.jpg" for index in range((len(times) + 3) // 4)]
        self.client.snapshot.update(index=times, image=urls)
        self.client.assets.update({url: image_bytes() for url in urls})

    async def ffmpeg_frame(self, command, timeout):
        target = command[command.index("-ss") + 1]
        self.assertEqual(Path(command[command.index("-i") + 1]).read_bytes(), self.client.video)
        self.assertNotIn("https://", " ".join(command))
        self.assertEqual(command[command.index("-protocol_whitelist") + 1], "file,pipe")
        self.assertEqual(command[command.index("-map") + 1], "0:v:0")
        Path(command[-1]).write_bytes(image_bytes((640, 360)))
        return f"[showinfo] n:0 pts:1 pts_time:{target}".encode()

    async def test_storyboard_crops_real_nearest_tile_with_actual_time_and_current_cid(self):
        result = await self.capture_storyboard(self.info, "看00:12的画面", {})
        self.assertEqual(len(result.frames), 1)
        frame = result.frames[0]
        self.assertEqual(frame.timestamp, 10)
        self.assertEqual(frame.requested_timestamp, 12)
        self.assertEqual(frame.source, "storyboard")
        self.assertEqual(self.client.snapshot_calls[0].cid, 456)
        image = Image.open(io.BytesIO(base64.b64decode(frame.image_url.split(",", 1)[1])))
        self.assertEqual(image.size, (320, 180))
        pixel = image.getpixel((160, 90))
        self.assertGreater(pixel[1], pixel[0] + 50)
        self.assertIn("近似", result.note)
        self.assertEqual(self.client.video_calls, [])
        self.assert_clean()

    async def test_uniform_storyboard_deduplicates_repeated_nearest_tiles_and_downloads_sheet_once(
        self,
    ):
        result = await self.capture_storyboard(self.info, "看看视频画面", {})
        self.assertEqual([frame.timestamp for frame in result.frames], [10, 20, 30])
        self.assertEqual(len(self.client.asset_calls), 1)
        self.assertLessEqual(len(result.frames), 4)

    async def test_storyboard_pvdata_fallback_uses_bounded_big_endian_index(self):
        self.client.snapshot["index"] = []
        self.client.snapshot["pvdata"] = "https://i.hdslb.com/index.bin"
        self.client.assets["https://i.hdslb.com/index.bin"] = struct.pack(">4H", 0, 10, 20, 30)
        result = await self.capture_storyboard(self.info, "00:22画面", {})
        self.assertEqual(result.frames[0].timestamp, 20)
        self.assertEqual(self.client.asset_calls[0][1], 40000)

    async def test_cache_is_partitioned_by_part_plan_size_and_cleared_on_account_switch(self):
        original = await self.capture_storyboard(self.info, "00:12画面", {})
        hit = await self.capture_storyboard(self.info, "00:12画面", {})
        self.assertFalse(original.cache_hit)
        self.assertTrue(hit.cache_hit)
        self.assertEqual(len(self.client.snapshot_calls), 1)
        hit.frames.clear()
        hit.sampling["wanted_count"] = 999
        self.assertEqual(len((await self.capture_storyboard(self.info, "00:12画面", {})).frames), 1)
        self.assertEqual(
            (await self.capture_storyboard(self.info, "00:12画面", {})).sampling["wanted_count"], 1
        )
        await self.capture_storyboard(replace(self.info, cid=789, page=3), "00:12画面", {})
        await self.capture_storyboard(self.info, "00:22画面", {})
        await self.capture_storyboard(self.info, "00:12画面", {"visual_frame_width": 640})
        self.assertEqual(len(self.client.snapshot_calls), 4)
        self.service.clear_cache()
        self.assertFalse((await self.capture_storyboard(self.info, "00:12画面", {})).cache_hit)

    async def test_cache_has_entry_bound_and_expired_results_are_not_reused(self):
        for number in range(26):
            await self.capture_storyboard(self.info, f"{number}秒画面", {})
        self.assertLessEqual(len(self.service._cache), 24)
        with patch("astrbot_plugin_bili_reader.visual.time.time", return_value=10**12):
            result = await self.capture_storyboard(self.info, "25秒画面", {})
        self.assertFalse(result.cache_hit)

    async def test_precise_ocr_uses_local_file_and_reports_decoded_pts(self):
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value="offline-ffmpeg"):
            self.service._run_ffmpeg = self.ffmpeg_frame
            result = await self.service.capture(self.info, "OCR识别00:12的画面文字", {})
        self.assertEqual(result.source, "video")
        self.assertEqual(result.frames[0].timestamp, 12)
        self.assertEqual(result.frames[0].requested_timestamp, 12)
        self.assertEqual(self.client.snapshot_calls, [])
        self.assertEqual(self.client.video_calls[0][0].cid, 456)
        self.assert_clean()

    async def test_missing_ffmpeg_can_use_storyboard_but_labels_detail_limit(self):
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value=None):
            result = await self.service.capture(self.info, "OCR画面文字", {})
        self.assertEqual(result.source, "storyboard")
        self.assertIn("小字可能无法识别", result.note)
        self.assertEqual(self.client.video_calls, [])
        self.assertEqual(result.quality["fallback_reason"], "visual_ffmpeg_missing")
        self.assertTrue(result.quality["fallback"])
        self.assertEqual((result.frames[0].width, result.frames[0].height), (320, 180))
        self.assertFalse(self.service._cache)

    async def test_ordinary_automatic_question_uses_real_video_before_storyboard(self):
        self.service._run_ffmpeg = self.ffmpeg_frame
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value="offline-ffmpeg"):
            result = await self.service.capture(self.info, "这个视频主要讲什么？", {})
        self.assertEqual(result.source, "video")
        self.assertEqual(self.client.snapshot_calls, [])
        self.assertEqual(result.quality["max_edge"], 1920)
        self.assertFalse(result.quality["fallback"])
        self.assertEqual((result.frames[0].width, result.frames[0].height), (640, 360))
        self.assertEqual(result.frames[0].mime_type, "image/png")
        self.assert_clean()

    async def test_fallback_does_not_hide_newly_available_video_decoder_behind_cached_tiles(self):
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value=None):
            first = await self.service.capture(self.info, "这个视频主要讲什么？", {})
        self.assertTrue(first.quality["fallback"])
        self.service._run_ffmpeg = self.ffmpeg_frame
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value="offline-ffmpeg"):
            second = await self.service.capture(self.info, "这个视频主要讲什么？", {})
        self.assertEqual(second.source, "video")
        self.assertFalse(second.cache_hit)
        # Economy mode deliberately retains the efficient preview behavior.
        third = await self.capture_storyboard(self.info, "这个视频主要讲什么？", {})
        self.assertEqual(third.source, "storyboard")
        self.assertFalse(third.quality["fallback"])
        self.assertFalse(third.cache_hit)

    async def test_screen_text_encoding_preserves_pixels_and_reports_actual_dimensions(self):
        image = Image.new("RGB", (1080, 1920), "white")
        draw = ImageDraw.Draw(image)
        for y in range(30, 1800, 30):
            draw.text((20, y), "Small text 0123456789 @MakiseKurisu", fill="black")
        frame = self.service._frame(image, 1920, 12, 12, "video")
        raw = base64.b64decode(frame.image_url.split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as decoded:
            self.assertEqual(decoded.size, (1080, 1920))
            self.assertEqual(decoded.tobytes(), image.tobytes())
        self.assertEqual(frame.byte_size, len(raw))
        self.assertEqual(frame.mime_type, "image/png")
        smaller = self.service._frame(image, 1280, 12, 12, "video")
        self.assertEqual((smaller.width, smaller.height), (720, 1280))
        image.close()

    async def test_large_lossless_frame_uses_high_quality_full_chroma_instead_of_low_quality(self):
        image = Image.frombytes(
            "RGB", (1024, 720), __import__("random").Random(4).randbytes(1024 * 720 * 3)
        )
        frame = self.service._frame(image, 1920, 12, 12, "video")
        self.assertEqual(frame.mime_type, "image/jpeg")
        raw = base64.b64decode(frame.image_url.split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as decoded:
            self.assertEqual(decoded.size, image.size)
            # 1x1 on all channels means no chroma subsampling of colored text edges.
            self.assertTrue(all(item[1:3] == (1, 1) for item in decoded.layer))
        self.assertLessEqual(len(raw), 2 * 1024 * 1024)
        image.close()

    async def test_quality_metadata_in_cache_cannot_be_mutated_by_caller(self):
        result = await self.capture_storyboard(self.info, "00:12画面", {})
        result.quality["max_edge"] = 5
        # Initial response and cache contain independent dicts too.
        cached = await self.capture_storyboard(self.info, "00:12画面", {})
        self.assertEqual(cached.quality["max_edge"], 1920)
        cached.quality["requested_source"] = "poisoned"
        self.assertEqual(
            (await self.capture_storyboard(self.info, "00:12画面", {})).quality["requested_source"],
            "storyboard",
        )

    async def test_no_storyboard_falls_back_to_real_video_frames(self):
        self.client.snapshot = {}
        self.service._run_ffmpeg = self.ffmpeg_frame
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value="offline-ffmpeg"):
            result = await self.service.capture(self.info, "00:12画面", {})
        self.assertEqual(result.source, "video")
        self.assertEqual(result.frames[0].timestamp, 12)
        self.assert_clean()

    async def test_missing_both_sources_is_an_error_not_fake_visual_evidence(self):
        self.client.snapshot = {}
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value=None):
            with self.assertRaises(ReaderError):
                await self.service.capture(self.info, "看看画面", {})
        self.assert_clean()

    async def test_invalid_limits_disabled_and_wrong_part_time_do_not_download(self):
        for settings, question in (
            ({"visual_enabled": False}, "看看画面"),
            ({"visual_max_frames": 65}, "看看画面"),
            ({"visual_frames_per_minute": 13}, "看看画面"),
            ({"visual_frame_width": 9000}, "看看画面"),
            ({"visual_max_video_mb": 1}, "看看画面"),
            ({"visual_sampling": "unknown"}, "看看画面"),
            ({}, "00:45画面"),
        ):
            with self.subTest(settings=settings), self.assertRaises(ReaderError):
                await self.capture_storyboard(self.info, question, settings)
        self.assertEqual(self.client.snapshot_calls, [])
        self.assertEqual(self.client.video_calls, [])

    async def test_corrupt_storyboard_is_rejected_and_does_not_enter_cache(self):
        self.client.assets["https://i.hdslb.com/sheet.jpg"] = b"html not a picture"
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value=None):
            with self.assertRaises(ReaderError):
                await self.capture_storyboard(self.info, "看画面", {})
        self.assertEqual(len(self.service._cache), 0)

    async def test_density_is_reported_after_storyboard_duplicate_merging(self):
        self.client.snapshot["index"] = [0, 10, 20, 30]
        result = await self.capture_storyboard(
            self.info, "看画面", {"visual_frames_per_minute": 12, "visual_max_frames": 24}
        )
        self.assertEqual(result.sampling["wanted_count"], 8)
        self.assertEqual(result.sampling["planned_count"], 8)
        self.assertEqual(result.sampling["actual_count"], 4)
        self.assertEqual(result.sampling["effective_frames_per_minute"], 6)
        self.assertIn("故事板重复合并", result.note)
        self.assertIn("每分钟12帧", result.note)

    async def test_density_and_call_cap_do_not_reuse_wrong_cached_sampling_metadata(self):
        await self.capture_storyboard(
            self.info, "看00:12画面", {"visual_frames_per_minute": 2, "visual_max_frames": 24}
        )
        result = await self.capture_storyboard(
            self.info, "看00:12画面", {"visual_frames_per_minute": 8, "visual_max_frames": 24}
        )
        self.assertFalse(result.cache_hit)
        self.assertEqual(result.sampling["requested_density"], 8)
        capped = await self.capture_storyboard(
            self.info, "看00:12画面", {"visual_frames_per_minute": 8, "visual_max_frames": 32}
        )
        self.assertFalse(capped.cache_hit)
        self.assertIn("单次总上限32帧", capped.note)
        self.assertEqual(len(self.client.snapshot_calls), 3)

    async def test_capped_hour_overview_keeps_end_of_video_and_true_effective_density(self):
        self.dense_storyboard(3600, gap=60)
        result = await self.capture_storyboard(
            replace(self.info, duration=3600),
            "看视频画面",
            {"visual_frames_per_minute": 4, "visual_max_frames": 24},
        )
        self.assertEqual(result.sampling["wanted_count"], 240)
        self.assertEqual(result.sampling["planned_count"], 24)
        self.assertEqual(result.sampling["actual_count"], 24)
        self.assertGreater(result.frames[-1].timestamp, 3300)
        self.assertEqual(result.sampling["effective_frames_per_minute"], 0.4)
        self.assertIn("实际有效密度约每分钟0.4帧", result.note)

    async def test_range_sampling_keeps_only_its_scope_and_has_separate_cache_identity(self):
        self.dense_storyboard(120)
        info = replace(self.info, duration=120)
        settings = {"visual_frames_per_minute": 2, "visual_max_frames": 4}
        overview = await self.capture_storyboard(info, "看画面", settings)
        full_range = await self.capture_storyboard(info, "看00:00到02:00画面", settings)
        self.assertFalse(full_range.cache_hit)
        self.assertEqual(overview.sampling["mode"], "overview")
        self.assertEqual(full_range.sampling["mode"], "range")
        result = await self.capture_storyboard(
            info, "00:30至01:30画面", {"visual_frames_per_minute": 4}
        )
        self.assertEqual(result.sampling["planned_count"], 4)
        self.assertTrue(all(30 <= frame.timestamp <= 90 for frame in result.frames))
        self.assertEqual((result.sampling["scope_start"], result.sampling["scope_end"]), (30, 90))

    async def test_total_payload_limit_preserves_temporal_coverage_and_reports_reduction(self):
        self.dense_storyboard(600)
        large_url = "data:image/jpeg;base64," + "A" * (1024 * 1024)
        with patch.object(
            self.service,
            "_frame",
            side_effect=lambda image, width, actual, target, source: VisualFrame(
                actual, large_url, target, source, 320, 180, "image/jpeg", 786432
            ),
        ):
            result = await self.capture_storyboard(
                replace(self.info, duration=600),
                "看画面",
                {"visual_frames_per_minute": 4, "visual_max_frames": 64},
            )
        self.assertEqual(result.sampling["planned_count"], 40)
        self.assertTrue(result.sampling["payload_limited"])
        self.assertTrue(result.sampling["limit_applied"])
        self.assertLess(len(result.frames), 40)
        self.assertLessEqual(sum(len(frame.image_url) for frame in result.frames), 12 * 1024 * 1024)
        self.assertLess(result.frames[0].timestamp, 30)
        self.assertGreater(result.frames[-1].timestamp, 550)
        self.assertIn("12MiB", result.note)
        self.assertEqual(result.sampling["actual_count"], len(result.frames))

    async def test_many_storyboard_sheets_are_closed_before_next_image_opens(self):
        self.dense_storyboard(600)
        original = self.service._open_image
        opened = []

        class TrackedImage:
            def __init__(self, image):
                self.image = image
                self.closed = False

            def __getattr__(self, name):
                return getattr(self.image, name)

            def close(self):
                self.closed = True
                self.image.close()

        def open_tracked(raw):
            self.assertTrue(all(image.closed for image in opened))
            image = TrackedImage(original(raw))
            opened.append(image)
            return image

        with patch.object(self.service, "_open_image", side_effect=open_tracked):
            result = await self.capture_storyboard(
                replace(self.info, duration=600),
                "看画面",
                {"visual_frames_per_minute": 4, "visual_max_frames": 64},
            )
        self.assertEqual(result.sampling["planned_count"], 40)
        self.assertGreater(len(opened), 4)
        self.assertTrue(all(image.closed for image in opened))

    async def test_mismatched_decoded_pts_does_not_replace_with_requested_time(self):
        self.client.snapshot = {}

        async def wrong(command, timeout):
            Path(command[-1]).write_bytes(image_bytes())
            return b"pts_time:0"

        self.service._run_ffmpeg = wrong
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value="offline-ffmpeg"):
            with self.assertRaises(ReaderError):
                await self.service.capture(self.info, "00:12画面", {})

    async def test_decoded_frame_near_target_but_outside_requested_range_is_rejected(self):
        self.client.snapshot = {}

        async def outside_range(command, timeout):
            Path(command[-1]).write_bytes(image_bytes())
            # Close enough to the target (11s) for the normal PTS tolerance, but
            # outside the explicitly requested [10s, 12s] interval.
            return b"pts_time:12.5"

        self.service._run_ffmpeg = outside_range
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value="offline-ffmpeg"):
            with self.assertRaises(ReaderError) as raised:
                await self.service.capture(self.info, "00:10-00:12高清画面", {})
        self.assertEqual(raised.exception.code, "visual_frame_time")
        self.assertEqual(len(self.service._cache), 0)
        self.assert_clean()
        self.assert_clean()

    async def test_oversized_video_and_failure_remove_owned_temporary_files(self):
        self.client.snapshot = {}

        async def oversized(info, destination, max_bytes):
            with destination.open("wb") as output:
                output.truncate(max_bytes + 1)

        self.client.download_video = oversized
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value="offline-ffmpeg"):
            with self.assertRaises(ReaderError):
                await self.service.capture(self.info, "OCR画面文字", {})
        self.assert_clean()

    async def test_ffmpeg_timeout_and_cancellation_kill_real_child_process(self):
        with self.assertRaises(ReaderError) as raised:
            await self.service._run_ffmpeg(
                [sys.executable, "-c", "import time; time.sleep(60)"], 0.05
            )
        self.assertEqual(raised.exception.code, "visual_ffmpeg_timeout")
        self.assertEqual(self.service._processes, set())
        task = asyncio.create_task(
            self.service._run_ffmpeg([sys.executable, "-c", "import time; time.sleep(60)"], 60)
        )
        for _ in range(100):
            if self.service._processes:
                break
            await asyncio.sleep(0.01)
        processes = tuple(self.service._processes)
        self.assertTrue(processes)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(all(process.returncode is not None for process in processes))
        self.assertEqual(self.service._processes, set())

    async def test_excessive_decoder_diagnostics_are_bounded_and_child_is_killed(self):
        with self.assertRaises(ReaderError) as raised:
            await self.service._run_ffmpeg(
                [
                    sys.executable,
                    "-c",
                    "import sys,time; sys.stderr.write('x'*200000); sys.stderr.flush(); time.sleep(60)",
                ],
                20,
            )
        self.assertEqual(raised.exception.code, "visual_ffmpeg_output")
        self.assertEqual(self.service._processes, set())

    async def test_service_close_cancels_active_capture(self):
        started = asyncio.Event()

        async def waiting(info):
            started.set()
            await asyncio.Event().wait()

        self.client.get_snapshot = waiting
        task = asyncio.create_task(self.capture_storyboard(self.info, "看画面", {}))
        await started.wait()
        self.assertTrue(self.service.busy)
        await self.service.aclose()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.service.busy)

    async def test_scene_mode_respects_precise_requests_and_storyboard_economy(self):
        settings = {"visual_sampling": "scene"}
        result = await self.capture_storyboard(self.info, "看画面", settings)
        self.assertEqual(result.sampling["actual_mode"], "uniform")
        self.assertIn("故事板", result.sampling["fallback_reason"])
        self.assertEqual(self.client.video_calls, [])
        self.assertFalse((await self.capture_storyboard(self.info, "看画面", {})).cache_hit)
        self.service._run_ffmpeg = self.ffmpeg_frame
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value="offline-ffmpeg"):
            precise = await self.service.capture(self.info, "看00:12", settings)
        self.assertEqual(precise.sampling["actual_mode"], "timestamps")
        self.assertEqual([f.timestamp for f in precise.frames], [12])
        self.assert_clean()

    async def test_failed_scene_probe_uses_uniform_without_second_download_or_stale_cache(self):
        probes = []
        run_process = self.service._run_ffmpeg

        async def ffmpeg(command, timeout):
            if command[-1].endswith("probe.rgb"):
                self.assertLessEqual(timeout, 20)
                self.assertLessEqual(int(command[command.index("-frames:v") + 1]), 720)
                self.assertEqual(command[command.index("-protocol_whitelist") + 1], "file,pipe")
                self.assertEqual(command[command.index("-skip_frame") + 1], "nokey")
                probes.append(command)
                if len(probes) == 1:
                    return await run_process(
                        [sys.executable, "-c", "import time; time.sleep(60)"], 0.05
                    )
                raise ReaderError("visual_ffmpeg_timeout", "sensitive diagnostic")
            self.assertNotIn("-skip_frame", command)
            return await self.ffmpeg_frame(command, timeout)

        self.service._run_ffmpeg = ffmpeg
        settings = {"visual_sampling": "scene", "visual_max_frames": 3}
        with patch("astrbot_plugin_bili_reader.visual.shutil.which", return_value="ffmpeg"):
            for attempt in (1, 2):
                result = await self.service.capture(
                    replace(self.info, duration=3600), "画面", settings
                )
                self.assertEqual(len(self.client.video_calls), attempt)
                self.assertEqual(len(probes), attempt)
                self.assertEqual(result.sampling["actual_mode"], "uniform")
                self.assertEqual(result.sampling["requested_mode"], "scene")
                self.assertIn("均匀", result.note)
                self.assertNotIn("sensitive", result.note)
                self.assertEqual([f.timestamp for f in result.frames], [900, 1800, 2700])
                self.assertFalse(result.cache_hit)
                self.assertFalse(self.service._processes)
        self.assert_clean()

    @unittest.skipUnless(shutil.which("ffmpeg"), "local FFmpeg is unavailable")
    async def test_scene_probe_on_long_video_only_skips_non_keyframes_during_preview(self):
        await self.make_cut_fixture(rate=2, length=900)
        result = await self.service.capture(
            replace(self.info, duration=3600),
            "画面",
            {"visual_sampling": "scene", "visual_max_frames": 2},
        )
        self.assertEqual(result.sampling["actual_mode"], "scene", result.note)
        self.assertTrue(result.sampling["probe_keyframes"])
        self.assertLessEqual(result.sampling["probe_frames"], 720)
        self.assertEqual(len(result.frames), 2)
        for frame, change in zip(result.frames, (900, 2700), strict=True):
            self.assertGreaterEqual(frame.timestamp, change)
            self.assertLess(frame.timestamp, change + 6)
        self.assert_clean()

    async def make_cut_fixture(self, rate=12, length=5):
        source = self.root / "cuts.mp4"
        result = await asyncio.to_thread(
            subprocess.run,
            [
                shutil.which("ffmpeg"),
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=black:s=160x90:r={rate}:d={length}",
                "-f",
                "lavfi",
                "-i",
                f"color=white:s=160x90:r={rate}:d={2 * length}",
                "-f",
                "lavfi",
                "-i",
                f"color=red:s=160x90:r={rate}:d={length}",
                "-filter_complex",
                "concat=n=3:v=1:a=0",
                "-c:v",
                "libx264",
                "-g",
                str(rate * 5),
                str(source),
            ],
            capture_output=True,
            timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.client.video = source.read_bytes()

    @unittest.skipUnless(shutil.which("ffmpeg"), "local FFmpeg is unavailable")
    async def test_real_scene_probe_selects_changes_in_each_time_bin_and_keeps_scope(self):
        await self.make_cut_fixture()
        info = replace(self.info, duration=20)
        settings = {
            "visual_sampling": "scene",
            "visual_max_frames": 2,
            "visual_frames_per_minute": 12,
        }
        cuts = await self.service.capture(info, "第2到18秒画面", settings)
        self.assertEqual(cuts.sampling["actual_mode"], "scene", cuts.note)
        self.assertEqual(cuts.sampling["scene_count"], 2)
        self.assertTrue(cuts.sampling["limit_applied"])
        self.assertEqual(len(cuts.frames), 2)
        for frame, change in zip(cuts.frames, (5, 15), strict=True):
            self.assertGreaterEqual(frame.timestamp, change)
            self.assertLess(frame.timestamp, change + 0.5)
        self.assertTrue((await self.service.capture(info, "第2到18秒画面", settings)).cache_hit)
        self.assertEqual(len(self.client.video_calls), 1)
        uniform = await self.service.capture(
            info, "第2到18秒画面", {**settings, "visual_sampling": "uniform"}
        )
        self.assertFalse(uniform.cache_hit)
        self.assertEqual(uniform.sampling["actual_mode"], "uniform")
        still = await self.service.capture(info, "6-12秒", settings)
        self.assertEqual(still.sampling["actual_mode"], "uniform")
        self.assertIn("未检测到明显画面变化", still.note)
        self.assertEqual(self.client.snapshot_calls, [])
        self.assert_clean()

    @unittest.skipUnless(shutil.which("ffmpeg"), "local FFmpeg is unavailable")
    async def test_actual_ffmpeg_keeps_portrait_1080_pixels_and_screen_text_lossless(self):
        image = Image.new("RGB", (1080, 1920), "white")
        draw = ImageDraw.Draw(image)
        for y in range(20, 1900, 24):
            draw.text((16, y), "Readable UI 0123456789 @MakiseKurisu", fill="black")
        fixture = self.root / "portrait.png"
        image.save(fixture, format="PNG")
        source = self.root / "portrait.mkv"
        result = subprocess.run(
            [
                shutil.which("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-loop",
                "1",
                "-i",
                str(fixture),
                "-t",
                "2",
                "-r",
                "2",
                "-c:v",
                "ffv1",
                "-pix_fmt",
                "bgr0",
                "-threads",
                "1",
                str(source),
            ],
            capture_output=True,
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.client.video = source.read_bytes()
        result = await self.service.capture(
            replace(self.info, duration=2), "这个视频是什么内容？", {}
        )
        self.assertEqual(result.source, "video")
        self.assertEqual(self.client.snapshot_calls, [])
        frame = result.frames[0]
        self.assertEqual((frame.width, frame.height), (1080, 1920))
        self.assertAlmostEqual(frame.timestamp, 1, delta=0.1)
        raw = base64.b64decode(frame.image_url.split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as decoded:
            self.assertEqual(decoded.size, image.size)
            self.assertEqual(decoded.tobytes(), image.tobytes())
        image.close()
        self.assert_clean()

    @unittest.skipUnless(shutil.which("ffmpeg"), "local FFmpeg is unavailable")
    async def test_actual_ffmpeg_extracts_local_generated_video_and_real_pts(self):
        source = self.root / "fixture.mp4"
        result = subprocess.run(
            [
                shutil.which("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=160x90:rate=10",
                "-t",
                "3",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(source),
            ],
            capture_output=True,
            timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        self.assertEqual(result.returncode, 0)
        self.client.video = source.read_bytes()
        result = await self.service.capture(replace(self.info, duration=3), "OCR看00:01文字", {})
        self.assertEqual(result.source, "video")
        self.assertAlmostEqual(result.frames[0].timestamp, 1, delta=0.11)
        self.assertTrue(result.frames[0].image_url.startswith("data:image/png;base64,"))
        self.assert_clean()


if __name__ == "__main__":
    unittest.main()
