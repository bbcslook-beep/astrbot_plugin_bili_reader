"""Exercise real Pillow input packing and the model call boundary offline."""

from __future__ import annotations

import base64
import io
import json
import random
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.models import VideoInfo
from astrbot_plugin_bili_reader.sheets import pack_images
from astrbot_plugin_bili_reader.vision import VisionBridge
from astrbot_plugin_bili_reader.visual import VisualFrame, VisualResult


def frame(index, color="red", size=(720, 480)):
    with (
        Image.frombytes("L", size, random.Random(index).randbytes(size[0] * size[1])) as gray,
        gray.convert("RGB") as image,
        io.BytesIO() as output,
    ):
        width, height = size
        ImageDraw.Draw(image).rectangle(
            (width // 4, height // 4, 3 * width // 4, 3 * height // 4), fill=color
        )
        image.save(output, "PNG")
        raw = output.getvalue()
    return VisualFrame(
        index + 0.125,
        "data:image/png;base64," + base64.b64encode(raw).decode("ascii"),
        index + 0.5,
        "video",
        *size,
        "image/png",
        len(raw),
    )


class SheetTests(unittest.TestCase):
    def test_four_frames_preserve_grid_order_reduce_bytes_and_keep_tail(self):
        frames = [
            frame(i, color) for i, color in enumerate(("red", "lime", "blue", "yellow", "cyan"), 1)
        ]
        result = pack_images(frames, "sheet", "这段主要发生了什么？")
        packed, tail = result.images
        self.assertEqual(packed.frame_indices, (1, 2, 3, 4))
        self.assertEqual(tail.url, frames[-1].image_url)
        self.assertLess(result.metadata()["input_bytes"], result.metadata()["original_bytes"])
        raw = base64.b64decode(packed.url.split(",", 1)[1])
        self.assertLess(len(raw), 512 * 1024)
        with Image.open(io.BytesIO(raw)) as image:
            self.assertLessEqual(max(image.size), 1280)
            samples = [
                image.getpixel((int(image.width * x), int(image.height * y)))
                for x, y in ((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75))
            ]
            color_bits = [tuple(int(value > 128) for value in rgb) for rgb in samples]
        self.assertEqual(color_bits, [(1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 0)])

    def test_explicit_ocr_keeps_original_images_and_resolution(self):
        frames = [frame(1, size=(256, 176)), frame(2, size=(256, 176))]
        for question in (
            "00:30 屏幕里写的是什么？",
            "这个角落的小字能看清吗？",
            "帮我OCR一下画面",
            "做ocr识别",
            "做ＯＣＲ识别",
            "What text is visible?",
        ):
            with self.subTest(question=question):
                result = pack_images(frames, "sheet", question)
                self.assertEqual(result.urls, tuple(item.image_url for item in frames))
                self.assertEqual(result.metadata()["reason"], "detail_question")

    def test_unreadable_frame_does_not_drop_timestamps_or_expand_payload(self):
        frames = [frame(1, size=(128, 96)), VisualFrame(2, "data:image/png;base64,not-a-picture")]
        result = pack_images(frames, "sheet", "看一下")
        self.assertEqual(result.urls, tuple(item.image_url for item in frames))
        self.assertEqual(result.metadata()["reason"], "sheet_budget_or_decode")


class SheetRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = SimpleNamespace(
            get_all_providers=lambda: [],
            get_current_chat_provider_id=AsyncMock(return_value="vision"),
            llm_generate=AsyncMock(return_value=SimpleNamespace(completion_text="一段画面证据")),
        )
        original = frame(1, size=(256, 176))
        self.frames = [
            VisualFrame(
                i + 0.125, original.image_url, i + 0.5, "video", original.width, original.height
            )
            for i in range(1, 37)
        ]
        self.result = VisualResult(frames=self.frames, source="video")
        self.bridge = VisionBridge(
            self.context,
            SimpleNamespace(settings=lambda: {"visual_layout": "sheet"}),
            SimpleNamespace(capture=AsyncMock(return_value=self.result)),
        )
        self.info = VideoInfo("BV1xx411c7mD", 1, 2, 1, "标题", "作者", 60)

    async def test_preview_batches_by_packed_inputs_and_preserves_actual_timestamp_mapping(self):
        self.bridge.on_usage = Mock()
        self.context.llm_generate.return_value.usage = SimpleNamespace(
            input=120, output=30, total=150
        )
        evidence = await self.bridge.read(self.info, "概括视频内容", preview=True)
        self.assertIs(evidence.result.frames, self.frames)
        calls = [call.kwargs for call in self.context.llm_generate.await_args_list]
        self.assertEqual([len(call["image_urls"]) for call in calls], [8, 1])
        records = self.bridge.on_usage.call_args_list
        self.assertEqual([call.kwargs["images"] for call in records], [8, 1])
        self.assertEqual([call.kwargs["frames"] for call in records], [32, 4])
        self.assertEqual(
            sum(call.kwargs["media_bytes"] for call in records), evidence.packing["input_bytes"]
        )
        last = json.loads(calls[-1]["prompt"].split("\n", 1)[1])
        self.assertEqual(last["packing"]["images"][0]["frame_indices"], [33, 34, 35, 36])
        self.assertEqual(last["frames"][-1]["actual_seconds"], 36.125)
        self.assertEqual(last["frames"][-1]["requested_seconds"], 36.5)
        self.assertIn("帧33–36", evidence.description)
        self.assertEqual(
            evidence.usage, {"prompt_tokens": 240, "output_tokens": 60, "total_tokens": 300}
        )

    async def test_direct_uses_packed_inputs_without_generating_an_extra_description(self):
        evidence = await self.bridge.read(self.info, "概括视频内容", umo="group")
        self.assertTrue(evidence.direct)
        self.assertEqual(len(evidence.image_urls), 9)
        self.assertEqual(evidence.packing["frame_count"], 36)
        self.assertIs(evidence.result.frames, self.frames)
        self.context.llm_generate.assert_not_awaited()
