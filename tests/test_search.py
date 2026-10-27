"""Offline checks against the real search client contract and bounded results."""

from __future__ import annotations

import inspect
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bilibili_api import search

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.bilibili_client import BilibiliClient
from astrbot_plugin_bili_reader.models import ReaderError

NOW = 1_800_000_000


def row(index, *, age=3600, **fields):
    return {
        "bvid": f"BV{index:010d}",
        "title": "标题",
        "author": "作者",
        "pubdate": NOW - age,
        "duration": "02:30",
        "description": "说明",
        **fields,
    }


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.client = BilibiliClient(Path(self.temporary.name))
        await self.client.start()
        self.clock = patch("astrbot_plugin_bili_reader.bilibili_client.time.time", return_value=NOW)
        self.clock.start()

    async def asyncTearDown(self):
        self.clock.stop()
        await self.client.close()
        self.temporary.cleanup()

    def api(self, **kwargs):
        return patch(
            "astrbot_plugin_bili_reader.bilibili_client.search.search_by_type", AsyncMock(**kwargs)
        )

    async def test_actual_library_parameters_and_plain_metadata(self):
        raw = row(
            1,
            title='<em class="keyword">测试</em> &amp; &lt;b&gt;正文&lt;/b&gt;',
            description="<script>bad()</script><p>具体<br>内容</p>",
            author="<b>UP</b>",
            duration="1:02:03",
        )
        with self.api(return_value={"result": [raw], "numPages": 1}) as api:
            found = await self.client.search_videos("测试")
        call = api.await_args.kwargs
        self.assertEqual(call["search_type"], search.SearchObjectType.VIDEO)
        self.assertEqual(call["order_type"], search.OrderVideo.PUBDATE)
        self.assertNotIn("credential", call)
        for name in call:
            self.assertIn(name, inspect.signature(search.search_by_type).parameters)
        self.assertEqual(found[0]["title"], "测试 & 正文")
        self.assertEqual(found[0]["author"], "UP")
        self.assertEqual(found[0]["description"], "具体内容")
        self.assertEqual(found[0]["duration"], 3723)
        self.assertEqual(found[0]["published_at"], NOW - 3600)
        self.assertEqual(found[0]["url"], "https://www.bilibili.com/video/BV0000000001")

    async def test_exact_recency_duplicate_and_future_filtering(self):
        with self.api(
            return_value={
                "result": [
                    row(1),
                    row(1),
                    row(2, age=3 * 86400),
                    row(3, age=3 * 86400 + 1),
                    row(4, age=-10000),
                    row(5, pubdate=0),
                    row(6, duration="bad"),
                    row(7, bvid="invalid"),
                ],
                "numPages": 1,
            }
        ):
            found = await self.client.search_videos("知识", lookback_days=3)
        self.assertEqual([item["bvid"] for item in found], ["BV0000000001", "BV0000000002"])

    async def test_pagination_fills_limit_without_repeating_videos(self):
        with self.api(
            side_effect=[{"result": [row(1), row(1)]}, {"result": [row(2), row(3)]}]
        ) as api:
            found = await self.client.search_videos("学习", limit=3)
        self.assertEqual(len(found), 3)
        self.assertEqual([call.kwargs["page"] for call in api.await_args_list], [1, 2])

    async def test_page_count_is_bounded_and_old_pubdate_stops_early(self):
        with self.api(return_value={"result": [row(1)], "numPages": 10000}) as api:
            self.assertEqual(len(await self.client.search_videos("学习", limit=8)), 1)
            self.assertEqual(api.await_count, 3)
        with self.api(return_value={"result": [row(1, age=10 * 86400)]}) as api:
            self.assertEqual(await self.client.search_videos("学习", lookback_days=3), [])
            self.assertEqual(api.await_count, 1)

    async def test_ranked_search_does_not_stop_on_an_old_first_page(self):
        with self.api(
            side_effect=[{"result": [row(1, age=30 * 86400)]}, {"result": [row(2)], "numPages": 2}]
        ) as api:
            result = await self.client.search_videos("学习", order="click")
        self.assertEqual([item["bvid"] for item in result], ["BV0000000002"])
        self.assertEqual(api.await_count, 2)

    async def test_invalid_arguments_do_not_call_the_api(self):
        cases = [
            {"keyword": ""},
            {"keyword": "x", "limit": 0},
            {"keyword": "x", "limit": True},
            {"keyword": "x", "lookback_days": 31},
            {"keyword": "x", "order": "unknown"},
            {"keyword": "x\ny"},
        ]
        with self.api() as api:
            for arguments in cases:
                with self.subTest(arguments=arguments), self.assertRaises(ReaderError):
                    await self.client.search_videos(**arguments)
        api.assert_not_awaited()

    async def test_failed_search_is_distinct_from_empty_search(self):
        with self.api(return_value={"result": [], "numResults": 0}):
            self.assertEqual(await self.client.search_videos("不存在的词"), [])
        with self.api(return_value={"result": {"bad": "shape"}}):
            with self.assertRaises(ReaderError) as raised:
                await self.client.search_videos("学习")
        self.assertEqual(raised.exception.code, "invalid_response")
        with self.api(side_effect=RuntimeError("sensitive raw response")):
            with self.assertRaises(ReaderError) as raised:
                await self.client.search_videos("学习")
        self.assertNotIn("sensitive", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
