"""Pack sampled frames into labelled contact sheets without growing the input."""

from __future__ import annotations

import base64
import io
import math
import re
import unicodedata
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .models import timestamp

# Stay within AstrBot's usual image preparation budget so the labels need not
# be resized or recompressed a second time in the direct chat path.
_EDGE = 1280
_IMAGE_BYTES = 512 * 1024 - 1
_SOURCE_BYTES = 2 * 1024 * 1024
_GROUP_SIZE = 4
_GAP = 6
_LABEL = 24
OCR_PATTERN = r"(?<![a-z])ocr(?![a-z])"
_DETAIL = re.compile(
    r"识字|读字|文字|文本|小字|字样|字幕|水印|逐帧|放大|看清|细节|"
    r"(?:画面|屏幕|图[里上]).{0,12}(?:写|印|显示.{0,5}字|的字)|"
    r"(?:写|印|刻|标)(?:着|了|的是)(?:啥|什么|哪些)|"
    rf"{OCR_PATTERN}|"
    r"\b(?:transcribe|fine print|text|letters?|read out|zoom in|frame.by.frame)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ImageInput:
    url: str
    frame_indices: tuple[int, ...]
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class PackedImages:
    images: tuple[ImageInput, ...]
    requested_layout: str
    frame_count: int
    original_bytes: int
    reason: str = ""

    @property
    def urls(self) -> tuple[str, ...]:
        return tuple(item.url for item in self.images)

    def metadata(self, start: int = 0, stop: int | None = None) -> dict[str, Any]:
        """Counts/bytes cover all model inputs; image mapping is scoped to this batch."""
        sheets = sum(len(item.frame_indices) > 1 for item in self.images)
        return {
            "requested_layout": self.requested_layout,
            "layout": "sheet" if sheets else "frames",
            "frame_count": self.frame_count,
            "image_count": len(self.images),
            "sheet_count": sheets,
            # Bytes of ASCII data URLs as included in the outgoing JSON payload.
            "original_bytes": self.original_bytes,
            "input_bytes": sum(len(item.url) for item in self.images),
            "reason": self.reason,
            "images": [
                {
                    "index": index,
                    "frame_indices": item.frame_indices,
                    "width": item.width,
                    "height": item.height,
                }
                for index, item in enumerate(self.images[start:stop], 1)
            ],
        }


def _decode(url: str) -> Image.Image:
    header, _, data = url.partition(",")
    formats = {
        "data:image/jpeg;base64": "JPEG",
        "data:image/png;base64": "PNG",
        "data:image/webp;base64": "WEBP",
    }
    if header not in formats or not data or len(data) > 4 * ((_SOURCE_BYTES + 2) // 3):
        raise ValueError("invalid frame data URL")
    raw = base64.b64decode(data, validate=True)
    if len(raw) > _SOURCE_BYTES:
        raise ValueError("frame too large")
    with Image.open(io.BytesIO(raw), formats=[formats[header]]) as image:
        if max(image.size) > 1920 or getattr(image, "n_frames", 1) != 1:
            raise ValueError("invalid frame dimensions")
        return image.convert("RGB")


def _label(index: int, seconds: float) -> str:
    if not math.isfinite(seconds) or not 0 <= seconds <= 86400:
        raise ValueError("invalid frame timestamp")
    millis = round(seconds * 1000)
    value = timestamp(millis // 1000)
    if millis % 1000:
        value += f".{millis % 1000:03d}"
    return f"#{index}  {value}"


def _grid(sizes: Sequence[tuple[int, int]]) -> tuple[int, int, int, int]:
    count = len(sizes)
    widest = max(w for w, _ in sizes)
    tallest = max(h for _, h in sizes)
    choices = []
    for columns in range(1, count + 1):
        rows = (count + columns - 1) // columns
        scale = min(
            1.0,
            (_EDGE - (columns + 1) * _GAP) / (columns * widest),
            (_EDGE - (rows + 1) * _GAP - rows * _LABEL) / (rows * tallest),
        )
        width = max(148, int(widest * scale))
        height = max(1, int(tallest * scale))
        total_w = columns * width + (columns + 1) * _GAP
        total_h = rows * (height + _LABEL) + (rows + 1) * _GAP
        if max(total_w, total_h) <= _EDGE:
            rank = (scale, count - columns * rows, -abs(total_w - total_h))
            choices.append((rank, (columns, rows, width, height)))
    return max(choices)[1]


def _sheet(group: Sequence[ImageInput], frames: Sequence[Any]) -> ImageInput | None:
    max_payload = sum(len(item.url) for item in group)
    with ExitStack() as stack:
        decoded = [stack.enter_context(_decode(item.url)) for item in group]
        columns, rows, width, height = _grid([image.size for image in decoded])
        sheet = stack.enter_context(
            Image.new(
                "RGB",
                (
                    columns * width + (columns + 1) * _GAP,
                    rows * (height + _LABEL) + (rows + 1) * _GAP,
                ),
                "#101318",
            )
        )
        draw = ImageDraw.Draw(sheet)
        try:
            font = ImageFont.load_default(size=16)
        except TypeError:  # Older supported Pillow does not accept size.
            font = ImageFont.load_default()
        for position, (item, image) in enumerate(zip(group, decoded, strict=True)):
            index = item.frame_indices[0]
            x = _GAP + (position % columns) * (width + _GAP)
            y = _GAP + (position // columns) * (height + _LABEL + _GAP)
            image.thumbnail((width, height), Image.Resampling.LANCZOS)
            draw.text(
                (x + 4, y + 2), _label(index, frames[index - 1].timestamp), font=font, fill="white"
            )
            sheet.paste(
                image, (x + (width - image.width) // 2, y + _LABEL + (height - image.height) // 2)
            )
        indices = tuple(item.frame_indices[0] for item in group)
        for mime, codec, options in (
            ("png", "PNG", {"compress_level": 4}),
            ("jpeg", "JPEG", {"quality": 88, "subsampling": 0, "optimize": True}),
            ("jpeg", "JPEG", {"quality": 80, "subsampling": 0, "optimize": True}),
        ):
            with io.BytesIO() as output:
                sheet.save(output, format=codec, **options)
                prefix = f"data:image/{mime};base64,"
                encoded_size = len(prefix) + 4 * ((output.tell() + 2) // 3)
                if output.tell() <= _IMAGE_BYTES and encoded_size <= max_payload:
                    return ImageInput(
                        prefix + base64.b64encode(output.getvalue()).decode("ascii"),
                        indices,
                        sheet.width,
                        sheet.height,
                    )
    return None


def pack_images(frames: Sequence[Any], layout: str, question: str) -> PackedImages:
    original = tuple(
        ImageInput(
            frame.image_url, (index,), getattr(frame, "width", 0), getattr(frame, "height", 0)
        )
        for index, frame in enumerate(frames, 1)
    )
    original_bytes = sum(len(item.url) for item in original)
    if layout != "sheet":
        return PackedImages(original, layout, len(frames), original_bytes)
    if _DETAIL.search(unicodedata.normalize("NFKC", str(question)[:4000])):
        return PackedImages(original, layout, len(frames), original_bytes, "detail_question")
    if len(original) < 2:
        return PackedImages(original, layout, len(frames), original_bytes, "single_frame")
    combined = []
    fallback = False
    for offset in range(0, len(original), _GROUP_SIZE):
        group = original[offset : offset + _GROUP_SIZE]
        if len(group) == 1:
            combined.extend(group)
            continue
        try:
            sheet = _sheet(group, frames)
        except (ValueError, OSError, Image.DecompressionBombError):
            sheet = None
        if sheet is None:
            combined.extend(group)
            fallback = True
        else:
            combined.append(sheet)
    return PackedImages(
        tuple(combined),
        layout,
        len(frames),
        original_bytes,
        "sheet_budget_or_decode" if fallback else "",
    )
