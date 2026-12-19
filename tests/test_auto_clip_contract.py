"""Exercise conversational native video end-to-end with local provider and media fakes."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import test_main_contract as sdk
from astrbot_plugin_bili_reader.models import ReaderError, Segment, Transcript, VideoInfo

QUESTION = "分析这段视频10到20秒的动作和转场。"
CLIP = b"offline-mp4-payload"
IMAGE = "data:image/jpeg;base64,b2ZmbGluZS1mcmFtZQ=="


class FakeGemini(SimpleNamespace):
    """Stand-in for the lazily imported AstrBot Gemini adapter."""


class AutoClipContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await sdk.MainContractTests.asyncSetUp(self)
        self.plugin.store.save_settings(
            {
                "visual_auto_enabled": True,
                "native_video_auto": True,
                "native_video_provider_id": "chosen-gemini",
                "native_video_max_seconds": 10,
            }
        )
        self.info = VideoInfo(sdk.BV, 1, 123, 2, "舞蹈混剪", "作者", 60, pages=2)
        self.transcript = Transcript("subtitle", "zh", [Segment(0, 5, "开场音乐")])
        self.frame_result = SimpleNamespace(
            frames=[SimpleNamespace(timestamp=15.0, requested_timestamp=15.0, image_url=IMAGE)],
            source="video",
            note="单帧证据",
            cache_hit=False,
            sampling={"mode": "range", "actual_count": 1},
        )
        self.plugin.visual.capture = AsyncMock(return_value=self.frame_result)
        self.generate = AsyncMock(
            return_value=SimpleNamespace(
                text="起身后向左转。",
                usage_metadata={
                    "prompt_token_count": 130,
                    "candidates_token_count": 20,
                    "total_token_count": 158,
                    "thoughts_token_count": 8,
                },
            )
        )
        provider = FakeGemini(
            client=SimpleNamespace(models=SimpleNamespace(generate_content=self.generate)),
            get_model=lambda: "gemini-clip",
            provider_config={"modalities": ["image", "text"]},
        )
        self.context.get_provider_by_id = Mock(return_value=provider)
        self.enterContext(
            patch.dict(
                "sys.modules",
                {
                    "astrbot.core.provider.sources.gemini_source": SimpleNamespace(
                        ProviderGoogleGenAI=FakeGemini
                    )
                },
            )
        )
        self.enterContext(patch("shutil.which", return_value="ffmpeg"))
        self.prepare = AsyncMock(side_effect=lambda info, start, end, *_: (CLIP, end - start))
        self.plugin.native_video._prepare_clip = self.prepare

    async def asyncTearDown(self):
        await sdk.MainContractTests.asyncTearDown(self)

    def completed(self):
        store = self.plugin.store
        job = store.create_job(self.info.url, sdk.GROUP_A, "111")
        store.cache(self.info, self.transcript, "伴奏只有歌声。")
        store.update_job(job["id"], status="completed", video_key=self.info.key)
        store.bind_context(sdk.GROUP_A, "111", self.info.key)
        store.remember_message_job(sdk.GROUP_A, "702", job["id"])

    async def discuss(self, question=QUESTION, *, quoted=True):
        components = [{"type": "reply", "data": {"id": "702"}}] if quoted else []
        event = sdk.Event(question, components=components)
        req = SimpleNamespace(prompt=question, image_urls=[], extra_user_content_parts=[])
        await self.plugin.attach_video_context(event, req)
        self.assertEqual(req.prompt, question)
        self.assertEqual(req.image_urls, [])
        self.assertEqual(event.sent, [])
        self.context.send_message.assert_not_awaited()
        self.assertTrue(all(part.temp for part in req.extra_user_content_parts))
        text = "\n".join(getattr(part, "text", "") for part in req.extra_user_content_parts)
        images = [
            part.image_url.url
            for part in req.extra_user_content_parts
            if isinstance(part, sdk.ImageURLPart)
        ]
        return text, images

    async def test_quoted_motion_gets_exactly_one_bounded_clip_and_measured_usage(self):
        self.completed()
        text, images = await self.discuss()
        self.context.get_provider_by_id.assert_called_once_with("chosen-gemini")
        self.generate.assert_awaited_once()
        self.prepare.assert_awaited_once()
        self.assertEqual(self.prepare.await_args.args[1:3], (10, 20))
        media, prompt = self.generate.await_args.kwargs["contents"][0]["parts"]
        self.assertEqual(media["inline_data"], {"mime_type": "video/mp4", "data": CLIP})
        self.assertFalse(json.loads(prompt["text"])["has_audio"])
        self.assertEqual(images, [])
        self.assertIn("起身后向左转。", text)
        self.assertIn('"start_seconds": 10', text)
        self.assertIn('"end_seconds": 20', text)
        self.assertNotIn(CLIP.decode(), text)
        self.assertNotIn("chosen-gemini", text)
        self.assertNotIn("gemini-clip", text)
        self.assertNotIn('"usage"', text)
        self.assertIn(self.transcript.text, text)
        self.plugin.visual.capture.assert_not_awaited()
        self.context.llm_generate.assert_not_awaited()
        report = self.plugin.usage.report()
        self.assertEqual(len(report["recent"]), 1)
        row = report["recent"][0]
        self.assertEqual((row["kind"], row["provider"]), ("native_video", "chosen-gemini"))
        self.assertEqual((row["bvid"], row["page"], row["title"]), (sdk.BV, 2, self.info.title))
        self.assertEqual((row["prompt"], row["output"], row["total"]), (130, 20, 158))
        self.assertEqual((row["seconds"], row["media_bytes"]), (10, len(CLIP)))
        self.assertNotIn("起身后向左转", str(report))
        self.assertNotIn(QUESTION, str(report))

    async def test_resampling_same_quote_uses_the_saved_rate_every_time(self):
        self.completed()
        store = self.plugin.store
        self.assertEqual(store.settings()["native_video_fps"], 1)
        for rate in (1, 4, 2):
            store.save_settings({"native_video_fps": rate})
            self.generate.return_value.text = f"第{rate}版片段转述"
            text, images = await self.discuss()
            self.assertFalse(images)
            self.assertIn(f"第{rate}版片段转述", text)
            self.assertIn(f'"fps": {rate}.0', text)
            self.assertIn(f"请求模型每秒采样{rate}帧", text)
            media = self.generate.await_args.kwargs["contents"][0]["parts"][0]
            self.assertEqual(media["video_metadata"], {"fps": float(rate)})
        self.assertEqual(self.generate.await_count, 3)
        self.assertEqual(self.prepare.await_count, 3)
        self.plugin.visual.capture.assert_not_awaited()
        self.assertNotIn("片段转述", store.get_video(self.info.key, 600)[2])
        for invalid in (0, 5, 2.0, False, "3"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                store.save_settings({"native_video_fps": invalid})
        self.assertEqual(store.settings()["native_video_fps"], 2)

    async def test_short_montage_without_range_can_use_complete_clip_in_recent_turn(self):
        self.info.duration = 8
        self.completed()
        text, images = await self.discuss("这个视频你怎么看？", quoted=False)
        self.assertEqual(images, [])
        self.assertIn("起身后向左转。", text)
        self.assertEqual(self.prepare.await_args.args[1:3], (0, 8))
        self.generate.assert_awaited_once()
        self.plugin.visual.capture.assert_not_awaited()

    async def test_failed_text_read_allows_time_specific_motion_evidence_without_claiming_audio(
        self,
    ):
        store = self.plugin.store
        job = store.create_job(self.info.url, sdk.GROUP_A, "111")
        store.update_job(job["id"], status="failed", error="没有语音或字幕")
        store.remember_message_job(sdk.GROUP_A, "702", job["id"])
        self.plugin.client.get_video = AsyncMock(return_value=self.info)
        text, images = await self.discuss("看00:35附近的转场。")
        self.assertEqual(images, [])
        self.assertIn("起身后向左转。", text)
        self.assertIn("无音轨", text)
        self.assertNotIn(self.transcript.text, text)
        self.assertEqual(self.plugin.client.get_video.await_args.args[0].page, 2)
        self.assertEqual(self.prepare.await_args.args[1:3], (30, 40))
        self.generate.assert_awaited_once()
        self.plugin.visual.capture.assert_not_awaited()

    async def test_share_alone_never_sends_short_clip_or_audio_even_when_configured(self):
        self.plugin.store.save_settings({"native_video_audio": True})
        self.info.duration = 8
        note = await self.plugin._automatic_visual_note(
            self.info, self.transcript, sdk.GROUP_A, "", ""
        )
        self.assertIn("单帧证据", note)
        self.plugin.visual.capture.assert_awaited_once()
        self.context.llm_generate.assert_awaited_once()
        self.prepare.assert_not_awaited()
        self.generate.assert_not_awaited()
        self.assertEqual(self.plugin.usage.report()["stats"]["seconds"], 0)

    async def test_long_or_disjoint_motion_requests_use_frames_without_partial_upload(self):
        self.completed()
        for question in ("视频中有什么动作？", "看10到21秒的舞步", "看00:10和00:50的运镜"):
            with self.subTest(question=question):
                text, images = await self.discuss(question)
                self.assertEqual(images, [IMAGE])
                self.assertIn('"visual_ready": true', text)
                self.assertNotIn("原生片段不可用", text)
        self.prepare.assert_not_awaited()
        self.generate.assert_not_awaited()

    async def test_explicit_ocr_frames_and_upload_refusals_never_send_mp4(self):
        self.info.duration = 8
        self.completed()
        for question in (
            "看看画面里的动作，OCR屏幕小字。",
            "逐帧分析舞步。",
            "不要用原生视频，分析这段视频动作。",
            "别上传片段，分析这段视频动作。",
            "请勿上传视频，分析舞步。",
            "无需发原生视频，讲讲动作。",
            "视频片段不要上传，分析舞步。",
            "不要传原片，只看动作。",
            "不要使用 MP4，分析动作。",
            "Do not upload video. 分析舞步。",
        ):
            with self.subTest(question=question):
                text, _ = await self.discuss(question)
                self.assertNotIn("起身后向左转。", text)
                self.prepare.assert_not_awaited()
                self.generate.assert_not_awaited()

    async def test_recognition_and_questions_are_not_upload_vetoes(self):
        self.info.duration = 8
        self.completed()
        for question in ("请识别视频动作。", "能不能分析一下这个视频的动作？"):
            text, _ = await self.discuss(question)
            self.assertIn("起身后向左转。", text)

    async def test_text_only_progress_and_motion_negation_do_not_send_media(self):
        self.info.duration = 8
        self.completed()
        for question in (
            "不要看画面，只总结字幕。",
            "这个视频看完了吗？",
            "歌词是什么意思？",
            "不要分析动作，只看字幕，说了什么？",
            "请勿上传任何图片，讲讲这段视频动作。",
            "请看动作，不要上传任何素材。",
        ):
            with self.subTest(question=question):
                text, images = await self.discuss(question)
                self.assertIn(self.transcript.text, text)
                self.assertEqual(images, [])
                self.plugin.visual.capture.assert_not_awaited()
                self.prepare.assert_not_awaited()
                self.generate.assert_not_awaited()
                self.context.llm_generate.assert_not_awaited()

    async def test_all_three_opt_ins_and_a_selected_provider_are_required(self):
        self.completed()
        for key, off in (
            ("native_video_auto", False),
            ("native_video_provider_id", ""),
            ("visual_auto_enabled", False),
            ("visual_enabled", False),
        ):
            with self.subTest(key=key):
                previous = self.plugin.store.settings()[key]
                self.plugin.store.save_settings({key: off})
                try:
                    _, images = await self.discuss()
                    self.assertEqual(images, [] if key == "visual_enabled" else [IMAGE])
                    self.prepare.assert_not_awaited()
                    self.generate.assert_not_awaited()
                finally:
                    self.plugin.store.save_settings({key: previous})

    async def test_provider_rejection_falls_back_once_without_mutating_shared_frames(self):
        self.completed()
        self.generate.side_effect = RuntimeError("private-key-must-not-leak")
        text, images = await self.discuss()
        self.generate.assert_awaited_once()
        self.plugin.visual.capture.assert_awaited_once()
        self.assertEqual(images, [IMAGE])
        self.assertIn("原生片段不可用", text)
        self.assertIn("单帧证据", text)
        self.assertNotIn("private-key", text)
        self.assertEqual(self.frame_result.note, "单帧证据")
        report = self.plugin.usage.report()
        self.assertEqual([row["kind"] for row in report["recent"]], ["vision_direct"])
        self.assertEqual(report["stats"]["model_calls"], 0)
        self.assertEqual(report["stats"]["frames"], 1)

    async def test_empty_paid_response_and_fallback_description_both_count_once(self):
        self.completed()
        self.plugin.store.save_settings({"visual_mode": "describe"})
        self.generate.return_value.text = ""
        self.context.llm_generate.return_value = SimpleNamespace(
            completion_text="图中人物举手。",
            usage=SimpleNamespace(input=75, output=10, total=85),
        )
        text, images = await self.discuss()
        self.assertIn("图中人物举手。", text)
        self.assertIn("原生片段不可用", text)
        self.assertEqual(images, [])
        self.generate.assert_awaited_once()
        self.context.llm_generate.assert_awaited_once()
        report = self.plugin.usage.report()
        self.assertEqual(report["stats"]["model_calls"], 2)
        self.assertEqual(report["stats"]["total"], 158 + 85)
        self.assertEqual(report["stats"]["seconds"], 10)
        self.assertEqual(report["stats"]["frames"], 1)

    async def test_two_failures_keep_text_without_claiming_visual_success(self):
        self.completed()
        self.prepare.side_effect = ReaderError("native_video_encode", "本地制作失败")
        self.plugin.visual.capture.side_effect = ReaderError("visual_empty", "无法抽帧")
        text, images = await self.discuss()
        self.assertEqual(images, [])
        self.assertIn("不能声称看到了画面", text)
        self.assertIn(self.transcript.text, text)
        self.assertNotIn('"visual_ready": true', text)
        self.generate.assert_not_awaited()
        self.assertEqual(self.plugin.usage.report()["stats"]["events"], 0)

    async def test_background_enrichment_does_not_duplicate_explicit_motion_request(self):
        self.completed()
        note = await self.plugin._automatic_visual_note(
            self.info, self.transcript, sdk.GROUP_A, QUESTION, ""
        )
        self.assertEqual(note, "")
        self.prepare.assert_not_awaited()
        self.plugin.visual.capture.assert_not_awaited()
        await self.discuss()
        self.generate.assert_awaited_once()
        self.context.llm_generate.assert_not_awaited()

    async def test_cancellation_never_starts_a_second_media_request(self):
        self.completed()
        self.generate.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.discuss()
        self.generate.assert_awaited_once()
        self.plugin.visual.capture.assert_not_awaited()
        self.assertEqual(self.plugin.reader.background_busy, 0)
        self.assertFalse(self.plugin._visual_handles)
        self.assertEqual(self.plugin.usage.report()["stats"]["events"], 0)

    def enable_highlight(self):
        self.completed()
        self.plugin.store.save_settings(
            {
                "visual_sampling": "adaptive",
                "native_video_highlight": True,
                "native_video_fps": 2,
            }
        )
        self.frame_result.sampling = {
            "mode": "overview",
            "actual_mode": "adaptive",
            "highlight_seconds": 35.0,
            "actual_count": 1,
        }
        self.prepare.side_effect = lambda info, start, end, *args, **kwargs: (CLIP, end - start)

    async def test_adaptive_motion_retains_overview_and_one_scoped_clip(self):
        self.enable_highlight()
        text, images = await self.discuss("这个视频的动作和运镜是怎样的？")
        self.assertEqual(images, [IMAGE])
        self.assertIn("起身后向左转。", text)
        self.assertIn('"motion_clip"', text)
        self.assertIn('"start_seconds": 30', text)
        self.assertIn('"end_seconds": 40', text)
        self.assertIn('"fps": 2', text)
        self.assertIn(self.transcript.text, text)
        self.assertNotIn(CLIP.decode(), text)
        self.assertNotIn("chosen-gemini", text)
        self.generate.assert_awaited_once()
        self.assertFalse(
            self.plugin.visual.capture.await_args.kwargs["replay_source"].parent.exists()
        )

    async def test_highlight_reuses_local_source_and_disposes_it_on_error(self):
        self.enable_highlight()

        async def capture(*args, replay_source):
            replay_source.write_bytes(b"local-media")
            return self.frame_result

        async def fail(info, question, settings, center, source):
            self.assertEqual(center, 35)
            self.assertEqual(source.read_bytes(), b"local-media")
            raise ReaderError("native_video_model_failed", "untrusted detail")

        self.plugin.visual.capture.side_effect = capture
        self.plugin.native_video.read_highlight = AsyncMock(side_effect=fail)
        text, images = await self.discuss("看看这个视频的动作和转场。")
        self.assertEqual(images, [IMAGE])
        self.assertIn("动作短片不可用", text)
        self.assertNotIn("untrusted detail", text)
        self.assertFalse(
            self.plugin.visual.capture.await_args.kwargs["replay_source"].parent.exists()
        )

    async def test_no_highlight_for_veto_static_or_background(self):
        self.enable_highlight()
        for question in (
            "别上传视频，看看这个视频的运镜。",
            "看画面里的动作，OCR小字。",
            "这个视频的画面有什么？",
        ):
            await self.discuss(question)
        await self.plugin._read_visual(
            self.info, "这个视频的转场如何？", sdk.GROUP_A, auto=True, preview=True
        )
        self.frame_result.sampling["highlight_seconds"] = None
        await self.discuss("这个视频的转场如何？")
        self.frame_result.sampling["highlight_seconds"] = 35
        for disabled in (
            {"native_video_highlight": False},
            {"native_video_auto": False, "native_video_highlight": True},
            {"native_video_auto": True, "visual_source": "storyboard"},
        ):
            self.plugin.store.save_settings(disabled)
            await self.discuss("这个视频的转场如何？")
        self.generate.assert_not_awaited()
        self.prepare.assert_not_awaited()

    async def test_provider_exception_keeps_the_existing_gallery(self):
        self.enable_highlight()
        self.plugin.native_video.read_highlight = AsyncMock(side_effect=RuntimeError("bad adapter"))
        text, images = await self.discuss("这个视频的动作和运镜是怎样的？")
        self.assertEqual(images, [IMAGE])
        self.assertIn("动作短片不可用", text)
        self.assertNotIn("bad adapter", text)
        self.generate.assert_not_awaited()

    async def test_highlight_skipped_after_opt_out_during_frame_extraction(self):
        self.enable_highlight()

        async def capture(*args, **kwargs):
            self.plugin.store.save_settings({"native_video_highlight": False})
            return self.frame_result

        self.plugin.visual.capture.side_effect = capture
        _, images = await self.discuss("这个视频的动作和运镜是怎样的？")
        self.assertEqual(images, [IMAGE])
        self.generate.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
