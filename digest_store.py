"""Durable subscriptions, report snapshots and delivery receipts.

Outbox rows are committed before network delivery. A process restart converts
in-flight deliveries into uncertain results instead of guessing whether to resend.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any

from .digest_models import SUBSCRIPTION_DEFAULTS, validate_subscription
from .models import ReaderError

_RUN_STATES = {
    "building",
    "ready",
    "sending",
    "completed",
    "failed",
    "uncertain",
    "interrupted",
    "cancelled",
}
_PART_STATES = {"pending", "sending", "sent", "failed", "uncertain"}


class DigestStore:
    def __init__(self, directory: Path):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "digests.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA busy_timeout=5000;
            CREATE TABLE IF NOT EXISTS subscriptions (
                id TEXT PRIMARY KEY, config TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, subscription_id TEXT NOT NULL,
                occurrence TEXT NOT NULL, config TEXT NOT NULL,
                status TEXT NOT NULL, content TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '', diagnostics TEXT NOT NULL DEFAULT '[]',
                selected TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL, updated_at REAL NOT NULL,
                UNIQUE(subscription_id, occurrence));
            CREATE TABLE IF NOT EXISTS outbox (
                run_id TEXT NOT NULL, target TEXT NOT NULL, part INTEGER NOT NULL,
                text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                error TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
                next_retry_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
                PRIMARY KEY(run_id, target, part));
            CREATE TABLE IF NOT EXISTS seen (
                subscription_id TEXT NOT NULL, target TEXT NOT NULL,
                bvid TEXT NOT NULL, run_id TEXT NOT NULL, seen_at REAL NOT NULL,
                PRIMARY KEY(subscription_id, target, bvid));
            CREATE INDEX IF NOT EXISTS runs_created ON runs(created_at);
            CREATE INDEX IF NOT EXISTS runs_status_created ON runs(status, created_at);
            CREATE INDEX IF NOT EXISTS seen_recent ON seen(subscription_id, target, seen_at);
        """)
        now = time.time()
        with self.db:
            self.db.execute(
                "UPDATE runs SET status='interrupted', error=?, updated_at=? WHERE status='building'",
                ("上次构建因重启或重载中断，可手动重新生成。", now),
            )
            self.db.execute(
                "UPDATE outbox SET status='uncertain', error=?, next_retry_at=0, updated_at=? "
                "WHERE status='sending'",
                ("投递中断，无法确认是否已送达；请核对后再决定是否重试。", now),
            )
            self.db.execute(
                "UPDATE runs SET status='uncertain', error=?, updated_at=? WHERE status!='cancelled' "
                "AND (status='sending' OR id IN (SELECT run_id FROM outbox WHERE status='uncertain'))",
                ("部分投递结果不确定，不会自动重发；请核对后手动处理。", now),
            )

    def close(self) -> None:
        self.db.close()

    @staticmethod
    def _subscription(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        return {
            **deepcopy(SUBSCRIPTION_DEFAULTS),
            **json.loads(row["config"]),
            "id": row["id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_subscriptions(self, enabled_only: bool = False) -> list[dict]:
        rows = self.db.execute("SELECT * FROM subscriptions ORDER BY created_at, id")
        values = [self._subscription(row) for row in rows]
        return [value for value in values if not enabled_only or value["enabled"]]

    def get_subscription(self, identity: str) -> dict | None:
        return self._subscription(
            self.db.execute("SELECT * FROM subscriptions WHERE id=?", (identity,)).fetchone()
        )

    def save_subscription(self, patch: dict[str, Any]) -> dict:
        if not isinstance(patch, dict):
            raise ValueError("订阅配置必须是对象。")
        patch = {
            key: value for key, value in patch.items() if key not in {"created_at", "updated_at"}
        }
        identity = patch.get("id") or ""
        prior = self.get_subscription(identity) if identity else None
        if identity and prior is None:
            raise ReaderError("not_found", "找不到要修改的订阅。")
        config = validate_subscription(patch, prior)
        identity = identity or uuid.uuid4().hex
        config["id"] = identity
        now = time.time()
        encoded = json.dumps(config, ensure_ascii=False)
        with self.db:
            if prior is None:
                self.db.execute(
                    "INSERT INTO subscriptions VALUES (?,?,?,?)", (identity, encoded, now, now)
                )
            else:
                self.db.execute(
                    "UPDATE subscriptions SET config=?, updated_at=? WHERE id=?",
                    (encoded, now, identity),
                )
        return self.get_subscription(identity)

    def delete_subscription(self, identity: str) -> bool:
        # Historical runs and receipts deliberately have no cascading foreign key.
        with self.db:
            cursor = self.db.execute("DELETE FROM subscriptions WHERE id=?", (identity,))
        return cursor.rowcount > 0

    @staticmethod
    def _run(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        result = dict(row)
        for field in ("config", "diagnostics", "selected"):
            result[field] = json.loads(result[field])
        return result

    def claim_run(
        self, subscription_id: str, occurrence: str, config_snapshot: dict
    ) -> dict | None:
        if (
            not isinstance(subscription_id, str)
            or not subscription_id
            or not isinstance(occurrence, str)
            or not occurrence
            or len(occurrence) > 200
        ):
            raise ValueError("日报发生时间或订阅编号无效。")
        if not isinstance(config_snapshot, dict):
            raise ValueError("日报配置快照必须是对象。")
        # A completed schedule stays inside the catch-up window for six hours.
        # Skip the repeated write transaction. INSERT OR IGNORE still protects
        # concurrent schedulers that both observe a new occurrence below.
        if (
            occurrence.startswith("scheduled:")
            and self.db.execute(
                "SELECT 1 FROM runs WHERE subscription_id=? AND occurrence=?",
                (subscription_id, occurrence),
            ).fetchone()
        ):
            return None
        identity = uuid.uuid4().hex
        now = time.time()
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO runs "
                "(id,subscription_id,occurrence,config,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                (
                    identity,
                    subscription_id,
                    occurrence,
                    json.dumps(config_snapshot, ensure_ascii=False),
                    "building",
                    now,
                    now,
                ),
            )
        return self.get_run(identity) if cursor.rowcount else None

    def get_run(self, identity: str) -> dict | None:
        return self._run(self.db.execute("SELECT * FROM runs WHERE id=?", (identity,)).fetchone())

    def list_runs(
        self, subscription_id: str | None = None, status: str | None = None, limit: int = 100
    ) -> list[dict]:
        conditions, values = [], []
        if subscription_id is not None:
            conditions.append("subscription_id=?")
            values.append(subscription_id)
        if status is not None:
            conditions.append("status=?")
            values.append(status)
        query = "SELECT * FROM runs" + (" WHERE " + " AND ".join(conditions) if conditions else "")
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        values.append(max(1, min(1000, int(limit))))
        return [self._run(row) for row in self.db.execute(query, values)]

    def pending_runs(
        self, subscription_id: str | None = None, *, due_at: float | None = None
    ) -> list[dict]:
        """Read unfinished work independently of the dashboard's history limit.

        A non-preview report may have been saved just before a process exit,
        without any outbox rows yet. A preview only becomes deliverable once
        an explicit send request has created those rows.
        """
        params: dict[str, str | float] = {}
        scope, parts = "", ""
        if subscription_id is not None:
            scope = "AND r.subscription_id=:subscription_id"
            params["subscription_id"] = subscription_id
        if due_at is not None:
            scope += " AND r.status!='building'"
            parts = """AND (o.status='pending' OR
                      (o.status='failed' AND o.next_retry_at>0 AND o.next_retry_at<=:due_at))"""
            params["due_at"] = due_at
        query = f"""
            SELECT r.* FROM runs AS r
             WHERE r.status IN ('building','ready','sending','failed','uncertain')
               {scope}
               AND (r.status='building'
                    OR (r.status='ready' AND json_extract(r.config, '$._preview') IS NOT 1)
                    OR EXISTS (SELECT 1 FROM outbox AS o WHERE o.run_id=r.id {parts}))
             ORDER BY r.created_at, r.id
        """
        return [self._run(row) for row in self.db.execute(query, params)]

    def update_run(self, identity: str, **fields: Any) -> dict:
        if not fields or not set(fields) <= {
            "status",
            "content",
            "error",
            "diagnostics",
            "selected",
        }:
            raise ValueError("日报更新字段无效。")
        if "status" in fields and fields["status"] not in _RUN_STATES:
            raise ValueError("日报状态无效。")
        for field in ("content", "error"):
            if field in fields and not isinstance(fields[field], str):
                raise ValueError("日报内容及错误必须是文本。")
        for field in ("diagnostics", "selected"):
            if field in fields:
                if not isinstance(fields[field], list):
                    raise ValueError("日报记录必须是列表。")
                fields[field] = json.dumps(fields[field], ensure_ascii=False)
        fields["updated_at"] = time.time()
        assignments = ",".join(f"{field}=?" for field in fields)
        with self.db:
            cursor = self.db.execute(
                f"UPDATE runs SET {assignments} WHERE id=?", (*fields.values(), identity)
            )
            if not cursor.rowcount:
                raise ReaderError("not_found", "找不到这次日报。")
        return self.get_run(identity)

    def prepare_outbox(self, run_id: str, parts_by_target: dict[str, list[str]]) -> list[dict]:
        if self.get_run(run_id) is None:
            raise ReaderError("not_found", "找不到要投递的日报。")
        if not isinstance(parts_by_target, dict):
            raise ValueError("投递片段必须按会话分组。")
        rows = []
        now = time.time()
        for target, parts in parts_by_target.items():
            if (
                not isinstance(target, str)
                or not target
                or len(target) > 250
                or not isinstance(parts, list)
            ):
                raise ValueError("投递目标或片段无效。")
            for index, text in enumerate(parts):
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("投递片段不能为空。")
                rows.append((run_id, target, index, text, now))
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO outbox (run_id,target,part,text,updated_at) VALUES (?,?,?,?,?)",
                rows,
            )
        return self.list_outbox(run_id)

    def list_outbox(self, run_id: str) -> list[dict]:
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT * FROM outbox WHERE run_id=? ORDER BY target,part", (run_id,)
            )
        ]

    def mark_part(
        self,
        run_id: str,
        target: str,
        part: int,
        status: str,
        *,
        error: str = "",
        attempts: int | None = None,
        next_retry_at: float | None = None,
    ) -> dict:
        if status not in _PART_STATES:
            raise ValueError("投递片段状态无效。")
        if attempts is not None and (type(attempts) is not int or attempts < 0):
            raise ValueError("投递次数无效。")
        if next_retry_at is not None and (
            not isinstance(next_retry_at, (int, float))
            or not math.isfinite(next_retry_at)
            or next_retry_at < 0
        ):
            raise ValueError("重试时间无效。")
        with self.db:
            row = self.db.execute(
                "SELECT * FROM outbox WHERE run_id=? AND target=? AND part=?",
                (run_id, target, part),
            ).fetchone()
            if row is None:
                raise ReaderError("not_found", "找不到要更新的投递片段。")
            if row["status"] == "sent":
                return dict(row)
            if row["status"] == "uncertain" and status != "uncertain":
                raise ReaderError(
                    "uncertain_delivery", "此片段可能已送达，需要显式确认后才能重试。"
                )
            if attempts is None:
                attempts = row["attempts"] + (
                    1 if status == "sending" and row["status"] != "sending" else 0
                )
            if next_retry_at is None:
                next_retry_at = (
                    0 if status in {"sending", "sent", "uncertain"} else row["next_retry_at"]
                )
            self.db.execute(
                "UPDATE outbox SET status=?,error=?,attempts=?,next_retry_at=?,updated_at=? "
                "WHERE run_id=? AND target=? AND part=?",
                (status, error, attempts, next_retry_at, time.time(), run_id, target, part),
            )
        return dict(
            self.db.execute(
                "SELECT * FROM outbox WHERE run_id=? AND target=? AND part=?",
                (run_id, target, part),
            ).fetchone()
        )

    def retry_outbox(self, run_id: str, include_uncertain: bool = False) -> int:
        states = "('failed','uncertain')" if include_uncertain else "('failed')"
        with self.db:
            cursor = self.db.execute(
                f"UPDATE outbox SET status='pending',error='',next_retry_at=0,updated_at=? WHERE run_id=? AND status IN {states}",
                (time.time(), run_id),
            )
        return cursor.rowcount

    def seen_bvids(
        self,
        subscription_id: str,
        target: str,
        bvids: list[str] | None = None,
        *,
        max_age_days: int = 14,
    ) -> set[str]:
        if type(max_age_days) is not int or not 1 <= max_age_days <= 180:
            raise ValueError("去重期限必须是1至180天。")
        found = {
            row[0]
            for row in self.db.execute(
                "SELECT bvid FROM seen WHERE subscription_id=? AND target=? AND seen_at>=?",
                (subscription_id, target, time.time() - max_age_days * 86400),
            )
        }
        return found if bvids is None else found.intersection(bvids)

    def record_seen(
        self,
        subscription_id: str,
        target: str,
        bvids: list[str],
        run_id: str,
        *,
        seen_at: float | None = None,
    ) -> None:
        if not isinstance(bvids, (list, tuple, set)) or any(
            not isinstance(bvid, str) or re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid) is None
            for bvid in bvids
        ):
            raise ValueError("视频去重记录中有无效BV号。")
        seen_at = time.time() if seen_at is None else seen_at
        if type(seen_at) not in {int, float} or not math.isfinite(seen_at) or seen_at < 0:
            raise ValueError("投递确认时间无效。")
        with self.db:
            self.db.executemany(
                "INSERT INTO seen VALUES (?,?,?,?,?) ON CONFLICT(subscription_id,target,bvid) "
                "DO UPDATE SET run_id=excluded.run_id,seen_at=excluded.seen_at "
                "WHERE excluded.seen_at>seen.seen_at",
                [(subscription_id, target, bvid, run_id, seen_at) for bvid in dict.fromkeys(bvids)],
            )
