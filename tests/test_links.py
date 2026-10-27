"""Offline tests for share parsing and every redirect trust boundary."""

import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.links import extract_candidates, parse_video_ref, resolve_video_ref
from astrbot_plugin_bili_reader.models import ReaderError, VideoRef

BV = "BV1xx411c7mD"


class Response:
    def __init__(self, status, location=""):
        self.status = status
        self.headers = {"Location": location}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class Session:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        value = next(self.responses)
        if isinstance(value, BaseException):
            raise value
        return value


class ParseTests(unittest.TestCase):
    def test_whole_video_url_and_page(self):
        self.assertEqual(
            parse_video_ref(f"https://m.bilibili.com/video/{BV}/?p=3&amp;share_source=qq"),
            VideoRef(BV, 3),
        )
        self.assertEqual(parse_video_ref("av170001?p=2"), VideoRef("av170001", 2))
        self.assertEqual(parse_video_ref(f"www.bilibili.com/video/{BV}"), VideoRef(BV, 1))

    def test_reject_bad_hosts_credentials_paths_and_ports(self):
        invalid = [
            f"https://evil.example/video/{BV}",
            f"https://bilibili.com.evil.example/video/{BV}",
            f"https://evil.example/?next=https://www.bilibili.com/video/{BV}",
            f"https://www.bilibili.com@evil.example/video/{BV}",
            f"https://user:secret@www.bilibili.com/video/{BV}",
            f"https://www.bilibili.com:444/video/{BV}",
            f"https://127.0.0.1/video/{BV}",
            f"https://www.bilibili.com/read/{BV}",
            f"https://www.bilibili.com/video/{BV}/extra",
            f"https://www.bilibili.com/video/{BV}?p=0",
            f"https://www.bilibili.com/video/{BV}?p=2&p=3",
            f"https://www.bilibili.com/video/{BV}?p=2.5",
            f"prefix-{BV}",
        ]
        for value in invalid:
            with self.subTest(value=value):
                self.assertIsNone(parse_video_ref(value))

    def test_nested_qq_json_and_html_escapes(self):
        payload = [
            {
                "type": "json",
                "data": {
                    "data": json.dumps(
                        {
                            "meta": {
                                "detail_1": {
                                    "qqdocurl": f"https:\\/\\/www.bilibili.com\\/video\\/{BV}?p=2&amp;from=qq"
                                }
                            }
                        }
                    )
                },
            }
        ]
        candidates = extract_candidates(payload)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(parse_video_ref(candidates[0]), VideoRef(BV, 2))

    def test_ids_deduplicate_but_keep_distinct_pages(self):
        values = extract_candidates(
            f"看 {BV} https://www.bilibili.com/video/{BV} 然后 https://www.bilibili.com/video/{BV}?p=2 av170001 b23.tv/abc"
        )
        self.assertEqual(len(values), 4)
        self.assertEqual(parse_video_ref(values[1]), VideoRef(BV, 2))
        self.assertEqual(values[-1], "https://b23.tv/abc")

    def test_does_not_extract_identifiers_from_evil_url(self):
        self.assertEqual(extract_candidates(f"https://evil.example/?v={BV}&a=av170001"), [])
        self.assertEqual(
            extract_candidates(f"https://www.bilibili.com/read/anything?next={BV}"), []
        )
        self.assertEqual(extract_candidates(f"javascript://evil.example/{BV}"), [])
        self.assertEqual(extract_candidates(f"evil.example/?v={BV}"), [])
        self.assertEqual(extract_candidates(f"{BV}?p=0"), [])

    def test_bound_candidate_count_and_cyclic_payload(self):
        payload = [" ".join(f"av{number}" for number in range(1, 20))]
        payload.append(payload)
        self.assertEqual(extract_candidates(payload), ["av1", "av2", "av3", "av4", "av5"])
        cycle = []
        cycle.append(cycle)
        self.assertEqual(extract_candidates(cycle), [])


class RedirectTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_link_needs_no_request(self):
        session = Session([])
        self.assertEqual(await resolve_video_ref(BV, session), VideoRef(BV))
        self.assertEqual(session.calls, [])

    async def test_resolve_page_and_disable_automatic_redirects(self):
        session = Session(
            [Response(302, "/next"), Response(302, f"https://www.bilibili.com/video/{BV}?p=4")]
        )
        self.assertEqual(await resolve_video_ref("https://b23.tv/start", session), VideoRef(BV, 4))
        self.assertEqual(len(session.calls), 2)
        self.assertTrue(all(kwargs["allow_redirects"] is False for _, kwargs in session.calls))

    async def test_refuse_external_ip_userinfo_port_and_nonvideo_redirect(self):
        for target in [
            f"https://evil.example/?v={BV}",
            f"https://127.0.0.1/video/{BV}",
            f"https://user@www.bilibili.com/video/{BV}",
            f"https://b23.tv:8443/{BV}",
            f"https://www.bilibili.com/read/{BV}",
            "file:///etc/passwd",
            "//evil.example/path",
        ]:
            with self.subTest(target=target):
                session = Session([Response(302, target)])
                with self.assertRaises(ReaderError) as raised:
                    await resolve_video_ref("https://b23.tv/start", session)
                self.assertEqual(raised.exception.code, "unsafe_redirect")
                self.assertEqual(len(session.calls), 1)

    async def test_four_redirects_allowed_five_rejected(self):
        session = Session(
            [
                Response(302, "/b"),
                Response(302, "/c"),
                Response(302, "/d"),
                Response(302, f"https://www.bilibili.com/video/{BV}"),
            ]
        )
        self.assertEqual(await resolve_video_ref("https://b23.tv/a", session), VideoRef(BV))
        session = Session(
            [
                Response(302, "/b"),
                Response(302, "/c"),
                Response(302, "/d"),
                Response(302, "/e"),
                Response(302, f"https://www.bilibili.com/video/{BV}"),
            ]
        )
        with self.assertRaises(ReaderError) as raised:
            await resolve_video_ref("https://b23.tv/a", session)
        self.assertEqual(raised.exception.code, "too_many_redirects")

    async def test_loop_timeout_and_missing_location(self):
        scenarios = [
            ([Response(302, "/a")], "redirect_loop"),
            ([TimeoutError()], "link_timeout"),
            ([Response(302)], "invalid_redirect"),
            ([Response(200)], "short_link_unresolved"),
        ]
        for responses, code in scenarios:
            with self.subTest(code=code):
                with self.assertRaises(ReaderError) as raised:
                    await resolve_video_ref("https://b23.tv/a", Session(responses))
                self.assertEqual(raised.exception.code, code)

    async def test_cancellation_is_not_replaced_by_network_error(self):
        with self.assertRaises(asyncio.CancelledError):
            await resolve_video_ref("https://b23.tv/a", Session([asyncio.CancelledError()]))


if __name__ == "__main__":
    unittest.main()
