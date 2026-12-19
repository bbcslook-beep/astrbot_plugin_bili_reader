"""Read-only, paginated video sources for the authenticated dashboard."""

from __future__ import annotations

import asyncio
import html
import re
from typing import Any

from bilibili_api import favorite_list, hot, user

from .bilibili_client import BilibiliClient
from .links import extract_candidates, resolve_video_ref
from .models import ReaderError

_PAGE_SIZE = 20  # get_video_favorite_list_content uses a fixed ps=20.
_MAX_PAGE = 500
MAX_PARTS = 9999
_LABELS = {
    "up": "UP 主最新投稿",
    "later": "稍后再看",
    "folders": "我的收藏夹",
    "favorites": "收藏夹视频",
    "parts": "视频分 P",
    "hot": "综合热门",
    "weekly": "每周必看",
}
_SPACE = re.compile(
    r"(?:https?://)?(?:space\.bilibili\.com/|m\.bilibili\.com/space/)"
    r"([1-9][0-9]{0,18})(?:/[^\s\\?#]*)?(?:[?#][^\s\\]*)?",
    re.IGNORECASE,
)


def _number(value: Any, default: int = 0) -> int:
    if type(value) is int and 0 <= value <= 2**63 - 1:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        return _number(int(value), default)
    return default


def _duration(value: Any) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,5}(?::[0-5][0-9]){1,2}", value):
        seconds = 0
        for field in value.split(":"):
            seconds = seconds * 60 + int(field)
        return seconds
    return _number(value)


def _plain(value: Any, limit: int = 512) -> str:
    if not isinstance(value, str):
        return ""
    text = re.sub(r"<[^>]*>", "", html.unescape(value[:4096]))
    return " ".join(text.split())[:limit]


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _rows(payload: Any, field: str = "list") -> list:
    if isinstance(payload, dict) and field in payload:
        rows = payload[field]
        if isinstance(rows, list):
            return rows
        if rows is None:
            return []
    raise ReaderError("invalid_response", "B站返回的列表格式异常，请稍后重试。")


def _more(rows: list, page: int, count: Any) -> bool:
    total = _number(count, -1)
    return page * _PAGE_SIZE < total if total >= 0 else len(rows) >= _PAGE_SIZE


def _videos(rows: list) -> list[dict]:
    items = []
    seen = set()
    for row in rows[:_PAGE_SIZE]:
        if not isinstance(row, dict):
            continue
        bvid = row.get("bvid") or row.get("bv_id")
        if not isinstance(bvid, str) or not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
            continue
        title = _plain(row.get("title"))
        if bvid in seen or title in {"已失效视频", "已删除视频"}:
            continue
        seen.add(bvid)
        author = row.get("author") or _mapping(row.get("owner") or row.get("upper")).get("name")
        published = row.get("pubdate") or row.get("created") or row.get("pubtime")
        items.append(
            {
                "bvid": bvid,
                "page": 1,
                "title": title or bvid,
                "author": _plain(author, 128),
                "part_title": "",
                "url": f"https://www.bilibili.com/video/{bvid}?p=1",
                "duration": _duration(row.get("duration") or row.get("length")),
                "published_at": _number(published),
            }
        )
    return items


def _parts(info: dict, offset: int) -> tuple[list, bool]:
    videos = _videos([info])
    if not videos:
        raise ReaderError("invalid_response", "B站未返回有效视频编号。")
    video = videos[0]
    parts = _rows(info, "pages") if "pages" in info else []
    if not parts:
        if not _number(info.get("cid")):
            raise ReaderError("invalid_response", "B站未返回视频分 P 信息。")
        parts = [info]
    # get_video() resolves a page by its 1-based position in this same array.
    items = []
    for index, part in enumerate(parts[offset : offset + _PAGE_SIZE], start=offset + 1):
        if index > MAX_PARTS or not isinstance(part, dict):
            continue
        items.append(
            {
                **video,
                "page": index,
                "part_title": _plain(part.get("part")),
                "duration": _duration(part.get("duration"))
                or (video["duration"] if len(parts) == 1 else 0),
                "url": f"https://www.bilibili.com/video/{video['bvid']}?p={index}",
            }
        )
    return items, offset + _PAGE_SIZE < len(parts)


