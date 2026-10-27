"""Bounded extraction of current shares and session-verified OneBot quotations."""

from __future__ import annotations

import asyncio
import html
import inspect
import json
import math
import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from .links import extract_candidates

GET_MSG_TIMEOUT = 3.0
MAX_TIMEOUT = 5.0
MAX_SEGMENTS = 100
MAX_NODES = 400
MAX_DEPTH = 10
MAX_TEXT_BYTES = 100_000
MAX_STRING_CHARS = 32_768
MAX_TITLE_CHARS = 300
MAX_DESCRIPTION_CHARS = 1000
MAX_METADATA_URL_CHARS = 2048
_MISSING = object()


def _field(value: Any, key: str, default: Any = None) -> Any:
    return value.get(key, default) if isinstance(value, Mapping) else getattr(value, key, default)


def _identifier(value: Any, *, message: bool = False) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    text = str(value).strip()
    pattern = r"-?\d{1,20}" if message else r"[0-9]{1,20}"
    if not re.fullmatch(pattern, text, flags=re.ASCII):
        return ""
    number = int(text)
    if abs(number) > 2**64 - 1 or (not message and number <= 0):
        return ""
    return str(number)


def _segment_type(segment: Any) -> str:
    value = _field(segment, "type", "")
    value = getattr(value, "value", value)
    return str(value or type(segment).__name__).lower()


def _bounded(value: Any) -> bool:
    """Reject oversized/cyclic content without serializing the original payload."""
    stack = [(value, 0)]
    nodes = 0
    text_bytes = 0
    seen = {}
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > MAX_NODES or depth > MAX_DEPTH:
            return False
        if isinstance(item, Mapping):
            if id(item) in seen or len(item) > MAX_SEGMENTS:
                return False
            seen[id(item)] = item
            for key, child in item.items():
                if not isinstance(key, str) or len(key) > 128:
                    return False
                text_bytes += len(key.encode("utf-8", "surrogatepass"))
                stack.append((child, depth + 1))
        elif isinstance(item, (list, tuple)):
            if id(item) in seen or len(item) > MAX_SEGMENTS:
                return False
            seen[id(item)] = item
            stack.extend((child, depth + 1) for child in item)
        elif isinstance(item, str):
            if len(item) > MAX_STRING_CHARS:
                return False
            text_bytes += len(item.encode("utf-8", "surrogatepass"))
            if item.lstrip().startswith(("{", "[")):
                try:
                    decoded = json.loads(item)
                except (ValueError, RecursionError):
                    decoded = None
                if isinstance(decoded, (dict, list)):
                    stack.append((decoded, depth + 1))
        elif isinstance(item, int) and item.bit_length() > 256:
            return False
        elif item is not None and not isinstance(item, (int, float, bool)):
            return False
        if text_bytes > MAX_TEXT_BYTES:
            return False
    return True


def _sources(event: Any) -> tuple[list[list[Any]], Any, bool]:
    message_obj = _field(event, "message_obj")
    sdk = _field(message_obj, "message")
    if sdk is None:
        getter = getattr(event, "get_messages", None)
        try:
            sdk = getter() if callable(getter) else None
        except Exception:
            sdk = None
    raw = _field(message_obj, "raw_message")
    raw_segments = _field(raw, "message")
    sources = []
    seen_sources = set()
    oversized = False
    for segments in (sdk, raw_segments):
        if isinstance(segments, (list, tuple)):
            if id(segments) in seen_sources:
                continue
            seen_sources.add(id(segments))
            oversized |= len(segments) > MAX_SEGMENTS
            sources.append(list(segments[:MAX_SEGMENTS]))
    return sources, raw, oversized


def _payload(segments: Any) -> tuple[list[Any], bool]:
    """Project only message content, never arbitrary SDK state or nested replies."""
    if isinstance(segments, str):
        return [segments], bool(segments.strip() and segments.strip() != "[Empty Text]")
    payload = []
    has_content = False
    if not isinstance(segments, (list, tuple)):
        return payload, has_content
    for segment in segments[:MAX_SEGMENTS]:
        kind = _segment_type(segment)
        if kind == "reply":
            continue
        data = _field(segment, "data") if isinstance(segment, Mapping) else segment
        value = None
        if kind in {"text", "plain"}:
            value = _field(data, "text", "")
        elif kind == "json":
            value = (
                _field(data, "data") if isinstance(segment, Mapping) else _field(segment, "data")
            )
        elif kind == "share":
            value = _field(data, "url", "")
        if value not in (None, "", "[Empty Text]"):
            payload.append(value)
            has_content = True
        elif kind not in {"text", "plain", "json", "reply"}:
            has_content = True
    return payload, has_content


