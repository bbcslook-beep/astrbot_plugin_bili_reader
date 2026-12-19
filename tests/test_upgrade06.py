"""Exercise sources, per-subscription image opt-in and the two host persona APIs."""

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import test_main_contract as sdk
from astrbot_plugin_bili_reader.host_compat import environment
from astrbot_plugin_bili_reader.models import ReaderError, VideoInfo, VideoRef


class UpgradeContracts(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = sdk.MainContractTests.asyncSetUp
    asyncTearDown = sdk.MainContractTests.asyncTearDown
    route = sdk.MainContractTests.route

    async def test_session_persona_does_not_consult_legacy_conversations(self):
        async def resolve(*, umo, platform_name):
            self.assertEqual((umo, platform_name), (sdk.GROUP_A, "qq"))
            return "test", {"prompt": "会话人格"}, False

        self.context.persona_manager.resolve_selected_persona = resolve
        self.assertEqual(await self.plugin._persona(sdk.GROUP_A), "会话人格")
        self.context.conversation_manager.get_curr_conversation_id.assert_not_awaited()
        self.assertEqual(await self.plugin._persona(""), "默认人格")
        self.assertEqual(environment(self.context)["persona_api"], "session")

    async def test_conversation_persona_keeps_selected_id_and_provider_settings(self):
        async def resolve(*, umo, platform_name, conversation_persona_id, provider_settings=None):
            self.assertEqual((umo, platform_name), (sdk.GROUP_A, "qq"))
            self.assertEqual(conversation_persona_id, "chosen")
            self.assertEqual(provider_settings, {"setting": "test"})
            return "chosen", {"prompt": "旧版群人格"}, None, False

        self.context.persona_manager.resolve_selected_persona = resolve
        self.context.get_config = lambda _: {"provider_settings": {"setting": "test"}}
        conv = self.context.conversation_manager
        conv.get_curr_conversation_id.return_value = "old"
        conv.get_conversation.return_value = SimpleNamespace(persona_id="chosen")
        self.assertEqual(await self.plugin._persona(sdk.GROUP_A), "旧版群人格")
        conv.get_conversation.assert_awaited_once_with(sdk.GROUP_A, "old")
        self.assertEqual(environment(self.context)["persona_api"], "conversation")

    async def test_host_probes_omit_account_settings_and_dont_call_model(self):
        self.context.persona_manager.resolve_selected_persona = None
        self.context.send_message = lambda: None
        self.plugin.store.save_settings({"chat_provider_id": "PRIVATE_PROVIDER"})
        self.plugin.client.account_status.return_value = {"uid": "PRIVATE_ID"}
        data = (await self.route("status")()).data["compatibility"]
        self.assertFalse(data["checks"]["人格选择"])
        self.assertFalse(data["checks"]["消息投递"])
        self.assertTrue(data["checks"]["对话模型"])
        self.assertNotIn("PRIVATE", str(data))
        self.context.llm_generate.assert_not_awaited()

    async def test_sources_read_only_until_submitted(self):
        handler = self.route("sources")
        self.plugin.sources.handle = AsyncMock(return_value={"items": [{"bvid": sdk.BV}]})
        sdk.REQUEST.value = {"action": "hot"}
        response = await handler()
        self.assertEqual(response.data["items"][0]["bvid"], sdk.BV)
        self.plugin.reader.submit.assert_not_called()
        self.plugin.reader.pause_until = time.monotonic() + 20
        self.assertEqual((await handler()).status_code, 400)
        self.plugin.reader.pause_until = 0.0
        sdk.REQUEST.value = {"enabled": False}
        await self.route("settings")()
        sdk.REQUEST.value = {"action": "hot"}
        self.assertEqual((await handler()).status_code, 400)
        self.plugin.sources.handle.assert_awaited_once_with({"action": "hot"})

    async def test_logout_cancels_source_and_prevents_late_account_response(self):
        started = asyncio.Event()

        async def pending(*args):
            started.set()
            await asyncio.Future()

        async def fetch(task, label):
            return await task

        self.plugin.client._auth_version = 0
        self.plugin.client._call = fetch
        self.plugin.sources._fetch = pending
        sdk.REQUEST.value = {"action": "hot"}
        old = asyncio.create_task(self.route("sources")())
        await asyncio.wait_for(started.wait(), timeout=2)
        self.assertTrue(self.plugin._account_busy())
        self.assertEqual((await self.route("login/start")()).status_code, 400)
        self.assertEqual((await self.route("login/logout")()).status_code, 200)
        self.assertEqual((await old).status_code, 400)
        self.assertFalse(self.plugin._account_busy())

    async def test_missing_text_only_uses_real_frame_times_when_enabled(self):
        info = VideoInfo(sdk.BV, 1, 2, 1, "演示", "作者", 100)
        self.plugin.client.get_video = AsyncMock(return_value=info)
        self.plugin.client.get_subtitle = AsyncMock(return_value=None)
        self.plugin.vision.read = AsyncMock(
            return_value=SimpleNamespace(
                description="画面显示了实验仪器。",
                result=SimpleNamespace(
                    frames=[SimpleNamespace(timestamp=x) for x in (5.2, 5.7, 65)]
                ),
            )
        )
        config = {"allow_asr": False, "max_video_minutes": 3}
        read = self.plugin.digests._read_evidence
        with self.assertRaises(ReaderError) as exc:
            await read(sdk.BV, sdk.GROUP_A, config)
        self.assertEqual(exc.exception.code, "no_subtitle")
        self.plugin.vision.read.assert_not_awaited()
        config["allow_visual"] = True
        video, source, evidence, times = await asyncio.wait_for(
            read(sdk.BV, sdk.GROUP_A, config), 3
        )
        self.assertEqual((video, source, times), (info, "visual_sample", ["00:05", "01:05"]))
        self.assertIn("实验仪器", evidence)
        self.assertTrue(self.plugin.vision.read.await_args.kwargs["preview"])
        self.plugin.client.get_video.assert_called_with(VideoRef(sdk.BV, 1))
        self.assertIsNone(self.plugin.store.get_video(info.key, 600))
        self.context.send_message.assert_not_awaited()
        self.assertFalse(self.plugin._account_busy())

    async def test_digest_rechecks_duration_before_spending_on_images(self):
        self.plugin.client.get_video = AsyncMock(
            return_value=VideoInfo(sdk.BV, 1, 2, 1, "演示", "作者", 130)
        )
        self.plugin.vision.read = AsyncMock()
        with self.assertRaises(ReaderError):
            await self.plugin._digest_visual(sdk.BV, sdk.GROUP_A, 2)
        self.plugin.vision.read.assert_not_awaited()
