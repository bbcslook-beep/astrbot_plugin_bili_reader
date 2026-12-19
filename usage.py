"""Local measurements for plugin-initiated calls. Never store inputs, secrets or answers."""

from __future__ import annotations

import math
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_current = ContextVar("bili_reader_usage", default=None)


@contextmanager
def usage_scope(*, job_id="", bvid="", page=1, title=""):
    token = _current.set(dict(job_id=job_id, bvid=bvid, page=page, title=title))
    try:
        yield
    finally:
        _current.reset(token)


def tag_video(info):
    _current.set(
        {**(_current.get() or {}), "bvid": info.bvid, "page": info.page, "title": info.title}
    )


def _count(value):
    return value if type(value) is int and 0 <= value <= 10**12 else None


def tokens(usage):
    """Support SDK TokenUsage, provider dictionaries and Gemini metadata."""

    def number(*names):
        for key in names:
            value = usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
            if _count(value) is not None:
                return value
        return None

    prompt = number("input", "prompt_tokens", "input_tokens", "prompt_token_count")
    if prompt is None and (other := number("input_other")) is not None:
        prompt = other + (number("input_cached") or 0)
    output = number("output", "output_tokens", "completion_tokens", "candidates_token_count")
    total = number("total", "total_tokens", "total_token_count")
    if total is None and prompt is not None and output is not None:
        total = prompt + output
    return prompt, output, total


class UsageStore:
    """Bounded per-call log. Missing token counts are NULL, never estimated."""

    def __init__(self, directory: Path, logger):
        self.logger = logger
        self.db = sqlite3.connect(directory / "usage.sqlite3", timeout=0.5)
        self.db.row_factory = sqlite3.Row
        self.closed = False
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS records(
                id INTEGER PRIMARY KEY, ts REAL, kind TEXT, provider TEXT, job_id TEXT,
                bvid TEXT, page INTEGER, title TEXT, prompt INTEGER, output INTEGER,
                total INTEGER, images INTEGER, frames INTEGER, media_bytes INTEGER,
                seconds REAL, elapsed REAL
            );
            CREATE INDEX IF NOT EXISTS records_ts ON records(ts);
        """)
        self._compact()

    def _compact(self):
        with self.db:
            self.db.execute("DELETE FROM records WHERE ts < ?", (time.time() - 31 * 86400,))
            self.db.execute("DELETE FROM records WHERE id <= (SELECT MAX(id) FROM records)-50000")

    def record(
        self,
        kind,
        provider_id="",
        usage=None,
        *,
        images=0,
        frames=0,
        media_bytes=0,
        seconds=0.0,
        bvid="",
        page=1,
        elapsed=0.0,
    ):
        if self.closed:
            return
        try:
            scope = _current.get() or {}
            same_video = not bvid or bvid == scope.get("bvid") and page == scope.get("page")

            def duration(value):
                return (
                    round(value, 3)
                    if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0
                    else 0
                )

            with self.db:
                cursor = self.db.execute(
                    """INSERT INTO records(ts,kind,provider,job_id,bvid,page,title,prompt,output,
                       total,images,frames,media_bytes,seconds,elapsed) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        time.time(),
                        str(kind)[:40],
                        str(provider_id or "")[:200],
                        scope.get("job_id", "") if same_video else "",
                        str(bvid or scope.get("bvid", ""))[:32],
                        page if bvid else scope.get("page", 1),
                        str(scope.get("title", ""))[:200] if same_video else "",
                        *tokens(usage),
                        _count(images) or 0,
                        _count(frames) or 0,
                        _count(media_bytes) or 0,
                        duration(seconds),
                        duration(elapsed),
                    ),
                )
            if cursor.lastrowid % 128 == 0:
                self._compact()
        except Exception as exc:
            self.logger.warning("Usage measurement skipped: %s", type(exc).__name__)

    def report(self, days=7, *, clear=False):
        if type(days) is not int or days not in (1, 7, 30):
            raise ValueError("统计周期支持 1、7 或 30 天")
        if type(clear) is not bool:
            raise ValueError("清除标记必须为布尔值")
        if clear:
            self.clear()
        cutoff = time.time() - days * 86400
        stats = """count(*) AS events, count(total) AS reported,
            count(CASE WHEN kind NOT IN ('vision_direct', 'stt') THEN 1 END) AS model_calls,
            count(CASE WHEN kind='stt' THEN 1 END) AS stt_calls,
            sum(total) AS total, sum(prompt) AS prompt, sum(output) AS output,
            coalesce(sum(images),0) AS images, coalesce(sum(frames),0) AS frames,
            coalesce(sum(media_bytes),0) AS media_bytes, round(coalesce(sum(seconds),0),2) AS seconds,
            round(coalesce(sum(elapsed),0),2) AS elapsed"""

        def query(sql):
            return [dict(row) for row in self.db.execute(sql, (cutoff,))]

        return {
            "days": days,
            "stats": query(f"SELECT {stats} FROM records WHERE ts>=?")[0],
            "providers": query(f"""SELECT provider,kind,{stats} FROM records WHERE ts>=?
                GROUP BY provider,kind ORDER BY events DESC LIMIT 100"""),
            "videos": query(f"""SELECT bvid,page,max(title) AS title,max(ts) AS ts,{stats}
                FROM records WHERE ts>=? AND bvid<>'' GROUP BY bvid,page ORDER BY ts DESC LIMIT 100"""),
            "recent": query("SELECT * FROM records WHERE ts>=? ORDER BY id DESC LIMIT 100"),
        }

    def clear(self):
        with self.db:
            self.db.execute("DELETE FROM records")

    def close(self):
        self.closed = True
        self.db.close()