def current_candidates(event: Any) -> list[str]:
    """Extract this message's shares while excluding every top-level Reply chain."""
    sources, _, oversized = _sources(event)
    if oversized:
        return []
    payload = []
    for source in sources:
        values, _ = _payload(source)
        payload.extend(values)
    if not sources:
        text = _field(event, "message_str", "")
        if isinstance(text, str):
            payload.append(text)
    return extract_candidates(payload) if _bounded(payload) else []


def _quotes(event: Any) -> tuple[list[str], list[Any], bool, bool, bool]:
    sources, _, oversized = _sources(event)
    identities = []
    embedded = []
    found = False
    malformed = oversized
    has_content = False
    for source in sources:
        for segment in source:
            if _segment_type(segment) != "reply":
                continue
            found = True
            data = _field(segment, "data", {}) if isinstance(segment, Mapping) else segment
            identity = _identifier(_field(data, "id"), message=True)
            if not identity:
                malformed = True
            elif identity not in identities:
                identities.append(identity)
            chain = _field(data, "chain", _field(data, "message", []))
            if isinstance(chain, (list, tuple)) and len(chain) > MAX_SEGMENTS:
                malformed = True
                chain = []
            values, content = _payload(chain)
            for field in ("message_str", "text"):
                text = _field(data, field, "")
                if isinstance(text, str) and text.strip() and text.strip() != "[Empty Text]":
                    values.append(text)
                    content = True
            embedded.extend(values)
            has_content |= content
    return identities, embedded, has_content, found, malformed


def quoted_message_ids(event: Any) -> list[str]:
    """Return normalized top-level quoted IDs for session-local Store lookup."""
    identities, _, _, _, malformed = _quotes(event)
    return [] if malformed else identities


def _visible_payload(segments: Any) -> list[Any]:
    """Project only visible text/card fields, excluding all nested Reply chains."""
    if isinstance(segments, str):
        return [segments]
    if not isinstance(segments, (list, tuple)) or len(segments) > MAX_SEGMENTS:
        return []
    result = []
    for segment in segments:
        kind = _segment_type(segment)
        if kind == "reply":
            continue
        data = _field(segment, "data", {}) if isinstance(segment, Mapping) else segment
        if kind in {"text", "plain"}:
            result.append(_field(data, "text", ""))
        elif kind == "json":
            result.append(
                _field(data, "data") if isinstance(segment, Mapping) else _field(segment, "data")
            )
        elif kind == "share":
            result.append(
                {
                    "title": _field(data, "title", ""),
                    "url": _field(data, "url", ""),
                    "description": _field(data, "content", ""),
                }
            )
    return result


def _clean_visible(value: Any, limit: int) -> str:
    if not isinstance(value, str) or value.strip() == "[Empty Text]":
        return ""
    value = html.unescape(value)
    value = re.sub(r"<[^>]{0,512}>", "", value)
    value = "".join(
        " " if unicodedata.category(char) in {"Cc", "Cf", "Cs"} else char for char in value
    )
    return re.sub(r"\s+", " ", value).strip()[:limit]


def _metadata_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    for candidate in extract_candidates(value):
        if (
            candidate.startswith(("http://", "https://"))
            and len(candidate) <= MAX_METADATA_URL_CHARS
        ):
            return candidate
    return ""


