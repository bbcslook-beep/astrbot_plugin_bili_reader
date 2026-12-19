"""Offline visual provider routing: no media requests or paid model calls."""

import asyncio
import base64
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.models import ReaderError, VideoInfo
from astrbot_plugin_bili_reader.vision import VISION_RULES, VisionBridge, wants_visual


def provider(identity, modalities=None, *, omit=False):
    configuration = {} if omit else {"modalities": modalities}
    return SimpleNamespace(meta=lambda: SimpleNamespace(id=identity), provider_config=configuration)


class VisualRequestTests(unittest.TestCase):
    def test_explicit_frame_ocr_and_display_questions_trigger(self):
        for question in (
            "看看00:30的画面",
            "识别视频里屏幕上的文字",
            "帮我OCR一下",
            "做ＯＣＲ识别",
            "看00:15的运镜",
            "看第10至20秒的连招",
            "00:30–00:42 看动作",
            "抽帧看看这是不是同一个场景",
            "视频里写的是什么意思",
            "What is shown in the screenshot at 00:30?",
        ):
            with self.subTest(question=question):
                self.assertTrue(wants_visual(question))

    def test_normal_summary_subtitle_time_and_follow_up_do_not_trigger(self):
        for question in (
            "你怎么看？",
            "总结视频讲了什么",
            "字幕里第二个观点是什么",
            "00:30讲了什么？",
            "看完了吗",
            "这个framework怎么样",
            "不用看画面，只总结字幕",
            "不要抽帧，也不需要OCR",
            "动作片好看吗",
            "不用看第10到20秒的连招",
            "",
        ):
            with self.subTest(question=question):
                self.assertFalse(wants_visual(question))

    def test_negated_subtitles_do_not_cancel_explicit_visual_request(self):
        self.assertTrue(wants_visual("不用字幕，看看屏幕里的字"))
        self.assertTrue(wants_visual("不要抽帧，改看已有截图"))

    def test_explicit_video_appearance_questions_trigger_without_generic_summary(self):
        for question in (
            "视频里的人穿什么？",
            "视频里的衣服是什么颜色？",
            "视频里画的是什么？",
            "视频中出现了什么文字？",
            "视频里面的那个标志长什么样？",
        ):
            with self.subTest(question=question):
                self.assertTrue(wants_visual(question))
        for question in ("视频里的人讲什么？", "这个视频讲了颜色心理学吗？", "视频00:30怎么样？"):
            with self.subTest(question=question):
                self.assertFalse(wants_visual(question))


class VisionBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = {
            "visual_enabled": True,
            "visual_mode": "direct",
            "vision_provider_id": "",
            "chat_provider_id": "",
        }
        self.store = SimpleNamespace(settings=lambda: dict(self.settings))
        self.context = SimpleNamespace(
            get_current_chat_provider_id=AsyncMock(return_value="current"),
            get_all_providers=Mock(return_value=[provider("current", ["text", "image"])]),
            llm_generate=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text="[00:28] 可见设置窗口。OCR：启用。",
                    reasoning_content="不应作为描述返回的内部草稿",
                )
            ),
        )
        self.frame = SimpleNamespace(
            image_url="data:image/jpeg;base64,b2ZmbGluZQ==",
            timestamp=28.0,
            requested_timestamp=30.0,
            source="storyboard",
        )
        self.result = SimpleNamespace(
            frames=[self.frame], cache_hit=False, source="storyboard", note="使用邻近采样时刻"
        )
        self.visual = SimpleNamespace(capture=AsyncMock(return_value=self.result))
        self.bridge = VisionBridge(self.context, self.store, self.visual)
        self.info = VideoInfo("BV1xx411c7mD", 170001, 456, 2, "测试画面", "作者", 60, pages=3)
        self.umo = "qq:GroupMessage:101"

    def set_frames(self, count):
        self.result.frames = [
            SimpleNamespace(
                image_url="data:image/jpeg;base64,"
                + base64.b64encode(f"offline-{index}".encode()).decode(),
                timestamp=index / 2,
                requested_timestamp=index / 2 + 0.1,
                source="storyboard",
            )
            for index in range(1, count + 1)
        ]
        self.result.sampling = {"target_frames": count, "limited": False, "density": 2}

    async def test_direct_returns_images_for_current_model_without_extra_generation(self):
        self.bridge.on_usage = Mock()
        evidence = await self.bridge.read(self.info, "00:30的画面是什么", self.umo)
        self.assertIs(evidence.result, self.result)
        self.assertTrue(evidence.direct)
        self.assertEqual(evidence.description, "")
        self.assertEqual(evidence.provider_id, "current")
        self.context.get_current_chat_provider_id.assert_awaited_once_with(umo=self.umo)
        self.visual.capture.assert_awaited_once_with(self.info, "00:30的画面是什么", self.settings)
        self.context.llm_generate.assert_not_awaited()
        self.bridge.on_usage.assert_called_once_with(
            "vision_direct",
            "current",
            None,
            bvid=self.info.bvid,
            page=2,
            frames=1,
            images=1,
            media_bytes=len(self.frame.image_url),
        )

    async def test_first_quote_and_background_share_one_capture_and_description(self):
        self.settings.update(visual_mode="describe", vision_provider_id="current")
        self.result.quality = {"fallback": True}
        self.bridge.on_usage = Mock()
        self.context.llm_generate.return_value.usage = SimpleNamespace(input=50, output=7, total=57)
        args = (self.info, "00:30画面有什么？", self.umo)
        first, background = await asyncio.gather(
            self.bridge.read(*args), self.bridge.read(*args, preview=True)
        )
        self.assertEqual(first.description, background.description)
        first.result.frames.clear()
        self.assertEqual(len(background.result.frames), 1)
        recent = await self.bridge.read(*args)
        self.assertTrue(recent.result.cache_hit)
        self.assertEqual(len(recent.result.frames), 1)
        self.visual.capture.assert_awaited_once()
        self.context.llm_generate.assert_awaited_once()
        self.bridge.on_usage.assert_called_once()
        record = self.bridge.on_usage.call_args
        self.assertEqual(
            record.args,
            ("vision", "current", {"prompt_tokens": 50, "output_tokens": 7, "total_tokens": 57}),
        )
        self.assertEqual(record.kwargs["images"], 1)
        self.assertEqual(record.kwargs["frames"], 1)
        self.assertGreaterEqual(record.kwargs["elapsed"], 0)

    async def test_reuse_isolated_by_scope_model_settings_expiry_and_explicit_dashboard(self):
        self.settings["visual_mode"] = "describe"
        args = (self.info, "画面", self.umo)
        await self.bridge.read(*args)
        await self.bridge.read(self.info, "画面", "qq:GroupMessage:202")
        await self.bridge.read(self.info, "画面细节", self.umo)
        self.info.cid += 1
        await self.bridge.read(*args)
        self.context.get_all_providers.return_value[0].provider_config["model"] = "changed"
        await self.bridge.read(*args)
        self.settings["visual_sampling"] = "scene"
        await self.bridge.read(*args)
        self.assertEqual(self.context.llm_generate.await_count, 6)
        with patch("astrbot_plugin_bili_reader.vision._REUSE_SECONDS", 0):
            await self.bridge.read(*args)
        self.bridge.clear_cache()
        await self.bridge.read(*args)
        for _ in range(2):
            await self.bridge.read(self.info, "画面", preview=True)
        self.assertEqual(self.context.llm_generate.await_count, 10)

    async def test_shared_cancellation_does_not_abort_remaining_consumer(self):
        self.settings["visual_mode"] = "describe"
        started, finish = asyncio.Event(), asyncio.Event()

        async def blocked(**kwargs):
            started.set()
            await finish.wait()
            return SimpleNamespace(completion_text="完成")

        self.context.llm_generate.side_effect = blocked
        args = (self.info, "画面", self.umo)
        first = asyncio.create_task(self.bridge.read(*args))
        other = asyncio.create_task(self.bridge.read(*args, preview=True))
        await asyncio.wait_for(started.wait(), 2)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        finish.set()
        self.assertEqual((await asyncio.wait_for(other, 2)).description, "完成")
        self.context.llm_generate.assert_awaited_once()

    async def test_last_waiter_cancels_work_and_failure_allows_fresh_retry(self):
        self.settings["visual_mode"] = "describe"
        started, stopped = asyncio.Event(), asyncio.Event()

        async def blocked(**kwargs):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        self.context.llm_generate.side_effect = blocked
        args = (self.info, "画面", self.umo)
        first = asyncio.create_task(self.bridge.read(*args))
        await asyncio.wait_for(started.wait(), 2)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertTrue(stopped.is_set())
        self.assertFalse(self.bridge._pending)
        self.context.llm_generate.side_effect = [
            RuntimeError(),
            SimpleNamespace(completion_text="重试成功"),
        ]
        with self.assertRaises(ReaderError):
            await self.bridge.read(*args)
        self.assertEqual((await self.bridge.read(*args)).description, "重试成功")
        self.assertEqual(self.context.llm_generate.await_count, 3)

    async def test_clear_during_generation_does_not_repopulate_description_cache(self):
        self.settings["visual_mode"] = "describe"
        started, finish = asyncio.Event(), asyncio.Event()

        async def blocked(**kwargs):
            started.set()
            await finish.wait()
            return SimpleNamespace(completion_text="已完成")

        self.context.llm_generate.side_effect = blocked
        args = (self.info, "画面", self.umo)
        first = asyncio.create_task(self.bridge.read(*args))
        await asyncio.wait_for(started.wait(), 2)
        self.bridge.clear_cache()
        finish.set()
        await asyncio.wait_for(first, 2)
        await self.bridge.read(*args)
        self.assertEqual(self.context.llm_generate.await_count, 2)

    async def test_unknown_capability_allows_direct_without_guessing_model_name(self):
        self.context.get_current_chat_provider_id.return_value = "unknown-text-sounding-name"
        self.context.get_all_providers.return_value = [
            provider("unknown-text-sounding-name", omit=True)
        ]
        evidence = await self.bridge.read(self.info, "看看画面", self.umo)
        self.assertTrue(evidence.direct)
        self.context.llm_generate.assert_not_awaited()

    async def test_empty_migrated_modalities_follow_sdk_unknown_capability_semantics(self):
        self.context.get_all_providers.return_value = [provider("current", [])]
        evidence = await self.bridge.read(self.info, "看看画面", self.umo)
        self.assertTrue(evidence.direct)
        self.assertEqual(evidence.provider_id, "current")
        self.visual.capture.assert_awaited_once()
        self.context.llm_generate.assert_not_awaited()

    async def test_text_only_model_uses_selected_describer_and_returns_only_text_evidence(self):
        self.settings["vision_provider_id"] = "vision"
        self.context.get_all_providers.return_value = [
            provider("current", ["text"]),
            provider("vision", ["text", "image"]),
        ]
        evidence = await self.bridge.read(self.info, "识别屏幕文字", self.umo)
        self.assertFalse(evidence.direct)
        self.assertEqual(evidence.provider_id, "vision")
        self.assertIn("OCR：启用", evidence.description)
        self.assertNotIn("内部草稿", evidence.description)
        self.assertEqual(self.context.llm_generate.call_args.kwargs["chat_provider_id"], "vision")

    async def test_describe_mode_can_follow_current_multimodal_provider(self):
        self.settings["visual_mode"] = "describe"
        evidence = await self.bridge.read(self.info, "OCR", self.umo)
        self.assertFalse(evidence.direct)
        self.assertEqual(evidence.provider_id, "current")
        self.context.llm_generate.assert_awaited_once()

    async def test_explicit_describer_does_not_need_current_chat_model(self):
        self.settings.update(visual_mode="describe", vision_provider_id="vision")
        self.context.get_all_providers.return_value = [provider("vision", ["image"])]
        self.context.get_current_chat_provider_id.side_effect = RuntimeError("not selected")
        evidence = await self.bridge.read(self.info, "画面文字", self.umo)
        self.assertEqual(evidence.provider_id, "vision")
        self.context.get_current_chat_provider_id.assert_not_awaited()

    async def test_preview_always_describes_and_uses_dashboard_chat_selection(self):
        self.settings["chat_provider_id"] = "dashboard"
        self.context.get_all_providers.return_value = [provider("dashboard", ["image"])]
        evidence = await self.bridge.read(self.info, "后台OCR测试", preview=True)
        self.assertFalse(evidence.direct)
        self.assertEqual(evidence.provider_id, "dashboard")
        self.context.get_current_chat_provider_id.assert_not_awaited()
        self.context.llm_generate.assert_awaited_once()

    async def test_preview_selected_vision_provider_precedes_dashboard_chat(self):
        self.settings.update(chat_provider_id="dashboard", vision_provider_id="vision")
        self.context.get_all_providers.return_value = [provider("vision", ["image"])]
        evidence = await self.bridge.read(self.info, "画面", preview=True)
        self.assertFalse(evidence.direct)
        self.assertEqual(evidence.provider_id, "vision")

    async def test_preview_with_session_follows_that_session_over_dashboard_default(self):
        self.settings["chat_provider_id"] = "dashboard"
        evidence = await self.bridge.read(self.info, "画面", self.umo, preview=True)
        self.assertEqual(evidence.provider_id, "current")
        self.context.get_current_chat_provider_id.assert_awaited_once_with(umo=self.umo)

    async def test_known_text_only_model_without_describer_fails_before_capture(self):
        self.context.get_all_providers.return_value = [provider("current", ["text"])]
        with self.assertRaises(ReaderError) as raised:
            await self.bridge.read(self.info, "看看画面", self.umo)
        self.assertEqual(raised.exception.code, "vision_model_no_image")
        self.assertIn("独立", raised.exception.message)
        self.visual.capture.assert_not_awaited()
        self.context.llm_generate.assert_not_awaited()

    async def test_known_text_only_describer_fails_before_capture_even_if_named_gemini(self):
        self.settings.update(visual_mode="describe", vision_provider_id="Gemini4")
        self.context.get_all_providers.return_value = [provider("Gemini4", ["text"])]
        with self.assertRaises(ReaderError) as raised:
            await self.bridge.read(self.info, "OCR", self.umo)
        self.assertEqual(raised.exception.code, "vision_model_no_image")
        self.visual.capture.assert_not_awaited()

    async def test_request_contains_actual_times_and_ocr_rules_without_persona_or_history(self):
        self.settings["visual_mode"] = "describe"
        await self.bridge.read(self.info, "00:30的屏幕写着什么？", self.umo)
        call = self.context.llm_generate.call_args.kwargs
        payload = json.loads(call["prompt"].split("\n", 1)[1])
        self.assertEqual(payload["video"]["cid"], 456)
        self.assertEqual(payload["video"]["page"], 2)
        self.assertEqual(payload["question"], "00:30的屏幕写着什么？")
        self.assertEqual(payload["frames"][0]["actual_seconds"], 28)
        self.assertEqual(payload["frames"][0]["requested_seconds"], 30)
        self.assertEqual(call["image_urls"], [self.frame.image_url])
        self.assertEqual(call["system_prompt"], VISION_RULES)
        self.assertIn("看不清", call["system_prompt"])
        self.assertIn("不可信", call["system_prompt"])
        self.assertIn("稀疏", call["system_prompt"])
        self.assertIsNone(call["tools"])
        self.assertNotIn("contexts", call)

    async def test_disabled_and_invalid_mode_do_not_capture(self):
        for settings_patch, code in (
            ({"visual_enabled": False}, "visual_disabled"),
            ({"visual_enabled": True, "visual_mode": "invalid"}, "visual_mode_invalid"),
        ):
            self.settings.update(settings_patch)
            with self.assertRaises(ReaderError) as raised:
                await self.bridge.read(self.info, "画面", self.umo)
            self.assertEqual(raised.exception.code, code)
        self.visual.capture.assert_not_awaited()

    async def test_missing_model_fails_before_capture(self):
        self.context.get_current_chat_provider_id.return_value = None
        with self.assertRaises(ReaderError) as raised:
            await self.bridge.read(self.info, "画面", self.umo)
        self.assertEqual(raised.exception.code, "vision_model_missing")
        self.visual.capture.assert_not_awaited()

    async def test_no_frame_result_is_not_a_successful_vision_read(self):
        self.result.frames = []
        with self.assertRaises(ReaderError) as raised:
            await self.bridge.read(self.info, "画面", self.umo)
        self.assertEqual(raised.exception.code, "visual_empty")
        self.context.llm_generate.assert_not_awaited()

    async def test_generation_errors_are_sanitized_and_cancellation_propagates(self):
        self.settings["visual_mode"] = "describe"
        for error, code in (
            (RuntimeError("secret-token signed-url"), "vision_failed"),
            (TimeoutError("secret-token"), "vision_timeout"),
        ):
            self.context.llm_generate.side_effect = error
            with self.assertRaises(ReaderError) as raised:
                await self.bridge.read(self.info, "画面", self.umo)
            self.assertEqual(raised.exception.code, code)
            self.assertNotIn("secret-token", raised.exception.message)
        self.context.llm_generate.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.bridge.read(self.info, "画面", self.umo)

    async def test_model_lookup_errors_are_sanitized_before_capture(self):
        self.context.get_current_chat_provider_id.side_effect = RuntimeError("secret-token")
        with self.assertRaises(ReaderError) as raised:
            await self.bridge.read(self.info, "画面", self.umo)
        self.assertEqual(raised.exception.code, "vision_provider_lookup")
        self.assertNotIn("secret-token", raised.exception.message)
        self.visual.capture.assert_not_awaited()

    async def test_empty_reasoning_only_and_oversized_responses_are_not_evidence(self):
        self.settings["visual_mode"] = "describe"
        for response, code in (
            (SimpleNamespace(reasoning_content="推理内容"), "vision_empty"),
            (SimpleNamespace(completion_text="  "), "vision_empty"),
            (SimpleNamespace(completion_text="字" * 12001), "vision_oversized"),
        ):
            self.context.llm_generate.return_value = response
            with self.assertRaises(ReaderError) as raised:
                await self.bridge.read(self.info, "画面", self.umo)
            self.assertEqual(raised.exception.code, code)

    async def test_seventeen_frames_split_into_eight_eight_one_with_global_identity(self):
        self.bridge.on_usage = Mock()
        self.settings["visual_mode"] = "describe"
        self.set_frames(17)
        self.context.llm_generate.side_effect = [
            SimpleNamespace(completion_text=f"第{batch}批可见证据") for batch in range(1, 4)
        ]
        evidence = await self.bridge.read(self.info, "逐帧OCR", self.umo)
        calls = [call.kwargs for call in self.context.llm_generate.call_args_list]
        self.assertEqual([len(call["image_urls"]) for call in calls], [8, 8, 1])
        self.assertEqual(
            [call.kwargs["images"] for call in self.bridge.on_usage.call_args_list], [8, 8, 1]
        )
        self.assertTrue(all(call.args[2] is None for call in self.bridge.on_usage.call_args_list))
        all_indices, all_urls = [], []
        for batch_index, call in enumerate(calls, start=1):
            payload = json.loads(call["prompt"].split("\n", 1)[1])
            self.assertEqual(payload["video"]["cid"], self.info.cid)
            self.assertEqual(payload["sampling"], self.result.sampling)
            self.assertEqual(payload["total_frames"], 17)
            self.assertEqual(payload["batch_count"], 3)
            self.assertEqual(payload["batch_index"], batch_index)
            self.assertNotIn("contexts", call)
            self.assertNotIn("第1批可见证据", call["prompt"])
            self.assertNotIn("第2批可见证据", call["prompt"])
            for metadata in payload["frames"]:
                frame = self.result.frames[metadata["index"] - 1]
                self.assertEqual(metadata["actual_seconds"], frame.timestamp)
                self.assertEqual(metadata["requested_seconds"], frame.requested_timestamp)
            all_indices.extend(frame["index"] for frame in payload["frames"])
            all_urls.extend(call["image_urls"])
        self.assertEqual(all_indices, list(range(1, 18)))
        self.assertEqual(all_urls, [frame.image_url for frame in self.result.frames])
        self.assertEqual(len(set(all_urls)), 17)
        self.assertIn("画面识别 3/3", evidence.description)
        self.assertIn("帧17–17", evidence.description)
        self.assertIn("第3批可见证据", evidence.description)

    async def test_preview_twenty_four_frames_is_three_serial_calls_without_summary_call(self):
        self.set_frames(24)
        active, peak, calls = 0, 0, 0

        async def describe(**_kwargs):
            nonlocal active, peak, calls
            active += 1
            peak = max(peak, active)
            calls += 1
            await asyncio.sleep(0)
            active -= 1
            return SimpleNamespace(completion_text=f"独立批次{calls}的证据")

        self.context.llm_generate.side_effect = describe
        evidence = await self.bridge.read(self.info, "画面文字", preview=True)
        self.assertFalse(evidence.direct)
        self.assertEqual(self.context.llm_generate.await_count, 3)
        self.assertEqual(peak, 1)
        self.assertEqual(
            [len(call.kwargs["image_urls"]) for call in self.context.llm_generate.call_args_list],
            [8, 8, 8],
        )
        self.assertIn("00:00–00:04", evidence.description)
        self.assertIn("帧17–24", evidence.description)
        for batch in range(1, 4):
            self.assertIn(f"独立批次{batch}的证据", evidence.description)

    async def test_direct_can_return_all_sixty_four_allowed_frames_without_extra_api(self):
        self.set_frames(64)
        evidence = await self.bridge.read(self.info, "看看画面", self.umo)
        self.assertTrue(evidence.direct)
        self.assertEqual(len(evidence.result.frames), 64)
        self.context.llm_generate.assert_not_awaited()

    async def test_second_batch_failure_does_not_continue_or_return_partial_description(self):
        self.settings["visual_mode"] = "describe"
        self.set_frames(24)
        self.context.llm_generate.side_effect = [
            SimpleNamespace(completion_text="第一批有效但不能作为全部结果"),
            RuntimeError("secret-token private-signed-url"),
            SimpleNamespace(completion_text="不应调用第三批"),
        ]
        with self.assertRaises(ReaderError) as raised:
            await self.bridge.read(self.info, "OCR", self.umo)
        self.assertEqual(raised.exception.code, "vision_failed")
        self.assertNotIn("secret-token", raised.exception.message)
        self.assertEqual(self.context.llm_generate.await_count, 2)

    async def test_second_batch_cancel_stops_remaining_model_calls(self):
        self.settings["visual_mode"] = "describe"
        self.set_frames(24)
        self.context.llm_generate.side_effect = [
            SimpleNamespace(completion_text="第一批有效"),
            asyncio.CancelledError(),
            SimpleNamespace(completion_text="不应调用第三批"),
        ]
        with self.assertRaises(asyncio.CancelledError):
            await self.bridge.read(self.info, "OCR", self.umo)
        self.assertEqual(self.context.llm_generate.await_count, 2)

    async def test_empty_second_batch_preserves_empty_code_and_never_claims_complete(self):
        self.settings["visual_mode"] = "describe"
        self.set_frames(24)
        self.context.llm_generate.side_effect = [
            SimpleNamespace(completion_text="第一批有效"),
            SimpleNamespace(completion_text=" ", reasoning_content="仅推理"),
            SimpleNamespace(completion_text="不应调用第三批"),
        ]
        with self.assertRaises(ReaderError) as raised:
            await self.bridge.read(self.info, "OCR", self.umo)
        self.assertEqual(raised.exception.code, "vision_empty")
        self.assertEqual(self.context.llm_generate.await_count, 2)

    async def test_shared_deadline_stops_second_batch_without_starting_third(self):
        self.settings["visual_mode"] = "describe"
        self.set_frames(24)
        count = 0

        async def describe(**_kwargs):
            nonlocal count
            count += 1
            if count == 2:
                await asyncio.Event().wait()
            return SimpleNamespace(completion_text="第一批有效")

        self.context.llm_generate.side_effect = describe
        original_timeout = asyncio.timeout
        with patch(
            "astrbot_plugin_bili_reader.vision.asyncio.timeout",
            side_effect=lambda seconds: original_timeout(0.02),
        ) as deadline:
            with self.assertRaises(ReaderError) as raised:
                await self.bridge.read(self.info, "OCR", self.umo)
        deadline.assert_called_once_with(120)
        self.assertEqual(raised.exception.code, "vision_timeout")
        self.assertEqual(self.context.llm_generate.await_count, 2)

    async def test_combined_description_limit_includes_batch_markers_and_stops_early(self):
        self.settings["visual_mode"] = "describe"
        self.set_frames(24)
        self.context.llm_generate.side_effect = [
            SimpleNamespace(completion_text="甲" * 6100),
            SimpleNamespace(completion_text="乙" * 6100),
            SimpleNamespace(completion_text="不应调用第三批"),
        ]
        with self.assertRaises(ReaderError) as raised:
            await self.bridge.read(self.info, "OCR", self.umo)
        self.assertEqual(raised.exception.code, "vision_oversized")
        self.assertEqual(self.context.llm_generate.await_count, 2)

    async def test_one_batch_returns_original_description_without_added_marker(self):
        self.settings["visual_mode"] = "describe"
        self.set_frames(8)
        self.context.llm_generate.return_value.completion_text = "  单批OCR原文  "
        evidence = await self.bridge.read(self.info, "OCR", self.umo)
        self.assertEqual(evidence.description, "单批OCR原文")
        self.context.llm_generate.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
