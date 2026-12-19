"""Durability and idempotence tests for scheduled reports and delivery parts."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.digest_store import DigestStore
from astrbot_plugin_bili_reader.models import ReaderError

TARGET_A = "qq:GroupMessage:100"
TARGET_B = "qq:GroupMessage:200"
BV = "BV1xx411c7mD"


class DigestStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.store = DigestStore(self.root)
        self.subscription = self.store.save_subscription({"keywords": ["技术"]})

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    def run_record(self, occurrence="2026-10-25"):
        return self.store.claim_run(self.subscription["id"], occurrence, self.subscription)

    def reopen(self):
        self.store.close()
        self.store = DigestStore(self.root)

    def test_subscription_defaults_uuid_and_unknown_update(self):
        self.assertFalse(self.subscription["enabled"])
        self.assertTrue(re.fullmatch(r"[0-9a-f]{32}", self.subscription["id"]))
        self.assertEqual(self.store.list_subscriptions(enabled_only=True), [])
        with self.assertRaises(ReaderError) as raised:
            self.store.save_subscription({"id": "0" * 32, "keywords": ["不是新建"]})
        self.assertEqual(raised.exception.code, "not_found")
        with self.assertRaises(ValueError):
            self.store.save_subscription({"keywords": ["技术"], "enabled": True})
        self.assertEqual(len(self.store.list_subscriptions()), 1)

    def test_legacy_subscription_defaults_daily_full_without_visual_fallback(self):
        current = self.subscription.copy()
        for key in ("weekdays", "report_format", "allow_visual", "writing_style"):
            del current[key]
        with self.store.db:
            self.store.db.execute(
                "UPDATE subscriptions SET config=? WHERE id=?",
                (json.dumps(current), current["id"]),
            )
        self.reopen()
        stored = self.store.get_subscription(current["id"])
        self.assertEqual(stored["weekdays"], list(range(1, 8)))
        self.assertEqual(stored["keywords"], current["keywords"])
        self.assertEqual(stored["report_format"], "full")
        self.assertFalse(stored["allow_visual"])
        self.assertEqual(stored["writing_style"], "")

    def test_validated_writing_preferences_are_per_subscription(self):
        identity = self.subscription["id"]
        self.store.save_subscription(
            {
                "id": identity,
                "report_format": "brief",
                "writing_style": "  给入门读者  ",
                "allow_visual": True,
            }
        )
        self.reopen()
        stored = self.store.save_subscription({"id": identity, "time": "10:00"})
        self.assertTrue(stored["allow_visual"])
        self.assertEqual(stored["writing_style"], "给入门读者")
        self.assertEqual(stored["report_format"], "brief")
        other = self.store.save_subscription({"keywords": ["历史"]})
        self.assertFalse(other["allow_visual"])
        self.assertEqual(other["writing_style"], "")
        self.assertEqual(other["report_format"], "full")
        for invalid in (
            {"allow_visual": 1},
            {"writing_style": 1},
            {"writing_style": "例" * 501},
            {"report_format": "auto"},
            {"report_format": []},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.save_subscription({"id": identity, **invalid})

    def test_pending_work_ignores_history_limit_and_reports_without_send_permission(self):
        first = self.run_record("manual:original")
        self.store.update_run(first["id"], status="ready", content="待投递")
        with self.store.db:
            self.store.db.executemany(
                "INSERT INTO runs(id,subscription_id,occurrence,config,status,created_at,updated_at)"
                " VALUES (?,?,?,?,'ready',?,?)",
                (
                    (
                        str(index),
                        self.subscription["id"],
                        f"manual:{index}",
                        json.dumps({"_preview": True}),
                        first["created_at"] + 1,
                        first["created_at"] + 1,
                    )
                    for index in range(1001)
                ),
            )
        self.assertEqual(
            self.store.pending_runs(due_at=first["created_at"]), [self.store.get_run(first["id"])]
        )

    def test_edit_preserves_creation_time_and_does_not_trust_external_timestamps(self):
        identity = self.subscription["id"]
        old_created = self.subscription["created_at"]
        with patch(
            "astrbot_plugin_bili_reader.digest_store.time.time", return_value=old_created + 100
        ):
            result = self.store.save_subscription(
                {"id": identity, "name": "新名称", "created_at": -1, "updated_at": -1}
            )
        self.assertEqual(result["created_at"], old_created)
        self.assertEqual(result["updated_at"], old_created + 100)
        self.assertEqual(result["keywords"], ["技术"])

    def test_occurrence_is_claimed_once_even_from_two_connections(self):
        other = DigestStore(self.root)
        try:
            claimed = self.run_record()
            self.assertIsNotNone(claimed)
            self.assertIsNone(
                other.claim_run(self.subscription["id"], "2026-10-25", self.subscription)
            )
            self.assertEqual(len(self.store.list_runs()), 1)
        finally:
            other.close()

    def test_configuration_snapshot_and_history_survive_edit_and_delete(self):
        run = self.run_record()
        self.store.update_run(
            run["id"], content="原日报", diagnostics=["已读取"], selected=[{"bvid": BV}]
        )
        self.store.prepare_outbox(run["id"], {TARGET_A: ["原投递"]})
        self.subscription["keywords"].append("后加的词")
        self.store.save_subscription(
            {"id": self.subscription["id"], "name": "改名", "keywords": ["新词"]}
        )
        self.assertTrue(self.store.delete_subscription(self.subscription["id"]))
        stored = self.store.get_run(run["id"])
        self.assertEqual(stored["config"]["keywords"], ["技术"])
        self.assertEqual(stored["content"], "原日报")
        self.assertEqual(stored["selected"], [{"bvid": BV}])
        self.assertEqual(self.store.list_outbox(run["id"])[0]["text"], "原投递")

    def test_preparing_outbox_again_never_rewrites_receipts_or_text(self):
        run = self.run_record()
        self.store.prepare_outbox(run["id"], {TARGET_A: ["第一片", "第二片"]})
        self.store.mark_part(run["id"], TARGET_A, 0, "sending")
        self.store.mark_part(run["id"], TARGET_A, 0, "sent")
        self.store.prepare_outbox(run["id"], {TARGET_A: ["不能覆盖", "也不能覆盖"]})
        rows = self.store.list_outbox(run["id"])
        self.assertEqual([row["text"] for row in rows], ["第一片", "第二片"])
        self.assertEqual(rows[0]["status"], "sent")
        self.assertEqual(rows[0]["attempts"], 1)

    def test_restart_interrupted_build_and_uncertain_sending(self):
        building = self.run_record("build")
        sending = self.run_record("send")
        self.store.prepare_outbox(
            sending["id"], {TARGET_A: ["已发", "不确定", "已知失败", "尚未发"]}
        )
        self.store.mark_part(sending["id"], TARGET_A, 0, "sending")
        self.store.mark_part(sending["id"], TARGET_A, 0, "sent")
        self.store.mark_part(sending["id"], TARGET_A, 1, "sending")
        self.store.mark_part(
            sending["id"], TARGET_A, 2, "failed", attempts=2, next_retry_at=1_900_000_000
        )
        self.store.update_run(sending["id"], status="sending")
        self.reopen()
        self.assertEqual(self.store.get_run(building["id"])["status"], "interrupted")
        self.assertEqual(self.store.get_run(sending["id"])["status"], "uncertain")
        rows = self.store.list_outbox(sending["id"])
        self.assertEqual(
            [row["status"] for row in rows], ["sent", "uncertain", "failed", "pending"]
        )
        self.assertEqual(rows[2]["attempts"], 2)
        self.assertEqual(rows[2]["next_retry_at"], 1_900_000_000)

    def test_retry_skips_confirmed_and_uncertain_parts_unless_explicitly_confirmed(self):
        run = self.run_record()
        self.store.prepare_outbox(run["id"], {TARGET_A: ["已发", "可能发了", "确实失败"]})
        self.store.mark_part(run["id"], TARGET_A, 0, "sent")
        self.store.mark_part(run["id"], TARGET_A, 1, "uncertain", attempts=1)
        self.store.mark_part(run["id"], TARGET_A, 2, "failed", attempts=3)
        self.assertEqual(self.store.retry_outbox(run["id"]), 1)
        self.assertEqual(
            [row["status"] for row in self.store.list_outbox(run["id"])],
            ["sent", "uncertain", "pending"],
        )
        with self.assertRaises(ReaderError) as raised:
            self.store.mark_part(run["id"], TARGET_A, 1, "sending")
        self.assertEqual(raised.exception.code, "uncertain_delivery")
        self.assertEqual(self.store.retry_outbox(run["id"], include_uncertain=True), 1)
        self.assertEqual(self.store.list_outbox(run["id"])[0]["status"], "sent")
        self.store.mark_part(run["id"], TARGET_A, 0, "failed")
        self.assertEqual(self.store.list_outbox(run["id"])[0]["status"], "sent")

    def test_seen_is_scoped_by_subscription_target_and_configured_age(self):
        identity = self.subscription["id"]
        with patch("astrbot_plugin_bili_reader.digest_store.time.time", return_value=1_800_000_000):
            self.store.record_seen(identity, TARGET_A, [BV, BV], "run")
        with patch(
            "astrbot_plugin_bili_reader.digest_store.time.time",
            return_value=1_800_000_000 + 2 * 86400,
        ):
            self.assertEqual(self.store.seen_bvids(identity, TARGET_A, max_age_days=1), set())
            self.assertEqual(self.store.seen_bvids(identity, TARGET_A, [BV], max_age_days=3), {BV})
            self.assertEqual(self.store.seen_bvids(identity, TARGET_B), set())
            self.assertEqual(self.store.seen_bvids("another-subscription", TARGET_A), set())

    def test_run_filters_and_cancelled_history_survive_restart(self):
        first = self.run_record("one")
        second = self.run_record("two")
        self.store.update_run(first["id"], status="completed", content="完成")
        self.store.update_run(second["id"], status="cancelled", error="管理员取消")
        self.reopen()
        self.assertEqual(self.store.get_run(first["id"])["status"], "completed")
        self.assertEqual(self.store.get_run(second["id"])["status"], "cancelled")
        self.assertEqual(len(self.store.list_runs(status="completed")), 1)
        self.assertEqual(len(self.store.list_runs(subscription_id=self.subscription["id"])), 2)

    def test_recovering_old_receipts_cannot_replace_a_newer_seen_timestamp(self):
        identity = self.subscription["id"]
        recent, older = 1_800_000_000, 1_800_000_000 - 20 * 86400
        self.store.record_seen(identity, TARGET_A, [BV], "recent", seen_at=recent)
        changes = self.store.db.total_changes
        self.store.record_seen(identity, TARGET_A, [BV], "recent", seen_at=recent)
        self.assertEqual(self.store.db.total_changes, changes)
        self.store.record_seen(identity, TARGET_A, [BV], "older", seen_at=older)
        with patch("astrbot_plugin_bili_reader.digest_store.time.time", return_value=recent + 60):
            self.assertEqual(self.store.seen_bvids(identity, TARGET_A), {BV})
        row = self.store.db.execute("SELECT * FROM seen").fetchone()
        self.assertEqual(row["run_id"], "recent")
        self.assertEqual(row["seen_at"], recent)
        for invalid in (True, -1, float("nan"), float("inf")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.record_seen(identity, TARGET_A, [BV], "invalid", seen_at=invalid)


if __name__ == "__main__":
    unittest.main()
