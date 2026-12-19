"""Scope-isolated memory and AstrBot retrieval contracts without network access."""

import asyncio
import json
import logging
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader import memory
from astrbot_plugin_bili_reader.models import ReaderError, Segment, Transcript, VideoInfo

A = "qq:GroupMessage:101"
B = "qq:GroupMessage:202"
ADMIN = "@library"


def info(number=1, *, page=1, title="实验课"):
    return VideoInfo(
        f"BV1xx411c7m{number}",
        10,
        number * 100 + page,
        page,
        title,
        "实验室",
        1600,
        pages=4,
        part_title="基础",
    )


def transcript(text="潮汐受月球引力作用", at=12.45):
    return Transcript("subtitle_manual", "zh", [Segment(at, at + 6, text)])


def vec(text):
    return [1, 0] if "潮汐" in text or "海水" in text else [0, 1]


class MemoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.settings = {
            "enabled": True,
            "memory_enabled": True,
            "memory_days": 90,
            "embedding_provider_id": "",
            "rerank_provider_id": "",
        }
        self.embed = SimpleNamespace(
            model="v1",
            meta=lambda: SimpleNamespace(id="embed", model=self.embed.model),
            provider_config={
                "embedding_api_key": "NEVER_STORE_THIS",
                "embedding_api_base": "https://not-a-real-gateway.invalid/key",
            },
            get_dim=lambda: 2,
            get_embeddings=AsyncMock(side_effect=lambda texts: [vec(s) for s in texts]),
            get_embedding=AsyncMock(side_effect=vec),
        )
        self.rank = SimpleNamespace(
            meta=lambda: SimpleNamespace(id="rank", model="r1"),
            rerank=AsyncMock(
                return_value=[
                    SimpleNamespace(index=0, relevance_score=0.05),
                    SimpleNamespace(index=1, relevance_score=0.99),
                ]
            ),
        )
        self.context = SimpleNamespace(
            get_all_embedding_providers=lambda: [self.embed],
            provider_manager=SimpleNamespace(rerank_provider_insts=[self.rank]),
        )
        self.usage = Mock()
        self.logger = Mock(spec=logging.Logger)
        self.service = self.open()

    def open(self):
        return memory.MemoryService(
            self.root, self.context, lambda: dict(self.settings), self.logger, on_usage=self.usage
        )

    async def asyncTearDown(self):
        await self.service.close()
        self.tmp.cleanup()

    async def test_lexical_chinese_time_and_scope_survive_reload(self):
        await self.service.remember(A, info(page=2), transcript(), "看图认为出现了熊猫。")
        await self.service.remember(B, info(), transcript("潮汐里的私有内容"))
        await self.service.remember(ADMIN, info(), transcript("潮汐里的管理资料"))
        await self.service.close()
        self.service = self.open()
        result = await self.service.query(A, "之前看过的潮汐视频讲了什么？")
        self.assertEqual(result["mode"], "lexical")
        self.assertEqual(len(result["items"]), 1)
        row = result["items"][0]
        self.assertEqual(row["text"], "潮汐受月球引力作用")
        self.assertEqual((row["key"], row["start"], row["end"]), (info(page=2).key, 12.45, 18.45))
        self.assertEqual(row["url"], info(page=2).url)
        self.assertNotIn("私有内容", json.dumps(result, ensure_ascii=False))
        self.assertEqual((await self.service.query(A, "熊猫"))["items"], [])
        self.assertEqual((await self.service.stats())["videos"], 3)
        self.usage.assert_not_called()
        self.embed.get_embeddings.assert_not_awaited()
        self.rank.rerank.assert_not_awaited()

    async def test_bm25_frequency_normalization_and_part_isolation(self):
        await self.service.remember(A, info(page=1), transcript("ＰｙＴｈｏｎ 和 Python，潮汐潮汐"))
        await self.service.remember(A, info(page=2), transcript("python，潮汐" + "海浪" * 100))
        result = await self.service.query(A, "PYTHON")
        self.assertEqual([row["page"] for row in result["items"]], [1, 2])
        result = await self.service.query(A, "潮汐", limit=1)
        self.assertEqual([row["page"] for row in result["items"]], [1])
        self.assertEqual((await self.service.query(A, "浪"))["items"][0]["page"], 2)
        self.assertFalse((await self.service.query(A, "py"))["items"])
        self.assertEqual((await self.service.query(A, info().bvid.lower()))["items"][0]["page"], 1)

    async def test_vector_semantic_hit_and_hybrid_fusion(self):
        self.settings["embedding_provider_id"] = "embed"
        await self.service.remember(A, info(), transcript("潮汐与月球引力"))
        await self.service.remember(A, info(2), transcript("地球公转轨道"))
        semantic = await self.service.query(A, "为何海水会涨落")
        self.assertEqual(semantic["mode"], "vector")
        self.assertEqual([row["bvid"] for row in semantic["items"]], [info().bvid])
        result = await self.service.query(A, "地球与潮汐")
        self.assertEqual(result["mode"], "hybrid")
        self.assertGreater(result["items"][0]["score"], result["items"][1]["score"])
        self.assertEqual(result["items"][0]["bvid"], info().bvid)
        self.assertEqual(self.usage.call_count, 4)
        self.assertEqual(self.usage.call_args.args, ("embedding", "embed", None))
        self.assertEqual((await self.service.stats(A))["embedded"], 2)
        self.assertNotIn("NEVER_STORE_THIS", str(self.service.path.read_bytes()))
        self.assertNotIn("not-a-real-gateway", str(self.service.path.read_bytes()))
        self.assertNotIn("为何海水会涨落".encode(), self.service.path.read_bytes())

    async def test_rerank_uses_only_candidates_in_selected_scope(self):
        self.settings["rerank_provider_id"] = "rank"
        await self.service.remember(A, info(2), transcript("潮汐中的例子较少"))
        await self.service.remember(A, info(), transcript("潮汐潮汐"))
        await self.service.remember(ADMIN, info(3), transcript("潮汐私人课堂"))
        result = await self.service.query(A, "潮汐")
        self.assertTrue(result["reranked"])
        self.assertEqual(result["items"][0]["bvid"], info(2).bvid)
        self.assertEqual(result["items"][0]["score"], 0.99)
        query, docs = self.rank.rerank.await_args.args
        self.assertEqual(query, "潮汐")
        self.assertEqual(len(docs), 2)
        self.assertNotIn("私人", " ".join(docs))
        self.assertNotIn(A, str(self.rank.rerank.await_args))
        self.assertEqual(self.usage.call_args.args, ("rerank", "rank", None))
        self.settings["embedding_provider_id"] = "embed"
        self.assertFalse((await self.service.query(B, "潮汐"))["items"])
        self.embed.get_embedding.assert_not_awaited()
        self.rank.rerank.assert_awaited_once()

    async def test_bad_rerank_outputs_never_index_outside_candidates(self):
        self.settings["rerank_provider_id"] = "rank"
        for n in (1, 2):
            await self.service.remember(A, info(n), transcript())
        row = SimpleNamespace(index=0, relevance_score=1)
        for invalid in (
            [],
            [row, row],
            [SimpleNamespace(index=-1, relevance_score=0)],
            [SimpleNamespace(index=True, relevance_score=0.5)],
            [SimpleNamespace(index=0, relevance_score=float("nan"))],
        ):
            self.rank.rerank.return_value = invalid
            result = await self.service.query(A, "潮汐")
            self.assertFalse(result["reranked"])
            self.assertEqual(len(result["items"]), 2)
            self.assertTrue(result["warning"])
        self.rank.rerank.side_effect = RuntimeError("secret-key-123")
        result = await self.service.query(A, "潮汐")
        self.assertFalse(result["reranked"])
        self.assertNotIn("secret-key-123", str(result) + str(self.logger.mock_calls))

    async def test_no_duplicate_cost_and_changing_evidence_invalidates(self):
        self.settings["embedding_provider_id"] = "embed"
        await self.service.remember(A, info(), transcript())
        await self.service.remember(A, info(), transcript(), "新视觉笔记")
        await self.service.close()
        self.service = self.open()
        await self.service.remember(A, info(), transcript())
        self.embed.get_embeddings.assert_awaited_once()
        await self.service.remember(A, info(), transcript("河流弯曲"))
        self.assertEqual(self.embed.get_embeddings.await_count, 2)
        self.assertFalse((await self.service.query(A, "潮汐"))["items"])
        self.assertEqual((await self.service.stats())["videos"], 1)

    async def test_profile_and_dimension_changes_need_new_vectors(self):
        self.settings["embedding_provider_id"] = "embed"
        await self.service.remember(A, info(), transcript())
        self.embed.model = "v2"
        self.assertEqual((await self.service.stats(A))["embedded"], 0)
        self.assertEqual((await self.service.list_videos(A))["items"][0]["embedded"], 0)
        result = await self.service.query(A, "潮汐")
        self.assertEqual(result["mode"], "lexical")
        self.assertTrue(result["warning"])
        self.embed.get_embedding.assert_not_awaited()
        self.assertEqual((await self.service.reindex(A))["embedded"], 1)
        self.assertEqual((await self.service.query(A, "潮汐"))["mode"], "hybrid")
        self.embed.get_dim = lambda: 3
        self.assertEqual((await self.service.stats(A))["embedded"], 0)
        self.assertEqual((await self.service.reindex(A))["embedded"], 0)
        self.embed.get_embeddings.side_effect = lambda texts: [[1, 0, 0] for _ in texts]
        self.embed.get_embedding.side_effect = lambda _: [1, 0, 0]
        self.assertEqual((await self.service.reindex(A))["embedded"], 1)
        self.assertEqual((await self.service.query(A, "潮汐"))["mode"], "hybrid")
        self.assertEqual((await self.service.reindex(A))["videos"], 0)

    async def test_undeclared_dimension_mismatch_can_be_repaired(self):
        self.embed.get_dim = lambda: 0
        self.settings["embedding_provider_id"] = "embed"
        await self.service.remember(A, info(), transcript())
        self.embed.get_embedding.side_effect = lambda _: [1, 0, 0]
        result = await self.service.query(A, "潮汐")
        self.assertEqual(result["mode"], "lexical")
        self.assertTrue(result["warning"])
        self.embed.get_embeddings.side_effect = lambda texts: [[1, 0, 0] for _ in texts]
        self.assertEqual((await self.service.reindex(A))["embedded"], 1)
        self.assertEqual((await self.service.query(A, "海水"))["mode"], "vector")

    async def test_model_error_and_missing_or_malformed_vectors_preserve_lexical(self):
        self.settings["embedding_provider_id"] = "missing"
        result = await self.service.remember(A, info(), transcript())
        self.assertIn("服务不可用", result["warning"])
        self.settings["embedding_provider_id"] = "embed"
        self.embed.get_embeddings.side_effect = RuntimeError("KEY-ERROR")
        result = await self.service.remember(A, info(), transcript())
        self.assertNotIn("KEY-ERROR", str(result) + str(self.logger.mock_calls))
        self.embed.get_embeddings.side_effect = None
        for invalid in (
            [],
            [[1]],
            [[0, 0]],
            [[1, True]],
            [[1, float("inf")]],
            [[1, float("nan")]],
            [[0] * 4097],
        ):
            self.embed.get_embeddings.return_value = invalid
            result = await self.service.reindex(A)
            self.assertTrue(result["warning"])
            self.assertEqual(result["embedded"], 0)
        result = await self.service.query(A, "潮汐")
        self.assertEqual(result["mode"], "lexical")
        self.assertEqual(len(result["items"]), 1)
        self.embed.get_embeddings.return_value = [[1, 0]]
        self.assertEqual((await self.service.reindex(A))["embedded"], 1)
        self.embed.get_embedding.side_effect = TimeoutError()
        result = await self.service.query(A, "潮汐")
        self.assertEqual(result["mode"], "lexical")
        self.assertTrue(result["warning"])

    async def test_batch_bound_sampling_timestamps_and_atomic_failure(self):
        self.settings["embedding_provider_id"] = "embed"
        segments = [Segment(i * 30, i * 30 + 25, f"潮汐 {i} " + "页" * 472) for i in range(45)]
        sample = Transcript("astrbot_stt", "zh", segments)
        self.embed.get_embeddings.side_effect = [[[1, 0]] * 8, TimeoutError()]
        result = await self.service.remember(A, info(), sample)
        self.assertEqual((result["chunks"], result["embedded"]), (24, 0))
        self.embed.get_embeddings.reset_mock()
        self.embed.get_embeddings.side_effect = lambda texts: [vec(text) for text in texts]
        self.assertEqual((await self.service.reindex(A))["embedded"], 24)
        calls = self.embed.get_embeddings.await_args_list
        self.assertEqual([len(c.args[0]) for c in calls], [8, 8, 8])
        self.assertIn("潮汐 0 ", calls[0].args[0][0])
        self.assertIn("潮汐 44 ", calls[-1].args[0][-1])
        self.settings["rerank_provider_id"] = "rank"
        result = await self.service.query(A, "潮汐")
        self.assertLessEqual(len(self.rank.rerank.await_args.args[1]), 12)
        self.assertLessEqual(len(result["items"]), 5)
        self.assertTrue(all(len(item["text"]) <= 480 for item in result["items"]))

    async def test_long_speech_clip_retains_true_interval_and_terms_near_split(self):
        text = "甲" * 239 + "光合作用" + "乙" * 238
        sample = Transcript("astrbot_stt", "zh", [Segment(50.1, 200.2, text)])
        await self.service.remember(A, info(), sample)
        result = await self.service.query(A, "光合作用")
        self.assertTrue(result["items"])
        for row in result["items"]:
            self.assertIn("光合作用", row["text"])
            self.assertEqual((row["start"], row["end"]), (50.1, 200.2))
            self.assertLessEqual(len(row["text"]), 480)

    async def test_model_rebuild_preserves_age_and_paginates_pending_videos(self):
        for n in range(1, 7):
            await self.service.remember(A, info(n), transcript())
        before = await self.service.list_videos(A)
        page = await self.service.list_videos(A, 2, 3)
        self.assertEqual(page["items"], before["items"][3:])
        self.settings["embedding_provider_id"] = "embed"
        self.assertEqual((await self.service.reindex(A))["videos"], 5)
        self.assertEqual((await self.service.reindex(A))["videos"], 1)
        self.assertEqual((await self.service.reindex(A))["videos"], 0)
        after = await self.service.list_videos(A)
        self.assertEqual(
            [r["updated_at"] for r in before["items"]], [r["updated_at"] for r in after["items"]]
        )
        self.assertTrue(await self.service.contains(A, info(1).key))
        self.assertFalse(await self.service.contains(B, info(1).key))
        with closing(sqlite3.connect(self.service.path)) as db:
            with db:
                db.execute(
                    "UPDATE videos SET updated_at=? WHERE scope=?", (time.time() - 91 * 86400, A)
                )
        self.assertEqual((await self.service.stats(A))["videos"], 0)
        self.assertFalse(await self.service.contains(A, info(1).key))
        with closing(sqlite3.connect(self.service.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM passages").fetchone()[0], 0)

    async def test_scoped_and_global_caps_and_forgetting_while_disabled(self):
        with patch.object(memory, "_MAX_PER_SCOPE", 2), patch.object(memory, "_MAX_VIDEOS", 3):
            for n in range(1, 4):
                await self.service.remember(A, info(n), transcript())
            self.assertFalse(await self.service.contains(A, info(1).key))
            await self.service.remember(B, info(3), transcript())
            await self.service.remember(ADMIN, info(4), transcript())
        self.settings["memory_enabled"] = False
        self.assertEqual((await self.service.stats())["videos"], 3)
        self.assertEqual((await self.service.stats(A))["videos"], 1)
        self.assertEqual((await self.service.forget(None, info(3).key))["deleted"], 2)
        self.assertEqual((await self.service.forget())["deleted"], 1)
        self.assertEqual((await self.service.stats())["videos"], 0)
        with self.assertRaises(ReaderError):
            await self.service.query(A, "潮汐")

    async def test_invalid_input_and_incomplete_or_visual_notes_not_indexed(self):
        for scope in (None, "", " ", "*", "x" * 513):
            with self.assertRaises(ValueError):
                await self.service.query(scope, "潮汐")
        for query in (None, True, "", " ", "字" * 201):
            with self.assertRaises(ValueError):
                await self.service.query(A, query)
        for key in (False, "", " " * 3, "x" * 129):
            with self.assertRaises(ValueError):
                await self.service.forget(A, key)
        for sample in (
            Transcript("subtitle", "zh", []),
            Transcript("asr", "zh", [Segment(0, 6, "片段")], complete=False),
            Transcript("visual_sample", "zh", [Segment(0, 5, "一张图")]),
            transcript(at=float("nan")),
            transcript(at=-10),
        ):
            with self.assertRaises(ReaderError):
                await self.service.remember(A, info(), sample, "摘要中有可用文字")
        self.assertEqual((await self.service.stats())["videos"], 0)

    async def test_delete_during_provider_call_invalidates_pending_write(self):
        self.settings["embedding_provider_id"] = "embed"
        started = asyncio.Event()

        async def wait_for_cancel(*args):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return [[1, 0]]

        self.embed.get_embeddings.side_effect = wait_for_cancel
        task = asyncio.create_task(self.service.remember(A, info(), transcript()))
        await asyncio.wait_for(started.wait(), 2)
        self.assertTrue(self.service.busy)
        await self.service.forget(A, info().key)
        with self.assertRaises(ReaderError):
            await task
        self.assertEqual((await self.service.stats())["videos"], 0)
        self.assertFalse(self.service.busy)

    async def test_delete_during_rerank_stops_response_and_preserves_other_scope(self):
        self.settings["rerank_provider_id"] = "rank"
        for scope in (A, B):
            for n in (1, 2):
                await self.service.remember(scope, info(n), transcript())
        started = asyncio.Event()

        async def block(*args, **kwargs):
            started.set()
            await asyncio.Future()

        self.rank.rerank.side_effect = block
        task = asyncio.create_task(self.service.query(A, "潮汐"))
        await asyncio.wait_for(started.wait(), 2)
        self.assertEqual((await self.service.forget(A))["deleted"], 2)
        with self.assertRaises(ReaderError):
            await task
        self.assertFalse(self.service.busy)
        self.assertEqual((await self.service.stats(B))["videos"], 2)
