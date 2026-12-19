"""Run the real scheduler and SQLite store with a fake clock and offline I/O."""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.feeds import FeedService
from astrbot_plugin_bili_reader.models import ReaderError, Segment, Transcript, VideoInfo
from astrbot_plugin_bili_reader.storage import Store

A, B = "qq:GroupMessage:101", "qq-prod:GroupMessage:202"
PRIVATE = "qq:FriendMessage:101"
RAW = "实验室提供了一份不同条件的测试数据。"
TOPIC = "潮汐"


def bv(number):
    return "BV" + f"{number:010d}"


def row(number, title="讲解", ts=1, duration=80):
    return dict(bvid=bv(number), title=title, author="制作组", published_at=ts, duration=duration)


def info(bvid, title="实验"):
    return VideoInfo(bvid, 88, 22, 1, title, "实验室", 80)


def material(bvid):
    return (
        info(bvid),
        Transcript("subtitle.zh", "zh", [Segment(0, 80, RAW)]),
        RAW + "\n[BILI_VISUAL_EVIDENCE]视觉附注",
    )


class Feeds(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        self.store.save_settings({"group_ids": ["101", "202"], "max_video_minutes": 40})
        for umo in (A, B, PRIVATE):
            self.store.remember_session(umo, "示例")
        self.now = 86400 * 20000
        self.rows = [row(1, "机器人"), row(2, "潮汐实验")]
        self.reader = SimpleNamespace(
            read_for_digest=AsyncMock(side_effect=lambda bvid, *a, **kw: material(bvid)),
            closed=False,
            paused=False,
            pause_until=0,
        )
        self.sources = SimpleNamespace(handle=AsyncMock(side_effect=lambda d: {"items": self.rows}))
        self.client = SimpleNamespace(search_videos=AsyncMock(side_effect=lambda *a: self.rows))
        self.send = AsyncMock()
        self.generate = AsyncMock(return_value="实验室对比了各类环境，适合关心实验方法的读者。")
        self.remember = AsyncMock()
        self.s = self.new()

    def new(self):
        service = FeedService(
            self.root,
            self.store,
            self.reader,
            self.sources,
            self.client,
            self.send,
            self.remember,
            logging.getLogger("feeds"),
            generate=self.generate,
            clock=lambda: self.now,
        )
        self.addAsyncCleanup(service.close)
        return service

    async def save(self, **kwargs):
        data = await self.s.handle({"action": "save", "plan": kwargs})
        return next(p for p in data["plans"] if not kwargs.get("id") or p["id"] == kwargs["id"])

    async def preview(self, plan):
        result = await self.s.handle({"action": "run", "id": plan["id"]})
        self.assertTrue(result["busy"])
        self.assertTrue(result["runs"][0]["preview"])
        return await self.finished()

    async def finished(self):
        await asyncio.wait_for(self.s._worker, 2)
        state = await self.s.handle({})
        self.assertFalse(state["busy"])
        return state["runs"][0]

    async def auto(self, advance=0):
        self.now += advance
        await self.s.tick()
        self.assertTrue(self.s.busy)
        return await self.finished()

    async def test_default_off_and_manual_preview_of_publishing_plan(self):
        plan = await self.save()
        self.assertFalse(any(plan[k] for k in ("enabled", "learn", "publish")))
        await self.s.tick()
        self.assertFalse(self.s.busy)
        plan = await self.save(id=plan["id"], target=A, enabled=True, publish=True)
        preview = await self.preview(plan)
        self.assertEqual(preview["status"], "done")
        self.assertEqual(preview["bvid"], bv(1))
        self.assertFalse(preview["sent"])
        self.assertNotIn(RAW, str(preview))
        self.assertNotIn("视觉附注", self.generate.await_args.args[0])
        self.assertEqual(self.generate.await_args.args[1:], (A, "feed_summary"))
        self.send.assert_not_awaited()
        self.remember.assert_not_awaited()
        updated = self.s.state()["plans"][0]
        self.assertEqual((updated["next_at"], updated["today"]), (plan["next_at"], 1))
        result = await self.auto()
        self.assertEqual(result["bvid"], bv(1))
        self.assertTrue(result["sent"])
        self.assertEqual(self.send.await_args.args[0], A)
        message = self.send.await_args.args[1]
        self.assertIn(info(bv(1)).url, message)
        self.assertIn(self.generate.return_value, message)
        self.assertNotIn(RAW, message)
        self.assertEqual(self.remember.await_args.args[0], A)
        self.assertEqual(self.remember.await_args.args[-1], RAW)
        self.reader.read_for_digest.assert_awaited_with(
            bv(1), A, allow_asr=False, max_video_minutes=30
        )

    async def test_fail_closed_validation_and_known_whitelisted_group(self):
        self.store.remember_session("qq:GroupMessage:303", "已知但未启用")
        for data in [
            {"name": " "},
            {"name": "x" * 51},
            {"source": "folders"},
            {"source": "search", "value": ""},
            {"source": "search", "value": "x" * 81},
            {"source": "up", "value": "https://example.org/123"},
            {"source": "up", "value": "9999999999999999999"},
            {"interests": "词"},
            {"interests": ["abc"] * 11},
            {"interests": ["x" * 25]},
            {"interests": ["x\ny"]},
            {"enabled": 1},
            {"learn": True},
            {"publish": True},
            {"target": "qq:GroupMessage:303"},
            {"target": "other:GroupMessage:101"},
            {"target": PRIVATE},
            {"target": "qq:GroupMessage:101:123"},
            {"id": None},
            {"id": "not-an-id"},
            {"source": []},
            {"unknown": 1},
            {"daily_limit": True},
            {"daily_limit": 11},
            {"interval_minutes": 29},
            {"interval_minutes": 1441},
            {"max_video_minutes": 121},
        ]:
            with self.subTest(data=data), self.assertRaises(ValueError):
                await self.save(**data)
        self.assertFalse(self.s.state()["plans"])
        with self.assertRaises(ReaderError):
            await self.save(id="0" * 32)
        with self.assertRaises(ValueError):
            await self.s.handle({"action": "send"})

    async def test_limits_and_server_owned_fields(self):
        one = await self.save(name="一")
        for index in range(19):
            await self.save(name=str(index))
        with self.assertRaises(ValueError):
            await self.save(name="过多")
        plan = await self.save(
            **{**one, "today": 99, "running": True, "next_at": -1, "interests": [" AI ", "AI", ""]}
        )
        self.assertEqual(plan["interests"], ["AI"])
        self.assertEqual((plan["today"], plan["running"], plan["next_at"]), (0, False, 0))
        await self.s.handle({"action": "delete", "id": one["id"]})
        self.assertEqual(len(self.s.state()["plans"]), 19)
        with self.assertRaises(ReaderError):
            await self.preview(one)

    async def test_up_initial_baseline_only_new_posts_and_survives_restart(self):
        plan = await self.save(
            source="up",
            value="https://space.bilibili.com/133/video?kw=test",
            target=A,
            enabled=True,
            publish=True,
            interval_minutes=30,
        )
        self.assertEqual(plan["value"], "133")
        started = self.now
        self.assertEqual((await self.auto())["status"], "empty")
        self.sources.handle.assert_awaited_once_with({"action": "up", "page": 1, "value": "133"})
        self.reader.read_for_digest.assert_not_awaited()
        self.assertEqual(self.s.state()["plans"][0]["today"], 0)
        await self.s.close()
        self.s = self.new()
        self.rows += [row(3, ts=started - 1), row(4, ts=started + 60), row(5, ts=started + 180)]
        self.now += 1799
        await self.s.tick()
        self.assertFalse(self.s.busy)
        self.assertEqual((await self.auto(1))["bvid"], bv(4))
        self.assertEqual((await self.auto(1800))["bvid"], bv(5))
        self.assertEqual((await self.auto(1800))["status"], "empty")
        self.assertEqual(self.send.await_count, 2)
        await self.save(id=plan["id"], value="900")
        self.assertIn("起点", (await self.auto())["stage"])

    async def test_search_ranking_scope_and_limit(self):
        await self.save(
            source="search", value="科学", enabled=True, interests=[TOPIC], max_video_minutes=120
        )
        run = await self.auto()
        self.client.search_videos.assert_awaited_once_with("科学", 7, 20, "pubdate")
        self.reader.read_for_digest.assert_awaited_once_with(
            bv(2), "", allow_asr=False, max_video_minutes=40
        )
        self.assertEqual(run["bvid"], bv(2))
        self.assertIn(TOPIC, run["reason"])
        self.assertEqual(self.remember.await_args.args[0], "@library")
        self.send.assert_not_awaited()

    async def test_learning_requires_explicit_enabled_plan_and_share_scope(self):
        a = await self.save(target=A, learn=True)
        shared = info(bv(91), "月球引力与潮汐变化")
        self.s.observe(A, shared)
        self.assertFalse(self.s.state()["profiles"])
        await self.save(id=a["id"], enabled=True)
        for who in (PRIVATE, B, A, A):
            self.s.observe(who, shared)
        self.s.observe(A, info(bv(92), "潮汐的物理原理"))
        profile = self.s.state()["profiles"]
        self.assertEqual([p["target"] for p in profile], [A])
        self.assertIn({"word": TOPIC, "count": 2}, profile[0]["terms"])
        self.assertNotIn("月球引力与潮汐变化", str(profile))
        self.assertNotIn(RAW, str(profile))
        selected = await self.auto()
        self.assertEqual(selected["bvid"], bv(2))
        self.assertIn(TOPIC, selected["reason"])
        await self.save(target=B, learn=True, enabled=True)
        self.assertEqual((await self.auto())["bvid"], bv(1))
        self.s.observe(B, shared)
        self.assertEqual(len(self.s.state()["profiles"]), 2)
        result = await self.s.handle({"action": "clear_profile", "target": A})
        self.assertEqual([p["target"] for p in result["profiles"]], [B])
        self.now += 30 * 86400
        self.assertFalse(self.s.state()["profiles"])

    async def test_profile_history_bounded_and_manual_terms_take_priority(self):
        plan = await self.save(target=A, enabled=True, learn=True, interests=["机器人"])
        for n in range(200):
            self.s.observe(A, info(bv(n + 100), TOPIC))
        profile = self.s.state()["profiles"][0]
        self.assertIn({"word": TOPIC, "count": 100}, profile["terms"])
        self.assertEqual((await self.preview(plan))["bvid"], bv(1))
        await self.save(id=plan["id"], learn=False, interests=[])
        self.assertEqual((await self.preview(plan))["bvid"], bv(1))
        self.s.observe(A, info(bv(333), "天文学"))
        self.assertNotIn("天文", str(self.s.state()["profiles"]))

    async def test_shared_target_dedup_across_different_sources_and_reload(self):
        await self.save(target=A, enabled=True, publish=True, source="weekly")
        await self.save(target=A, enabled=True, publish=True, source="hot")
        self.assertEqual((await self.auto())["bvid"], bv(1))
        await self.s.close()
        self.s = self.new()
        self.assertEqual((await self.auto())["bvid"], bv(2))
        self.assertEqual(
            {call.args[0]["action"] for call in self.sources.handle.await_args_list},
            {"hot", "weekly"},
        )
        self.assertEqual((await self.auto(21600))["status"], "empty")
        self.assertEqual((await self.auto())["status"], "empty")
        self.assertEqual(self.send.await_count, 2)
        self.assertEqual((await self.auto(90 * 86400))["bvid"], bv(1))

    async def test_learned_share_is_not_sent_back_to_originating_group(self):
        await self.save(target=A, enabled=True, learn=True, publish=True)
        self.s.observe(A, info(bv(2), TOPIC))
        self.assertEqual((await self.auto())["bvid"], bv(1))
        await self.save(target=B, enabled=True, learn=True, interests=[TOPIC])
        self.assertEqual((await self.auto())["bvid"], bv(2))

    async def test_idle_scheduler_expires_profiles_even_after_disabling_learning(self):
        plan = await self.save(target=A, enabled=True, learn=True)
        self.s.observe(A, info(bv(8)))
        await self.save(id=plan["id"], enabled=False)
        self.now += 31 * 86400
        await self.s.tick()
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 0)

    async def test_budget_charges_failed_read_and_resets_at_beijing_midnight(self):
        self.now += 16 * 3600 - 1
        plan = await self.save(daily_limit=1, target=A, publish=True, enabled=True)
        self.reader.read_for_digest.side_effect = ReaderError("no_subtitle", "缺少字幕")
        self.assertEqual((await self.preview(plan))["status"], "failed")
        await self.save(**{**plan, "today": 0})
        with self.assertRaises(ReaderError):
            await self.preview(plan)
        await self.s.tick()
        self.assertFalse(self.s.busy)
        await self.s.close()
        self.s = self.new()
        self.assertEqual(self.s.state()["plans"][0]["today"], 1)
        self.assertEqual(self.s.state()["plans"][0]["next_at"], self.now + 1)
        self.now += 1
        self.assertEqual(self.s.state()["plans"][0]["today"], 0)
        self.reader.read_for_digest.side_effect = None
        self.reader.read_for_digest.return_value = material(bv(1))
        self.assertTrue((await self.auto())["sent"])

    async def test_failed_auto_candidate_cools_down_and_does_not_starve_others(self):
        await self.save(enabled=True, interval_minutes=30)
        self.reader.read_for_digest.side_effect = ReaderError("no_subtitle", "字幕不可用")
        self.assertEqual((await self.auto())["bvid"], bv(1))
        self.assertEqual((await self.auto(1800))["bvid"], bv(2))
        self.assertEqual((await self.auto(1800))["status"], "empty")
        self.assertEqual((await self.auto(21600))["bvid"], bv(1))
        self.generate.assert_not_awaited()
        self.remember.assert_not_awaited()

    async def test_filters_oversized_invalid_and_truncated_candidates(self):
        await self.save(enabled=True, max_video_minutes=1)
        self.rows = (
            [None, {"bvid": "fake"}, row(1, duration=float("nan")), row(2, duration=-1)]
            + [row(3)] * 16
            + [row(4, duration=40)]
        )
        self.assertEqual((await self.auto())["status"], "empty")
        self.reader.read_for_digest.assert_not_awaited()
        self.rows = [row(5, duration=0)]
        self.assertEqual((await self.auto(21600))["status"], "failed")
        self.generate.assert_not_awaited()
        self.assertEqual(self.s.state()["plans"][0]["today"], 1)

    async def test_incomplete_wrong_video_and_wrong_part_never_publish(self):
        plan = await self.save(target=A, enabled=True, publish=True)
        self.reader.read_for_digest.side_effect = None
        for case in ("partial", "bvid", "page"):
            self.rows = [row(self.reader.read_for_digest.await_count + 1)]
            entry = material(self.rows[0]["bvid"])
            if case == "partial":
                entry[1].complete = False
            elif case == "bvid":
                entry[0].bvid = bv(9)
            else:
                entry[0].page = 2
            self.reader.read_for_digest.return_value = entry
            self.assertEqual((await self.auto(plan["interval_minutes"] * 60))["status"], "failed")
        self.send.assert_not_awaited()
        self.generate.assert_not_awaited()
        self.remember.assert_not_awaited()

    async def test_concurrent_previews_and_prestart_cancel(self):
        plan = await self.save()
        body = {"action": "run", "id": plan["id"]}
        await self.s.handle(body)
        with self.assertRaises(ReaderError):
            await self.s.handle(body)
        state = await self.s.handle({"action": "cancel", "id": plan["id"]})
        self.assertFalse(state["busy"])
        self.assertEqual(state["runs"][0]["status"], "cancelled")
        self.sources.handle.assert_not_awaited()

    async def test_save_pause_cancels_read_and_deletion_keeps_history(self):
        started = asyncio.Event()

        async def wait(*a, **kw):
            started.set()
            await asyncio.Future()

        self.reader.read_for_digest.side_effect = wait
        plan = await self.save(target=A, enabled=True, publish=True)
        await self.s.tick()
        await asyncio.wait_for(started.wait(), 1)
        await self.s.tick()
        self.assertEqual(len(self.s.state()["runs"]), 1)
        await self.save(id=plan["id"], enabled=False)
        self.assertFalse(self.s.busy)
        state = await self.s.handle({"action": "delete", "id": plan["id"]})
        self.assertEqual(state["runs"][0]["status"], "cancelled")
        self.assertFalse(state["plans"])
        self.send.assert_not_awaited()
        self.remember.assert_not_awaited()

    async def test_disabled_plugin_login_pause_and_invalidated_target(self):
        plan = await self.save(target=B, enabled=True, publish=True)
        for disabled, paused, until in [
            (True, False, 0),
            (False, True, 0),
            (False, False, float("inf")),
        ]:
            self.store.save_settings({"enabled": not disabled})
            self.reader.paused, self.reader.pause_until = paused, until
            await self.s.tick()
            self.assertFalse(self.s.busy)
            with self.assertRaises(ReaderError):
                await self.preview(plan)
        self.reader.pause_until = 0
        self.store.save_settings({"group_ids": ["101"]})
        await self.s.tick()
        self.assertFalse(self.s.busy)
        with self.assertRaises(ReaderError):
            await self.preview(plan)
        self.sources.handle.assert_not_awaited()
        await self.save(id=plan["id"], enabled=False)

    async def test_recheck_target_between_generate_and_publish(self):
        async def revoke(*args):
            self.store.save_settings({"group_ids": []})
            return "概述"

        self.generate.side_effect = revoke
        await self.save(target=A, enabled=True, publish=True)
        self.assertEqual((await self.auto())["status"], "failed")
        self.send.assert_not_awaited()
        self.remember.assert_not_awaited()

    async def test_target_change_requires_fresh_opt_in(self):
        plan = await self.save(target=A, enabled=True, publish=True, learn=True)
        changed = await self.save(id=plan["id"], target=B)
        self.assertFalse(changed["learn"])
        self.assertFalse(changed["publish"])
        await self.auto()
        self.send.assert_not_awaited()

    async def test_save_reset_discards_activity_without_reenabling_on_restart(self):
        await self.save(target=A, enabled=True, learn=True, publish=True)
        self.s.observe(A, info(bv(9)))
        await self.auto()
        await self.s.reset()
        await self.s.close()
        self.s = self.new()
        state = self.s.state()
        self.assertFalse(state["profiles"] or state["runs"])
        self.assertFalse(any(state["plans"][0][k] for k in ("enabled", "publish", "learn")))
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM seen").fetchone()[0], 0)
        await self.s.tick()
        self.assertFalse(self.s.busy)

    async def test_send_interrupted_never_replays_and_marks_uncertain(self):
        sending = asyncio.Event()

        async def wait(*args):
            sending.set()
            await asyncio.Future()

        self.send.side_effect = wait
        self.rows = [row(1)]
        await self.save(target=A, enabled=True, publish=True)
        await self.s.tick()
        await asyncio.wait_for(sending.wait(), 2)
        self.assertEqual(self.s.db.execute("SELECT status FROM runs").fetchone()[0], "sending")
        await self.s.cancel_all()
        await self.s.close()
        self.s = self.new()
        self.assertEqual(self.s.state()["runs"][0]["status"], "uncertain")
        self.assertEqual((await self.auto(21600))["status"], "empty")
        self.send.assert_awaited_once()

    async def test_sender_rejection_and_timeout_are_distinct(self):
        await self.save(target=A, enabled=True, publish=True)
        self.send.side_effect = [ReaderError("delivery_failed", "明确失败"), TimeoutError()]
        first = await self.auto()
        self.assertEqual((first["status"], first["error"]), ("failed", "明确失败"))
        second = await self.auto(21600)
        self.assertEqual(second["status"], "uncertain")
        self.assertFalse(second["sent"])

    async def test_recovery_of_interrupted_work(self):
        with self.s.db:
            for key in ("running", "sending"):
                self.s.db.execute("INSERT INTO runs(id,status) VALUES(?,?)", (key, key))
        await self.s.close()
        self.s = self.new()
        self.assertEqual(
            {r["id"]: r["status"] for r in self.s.state()["runs"]},
            {"running": "cancelled", "sending": "uncertain"},
        )

    async def test_no_raw_transcripts_cq_codes_or_external_links_in_sends(self):
        self.generate.side_effect = [RuntimeError("COOKIE"), RAW, "[CQ:at,qq=all]"]

        def spoofed(bvid, *a, **kw):
            entry = material(bvid)
            entry[0].title = "[CQ:at,qq=all]@all https://unsafe.example"
            return entry

        self.reader.read_for_digest.side_effect = spoofed
        self.rows.append(row(3))
        await self.save(target=A, enabled=True, publish=True)
        for _ in range(3):
            run = await self.auto(21600)
            msg = self.send.await_args.args[-1]
            self.assertIn("暂无可用概述", msg)
            for bad in (RAW, "COOKIE", "[CQ:", "@all", "unsafe.example"):
                self.assertNotIn(bad, str(run) + msg)

    async def test_scheduler_start_idempotent_and_closed_service_refuses_commands(self):
        await self.s.start()
        active = self.s._loop_task
        await self.s.start()
        self.assertIs(self.s._loop_task, active)
        await asyncio.sleep(0)
        await self.s.close()
        self.assertTrue(active.done())
        with self.assertRaises(ReaderError):
            await self.s.handle({})
        await self.s.close()

    async def test_reloading_a_running_reader_prevents_late_delivery_from_old_worker(self):
        entered, released = asyncio.Event(), asyncio.Event()

        async def delayed(bvid, *args, **kwargs):
            entered.set()
            await released.wait()
            return material(bvid)

        self.reader.read_for_digest.side_effect = delayed
        await self.save(target=A, enabled=True, publish=True)
        await self.s.tick()
        await asyncio.wait_for(entered.wait(), 1)
        replacement = self.new()
        released.set()
        await asyncio.gather(self.s._worker, return_exceptions=True)
        self.assertEqual(replacement.state()["runs"][0]["status"], "cancelled")
        await replacement.tick()
        self.assertFalse(replacement.busy)
        self.send.assert_not_awaited()
        self.remember.assert_not_awaited()
