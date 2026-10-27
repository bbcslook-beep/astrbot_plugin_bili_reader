"""Read-only Bilibili access with private QR login and bounded CDN downloads.

The passport flow follows the documented MIT dsh-bili-scroll login approach;
this transport is implemented independently for an asynchronous AstrBot plugin.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import getpass
import hmac
import html
import io
import json
import math
import os
import re
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import aiohttp
import qrcode
from bilibili_api import Credential, search, video
from bilibili_api.exceptions import NetworkException

from .models import ReaderError, Segment, Transcript, VideoInfo, VideoRef

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"
_GENERATE = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
_POLL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
_NAV = "https://api.bilibili.com/x/web-interface/nav"
_SPI = "https://api.bilibili.com/x/frontend/finger/spi"
_CDN_ROOTS = ("bilibili.com", "hdslb.com", "bilivideo.com", "bilivideo.cn")
# Bilibili also returns this specific overseas CDN, not arbitrary Akamai tenants.
_CDN_EXACT_HOSTS = {"upos-hz-mirrorakam.akamaized.net"}
_MCDN_PORTS = {4483, 8082}
_COOKIE_FIELDS = {
    "SESSDATA": "sessdata",
    "bili_jct": "bili_jct",
    "DedeUserID": "dedeuserid",
    "buvid3": "buvid3",
    "buvid4": "buvid4",
}


def _safe_error(exc: Exception, action: str) -> ReaderError:
    """Never include library exceptions: their raw responses can contain secrets."""
    if isinstance(exc, ReaderError):
        if exc.code == "unsafe_url" and not exc.action:
            return ReaderError(exc.code, f"{action}：{exc.message}", action=action)
        return exc
    is_http_error = isinstance(exc, (aiohttp.ClientResponseError, NetworkException))
    # aiohttp's deprecated .code aliases HTTP .status; it is not a Bilibili API code.
    code = None if is_http_error else getattr(exc, "code", None)
    if type(code) is not int or not -(2**31) <= code < 2**31:
        code = None
    status = getattr(exc, "status", None) if is_http_error else None
    if type(status) is not int or not 100 <= status <= 599:
        status = None

    def failure(category: str, message: str) -> ReaderError:
        diagnostic = f"（API代码{code}）" if code is not None else ""
        if status is not None:
            diagnostic += f"（HTTP状态{status}）"
        return ReaderError(
            category,
            f"{action}：{message}{diagnostic}",
            action=action,
            upstream_code=code,
            http_status=status,
        )

    if code in {-101, -111}:
        return failure("auth_required", "B站登录已失效，请管理员重新扫码。")
    if code in {-352, -412}:
        return failure("risk_control", "B站暂时触发访问验证，请稍后再试。")
    if code == -509:
        return failure("rate_limited", "B站请求过于频繁，请稍后再试。")
    if code in {-404, 62002, 62012, 10015002}:
        return failure(
            "video_unavailable",
            "B站未允许当前运行环境访问该视频，可能涉及地区或版权、账号权限，或视频已不可见。"
            "浏览器可观看时，请核对AstrBot与浏览器的网络/代理出口及登录账号是否一致；仅凭此响应无法确定具体原因。",
        )
    if status == 412:
        return failure("risk_control", "B站暂时触发访问验证，请检查当前网络或代理出口，稍后再试。")
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return failure("timeout", "请求超时，请稍后再试。")
    if isinstance(exc, (aiohttp.ClientError, NetworkException)):
        return failure("network_error", "网络请求失败，请稍后再试。")
    return failure("bilibili_error", "请求失败，请稍后再试或检查账号状态。")


def _cdn_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 16384 or any(c in value for c in "\r\n\x00"):
        raise ReaderError("unsafe_url", "B站返回了不可用的资源地址。")
    if value.startswith("//"):
        value = "https:" + value
    node = "地址格式异常"
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
        # Diagnostics expose only a hostname/port, never signed paths, queries or user info.
        if re.fullmatch(r"[a-z0-9.-]{1,253}", host):
            node = host
        port = parts.port
        if port is not None and node != "地址格式异常":
            node += f":{port}"
        valid_host = host in _CDN_EXACT_HOSTS or any(
            host == root or host.endswith("." + root) for root in _CDN_ROOTS
        )
        valid_port = port in {None, 80, 443} or (
            host.endswith(".mcdn.bilivideo.cn") and port in _MCDN_PORTS
        )
        if (
            parts.scheme not in {"http", "https"}
            or not valid_host
            or parts.username
            or parts.password
            or not valid_port
        ):
            raise ValueError
        # Bilibili sometimes returns HTTP CDN links. Never send them over HTTP.
        netloc = host if port in {None, 80} else f"{host}:{port}"
        return urlunsplit(("https", netloc, parts.path, parts.query, ""))
    except (ValueError, UnicodeError):
        raise ReaderError(
            "unsafe_url", f"B站返回了暂未支持或不可信的资源节点（{node}），已拦截。"
        ) from None


class BilibiliClient:
    def __init__(self, data_dir: Path, timeout: float = 45):
        self.data_dir = Path(data_dir)
        self.timeout = max(1.0, float(timeout))
        self._credential_file = self.data_dir / "credential.json"
        self._session: aiohttp.ClientSession | None = None
        self._credentials: dict[str, str] = {}
        self._credential_present = False
        self._status: dict[str, Any] = {}
        self._auth_lock = asyncio.Lock()
        self._auth_version = 0
        self._login_key = ""
        self._login_expires = 0.0

    async def start(self) -> None:
        if self._session is not None and not self._session.closed:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._credential_present = self._credential_file.exists()
        self._credentials = {}
        if self._credential_present:
            try:
                if (
                    self._credential_file.is_symlink()
                    or self._credential_file.stat().st_size > 32768
                ):
                    raise ValueError
                data = json.loads(self._credential_file.read_text(encoding="utf-8"))
                self._credentials = self._validate_credentials(data)
            except (OSError, ValueError, TypeError, ReaderError):
                self._credentials = {}
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self.timeout),
            headers={"User-Agent": _UA, "Referer": "https://www.bilibili.com/"},
            cookie_jar=aiohttp.DummyCookieJar(),
        )

    async def close(self) -> None:
        self._login_key = ""
        self._login_expires = 0.0
        if self._session is not None:
            await self._session.close()
            self._session = None

    @staticmethod
    def _validate_credentials(data: Any) -> dict[str, str]:
        if not isinstance(data, dict):
            raise ReaderError("credential_invalid", "登录凭证不完整，请重新扫码。")
        if any(not isinstance(data.get(name, ""), str) for name in _COOKIE_FIELDS.values()):
            raise ReaderError("credential_invalid", "登录凭证格式异常，请重新扫码。")
        result = {name: data.get(name) or "" for name in _COOKIE_FIELDS.values()}
        if (
            not result["sessdata"]
            or not result["bili_jct"]
            or re.fullmatch(r"[0-9]+", result["dedeuserid"]) is None
            or any(
                len(v) > 8192 or any(ord(c) < 32 or ord(c) == 127 for c in v)
                for v in result.values()
            )
        ):
            raise ReaderError("credential_invalid", "登录凭证不完整，请重新扫码。")
        return result

    @staticmethod
    def _harden_file(path: Path) -> None:
        if os.name == "nt":
            account = getpass.getuser()
            domain = os.environ.get("USERDOMAIN", "")
            if domain and "\\" not in account:
                account = domain + "\\" + account
            result = subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", account + ":F"],
                check=False,
                capture_output=True,
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode != 0:
                raise OSError("private permissions unavailable")
        else:
            path.chmod(0o600)

    def _save_credentials(self, data: dict[str, str]) -> None:
        validated = self._validate_credentials(data)
        temporary: Path | None = None
        try:
            fd, name = tempfile.mkstemp(prefix=".credential-", suffix=".tmp", dir=self.data_dir)
            temporary = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                self._harden_file(temporary)
                json.dump(validated, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self._credential_file)
        except (OSError, subprocess.SubprocessError):
            raise ReaderError(
                "credential_storage", "无法安全保存登录凭证，请检查插件数据目录权限。"
            ) from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _cookies(self) -> dict[str, str]:
        return {
            name: self._credentials[field]
            for name, field in _COOKIE_FIELDS.items()
            if self._credentials.get(field)
        }

    def _credential(self) -> Credential:
        return Credential(**self._credentials)

    async def _read_json(self, response: aiohttp.ClientResponse, limit: int) -> dict[str, Any]:
        if response.status != 200:
            code = "rate_limited" if response.status == 429 else "network_error"
            raise ReaderError(code, "B站资源请求失败，请稍后再试。")
        raw = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            raw.extend(chunk)
            if len(raw) > limit:
                raise ReaderError("response_too_large", "B站返回的数据超过处理上限。")
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ReaderError("invalid_response", "B站返回的数据格式异常。") from None
        if not isinstance(payload, dict):
            raise ReaderError("invalid_response", "B站返回的数据格式异常。")
        return payload

    async def _api_get(
        self, url: str, *, params: dict | None = None, authenticated: bool = False
    ) -> tuple[dict, dict[str, str]]:
        await self.start()
        try:
            async with self._session.get(  # type: ignore[union-attr]
                url,
                params=params,
                cookies=self._cookies() if authenticated else {},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=self.timeout),
            ) as response:
                payload = await self._read_json(response, 1024 * 1024)
                cookies = {
                    field: response.cookies[name].value
                    for name, field in _COOKIE_FIELDS.items()
                    if name in response.cookies
                }
            if payload.get("code") != 0:
                code = payload.get("code")
                if code == -101:
                    raise ReaderError("auth_required", "B站登录已失效，请管理员重新扫码。")
                if code in {-352, -412}:
                    raise ReaderError("risk_control", "B站暂时需要访问验证，请稍后再试。")
                raise ReaderError("bilibili_error", "B站接口暂时不可用，请稍后再试。")
            if not isinstance(payload.get("data"), dict):
                raise ReaderError("invalid_response", "B站返回的数据格式异常。")
            return payload["data"], cookies
        except (aiohttp.ClientError, TimeoutError, ReaderError, ValueError, TypeError) as exc:
            raise _safe_error(exc, "访问B站") from None

    async def login_start(self) -> dict[str, Any]:
        await self.start()
        async with self._auth_lock:
            self._login_key = ""
            self._login_expires = 0.0
            data, _ = await self._api_get(_GENERATE, params={"source": "main-fe-header"})
            key, url = data.get("qrcode_key"), data.get("url")
            if (
                not isinstance(key, str)
                or not key
                or len(key) > 512
                or not key.isascii()
                or not isinstance(url, str)
            ):
                raise ReaderError("login_failed", "生成登录二维码失败，请重试。")
            _cdn_url(url)  # QR content must also be a Bilibili HTTPS destination.
            output = io.BytesIO()
            qrcode.make(url).save(output, format="PNG")
            self._login_key = key
            self._login_expires = time.monotonic() + 180
            return {
                "key": key,
                "url": url,
                "expires_in": 180,
                "qr_image": "data:image/png;base64,"
                + base64.b64encode(output.getvalue()).decode("ascii"),
            }

    async def login_poll(self, key: str) -> dict[str, Any]:
        await self.start()
        async with self._auth_lock:
            if (
                not isinstance(key, str)
                or len(key) > 512
                or not key.isascii()
                or not self._login_key
                or not hmac.compare_digest(key, self._login_key)
                or time.monotonic() >= self._login_expires
            ):
                return {"state": "expired"}
            data, cookies = await self._api_get(
                _POLL, params={"qrcode_key": key, "source": "main-fe-header"}
            )
            code = data.get("code")
            if type(code) is not int:
                raise ReaderError("login_failed", "登录状态异常，请重新生成二维码。")
            state = {86101: "waiting", 86090: "scanned", 86038: "expired"}.get(code)
            if state:
                if state == "expired":
                    self._login_key = ""
                return {"state": state}
            if code != 0:
                raise ReaderError("login_failed", "登录状态异常，请重新生成二维码。")
            validated = self._validate_credentials(cookies)
            if not validated.get("buvid3"):
                try:
                    fingerprint, _ = await self._api_get(_SPI)
                    candidate = fingerprint.get("b_3")
                    if isinstance(candidate, str):
                        validated["buvid3"] = candidate
                except ReaderError:
                    pass
            validated = self._validate_credentials(validated)
            await asyncio.to_thread(self._save_credentials, validated)
            self._credentials = validated
            self._credential_present = True
            self._auth_version += 1
            self._login_key = ""
            self._login_expires = 0.0
            self._status = {
                "has_credential": True,
                "logged_in": True,
                "username": "",
                "uid": validated["dedeuserid"],
                "status": "logged_in",
                "checked_at": time.time(),
            }
            return {"state": "ok", **await self.account_status(refresh=True)}

    async def account_status(self, refresh: bool = False) -> dict[str, Any]:
        await self.start()
        if not self._credentials:
            return {
                "has_credential": self._credential_present,
                "logged_in": False,
                "username": "",
                "uid": "",
                "status": "invalid_credential" if self._credential_present else "not_logged_in",
                "checked_at": None,
            }
        if not refresh:
            return dict(
                self._status
                or {
                    "has_credential": True,
                    "logged_in": None,
                    "username": "",
                    "uid": self._credentials["dedeuserid"],
                    "status": "unchecked",
                    "checked_at": None,
                }
            )
        version = self._auth_version
        status = {
            "has_credential": True,
            "logged_in": None,
            "username": "",
            "uid": self._credentials["dedeuserid"],
            "status": "unknown",
            "checked_at": time.time(),
        }
        try:
            data, _ = await self._api_get(_NAV, authenticated=True)
            logged_in = data.get("isLogin") is True
            status.update(logged_in=logged_in, status="logged_in" if logged_in else "expired")
            if logged_in:
                status.update(
                    username=str(data.get("uname") or "")[:128],
                    uid=str(data.get("mid") or status["uid"]),
                )
        except ReaderError as exc:
            if exc.code == "auth_required":
                status.update(logged_in=False, status="expired")
            elif exc.code == "risk_control":
                status["status"] = "risk_control"
        if version != self._auth_version:
            return await self.account_status(refresh=False)
        self._status = status
        return dict(status)

    async def logout(self) -> None:
        await self.start()
        async with self._auth_lock:
            try:
                self._credential_file.unlink(missing_ok=True)
            except OSError:
                raise ReaderError(
                    "credential_storage", "无法删除本地凭证，请检查数据目录权限。"
                ) from None
            self._credentials = {}
            self._credential_present = False
            self._status = {}
            self._auth_version += 1
            self._login_key = ""
            self._login_expires = 0.0

    def _video(self, identifier: str):
        if re.fullmatch(r"BV[0-9A-Za-z]{10}", identifier):
            return video.Video(bvid=identifier, credential=self._credential())
        if re.fullmatch(r"av[1-9][0-9]{0,19}", identifier, re.IGNORECASE):
            return video.Video(aid=int(identifier[2:]), credential=self._credential())
        raise ReaderError("invalid_video", "视频编号格式不正确。")

    async def _call(self, awaitable, action: str):
        try:
            return await asyncio.wait_for(awaitable, timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 -- sanitize arbitrary upstream exceptions that may contain cookies.
            raise _safe_error(exc, action) from None

    async def get_video(self, ref: VideoRef) -> VideoInfo:
        await self.start()
        if type(ref.page) is not int or ref.page < 1:
            raise ReaderError("invalid_page", "视频分P编号必须大于0。")
        try:
            raw = await self._call(self._video(ref.identifier).get_info(), "获取视频信息")
            pages = raw.get("pages") or [
                {"cid": raw.get("cid"), "duration": raw.get("duration"), "part": ""}
            ]
            if not isinstance(pages, list) or ref.page > len(pages):
                raise ReaderError("invalid_page", "这条视频没有所选的分P。")
            part = pages[ref.page - 1]
            duration = float(
                part.get("duration") or (raw.get("duration") if len(pages) == 1 else 0) or 0
            )
            bvid, aid, cid = str(raw["bvid"]), int(raw["aid"]), int(part["cid"])
            if (
                not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid)
                or min(aid, cid) <= 0
                or not math.isfinite(duration)
            ):
                raise ValueError
            return VideoInfo(
                bvid=bvid,
                aid=aid,
                cid=cid,
                page=ref.page,
                title=str(raw.get("title") or "未命名视频")[:512],
                author=str((raw.get("owner") or {}).get("name") or "")[:128],
                duration=max(0, duration),
                pages=len(pages),
                part_title=str(part.get("part") or "")[:512],
                description=str(raw.get("desc") or "")[:4000],
            )
        except ReaderError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ReaderError("invalid_response", "B站返回的视频信息不完整。") from None

    async def search_videos(
        self, keyword: str, lookback_days: int = 3, limit: int = 8, order: str = "pubdate"
    ) -> list[dict[str, Any]]:
        """Search a bounded number of signed API pages and return recent plain metadata."""
        await self.start()
        if not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 200:
            raise ReaderError("invalid_keyword", "搜索关键词不能为空或超过200字。")
        if any(ord(char) < 32 for char in keyword):
            raise ReaderError("invalid_keyword", "搜索关键词中不能包含控制字符。")
        if type(lookback_days) is not int or not 1 <= lookback_days <= 30:
            raise ReaderError("invalid_search_limit", "搜索时间范围必须是1至30天。")
        if type(limit) is not int or not 1 <= limit <= 40:
            raise ReaderError("invalid_search_limit", "搜索候选数必须是1至40。")
        orders = {
            "pubdate": search.OrderVideo.PUBDATE,
            "totalrank": search.OrderVideo.TOTALRANK,
            "click": search.OrderVideo.CLICK,
        }
        if order not in orders:
            raise ReaderError("invalid_search_order", "不支持的搜索排序方式。")

        def plain(value: Any, max_length: int) -> str:
            value = html.unescape(html.unescape(str(value or "")))
            value = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>", "", value)
            value = re.sub(r"<[^>]*>", "", value)
            return " ".join(value.split())[:max_length]

        now = time.time()
        cutoff = now - lookback_days * 86400
        page_size = max(20, min(50, limit))
        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page in range(1, 4):
            payload = await self._call(
                search.search_by_type(
                    keyword=keyword.strip(),
                    search_type=search.SearchObjectType.VIDEO,
                    order_type=orders[order],
                    page=page,
                    page_size=page_size,
                ),
                "搜索B站视频",
            )
            if not isinstance(payload, dict):
                raise ReaderError("invalid_response", "B站搜索结果格式异常。")
            rows = payload.get("result")
            if rows is None and payload.get("numResults") == 0:
                return found
            if not isinstance(rows, list):
                raise ReaderError("invalid_response", "B站搜索结果缺少视频列表。")
            if not rows:
                break
            dates = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                bvid = row.get("bvid")
                if not isinstance(bvid, str) or re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid) is None:
                    continue
                try:
                    published = int(row.get("pubdate") or 0)
                    if published <= 0:
                        continue
                    dates.append(published)
                    if not cutoff <= published <= now + 300 or bvid in seen:
                        continue
                    raw_duration = row.get("duration")
                    if isinstance(raw_duration, str) and ":" in raw_duration:
                        parts = raw_duration.strip().split(":")
                        if len(parts) not in {2, 3} or any(
                            not part.strip().isdecimal() for part in parts
                        ):
                            continue
                        duration = sum(
                            int(part) * 60**index for index, part in enumerate(reversed(parts))
                        )
                    else:
                        duration = float(raw_duration or 0)
                    if not math.isfinite(duration) or duration < 0:
                        continue
                except (TypeError, ValueError, OverflowError):
                    continue
                seen.add(bvid)
                found.append(
                    {
                        "bvid": bvid,
                        "title": plain(row.get("title"), 512),
                        "author": plain(row.get("author"), 128),
                        "published_at": published,
                        "duration": duration,
                        "url": f"https://www.bilibili.com/video/{bvid}",
                        "description": plain(row.get("description"), 2000),
                    }
                )
                if len(found) >= limit:
                    break
            if len(found) >= limit:
                break
            if order == "pubdate" and dates and max(dates) < cutoff:
                break
            pages = payload.get("numPages")
            if isinstance(pages, int) and pages > 0 and page >= pages:
                break
        if order == "pubdate":
            found.sort(key=lambda item: item["published_at"], reverse=True)
        return found[:limit]

    @contextlib.asynccontextmanager
    async def _cdn_response(
        self, url: str, *, range_request: bool = False
    ) -> AsyncIterator[aiohttp.ClientResponse]:
        await self.start()
        current = _cdn_url(url)
        for _ in range(5):
            async with self._session.get(  # type: ignore[union-attr]
                current,
                allow_redirects=False,
                headers={"Range": "bytes=0-", "Accept-Encoding": "identity"}
                if range_request
                else {},
                timeout=aiohttp.ClientTimeout(total=self.timeout),
            ) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.headers.get("Location", "")
                    if not location:
                        raise ReaderError("invalid_response", "资源跳转地址缺失。")
                    current = _cdn_url(urljoin(current, location))
                    continue
                yield response
                return
        raise ReaderError("too_many_redirects", "资源跳转次数过多，请稍后再试。")

    async def get_subtitle(self, info: VideoInfo) -> Transcript | None:
        await self.start()
        if not self._credentials:
            raise ReaderError("auth_required", "读取字幕前请管理员扫码登录B站。")
        player = await self._call(
            self._video(info.bvid).get_player_info(cid=info.cid), "获取字幕列表"
        )
        if not isinstance(player, dict) or not isinstance(player.get("subtitle"), dict):
            raise ReaderError("invalid_response", "B站没有返回有效的字幕列表。")
        subtitle = player["subtitle"]
        tracks = subtitle.get("subtitles")
        if not isinstance(tracks, list):
            raise ReaderError("invalid_response", "B站字幕列表格式异常。")
        if not tracks:
            if player.get("need_login_subtitle") or subtitle.get("need_login_subtitle"):
                raise ReaderError("auth_required", "该字幕需要有效登录，请管理员检查B站账号状态。")
            checked_at = self._status.get("checked_at") or 0
            status = self._status
            if status.get("logged_in") is not True or time.time() - checked_at >= 300:
                status = await self.account_status(refresh=True)
            if status.get("logged_in") is not True:
                if status.get("status") == "expired":
                    raise ReaderError(
                        "auth_required", "B站登录已失效，不能确定是否有字幕，请管理员重新扫码。"
                    )
                raise ReaderError("subtitle_auth_unknown", "暂时无法验证字幕访问权限，请稍后重试。")
            return None

        def rank(track: dict) -> tuple[int, int]:
            language = str(track.get("lan") or "").lower()
            ai = language.startswith("ai-")
            chinese = language.removeprefix("ai-").startswith("zh")
            return (
                0 if chinese and not ai else 1 if chinese else 2 if not ai else 3,
                len(language),
            )

        if any(not isinstance(track, dict) for track in tracks):
            raise ReaderError("invalid_response", "B站字幕轨信息异常。")
        target = min(tracks, key=rank)
        try:
            async with self._cdn_response(target.get("subtitle_url", "")) as response:
                payload = await self._read_json(response, 8 * 1024 * 1024)
        except (aiohttp.ClientError, TimeoutError, ReaderError) as exc:
            raise _safe_error(exc, "下载字幕") from None
        body = payload.get("body")
        if not isinstance(body, list):
            raise ReaderError("invalid_response", "B站字幕内容格式异常。")
        segments = []
        try:
            for item in body:
                text = str(item.get("content") or "").strip()
                start, end = float(item["from"]), float(item["to"])
                if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start:
                    raise ValueError
                if text:
                    segments.append(Segment(start, end, text))
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ReaderError("invalid_response", "B站字幕时间轴格式异常。") from None
        if not segments:
            raise ReaderError("empty_subtitle", "B站返回了一条空字幕轨，请重试或使用音频转写。")
        segments.sort(key=lambda segment: segment.start)
        language = str(target.get("lan") or "")
        return Transcript(
            source="subtitle_ai" if language.startswith("ai-") else "subtitle_manual",
            language=language,
            segments=segments,
            complete=True,
            note=f"第{info.page}P的平台字幕；仅包含字幕文字，不代表画面内容。",
        )

    async def download_audio(self, info: VideoInfo, destination: Path, max_bytes: int) -> Path:
        await self.start()
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ReaderError("invalid_limit", "音频大小上限无效。")
        payload = await self._call(
            self._video(info.bvid).get_download_url(cid=info.cid), "获取音频地址"
        )
        dash = payload.get("dash") if isinstance(payload, dict) else None
        streams = dash.get("audio") if isinstance(dash, dict) else None
        if not isinstance(streams, list) or not streams:
            raise ReaderError(
                "audio_unavailable", "这条视频没有可用的独立音频流，可能受访问权限限制。"
            )
        streams = [item for item in streams if isinstance(item, dict)]
        try:
            streams.sort(key=lambda item: float(item.get("bandwidth") or 0))
        except (TypeError, ValueError):
            raise ReaderError("invalid_response", "B站音频流信息格式异常。") from None
        urls = []
        for item in streams:
            candidates = [item.get("baseUrl") or item.get("base_url")]
            backups = item.get("backupUrl") or item.get("backup_url") or []
            if isinstance(backups, list):
                candidates.extend(backups)
            for url in candidates:
                if isinstance(url, str) and url not in urls:
                    urls.append(url)
        return await self._download_media_urls(urls, destination, max_bytes, kind="audio")

    async def get_snapshot(self, info: VideoInfo) -> dict:
        """Fetch the current CID's public storyboard, never silently choose another P."""
        await self.start()
        payload = await self._call(
            self._video(info.bvid).get_video_snapshot(cid=info.cid, json_index=True, pvideo=False),
            "获取视频故事板",
        )
        if not isinstance(payload, dict):
            raise ReaderError("snapshot_unavailable", "B站没有返回可用的视频故事板。")
        return payload

    async def download_snapshot_asset(self, url: str, max_bytes: int = 12 * 1024 * 1024) -> bytes:
        """Download one bounded storyboard image/index through the existing CDN policy."""
        if type(max_bytes) is not int or not 0 < max_bytes <= 16 * 1024 * 1024:
            raise ReaderError("invalid_limit", "故事板资源大小上限无效。")
        try:
            async with self._cdn_response(url) as response:
                if response.status != 200:
                    raise ReaderError("snapshot_download", "故事板资源暂时不可访问。")
                if response.content_length is not None and response.content_length > max_bytes:
                    raise ReaderError("snapshot_too_large", "故事板资源超过大小上限。")
                mime = response.headers.get("Content-Type", "").lower()
                if "text/" in mime or "json" in mime:
                    raise ReaderError("invalid_snapshot", "故事板返回了无效内容。")
                chunks = []
                size = 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > max_bytes:
                        raise ReaderError("snapshot_too_large", "故事板资源超过大小上限。")
                    chunks.append(chunk)
                if not size:
                    raise ReaderError("invalid_snapshot", "故事板资源为空。")
                return b"".join(chunks)
        except (ReaderError, aiohttp.ClientError, TimeoutError, OSError) as exc:
            raise _safe_error(exc, "获取故事板资源") from None

    async def download_video(self, info: VideoInfo, destination: Path, max_bytes: int) -> Path:
        """Prefer real 1080-class pixels, retaining bounded lower-quality fallbacks."""
        await self.start()
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ReaderError("invalid_limit", "视频大小上限无效。")
        payload = await self._call(
            self._video(info.bvid).get_download_url(cid=info.cid), "获取画面视频地址"
        )
        dash = payload.get("dash") if isinstance(payload, dict) else None
        tracks = dash.get("video") if isinstance(dash, dict) else None
        urls = []
        track_groups = {}
        if isinstance(tracks, list):
            ranked = []
            for item in tracks[:100]:
                if not isinstance(item, dict):
                    continue
                try:
                    dimensions = [
                        float(item[name]) for name in ("width", "height") if item.get(name)
                    ]
                    if any(
                        not math.isfinite(value) or not 1 <= value <= 8192 for value in dimensions
                    ):
                        continue
                    # Portrait streams advertise a tall height; their short edge is
                    # the comparable quality measure, just as for landscape video.
                    short_edge = (
                        min(dimensions)
                        if dimensions
                        else {
                            6: 240,
                            16: 360,
                            32: 480,
                            64: 720,
                            74: 720,
                            80: 1080,
                            112: 1080,
                            116: 1080,
                            120: 2160,
                            125: 2160,
                            126: 2160,
                            127: 4320,
                        }.get(int(item.get("id") or 0), 480)
                    )
                except (ValueError, TypeError, OverflowError):
                    continue
                avc = (
                    str(item.get("codecs", "")).lower().startswith(("avc", "h264"))
                    or item.get("codecid") == 7
                )
                # Resolution takes priority over codec compatibility. Do not choose
                # a 480p AVC track when the account can obtain a 1080p AV1 track.
                # Equally distant oversize streams lose to smaller ones so an
                # ordinary 720p alternative does not needlessly download 1440p/4K.
                rank = (abs(short_edge - 1080), short_edge > 1080, not avc)
                ranked.append((rank, item))
            for group, (_, item) in enumerate(sorted(ranked, key=lambda entry: entry[0])):
                candidates = [item.get("baseUrl") or item.get("base_url")]
                backups = item.get("backupUrl") or item.get("backup_url") or []
                if isinstance(backups, list):
                    candidates.extend(backups[:10])

                # Prefer ordinary CDN backups only within this same quality track.
                # Sorting every URL together would demote a high-quality PCDN
                # source below an unrelated lower-quality ordinary CDN source.
                def is_pcdn(url):
                    try:
                        return (urlsplit(url).hostname or "").endswith(".mcdn.bilivideo.cn")
                    except (ValueError, TypeError):
                        return True

                candidates = sorted(
                    (url for url in candidates if isinstance(url, str)), key=is_pcdn
                )
                for url in candidates:
                    if url not in track_groups:
                        urls.append(url)
                        track_groups[url] = group
        if not urls and isinstance(payload, dict):
            parts = payload.get("durl")
            # A first chunk of a multipart progressive stream is not this whole CID.
            if isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict):
                candidates = [parts[0].get("url")]
                if isinstance(parts[0].get("backup_url"), list):
                    candidates.extend(parts[0]["backup_url"][:10])
                urls = [url for url in candidates if isinstance(url, str)]
        return await self._download_media_urls(
            urls, destination, max_bytes, kind="video", track_groups=track_groups or None
        )

    async def _download_media_urls(
        self,
        urls: list[str],
        destination: Path,
        max_bytes: int,
        *,
        kind: str,
        track_groups: dict[str, int] | None = None,
    ) -> Path:
        """Share Range, backup, temporary-file and credential boundaries across media types."""
        label = "音频" if kind == "audio" else "视频画面"
        if not urls:
            raise ReaderError(f"{kind}_unavailable", f"B站没有返回可用的{label}地址。")
        valid_urls = []
        normalized_groups = {}
        rejected = None
        for url in urls:
            try:
                normalized = _cdn_url(url)
            except ReaderError as exc:
                rejected = rejected or exc
                continue
            if normalized not in valid_urls:
                valid_urls.append(normalized)
                if track_groups is not None and url in track_groups:
                    normalized_groups[normalized] = track_groups[url]
        if not valid_urls:
            raise _safe_error(rejected, f"下载{label}") from None
        # Video tracks have already sorted their own backups without losing quality
        # order. Audio/progressive URLs remain interchangeable CDN alternatives.
        if not track_groups:
            valid_urls.sort(key=lambda url: urlsplit(url).hostname.endswith(".mcdn.bilivideo.cn"))
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        last_error = ReaderError(f"{kind}_download", f"下载{label}失败，请稍后重试。")
        oversized_groups = set()
        attempts = 0
        for url in valid_urls:
            group = normalized_groups.get(url)
            if group is not None and group in oversized_groups:
                continue
            if attempts >= 6:
                break
            attempts += 1
            temporary: Path | None = None
            try:
                async with self._cdn_response(url, range_request=True) as response:
                    if response.status not in {200, 206}:
                        raise ReaderError(
                            f"{kind}_download", f"{label}资源暂时不可访问，请稍后重试。"
                        )
                    range_size = None
                    if response.status == 206:
                        interval = re.fullmatch(
                            r"bytes 0-([0-9]+)/([0-9]+)",
                            response.headers.get("Content-Range", ""),
                            re.IGNORECASE,
                        )
                        if interval is None or int(interval[1]) + 1 != int(interval[2]):
                            raise ReaderError(
                                f"invalid_{kind}", f"{label}节点未返回完整资源，请重试。"
                            )
                        range_size = int(interval[2])
                        if range_size > max_bytes:
                            raise ReaderError(f"{kind}_too_large", f"{label}超过配置的大小上限。")
                    if response.content_length is not None and response.content_length > max_bytes:
                        raise ReaderError(f"{kind}_too_large", f"{label}超过配置的大小上限。")
                    mime = response.headers.get("Content-Type", "").lower()
                    if "text/" in mime or "json" in mime:
                        raise ReaderError(f"invalid_{kind}", f"B站返回了无效的{label}内容。")
                    fd, name = tempfile.mkstemp(
                        prefix=f".{kind}-", suffix=".part", dir=destination.parent
                    )
                    temporary = Path(name)
                    size = 0
                    with os.fdopen(fd, "wb") as handle:
                        async for chunk in response.content.iter_chunked(65536):
                            size += len(chunk)
                            if size > max_bytes:
                                raise ReaderError(
                                    f"{kind}_too_large", f"{label}超过配置的大小上限。"
                                )
                            handle.write(chunk)
                    if not size:
                        raise ReaderError(f"invalid_{kind}", f"B站返回了空{label}。")
                    if range_size is not None and size != range_size:
                        raise ReaderError(f"invalid_{kind}", f"{label}下载不完整，请重试。")
                    os.replace(temporary, destination)
                    return destination
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, TimeoutError, ReaderError, OSError) as exc:
                last_error = _safe_error(exc, f"下载{label}")
                if kind == "audio" and last_error.code == "audio_too_large":
                    raise last_error from None
                if kind == "video" and last_error.code == "video_too_large" and group is not None:
                    # Another CDN serves the same oversized bytes. Try a smaller
                    # track rather than spending all attempts on its mirror URLs.
                    oversized_groups.add(group)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        raise last_error
