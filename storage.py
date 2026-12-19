"""Transactional state for jobs, transcripts and conversation-local references."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from .links import parse_video_ref
from .models import Transcript, VideoInfo, VideoRef
from .settings import validate_settings


class Store:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "reader.sqlite3"
        self.db = sqlite3.connect(self.path)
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
            CREATE TABLE IF NOT EXISTS share_history (
                umo TEXT NOT NULL, sender TEXT NOT NULL, job_id TEXT PRIMARY KEY,
                shared_at REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS shares_sender ON share_history(umo, sender, shared_at);
            CREATE INDEX IF NOT EXISTS shares_group ON share_history(umo, shared_at);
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
        self._migrate_cache()
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}
        if "publish_result" not in columns:
            # Existing tasks have never explicitly opted into the new delivery mode.
            self.db.execute("ALTER TABLE jobs ADD COLUMN publish_result INTEGER NOT NULL DEFAULT 0")
        if "video_key" not in columns:
            self.db.execute("ALTER TABLE jobs ADD COLUMN video_key TEXT NOT NULL DEFAULT ''")
        if "cache_blocked" not in columns:
            self.db.execute("ALTER TABLE jobs ADD COLUMN cache_blocked INTEGER NOT NULL DEFAULT 0")
        self.db.execute(
            "UPDATE jobs SET status='failed', stage='已中断', error=?, updated_at=? "
            "WHERE status IN ('queued','running')",
            ("上次运行因重启或插件重载中断，请重新处理。", time.time()),
        )
        self.db.commit()

    def _migrate_cache(self) -> None:
        """Index the existing cache once, without changing any validity timestamps."""
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(videos)")}
        if "search_text" in columns:
            return
        self.db.execute("BEGIN")
        with self.db:
            if self.db.execute("PRAGMA table_info(video_reads)").fetchone():
                self.db.execute(
                    "INSERT OR IGNORE INTO share_history SELECT umo,sender,job_id,shared_at "
                    "FROM video_reads"
                )
            for declaration in (
                "bvid TEXT",
                "aid TEXT",
                "page INTEGER",
                "search_text TEXT",
                "source TEXT",
                "language TEXT",
                "segment_count INTEGER",
                "starred INTEGER NOT NULL DEFAULT 0",
                "outline TEXT NOT NULL DEFAULT ''",
            ):
                self.db.execute(f"ALTER TABLE videos ADD COLUMN {declaration}")
            for row in self.db.execute("SELECT key,info,transcript FROM videos"):
                try:
                    info = VideoInfo(**json.loads(row["info"]))
                    transcript = Transcript.from_dict(json.loads(row["transcript"]))
                    if row["key"] != info.key:
                        continue
                    fields = self._cache_fields(info, transcript)
                except (ValueError, TypeError, KeyError, AttributeError):
                    continue
                self.db.execute(
                    "UPDATE videos SET bvid=?,aid=?,page=?,search_text=?,source=?,"
                    "language=?,segment_count=? WHERE key=?",
                    (*fields, info.key),
                )
            self.db.execute("CREATE INDEX videos_bv_page ON videos(bvid,page,updated_at)")
            self.db.execute("CREATE INDEX videos_av_page ON videos(aid,page,updated_at)")
            self.db.execute("CREATE INDEX videos_age ON videos(updated_at)")

    @staticmethod
    def _cache_fields(info: VideoInfo, transcript: Transcript) -> tuple:
        # Only complete text belongs in the library. The denormalized plain text avoids
        # walking every segment of every video or matching JSON field names for a search.
        return (
            info.bvid,
            str(info.aid),
            info.page,
            transcript.text.strip() if transcript.complete else "",
            transcript.source,
            transcript.language,
            len(transcript.segments),
        )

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
        retry_of: str = "",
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
            if retry_of:
                # A dashboard retry replaces the worker, not the original QQ share time.
                self.db.execute(
                    "UPDATE share_history SET job_id=? WHERE umo=? AND sender=? AND job_id=?",
                    (identity, umo, sender, retry_of),
                )
                self.db.execute(
                    "UPDATE message_videos SET job_id=?,video_key='' WHERE umo=? AND job_id=?",
                    (identity, umo, retry_of),
                )
            else:
                self.db.execute(
                    "INSERT INTO share_history VALUES (?,?,?,?)", (umo, sender, identity, now)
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
        result.pop("cache_blocked", None)
        result["publish_result"] = result.get("publish_result") == 1
        return result

    def jobs(self) -> list[dict]:
        return [
            self._job(row)
            for row in self.db.execute(
                "SELECT * FROM jobs ORDER BY status IN ('queued','running') DESC,"
                "created_at DESC,rowid DESC LIMIT 60"
            )
        ]

    def reshare(self, job: dict) -> None:
        """An in-flight read may be reused, but it is still a new user action."""
        if job["umo"] and not job["publish_result"]:
            with self.db:
                self.db.execute(
                    "INSERT OR REPLACE INTO share_history VALUES (?,?,?,?)",
                    (job["umo"], job["sender"], job["id"], time.time()),
                )

    def recent_shared(self, umo: str, sender: str, max_age: float, limit: int = 2) -> list[str]:
        """Newest distinct complete shares, stopping at missing or pending evidence."""
        if limit < 1:
            return []
        now = time.time()
        cutoff = now - self.settings()["cache_hours"] * 3600
        result = []
        for row in self.db.execute(
            "SELECT j.status,j.video_key,v.updated_at,v.segment_count FROM share_history h "
            "LEFT JOIN jobs j ON h.job_id=j.id AND h.umo=j.umo AND h.sender=j.sender "
            "LEFT JOIN videos v ON j.video_key=v.key AND v.search_text<>'' "
            "WHERE h.umo=? AND h.sender=? AND h.shared_at>? "
            "ORDER BY h.shared_at DESC,h.rowid DESC",
            (umo, sender, now - max_age),
        ):
            if (
                row["status"] != "completed"
                or not row["segment_count"]
                or row["updated_at"] <= cutoff
            ):
                break
            if row["video_key"] not in result:
                result.append(row["video_key"])
                if len(result) >= limit:
                    break
        return result

    def latest_background_job(
        self, umo: str, sender: str, max_age: float, shared: bool = False
    ) -> dict | None:
        cutoff = time.time() - max_age
        row = self.db.execute(
            "SELECT job_id,shared_at FROM share_history WHERE umo=? AND sender=? AND shared_at>? "
            "ORDER BY shared_at DESC,rowid DESC LIMIT 1",
            (umo, sender, cutoff),
        ).fetchone()
        if row is None and shared:
            row = self.db.execute(
                "SELECT job_id,shared_at FROM share_history WHERE umo=? AND shared_at>? "
                "ORDER BY shared_at DESC,rowid DESC LIMIT 1",
                (umo, cutoff),
            ).fetchone()
        if row is None:
            return None
        job = self.job(row["job_id"]) or {
            "id": row["job_id"],
            "status": "unavailable",
            "created_at": row["shared_at"],
        }
        return {**job, "shared_at": row["shared_at"]}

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
            "SELECT * FROM jobs WHERE umo=? AND url=? AND created_at>? AND cache_blocked=0 "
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
        is_bv = reference.identifier.startswith("BV")
        field = "bvid" if is_bv else "aid"
        identifier = reference.identifier if is_bv else reference.identifier[2:]
        for row in self.db.execute(
            f"SELECT key,info,transcript FROM videos WHERE {field}=? AND page=? AND updated_at>? "
            "AND search_text<>'' ORDER BY updated_at DESC",
            (identifier, reference.page, cutoff),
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
            "SELECT * FROM jobs WHERE umo=? AND created_at>? AND cache_blocked=0 "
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
            "INSERT INTO videos (key,info,transcript,summary,updated_at,bvid,aid,page,"
            "search_text,source,language,segment_count) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET info=excluded.info,summary=excluded.summary,"
            "updated_at=excluded.updated_at,bvid=excluded.bvid,aid=excluded.aid,page=excluded.page,"
            "source=excluded.source,language=excluded.language,segment_count=excluded.segment_count,"
            "search_text=excluded.search_text,transcript=excluded.transcript,"
            "outline=CASE WHEN videos.transcript=excluded.transcript THEN videos.outline ELSE '' END",
            (
                info.key,
                json.dumps(info.to_dict(), ensure_ascii=False),
                json.dumps(transcript.to_dict(), ensure_ascii=False),
                summary,
                time.time(),
                *self._cache_fields(info, transcript),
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

    def recent_library_keys(self, max_age: float, limit: int = 200) -> list[str]:
        """Select keys only. Load transcripts individually after checking index membership."""
        return [
            row[0]
            for row in self.db.execute(
                "SELECT key FROM videos WHERE updated_at>? AND search_text<>'' "
                "ORDER BY updated_at DESC,key LIMIT ?",
                (time.time() - max_age, limit),
            )
        ]

    def library_page(
        self, *, query: str, starred: bool, page: int, page_size: int, cutoff: float
    ) -> dict:
        """Run potentially large substring searches on a dedicated read-only connection."""
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            available = "updated_at>:cutoff AND search_text<>'' AND json_valid(info)"
            args = {
                "cutoff": cutoff,
                "q": query,
                "offset": (page - 1) * page_size,
                "size": page_size,
            }
            where = available + (" AND starred=1" if starred else "")
            if query:
                where += """ AND (
                    instr(lower(bvid),lower(:q)) OR
                    instr(lower(json_extract(info,'$.title')),lower(:q)) OR
                    instr(lower(json_extract(info,'$.part_title')),lower(:q)) OR
                    instr(lower(json_extract(info,'$.author')),lower(:q)) OR
                    instr(lower(search_text),lower(:q))
                )"""
            total = db.execute(f"SELECT count(*) FROM videos WHERE {where}", args).fetchone()[0]
            count = db.execute(
                f"SELECT count(*) FROM videos WHERE {available} AND starred=1", args
            ).fetchone()[0]
            rows = db.execute(
                f"""SELECT info,updated_at,starred,source,language,segment_count,
                    outline<>'' AS has_outline,
                    substr(search_text,CASE WHEN :q='' THEN 1 ELSE
                        max(1,instr(lower(search_text),lower(:q))-36) END,120) AS snippet
                    FROM videos WHERE {where}
                    ORDER BY updated_at DESC,key LIMIT :size OFFSET :offset""",
                args,
            )
            items = []
            for row in rows:
                record = dict(row)
                info = VideoInfo(**json.loads(record.pop("info")))
                items.append(
                    {
                        **info.to_dict(),
                        **record,
                        "key": info.key,
                        "url": info.url,
                        "starred": bool(row["starred"]),
                        "has_outline": bool(row["has_outline"]),
                    }
                )
            return {
                "items": items,
                "total": total,
                "page": page,
                "page_size": page_size,
                "starred_count": count,
            }

    def library_metadata(self, key: str, cutoff: float) -> dict | None:
        row = self.db.execute(
            "SELECT updated_at,starred,outline FROM videos "
            "WHERE key=? AND updated_at>? AND search_text<>''",
            (key, cutoff),
        ).fetchone()
        return dict(row) if row else None

    def edit_video(
        self,
        key: str,
        updated_at: float,
        *,
        starred: bool | None = None,
        outline: str | None = None,
    ) -> bool:
        # A star or a generated outline must never extend cache freshness.
        with self.db:
            return bool(
                self.db.execute(
                    "UPDATE videos SET starred=coalesce(?,starred),outline=coalesce(?,outline) "
                    "WHERE key=? AND updated_at=?",
                    (starred, outline, key, updated_at),
                ).rowcount
            )

    def delete_video(self, key: str) -> None:
        """Remove one cache entry, leaving past reports and task results as history."""
        with self.db:
            self.db.execute("DELETE FROM videos WHERE key=?", (key,))
            self.db.execute("DELETE FROM contexts WHERE video_key=?", (key,))
            self.db.execute("DELETE FROM message_videos WHERE video_key=?", (key,))
            self.db.execute(
                "UPDATE jobs SET video_key='',cache_blocked=1 WHERE video_key=?", (key,)
            )

    def bind_context(self, umo: str, sender: str, key: str, *, job_id: str = "") -> None:
        if not umo:
            return
        shared_at = time.time()
        if job_id:
            row = self.db.execute(
                "SELECT job_id,shared_at FROM share_history WHERE umo=? AND sender=? "
                "ORDER BY shared_at DESC,rowid DESC LIMIT 1",
                (umo, sender),
            ).fetchone()
            if row is None or row["job_id"] != job_id:
                return
            shared_at = row["shared_at"]
        self.db.execute(
            "INSERT OR REPLACE INTO contexts VALUES (?,?,?,?)", (umo, sender, key, shared_at)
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
        self.db.execute("DELETE FROM share_history WHERE shared_at<?", (cutoff,))
        self.db.execute("DELETE FROM message_videos WHERE created_at<?", (cutoff,))
        self.db.commit()

    def clear_cache(self) -> None:
        self.db.execute("DELETE FROM videos")
        self.db.execute("DELETE FROM contexts")
        self.db.execute("DELETE FROM share_history")
        if self.db.execute("PRAGMA table_info(video_reads)").fetchone():
            self.db.execute("DELETE FROM video_reads")
        self.db.execute("DELETE FROM message_videos")
        self.db.execute("UPDATE jobs SET video_key='',cache_blocked=1")
        self.db.commit()
