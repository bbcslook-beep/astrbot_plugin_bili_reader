"""Provider counters, scoped media observations and retention, offline."""

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.usage import UsageStore, tag_video, tokens, usage_scope


class UsageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.logger = Mock()
        self.store = UsageStore(self.root, self.logger)
        self.addCleanup(lambda: self.store.close())

    def test_counter_formats_and_missing_numbers(self):
        self.assertEqual(tokens(SimpleNamespace(input=13, input_cached=4, output=5)), (13, 5, 18))
        self.assertEqual(tokens({"input_other": 9, "input_cached": 4, "output": 5}), (13, 5, 18))
        self.assertEqual(tokens({"prompt_tokens": 0, "completion_tokens": 0}), (0, 0, 0))
        self.assertEqual(tokens({"input_tokens": 12, "output_tokens": 3}), (12, 3, 15))
        self.assertEqual(
            tokens(
                SimpleNamespace(
                    prompt_token_count=30, candidates_token_count=12, total_token_count=50
                )
            ),
            (30, 12, 50),
        )
        for row in (None, {}, {"input": True, "output": -1, "total": 10**15}, {"input": "10"}):
            self.assertEqual(tokens(row), (None, None, None))

    async def test_scopes_cannot_leak_across_tasks_or_overrides(self):
        async def work(i):
            with usage_scope(job_id=str(i)):
                tag_video(SimpleNamespace(bvid="BVexample", page=i, title=f"标题{i}"))
                await asyncio.sleep(0)
                self.store.record(
                    "map", "model", {"input": i, "output": 2, "prompt": "confidential"}
                )
                self.store.record("vision", "model", {"total": 42}, bvid="BVother", page=i)
            self.store.record("stt")

        await asyncio.gather(*(work(i) for i in range(1, 6)))
        report = self.store.report()
        self.assertEqual(len(report["videos"]), 10)
        self.assertEqual(report["stats"]["model_calls"], 10)
        self.assertEqual(report["stats"]["stt_calls"], 5)
        self.assertEqual(report["stats"]["total"], 235)
        self.assertNotIn("confidential", str(report))
        for row in report["recent"]:
            if row["kind"] == "map":
                self.assertEqual(row["title"], "标题" + row["job_id"])
                self.assertEqual(row["page"], row["prompt"])
            else:
                self.assertEqual((row["job_id"], row["title"]), ("", ""))
                if row["kind"] == "stt":
                    self.assertFalse(row["bvid"])

    def test_time_windows_survive_restart_and_expire(self):
        for i in [0, 2, 10, 34]:
            self.store.record("stt", "local", media_bytes=200)
            with self.store.db:
                self.store.db.execute(
                    "UPDATE records SET ts=? WHERE id=(SELECT max(id) FROM records)",
                    (time.time() - i * 86400,),
                )
        self.store.close()
        self.store = UsageStore(self.root, self.logger)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM records").fetchone()[0], 3)
        for days, count in ((1, 1), (7, 2), (30, 3)):
            stats = self.store.report(days)["stats"]
            self.assertEqual((stats["events"], stats["media_bytes"]), (count, count * 200))
            self.assertIsNone(stats["total"])

    def test_clear_requires_valid_parameters_and_reports_empty(self):
        self.store.record("vision_direct", frames=9, images=3, media_bytes=987)
        for days, clear in [(True, True), (2, True), (7, 1), (7, "false")]:
            with self.assertRaises(ValueError):
                self.store.report(days, clear=clear)
        s = self.store.report()["stats"]
        self.assertEqual((s["events"], s["model_calls"], s["frames"], s["images"]), (1, 0, 9, 3))
        self.assertEqual(self.store.report(30, clear=True)["stats"]["events"], 0)
        self.assertEqual(self.store.report()["providers"], [])

    def test_grouping_recent_caps_and_nonfinite_media(self):
        for i in range(130):
            self.store.record(
                "native_video" if i % 2 else "map",
                "model",
                {"total": i},
                bvid="BVexample",
                page=1,
                elapsed=0.25,
                seconds=float("nan"),
                media_bytes=-1,
            )
        report = self.store.report()
        self.assertEqual([r["events"] for r in report["providers"]], [65, 65])
        self.assertEqual(len(report["recent"]), 100)
        self.assertEqual(report["recent"][0]["total"], 129)
        (video,) = report["videos"]
        self.assertEqual(
            (video["events"], video["elapsed"], video["seconds"], video["media_bytes"]),
            (130, 32.5, 0, 0),
        )
        self.logger.warning.assert_not_called()
