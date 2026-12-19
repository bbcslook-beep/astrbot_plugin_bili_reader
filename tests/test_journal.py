"""Integration of optional viewing opinions with real local memory, chat, and discovery."""

import asyncio
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_extension_contract as ext
import test_main_contract as sdk
import test_upgrade07 as v07
from astrbot_plugin_bili_reader.journal import _parse
from astrbot_plugin_bili_reader.models import Segment, Transcript, VideoRef
from astrbot_plugin_bili_reader.recall import LIBRARY

A, B = sdk.GROUP_A, sdk.GROUP_B
BODY = "我想继续追问，既然潮水与引力有关，海湾的形状又会如何改变潮差？"
TEXT = json.dumps({"impression": BODY, "topics": ["潮汐力", "潮汐力", "www.example.com"]})


class JournalContract(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = ext.ExtensionContractTests.asyncSetUp
    asyncTearDown = ext.ExtensionContractTests.asyncTearDown
    message = ext.ExtensionContractTests.message
    post = ext.ExtensionContractTests.post
    wait_reads = v07.UpgradeContracts.wait_reads
    wait_index = v07.UpgradeContracts.wait_index

    async def enable(self, **changes):
        self.context.llm_generate.return_value = SimpleNamespace(completion_text=TEXT)
        config = dict(memory_enabled=True, interest_enabled=True, impression_enabled=True)
        await self.post("settings", **{**config, **changes})

    async def state(self, scope=A, **kwargs):
        return await self.post("journal", scope=scope, **kwargs)

    async def finish(self):
        await self.wait_reads()
        await asyncio.wait_for(asyncio.gather(*list(self.plugin.journal.pending.values())), 4)
        self.assertFalse(self.plugin.journal.busy)

    async def remember(self, scope=A, bv=ext.FIRST, page=1):
        video = ext.video(VideoRef(bv, page))
        await self.plugin.memory.remember(scope, video, ext.subtitle(video))
        return video

    async def test_settings_and_opt_in(self):
        await self.post("settings", memory_enabled=True)
        settings = self.plugin.store.settings()
        self.assertFalse(settings["impression_enabled"] or settings["interest_enabled"])
        self.assertEqual(settings["impression_daily_limit"], 8)
        for bad in [
            {"impression_enabled": "true"},
            {"interest_enabled": 1},
            {"interest_seeds": 2},
            {"interest_seeds": "https://example.com"},
            {"impression_daily_limit": 0},
            {"impression_daily_limit": 51},
        ]:
            await self.post("settings", status=400, **bad)
        await self.message(ext.FIRST)
        await self.finish()
        data = await self.state()
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["items"][0]["impression"], "")
        self.assertFalse(data["interests"])
        self.assertEqual(data["today"], 0)
        self.context.llm_generate.assert_not_awaited()
        self.context.send_message.assert_not_awaited()

    async def test_opinions_stay_out_of_evidence_and_match_persona(self):
        await self.enable(interest_seeds="海洋，航天、海洋")
        await self.message(ext.FIRST + "?p=2")
        await self.finish()
        data = await self.state()
        row = data["items"][0]
        self.assertEqual(row["impression"], BODY)
        self.assertEqual(row["topics"], ["潮汐力"])
        self.assertEqual(row["page"], 2)
        self.assertEqual(data["today"], 1)
        self.assertTrue(data["can_write"])
        self.assertEqual({t["term"] for t in data["interests"]}, {"海洋", "航天", "潮汐力"})
        request = self.context.llm_generate.await_args.kwargs
        self.assertIn("当前群人格", request["system_prompt"])
        self.assertIn("观测值", request["prompt"])
        self.assertIn("航天", request["prompt"])
        self.assertIsNone(request["tools"])
        self.context.send_message.assert_not_awaited()
        # The model's words belong only to a subjective journal.
        self.assertEqual((await self.plugin.memory.query(A, "海湾"))["items"], [])
        self.assertNotIn(BODY, str(await self.plugin.memory.query(A, "观测值")))
        self.assertNotIn(BODY, str(await self.plugin.memory.list_videos(A)))
        self.assertEqual((await self.state(B))["items"], [])
        self.assertEqual((await self.state(LIBRARY))["items"], [])
        self.assertNotIn("潮汐力", await self.plugin.journal.interests(B))
        reply = await self.message("B站感想 潮汐力", sender="222")
        self.assertTrue(reply.stopped)
        self.assertIn(BODY, reply.sent[0])
        self.assertIn("?p=2", reply.sent[0])
        self.assertNotIn(BODY, (await self.message("B站感想", group="202")).sent[0])
        self.assertNotIn(BODY, (await self.message("B站感想", group="")).sent[0])
        self.assertFalse((await self.message("平常的聊天内容")).stopped)
        self.context.llm_generate.assert_awaited_once()

    async def test_import_does_not_bulk_generate_manual_uses_default_persona(self):
        await self.message(ext.FIRST)
        await self.finish()
        await self.enable(impression_enabled=False)
        await self.post("memory", action="import", scope=LIBRARY)
        data = await self.state(LIBRARY)
        self.assertEqual(data["today"], 0)
        key = data["items"][0]["key"]
        await self.state(LIBRARY, action="write", key=key)
        await self.finish()
        self.assertIn("默认人格", self.context.llm_generate.await_args.kwargs["system_prompt"])
        self.assertEqual((await self.state(LIBRARY))["items"][0]["impression"], BODY)
        self.assertNotIn(BODY, (await self.message("B站感想")).sent[0])
        self.context.send_message.assert_not_awaited()

    async def test_rewrite_failure_retains_previous_and_repeat_read_costs_nothing(self):
        await self.enable()
        await self.message(ext.FIRST)
        await self.finish()
        key = (await self.state())["items"][0]["key"]
        await self.message(ext.FIRST, sender="222")
        await self.finish()
        self.context.llm_generate.assert_awaited_once()
        self.context.llm_generate.return_value = SimpleNamespace(completion_text="not json")
        await self.state(action="write", key=key)
        await self.finish()
        data = await self.state()
        self.assertIn("未生成", data["warning"])
        self.assertEqual(data["items"][0]["impression"], BODY)
        self.assertEqual(data["today"], 2)

    async def test_scoped_deletion_and_no_silent_regeneration(self):
        await self.enable()
        for group in ("101", "202"):
            await self.message(ext.FIRST, group=group)
            await self.finish()
        key = (await self.state())["items"][0]["key"]
        await self.state(action="erase", key=key)
        self.assertFalse(await self.plugin.journal.interests(A))
        self.assertEqual((await self.state(B))["items"][0]["impression"], BODY)
        await self.message(ext.FIRST, sender="222")
        await self.finish()
        self.assertEqual(self.context.llm_generate.await_count, 2)
        self.assertEqual((await self.state())["items"][0]["impression"], "")
        await self.state(action="write", key=key)
        await self.finish()
        self.assertEqual((await self.state())["items"][0]["impression"], BODY)
        await self.post("memory", action="forget", scope=A, key=key)
        self.assertFalse(await self.plugin.journal.interests(A))
        self.assertFalse((await self.state())["items"])
        self.assertEqual((await self.state(B))["total"], 1)

    async def test_profile_is_recomputed_for_current_memory_and_discovery(self):
        await self.enable()
        await self.message(ext.FIRST)
        await self.finish()
        self.assertIn("潮汐力", await self.plugin.journal.interests(A))
        self.assertFalse(await self.plugin.journal.interests(B))
        self.plugin.sources.handle = AsyncMock(
            return_value={
                "items": [
                    {"bvid": ext.SECOND, "title": "其他题材", "duration": 30},
                    {"bvid": ext.THIRD, "title": "潮汐力实验", "duration": 30},
                ]
            }
        )
        # A normal saved preview selects the learned topic even without group learning.
        data = await self.post("feeds", action="save", plan={"source": "hot", "target": A})
        await self.post("feeds", action="run", id=data["plans"][0]["id"])
        async with asyncio.timeout(5):
            while self.plugin.feeds.busy:
                await asyncio.sleep(0.01)
        run = (await self.post("feeds", action="state"))["runs"][0]
        self.assertEqual(run["bvid"], ext.THIRD, run)
        self.assertIn("机器人兴趣", run["reason"])
        self.assertNotIn("潮汐力", run["reason"])
        self.assertEqual((await self.state())["total"], 1)
        self.context.send_message.assert_not_awaited()
        await self.post("settings", interest_enabled=False)
        self.assertFalse(await self.plugin.journal.interests(A))
        self.assertEqual((await self.state())["items"][0]["impression"], BODY)

    async def test_autonomous_series_populates_two_parts_without_pushing(self):
        await self.enable()
        await self.message("登记测试群")
        self.plugin.sources.series = AsyncMock(return_value=[11, 12])
        feeds = self.plugin.feeds
        now = time.time()
        feeds.clock = lambda: now
        await self.post(
            "feeds",
            action="save",
            plan={
                "name": "观测课",
                "source": "parts",
                "target": A,
                "enabled": True,
                "value": ext.FIRST,
                "interval_minutes": 30,
            },
        )
        for part in (1, 2):
            await feeds.tick()
            async with asyncio.timeout(5):
                while feeds.busy:
                    await asyncio.sleep(0.01)
            await self.finish()
            dashboard = await self.post("feeds", action="state")
            self.assertEqual(dashboard["plans"][0]["last_page"], part, dashboard["runs"])
            now += 1801
        saved = await self.state()
        self.assertEqual({v["page"] for v in saved["items"]}, {1, 2})
        self.assertTrue(all(v["impression"] == BODY for v in saved["items"]))
        self.assertEqual(saved["today"], 2)
        topic = next(t for t in saved["interests"] if t["term"] == "潮汐力")
        self.assertEqual(topic["count"], 1)
        self.assertFalse((await self.state(B))["items"])
        self.assertFalse((await self.state(LIBRARY))["items"])
        self.context.send_message.assert_not_awaited()

    async def test_queued_and_running_writes_stop_on_revocation(self):
        await self.enable()
        videos = [await self.remember(bv=bv) for bv in (ext.FIRST, ext.SECOND)]
        started = asyncio.Event()

        async def delayed(**kwargs):
            started.set()
            await asyncio.Event().wait()

        self.context.llm_generate.side_effect = delayed
        for video in videos:
            self.assertTrue(self.plugin.journal.enqueue(A, video.key))
        await asyncio.wait_for(started.wait(), 3)
        await self.post("settings", group_ids=["202"])
        self.assertFalse(self.plugin.journal.busy)
        self.context.llm_generate.assert_awaited_once()
        self.assertTrue(all(not v["impression"] for v in (await self.state())["items"]))

    async def test_daily_attempt_limit_is_global_and_rolls_over(self):
        await self.enable(impression_daily_limit=1)
        with patch.object(self.plugin.memory, "_journal_day", return_value=10):
            await self.message(ext.FIRST)
            await self.finish()
            await self.message(ext.SECOND, group="202")
            await self.finish()
            row = (await self.state(B))["items"][0]
            self.assertFalse(row["impression"])
            self.assertIn("额度", (await self.state(B))["warning"])
            self.context.llm_generate.assert_awaited_once()
        with patch.object(self.plugin.memory, "_journal_day", return_value=11):
            self.assertEqual((await self.state())["today"], 0)
            await self.state(B, action="write", key=row["key"])
            await self.finish()
            self.assertEqual((await self.state(B))["items"][0]["impression"], BODY)
            self.assertEqual(self.context.llm_generate.await_count, 2)

    async def test_disable_access_and_invalid_paths(self):
        await self.enable(trigger_mode="mention")
        info = await self.remember()
        self.assertFalse((await self.message("B站感想")).stopped)
        for param in (
            {"page": True},
            {"page": 0},
            {"action": "delete"},
            {"action": "write", "key": []},
            {"action": "write", "key": "unknown"},
        ):
            await self.state(status=400, **param)
        await self.post("journal", action="write", key=info.key, status=400)
        await self.state("*", status=400)
        await self.state(B, action="write", key=info.key, status=400)
        await self.post("settings", group_ids=["202"])
        self.assertFalse((await self.state())["can_write"])
        await self.state(action="write", key=info.key, status=400)
        await self.post("settings", memory_enabled=False)
        await self.state(action="erase", key=info.key)
        self.assertFalse((await self.message("B站感想", mention=True)).stopped)
        self.context.llm_generate.assert_not_awaited()

    async def test_deleting_during_model_call_blocks_stale_result(self):
        await self.enable()
        started = asyncio.Event()

        async def slow(**kwargs):
            started.set()
            await asyncio.Event().wait()

        self.context.llm_generate.side_effect = slow
        await self.message(ext.FIRST)
        await self.wait_reads()
        await asyncio.wait_for(started.wait(), 3)
        self.assertTrue(self.plugin.journal.busy)
        await self.post("memory", action="forget", scope=A)
        self.assertFalse(self.plugin.journal.busy)
        self.assertFalse((await self.state())["items"])
        self.context.send_message.assert_not_awaited()

    async def test_expiry_and_new_material_invalidate_opinions(self):
        await self.enable()
        info = await self.remember()
        identity, _, _ = await self.plugin.memory.impression_material(A, info.key, True)
        await self.plugin.memory.save_impression(A, info.key, identity, BODY, ["潮汐力"])
        await self.plugin.memory.remember(
            A, info, Transcript("subtitle", "zh", [Segment(2, 4, "不同内容")])
        )
        self.assertFalse(await self.plugin.memory.save_impression(A, info.key, identity, BODY))
        self.assertFalse((await self.state())["items"][0]["impression"])
        await self.state(action="write", key=info.key)
        await self.finish()
        future = time.time() + 100 * 86400
        with patch("astrbot_plugin_bili_reader.memory.time.time", return_value=future):
            self.assertFalse((await self.state())["items"])
            self.assertFalse(await self.plugin.journal.interests(A))

    async def test_login_reset_and_no_proactive_sending(self):
        await self.enable()
        await self.message(ext.FIRST)
        await self.finish()
        await self.post("login/logout")
        self.assertEqual((await self.state())["total"], 0)
        self.assertFalse(await self.plugin.journal.interests(A))
        self.assertEqual((await self.state())["today"], 1)
        self.context.send_message.assert_not_awaited()

    def test_output_contract_avoids_urls_commands_and_non_json(self):
        self.assertEqual(_parse(TEXT), (BODY, ["潮汐力"]))
        self.assertEqual(_parse("\x60\x60\x60json\n" + TEXT + "\n\x60\x60\x60")[0], BODY)
        for raw in (
            "[]",
            "invalid",
            "{}",
            '{"impression":"[CQ:at,qq=123]"}',
            '{"impression":"https://host.example"}',
        ):
            with self.assertRaises(ValueError):
                _parse(raw)
