"""End-to-end offline checks across admin routes, real jobs, chat hooks and local memory."""

import asyncio
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import test_extension_contract as ext
import test_main_contract as sdk
from astrbot_plugin_bili_reader.models import ReaderError, Segment, Transcript
from astrbot_plugin_bili_reader.recall import LIBRARY, past_video_query


class UpgradeContracts(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = ext.ExtensionContractTests.asyncSetUp
    asyncTearDown = ext.ExtensionContractTests.asyncTearDown
    route = sdk.MainContractTests.route
    message = ext.ExtensionContractTests.message
    post = ext.ExtensionContractTests.post
    context_for = ext.ExtensionContractTests.context_for
    evidence = ext.ExtensionContractTests.evidence

    async def wait_reads(self):
        pending = list(self.plugin.reader.handles.values())
        await asyncio.wait_for(asyncio.gather(*pending), 5)
        for job in self.plugin.store.jobs():
            self.assertEqual(job["status"], "completed", job)
        await self.wait_index()

    async def wait_index(self):
        pending = list(self.plugin.recall.pending.values())
        await asyncio.wait_for(asyncio.gather(*pending), 5)

    async def state(self, scope=sdk.GROUP_A):
        return await self.post("memory", action="state", scope=scope)

    async def test_old_config_and_model_selectors_for_both_host_versions(self):
        settings = self.plugin.store.settings()
        self.assertFalse(settings["memory_enabled"])
        self.assertEqual(settings["memory_days"], 90)
        self.assertEqual(settings["embedding_provider_id"], "")
        self.assertEqual(settings["rerank_provider_id"], "")
        await self.message(ext.FIRST)
        await self.wait_reads()
        self.assertEqual((await self.state())["stats"]["videos"], 0)
        self.assertFalse((await self.message("B站回忆 观测值")).stopped)
        for bad in (
            {"memory_days": True},
            {"memory_days": 366},
            {"memory_days": 6},
            {"memory_enabled": 1},
        ):
            await self.post("settings", status=400, **bad)
        provider = NS(meta=lambda: NS(id="old", model="legacy"))
        self.context.provider_manager.rerank_provider_insts = [provider]
        self.context.get_all_embedding_providers = lambda: [provider]
        result = (await self.route("status")()).data["providers"]
        self.assertEqual(result["embedding"][0]["id"], "old")
        self.assertEqual(result["rerank"][0]["id"], "old")
        self.context.get_all_rerank_providers = lambda: [
            NS(meta=lambda: NS(id="new", model="rank"))
        ]
        self.assertEqual((await self.route("status")()).data["providers"]["rerank"][0]["id"], "new")

    async def test_chat_recalls_old_material_with_source_and_time_beyond_cache(self):
        await self.post("settings", memory_enabled=True)
        await self.message(ext.FIRST + "?p=2")
        await self.wait_reads()
        self.plugin.store.prune(-1)
        self.assertEqual((await self.state())["listing"]["total"], 1)
        command = await self.message("B站回忆 观测值", sender="222")
        self.assertTrue(command.stopped)
        self.assertIn("00:05", command.sent[0])
        self.assertIn(ext.FIRST + "?p=2&t=5", command.sent[0])
        text = await self.evidence("以前看过的视频里提到了什么观测值？")
        self.assertIn("第2段的观测值", text)
        self.assertIn("00:05", text)
        self.assertNotIn(
            ext.FIRST, await self.evidence("以前看过的视频里提到了什么观测值？", group="202")
        )
        self.assertNotIn(ext.FIRST, (await self.message("B站回忆 观测值", group="")).sent[0])
        self.assertEqual(self.client.get_video.await_count, 1)
        self.context.llm_generate.assert_not_awaited()

    async def test_admin_import_does_not_broadcast_or_cross_scope(self):
        await self.message(ext.FIRST)
        await self.wait_reads()
        await self.post("settings", memory_enabled=True)
        await self.post("memory", action="import", scope=sdk.GROUP_A, status=400)
        result = await self.post("memory", action="import", scope=LIBRARY)
        self.assertEqual(result["videos"], 1)
        self.assertEqual((await self.post("memory", action="import", scope=LIBRARY))["videos"], 0)
        self.assertEqual((await self.state())["listing"]["total"], 0)
        self.assertEqual((await self.state(LIBRARY))["listing"]["total"], 1)
        await self.post("analyze", url=ext.SECOND, umo=sdk.GROUP_A)
        await self.wait_reads()
        self.assertEqual((await self.state())["listing"]["total"], 0)
        self.assertEqual((await self.state(LIBRARY))["listing"]["total"], 2)
        self.assertEqual(self.context.send_message.await_count, 1)
        await self.post("memory", action="query", scope="*", query="观测", status=400)
        await self.post("memory", action="forget", status=400)
        await self.post("memory", action="forget", scope=LIBRARY, key="", status=400)
        await self.post("memory", action="query", query="字" * 201, status=400)
        await self.post("memory", action="state", page=False, status=400)

    async def test_deleting_library_stops_import_between_videos(self):
        await self.message(ext.FIRST)
        await self.wait_reads()
        await self.post("settings", memory_enabled=True)
        started = asyncio.Event()

        async def blocked(*_):
            started.set()
            await asyncio.Event().wait()

        self.plugin.memory.contains = blocked
        recall = self.plugin.recall
        task = asyncio.create_task(recall.handle({"action": "import", "scope": LIBRARY}))
        await asyncio.wait_for(started.wait(), 2)
        await recall.handle({"action": "forget", "scope": LIBRARY})
        with self.assertRaises(ReaderError):
            await asyncio.wait_for(task, 2)
        self.assertEqual((await self.state(LIBRARY))["listing"]["total"], 0)

    async def test_explicit_reply_takes_priority_over_historical_recall(self):
        await self.post("settings", memory_enabled=True)
        await self.message(ext.FIRST, message_id="231")
        await self.wait_reads()
        self.plugin.memory.query = AsyncMock(return_value={"items": []})
        reply = [{"type": "reply", "data": {"id": "231"}}]
        text = await self.evidence("之前分享的视频中提到了什么？", components=reply)
        self.assertIn("观测值", text)
        self.plugin.memory.query.assert_not_awaited()

    async def test_revoked_chat_is_not_indexed_and_isolation_is_preserved(self):
        await self.post("settings", memory_enabled=True, chat_search=False)
        self.assertIn("B站回忆", (await self.message("B站帮助")).sent[0])
        await self.post("settings", group_ids=["202"], private_enabled=False)
        observed = []
        self.plugin.recall.enqueue = lambda scope, *_: observed.append(scope)
        for umo in [
            sdk.GROUP_A,
            "qq:FriendMessage:111",
            "qq:GroupMessage:111_101",
            "qq:GroupMessage:222_202",
            "unknown",
            "",
        ]:
            self.plugin._on_read({"sender": "111", "umo": umo}, None, None, "")
        self.assertEqual(observed, [])
        isolated = "qq:GroupMessage:111_202"
        self.plugin._on_read({"sender": "111", "umo": isolated}, None, None, "")
        self.assertEqual(observed, [isolated])

    async def test_disable_keeps_history_and_allows_targeted_removal(self):
        await self.post("settings", memory_enabled=True)
        for group in ("101", "202"):
            await self.message(ext.FIRST, group=group)
            await self.wait_reads()
        await self.post("settings", memory_enabled=False)
        self.assertFalse((await self.message("B站回忆 观测值")).stopped)
        await self.post("memory", action="query", query="观测值", scope=sdk.GROUP_A, status=400)
        key = (await self.state())["listing"]["items"][0]["key"]
        deleted = await self.post("memory", action="forget", scope=sdk.GROUP_A, key=key)
        self.assertEqual(deleted["deleted"], 1)
        self.assertEqual((await self.state(sdk.GROUP_B))["listing"]["total"], 1)
        await self.post("memory", action="forget", scope="*")
        self.assertEqual((await self.state())["stats"]["videos"], 0)

    async def test_index_does_not_block_job_or_outlive_logout(self):
        started = asyncio.Event()

        async def hold(*args):
            started.set()
            await asyncio.Future()

        await self.post("settings", memory_enabled=True)
        self.plugin.memory.remember = AsyncMock(side_effect=hold)
        await self.message(ext.FIRST)
        await asyncio.wait_for(started.wait(), 3)
        self.assertEqual(self.plugin.store.jobs()[0]["status"], "completed")
        self.assertTrue(self.plugin._account_busy())
        await self.post("login/start", status=400)
        await self.post("login/logout")
        self.assertFalse(self.plugin._account_busy())
        self.assertFalse(self.plugin.recall.pending)

    async def test_same_account_renewal_preserves_memory_switch_clears_it(self):
        await self.post("settings", memory_enabled=True)
        await self.message(ext.FIRST)
        await self.wait_reads()
        self.client.account_status.return_value = {"uid": "100"}
        self.client.login_poll.return_value = {"uid": "100", "state": "ok"}
        await self.post("login/poll", key="test")
        self.assertEqual((await self.state())["listing"]["total"], 1)
        self.client.login_poll.return_value = {"uid": "200", "state": "ok"}
        await self.post("login/poll", key="test")
        self.assertEqual((await self.state())["stats"]["videos"], 0)

    async def test_disconnected_login_poll_still_finishes_account_cleanup(self):
        await self.post("settings", memory_enabled=True)
        await self.message(ext.FIRST)
        await self.wait_reads()
        self.client.account_status.return_value = {"uid": "100"}
        entered, release = asyncio.Event(), asyncio.Event()

        async def changed(_):
            entered.set()
            await release.wait()
            return {"uid": "200", "state": "ok"}

        self.client.login_poll.side_effect = changed
        pending = asyncio.create_task(self.post("login/poll", key="test"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            pending.cancel()
            await asyncio.sleep(0)
            self.assertTrue(self.plugin.reader.paused)
        finally:
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(pending, 2)
        self.assertFalse(self.plugin.reader.paused)
        self.assertEqual((await self.state())["stats"]["videos"], 0)

    async def test_feed_preview_then_automatic_scope_and_interest(self):
        await self.post("settings", memory_enabled=True)
        await self.message("测试")
        response = await self.post(
            "feeds",
            action="save",
            plan={
                "name": "自然科学",
                "source": "hot",
                "target": sdk.GROUP_A,
                "learn": True,
                "enabled": True,
            },
        )
        identity = response["plans"][0]["id"]
        await self.message(ext.FIRST)
        await self.wait_reads()
        state = await self.post("feeds", action="state")
        self.assertEqual(state["profiles"][0]["target"], sdk.GROUP_A)
        self.plugin.sources.handle = AsyncMock(
            return_value={
                "items": [
                    {"bvid": ext.THIRD, "title": "不相关"},
                    {"bvid": ext.SECOND, "title": "专题2", "author": "作者"},
                ]
            }
        )
        self.client.get_subtitle = AsyncMock(
            return_value=Transcript("subtitle", "zh", [Segment(8, 15, "潮汐变化有周期")])
        )

        async def settle():
            async with asyncio.timeout(4):
                while self.plugin.feeds.busy:
                    await asyncio.sleep(0.01)
            await self.wait_index()

        await self.post("feeds", action="run", id=identity)
        await settle()
        self.assertEqual((await self.state())["listing"]["total"], 1)
        await self.plugin.feeds.tick()
        await settle()
        report = (await self.post("feeds", action="state"))["runs"][0]
        self.assertEqual(report["status"], "done", report)
        self.assertEqual(report["bvid"], ext.SECOND)
        self.assertFalse(report["sent"])
        self.context.send_message.assert_not_awaited()
        self.assertEqual((await self.state())["listing"]["total"], 2)
        self.assertEqual((await self.state(LIBRARY))["listing"]["total"], 0)
        await self.post("login/logout")
        reset = await self.post("feeds", action="state")
        self.assertFalse(reset["plans"][0]["enabled"])
        self.assertFalse(reset["runs"] or reset["profiles"])
        self.assertEqual((await self.state())["stats"]["videos"], 0)

    async def test_memory_respects_group_private_wakeup_and_current_media(self):
        await self.post(
            "settings", memory_enabled=True, trigger_mode="mention", private_enabled=False
        )
        self.plugin.memory.query = AsyncMock(return_value={"items": []})
        self.assertFalse((await self.message("B站回忆 光刻")).stopped)
        self.assertFalse((await self.message("B站回忆 光刻", group="")).stopped)
        self.assertFalse((await self.message("B站回忆 光刻", group="303", mention=True)).stopped)
        synthetic = sdk.Event("B站回忆 光刻", mention=True)
        synthetic.event_kind = "agent_wakeup"
        await self.plugin.on_message(synthetic)
        await self.evidence(
            "以前看过的光刻视频讲了什么？", mention=True, components=[{"type": "image"}]
        )
        self.plugin.reader.pause_until = time.monotonic() + 30
        await self.message("B站回忆 光刻", mention=True)
        self.plugin.memory.query.assert_not_awaited()

    def test_intents(self):
        for text in [
            "我记得以前看过的视频里提过光刻",
            "上周分享过哪些教程？",
            "查一下之前读过的B站教程",
        ]:
            self.assertEqual(past_video_query(text), text)
        for text in [
            "今天好冷",
            "你记得我吗？",
            "这个视频讲了什么？",
            "不要检索以前的视频",
            "上次的视频读完了吗",
            "昨天的视频读完了吗？",
            "帮我找一下中国历史视频？",
            "刚发的视频讲了什么？",
        ]:
            self.assertFalse(past_video_query(text))
