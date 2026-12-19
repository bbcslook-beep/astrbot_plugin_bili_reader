"""Local library contracts with real SQLite and a deterministic model stub."""

import asyncio
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.library_service import LibraryService
from astrbot_plugin_bili_reader.models import ReaderError, Segment, Transcript, VideoInfo
from astrbot_plugin_bili_reader.storage import Store


class LibraryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root)
        self.model = AsyncMock(return_value="按原文回答 [00:30]")
        self.api = LibraryService(self.store, self.model)
        self.a = VideoInfo("BV1xx411c7mD", 170001, 100, 1, "Vue 教程", "前端小张", 65, 2, "入门")
        self.b = VideoInfo("BV1xx411c7mE", 170002, 101, 2, "后端教程", "教师乙", 80, 2, "进阶")
        self.text = Transcript(
            "subtitle_manual",
            "zh",
            [
                Segment(0.002, 30.18, "你好，第一部分"),
                Segment(30.181, 65, "源码位置 100%_可查"),
            ],
        )
        self.store.cache(self.a, self.text, "前端笔记")
        self.store.cache(self.b, Transcript("stt", "zh", [Segment(0, 80, "后端原理")]), "后端笔记")

    async def asyncTearDown(self):
        await self.api.close()
        self.store.close()
        self.tmp.cleanup()

    async def send(self, action="detail", **kwargs):
        return await self.api.handle({"key": self.a.key, "action": action, **kwargs})

    async def test_search_by_bv_title_uploader_part_or_literal_text_and_page(self):
        for query in ("vue", self.a.bvid.lower(), "小张", "入门", "码位置", "%_"):
            with self.subTest(query=query):
                result = await self.send("list", query=query)
                self.assertEqual(result["total"], 1)
                item = result["items"][0]
                self.assertEqual(item["key"], self.a.key)
                self.assertNotIn("segments", item)
                self.assertIn("源码位置", item["snippet"])
                self.assertEqual(item["segment_count"], 2)
        first = await self.send("list", query="教程", page_size=1)
        second = await self.send("list", query="教程", page_size=1, page=2)
        self.assertEqual(first["total"], 2)
        self.assertNotEqual(first["items"][0]["key"], second["items"][0]["key"])
        self.assertEqual((await self.send("list", query="segments"))["total"], 0)
        self.model.assert_not_awaited()

    async def test_detail_star_refresh_and_expiry(self):
        detail = (await self.send())["item"]
        self.assertEqual(detail["segments"][1]["start"], 30.181)
        self.assertEqual(detail["summary"], "前端笔记")
        marked = await self.send("star", starred=True)
        self.assertEqual(marked["item"]["updated_at"], detail["updated_at"])
        self.store.cache(self.a, self.text, "新笔记")
        catalog = await self.send("list", starred=True)
        self.assertEqual((catalog["total"], catalog["starred_count"]), (1, 1))
        self.assertTrue(catalog["items"][0]["starred"])
        with self.store.db:
            self.store.db.execute("UPDATE videos SET updated_at=0 WHERE key=?", (self.a.key,))
        self.assertEqual((await self.send("list", starred=True))["total"], 0)
        with self.assertRaises(ReaderError):
            await self.send("export", format="srt")
        self.model.assert_not_awaited()

    async def test_outline_timestamp_anchoring_reuse_and_changed_text_invalidation(self):
        self.model.return_value = json.dumps(
            {
                "chapters": [
                    {"id": 1, "title": "起点", "points": ["要点一"]},
                    {"id": 2, "title": "源码", "points": ["要点二"]},
                ]
            },
            ensure_ascii=False,
        )
        for _ in range(2):
            item = (await self.send("outline"))["item"]
            self.assertIn("00:30  源码", item["outline"])
            self.assertTrue(item["has_outline"])
        self.model.assert_awaited_once()
        self.assertEqual(self.model.await_args.args[1:], ("", "library_outline"))
        self.text.segments.append(Segment(65, 66, "新增证据"))
        self.store.cache(self.a, self.text, "新笔记")
        self.assertFalse((await self.send())["item"]["has_outline"])

    async def test_hallucinated_outline_index_is_rejected(self):
        self.model.return_value = '{"chapters":[{"id":999,"title":"错误","points":["错误"]}]}'
        with self.assertRaises(ReaderError):
            await self.send("outline")
        self.assertFalse((await self.send())["item"]["has_outline"])

    async def test_question_and_comparison_only_use_selected_material(self):
        reply = await self.send("ask", question="30 秒说什么")
        self.assertIn("按原文", reply["answer"])
        prompt, origin, stage = self.model.await_args.args
        self.assertEqual((origin, stage), ("", "library_ask"))
        self.assertIn("源码位置", prompt)
        self.assertNotIn("后端原理", prompt)
        await self.send("compare", other_key=self.b.key)
        prompt = self.model.await_args.args[0]
        self.assertIn("后端原理", prompt)
        self.assertIn("源码位置", prompt)
        self.assertLess(prompt.index("后端原理"), prompt.index("源码位置"))
        self.assertEqual(self.store.jobs(), [])
        self.assertEqual((await self.send())["item"]["summary"], "前端笔记")

    async def test_export_time_precision_and_part_links(self):
        srt = await self.send("export", format="srt")
        self.assertEqual(srt["filename"], f"{self.a.bvid}-P1.srt")
        self.assertIn("00:00:00,002 --> 00:00:30,180", srt["content"])
        self.assertIn("\n\n2\n00:00:30,181 --> 00:01:05,000", srt["content"])
        md = await self.send("export", format="md", key=self.b.key)
        self.assertIn(self.b.url + "&t=0", md["content"])
        self.assertIn("后端笔记", md["content"])
        self.model.assert_not_awaited()

    async def test_delete_keeps_unrelated_video_and_history_but_blocks_old_alias(self):
        job = self.store.create_job(self.a.url, "room", "person")
        self.store.update_job(job["id"], status="completed", video_key=self.a.key, result="历史")
        self.store.remember_message_job("room", "1", job["id"])
        self.store.bind_context("room", "person", self.a.key)
        self.assertTrue((await self.send("delete"))["ok"])
        self.assertEqual(self.store.job(job["id"])["result"], "历史")
        self.assertIsNone(self.store.message_job("room", "1", 60))
        self.assertIsNone(self.store.get_context("room", "person", 60))
        self.assertEqual((await self.send("list"))["total"], 1)
        self.store.cache(self.a, self.text, "其他账号或会话")
        self.assertIsNone(self.store.find_video_material("room", self.a.bvid, 60))

    async def test_only_complete_fresh_evidence_and_reject_invalid_inputs(self):
        self.text.complete = False
        self.store.cache(self.a, self.text, "不完整资料")
        self.assertEqual((await self.send("list"))["total"], 1)
        with self.assertRaises(ReaderError):
            await self.send("ask", question="评价一下")
        for body in (
            {"action": "list", "page": True},
            {"action": "list", "query": "长" * 201},
            {"action": "list", "page_size": 501},
            {"action": "list", "starred": "1"},
            {"action": "star", "starred": 1},
            {"action": "ask", "question": " "},
            {"action": "compare", "other_key": self.b.key},
            {"action": "export", "format": "exe"},
        ):
            with self.assertRaises(ValueError):
                await self.api.handle({"key": self.b.key, **body})
        self.model.assert_not_awaited()

    async def test_cancel_and_reset_prevent_stale_model_commit(self):
        started = asyncio.Event()

        async def wait(*args):
            started.set()
            await asyncio.Event().wait()

        self.model.side_effect = wait
        handle = asyncio.create_task(self.send("outline"))
        await asyncio.wait_for(started.wait(), 2)
        self.assertTrue(self.api.busy)
        with self.assertRaises(ReaderError):
            await self.send("ask", question="排队吗")
        await self.api.cancel_all()
        with self.assertRaises(ReaderError):
            await handle
        self.assertFalse(self.api.busy)

        async def clear(*args):
            self.store.clear_cache()
            return "旧账号内容"

        self.model.side_effect = clear
        with self.assertRaises(ReaderError):
            await self.send("ask", question="重置前的一条问题")
        self.assertEqual((await self.send("list"))["total"], 0)

    async def test_model_deadline_and_disabled_service(self):
        self.model.side_effect = TimeoutError
        with self.assertRaises(ReaderError) as error:
            await self.send("ask", question="内容")
        self.assertEqual(error.exception.code, "timeout")
        self.store.save_settings({"enabled": False})
        with self.assertRaises(ReaderError):
            await self.send("outline")
        self.model.assert_awaited_once()

    async def test_old_cache_migration_is_idempotent_and_alias_misses_are_indexed(self):
        legacy = self.root / "legacy"
        legacy.mkdir()
        db = sqlite3.connect(legacy / "reader.sqlite3")
        db.execute(
            "CREATE TABLE videos (key TEXT PRIMARY KEY,info TEXT,transcript TEXT,summary TEXT,updated_at REAL)"
        )
        db.execute(
            "INSERT INTO videos VALUES (?,?,?,?,?)",
            (
                self.a.key,
                json.dumps(self.a.to_dict()),
                json.dumps(self.text.to_dict()),
                "旧版笔记",
                time.time(),
            ),
        )
        db.execute("CREATE TABLE video_reads (umo TEXT,sender TEXT,job_id TEXT,shared_at REAL)")
        db.execute("INSERT INTO video_reads VALUES (?,?,?,?)", ("qq", "u", "missing", time.time()))
        db.commit()
        db.close()
        for _ in range(2):
            migrated = Store(legacy)
            try:
                self.assertEqual(
                    migrated.latest_background_job("qq", "u", 60)["status"], "unavailable"
                )
                result = await LibraryService(migrated, self.model).handle(
                    {"action": "list", "query": "源码位置"}
                )
                self.assertEqual(result["total"], 1)
                with patch.object(Transcript, "from_dict", side_effect=AssertionError()):
                    self.assertIsNone(migrated.find_video_material("qq", self.b.bvid, 60))
            finally:
                migrated.close()


if __name__ == "__main__":
    unittest.main()
