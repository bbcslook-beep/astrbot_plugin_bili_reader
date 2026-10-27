"""Automatic video understanding through the real entry point, with local fakes."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import test_main_contract as sdk
from astrbot_plugin_bili_reader.models import ReaderError, Segment, Transcript, VideoInfo
from astrbot_plugin_bili_reader.reader_service import VISUAL_NOTE_MARKER, visual_note_signature
from astrbot_plugin_bili_reader.vision import VISION_RULES
from astrbot_plugin_bili_reader.visual_policy import POLICY_RULES

DATA = "data:image/jpeg;base64,b2ZmbGluZS1mcmFtZQ=="


class AutoVisualContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await sdk.MainContractTests.asyncSetUp(self)
        self.plugin.store.save_settings({"visual_auto_enabled": True})
        self.info = VideoInfo(sdk.BV, 170001, 100, 1, "一段高燃混剪", "作者", 90)
        self.transcript = Transcript("asr", "zh", [Segment(0, 90, "飞向远方，追逐梦想，永不放弃")])
        self.visual = SimpleNamespace(
            frames=[SimpleNamespace(timestamp=30.0, requested_timestamp=30.0, image_url=DATA)],
            source="storyboard",
            note="稀疏画面，不代表完整观看。",
            cache_hit=False,
            sampling={"mode": "overview", "actual_count": 1},
        )
        self.plugin.visual.capture = AsyncMock(return_value=self.visual)
        self.plugin.client.get_video = AsyncMock(return_value=self.info)

    async def asyncTearDown(self):
        await sdk.MainContractTests.asyncTearDown(self)

    def completed(self, *, info=None, summary="识别文字是歌词，画面未提供。"):
        info = info or self.info
        job = self.plugin.store.create_job(info.url, sdk.GROUP_A, "111")
        self.plugin.store.cache(info, self.transcript, summary)
        self.plugin.store.update_job(job["id"], status="completed", video_key=info.key)
        self.plugin.store.bind_context(sdk.GROUP_A, "111", info.key)
        self.plugin.store.remember_message_job(sdk.GROUP_A, "701", job["id"])
        return job

    @staticmethod
    def event(question="逆夏夏你怎么看？", *, quoted=True):
        return sdk.Event(
            question, components=[{"type": "reply", "data": {"id": "701"}}] if quoted else []
        )

    @staticmethod
    def request():
        return SimpleNamespace(prompt="原来的用户问题", image_urls=[], extra_user_content_parts=[])

    @staticmethod
    def text(req):
        return "\n".join(getattr(part, "text", "") for part in req.extra_user_content_parts)

    def images(self, req):
        return [part for part in req.extra_user_content_parts if isinstance(part, sdk.ImageURLPart)]

    async def test_montage_lyrics_with_plain_what_do_you_think_automatically_gets_images(self):
        self.completed()
        req = self.request()
        event = self.event()
        await self.plugin.attach_video_context(event, req)
        self.plugin.visual.capture.assert_awaited_once()
        self.assertEqual(self.plugin.visual.capture.call_args.args[0].key, self.info.key)
        self.assertEqual(len(self.images(req)), 1)
        self.assertIn('"visual_ready": true', self.text(req))
        self.assertEqual(req.prompt, "原来的用户问题")
        self.assertEqual(req.image_urls, [])
        self.context.llm_generate.assert_not_awaited()
        self.context.send_message.assert_not_awaited()
        self.assertEqual(event.sent, [])

    async def test_generic_recent_followup_also_routes_lyrics_to_visuals(self):
        self.completed()
        req = self.request()
        await self.plugin.attach_video_context(self.event("这段讲了什么？", quoted=False), req)
        self.assertEqual(len(self.images(req)), 1)

    async def test_non_keyword_video_can_use_model_to_decide_text_is_not_the_subject(self):
        info = VideoInfo(sdk.BV, 170001, 100, 1, "值得记录的这一刻", "作者", 90)
        self.completed(info=info)
        self.context.llm_generate.return_value.completion_text = json.dumps(
            {"need_visual": True, "reason": "文字只有配乐，主体未知"}
        )
        req = self.request()
        await self.plugin.attach_video_context(self.event("这个视频主要在表达什么？"), req)
        self.plugin.visual.capture.assert_awaited_once()
        self.context.llm_generate.assert_awaited_once()
        self.assertEqual(self.context.llm_generate.call_args.kwargs["system_prompt"], POLICY_RULES)
        self.assertEqual(len(self.images(req)), 1)

    async def test_clear_lecture_can_keep_text_without_download_after_planner_says_sufficient(self):
        info = VideoInfo(sdk.BV, 170001, 100, 1, "讲解：为什么会下雨", "作者", 90)
        self.completed(info=info)
        self.context.llm_generate.return_value.completion_text = (
            '{"need_visual":false,"reason":"当前问题已由完整讲解覆盖"}'
        )
        req = self.request()
        await self.plugin.attach_video_context(self.event("概括一下这个视频"), req)
        self.plugin.visual.capture.assert_not_awaited()
        self.assertEqual(self.images(req), [])
        self.assertIn(self.transcript.text, self.text(req))

    async def test_audio_identity_progress_and_negation_do_not_trigger_capture_or_planner(self):
        self.completed()
        for question in (
            "只要歌词",
            "什么歌？",
            "你知道我引用的是哪个视频吗？",
            "画面识别完了吗？",
            "不要看画面，只总结字幕",
            "谢谢啦",
        ):
            with self.subTest(question=question):
                await self.plugin.attach_video_context(self.event(question), self.request())
        self.plugin.visual.capture.assert_not_awaited()
        self.context.llm_generate.assert_not_awaited()

    async def test_auto_off_keeps_generic_content_text_but_explicit_visual_request_still_works(
        self,
    ):
        self.completed()
        self.plugin.store.save_settings({"visual_auto_enabled": False})
        await self.plugin.attach_video_context(self.event(), self.request())
        self.plugin.visual.capture.assert_not_awaited()
        req = self.request()
        await self.plugin.attach_video_context(self.event("看看剪辑画面"), req)
        self.assertEqual(len(self.images(req)), 1)

    async def test_current_qq_photo_with_generic_question_does_not_use_previous_bili_video(self):
        self.completed()
        req = self.request()
        event = sdk.Event(
            "你怎么看？", components=[{"type": "image", "data": {"url": "offline-image"}}]
        )
        await self.plugin.attach_video_context(event, req)
        self.assertEqual(req.extra_user_content_parts, [])
        self.plugin.visual.capture.assert_not_awaited()
        self.context.llm_generate.assert_not_awaited()

    async def test_unrelated_new_question_does_not_trigger_recent_video_inference(self):
        self.completed()
        req = self.request()
        await self.plugin.attach_video_context(self.event("今天晚上吃什么？", quoted=False), req)
        self.assertEqual(req.extra_user_content_parts, [])
        self.plugin.visual.capture.assert_not_awaited()
        self.context.llm_generate.assert_not_awaited()

    async def test_failed_text_job_can_automatically_view_frames_on_generic_content_question(self):
        job = self.plugin.store.create_job(self.info.url, sdk.GROUP_A, "111")
        self.plugin.store.update_job(job["id"], status="failed", error="没有语音或字幕")
        self.plugin.store.remember_message_job(sdk.GROUP_A, "701", job["id"])
        req = self.request()
        await self.plugin.attach_video_context(self.event("这个视频讲什么？"), req)
        self.plugin.client.get_video.assert_awaited_once()
        self.assertEqual(len(self.images(req)), 1)
        self.context.llm_generate.assert_not_awaited()

    async def test_cached_visual_notes_answer_broad_followup_without_recapturing(self):
        self.completed(
            summary="原文字笔记\n\n"
            + VISUAL_NOTE_MARKER
            + "\n"
            + json.dumps(
                {
                    "quality_version": 2,
                    "quality_signature": visual_note_signature(self.plugin.store.settings()),
                    "source": "video",
                    "description": "镜头是游戏角色战斗",
                    "actual_seconds": [30],
                },
                ensure_ascii=False,
            )
        )
        req = self.request()
        await self.plugin.attach_video_context(self.event(), req)
        self.assertIn("游戏角色战斗", self.text(req))
        self.plugin.visual.capture.assert_not_awaited()
        self.context.llm_generate.assert_not_awaited()

    async def test_old_blurry_notes_do_not_hide_new_video_frames(self):
        self.completed(
            summary="原文字笔记\n\n" + VISUAL_NOTE_MARKER + '\n{"description":"旧缩略图无法看清"}'
        )
        req = self.request()
        await self.plugin.attach_video_context(self.event(), req)
        self.plugin.visual.capture.assert_awaited_once()
        self.assertEqual(len(self.images(req)), 1)
        self.assertNotIn("旧缩略图无法看清", self.text(req))
        self.assertIn("原文字笔记", self.text(req))
        self.context.send_message.assert_not_awaited()

    async def test_new_quality_setting_refreshes_previously_valid_visual_notes(self):
        note = {
            "quality_version": 2,
            "quality_signature": visual_note_signature(self.plugin.store.settings()),
            "source": "video",
            "description": "旧设置采样画面",
        }
        self.completed(summary="文字笔记\n\n" + VISUAL_NOTE_MARKER + "\n" + json.dumps(note))
        self.plugin.store.save_settings({"visual_frame_width": 1280})
        req = self.request()
        await self.plugin.attach_video_context(self.event(), req)
        self.plugin.visual.capture.assert_awaited_once()
        self.assertNotIn("旧设置采样画面", self.text(req))
        self.assertEqual(len(self.images(req)), 1)

    async def test_silent_background_montage_read_enriches_notes_and_retains_lyrics(self):
        self.plugin.reader.submit = self.real_submit
        self.plugin.client.get_subtitle = AsyncMock(return_value=self.transcript)
        self.context.llm_generate.return_value.completion_text = (
            "镜头中可见游戏角色战斗，切换多个场景。"
        )
        event = sdk.Event(sdk.BV, message_id="701")
        await self.plugin.on_message(event)
        await asyncio.wait_for(asyncio.gather(*list(self.plugin.reader.handles.values())), 5)
        await asyncio.sleep(0)
        cached = self.plugin.store.get_video(self.info.key, 3600)
        self.assertEqual(cached[1].text, self.transcript.text)
        self.assertIn(VISUAL_NOTE_MARKER, cached[2])
        self.assertIn("游戏角色战斗", cached[2])
        self.assertIn("另含采样画面转述", self.plugin.store.jobs()[0]["result"])
        calls = self.context.llm_generate.call_args_list
        self.assertEqual(sum(call.kwargs.get("system_prompt") == VISION_RULES for call in calls), 1)
        self.assertEqual(len(event.sent), 1)
        self.context.send_message.assert_not_awaited()

    async def test_background_unknown_lecture_does_not_force_visual_by_its_default_question(self):
        info = VideoInfo(sdk.BV, 170001, 100, 1, "一次口播讲解", "作者", 90)
        self.context.llm_generate.return_value.completion_text = (
            '{"need_visual":false,"reason":"完整讲解足够"}'
        )
        note = await self.plugin._automatic_visual_note(
            info, self.transcript, sdk.GROUP_A, sdk.BV, ""
        )
        self.assertEqual(note, "")
        self.plugin.visual.capture.assert_not_awaited()
        self.context.llm_generate.assert_awaited_once()
        self.assertEqual(self.context.llm_generate.call_args.kwargs["system_prompt"], POLICY_RULES)

    async def test_background_audio_only_request_does_not_get_visual_even_for_montage(self):
        note = await self.plugin._automatic_visual_note(
            self.info, self.transcript, sdk.GROUP_A, "只要歌词 " + sdk.BV, ""
        )
        self.assertEqual(note, "")
        self.plugin.visual.capture.assert_not_awaited()
        self.context.llm_generate.assert_not_awaited()

    async def test_disabling_optional_visual_work_allows_valid_background_text_to_finish(self):
        self.plugin.reader.submit = self.real_submit
        self.plugin.client.get_subtitle = AsyncMock(return_value=self.transcript)
        started = asyncio.Event()

        async def blocked(*_args):
            started.set()
            await asyncio.Event().wait()

        self.plugin.visual.capture.side_effect = blocked
        await self.plugin.on_message(sdk.Event(sdk.BV, message_id="701"))
        await asyncio.wait_for(started.wait(), 2)
        handles = list(self.plugin.reader.handles.values())
        sdk.REQUEST.value = {"visual_enabled": False}
        handler = next(
            item[1] for item in self.context.registered_web_apis if item[0].endswith("/settings")
        )
        response = await handler()
        self.assertEqual(response.status_code, 200)
        await asyncio.wait_for(asyncio.gather(*handles), 3)
        self.assertEqual(self.plugin.store.jobs()[0]["status"], "completed")
        cached = self.plugin.store.get_video(self.info.key, 3600)
        self.assertEqual(cached[1].text, self.transcript.text)
        self.assertNotIn(VISUAL_NOTE_MARKER, cached[2])
        self.context.send_message.assert_not_awaited()

    async def test_failed_automatic_capture_leaves_text_available_and_never_claims_visual_success(
        self,
    ):
        self.completed()
        self.plugin.visual.capture.side_effect = ReaderError("snapshot_unavailable", "暂时没有画面")
        req = self.request()
        await self.plugin.attach_video_context(self.event(), req)
        self.assertIn(self.transcript.text, self.text(req))
        self.assertIn("不能声称看到了画面", self.text(req))
        self.assertNotIn('"visual_ready": true', self.text(req))
        self.context.send_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
