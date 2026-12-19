"""Exercise actual SDK request builders with no outbound network or persistent account."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bilibili_api import hot, user
from bilibili_api.exceptions import ResponseCodeException
from bilibili_api.utils.network import Api

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.bilibili_client import BilibiliClient
from astrbot_plugin_bili_reader.models import ReaderError
from astrbot_plugin_bili_reader.sources import SourceBrowser

_BV = "BV1xx411c7mD"
_SECRET = "offline-never-display"
_FOLDER = {"id": 234, "title": "音乐", "mid": 123, "media_count": 21}


class SourceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.client = BilibiliClient(Path(directory))
        self.addAsyncCleanup(self.client.close)
        await self.client.start()
        self.browser = SourceBrowser(self.client)
        self.client._api_get = AsyncMock(return_value=({"isLogin": True, "mid": 123}, {}))
        self.calls = []
        self.responses = []

        async def respond(request):
            self.assertEqual(request.method, "GET")
            self.calls.append(request)
            result = self.responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        self.enterContext(patch.object(Api, "result", property(respond)))
        self.enterContext(patch.object(user.User, "get_access_id", AsyncMock(return_value="")))

    def login(self):
        self.client._credentials = {"sessdata": _SECRET, "dedeuserid": "123"}

    async def query(self, action, value="", page=1):
        return await self.browser.handle({"action": action, "value": value, "page": page})

    async def expect_error(self, code, *args, **kwargs):
        with self.assertRaises(ReaderError) as caught:
            await self.query(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn(_SECRET, str(caught.exception))

    async def test_up_latest_and_sanitized_metadata(self):
        row = {
            "bvid": _BV,
            "author": "UP",
            "title": " <b>一</b> &amp; 二 ",
            "created": "1234567",
            "length": "1:02:03",
            "url": _SECRET,
        }
        self.responses.append(
            {
                "list": {"vlist": [row, row, {"bvid": _SECRET}, None]},
                "page": {"count": 42},
            }
        )
        result = await self.query("up", "https://space.bilibili.com/889/video?tid=5", page=2)
        params = self.calls[0].params
        self.assertEqual(
            (params["mid"], params["order"], params["pn"], params["ps"]), (889, "pubdate", 2, 20)
        )
        self.assertTrue(result["has_more"])
        self.assertEqual(
            result["items"],
            [
                {
                    "bvid": _BV,
                    "page": 1,
                    "title": "一 & 二",
                    "author": "UP",
                    "url": f"https://www.bilibili.com/video/{_BV}?p=1",
                    "duration": 3723,
                    "published_at": 1234567,
                    "part_title": "",
                }
            ],
        )
        self.client._api_get.assert_not_called()
        for uid in ("889", "m.bilibili.com/space/889/"):
            self.responses.append({"list": {"vlist": None}, "page": {"count": 0}})
            self.assertFalse((await self.query("up", uid))["has_more"])
            self.assertEqual(self.calls[-1].params["mid"], 889)

    async def test_invalid_requests_make_no_remote_calls(self):
        for page in (0, 501, 1.5, True, "2"):
            await self.expect_error("invalid_page", "hot", page=page)
        for uid in (
            "",
            "0",
            "https://space.bilibili.com@bad.example/123",
            "space.bilibili.com/123abc",
        ):
            await self.expect_error("invalid_uid", "up", uid)
        for value in (f"https://evil.example/video/{_BV}", f"{_BV} av1"):
            await self.expect_error("invalid_video_link", "parts", value)
        await self.expect_error("invalid_source", "delete")
        await self.expect_error("invalid_source", ["hot"])
        await self.expect_error("invalid_source", "up", "1" * 4097)
        self.assertFalse(self.calls)

    async def test_private_sources_require_current_confirmed_login(self):
        for action in ("folders", "favorites", "later"):
            await self.expect_error("auth_required", action, "234")
        self.login()
        self.client._api_get.return_value = ({"isLogin": False}, {})
        await self.expect_error("auth_required", "later")
        self.client._api_get.side_effect = ReaderError("risk_control", "拦截")
        await self.expect_error("risk_control", "favorites", "234")
        self.client._api_get.side_effect = ReaderError("network_error", "离线")
        await self.expect_error("auth_unknown", "folders")
        self.assertFalse(self.calls)

    async def test_watch_later_slices_and_omits_private_fields(self):
        self.login()
        row = {
            "bvid": _BV,
            "owner": {"name": "UP"},
            "pubdate": 678,
            "duration": 321,
            "progress": _SECRET,
        }
        self.responses.extend([{"list": [row] * 21}, {"list": [row] * 21}])
        self.assertTrue((await self.query("later"))["has_more"])
        result = await self.query("later", page=2)
        self.assertEqual(self.client._api_get.await_count, 2)
        self.assertEqual(self.calls[-1].credential.sessdata, _SECRET)
        self.assertNotIn(_SECRET, json.dumps(result))
        self.assertFalse(result["has_more"])
        self.assertEqual(result["items"][0]["author"], "UP")
        self.assertEqual(result["items"][0]["published_at"], 678)

    async def test_folders_and_contents_are_scoped_to_verified_owner(self):
        self.login()
        folders = {
            "list": [dict(_FOLDER, id=i + 1) for i in range(20)]
            + [_FOLDER, dict(_FOLDER, mid=88, id=99)]
        }
        self.responses.extend(
            [
                folders,
                folders,
                folders,
                {
                    "info": {"id": 234, "upper": {"mid": 123}},
                    "medias": [
                        {"type": 2, "bv_id": _BV, "upper": {"name": "收藏 UP"}, "pubtime": 10},
                        {"type": 12, "bvid": "BV1111111111"},
                        {"type": 2, "title": "已失效视频", "bvid": "BV2222222222"},
                    ],
                    "has_more": False,
                },
            ]
        )
        result = await self.query("folders", page=2)
        self.assertEqual(result["items"], [{"title": "音乐", "id": "234", "count": 21}])
        self.assertEqual(self.calls[0].params["up_mid"], 123)
        await self.expect_error("invalid_folder", "favorites", "99")
        self.assertEqual(len(self.calls), 2)
        result = await self.query("favorites", "234", page=2)
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["items"][0]["author"], "收藏 UP")
        self.assertEqual(result["label"], "音乐")
        params = self.calls[-1].params
        self.assertEqual((params["media_id"], params["pn"], params["ps"]), (234, 2, 20))
        self.assertTrue(all(request.credential.sessdata == _SECRET for request in self.calls))
        self.responses.extend([folders, {"medias": [], "info": {"upper": {"mid": 999}}}])
        await self.expect_error("invalid_folder", "favorites", "234")

    async def test_parts_use_actual_index_and_canonical_bv_url(self):
        pages = [{"part": f"第{i}段", "duration": i} for i in range(1, 22)]
        video = {"bvid": _BV, "title": "教程", "pages": pages, "duration": 231}
        self.responses.extend([video, video, {"bvid": _BV, "cid": 55, "duration": 12}])
        result = await self.query("parts", f"{_BV}?p=3")
        self.assertTrue(result["has_more"])
        self.assertEqual(len(result["items"]), 20)
        self.assertEqual(result["items"][0]["duration"], 1)
        result = await self.query("parts", "av10", page=2)
        self.assertEqual(self.calls[-1].params["aid"], 10)
        self.assertFalse(result["has_more"])
        item = result["items"][0]
        self.assertEqual((item["title"], item["part_title"], item["page"]), ("教程", "第21段", 21))
        self.assertEqual(item["url"], f"https://www.bilibili.com/video/{_BV}?p=21")
        with patch.object(self.client._session, "get") as get:
            get.return_value.__aenter__.return_value = SimpleNamespace(
                status=302, headers={"Location": f"https://www.bilibili.com/video/{_BV}"}
            )
            item = (await self.query("parts", "https://b23.tv/test"))["items"][0]
            self.assertEqual((item["duration"], item["page"]), (12, 1))
            self.assertFalse(get.call_args.kwargs["allow_redirects"])

    async def test_hot_and_latest_week_are_public_and_bounded(self):
        rows = [{"bvid": f"BV{i:010d}"} for i in range(23)]
        self.responses.extend(
            [
                {"list": rows, "no_more": True},
                {"list": [{"number": 2}, {"number": 5}]},
                {"list": rows},
            ]
        )
        result = await self.query("hot", page=3)
        self.assertEqual(self.calls[-1].params["pn"], 3)
        self.assertEqual(len(result["items"]), 20)
        self.assertFalse(result["has_more"])
        result = await self.query("weekly", page=2)
        self.assertEqual(self.calls[-1].params["number"], 5)
        self.assertEqual(len(result["items"]), 3)
        self.assertFalse(result["has_more"])
        self.client._api_get.assert_not_called()

    async def test_sdk_errors_do_not_disclose_upstream_secrets(self):
        self.responses.extend(
            [ResponseCodeException(-352, _SECRET), {"unexpected": _SECRET}, TimeoutError(_SECRET)]
        )
        for code in ("risk_control", "invalid_response", "timeout"):
            await self.expect_error(code, "hot")
        self.assertFalse(self.browser.busy)

    async def test_bound_concurrency_and_cancel_during_reset(self):
        started = asyncio.Event()

        async def wait(**kwargs):
            started.set()
            await asyncio.Event().wait()

        with patch.object(hot, "get_hot_videos", wait):
            tasks = [
                asyncio.create_task(self.expect_error("source_reset", "hot")) for _ in range(2)
            ]
            await asyncio.wait_for(started.wait(), 1)
            self.assertTrue(self.browser.busy)
            await self.expect_error("source_busy", "hot")
            await self.browser.reset()
            await asyncio.gather(*tasks)
        self.assertFalse(self.browser.busy)

    async def test_drop_results_after_account_switch(self):
        async def switch(**kwargs):
            self.client._auth_version += 1
            return {"list": [{"bvid": _BV}]}

        with patch.object(hot, "get_hot_videos", switch):
            await self.expect_error("source_reset", "hot")

    async def test_caller_cancellation_and_timeout_release_slots(self):
        started = asyncio.Event()

        async def wait(**kwargs):
            started.set()
            await asyncio.Event().wait()

        with patch.object(hot, "get_hot_videos", wait):
            request = asyncio.create_task(self.query("hot"))
            await asyncio.wait_for(started.wait(), 1)
            request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request
            self.assertFalse(self.browser.busy)
            with patch.object(self.client, "timeout", 0.02):
                await self.expect_error("timeout", "hot")
            self.assertFalse(self.browser.busy)
        self.responses.append({"list": [{"bvid": _BV}]})
        self.assertEqual((await self.query("hot"))["items"][0]["bvid"], _BV)
