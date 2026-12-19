"""Offline integration tests for the actual queue, SQLite cache and reader flow."""

import asyncio
import json
import logging
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.models import ReaderError, Segment, Transcript, VideoInfo
from astrbot_plugin_bili_reader.reader_service import (
    VISUAL_NOTE_MARKER,
    ReaderService,
    context_evidence,
    context_payload,
    strip_visual_note,
    visual_note_is_current,
    visual_note_signature,
)
from astrbot_plugin_bili_reader.storage import Store

BV = "BV1xx411c7mD"
GROUP_A = "qq:GroupMessage:101"
GROUP_B = "qq:GroupMessage:202"


class Client:
    def __init__(self):
        self.video_calls = []
        self.subtitle_calls = []
        self.subtitle = Transcript(
            "subtitle", "zh", [Segment(0, 15, "开头事实"), Segment(15, 30, "末尾限定条件")]
        )
        self.error = None
        self.gate = None
        self.started = asyncio.Event()

    async def get_video(self, ref):
        self.video_calls.append(ref)
        return VideoInfo(BV, 170001, ref.page * 100, ref.page, "离线测试视频", "作者", 30, pages=2)

    async def get_subtitle(self, info):
        self.subtitle_calls.append(info)
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.error:
            raise self.error
        return self.subtitle


class Audio:
    def __init__(self):
        self.calls = []
        self.closed = False

    async def transcribe(self, info, settings, umo):
        self.calls.append((info, settings, umo))
        return Transcript("astrbot_stt", "", [Segment(0, 30, "云端转写事实")])

    async def aclose(self):
        self.closed = True


class ReaderIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temporary.name))
        self.store.save_settings({"chunk_chars": 2000})
        self.client = Client()
        self.audio = Audio()
        self.generations = []
        self.deliveries = []
        self.model_error = False
        self.delivery_error = False

        async def generate(prompt, umo, stage):
            self.generations.append((prompt, umo, stage))
            if self.model_error:
                raise ReaderError("model_failed", "测试模型暂时不可用")
            if stage == "final":
                return f"当前会话{umo}的人格回复"
            return "中性片段笔记：保留重要事实与时间点。"

        async def deliver(umo, text):
            self.deliveries.append((umo, text))
            if self.delivery_error:
                raise ReaderError("delivery_failed", "测试发送失败")

        self.service = ReaderService(
            self.store, self.client, self.audio, generate, deliver, logging.getLogger("reader-test")
        )

    async def asyncTearDown(self):
        await self.service.close()
        self.store.close()
        self.temporary.cleanup()

    async def finish(self, job):
        handle = self.service.handles.get(job["id"])
        if handle:
            await asyncio.wait_for(handle, 5)
        await asyncio.sleep(0)
        return self.store.job(job["id"])

    async def test_subtitle_success_never_calls_audio(self):
        job = await self.finish(self.service.submit(BV, GROUP_A, "111", publish_result=True))
        self.assertEqual(job["status"], "completed")
        self.assertEqual(self.audio.calls, [])
        self.assertIn("平台字幕", job["result"])
        self.assertIn("未分析画面", job["result"])
        self.assertEqual(self.deliveries[-1][0], GROUP_A)

    async def test_only_absent_subtitle_falls_back_to_asr(self):
        self.client.error = ReaderError("empty_subtitle", "无字幕")
        job = await self.finish(self.service.submit(f"{BV}?p=2", GROUP_A, "111"))
        self.assertEqual(job["status"], "completed")
        self.assertEqual(len(self.audio.calls), 1)
        self.assertEqual(self.audio.calls[0][0].page, 2)
        self.assertEqual(self.audio.calls[0][2], GROUP_A)
        self.assertIn("音频转写", job["result"])

    async def test_login_network_and_api_errors_do_not_trigger_asr(self):
        for code in ("login_required", "network_error", "api_error", "subtitle_fetch_failed"):
            with self.subTest(code=code):
                self.client.error = ReaderError(code, "明确的外部错误")
                job = await self.finish(self.service.submit(BV, GROUP_A, "111"))
                self.assertEqual(job["status"], "failed")
                self.assertEqual(job["error"], "明确的外部错误")
        self.assertEqual(self.audio.calls, [])

    async def test_metadata_failure_retains_exact_phase_and_safe_identity_in_log(self):
        error = ReaderError(
            "video_unavailable", "获取视频信息失败（B站错误码 -404）：视频可能受地区限制。"
        )
        error.upstream_code = -404
        self.client.get_video = AsyncMock(side_effect=error)
        with self.assertLogs("reader-test", level="WARNING") as logs:
            job = await self.finish(self.service.submit(f"{BV}?p=2", GROUP_A, "111"))
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["stage"], "读取视频信息")
        self.assertEqual(job["error"], error.message)
        record = "\n".join(logs.output)
        self.assertIn("stage=读取视频信息", record)
        self.assertIn(f"video={BV} page=2", record)
        self.assertIn("code=video_unavailable", record)
        self.assertIn("upstream_code=-404", record)
        self.assertEqual(self.client.subtitle_calls, [])
        self.assertEqual(self.audio.calls, [])
        self.assertEqual(self.generations, [])
        self.assertEqual(self.deliveries, [])

    async def test_subtitle_and_unexpected_failures_have_distinct_phases_without_raw_errors(self):
        self.client.error = ReaderError("risk_control", "读取字幕触发访问验证。")
        with self.assertLogs("reader-test", level="WARNING") as logs:
            job = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(job["stage"], "读取字幕")
        self.assertIn("stage=读取字幕", "\n".join(logs.output))
        self.client.get_video = AsyncMock(
            side_effect=RuntimeError("SESSDATA=secret&signed-url=secret")
        )
        with self.assertLogs("reader-test", level="WARNING") as logs:
            job = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(job["stage"], "读取视频信息")
        self.assertNotIn("secret", job["error"])
        self.assertNotIn("secret", "\n".join(logs.output))
        self.assertIn("code=RuntimeError", "\n".join(logs.output))

    async def test_long_transcript_covers_every_segment_including_the_end(self):
        markers = ["EARLY_SENTINEL", "MIDDLE_SENTINEL", "FINAL_SENTINEL"]
        texts = [marker + ":" + chr(65 + index) * 3500 for index, marker in enumerate(markers)]
        self.client.subtitle = Transcript(
            "subtitle",
            "zh",
            [Segment(index * 10, index * 10 + 10, text) for index, text in enumerate(texts)],
        )
        job = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(job["status"], "completed")
        maps = [
            json.loads(prompt[prompt.index("{") :])["text"]
            for prompt, _, stage in self.generations
            if stage == "map"
        ]
        self.assertGreater(len(maps), 3)
        collected = "".join(maps)
        for marker in markers:
            self.assertIn(marker, collected)
        recovered = re.sub(r"^\[[^\]]+\] ", "", collected, flags=re.MULTILINE).replace("\n", "")
        self.assertEqual(recovered, "".join(texts))
        self.assertEqual(self.audio.calls, [])

    async def test_cache_reuses_extraction_but_each_group_gets_its_own_final_answer(self):
        first = await self.finish(self.service.submit(BV, GROUP_A, "111", publish_result=True))
        second = await self.finish(self.service.submit(BV, GROUP_B, "222", publish_result=True))
        self.assertEqual(len(self.client.subtitle_calls), 1)
        self.assertIn(GROUP_A, first["result"])
        self.assertIn(GROUP_B, second["result"])
        self.assertNotIn(GROUP_A, second["result"])
        final_origins = [umo for _, umo, stage in self.generations if stage == "final"]
        self.assertEqual(final_origins, [GROUP_A, GROUP_B])

    async def test_model_failure_preserves_extraction_and_retry_uses_it(self):
        self.model_error = True
        failed = await self.finish(self.service.submit(BV, GROUP_A, "111", publish_result=True))
        self.assertEqual(failed["status"], "failed")
        saved = self.store.get_video(f"{BV}:100", 3600)
        self.assertIsNotNone(saved)
        self.assertEqual(saved[1].text, self.client.subtitle.text)
        self.model_error = False
        retried = await self.finish(self.service.retry(failed["id"]))
        self.assertEqual(retried["status"], "completed")
        self.assertNotEqual(retried["id"], failed["id"])
        self.assertEqual(len(self.client.subtitle_calls), 1)

    async def test_delivery_failure_keeps_result_available(self):
        self.delivery_error = True
        job = await self.finish(self.service.submit(BV, GROUP_A, "111", publish_result=True))
        self.assertEqual(job["status"], "failed")
        self.assertIn("当前会话", job["result"])
        self.assertIsNotNone(self.store.get_video(f"{BV}:100", 3600))

    async def test_queued_and_running_cancellation_do_not_reach_the_model(self):
        self.client.gate = asyncio.Event()
        running = self.service.submit(BV, GROUP_A, "111")
        await asyncio.wait_for(self.client.started.wait(), 5)
        queued = self.service.submit(f"{BV}?p=2", GROUP_B, "222")
        await asyncio.sleep(0)
        queued_handle = self.service.handles[queued["id"]]
        running_handle = self.service.handles[running["id"]]
        self.assertTrue(self.service.cancel(queued["id"]))
        self.assertTrue(self.service.cancel(running["id"]))
        await asyncio.gather(queued_handle, running_handle, return_exceptions=True)
        self.assertEqual(self.store.job(queued["id"])["status"], "cancelled")
        self.assertEqual(self.store.job(running["id"])["status"], "cancelled")
        self.assertEqual(len(self.client.video_calls), 1)
        self.assertEqual(self.generations, [])

    async def test_disable_while_running_also_stops_waiting_replies(self):
        self.client.gate = asyncio.Event()
        first = self.service.submit(BV, GROUP_A, "111", publish_result=True)
        await asyncio.wait_for(self.client.started.wait(), 5)
        second = self.service.submit(f"{BV}?p=2", GROUP_A, "111", publish_result=True)
        self.store.save_settings({"enabled": False})
        await self.service.cancel_all()
        self.assertFalse(self.service.handles)
        self.assertEqual(
            [self.store.job(j["id"])["status"] for j in (first, second)], ["cancelled"] * 2
        )
        self.assertFalse(self.deliveries)
        self.assertFalse(self.generations)
        self.store.save_settings({"enabled": True})
        self.client.gate.set()
        resumed = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(resumed["status"], "completed")

    async def test_dequeue_checks_enabled_even_before_owner_cancels(self):
        job = self.service.submit(BV, GROUP_A, "111", publish_result=True)
        self.store.save_settings({"enabled": False})
        await asyncio.gather(*self.service.handles.values(), return_exceptions=True)
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.assertFalse(self.client.video_calls)
        self.assertFalse(self.generations)
        self.assertFalse(self.deliveries)

    async def test_disable_during_generation_does_not_deliver(self):
        async def disable(*args):
            self.store.save_settings({"enabled": False})
            return "不应投递"

        self.service.generate = disable
        job = self.service.submit(BV, GROUP_A, "111", publish_result=True)
        await asyncio.gather(*self.service.handles.values(), return_exceptions=True)
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.assertEqual(self.deliveries, [])

    async def test_rapid_first_second_first_uses_last_share_not_latest_worker(self):
        first = self.service.submit(BV, GROUP_A, "111")
        second = self.service.submit(f"{BV}?p=2", GROUP_A, "111")
        again = self.service.submit(BV, GROUP_A, "111")
        self.assertEqual(first["id"], again["id"])
        await asyncio.gather(self.finish(first), self.finish(second))
        self.assertEqual(self.store.latest_background_job(GROUP_A, "111", 60)["id"], first["id"])
        self.assertEqual(self.store.get_context(GROUP_A, "111", 60), f"{BV}:100")
        self.assertEqual(self.store.recent_shared(GROUP_A, "111", 60), [f"{BV}:100", f"{BV}:200"])
        await self.finish(self.service.retry(second["id"]))
        self.assertEqual(self.store.latest_background_job(GROUP_A, "111", 60)["id"], first["id"])
        self.assertEqual(self.store.get_context(GROUP_A, "111", 60), f"{BV}:100")

    async def test_retry_repairs_existing_mapping_without_extending_share_window(self):
        self.client.error = ReaderError("missing", "失败")
        failed = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.store.remember_message_job(GROUP_A, "qq1", failed["id"])
        with self.store.db:
            self.store.db.execute("UPDATE share_history SET shared_at=?", (time.time() - 300,))
        self.client.error = None
        retried = await self.finish(self.service.retry(failed["id"]))
        self.assertEqual(self.store.message_job(GROUP_A, "qq1", 3600)["id"], retried["id"])
        self.assertIsNone(self.store.latest_background_job(GROUP_A, "111", 180))
        self.assertIsNone(self.store.get_context(GROUP_A, "111", 180))
        self.assertEqual(self.store.recent_shared(GROUP_A, "111", 3600), [f"{BV}:100"])

    async def test_close_cancels_work_and_prevents_new_jobs(self):
        self.client.gate = asyncio.Event()
        job = self.service.submit(BV, GROUP_A, "111")
        await asyncio.wait_for(self.client.started.wait(), 5)
        await self.service.close()
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.assertTrue(self.audio.closed)
        with self.assertRaises(ReaderError) as raised:
            self.service.submit(BV)
        self.assertEqual(raised.exception.code, "closing")

    async def test_follow_up_binding_is_isolated_by_conversation(self):
        await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(self.store.get_context(GROUP_A, "111", 3600), f"{BV}:100")
        self.assertIsNone(self.store.get_context(GROUP_B, "111", 3600, shared=True))
        self.assertIsNone(self.store.get_context("qq:FriendMessage:111", "111", 3600, shared=True))
        self.assertIsNone(self.store.get_context(GROUP_A, "222", 3600))

    async def test_disabled_asr_does_not_download_or_synthesize_success(self):
        self.store.save_settings({"asr_enabled": False})
        self.client.subtitle = None
        job = await self.finish(self.service.submit(BV))
        self.assertEqual(job["status"], "failed")
        self.assertEqual(self.audio.calls, [])
        self.assertEqual(self.generations, [])

    async def test_missing_stt_preflight_stops_before_audio_download(self):
        self.client.subtitle = None
        preflight_calls = []

        async def preflight(umo):
            preflight_calls.append(umo)
            raise ReaderError("stt_missing", "请先配置云端 STT 服务")

        self.service.asr_preflight = preflight
        job = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(job["status"], "failed")
        self.assertIn("STT", job["error"])
        self.assertEqual(preflight_calls, [GROUP_A])
        self.assertEqual(self.audio.calls, [])
        self.assertIsNone(self.store.get_video(f"{BV}:100", 3600))

    async def test_available_subtitle_does_not_require_stt_preflight(self):
        async def missing_stt(umo):
            self.fail("A video with subtitles must not resolve an STT provider")

        self.service.asr_preflight = missing_stt
        job = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(job["status"], "completed")
        self.assertEqual(self.audio.calls, [])

    async def test_account_change_and_live_qr_reject_jobs_but_expired_qr_resumes(self):
        self.service.paused = True
        with self.assertRaises(ReaderError) as raised:
            self.service.submit(BV, GROUP_A, "111")
        self.assertEqual(raised.exception.code, "account_changing")
        self.service.paused = False
        self.service.pause_until = time.monotonic() + 3600
        with self.assertRaises(ReaderError) as raised:
            self.service.submit(BV, GROUP_A, "111")
        self.assertEqual(raised.exception.code, "account_changing")
        self.assertEqual(self.store.jobs(), [])
        self.service.pause_until = time.monotonic() - 1
        resumed = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(resumed["status"], "completed")

    async def test_default_silent_success_keeps_umo_and_evidence_without_final_or_delivery(self):
        job = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(job["status"], "completed")
        self.assertIs(job["publish_result"], False)
        self.assertEqual(job["umo"], GROUP_A)
        self.assertIn("内部阅读笔记", job["result"])
        self.assertIn("末尾限定条件", job["result"])
        self.assertEqual(self.deliveries, [])
        self.assertFalse(any(stage == "final" for _, _, stage in self.generations))
        self.assertEqual(self.store.get_context(GROUP_A, "111", 3600), f"{BV}:100")
        cached = self.store.get_video(f"{BV}:100", 3600)
        self.assertTrue(cached[1].complete)
        self.assertIn("末尾限定条件", cached[2])

    async def test_silent_failure_and_retry_remain_silent(self):
        self.client.error = ReaderError("network_error", "测试网络错误")
        failed = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(self.deliveries, [])
        self.assertIsNone(self.store.get_context(GROUP_A, "111", 3600))
        self.client.error = None
        retried = await self.finish(self.service.retry(failed["id"]))
        self.assertEqual(retried["status"], "completed")
        self.assertIs(retried["publish_result"], False)
        self.assertEqual(retried["umo"], GROUP_A)
        self.assertEqual(self.deliveries, [])
        self.assertFalse(any(stage == "final" for _, _, stage in self.generations))

    async def test_silent_cached_read_never_reuses_public_answer(self):
        await self.finish(self.service.submit(BV, GROUP_A, "111", publish_result=True))
        self.deliveries.clear()
        self.generations.clear()
        silent = await self.finish(self.service.submit(BV, GROUP_B, "222"))
        self.assertEqual(silent["status"], "completed")
        self.assertEqual(len(self.client.subtitle_calls), 1)
        self.assertEqual(self.generations, [])
        self.assertEqual(self.deliveries, [])
        self.assertNotIn(GROUP_A, silent["result"])
        self.assertIn("末尾限定条件", silent["result"])
        self.assertEqual(self.store.get_context(GROUP_B, "222", 3600), f"{BV}:100")

    async def test_silent_long_read_uses_session_model_and_only_neutral_stages(self):
        self.client.subtitle = Transcript("subtitle", "zh", [Segment(0, 30, "全文证据" * 2500)])
        job = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(job["status"], "completed")
        self.assertTrue(self.generations)
        self.assertTrue(
            all(umo == GROUP_A and stage in {"map", "reduce"} for _, umo, stage in self.generations)
        )
        self.assertEqual(self.deliveries, [])
        self.assertEqual(self.store.get_context(GROUP_A, "111", 3600), f"{BV}:100")

    async def test_silent_neutral_model_failure_preserves_extraction_for_silent_retry(self):
        self.client.subtitle = Transcript("subtitle", "zh", [Segment(0, 30, "全文证据" * 1500)])
        self.model_error = True
        failed = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(failed["status"], "failed")
        self.assertIsNotNone(self.store.get_video(f"{BV}:100", 3600))
        self.assertIsNone(self.store.get_context(GROUP_A, "111", 3600))
        self.assertEqual(self.deliveries, [])
        self.model_error = False
        retried = await self.finish(self.service.retry(failed["id"]))
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(len(self.client.subtitle_calls), 1)
        self.assertEqual(self.deliveries, [])
        self.assertFalse(any(stage == "final" for _, _, stage in self.generations))

    async def test_delivery_mode_is_part_of_submit_deduplication_and_retry(self):
        self.client.gate = asyncio.Event()
        silent = self.service.submit(BV, GROUP_A, "111")
        repeated = self.service.submit(BV, GROUP_A, "111")
        public = self.service.submit(BV, GROUP_A, "111", publish_result=True)
        self.assertEqual(silent["id"], repeated["id"])
        self.assertNotEqual(silent["id"], public["id"])
        self.client.gate.set()
        silent, public = await asyncio.gather(self.finish(silent), self.finish(public))
        self.assertEqual(len(self.deliveries), 1)
        self.assertIs(silent["publish_result"], False)
        self.assertIs(public["publish_result"], True)
        retried = await self.finish(self.service.retry(public["id"]))
        self.assertIs(retried["publish_result"], True)
        self.assertEqual(len(self.deliveries), 2)

    async def test_incomplete_material_never_binds_and_partial_cache_is_refetched(self):
        self.client.subtitle = Transcript(
            "subtitle", "zh", [Segment(0, 3, "只有开头")], complete=False
        )
        failed = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(failed["status"], "failed")
        self.assertIsNone(self.store.get_context(GROUP_A, "111", 3600))
        self.assertIsNone(self.store.get_video(f"{BV}:100", 3600))
        info = await self.client.get_video(SimpleRef(1))
        self.store.cache(info, self.client.subtitle, "旧版部分笔记")
        self.client.subtitle = Transcript("subtitle", "zh", [Segment(0, 30, "完整后半段证据")])
        retried = await self.finish(self.service.retry(failed["id"]))
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(len(self.client.subtitle_calls), 2)
        self.assertIn("完整后半段证据", retried["result"])
        self.assertEqual(self.deliveries, [])

    async def test_migrated_legacy_job_retry_defaults_to_silent(self):
        directory = Path(self.temporary.name) / "legacy"
        create_legacy_database(directory)
        legacy = Store(directory)
        service = ReaderService(
            legacy,
            self.client,
            self.audio,
            self.service.generate,
            self.service.deliver,
            logging.getLogger("legacy-test"),
        )
        try:
            job = service.retry("legacy-job")
            await asyncio.wait_for(service.handles[job["id"]], 5)
            saved = legacy.job(job["id"])
            self.assertEqual(saved["status"], "completed")
            self.assertIs(saved["publish_result"], False)
            self.assertEqual(saved["umo"], GROUP_A)
            self.assertEqual(self.deliveries, [])
            self.assertFalse(any(stage == "final" for _, _, stage in self.generations))
        finally:
            await service.close()
            legacy.close()

    async def test_background_visual_enrichment_preserves_lyrics_and_current_part(self):
        lyrics = Transcript("astrbot_stt", "zh", [Segment(0, 30, "只是背景音乐的歌词原文")])
        self.client.error = ReaderError("empty_subtitle", "无平台字幕")
        self.audio.transcribe = AsyncMock(return_value=lyrics)
        visual = VISUAL_NOTE_MARKER + "\n[00:12] 采样画面出现战斗剪辑，非连续观看。"
        enrich = AsyncMock(return_value=visual)
        self.service.visual_enrich = enrich

        job = await self.finish(
            self.service.submit(f"{BV}?p=2", GROUP_A, "111", "这个剪辑怎么样？")
        )

        self.assertEqual(job["status"], "completed")
        enrich.assert_awaited_once()
        info, transcript, umo, question, summary = enrich.call_args.args
        self.assertEqual((info.page, info.cid), (2, 200))
        self.assertIs(transcript, lyrics)
        self.assertEqual((umo, question, summary), (GROUP_A, "这个剪辑怎么样？", ""))
        saved = self.store.get_video(info.key, 3600)
        self.assertEqual(saved[1].to_dict(), lyrics.to_dict())
        self.assertIn("歌词原文", saved[2])
        self.assertIn(visual, saved[2])
        self.assertIn("另含采样画面转述；非连续观看", job["result"])
        self.assertNotIn("未分析画面", job["result"])
        self.assertEqual(self.deliveries, [])
        self.assertFalse(any(stage == "final" for _, _, stage in self.generations))

    async def test_completed_visual_cache_prevents_duplicate_callback_on_new_job(self):
        visual = (
            VISUAL_NOTE_MARKER
            + "\n"
            + json.dumps(
                {
                    "quality_version": 2,
                    "quality_signature": visual_note_signature(self.store.settings()),
                    "source": "video",
                    "description": "[00:12] 有效画面证据。",
                },
                ensure_ascii=False,
            )
        )
        enrich = AsyncMock(return_value=visual)
        self.service.visual_enrich = enrich
        first = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        second = await self.finish(self.service.submit(BV, GROUP_B, "222"))
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(second["status"], "completed")
        enrich.assert_awaited_once()
        self.assertEqual(len(self.client.subtitle_calls), 1)
        self.assertEqual(self.store.get_video(f"{BV}:100", 3600)[2].count(VISUAL_NOTE_MARKER), 1)
        self.assertEqual(self.deliveries, [])

    async def test_old_blurry_visual_cache_is_replaced_without_repeating_subtitles(self):
        first = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(first["status"], "completed")
        info, transcript, notes = self.store.get_video(f"{BV}:100", 3600)
        self.store.cache(
            info,
            transcript,
            notes + "\n\n" + VISUAL_NOTE_MARKER + '\n{"description":"旧缩略图看不清"}',
        )
        fresh = (
            VISUAL_NOTE_MARKER
            + "\n"
            + json.dumps(
                {
                    "quality_version": 2,
                    "quality_signature": visual_note_signature(self.store.settings()),
                    "source": "video",
                    "description": "新的实际视频帧，可读设置面板",
                },
                ensure_ascii=False,
            )
        )
        self.service.visual_enrich = AsyncMock(return_value=fresh)
        second = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(second["status"], "completed")
        self.service.visual_enrich.assert_awaited_once()
        cached = self.store.get_video(info.key, 3600)
        self.assertEqual(cached[1].text, transcript.text)
        self.assertEqual(len(self.client.subtitle_calls), 1)
        self.assertEqual(cached[2].count(VISUAL_NOTE_MARKER), 1)
        self.assertNotIn("旧缩略图看不清", cached[2])
        self.assertIn("新的实际视频帧", cached[2])
        self.assertEqual(self.deliveries, [])

    async def test_visual_callback_errors_are_private_and_leave_successful_text_reading_intact(
        self,
    ):
        for error in (
            ReaderError("vision_quota", "SECRET_TOKEN credit details"),
            RuntimeError("SECRET_TOKEN signed URL"),
        ):
            with self.subTest(error=type(error).__name__):
                self.service.visual_enrich = AsyncMock(side_effect=error)
                with self.assertLogs("reader-test", level="INFO") as observed:
                    job = await self.finish(self.service.submit(BV, GROUP_A, "111"))
                self.assertEqual(job["status"], "completed")
                self.assertIn("开头事实", job["result"])
                self.assertIn("未分析画面", job["result"])
                self.assertNotIn("SECRET_TOKEN", "\n".join(observed.output))
                self.assertNotIn("SECRET_TOKEN", job["result"])
        self.assertEqual(self.deliveries, [])
        self.assertFalse(any(stage == "final" for _, _, stage in self.generations))

    async def test_empty_invalid_and_oversized_visual_results_are_not_cached_as_evidence(self):
        for invalid in (
            None,
            "",
            VISUAL_NOTE_MARKER,
            "未带来源标记的描述",
            VISUAL_NOTE_MARKER + "字" * 20000,
        ):
            with self.subTest(kind=type(invalid).__name__):
                self.service.visual_enrich = AsyncMock(return_value=invalid)
                job = await self.finish(self.service.submit(BV, GROUP_A, "111"))
                self.assertEqual(job["status"], "completed")
                self.assertIn("未分析画面", job["result"])
                self.assertNotIn(VISUAL_NOTE_MARKER, self.store.get_video(f"{BV}:100", 3600)[2])
        self.assertEqual(self.deliveries, [])

    async def test_daily_reading_never_initiates_visual_enrichment(self):
        enrich = AsyncMock(return_value=VISUAL_NOTE_MARKER + "\n画面证据")
        self.service.visual_enrich = enrich
        info, transcript, notes = await self.service.read_for_digest(BV, GROUP_A)
        enrich.assert_not_awaited()
        self.assertEqual(transcript.text, self.client.subtitle.text)
        self.assertNotIn(VISUAL_NOTE_MARKER, notes)
        self.assertEqual(self.store.jobs(), [])
        self.assertEqual(self.deliveries, [])

    async def test_stale_visual_cache_never_reaches_manual_reply_when_refresh_unavailable(self):
        info = VideoInfo(BV, 170001, 100, 1, "离线测试视频", "作者", 30, pages=2)
        for callback in (
            None,
            AsyncMock(return_value=""),
            AsyncMock(return_value=None),
            AsyncMock(side_effect=ReaderError("vision_failed", "测试图片服务不可用")),
        ):
            with self.subTest(callback=type(callback).__name__):
                self.store.cache(
                    info,
                    self.client.subtitle,
                    "保留独立字幕笔记\n\n"
                    + VISUAL_NOTE_MARKER
                    + '\n{"description":"旧低清缩略图无法看清"}',
                )
                self.service.visual_enrich = callback
                self.generations.clear()
                job = await self.finish(
                    self.service.submit(BV, GROUP_A, "111", "讲讲内容", publish_result=True)
                )
                self.assertEqual(job["status"], "completed")
                self.assertIn("未分析画面", job["result"])
                final = [prompt for prompt, _, stage in self.generations if stage == "final"]
                self.assertEqual(len(final), 1)
                self.assertIn("保留独立字幕笔记", final[0])
                self.assertIn("开头事实", final[0])
                self.assertNotIn("旧低清缩略图", final[0])
                self.assertNotIn(VISUAL_NOTE_MARKER, final[0])
                if callback is not None:
                    callback.assert_awaited_once()
        self.assertEqual(self.client.subtitle_calls, [])
        self.assertEqual(self.audio.calls, [])

    async def test_digest_discards_legacy_and_fallback_notes_without_requesting_images(self):
        info = VideoInfo(BV, 170001, 100, 1, "离线测试视频", "作者", 30, pages=2)
        fallback = json.dumps(
            {
                "quality_version": 2,
                "quality_signature": visual_note_signature(self.store.settings()),
                "source": "storyboard",
                "description": "降级后的低清预览看不清",
            }
        )
        for note in ('{"description":"旧低清预览看不清"}', fallback):
            with self.subTest(note=note):
                self.store.cache(
                    info,
                    self.client.subtitle,
                    "独立字幕笔记\n\n" + VISUAL_NOTE_MARKER + "\n" + note,
                )
                self.service.visual_enrich = AsyncMock(return_value="不应调用")
                _, transcript, notes = await self.service.read_for_digest(BV, GROUP_A)
                self.assertEqual(notes, "独立字幕笔记")
                self.assertEqual(transcript.text, self.client.subtitle.text)
                self.service.visual_enrich.assert_not_awaited()
        self.assertEqual(self.generations, [])
        self.assertEqual(self.client.subtitle_calls, [])
        self.assertEqual(self.audio.calls, [])
        self.assertEqual(self.store.jobs(), [])
        self.assertEqual(self.deliveries, [])

    async def test_cancel_during_visual_callback_does_not_commit_partial_visual_notes(self):
        entered = asyncio.Event()

        async def blocked(*_args):
            entered.set()
            await asyncio.Event().wait()
            return VISUAL_NOTE_MARKER + "\n不应写入"

        self.service.visual_enrich = blocked
        job = self.service.submit(BV, GROUP_A, "111")
        await asyncio.wait_for(entered.wait(), 3)
        handle = self.service.handles[job["id"]]
        self.assertTrue(self.service.cancel(job["id"]))
        with self.assertRaises(asyncio.CancelledError):
            await handle
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        cached = self.store.get_video(f"{BV}:100", 3600)
        self.assertEqual(cached[1].text, self.client.subtitle.text)
        self.assertNotIn(VISUAL_NOTE_MARKER, cached[2])
        self.assertEqual(self.deliveries, [])

    async def test_visual_child_cancellation_updates_job_before_owner_cancel_cleanup(self):
        self.service.visual_enrich = AsyncMock(side_effect=asyncio.CancelledError())
        job = self.service.submit(BV, GROUP_A, "111")
        handle = self.service.handles[job["id"]]
        with self.assertRaises(asyncio.CancelledError):
            await handle
        await asyncio.sleep(0)
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.assertNotIn(job["id"], self.service.handles)
        self.assertNotIn(VISUAL_NOTE_MARKER, self.store.get_video(f"{BV}:100", 3600)[2])
        self.assertEqual(self.deliveries, [])

    async def test_explicit_published_result_uses_visual_evidence_and_original_session_generation(
        self,
    ):
        visual = VISUAL_NOTE_MARKER + "\n[00:20] 采样可见设置面板。"
        self.service.visual_enrich = AsyncMock(return_value=visual)
        job = await self.finish(
            self.service.submit(BV, GROUP_A, "111", "这个视频讲什么？", publish_result=True)
        )
        self.assertEqual(job["status"], "completed")
        self.service.visual_enrich.assert_awaited_once()
        final = [(prompt, umo) for prompt, umo, stage in self.generations if stage == "final"]
        self.assertEqual(len(final), 1)
        self.assertEqual(final[0][1], GROUP_A)
        payload = json.loads(final[0][0][final[0][0].index("{") :])
        self.assertIn(visual, payload["overview"])
        self.assertEqual(len(self.deliveries), 1)
        self.assertIn("另含采样画面转述；非连续观看", self.deliveries[0][1])
        self.assertIn(f"当前会话{GROUP_A}的人格回复", self.deliveries[0][1])

    async def test_visual_callback_is_not_called_when_full_text_material_fails(self):
        self.client.subtitle = Transcript(
            "subtitle", "zh", [Segment(0, 2, "只有歌词开头")], complete=False
        )
        enrich = AsyncMock(return_value=VISUAL_NOTE_MARKER + "\n画面资料")
        self.service.visual_enrich = enrich
        job = await self.finish(self.service.submit(BV, GROUP_A, "111"))
        self.assertEqual(job["status"], "failed")
        enrich.assert_not_awaited()
        self.assertIsNone(self.store.get_video(f"{BV}:100", 3600))


