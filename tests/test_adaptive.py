"""Synthetic RGB probes with known change times. No network or decoder required."""

import json
import math
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.adaptive import adaptive_points


def plan(span=180, budget=12, start=0):
    return [start + span * (i + 0.5) / budget for i in range(budget)]


def cuts(count, indices):
    """Alternate black and white, changing at the given probe indices."""
    frames = bytearray()
    level = 0
    for i in range(count):
        if i in indices:
            level = 255 - level
        frames.extend([level] * 3)
    return bytes(frames)


class AdaptivePointsTests(unittest.TestCase):
    def sample(self, raw, *, span=180, budget=12, start=0, size=(1, 1), expected=None):
        schedule = plan(span, budget, start)
        points, meta = adaptive_points(
            schedule, start, start + span, raw, *size, expected_count=expected
        )
        self.assertEqual(schedule, plan(span, budget, start))
        self.assertEqual(points, sorted(set(points)))
        self.assertLessEqual(len(points), budget)
        self.assertTrue(all(start <= value < start + span for value in points))
        self.assertIn(schedule[0], points)
        self.assertIn(schedule[-1], points)
        self.assertEqual(meta["base_count"] + meta["refined_count"], len(points))
        self.assertEqual(meta["saved_count"], budget - len(points))
        for name in ("segment_count", "scene_count", "refined_count", "static_segments"):
            self.assertIs(type(meta[name]), int)
            self.assertGreaterEqual(meta[name], 0)
        self.assertLessEqual(meta["static_segments"], meta["segment_count"])
        center = meta["highlight_seconds"]
        if center is not None:
            self.assertTrue(start <= center < start + span)
        json.dumps(meta, allow_nan=False)
        return points, meta

    def test_still_and_minor_noise_reduce_seeks_across_whole_span(self):
        for raw in (bytes(720 * 3), bytes(100 + i % 5 for i in range(720 * 3))):
            points, meta = self.sample(raw, span=360, budget=48)
            self.assertEqual(meta["actual_mode"], "adaptive")
            self.assertEqual(meta["segment_count"], 6)
            self.assertEqual(meta["static_segments"], 6)
            self.assertEqual(meta["scene_count"], 0)
            self.assertEqual(meta["refined_count"], 0)
            self.assertIsNone(meta["highlight_seconds"])
            self.assertLess(len(points), 24)
            self.assertEqual({int(t // 60) for t in points}, set(range(6)))

    def test_nonzero_scope_and_cuts_keep_original_timebase(self):
        points, meta = self.sample(cuts(160, {40, 80, 120}), span=40, start=37.5, budget=16)
        self.assertEqual(points, [38.75, 47.5, 57.5, 67.5, 76.25])
        self.assertEqual(meta["scene_count"], 3)
        self.assertEqual(meta["refined_count"], 3)
        self.assertEqual(meta["saved_count"], 11)

    def test_missing_ten_percent_of_tail_does_not_rescale_prefix(self):
        points, meta = self.sample(cuts(90, {30, 65}), expected=100, span=100, budget=20, start=15)
        self.assertEqual(meta["actual_mode"], "adaptive")
        self.assertIn(45, points)
        self.assertIn(80, points)
        self.assertGreater(points[-1], 110)
        self.assertEqual(meta["highlight_seconds"], 45)

    def test_one_flash_cannot_trigger_highlight_or_spend_remaining_budget(self):
        points, meta = self.sample(cuts(180, {59, 60}))
        self.assertEqual(meta["flash_count"], 1)
        self.assertEqual(meta["scene_count"], 0)
        self.assertEqual(meta["refined_count"], 0)
        self.assertIsNone(meta["highlight_seconds"])
        self.assertEqual(points, self.sample(bytes(180 * 3))[0])

    def test_highlight_finds_dense_burst_across_segments_with_absolute_center(self):
        raw = cuts(240, {8, 9, 40, 118, 120, 124, 180})
        _, meta = self.sample(raw, span=120, start=100, budget=4)
        self.assertEqual(meta["flash_count"], 1)
        self.assertEqual(meta["highlight_seconds"], 160.5)
        # The clip hint uses the whole preview, even if the image cap is one.
        _, tiny = self.sample(raw, span=120, start=100, budget=1)
        self.assertEqual(tiny["highlight_seconds"], meta["highlight_seconds"])

    def test_motion_gets_more_seeks_than_quiet_or_sparse_regions(self):
        raw = cuts(180, {*range(4, 60, 2), 80, 85, 90, 95, 100, 140})
        points, meta = self.sample(raw, budget=20)
        counts = [sum(left <= t < left + 60 for t in points) for left in (0, 60, 120)]
        self.assertGreater(counts[0], counts[1])
        self.assertGreater(counts[1], counts[2])
        self.assertIn(140, points)
        self.assertIn(95, points)
        self.assertEqual(meta["segment_count"], 3)

    def test_cluster_is_spaced_and_leaves_room_for_another_cut(self):
        points, meta = self.sample(cuts(720, {*range(40, 57), 408}), span=180, budget=10)
        self.assertLessEqual(sum(10 <= t <= 14 for t in points), 1)
        self.assertIn(102, points)
        self.assertGreater(meta["saved_count"], 0)
        self.assertTrue(10 <= meta["highlight_seconds"] <= 14)

    def test_gradual_change_accumulates_instead_of_looking_static(self):
        raw = b"".join(bytes([i] * 3) for i in range(180))
        points, meta = self.sample(raw)
        self.assertGreater(meta["scene_count"], 3)
        self.assertGreater(meta["refined_count"], 0)
        self.assertTrue(any(50 < t < 90 for t in points))

    def test_local_change_detected_but_isolated_pixel_noise_is_ignored(self):
        black = bytes(64 * 36 * 3)
        noisy = b"\xff\xff\xff" + black[3:]
        region = bytearray(black)
        for y in range(8):
            offset = 64 * 3 * y
            region[offset : offset + 24] = bytes([255]) * 24
        points, meta = self.sample(
            black * 20 + noisy * 20 + bytes(region) * 20, span=60, size=(64, 36)
        )
        self.assertEqual(meta["scene_count"], 1)
        self.assertIn(40, points)
        self.assertNotIn(20, points)

    def test_camera_cuts_evenly_distributed_when_the_budget_is_sparse(self):
        points, meta = self.sample(cuts(720, range(0, 720, 3)), span=3600, budget=24)
        self.assertEqual(len(points), 24)
        self.assertEqual(meta["segment_count"], 60)
        self.assertEqual({int(p // 600) for p in points}, set(range(6)))
        self.assertGreater(meta["refined_count"], 0)

    def test_budget_of_one_or_two_preserves_original_guard_points(self):
        for budget in (1, 2):
            points, meta = self.sample(cuts(180, {12, 21, 56, 140}), budget=budget)
            self.assertEqual(points, plan(budget=budget))
            self.assertEqual(meta["refined_count"], 0)

    def test_invalid_or_short_probes_preserve_plan_without_fabricating_activity(self):
        for raw, expected, size in (
            (b"", None, (1, 1)),
            (bytes(3 * 3), 3, (1, 1)),
            (bytes(33), 10, (1, 1)),
            (bytes(32), None, (1, 1)),
            (bytes(89 * 3), 100, (1, 1)),
            (bytes(30), True, (1, 1)),
            (bytes(30), 10, (-1, 3)),
            (bytes(30), 10, (1, 0)),
            (None, None, (1, 1)),
        ):
            with self.subTest(n=len(raw or b""), expected=expected, size=size):
                points, meta = self.sample(raw, size=size, expected=expected)
                self.assertEqual(points, plan())
                self.assertEqual(meta["actual_mode"], "uniform")
                self.assertTrue(meta["probe_failed"])
                self.assertTrue(meta["fallback_reason"])
                self.assertIsNone(meta["highlight_seconds"])

    def test_invalid_probe_scope_is_never_interpolated(self):
        for start, end in ((0, 0), (1, 0), (-1, 180), (0, math.inf), (math.nan, 1)):
            points, meta = adaptive_points(plan(), start, end, bytes(90), 1, 1)
            self.assertEqual(points, plan())
            self.assertTrue(meta["probe_failed"])
            json.dumps(meta, allow_nan=False)
        self.assertEqual(adaptive_points([], 0, 10, bytes(300), 1, 1)[0], [])

    def test_reproducible_output_for_uneven_intervals_and_high_density(self):
        rng = random.Random(42)
        for span, budget in ((0.25, 3), (15.234, 12), (49.9, 47), (720, 240), (5501.34, 60)):
            raw = rng.randbytes(720 * 3)
            args = dict(span=span, budget=budget, start=13.001)
            self.assertEqual(self.sample(raw, **args), self.sample(raw, **args))
