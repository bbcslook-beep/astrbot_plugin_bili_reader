"""Phase-two routes wired to the real durable discovery and delivery service."""

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import test_main_contract as sdk
from astrbot_plugin_bili_reader.models import ReaderError, Segment, Transcript, VideoInfo

BV = "BV1xx411c7mD"
GROUP = "qq:GroupMessage:101"
PRIVATE = "qq:FriendMessage:303"


class PhaseTwoContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        sdk.StarTools.directory = Path(self.temp.name)
        self.context = sdk.Context()
        self.plugin = sdk.MAIN.BiliReader(self.context)
        await self.plugin.initialize()
        self.plugin.store.remember_session(GROUP, "测试群")
        self.plugin.store.remember_session(PRIVATE, "测试私聊")
        self.plugin.client.search_videos = AsyncMock(
            return_value=[
                {
                    "bvid": BV,
                    "title": "具体教程",
                    "author": "作者",
                    "published_at": int(time.time()),
                    "duration": 60,
                    "url": f"https://www.bilibili.com/video/{BV}",
                    "description": "介绍",
                }
            ]
        )
        self.plugin.reader.read_for_digest = AsyncMock(
            return_value=(
                VideoInfo(BV, 1, 2, 1, "具体教程", "作者", 60),
                Transcript("subtitle_manual", "zh", [Segment(0, 60, "具体证据")]),
                "完整内容笔记：具体方法与限制。",
            )
        )
        self.context.llm_generate.return_value.completion_text = json.dumps(
            {
                "score": 90,
                "reason": "方法具体，已阅读文字",
                "summary": "介绍方法及其限制。",
            },
            ensure_ascii=False,
        )
        sdk.REQUEST.value = {}

    async def asyncTearDown(self):
        await self.plugin.terminate()
        self.temp.cleanup()

    def route(self, suffix):
        return next(
            item[1]
            for item in self.context.registered_web_apis
            if item[0] == f"/{sdk.MAIN.PLUGIN}/{suffix}"
        )

    async def call(self, route, body=None):
        sdk.REQUEST.value = body or {}
        return await self.route(route)()

    async def finish(self):
        pending = list(self.plugin.digests.handles.values())
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), 5)
        await asyncio.sleep(0)

    async def subscription(self, targets=None):
        response = await self.call(
            "subscriptions/save",
            {
                "subscription": {
                    "keywords": ["Python"],
                    "targets": targets or [GROUP, PRIVATE],
                }
            },
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["subscription"]

    async def test_search_and_subscription_routes_validate_before_calling_services(self):
        for body in (
            {"keyword": ""},
            {"keyword": "Python", "limit": True},
            {"keyword": "Python", "lookback_days": 0},
        ):
            self.assertEqual((await self.call("search", body)).status_code, 400)
        self.plugin.client.search_videos.assert_not_awaited()
        response = await self.call(
            "search", {"keyword": " Python ", "limit": 8, "lookback_days": 3}
        )
        self.assertEqual(response.data["videos"][0]["bvid"], BV)
        self.plugin.client.search_videos.assert_awaited_once_with("Python", 3, 8, "pubdate")
        response = await self.call(
            "subscriptions/save",
            {
                "subscription": {
                    "keywords": ["Python"],
                    "enabled": True,
                    "targets": ["qq:GroupMessage:unknown"],
                }
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.plugin.digest_store.list_subscriptions(), [])

    async def test_preview_then_send_to_group_and_private_without_rebuilding(self):
        sub = await self.subscription()
        response = await self.call("subscriptions/run", {"id": sub["id"], "preview": True})
        self.assertEqual(response.status_code, 200, response.data)
        identity = response.data["run"]["id"]
        await self.finish()
        self.assertEqual(self.plugin.digest_store.get_run(identity)["status"], "ready")
        self.context.send_message.assert_not_awaited()
        overview = (await self.call("digests")).data
        run = next(item for item in overview["runs"] if item["id"] == identity)
        self.assertEqual(run["targets"], [GROUP, PRIVATE])
        self.assertEqual(run["items"][0]["score"], 90)
        self.assertIn("完整平台字幕", run["report"])
        await self.call("reports/send", {"id": identity})
        await self.finish()
        self.assertEqual(self.plugin.digest_store.get_run(identity)["status"], "completed")
        self.assertEqual(
            {call.args[0] for call in self.context.send_message.await_args_list}, {GROUP, PRIVATE}
        )
        count = self.context.send_message.await_count
        await self.call("reports/send", {"id": identity})
        await self.finish()
        self.assertEqual(self.context.send_message.await_count, count)
        self.assertEqual(self.plugin.reader.read_for_digest.await_count, 1)
        self.assertEqual(self.context.llm_generate.await_count, 1)

    async def test_report_target_snapshot_survives_subscription_edit_and_delete(self):
        sub = await self.subscription([GROUP])
        response = await self.call("subscriptions/run", {"id": sub["id"], "preview": True})
        identity = response.data["run"]["id"]
        await self.finish()
        response = await self.call(
            "subscriptions/save",
            {
                "subscription": {
                    "id": sub["id"],
                    "targets": [PRIVATE],
                }
            },
        )
        self.assertEqual(response.status_code, 200)
        run = self.plugin.digests.public_run(identity)
        self.assertEqual(run["targets"], [GROUP])
        await self.call("reports/send", {"id": identity})
        await self.finish()
        self.context.send_message.assert_awaited_once()
        self.assertEqual(self.context.send_message.await_args.args[0], GROUP)
        response = await self.call("subscriptions/delete", {"id": sub["id"]})
        self.assertTrue(response.data["ok"])
        self.assertIsNotNone(self.plugin.digest_store.get_run(identity))

    async def test_digest_activity_blocks_login_and_logout_cancels_it(self):
        sub = await self.subscription()
        entered, release = asyncio.Event(), asyncio.Event()

        async def reading(*_args, **_kwargs):
            entered.set()
            await release.wait()

        self.plugin.reader.read_for_digest.side_effect = reading
        await self.call("subscriptions/run", {"id": sub["id"], "preview": True})
        await entered.wait()
        response = await self.call("login/start")
        self.assertEqual(response.status_code, 400)
        self.plugin.client.login_start.assert_not_awaited()
        response = await self.call("login/logout")
        self.assertEqual(response.status_code, 200)
        self.plugin.client.logout.assert_awaited_once()
        self.assertFalse(self.plugin.digests.handles)

    async def test_clear_qq_rejection_is_retryable_but_network_loss_is_uncertain(self):
        module = ModuleType("aiocqhttp.exceptions")

        class ActionFailed(Exception):
            pass

        module.ActionFailed = ActionFailed
        self.context.send_message.side_effect = ActionFailed("sensitive upstream body")
        with patch.dict(sys.modules, {"aiocqhttp.exceptions": module}):
            with self.assertRaises(ReaderError) as error:
                await self.plugin._deliver_digest(GROUP, "one part")
        self.assertEqual(error.exception.code, "delivery_failed")
        self.assertNotIn("sensitive", str(error.exception))
        self.context.send_message.side_effect = TimeoutError("unknown receipt")
        with self.assertRaises(TimeoutError):
            await self.plugin._deliver_digest(GROUP, "one part")

    async def test_uncertain_retry_requires_explicit_boolean_confirmation(self):
        sub = await self.subscription([GROUP])
        response = await self.call("subscriptions/run", {"id": sub["id"], "preview": False})
        identity = response.data["run"]["id"]
        self.context.send_message.side_effect = TimeoutError("receipt lost")
        await self.finish()
        self.assertEqual(self.plugin.digest_store.get_run(identity)["status"], "uncertain")
        count = self.context.send_message.await_count
        for body in ({"id": identity}, {"id": identity, "retry_uncertain": "true"}):
            self.assertEqual((await self.call("reports/retry", body)).status_code, 400)
        self.assertEqual(self.context.send_message.await_count, count)
        self.context.send_message.side_effect = None
        response = await self.call("reports/retry", {"id": identity, "retry_uncertain": True})
        self.assertEqual(response.status_code, 200)
        await self.finish()
        self.assertEqual(self.plugin.digest_store.get_run(identity)["status"], "completed")
        self.assertEqual(self.context.send_message.await_count, count + 1)
