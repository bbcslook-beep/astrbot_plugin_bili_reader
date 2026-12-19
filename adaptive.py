"""Allocate a bounded frame budget using an equally spaced RGB preview."""

from __future__ import annotations

import math
from collections import Counter

from PIL import Image, ImageChops

_CHANGE = 8
_DRIFT = 18


def _changes(raw, width, height, frames):
    """Compare luminance and colour at the original resolution before pooling."""
    stride = width * height * 3
    grid = max(1, min(4, width // 8)), max(1, min(3, height // 8))

    def image(i):
        return Image.frombytes("RGB", (width, height), raw[i * stride : (i + 1) * stride])

    def difference(i, j):
        with image(i) as left, image(j) as right, ImageChops.difference(left, right) as diff:
            with diff.resize(grid, Image.Resampling.BOX) as tiles:
                rgb = tiles.tobytes()
        # Retain local motion, such as part of a slide changing. Pool each
        # region before taking the maximum so a few noisy pixels do not win.
        local = max(sum(rgb[k : k + 3]) for k in range(0, len(rgb), 3)) / 3
        return max(sum(rgb) / len(rgb), local / 3)

    delta = [0.0] + [difference(i - 1, i) for i in range(1, frames)] + [0.0]
    changes, flashes, reference = [], 0, 0
    for i in range(1, frames):
        strength = delta[i]
        # Suppress both edges of an isolated A-B-A flash. Keep repeated cuts.
        if (
            i + 1 < frames
            and delta[i - 1] < _CHANGE <= strength
            and delta[i + 1] >= _CHANGE > delta[i + 2]
            and difference(i - 1, i + 1) < _CHANGE
        ):
            delta[i + 1] = 0
            flashes += 1
            continue
        if strength < _CHANGE:
            # Slow pans and gradual transitions may be invisible in adjacent frames.
            if i == reference + 1 or difference(reference, i) < _DRIFT:
                continue
            strength = _CHANGE
        reference = i
        # A single hard cut should not outweigh a whole sequence of motion.
        changes.append((i, 1 + min(1.0, strength / 48)))
    return changes, flashes


def _highlight(candidates):
    """Center the busiest six-second cluster, even across a segment boundary."""
    left, power = 0, 0.0
    best, center = None, None
    for right, (point, _, strength) in enumerate(candidates):
        power += strength
        while point - candidates[left][0] > 6:
            power -= candidates[left][2]
            left += 1
        duration = point - candidates[left][0]
        # More changes beat a single strong cut. Break equivalent ties in
        # favour of tighter bursts, then use the earliest one.
        rank = right - left + 1, round(power, 5), -round(duration, 5)
        if best is None or rank > best:
            best, center = rank, point - duration / 2
    return center


def _refine(anchors, budget, candidates, spacing):
    """Weighted fair allocation between segments, then prefer well-spaced frames."""
    activity = Counter()
    allocated = Counter()
    for _, segment, strength in candidates:
        activity[segment] += strength
    weights = {segment: math.sqrt(value) for segment, value in activity.items()}
    distances = {t: min(abs(t - p) for p in anchors) for t, _, _ in candidates}
    selected = list(anchors)
    while len(selected) < budget:
        # Dividing by successive odd numbers gives an active segment more
        # chances without starving segments that contain just a few changes.
        def priority(item):
            t, segment, strength = item
            share = weights[segment] / (1 + 2 * allocated[segment])
            return share, strength * math.sqrt(distances[t]), -t

        choice = max(
            (item for item in candidates if distances[item[0]] >= spacing),
            key=priority,
            default=None,
        )
        if choice is None:
            break
        point, segment, _ = choice
        selected.append(point)
        allocated[segment] += 1
        for t in distances:
            distances[t] = min(distances[t], abs(t - point))
    return sorted(selected)


def adaptive_points(
    plan: list[float],
    start: float,
    end: float,
    raw: bytes,
    width: int,
    height: int,
    *,
    expected_count: int | None = None,
) -> tuple[list[float], dict]:
    """Sample only overviews/ranges. The original schedule bounds all high-resolution seeks.

    Probe i occurs at start + i * (end - start) / expected_count. A short tail
    may be missing, but the decoded prefix must never stretch over the entire span.
    """

    def fallback():
        return list(plan), {
            "actual_mode": "uniform",
            "fallback_reason": "画面探测数据不足或不完整，已保留均匀采样。",
            "probe_failed": True,
            "scene_count": 0,
            "segment_count": 0,
            "static_segments": 0,
            "base_count": len(plan),
            "refined_count": 0,
            "saved_count": 0,
            "flash_count": 0,
            "highlight_seconds": None,
        }

    if (
        not plan
        or not math.isfinite(start)
        or not math.isfinite(end)
        or not 0 <= start < end
        or type(width) is not int
        or type(height) is not int
        or width < 1
        or height < 1
        or not isinstance(raw, bytes)
    ):
        return fallback()
    decoded, partial = divmod(len(raw), width * height * 3)
    count = decoded if expected_count is None else expected_count
    if (
        partial
        or decoded < 4
        or type(count) is not int
        or decoded > count
        or decoded * 10 < count * 9
    ):
        return fallback()

    span = end - start
    step = span / count
    budget = len(plan)
    segments = max(1, math.ceil(span / 60))
    # Distribute guards over the entire original plan. For capped long videos
    # reserve at least half the budget for motion, retaining both outer guards.
    base_count = min(budget, max(2, min(segments + 1, (budget + 1) // 2)))
    anchors = [plan[round(i * (budget - 1) / max(1, base_count - 1))] for i in range(base_count)]
    changes, flashes = _changes(raw, width, height, decoded)
    candidates = [
        (start + i * step, i * segments // count, strength)
        for i, strength in changes
        if start < start + i * step < end
    ]
    # A burst occupying a fraction of a second cannot consume all remaining slots.
    spacing = max(0.95 * step, 0.4 * span / (budget + 1))
    points = _refine(anchors, budget, candidates, spacing)
    active = len({segment for _, segment, _ in candidates})
    return points, {
        "actual_mode": "adaptive",
        "scene_count": len(candidates),
        "segment_count": segments,
        "static_segments": segments - active,
        "base_count": base_count,
        "refined_count": len(points) - base_count,
        "saved_count": budget - len(points),
        "flash_count": flashes,
        "highlight_seconds": _highlight(candidates),
    }