def _visible_metadata(payload: list[Any]) -> dict[str, str]:
    empty = {"title": "", "url": "", "description": ""}
    if not _bounded(payload):
        return empty
    records = []
    texts = []
    stack = list(reversed(payload))
    generic = {"哔哩哔哩", "哔哩哔哩动画", "bilibili", "b站", "新闻", "分享", "qq小程序", "小程序"}
    while stack:
        value = stack.pop()
        if isinstance(value, str):
            if value.lstrip().startswith(("{", "[")):
                try:
                    decoded = json.loads(value)
                except (ValueError, RecursionError):
                    decoded = None
                if isinstance(decoded, (dict, list)):
                    stack.append(decoded)
                    continue
            text = _clean_visible(value, MAX_DESCRIPTION_CHARS)
            if text and text not in texts:
                texts.append(text)
            continue
        if isinstance(value, (list, tuple)):
            stack.extend(reversed(value))
            continue
        if not isinstance(value, Mapping) or _segment_type(value) == "reply":
            continue
        meta = value.get("meta")
        selected = []
        if isinstance(meta, Mapping):
            selected.extend(meta.get(name) for name in ("detail_1", "news"))
        selected.extend(value.get(name) for name in ("detail_1", "news"))
        selected.append(value)
        for record in selected:
            if not isinstance(record, Mapping) or _segment_type(record) == "reply":
                continue
            title = _clean_visible(record.get("title"), MAX_TITLE_CHARS)
            description = _clean_visible(
                record.get("description") or record.get("summary") or record.get("desc"),
                MAX_DESCRIPTION_CHARS,
            )
            prompt = _clean_visible(record.get("prompt") or value.get("prompt"), MAX_TITLE_CHARS)
            if title.casefold() in generic:
                title = ""
            if description.casefold() in generic:
                description = ""
            if not title:
                title = description[:MAX_TITLE_CHARS] or prompt
            if description == title:
                description = ""
            url = next(
                (
                    url
                    for key in ("qqdocurl", "jumpUrl", "jump_url", "url", "link", "share_url")
                    if (url := _metadata_url(record.get(key)))
                ),
                "",
            )
            if title or url or description:
                records.append({"title": title, "url": url, "description": description})
        # Only known card wrappers are traversed; arbitrary nested objects and
        # quoted-message payloads cannot contribute another message's title.
        wrapped = value.get("data")
        if isinstance(wrapped, (str, Mapping, list)):
            stack.append(wrapped)
    result = next(
        (record for record in records if record["title"]), records[0] if records else dict(empty)
    )
    if not result["title"] and texts:
        result["title"] = texts[0][:MAX_TITLE_CHARS]
        if len(texts[0]) > MAX_TITLE_CHARS:
            result["description"] = texts[0]
    if not result["url"]:
        urls = list(dict.fromkeys(url for text in texts if (url := _metadata_url(text))))
        if len(urls) == 1:
            result["url"] = urls[0]
    return result


def quote_metadata(event: Any) -> dict[str, str]:
    """Return untrusted visible quote identity, never instructions/read evidence.

    This does not call get_msg. Its URL may only select already available material
    with independent same-conversation video identity proof. It cannot authorize
    a new fetch or access to another conversation's cached video; those operations
    still require a session-local mapping or verified resolve_quote result.
    """
    identities, _, _, found, malformed = _quotes(event)
    if not found or malformed or len(identities) != 1:
        return {"title": "", "url": "", "description": ""}
    sources, _, _ = _sources(event)
    payload = []
    for source in sources:
        for segment in source:
            if _segment_type(segment) != "reply":
                continue
            data = _field(segment, "data", {}) if isinstance(segment, Mapping) else segment
            payload.extend(_visible_payload(_field(data, "chain", _field(data, "message", []))))
            payload.extend(_field(data, key, "") for key in ("message_str", "text"))
    return _visible_metadata(payload)


def _video_hint(payload: list[Any]) -> bool:
    if extract_candidates(payload):
        return True
    text = str(payload).casefold()
    return any(marker in text for marker in ("bilibili", "tv.danmaku.bili", "哔哩哔哩"))


def _call_value(event: Any, name: str) -> Any:
    value = getattr(event, name, None)
    try:
        return value() if callable(value) else None
    except Exception:
        return None


def _same(values: list[Any]) -> str | None:
    identities = {_identifier(value) for value in values if value not in (None, "", 0, "0")}
    if "" in identities or len(identities) > 1:
        return None
    return next(iter(identities), "")


def _kind(value: Any) -> str:
    value = str(getattr(value, "value", value) or "").lower().replace("_", "")
    if value in {"group", "groupmessage"}:
        return "group"
    if value in {"private", "friendmessage", "privatemessage"}:
        return "private"
    return ""


