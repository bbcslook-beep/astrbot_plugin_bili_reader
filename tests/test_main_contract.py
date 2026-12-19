"""Main integration with strict SDK-shaped stubs, without full AstrBot imports.

Signatures mirror api/web.py, core/star/context.py and core/star/base.py from
the inspected AstrBot SDK. error_response's status_code is keyword-only.
Routes and message handlers below are the real plugin entry point.
"""

import asyncio
import importlib.util
import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, create_autospec, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.models import ReaderError, Segment, Transcript, VideoInfo

BV = "BV1xx411c7mD"
GROUP_A = "qq:GroupMessage:101"
GROUP_B = "qq:GroupMessage:202"


class Response:
    def __init__(self, data, status_code):
        self.data = data
        self.status_code = status_code
        self.body = json.dumps(data, ensure_ascii=False).encode()


def json_response(data=None, *, status_code=200, headers=None):
    return Response({} if data is None else data, status_code)


def error_response(message, *, status_code=400, data=None, headers=None):
    return json_response(
        {"status": "error", "message": message, "data": data}, status_code=status_code
    )


class Request:
    value = {}

    async def json(self, default=None):
        return self.value


REQUEST = Request()


class Star:
    def __init__(self, context, config=None):
        self.context = context
        self.logger = logging.getLogger("main-contract")


class StarTools:
    directory = None

    @classmethod
    def get_data_dir(cls, plugin_name=None):
        return cls.directory


class MessageChain:
    def __init__(self):
        self.chain = []

    def message(self, text):
        self.chain.append(SimpleNamespace(text=text))
        return self


class TextPart:
    def __init__(self, text):
        self.text = text
        self.temp = False

    def mark_as_temp(self):
        self.temp = True
        return self


class ImageURLPart:
    class ImageURL:
        def __init__(self, *, url, id=None):
            self.url, self.id = url, id

    def __init__(self, *, image_url):
        self.image_url = image_url
        self.temp = False

    def mark_as_temp(self):
        self.temp = True
        return self


class Client:
    def __init__(self, directory):
        self.start = AsyncMock()
        self.close = AsyncMock()
        self.logout = AsyncMock()
        self.account_status = AsyncMock(return_value={"logged_in": False})
        self.login_start = AsyncMock(return_value={"key": "offline-key", "qr": "offline-png"})
        self.login_poll = AsyncMock(return_value={"state": "waiting"})


def decorator(*args, **kwargs):
    return lambda handler: handler


def load_main():
    modules = {
        name: ModuleType(name)
        for name in (
            "astrbot",
            "astrbot.api",
            "astrbot.api.event",
            "astrbot.api.provider",
            "astrbot.api.star",
            "astrbot.api.web",
            "astrbot.core",
            "astrbot.core.agent",
            "astrbot.core.agent.message",
            "astrbot_plugin_bili_reader.bilibili_client",
        )
    }
    modules["astrbot.api"].AstrBotConfig = dict
    modules["astrbot.api.event"].AstrMessageEvent = object
    modules["astrbot.api.event"].MessageChain = MessageChain
    modules["astrbot.api.event"].filter = SimpleNamespace(
        event_message_type=decorator,
        on_llm_request=decorator,
        EventMessageType=SimpleNamespace(ALL="all"),
    )
    modules["astrbot.api.provider"].ProviderRequest = SimpleNamespace
    modules["astrbot.api.star"].Context = object
    modules["astrbot.api.star"].Star = Star
    modules["astrbot.api.star"].StarTools = StarTools
    modules["astrbot.api.web"].error_response = error_response
    modules["astrbot.api.web"].json_response = json_response
    modules["astrbot.api.web"].request = REQUEST
    modules["astrbot.core.agent.message"].TextPart = TextPart
    modules["astrbot.core.agent.message"].ImageURLPart = ImageURLPart
    modules["astrbot_plugin_bili_reader.bilibili_client"].BilibiliClient = Client
    path = Path(__file__).resolve().parents[1] / "main.py"
    spec = importlib.util.spec_from_file_location("astrbot_plugin_bili_reader._contract_main", path)
    main = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(main)
    return main


# Load Pillow's decoder registry outside the SDK's temporary sys.modules map.
# The integration tests create real images in a different module after loading main.
Image.init()
MAIN = load_main()


async def sdk_llm_generate(
    *,
    chat_provider_id,
    prompt=None,
    image_urls=None,
    audio_urls=None,
    tools=None,
    system_prompt=None,
    contexts=None,
    **kwargs,
):
    """Keyword-only generation contract from AstrBot Context."""


async def sdk_get_current_chat_provider_id(umo):
    """Required umo parameter, as in AstrBot Context."""


async def sdk_get_using_stt_provider_async(umo=None):
    """Optional session-specific STT selection."""


async def sdk_get_provider_by_id(provider_id):
    """Asynchronous provider-manager lookup."""


