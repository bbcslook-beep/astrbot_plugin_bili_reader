"""On-demand visual routes and the existing private conversation pipeline, offline."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import test_main_contract as sdk
from astrbot_plugin_bili_reader.models import ReaderError, Segment, Transcript, VideoInfo
from astrbot_plugin_bili_reader.settings import DEFAULTS, validate_settings
from test_sheets import frame

DATA = "data:image/jpeg;base64,b2ZmbGluZS1mcmFtZQ=="


class VisualContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await sdk.MainContractTests.asyncSetUp(self)
        self.info = VideoInfo(sdk.BV, 170001, 100, 1, "第一条视频", "作者", 90)
        self.result = SimpleNamespace(
            frames=[
                SimpleNamespace(
                    timestamp=30.0,
                    requested_timestamp=30.0,
                    image_url=DATA,
                    source="video",
                    width=1920,
                    height=1080,
                    mime_type="image/jpeg",
                    byte_size=13,
                )
            ],
            source="video",
            note="稀疏采样，仅代表00:30。",
            cache_hit=False,
            sampling={"mode": "timestamps", "actual_count": 1, "requested_density": 4},
            quality={
                "version": 2,
                "requested_source": "video",
                "actual_source": "video",
                "fallback": False,
                "fallback_reason": "",
                "encoding": "lossless_png_or_jpeg95_444",
                "max_edge": 1920,
            },
        )
        self.plugin.visual.capture = AsyncMock(return_value=self.result)
        self.plugin.client.get_video = AsyncMock(return_value=self.info)

    async def asyncTearDown(self):
        await sdk.MainContractTests.asyncTearDown(self)

    def complete(self, *, info=None, identity="701", status="completed"):
        info = info or self.info
        job = self.plugin.store.create_job(info.url, sdk.GROUP_A, "111")
        self.plugin.store.cache(
            info, Transcript("subtitle", "zh", [Segment(0, 90, "第一条字幕证据")]), "中性笔记"
        )
        self.plugin.store.update_job(job["id"], status=status, video_key=info.key)
        self.plugin.store.bind_context(sdk.GROUP_A, "111", info.key)
        self.plugin.store.remember_message_job(sdk.GROUP_A, identity, job["id"])
        return self.plugin.store.job(job["id"])

    @staticmethod
    def event(question="00:30画面里写了什么？", identity="701", *, group="101"):
        return sdk.Event(
            question, group=group, components=[{"type": "reply", "data": {"id": identity}}]
        )

    @staticmethod
    def request():
        return SimpleNamespace(prompt="用户原问题", image_urls=[], extra_user_content_parts=[])

    def text(self, req):
        return "\n".join(getattr(part, "text", "") for part in req.extra_user_content_parts)

    def route(self, suffix):
        return next(
            item[1]
            for item in self.context.registered_web_apis
            if item[0] == f"/{sdk.MAIN.PLUGIN}/{suffix}"
        )

    async def test_direct_quote_adds_temporary_images_without_sending_or_changing_history_prompt(
        self,
    ):
        self.complete()
        self.complete(
            info=VideoInfo("BV1xx411c7mE", 2, 200, 1, "后来的视频", "作者", 90), identity="702"
        )
        req = self.request()
        event = self.event()
        await self.plugin.attach_video_context(event, req)
        self.plugin.visual.capture.assert_awaited_once()
        self.assertEqual(self.plugin.visual.capture.call_args.args[0].key, self.info.key)
        images = [
            part for part in req.extra_user_content_parts if isinstance(part, sdk.ImageURLPart)
        ]
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].image_url.url, DATA)
        self.assertTrue(all(part.temp for part in req.extra_user_content_parts))
        self.assertEqual(req.prompt, "用户原问题")
        self.assertEqual(req.image_urls, [])
        self.assertIn('"visual_ready": true', self.text(req))
        self.assertIn('"sampling": {"mode": "timestamps"', self.text(req))
        self.context.llm_generate.assert_not_awaited()
        self.context.send_message.assert_not_awaited()
        self.assertEqual(event.sent, [])

    async def test_text_model_receives_only_description_from_separate_vision_model(self):
        self.complete()
        self.plugin.store.save_settings(
            {"visual_mode": "describe", "vision_provider_id": "vision-picked"}
        )
        self.context.llm_generate.return_value.completion_text = "[00:30] 屏幕可见“保存设置”。"
        req = self.request()
        await self.plugin.attach_video_context(self.event(), req)
        self.assertFalse(
            any(isinstance(part, sdk.ImageURLPart) for part in req.extra_user_content_parts)
        )
        self.assertIn("保存设置", self.text(req))
        kwargs = self.context.llm_generate.call_args.kwargs
        self.assertEqual(kwargs["chat_provider_id"], "vision-picked")
        self.assertEqual(kwargs["image_urls"], [DATA])
        self.assertIsNone(kwargs["tools"])
        self.assertNotIn("contexts", kwargs)
        self.context.send_message.assert_not_awaited()

    async def test_normal_video_summary_never_fetches_frames(self):
        self.complete()
        req = self.request()
        await self.plugin.attach_video_context(self.event("这个视频主要讲什么？"), req)
        self.plugin.visual.capture.assert_not_awaited()
        self.assertIn("第一条字幕证据", self.text(req))

    async def test_disabled_visuals_keep_subtitle_chat_working(self):
        self.complete()
        self.plugin.store.save_settings({"visual_enabled": False})
        req = self.request()
        await self.plugin.attach_video_context(self.event(), req)
        self.plugin.visual.capture.assert_not_awaited()
        self.assertIn("第一条字幕证据", self.text(req))

    async def test_failed_subtitle_job_can_answer_using_independent_video_frames(self):
        job = self.plugin.store.create_job(self.info.url, sdk.GROUP_A, "111")
        self.plugin.store.update_job(job["id"], status="failed", error="无字幕或语音")
        self.plugin.store.remember_message_job(sdk.GROUP_A, "701", job["id"])
        req = self.request()
        await self.plugin.attach_video_context(self.event(), req)
        self.plugin.client.get_video.assert_awaited_once()
        self.plugin.visual.capture.assert_awaited_once()
        self.assertIn('"visual_ready": true', self.text(req))
        self.assertIn("完整字幕尚未就绪", self.text(req))
        self.plugin.reader.submit.assert_not_called()

    async def test_recent_visual_followup_can_select_owned_video_without_repeating_title(self):
        self.complete()
        req = self.request()
        await self.plugin.attach_video_context(sdk.Event("00:30屏幕上的字是什么？"), req)
        self.plugin.visual.capture.assert_awaited_once()
        self.assertIn('"visual_ready": true', self.text(req))

    async def test_new_qq_image_question_never_borrows_recent_bilibili_video(self):
        self.complete()
        req = self.request()
        event = sdk.Event(
            "这个视频截图里写了什么？",
            components=[{"type": "image", "data": {"url": "offline-image"}}],
        )
        await self.plugin.attach_video_context(event, req)
        self.assertEqual(req.extra_user_content_parts, [])
        self.plugin.visual.capture.assert_not_awaited()

    async def test_new_qq_video_attachment_never_borrows_recent_bilibili_video(self):
        self.complete()
        req = self.request()
        event = sdk.Event(
            "看看这个视频的画面", components=[{"type": "video", "data": {"file": "offline-video"}}]
        )
        await self.plugin.attach_video_context(event, req)
        self.assertEqual(req.extra_user_content_parts, [])
        self.plugin.visual.capture.assert_not_awaited()

    async def test_ordinary_quoted_message_does_not_fetch_old_video_frames(self):
        self.complete(identity="700")
        quote = {
            "message_id": "701",
            "verified": True,
            "has_content": True,
            "video_hint": False,
            "candidates": [],
            "metadata": {"title": "屏幕有点暗", "url": "", "description": ""},
        }
        with patch.object(sdk.MAIN, "resolve_quote", AsyncMock(return_value=quote)):
            req = self.request()
            await self.plugin.attach_video_context(self.event(), req)
        self.plugin.visual.capture.assert_not_awaited()
        self.assertEqual(req.extra_user_content_parts, [])

    async def test_disallowed_group_never_captures_frames(self):
        self.complete()
        req = self.request()
        await self.plugin.attach_video_context(self.event(group="999"), req)
        self.plugin.visual.capture.assert_not_awaited()
        self.assertEqual(req.extra_user_content_parts, [])

    async def test_visual_failure_is_private_and_does_not_remove_subtitle_evidence(self):
        self.complete()
        self.plugin.visual.capture.side_effect = ReaderError("ffmpeg_missing", "请安装FFmpeg。")
        req = self.request()
        event = self.event()
        await self.plugin.attach_video_context(event, req)
        self.assertIn("第一条字幕证据", self.text(req))
        self.assertIn("不能声称看到了画面", self.text(req))
        self.assertFalse(
            any(isinstance(part, sdk.ImageURLPart) for part in req.extra_user_content_parts)
        )
        self.assertEqual(event.sent, [])
        self.context.send_message.assert_not_awaited()

    async def test_web_visual_preview_always_describes_and_never_delivers_to_qq(self):
        sdk.REQUEST.value = {"url": sdk.BV, "question": "00:30画面文字是什么？"}
        response = await self.route("visual/analyze")()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["frames"][0]["timestamp"], 30.0)
        self.assertEqual(response.data["frames"][0]["image_url"], DATA)
        self.assertEqual(
            response.data["frames"][0],
            {
                "timestamp": 30.0,
                "requested_timestamp": 30.0,
                "image_url": DATA,
                "source": "video",
                "width": 1920,
                "height": 1080,
                "mime_type": "image/jpeg",
                "byte_size": 13,
            },
        )
        self.assertEqual(response.data["sampling"], self.result.sampling)
        self.assertEqual(response.data["quality"], self.result.quality)
        self.assertTrue(response.data["description"])
        self.context.llm_generate.assert_awaited_once()
        self.assertEqual(self.plugin.store.jobs(), [])
        self.context.send_message.assert_not_awaited()

    async def test_web_visual_input_rejected_before_any_media_or_model_call(self):
        for body in (
            {"url": sdk.BV, "question": ""},
            {"url": "https://evil.example/", "question": "画面"},
            {"url": sdk.BV, "question": "x" * 1001},
            {"url": [], "question": "画面"},
        ):
            sdk.REQUEST.value = body
            response = await self.route("visual/analyze")()
            self.assertEqual(response.status_code, 400)
        self.plugin.visual.capture.assert_not_awaited()
        self.plugin.client.get_video.assert_not_awaited()
        self.context.llm_generate.assert_not_awaited()

    async def test_active_visual_work_blocks_account_switch_and_logout_cancels_then_clears_cache(
        self,
    ):
        self.complete()
        started = asyncio.Event()

        async def blocked(*_args):
            started.set()
            await asyncio.Event().wait()

        self.plugin.visual.capture.side_effect = blocked
        clear = Mock(wraps=self.plugin.visual.clear_cache)
        self.plugin.visual.clear_cache = clear
        task = asyncio.create_task(self.plugin.attach_video_context(self.event(), self.request()))
        await asyncio.wait_for(started.wait(), 2)
        self.assertTrue(self.plugin._account_busy())
        response = await self.route("login/start")()
        self.assertEqual(response.status_code, 400)
        response = await self.route("login/logout")()
        self.assertEqual(response.status_code, 200)
        with self.assertRaises(asyncio.CancelledError):
            await task
        clear.assert_called_once()
        self.assertEqual(self.plugin._visual_handles, set())
        self.assertEqual(self.plugin.reader.background_busy, 0)

    async def test_visual_settings_defaults_and_limits_survive_save_reload(self):
        self.assertTrue(DEFAULTS["visual_enabled"])
        self.assertEqual(DEFAULTS["visual_source"], "video")
        self.assertEqual(DEFAULTS["visual_frame_width"], 1920)
        sdk.REQUEST.value = {
            "visual_mode": "describe",
            "vision_provider_id": "vision-picked",
            "visual_max_frames": 8,
        }
        response = await self.route("settings")()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.plugin.store.settings()["vision_provider_id"], "vision-picked")
        for patch_value in (
            {"visual_max_frames": True},
            {"visual_max_frames": 65},
            {"visual_frames_per_minute": True},
            {"visual_frames_per_minute": 0},
            {"visual_frames_per_minute": 13},
            {"visual_mode": "unknown"},
            {"visual_source": "unknown"},
            {"visual_frame_width": 10000},
            {"visual_max_video_mb": 1},
            {"visual_enabled": "yes"},
        ):
            with self.assertRaises(ValueError):
                validate_settings(patch_value)

    async def test_density_defaults_keep_legacy_saved_total_limit_unchanged(self):
        self.assertEqual(DEFAULTS["visual_frames_per_minute"], 4)
        self.assertEqual(DEFAULTS["visual_max_frames"], 24)
        legacy = {
            key: value
            for key, value in self.plugin.store.settings().items()
            if key != "visual_frames_per_minute"
        }
        legacy["visual_max_frames"] = 4
        import json

        with self.plugin.store.db:
            self.plugin.store.db.execute(
                "INSERT OR REPLACE INTO settings VALUES (1, ?)", (json.dumps(legacy),)
            )
        restored = self.plugin.store.settings()
        self.assertEqual(restored["visual_frames_per_minute"], 4)
        self.assertEqual(restored["visual_max_frames"], 4)
        sdk.REQUEST.value = {"visual_frames_per_minute": 6, "visual_max_frames": 64}
        response = await self.route("settings")()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.plugin.store.settings()["visual_frames_per_minute"], 6)
        self.assertEqual(self.plugin.store.settings()["visual_max_frames"], 64)

    async def test_quote_in_sheet_mode_sends_one_temporary_image_for_four_frames(self):
        self.complete()
        self.plugin.store.save_settings({"visual_layout": "sheet"})
        self.result.frames = [frame(index, size=(256, 176)) for index in range(1, 5)]
        req = self.request()
        await self.plugin.attach_video_context(self.event("看看这个视频的画面"), req)
        images = [
            part for part in req.extra_user_content_parts if isinstance(part, sdk.ImageURLPart)
        ]
        self.assertEqual(len(images), 1)
        self.assertNotIn(
            images[0].image_url.url, {original.image_url for original in self.result.frames}
        )
        self.assertIn('"frame_indices": [1, 2, 3, 4]', self.text(req))
        self.assertTrue(all(part.temp for part in req.extra_user_content_parts))
        self.context.llm_generate.assert_not_awaited()

    async def test_native_route_uses_saved_provider_and_never_runs_frame_reader_or_sends(self):
        self.plugin.store.save_settings({"native_video_provider_id": "gemini/selected"})
        result = {"provider_id": "gemini/selected", "start_seconds": 30, "end_seconds": 42}
        self.plugin.native_video.read = AsyncMock(
            return_value=SimpleNamespace(to_dict=lambda: result)
        )
        sdk.REQUEST.value = {
            "url": sdk.BV + "?p=1",
            "question": "00:30–00:42 看动作",
            "provider_id": "other",
        }
        response = await self.route("video/native")()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, result)
        info, question, settings = self.plugin.native_video.read.await_args.args
        self.assertEqual(info, self.info)
        self.assertEqual(question, "00:30–00:42 看动作")
        self.assertEqual(settings["native_video_provider_id"], "gemini/selected")
        self.plugin.visual.capture.assert_not_awaited()
        self.context.send_message.assert_not_awaited()

    async def test_native_route_without_saved_model_does_not_fetch_video(self):
        sdk.REQUEST.value = {"url": sdk.BV, "question": "看动作"}
        response = await self.route("video/native")()
        self.assertEqual(response.status_code, 400)
        self.assertIn("选择 Gemini", response.data["message"])
        self.plugin.client.get_video.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