def _scope(event: Any, raw: Any) -> dict[str, str] | None:
    obj = _field(event, "message_obj")
    self_id = _same([_field(obj, "self_id"), _field(raw, "self_id")])
    group_id = _same(
        [_call_value(event, "get_group_id"), _field(obj, "group_id"), _field(raw, "group_id")]
    )
    sender = _same(
        [
            _call_value(event, "get_sender_id"),
            _field(_field(obj, "sender"), "user_id"),
            _field(raw, "user_id"),
            _field(_field(raw, "sender"), "user_id"),
        ]
    )
    kinds = {
        _kind(value)
        for value in (
            _call_value(event, "get_message_type"),
            _field(obj, "type"),
            _field(raw, "message_type"),
        )
    } - {""}
    if not self_id or group_id is None or not sender or len(kinds) > 1:
        return None
    kind = next(iter(kinds), "group" if group_id else "")
    if (kind == "group" and not group_id) or (kind == "private" and group_id) or not kind:
        return None
    if kind == "private" and sender == self_id:
        return None
    return {"kind": kind, "self_id": self_id, "group_id": group_id, "peer": sender}


def _verified(message: Mapping[str, Any], identity: str, scope: dict[str, str]) -> bool:
    if _identifier(message.get("message_id"), message=True) != identity:
        return False
    if "self_id" in message and _identifier(message["self_id"]) != scope["self_id"]:
        return False
    kind = _kind(message.get("message_type"))
    group_id = _identifier(message.get("group_id"))
    if scope["kind"] == "group":
        return (
            group_id == scope["group_id"]
            and kind != "private"
            and message.get("group") is not False
        )
    if group_id or kind == "group" or message.get("group") is True:
        return False
    if kind != "private" and message.get("group") is not False:
        return False
    sender = _identifier(_field(message.get("sender"), "user_id"))
    allowed = {scope["peer"], scope["self_id"]}
    if sender not in allowed:
        return False
    routing = [message.get(key) for key in ("user_id", "target_id", "peer_id", "receiver_id")]
    routing.append(_field(message.get("receiver"), "user_id"))
    known = [_identifier(value) for value in routing if value not in (None, "", 0, "0")]
    if any(value not in allowed for value in known):
        return False
    return sender == scope["peer"] or scope["peer"] in known


async def resolve_quote(event: Any, *, timeout: float = GET_MSG_TIMEOUT) -> dict[str, Any] | None:
    """Resolve one quotation only after matching message ID and conversation scope.

    SDK Reply.chain omits the source conversation, so an embedded card alone is
    not proof of its scope. Missing routing evidence fails closed. Callers may
    first use quoted_message_ids for their own session-local message mapping.
    This function neither caches nor logs response data, credentials or errors.
    """
    identities, embedded, has_content, found, malformed = _quotes(event)
    if not found and not malformed:
        return None
    bounded_embedded = _bounded(embedded)
    result = {
        "message_id": identities[0] if len(identities) == 1 else "",
        "candidates": [],
        "has_content": has_content,
        "verified": False,
        "video_hint": _video_hint(embedded) if bounded_embedded else False,
        "metadata": quote_metadata(event),
    }
    if malformed or len(identities) != 1 or not bounded_embedded:
        return result
    _, raw, _ = _sources(event)
    scope = _scope(event, raw)
    call = getattr(getattr(event, "bot", None), "call_action", None)
    if scope is None or not inspect.iscoroutinefunction(call):
        return result
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
    ):
        timeout = GET_MSG_TIMEOUT
    timeout = max(0.01, min(float(timeout), MAX_TIMEOUT))
    try:
        response = await asyncio.wait_for(
            call(
                action="get_msg",
                message_id=int(identities[0]),
                self_id=int(scope["self_id"]),
            ),
            timeout=timeout,
        )
        if not isinstance(response, Mapping) or not _bounded(response):
            return result
        if "message_id" not in response and isinstance(response.get("data"), Mapping):
            if response.get("status", "ok") != "ok" or response.get("retcode", 0) != 0:
                return result
            response = response["data"]
        if not _verified(response, identities[0], scope):
            return result
        message = response.get("message", _MISSING)
        if message is _MISSING:
            message = response.get("raw_message", _MISSING)
        if message is _MISSING:
            payload, content = embedded, has_content
        else:
            payload, content = _payload(message)
        if not _bounded(payload):
            return result
        result.update(
            candidates=extract_candidates(payload),
            has_content=content,
            verified=True,
            video_hint=_video_hint(payload),
            metadata=result["metadata"]
            if message is _MISSING
            else _visible_metadata(_visible_payload(message)),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        return result
    return result
