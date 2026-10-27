"""Transactional state for jobs, transcripts and conversation-local references."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from .links import parse_video_ref
from .models import Transcript, VideoInfo, VideoRef
from .settings import validate_settings


class Store:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "reader.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS videos (
                key TEXT PRIMARY KEY, info TEXT NOT NULL, transcript TEXT NOT NULL,
                summary TEXT NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS contexts (
                umo TEXT NOT NULL, sender TEXT NOT NULL, video_key TEXT NOT NULL,
                updated_at REAL NOT NULL, PRIMARY KEY (umo, sender));
            CREATE TABLE IF NOT EXISTS sessions (
                umo TEXT PRIMARY KEY, label TEXT NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS video_reads (
                umo TEXT NOT NULL, sender TEXT NOT NULL, job_id TEXT NOT NULL,
                shared_at REAL NOT NULL, PRIMARY KEY (umo, sender));
            CREATE TABLE IF NOT EXISTS message_videos (
                umo TEXT NOT NULL, message_id TEXT NOT NULL, job_id TEXT NOT NULL,
                video_key TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
                PRIMARY KEY (umo, message_id));
            CREATE INDEX IF NOT EXISTS message_video_job ON message_videos(job_id);
            CREATE INDEX IF NOT EXISTS message_video_age ON message_videos(created_at);
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, url TEXT NOT NULL, umo TEXT NOT NULL,
                sender TEXT NOT NULL, question TEXT NOT NULL, status TEXT NOT NULL,
                stage TEXT NOT NULL, title TEXT NOT NULL, progress INTEGER NOT NULL,
                error TEXT NOT NULL, result TEXT NOT NULL,
                publish_result INTEGER NOT NULL DEFAULT 0,
                video_key TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS jobs_conversation_url ON jobs(umo,url,created_at);
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}
        if "publish_result" not in columns:
            # Existing tasks have never explicitly opted into the new delivery mode.
            self.db.execute("ALTER TABLE jobs ADD COLUMN publish_result INTEGER NOT NULL DEFAULT 0")
        if "video_key" not in columns:
            self.db.execute("ALTER TABLE jobs ADD COLUMN video_key TEXT NOT NULL DEFAULT ''")
        self.db.execute(
            "UPDATE jobs SET status='failed', stage='已中断', error=?, updated_at=? "
            "WHERE status IN ('queued','running')",
            ("上次运行因重启或插件重载中断，请重新处理。", time.time()),
        )
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def settings(self) -> dict[str, Any]:
        row = self.db.execute("SELECT value FROM settings WHERE id=1").fetchone()
        return validate_settings(json.loads(row[0]) if row else {})

    def save_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        value = validate_settings(patch, self.settings())
        self.db.execute(
            "INSERT OR REPLACE INTO settings VALUES (1, ?)",
            (json.dumps(value, ensure_ascii=False),),
        )
        self.db.commit()
        return value

    def remember_session(self, umo: str, label: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO sessions VALUES (?,?,?)", (umo, label[:120], time.time())
        )
        self.db.execute(
            "DELETE FROM sessions WHERE umo NOT IN "
            "(SELECT umo FROM sessions ORDER BY updated_at DESC LIMIT 100)"
        )
        self.db.commit()

    def sessions(self) -> list[dict]:
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT umo,label FROM sessions ORDER BY updated_at DESC LIMIT 100"
            )
        ]

    def create_job(
        self,
        url: str,
        umo: str = "",
        sender: str = "",
        question: str = "",
        *,
        publish_result: bool = False,
    ) -> dict:
        if type(publish_result) is not bool:
            raise ValueError("投递结果开关必须是布尔值。")
        now = time.time()
        identity = uuid.uuid4().hex[:16]
        self.db.execute(
            "INSERT INTO jobs "
            "(id,url,umo,sender,question,status,stage,title,progress,error,result,publish_result,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                identity,
                url,
                umo,
                sender,
                question[:1000],
                "queued",
                "等待处理",
                "",
                0,
                "",
                "",
                int(publish_result),
                now,
                now,
            ),
        )
        if umo and not publish_result:
            # Keep the latest shared-video identity even if the task history is pruned.
            self.db.execute(
                "INSERT OR REPLACE INTO video_reads VALUES (?,?,?,?)", (umo, sender, identity, now)
            )
        self.db.execute(
            "DELETE FROM jobs WHERE status NOT IN ('queued','running') AND id NOT IN "
            "(SELECT id FROM jobs ORDER BY created_at DESC LIMIT 200)"
        )
        self.db.commit()
        return self.job(identity)

    def job(self, identity: str) -> dict | None:
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (identity,)).fetchone()
        return self._job(row)

    @staticmethod
    def _job(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        result = dict(row)
        result["publish_result"] = result.get("publish_result") == 1
        return result

    def jobs(self) -> list[dict]:
        return [
            self._job(row)
            for row in self.db.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 60")
        ]

    def latest_background_job(
        self, umo: str, sender: str, max_age: float, shared: bool = False
    ) -> dict | None:
        cutoff = time.time() - max_age
        row = self.db.execute(
            "SELECT job_id,shared_at FROM video_reads WHERE umo=? AND sender=? AND shared_at>?",
            (umo, sender, cutoff),
        ).fetchone()
        if row is None and shared:
            row = self.db.execute(
                "SELECT job_id,shared_at FROM video_reads WHERE umo=? AND shared_at>? "
                "ORDER BY shared_at DESC LIMIT 1",
                (umo, cutoff),
            ).fetchone()
        if row is None:
            return None
        return self.job(row["job_id"]) or {
            "id": row["job_id"],
            "status": "unavailable",
            "created_at": row["shared_at"],
        }

    def update_job(self, identity: str, **values: Any) -> None:
        fields = {"status", "stage", "title", "progress", "error", "result", "video_key"}
        if not values or not set(values) <= fields:
            raise ValueError("Invalid job update")
        if "video_key" in values and (
            not isinstance(values["video_key"], str) or len(values["video_key"]) > 200
        ):
            raise ValueError("Invalid video key")
        values["updated_at"] = time.time()
        assignments = ",".join(f"{key}=?" for key in values)
        with self.db:
            cursor = self.db.execute(
                f"UPDATE jobs SET {assignments} WHERE id=?", (*values.values(), identity)
            )
            if "video_key" in values and cursor.rowcount:
                self.db.execute(
                    "UPDATE message_videos SET video_key=? WHERE job_id=?",
                    (values["video_key"], identity),
                )

    def remember_message_job(self, umo: str, message_id: str, job_id: str) -> None:
        """Bind a QQ message to its exact job, independent of the latest video context."""
        if not umo or message_id is None or str(message_id).strip() == "" or not job_id:
            return
        message_id = str(message_id)
        if not isinstance(umo, str) or len(umo) > 250 or len(message_id) > 200:
            raise ValueError("Invalid message identity")
        job = self.job(job_id)
        if job and job["umo"] != umo:
            raise ValueError("Video job belongs to another conversation")
        with self.db:
            self.db.execute(
                "INSERT INTO message_videos (umo,message_id,job_id,video_key,created_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(umo,message_id) DO UPDATE SET job_id=excluded.job_id, "
                "video_key=excluded.video_key,created_at=excluded.created_at",
                (umo, message_id, job_id, job.get("video_key", "") if job else "", time.time()),
            )

    def message_job(self, umo: str, message_id: str, max_age: float) -> dict | None:
        """Resolve only the quoted message in this UMO; never fall back to recent context.

        A known reference without available evidence is an ``unavailable`` blocker.
        After job-history pruning a complete, fresh cache can still recover the exact
        persisted video key, reported as completed with ``recovered=True``.
        """
        row = self.db.execute(
            "SELECT * FROM message_videos WHERE umo=? AND message_id=?", (umo, str(message_id))
        ).fetchone()
        if row is None:
            return None
        unavailable = {
            "id": row["job_id"],
            "umo": umo,
            "message_id": str(message_id),
            "status": "unavailable",
            "video_key": "",
            "created_at": row["created_at"],
        }
        if row["created_at"] <= time.time() - max_age:
            return unavailable
        job = self.job(row["job_id"])
        if job is not None and job["umo"] != umo:
            return unavailable
        if job is not None and job["status"] != "completed":
            return {**job, "message_id": str(message_id)}
        key = (job.get("video_key") if job else "") or row["video_key"]
        cached = self.get_video(key, max_age) if key else None
        if not cached or not cached[1].complete or not cached[1].text.strip():
            return unavailable
        if job is not None:
            return {**job, "video_key": key, "message_id": str(message_id)}
        return {**unavailable, "status": "completed", "video_key": key, "recovered": True}

    def find_video_job(self, umo: str, url: str, max_age: float) -> dict | None:
        """Find this conversation's latest job for an exact, caller-normalized video URL.

        Pending or failed latest jobs remain visible to callers as blockers instead of
        being replaced with an earlier completed task or the current video context.
        """
        row = self.db.execute(
            "SELECT * FROM jobs WHERE umo=? AND url=? AND created_at>? "
            "ORDER BY created_at DESC,rowid DESC LIMIT 1",
            (umo, url, time.time() - max_age),
        ).fetchone()
        return self._job(row)

    def find_video_material(
        self,
        umo: str,
        candidate: str | VideoRef,
        max_age: float,
        *,
        resolved_alias: str = "",
    ) -> dict | None:
        """Recover exact video/P evidence behind this conversation's URL aliases.

        BV/av identity and page, or an already persisted job video key, prove the
        association. A caller that has safely resolved an allowlisted redirect to
        ``candidate`` may also pass its original URL as ``resolved_alias``; only
        an exact job URL match then proves that alias. This method never resolves
        redirects itself. Titles, unresolved short URLs and recent contexts never
        prove identity. An available cache wins over redundant newer pending tasks,
        while the returned job's real status is retained with ``material_ready=True``.
        """
        if isinstance(candidate, VideoRef):
            reference = parse_video_ref(f"{candidate.identifier}?p={candidate.page}")
        else:
            reference = parse_video_ref(candidate)
        if reference is None:
            return None

        def matches(ref: VideoRef | None, info: VideoInfo) -> bool:
            if ref is None or ref.page != info.page:
                return False
            if ref.identifier.startswith("BV"):
                return ref.identifier == info.bvid
            return ref.identifier.startswith("av") and int(ref.identifier[2:]) == info.aid

        cutoff = time.time() - max_age
        materials: list[tuple[str, VideoInfo]] = []
        for row in self.db.execute(
            "SELECT key,info,transcript FROM videos WHERE updated_at>? ORDER BY updated_at DESC",
            (cutoff,),
        ):
            try:
                info = VideoInfo(**json.loads(row["info"]))
                transcript = Transcript.from_dict(json.loads(row["transcript"]))
                if (
                    row["key"] == info.key
                    and matches(reference, info)
                    and transcript.complete
                    and transcript.text.strip()
                ):
                    materials.append((row["key"], info))
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
        if not materials:
            return None

        jobs = self.db.execute(
            "SELECT * FROM jobs WHERE umo=? AND created_at>? "
            "ORDER BY CASE WHEN status='completed' THEN 0 "
            "WHEN status IN ('failed','cancelled') THEN 1 ELSE 2 END, "
            "created_at DESC,rowid DESC",
            (umo, cutoff),
        ).fetchall()
        for row in jobs:
            job = self._job(row)
            job_reference = parse_video_ref(job["url"])
            for key, info in materials:
                if (
                    job["video_key"] != key
                    and not matches(job_reference, info)
                    and not (resolved_alias and job["url"] == resolved_alias)
                ):
                    continue
                if job["video_key"] != key:
                    # update_job commits the recovered key and message mappings together.
                    self.update_job(job["id"], video_key=key)
                    job = self.job(job["id"])
                return {**job, "video_key": key, "recovered": True, "material_ready": True}
        return None

    def cache(self, info: VideoInfo, transcript: Transcript, summary: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO videos VALUES (?,?,?,?,?)",
            (
                info.key,
                json.dumps(info.to_dict(), ensure_ascii=False),
                json.dumps(transcript.to_dict(), ensure_ascii=False),
                summary,
                time.time(),
            ),
        )
        self.db.commit()

    def get_video(self, key: str, max_age: float) -> tuple[VideoInfo, Transcript, str] | None:
        row = self.db.execute(
            "SELECT * FROM videos WHERE key=? AND updated_at>?", (key, time.time() - max_age)
        ).fetchone()
        if not row:
            return None
        return (
            VideoInfo(**json.loads(row["info"])),
            Transcript.from_dict(json.loads(row["transcript"])),
            row["summary"],
        )

    def bind_context(self, umo: str, sender: str, key: str) -> None:
        if not umo:
            return
        self.db.execute(
            "INSERT OR REPLACE INTO contexts VALUES (?,?,?,?)", (umo, sender, key, time.time())
        )
        self.db.commit()

    def get_context(
        self, umo: str, sender: str, max_age: float, shared: bool = False
    ) -> str | None:
        row = self.db.execute(
            "SELECT video_key FROM contexts WHERE umo=? AND sender=? AND updated_at>?",
            (umo, sender, time.time() - max_age),
        ).fetchone()
        if not row and shared:
            row = self.db.execute(
                "SELECT video_key FROM contexts WHERE umo=? AND updated_at>? ORDER BY updated_at DESC LIMIT 1",
                (umo, time.time() - max_age),
            ).fetchone()
        return row[0] if row else None

    def prune(self, max_age: float) -> None:
        cutoff = time.time() - max_age
        self.db.execute("DELETE FROM videos WHERE updated_at<?", (cutoff,))
        self.db.execute("DELETE FROM contexts WHERE updated_at<?", (cutoff,))
        self.db.execute("DELETE FROM video_reads WHERE shared_at<?", (cutoff,))
        self.db.execute("DELETE FROM message_videos WHERE created_at<?", (cutoff,))
        self.db.commit()

    def clear_cache(self) -> None:
        self.db.execute("DELETE FROM videos")
        self.db.execute("DELETE FROM contexts")
        self.db.execute("DELETE FROM video_reads")
        self.db.execute("DELETE FROM message_videos")
        self.db.execute("UPDATE jobs SET video_key=''")
        self.db.commit()
