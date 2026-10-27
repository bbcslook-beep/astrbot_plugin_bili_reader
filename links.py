"""Bounded QQ share extraction and allowlisted Bilibili video links."""

from __future__ import annotations

import html
import json
import re
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

from .models import ReaderError, VideoRef

_VIDEO_HOSTS = frozenset({"bilibili.com", "www.bilibili.com", "m.bilibili.com"})
_SHORT_HOSTS = frozenset({"b23.tv", "www.b23.tv"})
_HOSTS = _VIDEO_HOSTS | _SHORT_HOSTS
_IDENTIFIER = r"(?:BV[A-Za-z0-9]{10}|av[1-9][0-9]{0,19})"
_BARE = re.compile(
    rf"(?<![A-Za-z0-9_])({_IDENTIFIER})(?:\?[^\s<>\"'`，。！？；、（）【】]+)?(?![A-Za-z0-9_?])"
)
_VIDEO_PATH = re.compile(rf"^/video/({_IDENTIFIER})/?$")
_SHORT_PATH = re.compile(r"^/[A-Za-z0-9_-]{1,128}/?$")
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"'`，。！？；、（）【】]+")
_NO_SCHEME = re.compile(
    r"(?<![A-Za-z0-9_.:/@-])(?:www\.|m\.)?(?:bilibili\.com|b23\.tv)/[^\s<>\"'`，。！？；、（）【】]+",
    re.IGNORECASE,
)
_DOMAIN_URL = re.compile(
    r"(?<![A-Za-z0-9_.:/@-])(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?::[0-9]+)?[/?][^\s<>\"'`，。！？；、（）【】]+"
)
_TRIM = ".,!?;:，。！？；：、)]}>"


def _url_parts(value: str):
    if not isinstance(value, str) or len(value) > 4096:
        return None
    if any(ord(char) < 33 for char in value) or "\\" in value:
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or parts.hostname not in _HOSTS:
            return None
        if parts.username is not None or parts.password is not None:
            return None
        if parts.port is not None and parts.port != (443 if parts.scheme == "https" else 80):
            return None
        return parts
    except (ValueError, UnicodeError):
        return None


def _page(query: str) -> int | None:
    try:
        values = parse_qs(query, keep_blank_values=True, max_num_fields=100).get("p", ["1"])
    except ValueError:
        return None
    if len(values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,3}", values[0]):
        return None
    return int(values[0])


def parse_video_ref(value: str) -> VideoRef | None:
    """Accept a whole BV/av identifier or an exact video URL, never an embedded ID."""
    if not isinstance(value, str):
        return None
    value = html.unescape(value).strip()
    bare = re.fullmatch(rf"({_IDENTIFIER})(?:\?p=([1-9][0-9]{{0,3}}))?", value)
    if bare:
        return VideoRef(bare[1], int(bare[2] or 1))
    if _NO_SCHEME.fullmatch(value):
        value = "https://" + value
    parts = _url_parts(value)
    if parts is None or parts.hostname not in _VIDEO_HOSTS:
        return None
    path = _VIDEO_PATH.fullmatch(parts.path)
    page = _page(parts.query)
    if not path or page is None:
        return None
    return VideoRef(path[1], page)


def _short_url(value: str) -> str | None:
    value = html.unescape(value).strip()
    if _NO_SCHEME.fullmatch(value):
        value = "https://" + value
    parts = _url_parts(value)
    if parts is not None and parts.hostname in _SHORT_HOSTS and _SHORT_PATH.fullmatch(parts.path):
        return value
    return None


