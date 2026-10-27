"""Quoted-card user-turn completion and exact cached-material recovery, offline."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_main_contract as contract
from astrbot_plugin_bili_reader.models import Segment, Transcript, VideoInfo, VideoRef


class QuotedContextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await contract.MainContractTests.asyncSetUp(self)
        self.plugin.reader.submit.side_effect = self.plugin.store.create_job
        self.info = VideoInfo(contract.BV, 170001, 100, 1, "AI科普乱象", "作者", 30)

    async def asyncTearDown(self):
        await contract.MainContractTests.asyncTearDown(self)

    def cached_job(
        self,
        *,
        url=None,
        key=True,
        status="completed",
        umo=contract.GROUP_A,
        complete=True,
        info=None,
        identity="701",
    ):
        info = info or self.info
        job = self.plugin.store.create_job(url or info.bvid, umo, "111")
        self.plugin.store.cache(
            info,
            Transcript("subtitle", "zh", [Segment(0, 30, "AI科普专属全文证据")], complete),
            "AI科普内部笔记",
        )
        self.plugin.store.update_job(job["id"], status=status, video_key=info.key if key else "")
        if identity:
            self.plugin.store.remember_message_job(umo, identity, job["id"])
        return self.plugin.store.job(job["id"])

    @staticmethod
    def event(identity="701", *, title="", url="", question="逆夏夏知道我引用的是哪个视频吗？"):
        chain = []
        if url:
            chain.append(
                {
                    "type": "json",
                    "data": {
                        "data": json.dumps(
                            {
                                "meta": {
                                    "detail_1": {
                                        "title": title,
                                        "qqdocurl": url,
                                    }
                                }
                            }
                        )
                    },
                }
            )
        reply = SimpleNamespace(type="reply", id=identity, chain=chain, message_str=title, text="")
        return contract.Event(question, components=[reply])

    @staticmethod
    def request(prompt="用户本轮原始问题"):
        return SimpleNamespace(prompt=prompt, extra_user_content_parts=[])

    def card(self, req):
        text = req.extra_user_content_parts[0].text
        self.assertTrue(text.startswith("[本轮引用卡片补全]"))
        return json.loads(text.split("\n", 1)[1])

    @staticmethod
    def text(req):
        return "\n".join(part.text for part in req.extra_user_content_parts)

    async def test_legacy_completed_bv_without_key_recovers_full_evidence_and_mapping(self):
        job = self.cached_job(key=False)
        self.assertEqual(
            self.plugin.store.message_job(contract.GROUP_A, "701", 3600)["status"], "unavailable"
        )
        req = self.request()
        await self.plugin.attach_video_context(self.event(), req)
        self.assertEqual(self.card(req)["reading_state"], "content_ready")
        self.assertEqual(self.card(req)["title"], self.info.title)
        self.assertIn("AI科普专属全文证据", self.text(req))
        self.assertEqual(self.plugin.store.job(job["id"])["video_key"], self.info.key)
        self.assertEqual(
            self.plugin.store.message_job(contract.GROUP_A, "701", 3600)["video_key"], self.info.key
        )
        self.plugin.reader.submit.assert_not_called()

    async def test_verified_tracking_link_recovers_legacy_bv_job_without_rereading(self):
        job = self.cached_job(key=False, identity="")
        target = f"https://www.bilibili.com/video/{contract.BV}?spm_id_from=333.1007&p=1"
        quote = {
            "message_id": "702",
            "verified": True,
            "has_content": True,
            "video_hint": True,
            "candidates": [target],
            "metadata": {"title": "AI分享卡片标题", "url": target},
        }
        req = self.request()
        with patch.object(contract.MAIN, "resolve_quote", AsyncMock(return_value=quote)):
            await self.plugin.attach_video_context(self.event("702"), req)
        self.assertEqual(self.card(req)["reading_state"], "content_ready")
        self.assertIn("AI科普专属全文证据", self.text(req))
        self.assertEqual(
            self.plugin.store.message_job(contract.GROUP_A, "702", 3600)["id"], job["id"]
        )
        self.plugin.reader.submit.assert_not_called()

    async def test_pending_redundant_job_does_not_hide_completed_material(self):
        original = self.cached_job(identity="700")
        pending = self.plugin.store.create_job(self.info.url, contract.GROUP_A, "111")
        self.plugin.store.remember_message_job(contract.GROUP_A, "701", pending["id"])
        req = self.request()
        await self.plugin.attach_video_context(self.event(), req)
        self.assertEqual(self.card(req)["reading_state"], "content_ready")
        self.assertIn("AI科普专属全文证据", self.text(req))
        self.assertNotIn("内部引用选择状态", self.text(req))
        self.assertEqual(self.plugin.store.job(pending["id"])["status"], "queued")
        self.assertEqual(
            self.plugin.store.message_job(contract.GROUP_A, "701", 3600)["id"], original["id"]
        )
        self.plugin.reader.submit.assert_not_called()

    async def test_running_job_with_extracted_full_cache_is_ready_before_notes_finish(self):
        self.cached_job(status="running")
        req = self.request()
        with self.assertLogs("main-contract", level="INFO") as logs:
            await self.plugin.attach_video_context(self.event(), req)
        self.assertEqual(self.card(req)["reading_state"], "content_ready")
        self.assertIn("job_status=running", "\n".join(logs.output))
        self.assertIn("material_ready=True", "\n".join(logs.output))
        self.plugin.reader.submit.assert_not_called()

    async def test_verified_short_alias_recovers_legacy_cache_without_media_or_model(self):
        short = "https://b23.tv/legacyAI"
        job = self.cached_job(url=short, key=False)
        req = self.request()
        with patch.object(
            self.plugin, "_resolve_quoted_ref", AsyncMock(return_value=VideoRef(contract.BV))
        ) as resolve:
            await self.plugin.attach_video_context(self.event(), req)
        resolve.assert_awaited_once_with(short)
        self.assertEqual(self.card(req)["reading_state"], "content_ready")
        self.assertEqual(self.plugin.store.job(job["id"])["video_key"], self.info.key)
        self.plugin.reader.submit.assert_not_called()
        self.context.llm_generate.assert_not_awaited()
        self.context.stt.get_text.assert_not_awaited()

    async def test_visible_qq_title_completes_only_this_user_turn_without_authorizing_read(self):
        self.cached_job(identity="700")
        event = self.event("799", title="[QQ小程序]炮轰AI科普乱象！萌趣科普才是王道")
        req = self.request("原始提问与引用：[Empty Text]")
        before_event = event.message_str
        await self.plugin.attach_video_context(event, req)
        self.assertIn("炮轰AI科普乱象", self.card(req)["title"])
        self.assertEqual(self.card(req)["reading_state"], "metadata_only")
        self.assertEqual(req.prompt, "原始提问与引用：[Empty Text]")
        self.assertEqual(event.message_str, before_event)
        self.assertTrue(all(part.temp for part in req.extra_user_content_parts))
        self.assertNotIn("AI科普专属全文证据", self.text(req))
        self.assertIn("识别标题不需要读完视频", self.text(req))
        self.plugin.reader.submit.assert_not_called()
        self.assertEqual(event.sent, [])
        self.context.send_message.assert_not_awaited()

    async def test_known_title_pending_keeps_identity_separate_from_missing_body(self):
        job = self.plugin.store.create_job(contract.BV, contract.GROUP_A, "111")
        self.plugin.store.remember_message_job(contract.GROUP_A, "701", job["id"])
        req = self.request()
        await self.plugin.attach_video_context(self.event(title="[QQ小程序]AI视频标题"), req)
        self.assertIn("AI视频标题", self.card(req)["title"])
        self.assertEqual(self.card(req)["reading_state"], "metadata_only")
        self.assertIn("直接说明该标题", self.text(req))
        self.assertIn("截至本轮请求尚未提供完整内容资料", self.text(req))
        self.assertNotIn("暂时无法确认用户引用的原消息内容", self.text(req))
        self.plugin.reader.submit.assert_not_called()

    async def test_unverified_visible_url_cannot_borrow_foreign_conversation_material(self):
        self.cached_job(umo=contract.GROUP_B, identity="799")
        req = self.request()
        event = self.event("799", title="[QQ小程序]AI科普乱象", url=self.info.url)
        with patch.object(self.plugin, "_resolve_quoted_ref", AsyncMock()) as resolve:
            await self.plugin.attach_video_context(event, req)
        self.assertEqual(self.card(req)["reading_state"], "metadata_only")
        self.assertNotIn("AI科普专属全文证据", self.text(req))
        self.plugin.reader.submit.assert_not_called()
        resolve.assert_not_awaited()

    async def test_unverified_visible_full_link_reuses_only_existing_local_material(self):
        self.cached_job(identity="700")
        event = self.event("799", title="[QQ小程序]同一个AI视频", url=self.info.url)
        req = self.request()
        with patch.object(self.plugin, "_resolve_quoted_ref", AsyncMock()) as resolve:
            await self.plugin.attach_video_context(event, req)
        self.assertEqual(self.card(req)["reading_state"], "content_ready")
        self.assertIn("AI科普专属全文证据", self.text(req))
        self.plugin.reader.submit.assert_not_called()
        resolve.assert_not_awaited()
        self.assertIsNone(self.plugin.store.message_job(contract.GROUP_A, "799", 3600))

    async def test_unverified_visible_link_to_private_chat_cache_remains_metadata_only(self):
        self.cached_job(umo="qq:FriendMessage:222", identity="700")
        event = self.event("799", title="[QQ小程序]同一个AI视频", url=self.info.url)
        req = self.request()
        with patch.object(self.plugin, "_resolve_quoted_ref", AsyncMock()) as resolve:
            await self.plugin.attach_video_context(event, req)
        self.assertEqual(self.card(req)["reading_state"], "metadata_only")
        self.assertNotIn("AI科普专属全文证据", self.text(req))
        self.plugin.reader.submit.assert_not_called()
        resolve.assert_not_awaited()

    async def test_verified_ordinary_quote_clears_stale_embedded_card_url(self):
        self.cached_job(identity="700")
        event = self.event(
            "799",
            title="[QQ小程序]过期的嵌入卡片",
            url=self.info.url,
            question="你觉得这个视频怎么样？",
        )
        quote = {
            "message_id": "799",
            "verified": True,
            "has_content": True,
            "video_hint": False,
            "candidates": [],
            "metadata": {"title": "普通文字", "url": "", "description": ""},
        }
        req = self.request()
        with (
            patch.object(contract.MAIN, "resolve_quote", AsyncMock(return_value=quote)),
            patch.object(self.plugin, "_resolve_quoted_ref", AsyncMock()) as resolve,
        ):
            await self.plugin.attach_video_context(event, req)
        self.assertEqual(req.extra_user_content_parts, [])
        self.plugin.reader.submit.assert_not_called()
        resolve.assert_not_awaited()

    async def test_same_bv_other_page_never_uses_first_page_evidence(self):
        self.cached_job(identity="700")
        target = f"{contract.BV}?p=2"
        pending = self.plugin.store.create_job(target, contract.GROUP_A, "111")
        self.plugin.store.remember_message_job(contract.GROUP_A, "701", pending["id"])
        req = self.request()
        await self.plugin.attach_video_context(self.event(title="第二P"), req)
        self.assertEqual(self.card(req)["reading_state"], "metadata_only")
        self.assertNotIn("AI科普专属全文证据", self.text(req))
        self.plugin.reader.submit.assert_not_called()

    async def test_incomplete_cached_transcript_never_claims_content_ready(self):
        self.cached_job(status="running", complete=False)
        req = self.request()
        await self.plugin.attach_video_context(self.event(title="AI视频"), req)
        self.assertEqual(self.card(req)["reading_state"], "metadata_only")
        self.assertNotIn("AI科普专属全文证据", self.text(req))
        self.plugin.reader.submit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
