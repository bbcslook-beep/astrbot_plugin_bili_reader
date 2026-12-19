"""The shared reading path must preserve evidence without posting each candidate."""

import asyncio
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.digest_models import validate_subscription
from astrbot_plugin_bili_reader.models import ReaderError, Segment, Transcript, VideoInfo
from astrbot_plugin_bili_reader.reader_service import ReaderService
from astrbot_plugin_bili_reader.storage import Store

BV = "BV1xx411c7mD"


class DigestReadingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name))
        self.info = VideoInfo(BV, 1, 2, 1, "测试", "作者", 60)
        self.transcript = Transcript("subtitle_manual", "zh", [Segment(0, 60, "全文证据")])
        self.client = type("Client", (), {})()
        self.client.get_video = AsyncMock(return_value=self.info)
        self.client.get_subtitle = AsyncMock(return_value=self.transcript)
        self.audio = type("Audio", (), {})()
        self.audio.transcribe = AsyncMock(return_value=self.transcript)
        self.audio.aclose = AsyncMock()
        self.generate = AsyncMock(return_value="中性完整笔记")
        self.deliver = AsyncMock()
        self.preflight = AsyncMock()
        self.reader = ReaderService(
            self.store,
            self.client,
            self.audio,
            self.generate,
            self.deliver,
            logging.getLogger("digest-reading"),
            self.preflight,
        )

    async def asyncTearDown(self):
        await self.reader.close()
        self.store.close()
        self.temp.cleanup()

    async def test_reading_shares_evidence_without_posting_or_changing_context(self):
        info, text, notes = await self.reader.read_for_digest(BV, "qq:GroupMessage:1")
        self.assertEqual(info.key, self.info.key)
        self.assertEqual(text.text, "全文证据")
        self.assertIn("全文证据", notes)
        self.deliver.assert_not_awaited()
        self.assertIsNone(self.store.get_context("qq:GroupMessage:1", "", 60, shared=True))
        self.assertEqual(self.reader.background_busy, 0)
        self.assertEqual(self.reader.handles, {})
        await self.reader.read_for_digest(BV, "qq:GroupMessage:2")
        self.assertEqual(self.client.get_subtitle.await_count, 1)

    async def test_asr_requires_both_subscription_and_global_switch(self):
        self.client.get_subtitle.return_value = None
        with self.assertRaises(ReaderError) as error:
            await self.reader.read_for_digest(BV, "", allow_asr=False)
        self.assertEqual(error.exception.code, "no_subtitle")
        self.audio.transcribe.assert_not_awaited()
        self.preflight.assert_not_awaited()
        self.store.save_settings({"asr_enabled": False})
        with self.assertRaises(ReaderError):
            await self.reader.read_for_digest(BV, "", allow_asr=True)
        self.audio.transcribe.assert_not_awaited()
        self.store.save_settings({"asr_enabled": True})
        await self.reader.read_for_digest(BV, "", allow_asr=True)
        self.preflight.assert_awaited_once()
        self.audio.transcribe.assert_awaited_once()

    async def test_incomplete_text_or_overlong_video_not_recommended(self):
        self.transcript.complete = False
        with self.assertRaises(ReaderError) as error:
            await self.reader.read_for_digest(BV, "")
        self.assertEqual(error.exception.code, "incomplete_transcript")
        self.info.duration = 31 * 60
        with self.assertRaises(ReaderError) as error:
            await self.reader.read_for_digest(BV, "", max_video_minutes=30)
        self.assertEqual(error.exception.code, "too_long")
        self.deliver.assert_not_awaited()

    async def test_cancel_releases_account_busy_and_semaphore(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def subtitle(_info):
            entered.set()
            await release.wait()
            return self.transcript

        self.client.get_subtitle.side_effect = subtitle
        task = asyncio.create_task(self.reader.read_for_digest(BV, ""))
        await entered.wait()
        self.assertEqual(self.reader.background_busy, 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.reader.background_busy, 0)
        self.assertFalse(self.reader.serial.locked())

    async def test_paused_reader_never_starts_search_candidate_reading(self):
        self.reader.paused = True
        with self.assertRaises(ReaderError) as error:
            await self.reader.read_for_digest(BV, "")
        self.assertEqual(error.exception.code, "account_changing")
        self.client.get_video.assert_not_awaited()


class SubscriptionValidationTests(unittest.TestCase):
    def test_weekdays_are_iso_dates_and_legacy_schedules_run_daily(self):
        base = validate_subscription({"keywords": ["Python"]})
        self.assertEqual(base["weekdays"], list(range(1, 8)))
        custom = validate_subscription({"weekdays": [7, 1, 3]}, base)
        self.assertEqual(custom["weekdays"], [1, 3, 7])
        self.assertEqual(validate_subscription({"time": "17:30"}, custom)["weekdays"], [1, 3, 7])
        for invalid in ([], [0], [8], [True], [2, 2], [1, "2"], [2.0], None, "3,4"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_subscription({"weekdays": invalid}, base)

    def test_defaults_preview_and_valid_enabled_subscription(self):
        value = validate_subscription({"keywords": [" Python ", "Python"]})
        self.assertEqual(value["keywords"], ["Python"])
        self.assertFalse(value["enabled"])
        self.assertFalse(value["allow_asr"])
        self.assertEqual(value["timezone"], "Asia/Shanghai")
        self.assertEqual(value["targets"], [])
        configured = validate_subscription(
            {"enabled": True, "targets": ["qq:GroupMessage:1"]}, value
        )
        self.assertTrue(configured["enabled"])

    def test_limits_and_schedule_cannot_silently_change_semantics(self):
        for patch in (
            {"time": "25:00"},
            {"timezone": "Invalid/Nowhere"},
            {"enabled": True},
            {"max_items": 9},
            {"candidate_limit": True},
            {"lookback_days": 0},
            {"min_score": 101},
            {"keywords": []},
            {"unexpected": "value"},
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                validate_subscription({"keywords": ["Python"], **patch})
