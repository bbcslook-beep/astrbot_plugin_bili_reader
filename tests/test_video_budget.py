"""Regression tests for adaptive limits, scoped previews and compressed frames."""

import sys
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.models import ReaderError
from astrbot_plugin_bili_reader.reader_service import visual_note_signature
from astrbot_plugin_bili_reader.settings import DEFAULTS, validate_settings
from astrbot_plugin_bili_reader.visual import VisualService, _frame_budget, sampling_plan


class VideoBudgetTests(unittest.TestCase):
    def test_mode_aware_patch_and_downgrade(self):
        high = validate_settings(
            {
                "visual_max_frames": 240,
                "visual_frames_per_minute": 60,
                "native_video_fps": 4,
                "visual_sampling": "adaptive",
            }
        )
        self.assertEqual(validate_settings(high), high)
        low = validate_settings({"visual_sampling": "scene"}, high)
        self.assertEqual((low["visual_max_frames"], low["visual_frames_per_minute"]), (64, 12))
        self.assertNotEqual(visual_note_signature(high), visual_note_signature(low))
        self.assertFalse(high["native_video_highlight"])
        self.assertFalse(DEFAULTS["native_video_auto"])
        for key, value in [
            ("visual_max_frames", 241),
            ("visual_frames_per_minute", 61),
            ("native_video_fps", 0),
            ("native_video_fps", 5),
            ("native_video_fps", True),
            ("native_video_highlight", 1),
        ]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                validate_settings({key: value}, high)

    def test_whole_timeline_and_explicit_focus_have_different_budgets(self):
        for duration, expected in ((12, 3), (300, 60), (600, 120), (1200, 180), (3600, 180)):
            plan, meta = sampling_plan("看动作", duration, 180, frames_per_minute=12, adaptive=True)
            self.assertEqual(len(plan), expected)
            self.assertFalse(meta["focus"])
            self.assertAlmostEqual(plan[0], duration - plan[-1], places=2)
        plan, meta = sampling_plan(
            "看00:30–00:42的画面", 600, 180, frames_per_minute=12, adaptive=True
        )
        self.assertEqual(plan, [30.5 + i for i in range(12)])
        self.assertTrue(meta["focus"])
        for cap, density in [(241, 12), (180, 61), (False, 1)]:
            with self.assertRaises(ReaderError):
                sampling_plan("", 1200, cap, frames_per_minute=density, adaptive=True)

    def test_noisy_inputs_fit_the_long_overview_without_losing_coverage(self):
        scope = {"requested_mode": "adaptive", "mode": "overview"}
        service = VisualService(Path("."), None)
        with Image.effect_noise((1280, 720), 100) as img:
            for count in (60, 120, 180, 240):
                budget = _frame_budget(scope, count)
                frame = service._capture_frame(img, 1280, 10, 10, "video", budget)
                self.assertLessEqual(len(frame.image_url) * count, 12 * 1024**2)
                self.assertEqual(frame.mime_type, "image/jpeg")
                self.assertLessEqual(frame.width, 1280)
                self.assertGreaterEqual(frame.width, 160)
        self.assertEqual(_frame_budget(dict(scope, mode="timestamps"), 20), 0)
        self.assertEqual(_frame_budget(dict(scope, requested_mode="scene"), 64), 0)
