"""Offline checks for the actual scheduler, durable episode identity and preference ranking."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import test_digest_reading as reading
import test_feeds as fixtures

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.models import ReaderError, VideoRef
from astrbot_plugin_bili_reader.sources import SourceBrowser

BV = fixtures.bv(31)
A, B = fixtures.A, fixtures.B
STEP = 30 * 60


class SeriesTests(unittest.IsolatedAsyncioTestCase):
    new = fixtures.Feeds.new
    save = fixtures.Feeds.save
    preview = fixtures.Feeds.preview
    finished = fixtures.Feeds.finished
    auto = fixtures.Feeds.auto

    async def asyncSetUp(self):
        await fixtures.Feeds.asyncSetUp(self)
        self.cids = [50, 12, 38]
        self.sources.series = AsyncMock(side_effect=lambda _: self.cids.copy())
        self.reader.read_for_digest.side_effect = self.material
        self.interests = self.s.interests = AsyncMock(return_value={"潮汐": 10})

    def material(self, bv, *_args, page=1, **_kwargs):
        entry = fixtures.material(bv)
        video = entry[0]
        video.page = page
        video.pages = len(self.cids)
        video.cid = self.cids[page - 1]
        video.part_title = f"小节 {video.cid}"
        video.title = next((r["title"] for r in self.rows if r["bvid"] == bv), "系列")
        return entry

    async def create(self, **params):
        return await self.save(
            **{
                "source": "parts",
                "value": BV,
                "enabled": True,
                "interval_minutes": 30,
                "daily_limit": 10,
                **params,
            }
        )

    def progress(self):
        plan = self.s.state()["plans"][0]
        return plan["last_page"], plan["next_page"], plan["total_pages"]

    async def test_new_fields_are_validated_and_links_do_not_retain_query_parameters(self):
        for bad in [
            {"value": "https://invalid.example/video/" + BV},
            {"value": f"https://www.bilibili.com@invalid.example/video/{BV}"},
            {"value": BV + "?p=0"},
            {"value": BV + " " + BV},
            {"value": "av158"},
            {"start_page": False},
            {"start_page": 1.5},
            {"start_page": 10000},
            {"start_page": 0},
            {"source": "up", "value": "42", "title_filter": "x" * 81},
            {"source": "up", "value": "42", "title_filter": "a\nb"},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await self.create(**bad)
        plan = await self.create(
            value=f"https://www.bilibili.com/video/{BV}/?p=2&extra=abc",
            learn=True,
            target=A,
            interests=["不使用"],
        )
        self.assertEqual((plan["value"], plan["start_page"]), (BV, 2))
        self.assertFalse(plan["learn"] or plan["interests"])
        self.assertEqual(self.progress(), (0, 2, 0))
        updated = await self.save(id=plan["id"], value=BV + "?p=3", start_page=1)
        self.assertEqual(updated["start_page"], 1)
        self.sources.series.assert_not_awaited()

    async def test_preview_never_advances_then_resume_pause_restart_and_wait_for_updates(self):
        plan = await self.create(start_page=2, target=A, publish=True)
        preview = await self.preview(plan)
        self.assertEqual((preview["page"], preview["status"]), (2, "done"))
        self.assertEqual(self.progress(), (0, 2, 0))
        self.assertEqual(self.s.state()["plans"][0]["today"], 1)
        self.send.assert_not_awaited()
        self.remember.assert_not_awaited()
        run = await self.auto()
        self.assertEqual((run["status"], run["page"]), ("done", 2))
        self.assertEqual(run["url"], f"https://www.bilibili.com/video/{BV}?p=2")
        self.assertIn("P2 小节 12", self.send.await_args.args[1])
        self.assertEqual(self.remember.await_args.args[1].cid, 12)
        self.assertEqual(self.progress(), (2, 3, 3))
        self.interests.assert_not_awaited()
        await self.save(id=plan["id"], enabled=False)
        await self.s.close()
        self.s = self.new()
        await self.s.tick()
        self.assertFalse(self.s.busy)
        updated = await self.save(id=plan["id"], enabled=True, next_page=99)
        self.assertEqual(updated["next_page"], 3)
        self.assertEqual((await self.auto())["page"], 3)
        self.assertEqual(self.progress(), (3, 0, 3))
        self.assertIn("已追平", (await self.auto(STEP))["stage"])
        self.assertEqual(self.s.state()["plans"][0]["today"], 3)
        self.cids.append(8)
        self.assertEqual((await self.auto(STEP))["page"], 4)
        self.assertEqual(self.progress(), (4, 0, 4))
        self.send.assert_awaited_once()

    async def test_cid_tracking_survives_reordering_removal_and_expiry_of_scope_receipts(self):
        await self.create(start_page=2)
        await self.auto()
        self.cids = [12, 38, 50]
        await self.auto(STEP)
        self.cids = [4, 38, 12]
        self.assertEqual((await self.auto(STEP))["page"], 1)
        self.cids = [12, 4, 50, 38]
        self.assertIn("已追平", (await self.auto(91 * 86400))["stage"])
        self.assertEqual([c.args[1].cid for c in self.remember.await_args_list], [12, 38, 4])
        self.assertEqual(self.progress(), (1, 0, 4))

    async def test_future_start_page_waits_without_spending(self):
        await self.create(start_page=4)
        self.assertIn("等待起始", (await self.auto())["stage"])
        self.assertEqual(self.progress(), (0, 4, 3))
        self.assertEqual(self.s.state()["plans"][0]["today"], 0)
        self.cids.extend([18, 44])
        self.assertEqual((await self.auto(STEP))["page"], 4)
        self.assertEqual(self.progress(), (4, 5, 5))

    async def test_wrong_episode_or_failed_read_retries_same_cid(self):
        await self.create(start_page=2, target=A, publish=True)
        wrong = self.material(BV, page=2)
        wrong[0].cid = 51
        self.reader.read_for_digest.side_effect = [wrong, ReaderError("missing", "没有文字")]
        self.assertEqual((await self.auto())["status"], "failed")
        self.assertEqual(self.progress(), (0, 2, 3))
        self.assertIn("暂缓重试", (await self.auto(STEP))["stage"])
        self.assertEqual(self.reader.read_for_digest.await_count, 1)
        self.assertEqual((await self.auto(21600))["status"], "failed")
        self.assertEqual(self.progress(), (0, 2, 3))
        self.remember.assert_not_awaited()
        self.send.assert_not_awaited()
        self.reader.read_for_digest.side_effect = self.material
        self.assertEqual((await self.auto(21600))["page"], 2)
        self.assertEqual(self.progress(), (2, 3, 3))
        self.send.assert_awaited_once()

    async def test_uncertain_send_survives_restart_without_replay(self):
        await self.create(target=A, publish=True)
        self.send.side_effect = TimeoutError()
        self.assertEqual((await self.auto())["status"], "uncertain")
        await self.s.close()
        self.s = self.new()
        self.send.side_effect = None
        self.assertEqual((await self.auto(STEP))["page"], 2)
        self.assertEqual([c.args[1].cid for c in self.remember.await_args_list], [50, 12])

    async def test_cancel_before_read_completes_does_not_consume_episode(self):
        started = asyncio.Event()

        async def delayed(*_, **__):
            started.set()
            await asyncio.Future()

        self.reader.read_for_digest.side_effect = delayed
        plan = await self.create(target=B, publish=True)
        await self.s.tick()
        await asyncio.wait_for(started.wait(), 2)
        await self.s.handle({"action": "cancel", "id": plan["id"]})
        self.assertEqual(self.progress(), (0, 1, 3))
        self.send.assert_not_awaited()
        self.remember.assert_not_awaited()

    async def test_per_scope_dedup_including_regular_reads_and_different_plans(self):
        first = await self.create(target=A)
        await self.auto()
        await self.save(id=first["id"], enabled=False)
        self.rows = [fixtures.row(31)]
        hot = await self.save(target=A, enabled=True)
        self.assertEqual((await self.auto())["status"], "empty")
        await self.save(id=hot["id"], enabled=False)
        second = await self.create(target=A)
        self.assertEqual((await self.auto())["page"], 2)
        await self.save(id=second["id"], enabled=False)
        other = await self.save(target=B, enabled=True)
        self.assertEqual((await self.auto())["page"], 1)
        await self.save(id=other["id"], enabled=False)
        await self.create(target=B)
        self.assertEqual((await self.auto())["page"], 2)
        self.assertEqual([c.args[0] for c in self.remember.await_args_list], [A, A, B, B])

    async def test_reset_boundaries_and_auth_changes(self):
        identity = (await self.create(target=A, publish=True))["id"]
        await self.auto()
        await self.save(id=identity, name="改名称")
        self.assertEqual(self.progress(), (1, 2, 3))
        changed = await self.save(id=identity, target=B)
        self.assertFalse(changed["publish"])
        self.assertEqual(self.progress(), (0, 1, 0))
        self.assertEqual((await self.auto())["page"], 1)
        await self.save(id=identity, start_page=3)
        self.assertEqual(self.progress(), (0, 3, 0))
        self.assertEqual((await self.auto())["page"], 3)
        await self.save(id=identity, value=fixtures.bv(98))
        self.assertEqual(self.progress(), (0, 1, 0))
        self.assertEqual((await self.auto())["page"], 1)
        await self.s.reset()
        self.assertEqual(self.progress(), (0, 1, 0))
        self.assertFalse(self.s.state()["plans"][0]["enabled"])
        await self.save(id=identity, enabled=True)
        self.assertEqual((await self.auto())["page"], 1)
        self.send.assert_awaited_once()
        await self.s.handle({"action": "delete", "id": identity})
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM series_progress").fetchone()[0], 0)

    async def test_up_filter_is_literal_orders_new_episodes_and_preserves_baseline_after_pause(
        self,
    ):
        self.rows = [fixtures.row(1, "AI+ 入门"), fixtures.row(2, "aix 软件")]
        plan = await self.create(source="up", value="123", title_filter=" ai+ ")
        self.assertEqual((await self.preview(plan))["bvid"], fixtures.bv(1))
        self.assertIn("起点", (await self.auto())["stage"])
        self.rows = [
            fixtures.row(3, "无关投稿", self.now + 1),
            fixtures.row(4, "Ai+ 潮汐", self.now + 4),
            fixtures.row(5, "AI+ 系列", self.now + 2),
        ]
        await self.save(id=plan["id"], enabled=False)
        self.now += STEP
        await self.save(id=plan["id"], enabled=True)
        self.assertEqual((await self.auto())["bvid"], fixtures.bv(5))
        self.assertEqual((await self.auto(STEP))["bvid"], fixtures.bv(4))
        self.assertEqual((await self.auto(STEP))["status"], "empty")
        await self.save(id=plan["id"], title_filter="无关")
        self.assertIn("起点", (await self.auto())["stage"])
        self.assertEqual((await self.auto(STEP))["status"], "empty")

    async def test_independent_interests_are_local_weighted_and_scoped(self):
        plan = await self.create(source="search", value="物理", target=B)
        self.rows = [
            fixtures.row(1, "潮汐"),
            {**fixtures.row(2), "author": "MAKER"},
            fixtures.row(3, "地球"),
        ]
        self.interests.return_value = {
            "潮汐": 5.5,
            "maker": 8,
            "地球": float("nan"),
            "讲解": False,
            "秘密偏好": 12,
        }
        hit = await self.auto()
        self.interests.assert_awaited_once_with(B)
        self.client.search_videos.assert_awaited_once_with("物理", 7, 20, "pubdate")
        self.assertEqual(hit["bvid"], fixtures.bv(2))
        self.assertIn("机器人兴趣", hit["reason"])
        self.assertNotIn("秘密偏好", str(self.s.state()))
        await self.save(id=plan["id"], target="", interests=["地球"])
        self.assertEqual((await self.auto())["bvid"], fixtures.bv(3))
        self.interests.assert_awaited_with("@library")
        self.interests.side_effect = RuntimeError("不应外泄")
        self.assertEqual((await self.auto(STEP))["bvid"], fixtures.bv(1))
        self.assertNotIn("不应外泄", str(self.s.state()))

    async def test_legacy_plan_and_history_are_migrated_on_first_open_only(self):
        plan = await self.create(source="up", value="133")
        await self.auto()
        await self.s.close()
        db = sqlite3.connect(self.root / "feeds.sqlite3")
        try:
            with db:
                config = json.loads(db.execute("SELECT config FROM plans").fetchone()[0])
                del config["title_filter"], config["start_page"]
                db.execute("UPDATE plans SET config=?", (json.dumps(config),))
                db.execute("ALTER TABLE runs DROP COLUMN page")
                db.execute("DROP TABLE series_progress")
        finally:
            db.close()
        for _ in range(2):
            self.s = self.new()
            old = self.s.state()
            self.assertEqual(old["runs"][0]["page"], 1)
            self.assertEqual(old["plans"][0]["id"], plan["id"])
            self.assertEqual(old["plans"][0]["title_filter"], "")
            self.assertEqual(old["plans"][0]["start_page"], 1)
            await self.s.close()


class SeriesSourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_ordered_snapshot_is_complete_validated_and_one_request(self):
        info = {"bvid": BV, "pages": [{"cid": str(n)} for n in range(1, 28)]}
        get_info = AsyncMock(return_value=info)

        async def call(task, *_):
            return await task

        client = SimpleNamespace(
            _auth_version=1,
            _call=call,
            start=AsyncMock(),
            _video=lambda _: SimpleNamespace(get_info=get_info),
        )
        sources = SourceBrowser(client)
        self.assertEqual(await sources.series(BV), list(range(1, 28)))
        get_info.assert_awaited_once()
        info.update(pages=[], cid=87)
        self.assertEqual(await sources.series(BV), [87])
        for parts in [[{}], [{"cid": 1}, {"cid": 1}], [{"cid": 3}] * 10000]:
            info.update(pages=parts)
            with self.assertRaises(ReaderError):
                await sources.series(BV)
        info.update(bvid=fixtures.bv(3), pages=[{"cid": 2}])
        with self.assertRaises(ReaderError):
            await sources.series(BV)


class SeriesReaderTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = reading.DigestReadingTests.asyncSetUp
    asyncTearDown = reading.DigestReadingTests.asyncTearDown

    async def test_recheck_cid_before_subtitles_and_cache(self):
        self.info.page, self.info.pages = 3, 4
        with self.assertRaises(ReaderError) as raised:
            await self.reader.read_for_digest(reading.BV, "", page=3, expected_cid=999)
        self.assertEqual(raised.exception.code, "series_changed")
        self.client.get_subtitle.assert_not_awaited()
        self.generate.assert_not_awaited()
        self.assertIsNone(self.store.get_video(self.info.key, 3600))
        result = await self.reader.read_for_digest(
            reading.BV, "", page=3, expected_cid=self.info.cid
        )
        self.assertEqual(result[0].page, 3)
        self.client.get_video.assert_awaited_with(VideoRef(reading.BV, 3))
        self.assertEqual(self.store.get_video(self.info.key, 3600)[0].page, 3)
        self.info.page = 2
        await self.reader.read_for_digest(reading.BV, "", page=2, expected_cid=self.info.cid)
        self.client.get_subtitle.assert_awaited_once()
        cached = self.store.get_video(self.info.key, 3600)
        self.assertEqual(cached[0].url, f"https://www.bilibili.com/video/{reading.BV}?p=2")
        self.deliver.assert_not_awaited()