class Context:
    def __init__(self):
        self.registered_web_apis = []
        self.stt = SimpleNamespace(get_text=AsyncMock(return_value="云端识别文字"))
        self.provider_manager = SimpleNamespace(
            get_provider_by_id=create_autospec(sdk_get_provider_by_id, return_value=self.stt)
        )
        self.get_using_stt_provider_async = create_autospec(
            sdk_get_using_stt_provider_async, return_value=self.stt
        )
        self.get_current_chat_provider_id = create_autospec(
            sdk_get_current_chat_provider_id, return_value="chat-default"
        )
        self.llm_generate = create_autospec(
            sdk_llm_generate, return_value=SimpleNamespace(completion_text="当前人格回答")
        )
        self.send_message = AsyncMock(return_value=True)
        self.persona_manager = SimpleNamespace(
            get_default_persona_v3=AsyncMock(return_value={"prompt": "默认人格"}),
            resolve_selected_persona=AsyncMock(
                return_value=(None, {"prompt": "当前群人格"}, None, None)
            ),
        )
        self.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value=None),
            get_conversation=AsyncMock(return_value=None),
        )

    def register_web_api(self, route, view_handler, methods, desc):
        for index, item in enumerate(self.registered_web_apis):
            if item[0] == route and item[2] == methods:
                self.registered_web_apis[index] = (route, view_handler, methods, desc)
                return
        self.registered_web_apis.append((route, view_handler, methods, desc))

    def get_all_providers(self):
        return [SimpleNamespace(meta=lambda: SimpleNamespace(id="chat-picked", model="聊天模型"))]

    def get_all_stt_providers(self):
        return [SimpleNamespace(meta=lambda: SimpleNamespace(id="stt-picked", model="云端识别"))]

    def get_config(self, umo=None):
        return {"provider_settings": {}}


class Event:
    def __init__(
        self,
        text="",
        *,
        group="101",
        sender="111",
        platform="aiocqhttp",
        umo=None,
        components=None,
        mention=False,
        message_id="",
    ):
        self.message_str = text
        self.group, self.sender, self.platform = group, sender, platform
        self.unified_msg_origin = umo or (
            f"qq:GroupMessage:{group}" if group else f"qq:FriendMessage:{sender}"
        )
        self.components = list(components or [])
        if text:
            self.components.insert(0, SimpleNamespace(type="plain", text=text))
        for component in self.components:
            if (
                not isinstance(component, dict)
                and not hasattr(component, "type")
                and hasattr(component, "data")
            ):
                component.type = "json"
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            message=self.components,
            self_id="999",
            group_id=group,
            type="group" if group else "private",
            sender=SimpleNamespace(user_id=sender),
            raw_message=None,
        )
        self.is_at_or_wake_command = mention
        self.stopped = False
        self.sent = []

    def get_platform_name(self):
        return self.platform

    def is_private_chat(self):
        return not self.group

    def get_group_id(self):
        return self.group

    def get_sender_id(self):
        return self.sender

    def get_self_id(self):
        return "999"

    def get_messages(self):
        return self.components

    def stop_event(self):
        self.stopped = True

    def plain_result(self, text):
        return text

    async def send(self, result):
        self.sent.append(result)


class MainContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        StarTools.directory = Path(self.temporary.name)
        self.context = Context()
        self.plugin = MAIN.BiliReader(self.context)
        self.terminated = False
        await self.plugin.initialize()
        # Legacy contracts opt into explicit visual requests. Automatic routing is
        # exercised separately with image/model fakes in the visual contracts.
        self.plugin.store.save_settings({"group_ids": ["101", "202"], "visual_auto_enabled": False})
        self.real_submit = self.plugin.reader.submit
        self.plugin.reader.submit = Mock(return_value={"id": "offline-job"})
        REQUEST.value = {}

    async def asyncTearDown(self):
        if not self.terminated:
            await self.plugin.terminate()
        self.temporary.cleanup()

    def route(self, suffix):
        return next(
            item[1]
            for item in self.context.registered_web_apis
            if item[0] == f"/{MAIN.PLUGIN}/{suffix}"
        )

    async def test_registered_routes_and_provider_dropdown(self):
        required = {
            "status",
            "settings",
            "login/start",
            "login/poll",
            "login/logout",
            "account/check",
            "analyze",
            "tasks",
            "tasks/retry",
            "tasks/cancel",
        }
        registered = {
            item[0].rsplit(f"/{MAIN.PLUGIN}/", 1)[-1] for item in self.context.registered_web_apis
        }
        self.assertTrue(required <= registered)
        response = await self.route("status")()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["providers"]["chat"][0]["id"], "chat-picked")
        self.assertEqual(response.data["providers"]["stt"][0]["id"], "stt-picked")
        REQUEST.value = {"stt_provider_id": "stt-picked", "chat_provider_id": "chat-picked"}
        response = await self.route("settings")()
        self.assertEqual(response.data["settings"]["stt_provider_id"], "stt-picked")

    async def test_http_errors_obey_real_keyword_only_sdk_signature(self):
        self.plugin._active = False
        response = await self.route("status")()
        self.assertEqual(response.status_code, 503)
        self.plugin._active = True
        REQUEST.value = []
        response = await self.route("settings")()
        self.assertEqual(response.status_code, 400)
        self.plugin.client.login_start.side_effect = ReaderError("login_bad", "二维码暂不可用")
        response = await self.route("login/start")()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["message"], "二维码暂不可用")
        self.plugin.client.login_start.side_effect = RuntimeError("SECRET_COOKIE")
        response = await self.route("login/start")()
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("SECRET_COOKIE", response.body.decode())

    async def test_web_analyze_rejects_unknown_session_and_multiple_videos(self):
        REQUEST.value = {"url": BV, "umo": "unknown:GroupMessage:1"}
        response = await self.route("analyze")()
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.plugin.reader.submit.called)
        self.plugin.store.remember_session(GROUP_A, "测试群")
        REQUEST.value = {"url": BV, "umo": GROUP_A}
        response = await self.route("analyze")()
        self.assertEqual(response.status_code, 200)
        self.plugin.reader.submit.assert_called_once_with(BV, GROUP_A, publish_result=True)
        self.plugin.reader.submit.reset_mock()
        REQUEST.value = {"url": f"{BV} av170001"}
        self.assertEqual((await self.route("analyze")()).status_code, 400)
        self.assertFalse(self.plugin.reader.submit.called)

    async def test_allowed_text_and_json_shares_are_claimed_once(self):
        for event in (
            Event(f"https://www.bilibili.com/video/{BV} 这个视频讲了什么？"),
            Event(
                components=[
                    SimpleNamespace(
                        data=json.dumps(
                            {
                                "meta": {
                                    "detail_1": {
                                        "qqdocurl": f"https://www.bilibili.com/video/{BV}?p=2"
                                    }
                                }
                            }
                        )
                    )
                ]
            ),
        ):
            with self.subTest(text=event.message_str):
                self.plugin.reader.submit.reset_mock()
                await self.plugin.on_message(event)
                self.assertTrue(event.stopped)
                self.plugin.reader.submit.assert_called_once()
                self.assertEqual(len(event.sent), 1)
                self.assertIn(event.sent[0], MAIN.VIDEO_ACKNOWLEDGEMENTS)
                self.assertNotIn("offline-job", event.sent[0])
                self.assertNotIn("任务", event.sent[0])
                self.assertFalse(self.plugin.reader.submit.call_args.kwargs["publish_result"])

    async def test_whitelist_private_platform_and_self_message_boundaries(self):
        for event in (
            Event(BV, group="303"),
            Event(BV, platform="telegram"),
            Event(BV, sender="999"),
        ):
            self.plugin.reader.submit.reset_mock()
            await self.plugin.on_message(event)
            self.assertFalse(self.plugin.reader.submit.called)
            self.assertFalse(event.stopped)
        self.plugin.store.save_settings({"private_enabled": False})
        await self.plugin.on_message(Event(BV, group=""))
        self.assertFalse(self.plugin.reader.submit.called)
        self.plugin.store.save_settings({"private_enabled": True})
        private = Event(BV, group="")
        await self.plugin.on_message(private)
        self.assertTrue(private.stopped)
        self.assertEqual(self.plugin.reader.submit.call_args.args[1], "qq:FriendMessage:111")

    async def test_mention_mode_and_queue_error_are_visible(self):
        self.plugin.store.save_settings({"trigger_mode": "mention"})
        await self.plugin.on_message(Event(BV, mention=False))
        self.assertFalse(self.plugin.reader.submit.called)
        self.plugin.reader.submit.side_effect = ReaderError("queue_full", "队列已满")
        event = Event(BV, mention=True)
        await self.plugin.on_message(event)
        self.assertTrue(event.stopped)
        self.assertEqual(len(event.sent), 1)
        self.assertIn("逆夏夏", event.sent[0])
        self.assertNotIn("队列已满", event.sent[0])

    async def test_follow_up_context_never_crosses_group_or_private_chat(self):
        info = VideoInfo(BV, 170001, 100, 1, "仅群101视频", "作者", 30)
        self.plugin.store.cache(
            info, Transcript("subtitle", "zh", [Segment(0, 30, "群101相关文字")]), "中性概览"
        )
        self.plugin.store.bind_context(GROUP_A, "111", info.key)
        for event in (Event("刚才视频是什么", group="202"), Event("刚才视频是什么", group="")):
            provider_request = SimpleNamespace(extra_user_content_parts=[])
            await self.plugin.attach_video_context(event, provider_request)
            self.assertEqual(provider_request.extra_user_content_parts, [])
        provider_request = SimpleNamespace(extra_user_content_parts=[])
        await self.plugin.attach_video_context(Event("刚才视频的结论是什么"), provider_request)
        self.assertEqual(len(provider_request.extra_user_content_parts), 1)
        self.assertIn("群101相关文字", provider_request.extra_user_content_parts[0].text)
        self.assertTrue(provider_request.extra_user_content_parts[0].temp)
        ordinary = SimpleNamespace(extra_user_content_parts=[])
        await self.plugin.attach_video_context(Event("今天天气怎么样"), ordinary)
        self.assertEqual(ordinary.extra_user_content_parts, [])

    async def test_acknowledgements_rotate_without_technical_messages(self):
        replies = []
        for _ in MAIN.VIDEO_ACKNOWLEDGEMENTS:
            event = Event(BV)
            await self.plugin.on_message(event)
            self.assertEqual(len(event.sent), 1)
            replies.extend(event.sent)
        self.assertEqual(tuple(replies), MAIN.VIDEO_ACKNOWLEDGEMENTS)
        self.assertTrue(all("逆夏夏" in reply and "任务" not in reply for reply in replies))
        self.assertTrue(all("offline-job" not in reply for reply in replies))
        other = Event(BV, group="202")
        await self.plugin.on_message(other)
        self.assertEqual(other.sent, [MAIN.VIDEO_ACKNOWLEDGEMENTS[0]])

    async def test_real_inbound_reading_and_retry_stay_private_but_ai_receives_evidence(self):
        self.plugin.reader.submit = self.real_submit
        info = VideoInfo(BV, 170001, 100, 1, "后台视频", "作者", 30)
        self.plugin.client.get_video = AsyncMock(return_value=info)
        self.plugin.client.get_subtitle = AsyncMock(
            return_value=Transcript(
                "subtitle_manual",
                "zh",
                [Segment(0, 30, "只能留在后台的完整视频证据")],
            )
        )
        for event in (Event(BV + " 值得看吗"), Event(BV, group="")):
            await self.plugin.on_message(event)
            pending = list(self.plugin.reader.handles.values())
            await asyncio.wait_for(asyncio.gather(*pending), 5)
            await asyncio.sleep(0)
            self.assertEqual(len(event.sent), 1)
            self.assertIn(event.sent[0], MAIN.VIDEO_ACKNOWLEDGEMENTS)
        self.context.send_message.assert_not_awaited()
        self.context.llm_generate.assert_not_awaited()
        job = next(item for item in self.plugin.store.jobs() if item["umo"] == GROUP_A)
        self.assertFalse(job["publish_result"])
        self.assertEqual(job["question"], "值得看吗")
        self.assertIn("只能留在后台", job["result"])
        req = SimpleNamespace(extra_user_content_parts=[])
        await self.plugin.attach_video_context(Event("逆夏夏你觉得呢？"), req)
        self.assertIn("只能留在后台", req.extra_user_content_parts[0].text)
        REQUEST.value = {"id": job["id"]}
        response = await self.route("tasks/retry")()
        self.assertFalse(response.data["task"]["publish_result"])
        await asyncio.wait_for(asyncio.gather(*list(self.plugin.reader.handles.values())), 5)
        self.context.send_message.assert_not_awaited()

    async def test_ambiguous_follow_up_is_recent_and_owned_by_the_same_sender(self):
        info = VideoInfo(BV, 170001, 100, 1, "我的视频", "作者", 30)
        self.plugin.store.cache(
            info, Transcript("subtitle", "zh", [Segment(0, 30, "背景证据")]), "笔记"
        )
        self.plugin.store.bind_context(GROUP_A, "111", info.key)
        for event in (Event("你觉得呢", sender="222"), Event("刚才这条路好走吗")):
            req = SimpleNamespace(extra_user_content_parts=[])
            await self.plugin.attach_video_context(event, req)
            self.assertEqual(req.extra_user_content_parts, [])
        with patch.object(MAIN.time, "time", return_value=MAIN.time.time() + 181):
            req = SimpleNamespace(extra_user_content_parts=[])
            await self.plugin.attach_video_context(Event("你觉得呢"), req)
            self.assertEqual(req.extra_user_content_parts, [])
        req = SimpleNamespace(extra_user_content_parts=[])
        await self.plugin.attach_video_context(Event("看完了吗？"), req)
        self.assertIn("背景证据", req.extra_user_content_parts[0].text)

    async def test_pending_or_failed_new_video_never_uses_previous_video_evidence(self):
        old = VideoInfo(BV, 170001, 100, 1, "旧视频", "作者", 30)
        self.plugin.store.cache(
            old, Transcript("subtitle", "zh", [Segment(0, 30, "旧视频专属证据")]), "旧笔记"
        )
        self.plugin.store.bind_context(GROUP_A, "111", old.key)
        pending = self.plugin.store.create_job("BV1xx411c7mE", GROUP_A, "111")
        for state in ("queued", "failed", "cancelled"):
            self.plugin.store.update_job(pending["id"], status=state)
            req = SimpleNamespace(extra_user_content_parts=[])
            await self.plugin.attach_video_context(Event("这个视频讲了什么"), req)
            self.assertEqual(len(req.extra_user_content_parts), 1)
            self.assertNotIn("旧视频专属证据", req.extra_user_content_parts[0].text)
            self.assertNotIn(pending["id"], req.extra_user_content_parts[0].text)
            self.assertIn("没有这条视频的可用内容", req.extra_user_content_parts[0].text)

    async def test_rejected_new_share_leaves_a_private_failure_instead_of_using_old_video(self):
        old = VideoInfo(BV, 170001, 100, 1, "旧视频", "作者", 30)
        self.plugin.store.cache(
            old, Transcript("subtitle", "zh", [Segment(0, 30, "旧视频专属证据")]), "旧笔记"
        )
        self.plugin.store.bind_context(GROUP_A, "111", old.key)
        self.plugin.reader.submit.side_effect = ReaderError("queue_full", "仅后台可见的队列详情")
        event = Event("BV1xx411c7mE")
        await self.plugin.on_message(event)
        self.assertEqual(len(event.sent), 1)
        self.assertNotIn("队列详情", event.sent[0])
        latest = self.plugin.store.latest_background_job(GROUP_A, "111", 7200)
        self.assertEqual(latest["status"], "failed")
        self.assertFalse(latest["publish_result"])
        req = SimpleNamespace(extra_user_content_parts=[])
        await self.plugin.attach_video_context(Event("这视频值得看吗"), req)
        self.assertNotIn("旧视频专属证据", req.extra_user_content_parts[0].text)
        self.assertNotIn("队列详情", req.extra_user_content_parts[0].text)

    async def test_latest_share_identity_survives_global_task_history_pruning(self):
        old = VideoInfo(BV, 170001, 100, 1, "旧视频", "作者", 30)
        self.plugin.store.cache(
            old, Transcript("subtitle", "zh", [Segment(0, 30, "旧视频专属证据")]), "旧笔记"
        )
        self.plugin.store.bind_context(GROUP_A, "111", old.key)
        failed = self.plugin.store.create_job("BV1xx411c7mE", GROUP_A, "111")
        self.plugin.store.update_job(failed["id"], status="failed")
        for index in range(205):
            other = self.plugin.store.create_job(BV, "qq:GroupMessage:202", str(index))
            self.plugin.store.update_job(other["id"], status="failed")
        self.assertIsNone(self.plugin.store.job(failed["id"]))
        self.assertEqual(
            self.plugin.store.latest_background_job(GROUP_A, "111", 7200)["status"], "unavailable"
        )
        req = SimpleNamespace(extra_user_content_parts=[])
        await self.plugin.attach_video_context(Event("这个视频讲了什么"), req)
        self.assertNotIn("旧视频专属证据", req.extra_user_content_parts[0].text)
        self.assertIn("没有这条视频的可用内容", req.extra_user_content_parts[0].text)

    async def test_quote_empty_json_card_selects_its_video_instead_of_the_latest_video(self):
        self.plugin.reader.submit = self.real_submit
        second_bv = "BV1xx411c7mE"

        async def metadata(ref):
            card_pool = ref.identifier == second_bv
            return VideoInfo(
                ref.identifier,
                2 if card_pool else 1,
                200 if card_pool else 100,
                1,
                "卡池视频" if card_pool else "AI科普",
                "作者",
                30,
            )

        async def subtitle(info):
            text = "卡池抽卡专属证据" if info.bvid == second_bv else "AI语音科普专属证据"
            return Transcript("subtitle_manual", "zh", [Segment(0, 30, text)])

        self.plugin.client.get_video = AsyncMock(side_effect=metadata)
        self.plugin.client.get_subtitle = AsyncMock(side_effect=subtitle)
        for bvid, identity in ((BV, "101"), (second_bv, "102")):
            await self.plugin.on_message(Event(bvid, message_id=identity))
            await asyncio.wait_for(asyncio.gather(*list(self.plugin.reader.handles.values())), 5)
            await asyncio.sleep(0)
        self.assertEqual(self.plugin.store.get_context(GROUP_A, "111", 7200), f"{second_bv}:200")
        self.assertEqual(
            self.plugin.store.message_job(GROUP_A, "101", 7200)["video_key"], f"{BV}:100"
        )
        reply = SimpleNamespace(type="reply", id="101", chain=[], text="[Empty Text]")
        event = Event("倪夏夏怎么看？", components=[reply], message_id="103")
        before = len(self.plugin.store.jobs())
        await self.plugin.on_message(event)
        self.assertFalse(event.stopped)
        self.assertEqual(event.sent, [])
        req = SimpleNamespace(extra_user_content_parts=[])
        await self.plugin.attach_video_context(event, req)
        self.assertEqual(len(self.plugin.store.jobs()), before)
        self.assertIn('"reading_state": "content_ready"', req.extra_user_content_parts[0].text)
        text = "\n".join(part.text for part in req.extra_user_content_parts)
        self.assertIn("AI语音科普专属证据", text)
        self.assertIn("明确引用", text)
        self.assertNotIn("卡池抽卡专属证据", text)
        self.context.send_message.assert_not_awaited()

    async def test_quote_pending_video_and_unknown_quote_block_old_video(self):
        old = VideoInfo(BV, 170001, 100, 1, "旧卡池", "作者", 30)
        self.plugin.store.cache(
            old, Transcript("subtitle", "zh", [Segment(0, 30, "旧卡池证据")]), "旧笔记"
        )
        self.plugin.store.bind_context(GROUP_A, "111", old.key)
        job = self.plugin.store.create_job("BV1xx411c7mE", GROUP_A, "111")
        self.plugin.store.remember_message_job(GROUP_A, "500", job["id"])
        for status in ("queued", "failed", "cancelled"):
            self.plugin.store.update_job(job["id"], status=status)
            event = Event("倪夏夏怎么看", components=[{"type": "reply", "data": {"id": "500"}}])
            req = SimpleNamespace(extra_user_content_parts=[])
            await self.plugin.attach_video_context(event, req)
            text = "\n".join(part.text for part in req.extra_user_content_parts)
            self.assertNotIn("旧卡池证据", text)
            self.assertIn("用户引用的这条视频", text)
        unknown = Event("倪夏夏怎么看", components=[{"type": "reply", "data": {"id": "777"}}])
        req = SimpleNamespace(extra_user_content_parts=[])
        await self.plugin.attach_video_context(unknown, req)
        self.assertIn("无法确认", req.extra_user_content_parts[0].text)
        self.assertNotIn("旧卡池证据", req.extra_user_content_parts[0].text)

    async def test_quoted_ordinary_text_leaves_normal_chat_and_meme_pipeline_untouched(self):
        event = Event("芝士鹈鹕", components=[{"type": "reply", "data": {"id": "888"}}])
        await self.plugin.on_message(event)
        self.assertFalse(event.stopped)
        self.assertEqual(event.sent, [])
        req = SimpleNamespace(extra_user_content_parts=[])
        for verified in (True, False):
            with patch.object(
                MAIN,
                "resolve_quote",
                AsyncMock(
                    return_value={
                        "message_id": "888",
                        "verified": verified,
                        "has_content": True,
                        "candidates": [],
                        "video_hint": False,
                    }
                ),
            ):
                await self.plugin.attach_video_context(event, req)
        self.assertEqual(req.extra_user_content_parts, [])
        self.plugin.reader.submit.assert_not_called()

    async def test_verified_legacy_quote_can_read_only_that_quoted_video_silently(self):
        target = "BV1xx411c7mE"
        selected = self.plugin.store.create_job(target, GROUP_A, "111")
        self.plugin.reader.submit.return_value = selected
        event = Event("倪夏夏怎么看", components=[{"type": "reply", "data": {"id": "901"}}])
        req = SimpleNamespace(extra_user_content_parts=[])
        with patch.object(
            MAIN,
            "resolve_quote",
            AsyncMock(
                return_value={
                    "message_id": "901",
                    "verified": True,
                    "has_content": True,
                    "candidates": [target],
                }
            ),
        ):
            await self.plugin.attach_video_context(event, req)
        # Existing exact job is reused without rebuilding or another public acknowledgement.
        self.plugin.reader.submit.assert_not_called()
        self.assertEqual(self.plugin.store.message_job(GROUP_A, "901", 7200)["id"], selected["id"])
        self.assertIn("后台读取", "\n".join(part.text for part in req.extra_user_content_parts))
        self.assertFalse(event.stopped)
        self.assertEqual(event.sent, [])

    async def test_foreign_quote_mapping_never_leaks_into_another_group(self):
        info = VideoInfo(BV, 1, 100, 1, "另一群私有讨论", "作者", 30)
        self.plugin.store.cache(
            info, Transcript("subtitle", "zh", [Segment(0, 30, "另一群私有证据")]), "笔记"
        )
        job = self.plugin.store.create_job(BV, "qq:GroupMessage:202", "111")
        self.plugin.store.update_job(job["id"], status="completed", video_key=info.key)
        self.plugin.store.remember_message_job("qq:GroupMessage:202", "601", job["id"])
        event = Event("这个视频怎么样", components=[{"type": "reply", "data": {"id": "601"}}])
        req = SimpleNamespace(extra_user_content_parts=[])
        await self.plugin.attach_video_context(event, req)
        self.assertNotIn("另一群私有证据", req.extra_user_content_parts[0].text)
        self.assertIn("无法确认", req.extra_user_content_parts[0].text)

    async def test_verified_old_card_without_a_job_starts_only_silent_target_reading(self):
        target = "BV1xx411c7mE"
        self.plugin.reader.submit.side_effect = self.plugin.store.create_job
        event = Event("你怎么看", components=[{"type": "reply", "data": {"id": "902"}}])
        req = SimpleNamespace(extra_user_content_parts=[])
        with patch.object(
            MAIN,
            "resolve_quote",
            AsyncMock(
                return_value={
                    "message_id": "902",
                    "verified": True,
                    "has_content": True,
                    "candidates": [target],
                    "video_hint": True,
                }
            ),
        ):
            await self.plugin.attach_video_context(event, req)
        self.plugin.reader.submit.assert_called_once_with(
            target,
            GROUP_A,
            "111",
            "你怎么看",
            publish_result=False,
        )
        self.assertFalse(self.plugin.store.message_job(GROUP_A, "902", 7200)["publish_result"])
        self.assertIn("后台读取", "\n".join(part.text for part in req.extra_user_content_parts))
        self.assertFalse(event.stopped)
        self.assertEqual(event.sent, [])
        self.context.send_message.assert_not_awaited()

    async def test_model_and_stt_selection_use_actual_async_contracts(self):
        self.plugin.store.save_settings(
            {"stt_provider_id": "stt-picked", "chat_provider_id": "chat-picked"}
        )
        text = await self.plugin._stt(Path("offline.wav"), GROUP_A)
        self.assertEqual(text, "云端识别文字")
        self.context.provider_manager.get_provider_by_id.assert_awaited_once_with("stt-picked")
        self.context.stt.get_text.assert_awaited_once_with("offline.wav")
        answer = await self.plugin._generate("视频事实", GROUP_A, "final")
        self.assertEqual(answer, "当前人格回答")
        kwargs = self.context.llm_generate.call_args.kwargs
        self.assertEqual(kwargs["chat_provider_id"], "chat-picked")
        self.assertIn("当前群人格", kwargs["system_prompt"])
        self.assertIsNone(kwargs["tools"])
        self.assertNotIn("contexts", kwargs)

    async def test_default_stt_missing_service_reports_actionable_error(self):
        self.context.get_using_stt_provider_async.return_value = None
        with self.assertRaises(ReaderError) as raised:
            await self.plugin._stt(Path("offline.wav"), GROUP_A)
        self.assertEqual(raised.exception.code, "stt_missing")
        self.context.get_using_stt_provider_async.assert_awaited_once_with(umo=GROUP_A)

    async def test_stt_preflight_checks_provider_without_sending_any_audio(self):
        await self.plugin._stt_preflight(GROUP_A)
        self.context.get_using_stt_provider_async.assert_awaited_once_with(umo=GROUP_A)
        self.context.stt.get_text.assert_not_awaited()
        self.context.get_using_stt_provider_async.return_value = None
        with self.assertRaises(ReaderError) as raised:
            await self.plugin._stt_preflight(GROUP_A)
        self.assertEqual(raised.exception.code, "stt_missing")
        self.context.stt.get_text.assert_not_awaited()

    async def test_real_reader_wires_main_preflight_before_audio_download(self):
        self.plugin.reader.submit = self.real_submit
        info = VideoInfo(BV, 170001, 100, 1, "没有字幕的视频", "作者", 30)
        self.plugin.client.get_video = AsyncMock(return_value=info)
        self.plugin.client.get_subtitle = AsyncMock(return_value=None)
        self.plugin.client.download_audio = AsyncMock()
        self.plugin.audio.transcribe = AsyncMock()
        self.context.get_using_stt_provider_async.return_value = None
        job = self.real_submit(BV, GROUP_A, "111")
        await asyncio.wait_for(self.plugin.reader.handles[job["id"]], 5)
        result = self.plugin.store.job(job["id"])
        self.assertEqual(result["status"], "failed")
        self.assertIn("STT", result["error"])
        self.plugin.client.download_audio.assert_not_awaited()
        self.plugin.audio.transcribe.assert_not_awaited()
        self.assertIsNone(self.plugin.store.get_video(info.key, 3600))

    async def test_task_list_retry_cancel_and_account_check_routes(self):
        failed = self.plugin.store.create_job(BV, GROUP_A, "111", "为什么")
        self.plugin.store.update_job(failed["id"], status="failed", error="测试失败")
        tasks = await self.route("tasks")()
        self.assertEqual(tasks.data["tasks"][0]["id"], failed["id"])
        REQUEST.value = {"id": failed["id"]}
        retry = await self.route("tasks/retry")()
        self.assertEqual(retry.status_code, 200)
        self.plugin.reader.submit.assert_called_once_with(
            BV, GROUP_A, "111", "为什么", publish_result=False
        )
        queued = self.plugin.store.create_job(BV, GROUP_A, "111")
        handle = asyncio.create_task(asyncio.Event().wait())
        self.plugin.reader.handles[queued["id"]] = handle
        try:
            REQUEST.value = {"id": queued["id"]}
            cancelled = await self.route("tasks/cancel")()
            self.assertTrue(cancelled.data["ok"])
            await asyncio.gather(handle, return_exceptions=True)
            self.assertEqual(self.plugin.store.job(queued["id"])["status"], "cancelled")
        finally:
            handle.cancel()
            await asyncio.gather(handle, return_exceptions=True)
            self.plugin.reader.handles.pop(queued["id"], None)
        account = await self.route("account/check")()
        self.assertEqual(account.status_code, 200)
        self.plugin.client.account_status.assert_awaited_once_with(refresh=True)

    async def test_qr_generation_and_waiting_scan_pause_new_submissions(self):
        self.plugin.reader.submit = self.real_submit
        entered, release = asyncio.Event(), asyncio.Event()

        async def generate_qr():
            entered.set()
            await release.wait()
            return {"key": "offline-key", "expires_in": 180}

        self.plugin.client.login_start.side_effect = generate_qr
        request_task = asyncio.create_task(self.route("login/start")())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            with self.assertRaises(ReaderError) as raised:
                self.real_submit(BV, GROUP_A)
            self.assertEqual(raised.exception.code, "account_changing")
            release.set()
            response = await asyncio.wait_for(request_task, 5)
            self.assertEqual(response.status_code, 200)
            with self.assertRaises(ReaderError) as raised:
                self.real_submit(BV, GROUP_A)
            self.assertEqual(raised.exception.code, "account_changing")
            self.assertEqual(self.plugin.store.jobs(), [])
            self.plugin.client.login_poll.return_value = {"state": "expired"}
            REQUEST.value = {"key": "offline-key"}
            response = await self.route("login/poll")()
            self.assertEqual(response.data["state"], "expired")
            job = self.real_submit(BV, GROUP_A)
            handle = self.plugin.reader.handles[job["id"]]
            self.assertTrue(self.plugin.reader.cancel(job["id"]))
            await asyncio.gather(handle, return_exceptions=True)
        finally:
            release.set()
            await asyncio.gather(request_task, return_exceptions=True)

    async def test_poll_commit_rejects_concurrent_submit_and_clears_old_account_cache(self):
        self.plugin.reader.submit = self.real_submit
        info = VideoInfo(BV, 170001, 100, 1, "旧账号缓存", "作者", 30)
        self.plugin.store.cache(
            info, Transcript("subtitle", "zh", [Segment(0, 30, "旧账号资料")]), "中性笔记"
        )
        self.plugin.store.bind_context(GROUP_A, "111", info.key)
        entered, release = asyncio.Event(), asyncio.Event()

        async def commit_credentials(key):
            entered.set()
            await release.wait()
            return {"state": "ok"}

        self.plugin.client.login_poll.side_effect = commit_credentials
        REQUEST.value = {"key": "offline-key"}
        request_task = asyncio.create_task(self.route("login/poll")())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            with self.assertRaises(ReaderError) as raised:
                self.real_submit(BV, GROUP_A)
            self.assertEqual(raised.exception.code, "account_changing")
            release.set()
            response = await asyncio.wait_for(request_task, 5)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(self.plugin.reader.paused)
            self.assertEqual(self.plugin.reader.pause_until, 0)
            self.assertIsNone(self.plugin.store.get_video(info.key, 3600))
            self.assertIsNone(self.plugin.store.get_context(GROUP_A, "111", 3600))
        finally:
            release.set()
            await asyncio.gather(request_task, return_exceptions=True)

    async def test_poll_does_not_replace_credentials_while_a_job_exists(self):
        job = self.plugin.store.create_job(BV, GROUP_A, "111")
        handle = asyncio.create_task(asyncio.Event().wait())
        self.plugin.reader.handles[job["id"]] = handle
        REQUEST.value = {"key": "offline-key"}
        try:
            response = await self.route("login/poll")()
            self.assertEqual(response.status_code, 400)
            self.plugin.client.login_poll.assert_not_awaited()
        finally:
            self.plugin.reader.cancel(job["id"])
            await asyncio.gather(handle, return_exceptions=True)
            self.plugin.reader.handles.pop(job["id"], None)

    async def test_logout_waits_for_job_cancellation_before_removing_credentials(self):
        self.plugin.reader.submit = self.real_submit
        job = self.plugin.store.create_job(BV, GROUP_A, "111")
        handle = asyncio.create_task(asyncio.Event().wait())
        self.plugin.reader.handles[job["id"]] = handle
        entered, release = asyncio.Event(), asyncio.Event()

        async def logout():
            self.assertTrue(handle.done())
            self.assertEqual(self.plugin.store.job(job["id"])["status"], "cancelled")
            entered.set()
            await release.wait()

        self.plugin.client.logout.side_effect = logout
        request_task = asyncio.create_task(self.route("login/logout")())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            with self.assertRaises(ReaderError) as raised:
                self.real_submit(BV, GROUP_A)
            self.assertEqual(raised.exception.code, "account_changing")
            release.set()
            self.assertEqual((await asyncio.wait_for(request_task, 5)).status_code, 200)
        finally:
            release.set()
            await asyncio.gather(request_task, return_exceptions=True)
            self.plugin.reader.handles.pop(job["id"], None)

    async def test_delivery_checks_connection_and_uses_plain_text(self):
        await self.plugin._deliver(GROUP_A, "<script>视频素材</script>")
        chain = self.context.send_message.call_args.args[1]
        self.assertFalse(chain.use_t2i_)
        self.assertFalse(chain.use_markdown_)
        self.assertEqual(chain.chain[0].text, "<script>视频素材</script>")
        self.context.send_message.return_value = False
        with self.assertRaises(ReaderError) as raised:
            await self.plugin._deliver(GROUP_A, "结果")
        self.assertEqual(raised.exception.code, "delivery_failed")

    async def test_hot_reload_termination_keeps_replacement_routes(self):
        route_count = len(self.context.registered_web_apis)
        replacement = MAIN.BiliReader(self.context)
        await replacement.initialize()
        try:
            await self.plugin.terminate()
            self.terminated = True
            self.assertEqual(len(self.context.registered_web_apis), route_count)
            self.assertTrue(
                all(
                    item[1] in replacement._web_handlers
                    for item in self.context.registered_web_apis
                )
            )
        finally:
            await replacement.terminate()
        self.assertEqual(self.context.registered_web_apis, [])
        self.plugin.client.close.assert_awaited_once()
        replacement.client.close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