class SourceBrowser:
    """Keep credentials, raw upstream responses and pending work out of dashboard state."""

    def __init__(self, client: BilibiliClient):
        self.client = client
        self._tasks: set[asyncio.Task] = set()
        self._generation = 0

    @property
    def busy(self) -> bool:
        return bool(self._tasks)

    async def reset(self) -> None:
        self._generation += 1
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            self._tasks.difference_update(tasks)

    async def handle(self, data: dict) -> dict:
        data = _mapping(data)
        action = data.get("action")
        page = data.get("page", 1)
        value = data.get("value", "")
        if not isinstance(action, str) or action not in _LABELS:
            raise ReaderError("invalid_source", "请选择支持的视频来源。")
        if type(page) is not int or not 1 <= page <= _MAX_PAGE:
            raise ReaderError("invalid_page", f"来源页码必须为 1 至 {_MAX_PAGE} 的整数。")
        if not isinstance(value, str) or len(value) > 4096:
            raise ReaderError("invalid_source", "来源参数应为不超过 4096 字的文本。")
        items, more, label = await self._request(
            _LABELS[action], self._fetch, action, value.strip(), page
        )
        return {
            "action": action,
            "page": page,
            "page_size": _PAGE_SIZE,
            "has_more": page < _MAX_PAGE and more,
            "items": items,
            "label": label,
        }

    async def _request(self, label, fetch, *args):
        if len(self._tasks) >= 2:
            raise ReaderError("source_busy", "已有来源查询进行中，请稍后再试。")
        version = self._generation, self.client._auth_version
        task = asyncio.create_task(fetch(*args))
        self._tasks.add(task)
        try:
            result = await self.client._call(task, f"获取{label}")
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling() or version[0] == self._generation:
                raise
            raise ReaderError("source_reset", "来源查询已取消，请刷新后重试。") from None
        finally:
            self._tasks.discard(task)
        if version != (self._generation, self.client._auth_version):
            raise ReaderError("source_reset", "账号已变化，请重新查询。")
        return result

    async def series(self, bvid: str) -> list[int]:
        """One ordered snapshot, even when a series spans multiple dashboard pages."""
        if not isinstance(bvid, str) or not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
            raise ReaderError("invalid_video_link", "请提供有效的 BV 号。")

        async def snapshot():
            await self.client.start()
            return await self.client._video(bvid).get_info()

        info = _mapping(await self._request("追更分 P", snapshot))
        if info.get("bvid") != bvid:
            raise ReaderError("invalid_response", "追更视频编号不一致，请核对计划。")
        parts = _rows(info, "pages") if "pages" in info else []
        parts = parts or [info]
        if len(parts) > MAX_PARTS:
            raise ReaderError("invalid_response", "追更视频超过 9999 个分 P。")
        cids = [_number(_mapping(part).get("cid")) for part in parts]
        if not all(cids) or len(set(cids)) != len(cids):
            raise ReaderError("invalid_response", "分 P 标识缺失或重复，已保留追更进度。")
        return cids

    async def _logged_in_uid(self) -> int:
        status = await self.client.account_status(refresh=True)
        if status.get("status") == "risk_control":
            raise ReaderError("risk_control", "B站暂时触发访问验证，请稍后再试。")
        if status.get("logged_in") is None:
            raise ReaderError("auth_unknown", "暂时无法验证B站登录状态，请稍后重试。")
        uid = _number(status.get("uid"))
        if status.get("logged_in") is not True or not uid:
            raise ReaderError("auth_required", "此来源需要登录，请先在账号页扫码登录B站。")
        return uid

    async def _folders(self, uid: int) -> list[dict]:
        result = await favorite_list.get_video_favorite_list(
            uid=uid, credential=self.client._credential()
        )
        folders = []
        for row in _rows(result)[: _PAGE_SIZE * _MAX_PAGE]:
            if not isinstance(row, dict) or _number(row.get("mid", uid)) != uid:
                continue
            folder_id = _number(row.get("id"))
            if folder_id:
                folders.append(
                    {
                        "id": str(folder_id),
                        "title": _plain(row.get("title")) or "未命名收藏夹",
                        "count": _number(row.get("media_count")),
                    }
                )
        return folders

    async def _fetch(self, action: str, value: str, page: int) -> tuple[list, bool, str]:
        await self.client.start()
        label = _LABELS[action]
        start = (page - 1) * _PAGE_SIZE
        end = start + _PAGE_SIZE

        if action == "up":
            match = _SPACE.fullmatch(value)
            uid = _number(match[1] if match else value)
            if not uid:
                raise ReaderError("invalid_uid", "请输入 UP 主的数字 UID 或 B 站空间链接。")
            uploader = user.User(uid=uid, credential=self.client._credential())
            result = await uploader.get_videos(pn=page, ps=_PAGE_SIZE)
            rows = _rows(_mapping(result).get("list"), "vlist")
            total = _mapping(result.get("page")).get("count")
            return _videos(rows), _more(rows, page, total), f"{label} · UID {uid}"

        if action == "parts":
            candidates = extract_candidates(value)
            if len(candidates) != 1:
                raise ReaderError("invalid_video_link", "请提供一个 B 站视频链接或 BV/av 号。")
            ref = await resolve_video_ref(candidates[0], self.client._session)
            info = await self.client._video(ref.identifier).get_info()
            items, more = _parts(info, start)
            return items, more, label

        if action == "hot":
            result = await hot.get_hot_videos(pn=page, ps=_PAGE_SIZE)
            rows = _rows(result)
            more = bool(rows) and not result.get("no_more", len(rows) < _PAGE_SIZE)
            return _videos(rows), more, label

        if action == "weekly":
            series = _rows(await hot.get_weekly_hot_videos_list())
            week = max((_number(_mapping(row).get("number")) for row in series[:1000]), default=0)
            if not week:
                raise ReaderError("invalid_response", "B站未返回每周必看的期数。")
            rows = _rows(await hot.get_weekly_hot_videos(week=week))
            return _videos(rows[start:end]), len(rows) > end, f"{label} · 第 {week} 期"

        uid = await self._logged_in_uid()
        if action == "later":
            rows = _rows(await user.get_toview_list(credential=self.client._credential()))
            return _videos(rows[start:end]), len(rows) > end, label

        # Resolve the account's own folders on each request, even when an ID is supplied.
        folders = await self._folders(uid)
        if action == "folders":
            return folders[start:end], len(folders) > end, label
        folder = next((item for item in folders if item["id"] == value), None)
        if not folder:
            raise ReaderError("invalid_folder", "请选择当前账号的收藏夹，或刷新收藏夹列表。")
        result = await favorite_list.get_video_favorite_list_content(
            media_id=int(folder["id"]), page=page, credential=self.client._credential()
        )
        rows = _rows(result, "medias")
        info = _mapping(result.get("info"))
        owner = _mapping(info.get("upper")).get("mid", uid)
        if _number(owner) != uid or str(info.get("id", value)) != value:
            raise ReaderError("invalid_folder", "收藏夹信息已变化，请刷新列表。")
        videos = [row for row in rows[:_PAGE_SIZE] if _number(_mapping(row).get("type", 2)) == 2]
        more = result.get("has_more")
        if not isinstance(more, bool):
            more = _more(rows, page, info.get("media_count", folder["count"]))
        return _videos(videos), more, folder["title"]
