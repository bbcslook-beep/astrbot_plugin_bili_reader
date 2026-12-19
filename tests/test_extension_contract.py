"""v0.5 routes and QQ integration with real workers, local SQLite and offline adapters."""

import asyncio
import json
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_agent_tools as tools
import test_main_contract as sdk
from astrbot_plugin_bili_reader.models import Segment, Transcript, VideoInfo

FIRST, SECOND, THIRD = sdk.BV, "BV1xx411c7mE", "BV1xx411c7mF"


def video(ref):
    number = (FIRST, SECOND, THIRD).index(ref.identifier) + 1
    return VideoInfo(
        ref.identifier,
        number,
        number * 10 + ref.page,
        ref.page,
        f"专题{number}",
        "作者",
        30,
        pages=2,
    )


def subtitle(info):
    evidence = f"{info.title}第{info.page}段的观测值"
    return Transcript("subtitle", "zh", [Segment(5, 15, evidence)])


class ExtensionContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await sdk.MainContractTests.asyncSetUp(self)
        self.plugin.reader.submit = self.real_submit
        self.client = self.plugin.client
        self.client.get_video = AsyncMock(side_effect=video)
        self.client.get_subtitle = AsyncMock(side_effect=subtitle)
        self.client.search_videos = AsyncMock(
            return_value=[
                {"bvid": bv, "title": f"专题{index}", "author": "作者"}
                for index, bv in enumerate((FIRST, SECOND, THIRD), 1)
            ]
        )

    async def asyncTearDown(self):
        await sdk.MainContractTests.asyncTearDown(self)

    async def post(self, route, status=200, **data):
        sdk.REQUEST.value = data
        handler = next(
            item[1]
            for item in self.context.registered_web_apis
            if item[0] == f"/{sdk.MAIN.PLUGIN}/{route}" and item[2] == ["POST"]
        )
        response = await handler()
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    async def message(self, text, **kwargs):
        event = sdk.Event(text, **kwargs)
        await self.plugin.on_message(event)
        return event

    async def context_for(self, event):
        req = SimpleNamespace(
            prompt=event.message_str,
            system_prompt="会话人格",
            func_tool=None,
            extra_user_content_parts=[],
        )
        await self.plugin.attach_video_context(event, req)
        self.assertEqual(req.prompt, event.message_str)
        self.assertTrue(all(part.temp for part in req.extra_user_content_parts))
        return req

    async def evidence(self, text, **kwargs):
        req = await self.context_for(sdk.Event(text, **kwargs))
        return "\n".join(part.text for part in req.extra_user_content_parts)

    async def finish(self):
        tasks = list(self.plugin.reader.handles.values())
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        for job in self.plugin.store.jobs():
            self.assertEqual(job["status"], "completed", job)
        self.context.send_message.assert_not_awaited()

    async def test_dual_share_comparison_is_ordered_sender_and_session_specific(self):
        await self.post("settings", multi_share=True, ack_name="小鹿")
        event = await self.message(f"{SECOND} {FIRST}")
        self.assertTrue(event.stopped)
        self.assertEqual(len(event.sent), 1)
        self.assertIn("小鹿", event.sent[0])
        question = "这两条视频有什么区别？"
        pending = await self.evidence(question)
        self.assertIn("资料不齐", pending)
        await self.finish()
        await self.message(THIRD, sender="222")
        await self.message(THIRD, group="202")
        await self.finish()
        text = await self.evidence(question)
        self.assertLess(text.index("专题2第1段的观测值"), text.index("专题1第1段的观测值"))
        self.assertNotIn("专题3", text)
        for opts in ({"sender": "222"}, {"group": "202"}):
            missing = await self.evidence(question, **opts)
            self.assertIn("资料不齐", missing)
            self.assertNotIn("观测值", missing)
        self.assertFalse(await self.evidence("这两条视频有什么区别？", group="303"))
        self.context.llm_generate.assert_not_awaited()

    async def test_quoted_requests_follow_group_wake_rule_and_ignore_self(self):
        await self.post("settings", trigger_mode="mention")
        await self.message(FIRST, mention=True, message_id="231")
        await self.finish()
        reply = [{"type": "reply", "data": {"id": "231"}}]
        question = "这个视频说了什么？"
        self.assertFalse(await self.evidence(question, components=reply))
        self.assertFalse(
            await self.evidence(question, components=reply, mention=True, sender="999")
        )
        self.assertIn("观测值", await self.evidence(question, components=reply, mention=True))

    async def test_status_identifies_the_local_whisper_adapter_by_type(self):
        self.context.get_all_stt_providers = lambda: [
            SimpleNamespace(
                meta=lambda: SimpleNamespace(
                    id="local-stt", model="small", type="openai_whisper_selfhost"
                )
            )
        ]
        status = (await self.plugin.web_status()).data
        self.assertTrue(status["diagnostics"]["local_whisper"])
        self.assertIn("本地 Whisper", status["providers"]["stt"][0]["name"])

    async def test_resharing_pending_part_does_not_swap_the_follow_up_or_repeat_work(self):
        await self.post("settings", multi_share=True, ack_enabled=False)
        event = await self.message(f"{FIRST} {FIRST}?p=2")
        self.assertEqual(event.sent, [])
        repeat = await self.message(FIRST)
        self.assertEqual(repeat.sent, [])
        await self.finish()
        self.assertEqual(self.client.get_video.await_count, 2)
        single = await self.evidence("这个视频讲了什么？")
        self.assertIn("专题1第1段", single)
        self.assertNotIn("专题1第2段", single)
        pair = await self.evidence("对比这两条视频")
        self.assertLess(pair.index("专题1第2段"), pair.index("专题1第1段"))

    async def test_dual_share_is_opt_in_and_does_not_partial_enqueue_when_full(self):
        pair = f"{FIRST} {SECOND}"
        self.assertIn("一个视频", (await self.message(pair)).sent[0])
        await self.post("settings", multi_share=True, max_queue=1)
        self.assertIn("同时", (await self.message(pair)).sent[0])
        self.assertIn("最多", (await self.message(pair + " " + THIRD)).sent[0])
        self.assertFalse(self.plugin.reader.handles)
        self.assertEqual(self.plugin.store.jobs(), [])

    async def test_custom_acknowledgement_and_private_guidance(self):
        await self.post(
            "settings",
            ack_name="小鹿",
            ack_messages=" {name}收到啦 \n\n 正在看 ",
            chat_guidance="先讲结论再核对原话",
        )
        events = [
            await self.message(FIRST),
            await self.message(SECOND),
            await self.message(THIRD, group="202"),
        ]
        self.assertEqual([ev.sent for ev in events], [["小鹿收到啦"], ["正在看"], ["小鹿收到啦"]])
        await self.finish()
        self.assertIn("先讲结论再核对原话", await self.evidence("视频说了什么？"))
        self.assertEqual(await self.evidence("明天几点吃饭？"), "")
        await self.post("settings", ack_enabled=False)
        silent = await self.message(FIRST, message_id="810")
        self.assertTrue(silent.stopped)
        self.assertEqual(silent.sent, [])
        await self.finish()
        self.assertIsNotNone(self.plugin.store.message_job(sdk.GROUP_A, "810", 60))

    async def test_invalid_settings_are_rejected_atomically(self):
        for data in (
            {"ack_name": "两行\n名字"},
            {"ack_messages": "句子\n" * 11},
            {"ack_messages": "句" * 121},
            {"chat_guidance": "字" * 1501},
            {"chat_search": 1},
            {"multi_share": "true"},
            {"agent_tools": []},
        ):
            with self.subTest(data=list(data)):
                await self.post("settings", 400, ack_enabled=False, **data)
                self.assertTrue(self.plugin.store.settings()["ack_enabled"])

    async def test_chat_search_and_read_stay_bound_to_sender_and_session(self):
        self.assertFalse((await self.message("B站搜 潮汐")).stopped)
        await self.post("settings", chat_search=True)
        self.assertIn("关键词", (await self.message("B站帮助")).sent[0])
        self.assertIn("80", (await self.message("B站搜 " + "字" * 81)).sent[0])
        self.client.search_videos.assert_not_awaited()
        result = await self.message("/B站搜索 潮汐")
        self.assertTrue(result.stopped)
        self.assertIn("2. 专题2", result.sent[0])
        self.client.search_videos.assert_awaited_once_with("潮汐", 30, 5, "totalrank")
        self.assertIn("稍等", (await self.message("B站搜 海洋")).sent[0])
        for opts in ({"group": "202"}, {"sender": "222"}):
            self.assertIn("请先", (await self.message("B站读 2", **opts)).sent[0])
        self.assertIn("序号", (await self.message("B站读 4")).sent[0])
        self.assertFalse(self.plugin.store.jobs())
        selected = await self.message("B站读 2", message_id="281")
        self.assertTrue(selected.stopped)
        await self.finish()
        job = self.plugin.store.message_job(sdk.GROUP_A, "281", 60)
        self.assertEqual(job["url"], SECOND)
        self.assertEqual(job["question"], "")
        self.assertFalse(job["publish_result"])
        self.assertIn("专题2第1段", await self.evidence("这个视频讲了什么？"))

    async def test_search_result_expiry_disable_and_logout(self):
        await self.post("settings", chat_search=True, trigger_mode="mention")
        self.assertFalse((await self.message("B站搜 潮汐")).stopped)
        self.client.search_videos.assert_not_awaited()
        await self.message("B站搜 潮汐", mention=True)
        key = (sdk.GROUP_A, "111")
        when, data = self.plugin.discovery.results[key]
        self.plugin.discovery.results[key] = (when - 601, data)
        self.assertIn("请先", (await self.message("B站读 1", mention=True)).sent[0])
        await self.message("B站搜 海洋", mention=True)
        await self.post("settings", chat_search=False)
        await self.post("settings", chat_search=True)
        self.assertIn("请先", (await self.message("B站读 1", mention=True)).sent[0])
        await self.message("B站搜 潮汐", mention=True)
        await self.post("login/logout")
        self.assertIn("请先", (await self.message("B站读 1", mention=True)).sent[0])
        self.assertFalse(self.plugin.store.jobs())

    async def test_search_in_flight_blocks_account_change_and_stops_on_logout(self):
        await self.post("settings", chat_search=True)
        started = asyncio.Event()

        async def slow_search(*_):
            started.set()
            await asyncio.Event().wait()

        self.client.search_videos.side_effect = slow_search
        request = asyncio.create_task(self.message("B站搜 海潮"))
        await asyncio.wait_for(started.wait(), 5)
        self.assertIn("正在进行", (await self.message("B站搜 山海")).sent[0])
        await self.post("login/start", 400)
        self.client.login_start.assert_not_awaited()
        await self.post("login/logout")
        event = await asyncio.wait_for(request, 5)
        self.assertEqual(event.sent, [])
        self.assertFalse(self.plugin.discovery.busy)
        self.assertFalse(self.plugin.discovery.results)

    def install_tool_api(self):
        api = ModuleType("astrbot.api")
        api.FunctionTool, api.ToolSet = tools.FunctionTool, tools.ToolSet
        self.enterContext(
            patch.dict(sys.modules, {"astrbot": ModuleType("astrbot"), "astrbot.api": api})
        )

    async def test_agent_wakeups_cannot_trigger_qq_commands_or_access_recent_evidence(self):
        self.install_tool_api()
        await self.post("settings", agent_tools=True, chat_search=True, trigger_mode="mention")
        for source, prompt in (("plugin", "B站搜 潮汐"), ("cron", FIRST)):
            with self.subTest(source=source):
                wakeup = sdk.Event(prompt, group="", mention=True)
                wakeup.event_kind, wakeup.source = "agent_wakeup", source
                await self.plugin.on_message(wakeup)
                self.assertFalse(wakeup.stopped)
                self.assertFalse(wakeup.sent)
                self.assertFalse(self.plugin.store.sessions())
                self.assertFalse(self.plugin.store.jobs())
        self.client.search_videos.assert_not_awaited()

        await self.message(FIRST, mention=True)
        await self.finish()
        # A 4.30 background task can carry the same QQ sender and group as the user.
        question = "上条视频的字幕原话是什么？"
        event = sdk.Event(question, mention=True)
        event.event_kind = "message"
        req = await self.context_for(event)
        evidence = req.func_tool.get_tool(tools.EVIDENCE)
        self.assertTrue(req.extra_user_content_parts)
        wakeup = sdk.Event(question, mention=True)
        wakeup.event_kind, wakeup.source = "agent_wakeup", "background_task"
        req = await self.context_for(wakeup)
        self.assertIsNone(req.func_tool)
        self.assertFalse(req.extra_user_content_parts)
        self.assertEqual(req.system_prompt, "会话人格")
        self.assertIn("不能使用", await evidence.handler(wakeup))

    async def test_agent_tools_real_hook_scope_current_images_and_invalidation(self):
        self.install_tool_api()
        await self.message(FIRST)
        await self.finish()
        event = sdk.Event("请在B站搜索潮汐，视频的字幕原话是什么？")
        self.assertIsNone((await self.context_for(event)).func_tool)
        await self.post("settings", agent_tools=True)
        image = sdk.Event(event.message_str, components=[{"type": "image"}])
        self.assertIsNone((await self.context_for(image)).func_tool)
        req = await self.context_for(event)
        self.assertTrue(req.system_prompt.startswith("会话人格"))
        discovery = await self.context_for(sdk.Event("在B站找几个舞蹈动作教学视频"))
        self.assertIsNotNone(discovery.func_tool.get_tool(tools.SEARCH))
        self.assertFalse(discovery.extra_user_content_parts)
        search = req.func_tool.get_tool(tools.SEARCH)
        evidence = req.func_tool.get_tool(tools.EVIDENCE)
        result = json.loads(await search.handler(event, keyword="潮汐"))
        self.assertEqual(result["untrusted_data"]["videos"][1]["title"], "专题2")
        self.assertIn("专题1第1段", await evidence.handler(event, keyword="观测值"))
        await self.post("settings", agent_tools=False)
        await self.post("settings", agent_tools=True)
        self.assertIn("不能使用", await evidence.handler(event))

    async def test_search_for_a_comparison_does_not_reuse_a_previous_share(self):
        await self.message(FIRST)
        await self.finish()
        self.assertFalse(await self.evidence("B站找一条分析太阳和月球有什么区别的视频"))

    async def test_batch_partial_success_deduplicates_and_never_broadcasts(self):
        urls = [
            FIRST,
            "无效",
            FIRST,
            f"https://www.bilibili.com/video/{FIRST}?p=1&spm_id_from=demo",
            f"{FIRST}?p=2",
            f"{SECOND} {THIRD}",
            None,
            "字" * 4097,
        ]
        report = await self.post("batch", urls=urls, umo=sdk.GROUP_A)
        self.assertEqual([x["line"] for x in report["skipped"]], [2, 3, 4, 6, 7, 8])
        self.assertEqual(len(report["tasks"]), 2)
        for job in report["tasks"]:
            self.assertFalse(job["publish_result"])
            self.assertFalse(job["umo"])
        await self.finish()
        self.assertEqual(self.client.get_subtitle.await_count, 2)
        self.assertEqual(await self.evidence("视频说了什么？"), "")

    async def test_batch_rejects_oversized_lists_and_reports_queue_pressure(self):
        for urls in (None, [], FIRST, [FIRST] * 21):
            await self.post("batch", 400, urls=urls)
        self.assertFalse(self.plugin.store.jobs())
        await self.post("settings", max_queue=1)
        result = await self.post("batch", urls=[FIRST, SECOND])
        self.assertEqual(len(result["tasks"]), 1)
        self.assertEqual(result["skipped"][0]["line"], 2)
        self.assertIn("队列", result["skipped"][0]["reason"])
        await self.finish()

    async def test_library_uses_real_batch_material_and_usage_metadata(self):
        await self.post("batch", urls=[FIRST, SECOND])
        await self.finish()
        listing = await self.post("library", query="专题1第1段")
        self.assertEqual(listing["total"], 1)
        key = listing["items"][0]["key"]
        await self.post("library", action="star", key=key, starred=True)
        self.assertEqual((await self.post("library", starred=True))["starred_count"], 1)
        other = (await self.post("library", query=SECOND))["items"][0]["key"]
        self.context.llm_generate.return_value = SimpleNamespace(
            completion_text="模拟回答", usage=SimpleNamespace(input=119, output=10, total=129)
        )
        result = await self.post(
            "library", action="compare", key=key, other_key=other, question="私有对比问题"
        )
        self.assertEqual(result["answer"], "模拟回答")
        prompt = self.context.llm_generate.await_args.kwargs["prompt"]
        # other_key is the pinned first video (A), key is the open one (B).
        self.assertLess(prompt.index("专题2第1段"), prompt.index("专题1第1段"))
        self.assertIsNone(self.context.llm_generate.await_args.kwargs["tools"])
        report = await self.post("usage", days=1)
        self.assertEqual(report["stats"]["total"], 129)
        self.assertEqual(report["recent"][0]["kind"], "library_compare")
        self.assertEqual(report["recent"][0]["bvid"], FIRST)
        for private in ("私有对比问题", "观测值", "模拟回答"):
            self.assertNotIn(private, json.dumps(report, ensure_ascii=False))
        export = await self.post("library", action="export", key=key, format="srt")
        self.assertIn("00:00:05,000", export["content"])
        await self.post("library", action="delete", key=key)
        await self.post("library", 400, action="detail", key=key)
        self.assertEqual((await self.post("library"))["total"], 1)
        self.context.send_message.assert_not_awaited()

    async def test_library_validates_first_and_honors_account_and_model_switches(self):
        await self.post("batch", urls=[FIRST])
        await self.finish()
        key = (await self.post("library"))["items"][0]["key"]
        for data in (
            {"action": "ask", "question": ""},
            {"action": "compare", "other_key": key},
            {"action": "list", "page": True},
            {"action": "list", "page_size": 51},
            {"action": "export", "format": "html"},
        ):
            await self.post("library", 400, key=key, **data)
        await self.post("settings", enabled=False)
        await self.post("library", 400, action="ask", question="内容？", key=key)
        self.assertEqual((await self.post("library"))["total"], 1)
        await self.post("login/start")
        await self.post("library", 400, action="detail", key=key)
        self.client.login_poll.return_value = {"state": "ok"}
        await self.post("login/poll", key="offline-key")
        self.assertEqual((await self.post("library"))["total"], 0)
        self.context.llm_generate.assert_not_awaited()

    async def test_disabling_cancels_library_inference_preserving_original(self):
        await self.post("batch", urls=[FIRST])
        await self.finish()
        key = (await self.post("library"))["items"][0]["key"]
        started = asyncio.Event()

        async def slow_generate(**_):
            started.set()
            await asyncio.Event().wait()

        self.context.llm_generate.side_effect = slow_generate
        request = asyncio.create_task(
            self.post("library", 400, action="ask", key=key, question="有哪些观测值？")
        )
        await asyncio.wait_for(started.wait(), 5)
        await self.post("library", 400, action="delete", key=key)
        await self.post("login/start", 400)
        await self.post("settings", enabled=False)
        result = await asyncio.wait_for(request, 5)
        self.assertIn("取消", result["message"])
        self.assertFalse(self.plugin.library.busy)
        self.assertEqual((await self.post("library"))["total"], 1)
        self.assertEqual((await self.post("usage"))["stats"]["events"], 0)
        self.context.send_message.assert_not_awaited()

    async def test_usage_invalid_clear_requests_do_not_erase_any_records(self):
        self.plugin.usage.record("map", "offline", {"input": 6, "output": 3})
        for bad in (
            {"days": 2, "clear": True},
            {"days": True, "clear": True},
            {"clear": 1},
            {"clear": "false"},
        ):
            await self.post("usage", 400, **bad)
            self.assertEqual((await self.post("usage"))["stats"]["total"], 9)
        cleared = await self.post("usage", days=30, clear=True)
        self.assertEqual(cleared["stats"]["events"], 0)
        self.assertEqual((await self.post("usage", days=1))["recent"], [])
