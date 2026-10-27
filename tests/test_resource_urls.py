"""Resource allowlist regression tests for real Bilibili CDN URL shapes."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.bilibili_client import _cdn_url
from astrbot_plugin_bili_reader.models import ReaderError


class ResourceUrlTests(unittest.TestCase):
    def test_mcdn_nondefault_https_ports_preserve_the_original_endpoint(self):
        for port in (4483, 8082):
            url = (
                f"https://xy1x2x3x4xy.mcdn.bilivideo.cn:{port}/upgcxcode/sample.m4s"
                "?deadline=2000000000&upsig=example%2Fsignature"
            )
            with self.subTest(port=port):
                self.assertEqual(_cdn_url(url), url)

    def test_mcdn_http_is_upgraded_without_changing_its_nondefault_port(self):
        for port in (4483, 8082):
            url = f"http://xy1x2x3x4xy.mcdn.bilivideo.cn:{port}/v1/resource/audio.m4s?key=fake"
            with self.subTest(port=port):
                self.assertEqual(_cdn_url(url), "https:" + url[len("http:") :])

    def test_nondefault_ports_are_limited_to_real_mcdn_child_hosts(self):
        hosts = [
            "mcdn.bilivideo.cn",
            "bilivideo.cn",
            "upos-sz-mirrorcos.bilivideo.com",
            "aisubtitle.hdslb.com",
            "api.bilibili.com",
            "xy1x2x3x4xy.mcdn.bilivideo.com",
            "xymcdn.bilivideo.cn",
            "upos-hz-mirrorakam.akamaized.net",
        ]
        for host in hosts:
            for port in (4483, 8082):
                with self.subTest(host=host, port=port), self.assertRaises(ReaderError):
                    _cdn_url(f"https://{host}:{port}/media")
        for port in (22, 8000, 8080, 8443):
            with self.subTest(port=port), self.assertRaises(ReaderError):
                _cdn_url(f"https://xy1x2x3x4xy.mcdn.bilivideo.cn:{port}/media")

    def test_regular_resource_addresses_keep_the_existing_https_policy(self):
        cases = {
            "//aisubtitle.hdslb.com/bfs/subtitle/a.json": "https://aisubtitle.hdslb.com/bfs/subtitle/a.json",
            "http://upos-sz-mirrorcos.bilivideo.com/audio.m4s": "https://upos-sz-mirrorcos.bilivideo.com/audio.m4s",
            "https://xy1x2x3x4xy.mcdn.bilivideo.cn/audio.m4s": "https://xy1x2x3x4xy.mcdn.bilivideo.cn/audio.m4s",
        }
        for original, expected in cases.items():
            with self.subTest(original=original):
                self.assertEqual(_cdn_url(original), expected)

    def test_only_the_specific_bilibili_overseas_akamai_host_is_allowed(self):
        address = "https://upos-hz-mirrorakam.akamaized.net/upgcxcode/audio.m4s?upsig=fake"
        self.assertEqual(_cdn_url(address), address)
        self.assertEqual(_cdn_url(address.replace("https:", "http:", 1)), address)
        for host in (
            "akamaized.net",
            "other.akamaized.net",
            "prefix.upos-hz-mirrorakam.akamaized.net",
            "upos-hz-mirrorakam.akamaized.net.evil.example",
        ):
            with self.subTest(host=host), self.assertRaises(ReaderError):
                _cdn_url(f"https://{host}/media")

    def test_host_boundary_ip_literal_and_userinfo_cannot_bypass_the_allowlist(self):
        addresses = [
            "https://xy1x2x3x4xy.mcdn.bilivideo.cn.evil.example:4483/media",
            "https://notbilivideo.cn:4483/media",
            "https://127.0.0.1:4483/media",
            "https://[::1]:4483/media",
            "https://user:password@xy1x2x3x4xy.mcdn.bilivideo.cn:4483/media",
            "https://xy1x2x3x4xy.mcdn.bilivideo.cn@evil.example:4483/media",
        ]
        for address in addresses:
            with self.subTest(address=address), self.assertRaises(ReaderError):
                _cdn_url(address)

    def test_unsafe_resource_errors_never_expose_signed_paths_or_userinfo(self):
        addresses = [
            "https://evil.example/private-video-path.m4s?upsig=private-query-token",
            "https://private-user:private-password@upos-sz-mirrorcos.bilivideo.com/private-video-path.m4s?upsig=private-query-token",
            "https://xy1x2x3x4xy.mcdn.bilivideo.cn:22/private-video-path.m4s?upsig=private-query-token",
        ]
        for address in addresses:
            with self.subTest(address=address):
                with self.assertRaises(ReaderError) as raised:
                    _cdn_url(address)
                self.assertEqual(raised.exception.code, "unsafe_url")
                message = str(raised.exception)
                for secret in (
                    "private-video-path",
                    "private-query-token",
                    "private-user",
                    "private-password",
                    "upsig=",
                ):
                    self.assertNotIn(secret, message)


if __name__ == "__main__":
    unittest.main()