def extract_candidates(payload: Any) -> list[str]:
    """Scan bounded nested JSON/text shares, preserving order and at most five videos.

    All URL spans are masked before looking for naked BV/av identifiers. This is
    essential: ``https://evil.example/?next=BV...`` is not a video reference.
    """
    result: list[str] = []
    seen: set[tuple[Any, ...]] = set()
    stack: list[tuple[Any, int]] = [(payload, 0)]
    visited = 0
    total_chars = 0
    while stack and visited < 300 and len(result) < 5 and total_chars < 100_000:
        value, depth = stack.pop()
        visited += 1
        if depth > 10:
            continue
        if isinstance(value, dict):
            stack.extend((item, depth + 1) for item in reversed(list(value.values())[:100]))
            continue
        if isinstance(value, (list, tuple)):
            stack.extend((item, depth + 1) for item in reversed(value[:100]))
            continue
        if not isinstance(value, str):
            continue
        text = value[:32_768]
        total_chars += len(text)
        for _ in range(2):
            decoded = html.unescape(text)
            if decoded == text:
                break
            text = decoded
        text = text.replace("\\/", "/")
        if text.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(text)
            except (ValueError, RecursionError):
                pass
            else:
                if isinstance(decoded, (list, dict)):
                    stack.append((decoded, depth + 1))
                    continue
        found: list[tuple[int, str]] = []
        masked = list(text)
        for match in _URL.finditer(text):
            candidate = match[0].rstrip(_TRIM)
            if parse_video_ref(candidate) is not None or _short_url(candidate) is not None:
                found.append((match.start(), candidate))
            masked[match.start() : match.end()] = " " * (match.end() - match.start())
        remainder = "".join(masked)
        for match in _DOMAIN_URL.finditer(remainder):
            candidate = match[0].rstrip(_TRIM)
            if parse_video_ref(candidate) is not None or _short_url(candidate) is not None:
                found.append((match.start(), "https://" + candidate))
            masked[match.start() : match.end()] = " " * (match.end() - match.start())
        for match in _BARE.finditer("".join(masked)):
            candidate = match[0].rstrip(_TRIM)
            if parse_video_ref(candidate) is not None:
                found.append((match.start(), candidate))
        for _, candidate in sorted(found, key=lambda item: item[0]):
            ref = parse_video_ref(candidate)
            key = (
                ("video", ref.identifier, ref.page)
                if ref
                else ("short", candidate.split("#", 1)[0])
            )
            if key not in seen:
                seen.add(key)
                result.append(candidate)
                if len(result) >= 5:
                    break
    return result


async def resolve_video_ref(candidate: str, session: Any) -> VideoRef:
    ref = parse_video_ref(candidate)
    if ref is not None:
        return ref
    url = _short_url(candidate)
    if url is None:
        raise ReaderError("invalid_video_link", "这不是有效的 B 站视频链接或 BV/av 号。")
    seen: set[str] = set()
    for redirects in range(5):
        ref = parse_video_ref(url)
        if ref is not None:
            return ref
        if _short_url(url) is None:
            raise ReaderError("unsafe_redirect", "短链接跳转到了不受支持的地址，已停止解析。")
        if url in seen:
            raise ReaderError("redirect_loop", "B 站短链接发生循环跳转。")
        seen.add(url)
        try:
            async with session.get(url, allow_redirects=False, timeout=15) as response:
                if response.status not in {301, 302, 303, 307, 308}:
                    raise ReaderError("short_link_unresolved", "B 站短链接未返回有效的视频跳转。")
                location = response.headers.get("Location", "")
                if not location or len(location) > 4096:
                    raise ReaderError("invalid_redirect", "B 站短链接返回了无效的跳转地址。")
                target = urljoin(url, location)
        except ReaderError:
            raise
        except TimeoutError as exc:
            raise ReaderError("link_timeout", "B 站短链接解析超时，请尝试视频完整链接。") from exc
        except Exception as exc:
            raise ReaderError(
                "link_network", "暂时无法解析 B 站短链接，请尝试视频完整链接。"
            ) from exc
        if _url_parts(target) is None or (
            parse_video_ref(target) is None and _short_url(target) is None
        ):
            raise ReaderError("unsafe_redirect", "短链接跳转到了不受支持的地址，已停止解析。")
        if redirects >= 4:
            raise ReaderError("too_many_redirects", "B 站短链接跳转次数超过上限。")
        url = target
    raise ReaderError("too_many_redirects", "B 站短链接跳转次数超过上限。")
