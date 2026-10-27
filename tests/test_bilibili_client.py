"""Offline transport and account-boundary regression tests."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
from bilibili_api.exceptions import NetworkException, ResponseCodeException

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.bilibili_client import BilibiliClient, _cdn_url, _safe_error
from astrbot_plugin_bili_reader.models import ReaderError, VideoInfo, VideoRef

_SECRET = "private-session-value-never-display"
_CREDENTIALS = {
    "sessdata": _SECRET,
    "bili_jct": "private-csrf",
    "dedeuserid": "12345",
    "buvid3": "device",
}
_INFO = VideoInfo("BV1xx411c7mD", 10, 102, 2, "示例", "UP", 30, pages=2)


class FakeResponse:
    def __init__(self, body=b"", *, status=200, headers=None, length=None, chunks=None):
        self.body = body
        self.status = status
        self.headers = headers or {}
        self.content_length = length
        self.chunks = chunks if chunks is not None else [body]
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def iter_chunked(self, _size):
        for chunk in self.chunks:
            yield chunk


class FakeSession:
    closed = False

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


class SafeErrorTests(unittest.TestCase):
    def test_api_failure_categories_keep_safe_stage_and_numeric_code(self):
        for code, category in (
            (-101, "auth_required"),
            (-111, "auth_required"),
            (-352, "risk_control"),
            (-412, "risk_control"),
            (-509, "rate_limited"),
            (-404, "video_unavailable"),
            (62002, "video_unavailable"),
            (62012, "video_unavailable"),
            (10015002, "video_unavailable"),
            (-10403, "bilibili_error"),
            (412, "bilibili_error"),
        ):
            with self.subTest(code=code):
                result = _safe_error(
                    ResponseCodeException(code, _SECRET, {"SESSDATA": _SECRET}),
                    "获取视频信息",
                )
                self.assertEqual(result.code, category)
                self.assertEqual(result.action, "获取视频信息")
                self.assertEqual(result.upstream_code, code)
                self.assertIsNone(result.http_status)
                self.assertTrue(result.message.startswith("获取视频信息："))
                self.assertIn(f"API代码{code}", result.message)
                self.assertNotIn(_SECRET, result.message)
                self.assertNotIn("HTTP状态", result.message)
        unavailable = _safe_error(ResponseCodeException(-404, _SECRET), "获取字幕列表")
        self.assertIn("可能", unavailable.message)
        self.assertIn("地区或版权", unavailable.message)
        self.assertIn("无法确定具体原因", unavailable.message)
        self.assertNotIn("确认地区限制", unavailable.message)

    def test_known_http_412_uses_status_not_api_code_and_does_not_expose_response(self):
        errors = (
            NetworkException(412, _SECRET),
            aiohttp.ClientResponseError(
                request_info=SimpleNamespace(
                    real_url=f"https://api.bilibili.com/?secret={_SECRET}"
                ),
                history=(),
                status=412,
                message=_SECRET,
                headers={"Cookie": _SECRET},
            ),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                result = _safe_error(error, "获取视频信息")
                self.assertEqual(result.code, "risk_control")
                self.assertEqual(result.http_status, 412)
                self.assertIsNone(result.upstream_code)
                self.assertIn("HTTP状态412", result.message)
                self.assertNotIn("API代码", result.message)
                self.assertNotIn(_SECRET, result.message)

    def test_timeout_network_and_unknown_failures_have_fixed_safe_action_templates(self):
        for error, category, http_status in (
            (TimeoutError(_SECRET), "timeout", None),
            (aiohttp.ClientConnectionError(_SECRET), "network_error", None),
            (NetworkException(503, _SECRET), "network_error", 503),
            (ValueError(_SECRET), "bilibili_error", None),
        ):
            with self.subTest(category=category, http_status=http_status):
                result = _safe_error(error, "下载字幕")
                self.assertEqual(result.code, category)
                self.assertEqual(result.action, "下载字幕")
                self.assertEqual(result.http_status, http_status)
                self.assertTrue(result.message.startswith("下载字幕："))
                self.assertNotIn(_SECRET, result.message)

    def test_arbitrary_status_or_untrusted_code_values_do_not_become_diagnostics(self):
        for untrusted in (True, _SECRET, {"private": _SECRET}, 2**200):
            error = ValueError(_SECRET)
            error.code = untrusted
            error.status = 412
            result = _safe_error(error, "获取视频信息")
            self.assertEqual(result.code, "bilibili_error")
            self.assertIsNone(result.upstream_code)
            self.assertIsNone(result.http_status)
            self.assertNotIn(_SECRET, result.message)

    def test_safe_errors_are_not_rewrapped_or_given_duplicate_action_prefixes(self):
        result = _safe_error(ResponseCodeException(-404, _SECRET), "获取视频信息")
        self.assertIs(_safe_error(result, "获取其他资源"), result)
        unsafe = ReaderError("unsafe_url", "节点不受支持（example.com）")
        wrapped = _safe_error(unsafe, "下载视频")
        self.assertEqual(wrapped.action, "下载视频")
        self.assertIs(_safe_error(wrapped, "读取画面"), wrapped)
        self.assertEqual(wrapped.message.count("下载视频"), 1)
        ordinary = ReaderError("invalid_page", "没有所选分P。")
        self.assertIs(_safe_error(ordinary, "获取视频信息"), ordinary)


class BilibiliClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.client = BilibiliClient(Path(self.temp.name), timeout=3)
        await self.client.start()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    def set_credentials(self):
        self.client._credentials = dict(_CREDENTIALS)
        self.client._credential_present = True

    def video_mock(self, **methods):
        return patch(
            "astrbot_plugin_bili_reader.bilibili_client.video.Video",
            return_value=SimpleNamespace(**methods),
        )

    @asynccontextmanager
    async def subtitle_response(self, _url):
        yield FakeResponse(
            json.dumps({"body": [{"from": 1.2, "to": 3.5, "content": "保留时间轴"}]}).encode()
        )

    async def test_missing_credential_does_not_pretend_logged_in(self):
        status = await self.client.account_status()
        self.assertFalse(status["has_credential"])
        self.assertFalse(status["logged_in"])
        self.assertEqual(status["status"], "not_logged_in")

    async def test_saved_file_is_unchecked_until_nav_verifies_it(self):
        self.set_credentials()
        self.assertIsNone((await self.client.account_status())["logged_in"])
        with patch.object(
            self.client, "_api_get", AsyncMock(return_value=({"isLogin": False}, {}))
        ):
            status = await self.client.account_status(refresh=True)
        self.assertEqual(status["status"], "expired")
        self.assertFalse(status["logged_in"])
        self.assertNotIn(_SECRET, json.dumps(status))

    async def test_account_network_failure_is_unknown_not_expired(self):
        self.set_credentials()
        with patch.object(
            self.client, "_api_get", AsyncMock(side_effect=ReaderError("network_error", "失败"))
        ):
            status = await self.client.account_status(refresh=True)
        self.assertIsNone(status["logged_in"])
        self.assertEqual(status["status"], "unknown")

    async def test_credentials_are_atomically_saved_and_not_returned_on_login(self):
        responses = [
            ({"qrcode_key": "new-key", "url": "https://passport.bilibili.com/scan"}, {}),
            ({"code": 0}, dict(_CREDENTIALS)),
            ({"isLogin": True, "uname": "测试", "mid": 12345}, {}),
        ]
        with patch.object(self.client, "_api_get", AsyncMock(side_effect=responses)):
            qr = await self.client.login_start()
            result = await self.client.login_poll(qr["key"])
        self.assertTrue(qr["qr_image"].startswith("data:image/png;base64,"))
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["username"], "测试")
        self.assertNotIn(_SECRET, json.dumps(result))
        saved = json.loads(self.client._credential_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["sessdata"], _SECRET)
        self.assertFalse(list(Path(self.temp.name).glob(".credential-*.tmp")))
        if os.name != "nt":
            self.assertEqual(self.client._credential_file.stat().st_mode & 0o777, 0o600)

    async def test_atomic_write_failure_preserves_previous_credential(self):
        await asyncio.to_thread(self.client._save_credentials, dict(_CREDENTIALS))
        original = self.client._credential_file.read_bytes()
        with patch(
            "astrbot_plugin_bili_reader.bilibili_client.os.replace",
            side_effect=OSError("private path"),
        ):
            with self.assertRaises(ReaderError) as raised:
                await asyncio.to_thread(
                    self.client._save_credentials, {**_CREDENTIALS, "sessdata": "new"}
                )
        self.assertEqual(raised.exception.code, "credential_storage")
        self.assertEqual(self.client._credential_file.read_bytes(), original)
        self.assertFalse(list(Path(self.temp.name).glob(".credential-*.tmp")))

    async def test_new_qr_and_expiry_invalidate_previous_keys(self):
        with patch.object(
            self.client,
            "_api_get",
            AsyncMock(
                side_effect=[
                    ({"qrcode_key": "one", "url": "https://passport.bilibili.com/scan"}, {}),
                    ({"qrcode_key": "two", "url": "https://passport.bilibili.com/scan"}, {}),
                ]
            ),
        ):
            await self.client.login_start()
            await self.client.login_start()
            self.assertEqual(await self.client.login_poll("one"), {"state": "expired"})
            self.client._login_expires = time.monotonic() - 1
            self.assertEqual(await self.client.login_poll("two"), {"state": "expired"})

    async def test_login_missing_cookies_is_an_error_not_success(self):
        self.client._login_key, self.client._login_expires = "key", time.monotonic() + 60
        with patch.object(self.client, "_api_get", AsyncMock(return_value=({"code": 0}, {}))):
            with self.assertRaises(ReaderError) as raised:
                await self.client.login_poll("key")
        self.assertEqual(raised.exception.code, "credential_invalid")
        self.assertFalse(self.client._credential_file.exists())

    async def test_logout_removes_credential_and_invalidates_qr(self):
        self.set_credentials()
        await asyncio.to_thread(self.client._save_credentials, dict(_CREDENTIALS))
        self.client._login_key = "pending"
        await self.client.logout()
        self.assertFalse(self.client._credential_file.exists())
        self.assertFalse((await self.client.account_status())["has_credential"])
        self.assertEqual(await self.client.login_poll("pending"), {"state": "expired"})

    async def test_video_uses_requested_page_duration_and_cid(self):
        raw = {
            "bvid": _INFO.bvid,
            "aid": 10,
            "title": "多P",
            "duration": 90,
            "pages": [
                {"cid": 101, "duration": 60, "part": "一"},
                {"cid": 102, "duration": 30, "part": "二"},
            ],
        }
        with self.video_mock(get_info=AsyncMock(return_value=raw)):
            result = await self.client.get_video(VideoRef(_INFO.bvid, page=2))
            with self.assertRaises(ReaderError) as raised:
                await self.client.get_video(VideoRef(_INFO.bvid, page=3))
        self.assertEqual((result.cid, result.duration, result.part_title), (102, 30, "二"))
        self.assertEqual(raised.exception.code, "invalid_page")

    async def test_subtitle_prefers_manual_chinese_and_preserves_time(self):
        self.set_credentials()
        player_method = AsyncMock(
            return_value={
                "subtitle": {
                    "subtitles": [
                        {"lan": "ai-zh", "subtitle_url": "https://aisubtitle.hdslb.com/ai"},
                        {"lan": "en", "subtitle_url": "https://subtitle.hdslb.com/en"},
                        {"lan": "zh-CN", "subtitle_url": "https://subtitle.hdslb.com/manual"},
                    ]
                }
            }
        )
        with (
            self.video_mock(get_player_info=player_method),
            patch.object(self.client, "_cdn_response", self.subtitle_response),
        ):
            transcript = await self.client.get_subtitle(_INFO)
        self.assertEqual(transcript.source, "subtitle_manual")
        self.assertEqual(transcript.language, "zh-CN")
        self.assertEqual((transcript.segments[0].start, transcript.segments[0].end), (1.2, 3.5))
        player_method.assert_awaited_once_with(cid=102)

    async def test_only_true_absence_returns_none(self):
        self.set_credentials()
        self.client._status = {"logged_in": True, "checked_at": time.time()}
        with self.video_mock(
            get_player_info=AsyncMock(return_value={"subtitle": {"subtitles": []}})
        ):
            self.assertIsNone(await self.client.get_subtitle(_INFO))
        for player, expected in [
            ({"subtitle": {"need_login_subtitle": True, "subtitles": []}}, "auth_required"),
            ({"subtitle": None}, "invalid_response"),
            ({"subtitle": {}}, "invalid_response"),
        ]:
            with (
                self.subTest(player=player),
                self.video_mock(get_player_info=AsyncMock(return_value=player)),
            ):
                with self.assertRaises(ReaderError) as raised:
                    await self.client.get_subtitle(_INFO)
                self.assertEqual(raised.exception.code, expected)

    async def test_empty_track_is_not_silent_no_subtitle(self):
        self.set_credentials()
        player = {
            "subtitle": {
                "subtitles": [{"lan": "ai-zh", "subtitle_url": "https://aisubtitle.hdslb.com/ai"}]
            }
        }

        @asynccontextmanager
        async def empty(_url):
            yield FakeResponse(b'{"body": []}')

        with (
            self.video_mock(get_player_info=AsyncMock(return_value=player)),
            patch.object(self.client, "_cdn_response", empty),
        ):
            with self.assertRaises(ReaderError) as raised:
                await self.client.get_subtitle(_INFO)
        self.assertEqual(raised.exception.code, "empty_subtitle")

    async def test_library_error_does_not_reveal_secret_or_raw_response(self):
        self.set_credentials()
        with self.video_mock(get_player_info=AsyncMock(side_effect=RuntimeError(_SECRET))):
            with self.assertRaises(ReaderError) as raised:
                await self.client.get_subtitle(_INFO)
        self.assertNotIn(_SECRET, str(raised.exception))

    async def test_audio_uses_same_cid_and_never_sends_cookie_to_cdn(self):
        self.set_credentials()
        method = AsyncMock(
            return_value={
                "dash": {"audio": [{"baseUrl": "https://upos.bilivideo.com/a", "bandwidth": 64000}]}
            }
        )
        session = FakeSession(FakeResponse(b"audio", headers={"Content-Type": "audio/mp4"}))
        destination = Path(self.temp.name) / "audio.m4a"
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            result = await self.client.download_audio(_INFO, destination, 100)
        method.assert_awaited_once_with(cid=102)
        self.assertEqual(result.read_bytes(), b"audio")
        self.assertNotIn("cookies", session.calls[0][1])
        self.assertFalse(session.calls[0][1]["allow_redirects"])

    async def test_streamed_limit_preserves_existing_destination_and_removes_partial(self):
        method = AsyncMock(
            return_value={"dash": {"audio": [{"baseUrl": "https://upos.bilivideo.com/a"}]}}
        )
        destination = Path(self.temp.name) / "audio.m4a"
        destination.write_bytes(b"previous-good-result")
        session = FakeSession(FakeResponse(chunks=[b"1234", b"5678"]))
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            with self.assertRaises(ReaderError) as raised:
                await self.client.download_audio(_INFO, destination, 6)
        self.assertEqual(raised.exception.code, "audio_too_large")
        self.assertEqual(destination.read_bytes(), b"previous-good-result")
        self.assertFalse(list(Path(self.temp.name).glob(".audio-*.part")))

    async def test_rejected_primary_does_not_hide_a_trusted_backup(self):
        rejected = [f"https://untrusted-{index}.example/audio?token=secret" for index in range(8)]
        trusted = "https://upos.bilivideo.com/audio?signature=preserve-me"
        method = AsyncMock(
            return_value={
                "dash": {
                    "audio": [
                        {
                            "baseUrl": rejected[0],
                            "backupUrl": [*rejected[1:], trusted],
                        }
                    ]
                }
            }
        )
        session = FakeSession(FakeResponse(b"complete-audio"))
        destination = Path(self.temp.name) / "audio.m4a"
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            await self.client.download_audio(_INFO, destination, 100)
        self.assertEqual(destination.read_bytes(), b"complete-audio")
        self.assertEqual([call[0] for call in session.calls], [trusted])
        self.assertEqual(
            session.calls[0][1]["headers"],
            {"Range": "bytes=0-", "Accept-Encoding": "identity"},
        )
        self.assertNotIn("cookies", session.calls[0][1])

    async def test_regular_backup_is_tried_before_mcdn_without_rewriting_urls(self):
        mcdn = "https://xy58x221x77x134xy.mcdn.bilivideo.cn:4483/audio?sign=pcdn"
        regular = "https://upos-hz-mirrorakam.akamaized.net/audio?sign=overseas"
        method = AsyncMock(
            return_value={
                "dash": {
                    "audio": [
                        {
                            "baseUrl": mcdn,
                            "backupUrl": [regular],
                        }
                    ]
                }
            }
        )
        session = FakeSession(FakeResponse(status=403), FakeResponse(b"complete-audio"))
        destination = Path(self.temp.name) / "audio.m4a"
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            await self.client.download_audio(_INFO, destination, 100)
        self.assertEqual([call[0] for call in session.calls], [regular, mcdn])
        self.assertEqual(destination.read_bytes(), b"complete-audio")

    async def test_rejected_redirect_falls_back_without_contacting_the_bad_host(self):
        primary, backup = "https://upos.bilivideo.com/primary", "https://upos.bilivideo.com/backup"
        method = AsyncMock(
            return_value={
                "dash": {
                    "audio": [
                        {
                            "baseUrl": primary,
                            "backupUrl": [backup],
                        }
                    ]
                }
            }
        )
        session = FakeSession(
            FakeResponse(status=302, headers={"Location": "http://127.0.0.1/private?secret=x"}),
            FakeResponse(b"complete-audio"),
        )
        destination = Path(self.temp.name) / "audio.m4a"
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            await self.client.download_audio(_INFO, destination, 100)
        self.assertEqual([call[0] for call in session.calls], [primary, backup])

    async def test_all_rejected_resources_fail_before_io_with_safe_node_diagnostics(self):
        method = AsyncMock(
            return_value={
                "dash": {
                    "audio": [
                        {
                            "baseUrl": "https://untrusted.example:4483/private-path?token=secret-token",
                        }
                    ]
                }
            }
        )
        session = FakeSession()
        destination = Path(self.temp.name) / "audio.m4a"
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            with self.assertRaises(ReaderError) as raised:
                await self.client.download_audio(_INFO, destination, 100)
        self.assertEqual(raised.exception.code, "unsafe_url")
        self.assertIn("下载音频", raised.exception.message)
        self.assertIn("untrusted.example:4483", raised.exception.message)
        self.assertNotIn("private-path", raised.exception.message)
        self.assertNotIn("secret-token", raised.exception.message)
        self.assertEqual(session.calls, [])
        self.assertFalse(destination.exists())

    async def test_full_open_range_response_can_be_downloaded(self):
        method = AsyncMock(
            return_value={
                "dash": {
                    "audio": [
                        {
                            "baseUrl": "https://upos.bilivideo.com/audio",
                        }
                    ]
                }
            }
        )
        session = FakeSession(
            FakeResponse(
                b"audio",
                status=206,
                headers={"Content-Range": "bytes 0-4/5"},
            )
        )
        destination = Path(self.temp.name) / "audio.m4a"
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            await self.client.download_audio(_INFO, destination, 100)
        self.assertEqual(destination.read_bytes(), b"audio")

    async def test_partial_or_truncated_range_never_replaces_existing_audio(self):
        method = AsyncMock(
            return_value={
                "dash": {
                    "audio": [
                        {
                            "baseUrl": "https://upos.bilivideo.com/audio",
                        }
                    ]
                }
            }
        )
        destination = Path(self.temp.name) / "audio.m4a"
        destination.write_bytes(b"previous-complete-audio")
        for content_range in ("", "bytes 2-4/5", "bytes 0-4/10", "bytes 0-9/10", "bytes 0-4/*"):
            session = FakeSession(
                FakeResponse(
                    b"audio",
                    status=206,
                    headers={"Content-Range": content_range},
                )
            )
            with (
                self.subTest(content_range=content_range),
                self.video_mock(get_download_url=method),
                patch.object(self.client, "_session", session),
            ):
                with self.assertRaises(ReaderError) as raised:
                    await self.client.download_audio(_INFO, destination, 100)
                self.assertEqual(raised.exception.code, "invalid_audio")
            self.assertEqual(destination.read_bytes(), b"previous-complete-audio")
            self.assertFalse(list(Path(self.temp.name).glob(".audio-*.part")))

    async def test_range_total_size_limit_is_checked_before_streaming(self):
        method = AsyncMock(
            return_value={
                "dash": {
                    "audio": [
                        {
                            "baseUrl": "https://upos.bilivideo.com/audio",
                        }
                    ]
                }
            }
        )
        session = FakeSession(
            FakeResponse(
                b"audio",
                status=206,
                headers={"Content-Range": "bytes 0-999/1000"},
            )
        )
        destination = Path(self.temp.name) / "audio.m4a"
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            with self.assertRaises(ReaderError) as raised:
                await self.client.download_audio(_INFO, destination, 100)
        self.assertEqual(raised.exception.code, "audio_too_large")
        self.assertFalse(destination.exists())

    async def test_redirect_to_untrusted_host_is_blocked_before_request(self):
        session = FakeSession(
            FakeResponse(status=302, headers={"Location": "http://127.0.0.1/private"})
        )
        with patch.object(self.client, "_session", session):
            with self.assertRaises(ReaderError) as raised:
                async with self.client._cdn_response("https://upos.bilivideo.com/a"):
                    pass
        self.assertEqual(raised.exception.code, "unsafe_url")
        self.assertEqual(len(session.calls), 1)

    def test_cdn_hostname_boundary_and_https_are_enforced(self):
        self.assertEqual(_cdn_url("//aisubtitle.hdslb.com/sub"), "https://aisubtitle.hdslb.com/sub")
        self.assertEqual(_cdn_url("http://upos.bilivideo.com/a"), "https://upos.bilivideo.com/a")
        for url in [
            "https://bilivideo.com.evil.example/a",
            "https://user@upos.bilivideo.com/a",
            "file:///tmp/audio",
            "http://127.0.0.1/a",
            "https://upos.bilivideo.com:8080/a",
        ]:
            with self.subTest(url=url), self.assertRaises(ReaderError):
                _cdn_url(url)

    async def test_snapshot_requests_current_cid_and_non_preview_endpoint(self):
        method = AsyncMock(return_value={"index": [0, 10], "image": ["//i.hdslb.com/s.jpg"]})
        with self.video_mock(get_video_snapshot=method):
            result = await self.client.get_snapshot(_INFO)
        method.assert_awaited_once_with(cid=_INFO.cid, json_index=True, pvideo=False)
        self.assertEqual(result["index"], [0, 10])

    async def test_storyboard_assets_follow_trusted_redirects_without_credentials(self):
        self.set_credentials()
        source = "https://i.hdslb.com/storyboard"
        session = FakeSession(
            FakeResponse(status=302, headers={"Location": "https://i0.hdslb.com/sheet.jpg"}),
            FakeResponse(b"sheet", headers={"Content-Type": "image/jpeg"}),
        )
        with patch.object(self.client, "_session", session):
            result = await self.client.download_snapshot_asset(source, 100)
        self.assertEqual(result, b"sheet")
        self.assertEqual(len(session.calls), 2)
        self.assertTrue(all("cookies" not in kwargs for _, kwargs in session.calls))
        self.assertNotIn(_SECRET, str(session.calls))

    async def test_storyboard_asset_size_and_host_are_bounded(self):
        for response in (
            FakeResponse(b"a", length=101),
            FakeResponse(chunks=[b"a" * 80, b"b" * 80]),
            FakeResponse(b"html", headers={"Content-Type": "text/html"}),
        ):
            session = FakeSession(response)
            with patch.object(self.client, "_session", session), self.assertRaises(ReaderError):
                await self.client.download_snapshot_asset("https://i.hdslb.com/sheet", 100)
        session = FakeSession()
        with patch.object(self.client, "_session", session), self.assertRaises(ReaderError):
            await self.client.download_snapshot_asset("https://evil.example/sheet", 100)
        self.assertEqual(session.calls, [])

    async def test_video_prefers_avc_within_same_resolution_without_audio_merge(self):
        method = AsyncMock(
            return_value={
                "dash": {
                    "video": [
                        {
                            "height": 2160,
                            "codecs": "avc1.640033",
                            "baseUrl": "https://upos.bilivideo.com/4k",
                        },
                        {
                            "height": 720,
                            "codecs": "av01",
                            "baseUrl": "https://upos.bilivideo.com/av1",
                        },
                        {
                            "height": 720,
                            "codecs": "avc1.64001f",
                            "baseUrl": "https://upos.bilivideo.com/720",
                        },
                        {"height": 480, "codecid": 7, "baseUrl": "https://upos.bilivideo.com/480"},
                    ]
                }
            }
        )
        destination = Path(self.temp.name) / "visual.video"
        session = FakeSession(FakeResponse(b"video"))
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            await self.client.download_video(_INFO, destination, 100)
        method.assert_awaited_once_with(cid=_INFO.cid)
        self.assertEqual(session.calls[0][0], "https://upos.bilivideo.com/720")
        self.assertEqual(destination.read_bytes(), b"video")
        self.assertEqual(session.calls[0][1]["headers"]["Range"], "bytes=0-")
        self.assertNotIn("cookies", session.calls[0][1])

    async def test_video_real_1080_pixels_take_priority_over_low_resolution_avc(self):
        method = AsyncMock(
            return_value={
                "dash": {
                    "video": [
                        {
                            "width": 854,
                            "height": 480,
                            "codecid": 7,
                            "baseUrl": "https://upos.bilivideo.com/480-avc",
                        },
                        {
                            "width": 3840,
                            "height": 2160,
                            "codecid": 7,
                            "baseUrl": "https://upos.bilivideo.com/4k-avc",
                        },
                        {
                            "width": 1920,
                            "height": 1080,
                            "codecs": "av01.0.08M.08",
                            "baseUrl": "https://upos.bilivideo.com/1080-av1",
                        },
                    ]
                }
            }
        )
        destination = Path(self.temp.name) / "visual.video"
        session = FakeSession(FakeResponse(b"real-1080"))
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            await self.client.download_video(_INFO, destination, 100)
        self.assertEqual(session.calls[0][0], "https://upos.bilivideo.com/1080-av1")
        self.assertEqual(destination.read_bytes(), b"real-1080")

    async def test_video_portrait_quality_uses_short_edge_instead_of_tall_height(self):
        method = AsyncMock(
            return_value={
                "dash": {
                    "video": [
                        {
                            "width": 608,
                            "height": 1080,
                            "codecid": 7,
                            "baseUrl": "https://upos.bilivideo.com/portrait-608",
                        },
                        {
                            "width": 720,
                            "height": 1280,
                            "codecid": 7,
                            "baseUrl": "https://upos.bilivideo.com/portrait-720",
                        },
                        {
                            "width": 1080,
                            "height": 1920,
                            "codecid": 7,
                            "baseUrl": "https://upos.bilivideo.com/portrait-1080",
                        },
                    ]
                }
            }
        )
        destination = Path(self.temp.name) / "visual.video"
        session = FakeSession(FakeResponse(b"portrait-1080"))
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            await self.client.download_video(_INFO, destination, 100)
        self.assertEqual(session.calls[0][0], "https://upos.bilivideo.com/portrait-1080")

    async def test_video_quality_id_is_used_when_track_dimensions_are_absent(self):
        method = AsyncMock(
            return_value={
                "dash": {
                    "video": [
                        {"id": 32, "codecid": 7, "baseUrl": "https://upos.bilivideo.com/480"},
                        {"id": "80", "codecid": 7, "baseUrl": "https://upos.bilivideo.com/1080"},
                        {"id": 120, "codecid": 7, "baseUrl": "https://upos.bilivideo.com/4k"},
                    ]
                }
            }
        )
        destination = Path(self.temp.name) / "visual.video"
        session = FakeSession(FakeResponse(b"1080"))
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            await self.client.download_video(_INFO, destination, 100)
        self.assertEqual(session.calls[0][0], "https://upos.bilivideo.com/1080")

    async def test_video_does_not_demote_high_quality_pcdn_to_low_quality_regular_cdn(self):
        high = "https://xy58x221x77x134xy.mcdn.bilivideo.cn:4483/1080?sign=actual"
        method = AsyncMock(
            return_value={
                "dash": {
                    "video": [
                        {"height": 480, "codecid": 7, "baseUrl": "https://upos.bilivideo.com/480"},
                        {"height": 1080, "codecid": 7, "baseUrl": high},
                    ]
                }
            }
        )
        destination = Path(self.temp.name) / "visual.video"
        session = FakeSession(FakeResponse(b"1080"))
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            await self.client.download_video(_INFO, destination, 100)
        self.assertEqual([url for url, _ in session.calls], [high])
        self.assertNotIn("cookies", session.calls[0][1])

    async def test_video_regular_backup_stays_ahead_of_same_track_pcdn(self):
        high = "https://xy58x221x77x134xy.mcdn.bilivideo.cn:4483/1080?sign=actual"
        backup = "https://upos.bilivideo.com/1080-backup?sign=unchanged"
        low = "https://upos.bilivideo.com/480"
        method = AsyncMock(
            return_value={
                "dash": {
                    "video": [
                        {"height": 480, "codecid": 7, "baseUrl": low},
                        {"height": 1080, "codecid": 7, "baseUrl": high, "backupUrl": [backup]},
                    ]
                }
            }
        )
        destination = Path(self.temp.name) / "visual.video"
        session = FakeSession(FakeResponse(status=403), FakeResponse(b"1080"))
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            await self.client.download_video(_INFO, destination, 100)
        self.assertEqual([url for url, _ in session.calls], [backup, high])

    async def test_video_oversize_track_skips_its_many_mirrors_and_preserves_lower_fallback(self):
        method = AsyncMock(
            return_value={
                "dash": {
                    "video": [
                        {
                            "height": 1080,
                            "codecid": 7,
                            "baseUrl": "https://upos.bilivideo.com/1080",
                            "backupUrl": [
                                f"https://upos.bilivideo.com/1080-backup-{index}"
                                for index in range(8)
                            ],
                        },
                        {"height": 720, "codecid": 7, "baseUrl": "https://upos.bilivideo.com/720"},
                    ]
                }
            }
        )
        destination = Path(self.temp.name) / "visual.video"
        session = FakeSession(FakeResponse(b"", length=101), FakeResponse(b"720"))
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            await self.client.download_video(_INFO, destination, 100)
        self.assertEqual(
            [url for url, _ in session.calls],
            [
                "https://upos.bilivideo.com/1080",
                "https://upos.bilivideo.com/720",
            ],
        )
        self.assertEqual(destination.read_bytes(), b"720")
        self.assertFalse(list(destination.parent.glob(".video-*.part")))

    async def test_video_failed_nodes_keep_a_six_request_global_budget(self):
        method = AsyncMock(
            return_value={
                "dash": {
                    "video": [
                        {
                            "height": 1080,
                            "codecid": 7,
                            "baseUrl": "https://upos.bilivideo.com/1080",
                            "backupUrl": [
                                f"https://upos.bilivideo.com/backup-{index}" for index in range(10)
                            ],
                        },
                        {"height": 720, "codecid": 7, "baseUrl": "https://upos.bilivideo.com/720"},
                    ]
                }
            }
        )
        destination = Path(self.temp.name) / "visual.video"
        session = FakeSession(*(FakeResponse(status=403) for _ in range(6)))
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            with self.assertRaises(ReaderError):
                await self.client.download_video(_INFO, destination, 100)
        self.assertEqual(len(session.calls), 6)
        self.assertFalse(destination.exists())
        self.assertFalse(list(destination.parent.glob(".video-*.part")))

    async def test_video_oversized_track_can_fall_back_to_smaller_track(self):
        method = AsyncMock(
            return_value={
                "dash": {
                    "video": [
                        {"height": 720, "codecid": 7, "baseUrl": "https://upos.bilivideo.com/720"},
                        {"height": 480, "codecid": 7, "baseUrl": "https://upos.bilivideo.com/480"},
                    ]
                }
            }
        )
        destination = Path(self.temp.name) / "visual.video"
        session = FakeSession(FakeResponse(b"", length=101), FakeResponse(b"small"))
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            await self.client.download_video(_INFO, destination, 100)
        self.assertEqual(
            [url for url, _ in session.calls],
            ["https://upos.bilivideo.com/720", "https://upos.bilivideo.com/480"],
        )
        self.assertEqual(destination.read_bytes(), b"small")
        self.assertFalse(list(destination.parent.glob(".video-*.part")))

    async def test_video_partial_range_is_rejected_without_replacing_previous_file(self):
        method = AsyncMock(
            return_value={
                "dash": {
                    "video": [
                        {"baseUrl": "https://upos.bilivideo.com/video", "codecid": 7},
                    ]
                }
            }
        )
        destination = Path(self.temp.name) / "visual.video"
        destination.write_bytes(b"previous")
        session = FakeSession(
            FakeResponse(b"cut", status=206, headers={"Content-Range": "bytes 0-2/10"})
        )
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            with self.assertRaises(ReaderError) as raised:
                await self.client.download_video(_INFO, destination, 100)
        self.assertEqual(raised.exception.code, "invalid_video")
        self.assertEqual(destination.read_bytes(), b"previous")
        self.assertFalse(list(destination.parent.glob(".video-*.part")))

    async def test_video_does_not_treat_first_progressive_chunk_as_whole_cid(self):
        method = AsyncMock(
            return_value={
                "durl": [
                    {"url": "https://upos.bilivideo.com/1"},
                    {"url": "https://upos.bilivideo.com/2"},
                ]
            }
        )
        session = FakeSession()
        with (
            self.video_mock(get_download_url=method),
            patch.object(self.client, "_session", session),
        ):
            with self.assertRaises(ReaderError) as raised:
                await self.client.download_video(_INFO, Path(self.temp.name) / "visual.video", 100)
        self.assertEqual(raised.exception.code, "video_unavailable")
        self.assertEqual(session.calls, [])


if __name__ == "__main__":
    unittest.main()
