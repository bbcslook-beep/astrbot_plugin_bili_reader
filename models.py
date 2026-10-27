"""Small contracts shared by the reader, transport and persistence layers."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


class ReaderError(Exception):
    """An actionable error that is safe to show in chat and the dashboard."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        action: str = "",
        upstream_code: int | None = None,
        http_status: int | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.action = action
        self.upstream_code = upstream_code
        self.http_status = http_status


@dataclass(frozen=True)
class VideoRef:
    identifier: str
    page: int = 1


@dataclass
class VideoInfo:
    bvid: str
    aid: int
    cid: int
    page: int
    title: str
    author: str
    duration: float
    pages: int = 1
    part_title: str = ""
    description: str = ""

    @property
    def key(self) -> str:
        return f"{self.bvid}:{self.cid}"

    @property
    def url(self) -> str:
        return f"https://www.bilibili.com/video/{self.bvid}?p={self.page}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Segment:
    start: float
    end: float
    text: str


@dataclass
class Transcript:
    source: str
    language: str
    segments: list[Segment] = field(default_factory=list)
    complete: bool = True
    note: str = ""

    @property
    def text(self) -> str:
        return "\n".join(part.text for part in self.segments if part.text.strip())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Transcript:
        return cls(
            source=data["source"],
            language=data.get("language", ""),
            segments=[Segment(**item) for item in data.get("segments", [])],
            complete=data.get("complete", True),
            note=data.get("note", ""),
        )


def timestamp(seconds: float) -> str:
    value = max(0, int(seconds))
    hours, remainder = divmod(value, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"
