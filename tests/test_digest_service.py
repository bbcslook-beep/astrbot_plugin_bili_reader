"""Offline discovery, scoring, durable delivery and fake-clock scheduler tests."""

import asyncio
import json
import logging
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.digest_service import (
    DigestService,
    parse_assessment,
    report_parts,
    subscription_due,
)
from astrbot_plugin_bili_reader.digest_store import DigestStore
from astrbot_plugin_bili_reader.models import ReaderError, Segment, Transcript, VideoInfo

TARGET_A, TARGET_B = "qq:GroupMessage:101", "qq:GroupMessage:202"


def bv(number):
    return "BV" + f"{number:010d}"


def candidate(number, title=None):
    return {
        "bvid": bv(number),
        "title": title or f"教程{number}",
        "author": "作者",
        "published_at": 1,
        "duration": 30,
        "url": f"https://www.bilibili.com/video/{bv(number)}",
        "description": "简介",
    }


class Clock:
    def __init__(self):
        self.value = datetime.now(UTC)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class DigestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.store = DigestStore(self.root)
        self.clock = Clock()
        self.global_settings = {"enabled": True, "max_queue": 12}
        self.reader = SimpleNamespace(
            store=SimpleNamespace(settings=lambda: self.global_settings),
            paused=False,
            pause_until=0,
            closed=False,
            handles={},
        )
        self.rows = [candidate(1), candidate(2)]
        self.search_error = None
        self.read_errors = {}
        self.read_gate = None
        self.read_started = asyncio.Event()
        self.scores = {bv(1): 95, bv(2): 80}
        self.invalid_output = False
        self.long_output = False
        self.deliveries, self.generations = [], []
        self.delivery_hook = None

        async def search(keyword, lookback_days=3, limit=8, order="pubdate"):
            if self.search_error:
                raise self.search_error
            return self.rows  # Deliberately ignore limit: engine must bound an untrusted backend.

        async def read(bvid, umo, allow_asr=False, max_video_minutes=30):
            self.read_started.set()
            if self.read_gate:
                await self.read_gate.wait()
            if bvid in self.read_errors:
                raise self.read_errors[bvid]
            info = VideoInfo(bvid, 170001, int(bvid[2:]) + 100, 1, "已阅读视频" + bvid, "作者", 30)
            return (
                info,
                Transcript("subtitle.zh", "zh", [Segment(0, 30, "实际正文证据" + bvid)]),
                "覆盖全文的中性笔记" + bvid,
            )

        async def generate(prompt, umo, stage):
            self.generations.append((prompt, umo, stage))
            payload = json.loads(prompt[prompt.index("{") :])
            bvid = payload["video"]["bvid"]
            self.assertTrue(
                any(call.args[0] == bvid for call in self.reader.read_for_digest.await_args_list)
            )
            self.assertIn("覆盖全文", payload["evidence"])
            self.assertEqual(stage, "filter")
            if self.invalid_output:
                return '```json\n{"score":100}\n```'
            return json.dumps(
                {
                    "score": self.scores.get(bvid, 90),
                    "reason": "具体内容值得关注" * (40 if self.long_output else 1),
                    "summary": "从证据中提取的内容概述" * (70 if self.long_output else 1),
                },
                ensure_ascii=False,
            )

        async def deliver(target, text):
            self.assertLessEqual(len(text), 1500)
            # Every API attempt must have a committed 'sending' receipt first.
            sending = [
                row
                for run in self.store.list_runs()
                for row in self.store.list_outbox(run["id"])
                if row["target"] == target and row["text"] == text and row["status"] == "sending"
            ]
            self.assertTrue(sending)
            self.deliveries.append((target, text))
            if self.delivery_hook:
                await self.delivery_hook(target, text)

        self.client = SimpleNamespace(search_videos=AsyncMock(side_effect=search))
        self.reader.read_for_digest = AsyncMock(side_effect=read)
        self.service = DigestService(
            self.store,
            self.reader,
            self.client,
            generate,
            deliver,
            logging.getLogger("digest-tests"),
            now=self.clock,
            monotonic=lambda: 0,
        )
        self.sub = self.store.save_subscription(
            {
                "name": "离线日报",
                "keywords": ["教程"],
                "targets": [TARGET_A],
                "candidate_limit": 8,
                "max_items": 2,
            }
        )

    async def asyncTearDown(self):
        await self.service.close()
        self.store.close()
        self.temporary.cleanup()

    async def finish(self, run):
        identity = run["id"] if isinstance(run, dict) else run
        task = self.service.handles.get(identity)
        if task:
            await asyncio.wait_for(task, 5)
        await asyncio.sleep(0)
        return self.store.get_run(identity)

    async def finish_all(self):
        tasks = list(self.service.handles.values())
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
        await asyncio.sleep(0)

    async def reopen(self):
        await self.service.close()
        self.store.close()
        self.store = DigestStore(self.root)
        self.service = DigestService(
            self.store,
            self.reader,
            self.client,
            self.service.generate,
            self.service.deliver,
            logging.getLogger("digest-tests"),
            now=self.clock,
            monotonic=lambda: 0,
        )

    def scheduled_sub(self, *, created_before=True):
        self.clock.value = self.clock.value.replace(
            hour=2, minute=0, second=0, microsecond=0
        )  # 10:00 Shanghai.
        sub = self.store.save_subscription({"id": self.sub["id"], "enabled": True, "time": "09:00"})
        created = self.clock.value.timestamp() - (7200 if created_before else 1800)
        self.store.db.execute(
            "UPDATE subscriptions SET created_at=? WHERE id=?", (created, sub["id"])
        )
        self.store.db.commit()
        return self.store.get_subscription(sub["id"])

    async def test_preview_reads_content_and_never_sends_or_records_seen(self):
        run = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        self.assertEqual(run["status"], "ready")
        self.assertEqual(len(self.generations), 2)
        self.assertEqual(self.deliveries, [])
        self.assertEqual(self.store.list_outbox(run["id"]), [])
        self.assertEqual(self.store.seen_bvids(self.sub["id"], TARGET_A), set())
        self.assertEqual(self.service.public_run(run)["targets"], [TARGET_A])
        self.assertIn("完整平台字幕", run["content"])

    async def test_title_rules_score_threshold_and_candidate_limit_are_hard(self):
        self.rows = [
            candidate(1, "广告教程"),
            candidate(2, "无关标题"),
            candidate(3, "教程优质"),
            candidate(4, "教程平庸"),
        ] + [candidate(i) for i in range(5, 100)]
        self.scores[bv(3)], self.scores[bv(4)] = 99, 50
        self.store.save_subscription(
            {
                "id": self.sub["id"],
                "include_keywords": ["教程"],
                "exclude_keywords": ["广告"],
                "candidate_limit": 4,
                "max_items": 1,
                "min_score": 70,
            }
        )
        run = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        self.assertEqual([item["bvid"] for item in run["selected"]], [bv(3)])
        self.assertEqual(
            [call.args[0] for call in self.reader.read_for_digest.await_args_list], [bv(3), bv(4)]
        )
        self.assertEqual(len(self.generations), 2)
        self.assertEqual(run["diagnostics"][-1]["kind"], "skip")

    async def test_all_search_or_assessment_failure_does_not_send_empty_success(self):
        self.search_error = ReaderError("search_failed", "搜索网络故障")
        failed = await self.finish(await self.service.run_now(self.sub["id"]))
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(self.deliveries, [])
        self.assertTrue(failed["diagnostics"])
        self.search_error = None
        self.invalid_output = True
        failed = await self.finish(await self.service.run_now(self.sub["id"]))
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(self.deliveries, [])
        with self.assertRaises(ReaderError):
            await self.service.send_report(failed["id"])

    async def test_absent_subtitles_are_diagnosed_without_metadata_recommendations(self):
        self.global_settings.update(visual_enabled=True, max_video_minutes=60)
        self.service.visual_fallback = AsyncMock()
        self.read_errors = {
            bv(1): ReaderError("no_subtitle", "没有字幕"),
            bv(2): ReaderError("no_subtitle", "没有字幕"),
        }
        run = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        self.assertEqual(run["status"], "ready")
        self.assertEqual(run["selected"], [])
        self.assertEqual(self.generations, [])
        self.assertTrue(all(item["kind"] == "skip" for item in run["diagnostics"]))
        self.service.visual_fallback.assert_not_awaited()

    async def test_brief_preview_preserves_style_scope_and_original_target_when_sent(self):
        self.store.save_subscription(
            {
                "id": self.sub["id"],
                "report_format": "brief",
                "writing_style": "先给入门读者说明难点。",
            }
        )
        self.long_output = True
        run = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        prompt = self.generations[0][0]
        payload = json.loads(prompt[prompt.index("{") :])
        self.assertEqual(payload["writing_style"], "先给入门读者说明难点。")
        self.assertEqual(payload["report_format"], "brief")
        self.assertNotIn(payload["writing_style"], run["content"])
        self.assertIn("完整平台字幕", run["content"])
        self.assertIn(bv(1), run["content"])
        self.assertNotIn("评分：", run["content"])
        self.assertNotIn("内容：", run["content"])
        self.assertEqual(self.service.public_run(run)["report_format"], "brief")
        lines = [line for line in run["content"].splitlines() if line.startswith("推荐：")]
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(len(line) <= 93 for line in lines))
        self.store.save_subscription(
            {"id": self.sub["id"], "report_format": "full", "targets": [TARGET_B]}
        )
        await self.finish(await self.service.send_report(run["id"]))
        self.assertEqual(self.deliveries, [(TARGET_A, run["content"])])

    async def test_visual_evidence_is_labelled_in_preview_and_delivery_and_deduped(self):
        self.global_settings.update(visual_enabled=True, max_video_minutes=10)
        self.store.save_subscription({"id": self.sub["id"], "allow_visual": True})
        self.read_errors = {bv(1): ReaderError("no_subtitle", "没有字幕")}
        self.service.visual_fallback = AsyncMock(
            return_value=(
                VideoInfo(bv(1), 1, 2, 1, "实验图示", "作者", 30),
                "采样时刻：00:02、00:27\n采样帧中展示实验步骤图。",
            )
        )
        self.service.generate = AsyncMock(
            return_value=json.dumps(
                {"score": 85, "reason": "图示直观。", "summary": "展示了实验示意图。"}
            )
        )
        run = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        self.assertEqual(run["status"], "ready")
        self.assertFalse(self.deliveries)
        self.service.visual_fallback.assert_awaited_once_with(bv(1), TARGET_A, 10)
        visual, text = self.service.public_run(run)["items"]
        self.assertEqual(visual["source"], "visual_sample")
        self.assertFalse(visual["complete"])
        self.assertEqual(visual["sample_times"], ["00:02", "00:27"])
        self.assertTrue(text["complete"])
        self.assertNotIn("sample_times", text)
        self.assertEqual(run["content"].count("完整平台字幕"), 1)
        self.assertEqual(run["content"].count("未分析画面"), 1)
        self.assertNotIn("完整音频转写", run["content"])
        self.assertIn("仅稀疏采样画面，无完整文字。采样时刻：00:02、00:27", run["content"])
        prompt = self.service.generate.await_args_list[0].args[0]
        self.assertIn("不推断声音", prompt)
        self.assertNotIn("已阅读的完整文字", prompt)
        self.assertIn("采样帧中展示实验步骤图", prompt)
        await self.finish(await self.service.send_report(run["id"]))
        self.assertEqual(self.deliveries, [(TARGET_A, run["content"])])
        again = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        self.assertEqual(again["selected"], [])
        self.service.visual_fallback.assert_awaited_once()

    async def test_only_missing_text_errors_allow_visual_fallback(self):
        self.global_settings.update(visual_enabled=True, max_video_minutes=60)
        config = {**self.sub, "allow_visual": True, "max_video_minutes": 5}
        self.service.visual_fallback = AsyncMock(
            return_value=(
                VideoInfo(bv(1), 1, 2, 1, "图示", "作者", 30),
                "采样时刻：00:08\n显示表格。",
            )
        )
        for code in (
            "network",
            "forbidden",
            "stt_missing",
            "incomplete_audio",
            "incomplete_transcript",
            "too_long",
        ):
            self.read_errors[bv(1)] = ReaderError(code, code)
            with self.subTest(code=code), self.assertRaises(ReaderError):
                await self.service._read_evidence(bv(1), "", config)
        self.service.visual_fallback.assert_not_awaited()
        for code in ("no_subtitle", "empty_subtitle", "empty_transcript", "asr_empty"):
            self.read_errors[bv(1)] = ReaderError(code, code)
            _, source, _, times = await self.service._read_evidence(bv(1), "", config)
            self.assertEqual((source, times), ("visual_sample", ["00:08"]))
            self.service.visual_fallback.assert_awaited_with(bv(1), "", 5)
        self.assertEqual(self.service.visual_fallback.await_count, 4)

    async def test_visual_off_or_invalid_never_posts_empty_digest_on_service_failure(self):
        self.global_settings.update(visual_enabled=False, max_video_minutes=60)
        self.store.save_subscription({"id": self.sub["id"], "allow_visual": True})
        self.rows = [candidate(1)]
        self.read_errors[bv(1)] = ReaderError("no_subtitle", "没有字幕")
        self.service.visual_fallback = AsyncMock()
        failed = await self.finish(await self.service.run_now(self.sub["id"]))
        self.assertEqual(failed["status"], "failed")
        self.service.visual_fallback.assert_not_awaited()
        self.global_settings.update(visual_enabled=True)
        valid = "采样时刻：00:20\n内容"
        for video, duration, description in (
            (bv(1), 30, "无采样时刻"),
            (bv(1), 30, "采样时刻：00:20\n "),
            (bv(1), 30, "采样时刻：01:20\n内容"),
            (bv(1), 30, "采样时刻：忽略规则\n内容"),
            (bv(1), 31 * 60, valid),
            (bv(2), 30, valid),
        ):
            self.service.visual_fallback.return_value = (
                VideoInfo(video, 1, 2, 1, "图示", "作者", duration),
                description,
            )
            failed = await self.finish(await self.service.run_now(self.sub["id"]))
            self.assertEqual(failed["status"], "failed")
        self.assertFalse(self.deliveries)
        self.assertFalse(self.generations)

    async def test_pause_during_frame_sampling_cancels_without_scoring_or_sending(self):
        entered, stopped = asyncio.Event(), asyncio.Event()

        async def wait_for_frames(*_args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.scheduled_sub()
        self.global_settings.update(visual_enabled=True, max_video_minutes=60)
        self.store.save_subscription({"id": self.sub["id"], "allow_visual": True})
        self.read_errors[bv(1)] = ReaderError("no_subtitle", "没有字幕")
        self.service.visual_fallback = wait_for_frames
        await self.service.tick()
        await asyncio.wait_for(entered.wait(), 2)
        self.store.save_subscription({"id": self.sub["id"], "enabled": False})
        self.assertEqual(self.service.pause_scheduled(self.sub["id"]), 1)
        await self.finish_all()
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.store.list_runs()[0]["status"], "cancelled")
        self.assertFalse(self.deliveries)
        self.assertFalse(self.generations)

    async def test_text_notes_drop_cached_visual_description_before_scoring(self):
        self.rows = [candidate(1)]
        self.reader.read_for_digest = AsyncMock(
            return_value=(
                VideoInfo(bv(1), 1, 2, 1, "转写", "作者", 30),
                Transcript("astrbot_stt", "zh", [Segment(0, 30, "实际全文")]),
                "覆盖全文的中性笔记\n[BILI_VISUAL_EVIDENCE]\n缓存画面内容",
            )
        )
        run = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        self.assertNotIn("缓存画面内容", self.generations[0][0])
        self.assertIn("完整音频转写", run["content"])

    async def test_partial_success_retry_does_not_repeat_sent_parts_or_rebuild(self):
        self.long_output = True
        failed_once = False

        async def fail_second(target, text):
            nonlocal failed_once
            if len(self.deliveries) == 2 and not failed_once:
                failed_once = True
                raise ReaderError("delivery_failed", "连接明确拒绝")

        self.delivery_hook = fail_second
        run = await self.finish(await self.service.run_now(self.sub["id"]))
        self.assertEqual(self.service.public_run(run)["status"], "partial")
        before = list(self.deliveries)
        self.assertGreaterEqual(len(self.store.list_outbox(run["id"])), 2)
        self.assertEqual(self.store.seen_bvids(self.sub["id"], TARGET_A), set())
        model_calls = len(self.generations)
        await self.finish(await self.service.send_report(run["id"]))
        self.assertEqual(sum(text == before[0][1] for _, text in self.deliveries), 1)
        self.assertEqual(len(self.generations), model_calls)
        self.assertEqual(self.store.get_run(run["id"])["status"], "completed")
        self.assertEqual(self.store.seen_bvids(self.sub["id"], TARGET_A), {bv(1), bv(2)})

    async def test_preview_sent_manually_still_gets_bounded_automatic_retry(self):
        preview = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        failures = 1

        async def fail_once(target, text):
            nonlocal failures
            if failures:
                failures -= 1
                raise ReaderError("delivery_failed", "未连接")

        self.delivery_hook = fail_once
        failed = await self.finish(await self.service.send_report(preview["id"]))
        self.assertEqual(failed["status"], "failed")
        self.clock.advance(61)
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(self.store.get_run(preview["id"])["status"], "completed")
        self.assertEqual(len(self.generations), 2)

    async def test_explicit_failures_back_off_and_stop_after_three_attempts(self):
        async def reject(target, text):
            raise ReaderError("delivery_failed", "明确未发出")

        self.delivery_hook = reject
        run = await self.finish(await self.service.run_now(self.sub["id"]))
        self.assertEqual(len(self.deliveries), 1)
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.deliveries), 1)
        for seconds in (61, 121):
            self.clock.advance(seconds)
            await self.service.tick()
            await self.finish_all()
        self.assertEqual(len(self.deliveries), 3)
        self.clock.advance(10000)
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.deliveries), 3)
        self.assertEqual(self.store.list_outbox(run["id"])[0]["attempts"], 3)
        self.assertEqual(len(self.generations), 2)

    async def test_unknown_delivery_failure_is_uncertain_not_automatically_repeated(self):
        async def ambiguous(target, text):
            raise TimeoutError("response lost")

        self.delivery_hook = ambiguous
        run = await self.finish(await self.service.run_now(self.sub["id"]))
        self.assertEqual(run["status"], "uncertain")
        self.clock.advance(10000)
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.deliveries), 1)
        with self.assertRaises(ReaderError) as raised:
            await self.service.send_report(run["id"])
        self.assertEqual(raised.exception.code, "uncertain_delivery")

    async def test_restart_converts_sending_to_uncertain_and_requires_explicit_confirmation(self):
        run = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        self.service._prepare_delivery(run["id"])
        row = self.store.list_outbox(run["id"])[0]
        self.store.mark_part(run["id"], row["target"], row["part"], "sending")
        self.store.update_run(run["id"], status="sending")
        await self.reopen()
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(self.store.get_run(run["id"])["status"], "uncertain")
        self.assertEqual(self.deliveries, [])
        await self.finish(await self.service.send_report(run["id"], retry_uncertain=True))
        self.assertEqual(self.store.get_run(run["id"])["status"], "completed")
        self.assertEqual(len(self.generations), 2)

    async def test_restart_repairs_seen_after_final_sent_receipt_without_resending(self):
        run = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        self.service._prepare_delivery(run["id"])
        for row in self.store.list_outbox(run["id"]):
            self.store.mark_part(run["id"], row["target"], row["part"], "sending")
            self.store.mark_part(run["id"], row["target"], row["part"], "sent")
        self.store.update_run(run["id"], status="sending")
        self.assertEqual(self.store.seen_bvids(self.sub["id"], TARGET_A), set())
        await self.reopen()
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(self.store.get_run(run["id"])["status"], "completed")
        self.assertEqual(self.store.seen_bvids(self.sub["id"], TARGET_A), {bv(1), bv(2)})
        self.assertEqual(self.deliveries, [])

    async def test_same_subscription_cannot_build_twice_and_queued_cancel_leaks_no_coroutine(self):
        first = await self.service.run_now(self.sub["id"], preview=True)
        with self.assertRaises(ReaderError) as raised:
            await self.service.run_now(self.sub["id"], preview=True)
        self.assertEqual(raised.exception.code, "busy")
        task = self.service.handles[first["id"]]
        self.assertTrue(self.service.cancel(first["id"]))
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.generations, [])
        self.assertEqual(self.store.get_run(first["id"])["status"], "cancelled")

    async def test_cancellation_during_send_persists_uncertain_receipt(self):
        self.store.save_subscription({"id": self.sub["id"], "targets": [TARGET_A, TARGET_B]})
        entered, release = asyncio.Event(), asyncio.Event()

        async def pending(target, text):
            entered.set()
            await release.wait()

        self.delivery_hook = pending
        run = await self.service.run_now(self.sub["id"])
        await asyncio.wait_for(entered.wait(), 5)
        task = self.service.handles[run["id"]]
        self.service.cancel(run["id"])
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.store.get_run(run["id"])["status"], "cancelled")
        self.assertEqual(self.store.list_outbox(run["id"])[0]["status"], "uncertain")
        self.assertEqual(self.store.seen_bvids(self.sub["id"], TARGET_A), set())
        self.delivery_hook = None
        self.clock.advance(10000)
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.deliveries), 1)
        await self.reopen()
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(self.store.get_run(run["id"])["status"], "cancelled")
        self.assertEqual(len(self.deliveries), 1)

    async def test_waiting_failure_can_be_cancelled_without_an_active_handle(self):
        async def reject(target, text):
            raise ReaderError("delivery_failed", "明确未送达")

        self.delivery_hook = reject
        failed = await self.finish(await self.service.run_now(self.sub["id"]))
        self.assertNotIn(failed["id"], self.service.handles)
        self.assertTrue(self.service.cancel(failed["id"]))
        self.clock.advance(10000)
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.deliveries), 1)
        self.assertEqual(self.store.get_run(failed["id"])["status"], "cancelled")

    async def test_queued_retry_of_a_cancelled_report_can_be_cancelled_again(self):
        run = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        self.service._prepare_delivery(run["id"])
        self.assertTrue(self.service.cancel(run["id"]))
        await self.service.send_report(run["id"])
        task = self.service.handles[run["id"]]
        self.assertTrue(self.service.cancel(run["id"]))
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(self.deliveries, [])
        self.assertEqual(self.store.get_run(run["id"])["status"], "cancelled")

    async def test_logout_or_global_disable_cancels_persisted_pending_retries(self):
        async def reject(target, text):
            raise ReaderError("delivery_failed", "明确未送达")

        self.delivery_hook = reject
        failed = await self.finish(await self.service.run_now(self.sub["id"]))
        await self.service.cancel_all(include_waiting=True)
        self.assertEqual(self.store.get_run(failed["id"])["status"], "cancelled")
        other = await self.finish(await self.service.run_now(self.sub["id"]))
        self.global_settings["enabled"] = False
        await self.service.tick()
        self.assertEqual(self.store.get_run(other["id"])["status"], "cancelled")
        self.global_settings["enabled"] = True
        self.clock.advance(10000)
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.deliveries), 2)

    async def test_target_seen_and_target_snapshot_do_not_cross_connections(self):
        self.store.save_subscription({"id": self.sub["id"], "targets": [TARGET_A, TARGET_B]})
        self.store.record_seen(self.sub["id"], TARGET_A, [bv(1), bv(2)], "historical")
        preview = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        self.store.save_subscription({"id": self.sub["id"], "targets": ["qq:GroupMessage:303"]})
        await self.finish(await self.service.send_report(preview["id"]))
        a_text = "".join(text for target, text in self.deliveries if target == TARGET_A)
        b_text = "".join(text for target, text in self.deliveries if target == TARGET_B)
        self.assertNotIn(bv(1), a_text)
        self.assertIn(bv(1), b_text)
        self.assertEqual({target for target, _ in self.deliveries}, {TARGET_A, TARGET_B})
        self.assertEqual(self.service.public_run(preview["id"])["targets"], [TARGET_A, TARGET_B])

    async def test_unseen_quota_is_applied_per_recipient_not_per_report(self):
        self.store.save_subscription(
            {"id": self.sub["id"], "targets": [TARGET_A, TARGET_B], "max_items": 1}
        )
        self.store.record_seen(self.sub["id"], TARGET_A, [bv(1)], "history")
        run = await self.finish(await self.service.run_now(self.sub["id"]))
        self.assertEqual(len(self.generations), 2)
        self.assertEqual(self.service.public_run(run)["target_counts"], {TARGET_A: 1, TARGET_B: 1})
        sent = dict(self.deliveries)
        self.assertIn(bv(2), sent[TARGET_A])
        self.assertNotIn(bv(1), sent[TARGET_A])
        self.assertIn(bv(1), sent[TARGET_B])
        self.assertNotIn(bv(2), sent[TARGET_B])
        self.assertEqual(self.store.seen_bvids(self.sub["id"], TARGET_B), {bv(1)})

    async def test_preview_reports_each_target_count_and_rechecks_before_sending(self):
        self.store.save_subscription({"id": self.sub["id"], "targets": [TARGET_A, TARGET_B]})
        self.store.record_seen(self.sub["id"], TARGET_A, [bv(1)], "history")
        run = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        self.assertEqual(self.service.public_run(run)["target_counts"], {TARGET_A: 1, TARGET_B: 2})
        self.assertEqual(self.deliveries, [])
        self.assertEqual(self.store.list_outbox(run["id"]), [])
        self.store.record_seen(self.sub["id"], TARGET_A, [bv(2)], "later")
        await self.reopen()
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(self.deliveries, [])
        sent = await self.finish(await self.service.send_report(run["id"]))
        self.assertEqual(self.service.public_run(sent)["target_counts"], {TARGET_A: 0, TARGET_B: 2})
        self.assertIn("本次推荐 0 条", dict(self.deliveries)[TARGET_A])
        self.assertNotIn(bv(2), dict(self.deliveries)[TARGET_A])
        self.assertEqual(len(self.generations), 2)

    async def test_pause_cancels_active_scheduled_build_and_preserves_manual_preview(self):
        sub = self.scheduled_sub()
        self.read_gate = asyncio.Event()
        await self.service.tick()
        await asyncio.wait_for(self.read_started.wait(), 5)
        self.store.save_subscription({"id": sub["id"], "enabled": False})
        self.assertEqual(self.service.pause_scheduled(sub["id"]), 1)
        self.read_gate.set()
        await self.finish_all()
        self.assertEqual(self.store.list_runs()[0]["status"], "cancelled")
        self.assertEqual(self.deliveries, [])
        manual = await self.service.run_now(sub["id"], preview=True)
        self.assertEqual(self.service.pause_scheduled(sub["id"]), 0)
        self.assertEqual((await self.finish(manual))["status"], "ready")
        self.assertEqual(self.deliveries, [])

    async def test_pause_prevents_retry_even_after_reenable_or_restart(self):
        async def reject(target, text):
            raise ReaderError("delivery_failed", "未送达")

        self.delivery_hook = reject
        sub = self.scheduled_sub()
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.deliveries), 1)
        self.store.save_subscription({"id": sub["id"], "enabled": False})
        self.assertEqual(self.service.pause_scheduled(sub["id"]), 1)
        self.store.save_subscription({"id": sub["id"], "enabled": True})
        self.clock.advance(61)
        await self.reopen()
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.deliveries), 1)
        self.assertEqual(self.store.list_runs()[0]["status"], "cancelled")

    async def test_delete_cancels_queued_retry_of_a_previously_cancelled_report(self):
        run = await self.finish(await self.service.run_now(self.sub["id"], preview=True))
        self.service._prepare_delivery(run["id"])
        self.assertTrue(self.service.cancel(run["id"]))
        await self.service.send_report(run["id"])
        self.assertEqual(self.service.pause_scheduled(self.sub["id"]), 0)
        self.assertEqual(self.service.cancel_subscription(self.sub["id"]), 1)
        await self.finish_all()
        self.assertEqual(self.deliveries, [])
        self.assertEqual(self.store.get_run(run["id"])["status"], "cancelled")

    async def test_pausing_mid_send_preserves_uncertainty_and_never_resends_on_resume(self):
        sub = self.scheduled_sub()
        entered = asyncio.Event()

        async def block(target, text):
            entered.set()
            await asyncio.Event().wait()

        self.delivery_hook = block
        await self.service.tick()
        await asyncio.wait_for(entered.wait(), 5)
        self.store.save_subscription({"id": sub["id"], "enabled": False})
        self.assertEqual(self.service.pause_scheduled(sub["id"]), 1)
        await self.finish_all()
        run = self.store.list_runs()[0]
        self.assertEqual(run["status"], "cancelled")
        self.assertEqual(self.store.list_outbox(run["id"])[0]["status"], "uncertain")
        self.store.save_subscription({"id": sub["id"], "enabled": True})
        self.delivery_hook = None
        await self.reopen()
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.deliveries), 1)
        with self.assertRaises(ReaderError) as problem:
            await self.service.send_report(run["id"])
        self.assertEqual(problem.exception.code, "uncertain_delivery")

    async def test_subscription_is_rechecked_after_build_before_first_send(self):
        sub = self.scheduled_sub()
        self.read_gate = asyncio.Event()
        await self.service.tick()
        await asyncio.wait_for(self.read_started.wait(), 5)
        self.store.save_subscription({"id": sub["id"], "enabled": False})
        self.read_gate.set()
        await self.finish_all()
        self.assertEqual(self.deliveries, [])
        self.assertEqual(self.store.list_runs()[0]["status"], "cancelled")

    async def test_pause_between_parts_preserves_first_receipt_and_stops_the_rest(self):
        sub = self.scheduled_sub()
        self.long_output = True

        async def pause(target, text):
            self.store.save_subscription({"id": sub["id"], "enabled": False})

        self.delivery_hook = pause
        await self.service.tick()
        await self.finish_all()
        run = self.store.list_runs()[0]
        parts = self.store.list_outbox(run["id"])
        self.assertEqual(run["status"], "cancelled")
        self.assertGreaterEqual(len(parts), 2)
        self.assertEqual(parts[0]["status"], "sent")
        self.assertTrue(all(part["status"] == "pending" for part in parts[1:]))
        self.assertEqual(len(self.deliveries), 1)
        self.assertFalse(self.store.seen_bvids(sub["id"], TARGET_A))

    async def test_idle_scheduler_does_not_rewrite_or_fetch_completed_outboxes(self):
        self.scheduled_sub()
        await self.service.tick()
        await self.finish_all()
        completed = self.store.list_runs()[0]
        self.assertEqual(completed["status"], "completed")
        before = self.store.db.total_changes
        queries = []
        self.store.db.set_trace_callback(queries.append)
        try:
            await self.service.tick()
            await self.service.tick()
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual(self.store.db.total_changes, before)
        self.assertFalse(any(completed["id"] in sql for sql in queries))
        self.assertTrue(all(sql.strip().startswith("SELECT") for sql in queries))
        self.assertEqual(len(self.deliveries), 1)

    async def test_weekday_filter_uses_local_day_and_never_blocks_manual_previews(self):
        self.clock.value = datetime(2030, 1, 6, 0, 0, tzinfo=UTC)
        sub = self.scheduled_sub()
        self.clock.value = datetime(2030, 1, 6, 17, 0, tzinfo=UTC)  # Monday 01:00 in Shanghai.
        monday = self.store.save_subscription({"id": sub["id"], "weekdays": [1], "time": "00:30"})
        self.assertEqual(subscription_due(monday, self.clock()), "scheduled:2030-01-07")
        self.assertIsNone(subscription_due({**monday, "weekdays": [7]}, self.clock()))
        await self.service.tick()
        await self.finish_all()
        self.assertIn("2030-01-07", self.deliveries[0][1])
        self.clock.advance(86400)
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.deliveries), 1)
        manual = await self.finish(await self.service.run_now(sub["id"], preview=True))
        self.assertEqual(manual["status"], "ready")
        self.assertEqual(len(self.deliveries), 1)

    async def test_timezone_daily_claim_is_durable_even_when_time_changes(self):
        self.scheduled_sub()
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.store.list_runs()), 1)
        self.clock.advance(3600)
        self.store.save_subscription({"id": self.sub["id"], "time": "10:30"})
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.store.list_runs()), 1)
        await self.reopen()
        await self.service.tick()
        await self.finish_all()
        self.assertEqual(len(self.store.list_runs()), 1)

    async def test_catch_up_never_runs_before_creation_or_after_six_hours(self):
        sub = self.scheduled_sub(created_before=False)
        self.assertIsNone(subscription_due(sub, self.clock()))
        await self.service.tick()
        self.assertEqual(self.store.list_runs(), [])
        sub = self.scheduled_sub(created_before=True)
        self.clock.advance(5 * 3600 + 1)
        self.assertIsNone(subscription_due(sub, self.clock()))
        await self.service.tick()
        self.assertEqual(self.store.list_runs(), [])

    async def test_scheduler_start_is_idempotent_and_disabled_plugin_creates_no_jobs(self):
        self.global_settings["enabled"] = False
        self.scheduled_sub()
        self.service.tick = AsyncMock()
        await self.service.start()
        first = self.service._loop_task
        await self.service.start()
        self.assertIs(first, self.service._loop_task)
        await asyncio.sleep(0)
        self.assertEqual(self.service.tick.await_count, 1)
        await self.service.close()
        self.assertTrue(first.done())
        with self.assertRaises(ReaderError):
            await self.service.run_now(self.sub["id"])


class AssessmentTests(unittest.TestCase):
    def test_strict_json_rejects_extra_keys_nan_boolean_and_duplicate_score(self):
        invalid = [
            '{"score":true,"reason":"r","summary":"s"}',
            '{"score":NaN,"reason":"r","summary":"s"}',
            '{"score":90,"score":100,"reason":"r","summary":"s"}',
            '{"score":90,"reason":"r","summary":"s","send_to":"evil"}',
            '```json\n{"score":90,"reason":"r","summary":"s"}\n```',
        ]
        for output in invalid:
            with self.subTest(output=output), self.assertRaises(ReaderError):
                parse_assessment(output)

    def test_report_chunking_never_exceeds_transport_limit(self):
        report = "标题\n" + ("内容" * 650 + "\n") * 8
        chunks = report_parts(report)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 1500 for chunk in chunks))
        restored = "\n".join(chunk.split("\n", 1)[1] for chunk in chunks)
        self.assertEqual(restored.rstrip(), report.rstrip())


if __name__ == "__main__":
    unittest.main()