class SimpleRef:
    def __init__(self, page):
        self.page = page


def create_legacy_database(directory):
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(directory / "reader.sqlite3")
    connection.execute("""CREATE TABLE jobs (
        id TEXT PRIMARY KEY, url TEXT NOT NULL, umo TEXT NOT NULL,
        sender TEXT NOT NULL, question TEXT NOT NULL, status TEXT NOT NULL,
        stage TEXT NOT NULL, title TEXT NOT NULL, progress INTEGER NOT NULL,
        error TEXT NOT NULL, result TEXT NOT NULL,
        created_at REAL NOT NULL, updated_at REAL NOT NULL)""")
    connection.execute(
        "INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "legacy-job",
            BV,
            GROUP_A,
            "111",
            "旧问题",
            "failed",
            "旧状态",
            "旧任务",
            0,
            "旧错误",
            "",
            time.time(),
            time.time(),
        ),
    )
    connection.commit()
    connection.close()


class StoreRecoveryTests(unittest.TestCase):
    def test_legacy_schema_migration_is_idempotent_and_new_inserts_use_named_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            create_legacy_database(root)
            for _ in range(2):
                store = Store(root)
                try:
                    self.assertIs(store.job("legacy-job")["publish_result"], False)
                    columns = [row[1] for row in store.db.execute("PRAGMA table_info(jobs)")]
                    self.assertEqual(columns.count("publish_result"), 1)
                    silent = store.create_job(BV, GROUP_A)
                    explicit = store.create_job(BV, GROUP_B, publish_result=True)
                    self.assertIs(silent["publish_result"], False)
                    self.assertIs(explicit["publish_result"], True)
                    self.assertEqual(explicit["umo"], GROUP_B)
                    self.assertTrue(
                        all(type(job["publish_result"]) is bool for job in store.jobs())
                    )
                finally:
                    store.close()

    def test_restart_marks_only_unfinished_jobs_interrupted(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            queued = store.create_job(BV)
            running = store.create_job(BV)
            complete = store.create_job(BV)
            store.update_job(running["id"], status="running")
            store.update_job(complete["id"], status="completed", result="已有结果")
            store.close()
            reopened = Store(Path(directory))
            try:
                for identity in (queued["id"], running["id"]):
                    self.assertEqual(reopened.job(identity)["status"], "failed")
                    self.assertIn("重启", reopened.job(identity)["error"])
                self.assertEqual(reopened.job(complete["id"])["result"], "已有结果")
                self.assertEqual(reopened.job(complete["id"])["status"], "completed")
            finally:
                reopened.close()

    def test_context_reserves_timestamp_space_and_short_notes_are_sent_once(self):
        transcript = Transcript(
            "subtitle", "zh", [Segment(i * 2, i * 2 + 2, "四个汉字") for i in range(1600)]
        )
        summary, evidence = context_payload(transcript, "摘要" * 2500, "23:00讲什么")
        self.assertLessEqual(len(summary) + len(evidence), 10000)
        self.assertIn("23:00", evidence)
        short = Transcript("subtitle", "zh", [Segment(0, 12, "精简示例")])
        summary, evidence = context_payload(short, "[00:00–00:12] 精简示例", "讲什么")
        self.assertEqual((summary + evidence).count("精简示例"), 1)

    def test_question_time_retrieves_end_of_long_video(self):
        transcript = Transcript(
            "subtitle",
            "zh",
            [
                Segment(index * 30, index * 30 + 30, f"时间段{index}的资料" + "字" * 1000)
                for index in range(60)
            ],
        )
        evidence = context_evidence(transcript, "全片概览", "29:00的结论是什么", limit=3500)
        self.assertIn("时间段58的资料", evidence)
        self.assertLess(len(evidence), 3500)


class VisualNoteQualityTests(unittest.TestCase):
    def note(self, settings=None, **patch):
        payload = {
            "quality_version": 2,
            "quality_signature": visual_note_signature(settings or {}),
            "source": "video",
            "description": "视频解码证据",
            **patch,
        }
        return "字幕中性笔记\n\n" + VISUAL_NOTE_MARKER + "\n" + json.dumps(payload)

    def test_current_video_note_is_reused(self):
        self.assertTrue(visual_note_is_current(self.note(), {}))

    def test_local_frame_requests_and_failed_scene_probes_never_replace_overviews(self):
        for sampling in (
            {"mode": "range"},
            {"mode": "timestamps"},
            {"mode": "overview", "probe_failed": True},
        ):
            self.assertFalse(visual_note_is_current(self.note(sampling=sampling), {}))
        self.assertTrue(visual_note_is_current(self.note(sampling={"mode": "overview"}), {}))
        self.assertNotIn("sampling", visual_note_signature({"visual_sampling": "uniform"}))
        self.assertFalse(visual_note_is_current(self.note(), {"visual_sampling": "scene"}))
        self.assertEqual(visual_note_signature({"visual_sampling": "scene"})["sampling"], "scene")

    def test_old_version_and_invalid_notes_are_not_current(self):
        for note in (
            "普通文字笔记",
            self.note(quality_version=1),
            VISUAL_NOTE_MARKER + '\n{"description":"旧缩略图"}',
            VISUAL_NOTE_MARKER + "\n旧格式转述",
            VISUAL_NOTE_MARKER + "\n[]",
        ):
            with self.subTest(note=note):
                self.assertFalse(visual_note_is_current(note, {}))

    def test_higher_dimensions_download_budget_and_density_refresh_old_note(self):
        for changed in (
            {"visual_frame_width": 1280},
            {"visual_max_video_mb": 256},
            {"visual_frames_per_minute": 8},
            {"visual_max_frames": 32},
            {"vision_provider_id": "new-model"},
            {"visual_mode": "describe"},
        ):
            with self.subTest(settings=changed):
                self.assertFalse(visual_note_is_current(self.note(), changed))

    def test_low_resolution_fallback_does_not_prevent_later_video_retry(self):
        self.assertFalse(visual_note_is_current(self.note(source="storyboard"), {}))
        economy = {"visual_source": "storyboard"}
        self.assertTrue(visual_note_is_current(self.note(economy, source="storyboard"), economy))

    def test_removing_visual_notes_preserves_caption_notes(self):
        self.assertEqual(strip_visual_note(self.note()), "字幕中性笔记")
        self.assertEqual(strip_visual_note("只有字幕"), "只有字幕")


if __name__ == "__main__":
    unittest.main()
