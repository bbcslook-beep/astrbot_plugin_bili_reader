"""Persistent quoted-message identity, including cache and task-history expiry."""

import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.models import Segment, Transcript, VideoInfo, VideoRef
from astrbot_plugin_bili_reader.storage import Store

UMO_A, UMO_B = "qq:GroupMessage:101", "qq:GroupMessage:202"


class MessageLinkTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.store = Store(self.root)
        self.first = VideoInfo("BV1xx411c7mD", 170001, 100, 1, "第一个视频", "作者", 30)
        self.second = VideoInfo("BV1xx411c7mE", 170002, 200, 1, "第二个视频", "作者", 30)

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    def complete(self, info, message="message-a"):
        job = self.store.create_job(info.bvid, UMO_A, "111")
        self.store.remember_message_job(UMO_A, message, job["id"])
        self.store.cache(
            info, Transcript("subtitle", "zh", [Segment(0, 30, info.title)]), "全文笔记"
        )
        self.store.update_job(job["id"], status="completed", video_key=info.key)
        return job

    def test_old_quote_stays_on_original_video_after_new_share_and_restart(self):
        original = self.complete(self.first)
        self.store.bind_context(UMO_A, "111", self.first.key)
        self.complete(self.second, "message-b")
        self.store.bind_context(UMO_A, "111", self.second.key)
        self.store.close()
        self.store = Store(self.root)
        quote = self.store.message_job(UMO_A, "message-a", 3600)
        self.assertEqual(quote["id"], original["id"])
        self.assertEqual(quote["video_key"], self.first.key)
        self.assertEqual(self.store.get_context(UMO_A, "111", 3600), self.second.key)

    def test_recent_distinct_shares_are_sender_local_with_an_unavailable_barrier(self):
        self.complete(self.first)
        blocker = self.store.create_job("av3", UMO_A, "111")
        self.complete(self.second, "second")
        self.complete(self.second, "second-copy")
        self.store.create_job("av4", UMO_B, "111")
        self.store.create_job("av5", UMO_A, "222")
        for status in ("queued", "running", "failed", "cancelled"):
            self.store.update_job(blocker["id"], status=status)
            self.assertEqual(self.store.recent_shared(UMO_A, "111", 3600), [self.second.key])
        self.assertEqual(self.store.recent_shared(UMO_A, "222", 3600), [])
        self.assertEqual(self.store.recent_shared(UMO_B, "111", 3600), [])
        with self.store.db:
            self.store.db.execute("DELETE FROM jobs WHERE id=?", (blocker["id"],))
        self.assertEqual(self.store.recent_shared(UMO_A, "111", 3600), [self.second.key])
        self.store.delete_video(self.second.key)
        self.assertEqual(self.store.recent_shared(UMO_A, "111", 3600), [])

    def test_jobs_keep_old_running_worker_above_history_cutoff(self):
        active = self.store.create_job("av100")
        self.store.update_job(active["id"], status="running")
        for i in range(65):
            job = self.store.create_job(f"av{i + 1}")
            self.store.update_job(job["id"], status="failed")
        self.assertEqual(self.store.jobs()[0]["id"], active["id"])
        self.assertEqual(len(self.store.jobs()), 60)

    def test_mapping_before_completion_is_updated_atomically_with_job_key(self):
        job = self.store.create_job(self.first.bvid, UMO_A, "111")
        self.store.remember_message_job(UMO_A, "source", job["id"])
        self.store.remember_message_job(UMO_A, "acknowledgement", job["id"])
        self.assertEqual(self.store.message_job(UMO_A, "source", 3600)["status"], "queued")
        self.store.update_job(job["id"], video_key=self.first.key, status="running")
        mappings = self.store.db.execute(
            "SELECT video_key FROM message_videos WHERE job_id=?", (job["id"],)
        ).fetchall()
        self.assertEqual([row[0] for row in mappings], [self.first.key, self.first.key])
        self.assertEqual(
            self.store.message_job(UMO_A, "acknowledgement", 3600)["status"], "running"
        )

    def test_binding_after_completion_copies_the_existing_job_video_key(self):
        job = self.complete(self.first)
        self.store.remember_message_job(UMO_A, "late-ack", job["id"])
        self.assertEqual(
            self.store.message_job(UMO_A, "late-ack", 3600)["video_key"], self.first.key
        )

    def test_pruned_job_can_recover_exact_complete_cache(self):
        job = self.complete(self.first)
        self.store.db.execute("DELETE FROM jobs WHERE id=?", (job["id"],))
        self.store.db.commit()
        reference = self.store.message_job(UMO_A, "message-a", 3600)
        self.assertEqual(reference["status"], "completed")
        self.assertTrue(reference["recovered"])
        self.assertEqual(reference["video_key"], self.first.key)

    def test_missing_job_and_cache_return_blocker_not_latest_video(self):
        job = self.complete(self.first)
        self.complete(self.second, "message-b")
        self.store.bind_context(UMO_A, "111", self.second.key)
        self.store.db.execute("DELETE FROM jobs WHERE id=?", (job["id"],))
        self.store.db.execute("DELETE FROM videos WHERE key=?", (self.first.key,))
        self.store.db.commit()
        reference = self.store.message_job(UMO_A, "message-a", 3600)
        self.assertEqual(reference["status"], "unavailable")
        self.assertEqual(reference["video_key"], "")
        self.assertEqual(self.store.get_context(UMO_A, "111", 3600), self.second.key)
        self.store.remember_message_job(UMO_A, "missing-job", "does-not-exist")
        self.assertEqual(
            self.store.message_job(UMO_A, "missing-job", 3600)["status"], "unavailable"
        )

    def test_reference_is_strictly_scoped_to_the_same_umo(self):
        job = self.complete(self.first)
        self.assertIsNone(self.store.message_job(UMO_B, "message-a", 3600))
        with self.assertRaises(ValueError):
            self.store.remember_message_job(UMO_B, "wrong-room", job["id"])
        self.assertIsNone(self.store.message_job(UMO_B, "wrong-room", 3600))

    def test_expired_and_incomplete_material_is_not_reported_as_ready(self):
        self.complete(self.first)
        self.store.db.execute(
            "UPDATE videos SET updated_at=? WHERE key=?", (time.time() - 7200, self.first.key)
        )
        self.store.db.commit()
        self.assertEqual(self.store.message_job(UMO_A, "message-a", 3600)["status"], "unavailable")
        self.store.cache(
            self.first,
            Transcript("subtitle", "zh", [Segment(0, 2, "只有开头")], complete=False),
            "部分笔记",
        )
        self.assertEqual(self.store.message_job(UMO_A, "message-a", 3600)["status"], "unavailable")

    def test_prune_removes_only_old_message_mappings(self):
        self.complete(self.first, "old-message")
        self.complete(self.second, "fresh-message")
        self.store.db.execute(
            "UPDATE message_videos SET created_at=? WHERE message_id=?",
            (time.time() - 7200, "old-message"),
        )
        self.store.db.commit()
        self.assertEqual(
            self.store.message_job(UMO_A, "old-message", 3600)["status"], "unavailable"
        )
        self.store.prune(3600)
        self.assertIsNone(self.store.message_job(UMO_A, "old-message", 3600))
        self.assertEqual(
            self.store.message_job(UMO_A, "fresh-message", 3600)["video_key"], self.second.key
        )

    def test_account_cache_clear_removes_message_and_job_video_associations(self):
        job = self.complete(self.first)
        self.store.clear_cache()
        self.assertIsNone(self.store.message_job(UMO_A, "message-a", 3600))
        self.assertEqual(self.store.job(job["id"])["video_key"], "")
        self.assertIsNone(self.store.get_video(self.first.key, 3600))

    def test_exact_video_lookup_uses_umo_and_url_instead_of_recent_context(self):
        original = self.complete(self.first)
        self.complete(self.second, "message-b")
        self.store.bind_context(UMO_A, "111", self.second.key)
        match = self.store.find_video_job(UMO_A, self.first.bvid, 3600)
        self.assertEqual(match["id"], original["id"])
        self.assertEqual(match["video_key"], self.first.key)
        self.assertIsNone(self.store.find_video_job(UMO_B, self.first.bvid, 3600))
        self.assertIsNone(self.store.find_video_job(UMO_A, self.first.url, 3600))

    def test_exact_video_lookup_keeps_latest_failed_job_as_blocker(self):
        self.complete(self.first)
        latest = self.store.create_job(self.first.bvid, UMO_A, "222")
        self.store.update_job(latest["id"], status="failed", error="尚未读完")
        found = self.store.find_video_job(UMO_A, self.first.bvid, 3600)
        self.assertEqual(found["id"], latest["id"])
        self.assertEqual(found["status"], "failed")
        self.assertEqual(found["video_key"], "")

    def test_exact_video_lookup_applies_job_creation_age(self):
        original = self.complete(self.first)
        self.store.db.execute(
            "UPDATE jobs SET created_at=? WHERE id=?", (time.time() - 7200, original["id"])
        )
        self.store.db.commit()
        self.assertIsNone(self.store.find_video_job(UMO_A, self.first.bvid, 3600))
        self.assertEqual(
            self.store.find_video_job(UMO_A, self.first.bvid, 10800)["id"], original["id"]
        )

    def legacy_material(self, url, *, info=None, status="completed", umo=UMO_A):
        info = info or self.first
        job = self.store.create_job(url, umo, "111")
        self.store.update_job(job["id"], status=status, title=info.title)
        self.store.cache(
            info, Transcript("subtitle", "zh", [Segment(0, 30, info.title)]), "全文中性笔记"
        )
        return job

    def test_material_recovers_bvid_full_url_tracking_alias_and_synchronizes_messages(self):
        job = self.legacy_material(
            f"https://www.bilibili.com/video/{self.first.bvid}?share_source=qq&p=1"
        )
        self.store.remember_message_job(UMO_A, "legacy-source", job["id"])
        self.assertEqual(self.store.job(job["id"])["video_key"], "")
        material = self.store.find_video_material(UMO_A, self.first.bvid, 3600)
        self.assertEqual(material["id"], job["id"])
        self.assertEqual(material["video_key"], self.first.key)
        self.assertTrue(material["material_ready"])
        self.assertTrue(material["recovered"])
        self.assertEqual(
            self.store.message_job(UMO_A, "legacy-source", 3600)["video_key"], self.first.key
        )
        self.assertIsNone(self.store.find_video_job(UMO_A, self.first.bvid, 3600))

    def test_material_matches_av_and_bv_using_cached_identity_in_both_directions(self):
        av_job = self.legacy_material(f"https://m.bilibili.com/video/av{self.first.aid}?p=1")
        first = self.store.find_video_material(UMO_A, VideoRef(self.first.bvid, 1), 3600)
        self.assertEqual(first["id"], av_job["id"])
        self.store.db.execute("DELETE FROM jobs WHERE id=?", (av_job["id"],))
        self.store.db.commit()
        bv_job = self.legacy_material(self.first.bvid)
        second = self.store.find_video_material(UMO_A, f"av{self.first.aid}", 3600)
        self.assertEqual(second["id"], bv_job["id"])
        self.assertEqual(second["video_key"], self.first.key)

    def test_material_preserves_page_identity_and_never_uses_an_unrelated_cache(self):
        page_two = VideoInfo(
            self.first.bvid, self.first.aid, 999, 2, "第二分P", "作者", 30, pages=2
        )
        page_two_job = self.legacy_material(f"{self.first.bvid}?p=2", info=page_two)
        self.store.cache(
            self.first, Transcript("subtitle", "zh", [Segment(0, 30, "第一分P")]), "第一分P全文"
        )
        found = self.store.find_video_material(UMO_A, VideoRef(self.first.bvid, 2), 3600)
        self.assertEqual(found["id"], page_two_job["id"])
        self.assertEqual(found["video_key"], page_two.key)
        self.assertIsNone(self.store.find_video_material(UMO_A, self.first.bvid, 3600))
        self.assertIsNone(self.store.find_video_material(UMO_A, self.second.bvid, 3600))

    def test_material_prefers_old_complete_evidence_over_new_redundant_pending(self):
        original = self.legacy_material(self.first.bvid)
        latest = self.store.create_job(self.first.url + "&share_source=qq", UMO_A, "111")
        material = self.store.find_video_material(UMO_A, self.first.url, 3600)
        self.assertEqual(material["id"], original["id"])
        self.assertEqual(material["status"], "completed")
        self.assertTrue(material["material_ready"])
        self.assertTrue(material["recovered"])
        self.assertEqual(self.store.job(latest["id"])["status"], "queued")

    def test_material_keeps_real_failed_or_running_status_when_full_evidence_exists(self):
        failed = self.legacy_material(self.first.bvid, status="failed")
        material = self.store.find_video_material(UMO_A, self.first.url, 3600)
        self.assertEqual(material["id"], failed["id"])
        self.assertEqual(material["status"], "failed")
        self.assertTrue(material["material_ready"])
        self.store.update_job(failed["id"], status="running")
        material = self.store.find_video_material(UMO_A, self.first.url, 3600)
        self.assertEqual(material["status"], "running")
        self.assertTrue(material["material_ready"])

    def test_material_lookup_is_same_umo_and_never_reads_recent_context(self):
        self.legacy_material(self.first.bvid)
        self.store.bind_context(UMO_B, "111", self.first.key)
        self.assertIsNone(self.store.find_video_material(UMO_B, self.first.bvid, 3600))
        self.legacy_material(self.second.bvid, info=self.second, umo=UMO_B)
        self.assertIsNone(self.store.find_video_material(UMO_B, self.first.bvid, 3600))

    def test_material_requires_fresh_complete_cache_and_in_window_job(self):
        job = self.legacy_material(self.first.bvid)
        self.store.cache(
            self.first,
            Transcript("subtitle", "zh", [Segment(0, 2, "部分文字")], complete=False),
            "部分",
        )
        self.assertIsNone(self.store.find_video_material(UMO_A, self.first.url, 3600))
        self.store.cache(
            self.first, Transcript("subtitle", "zh", [Segment(0, 30, "完整文字")]), "完整"
        )
        self.store.db.execute(
            "UPDATE videos SET updated_at=? WHERE key=?", (time.time() - 7200, self.first.key)
        )
        self.store.db.commit()
        self.assertIsNone(self.store.find_video_material(UMO_A, self.first.url, 3600))
        self.store.cache(
            self.first, Transcript("subtitle", "zh", [Segment(0, 30, "完整文字")]), "完整"
        )
        self.store.db.execute(
            "UPDATE jobs SET created_at=? WHERE id=?", (time.time() - 7200, job["id"])
        )
        self.store.db.commit()
        self.assertIsNone(self.store.find_video_material(UMO_A, self.first.url, 3600))

    def test_material_never_guesses_an_unresolved_short_link_by_unique_title(self):
        job = self.legacy_material("https://b23.tv/exact-short")
        self.assertIsNone(self.store.find_video_material(UMO_A, "https://b23.tv/exact-short", 3600))
        self.assertIsNone(self.store.find_video_material(UMO_A, self.first.bvid, 3600))
        self.store.update_job(job["id"], video_key=self.first.key)
        resolved = self.store.find_video_material(UMO_A, VideoRef(self.first.bvid, 1), 3600)
        self.assertEqual(resolved["id"], job["id"])
        self.assertEqual(resolved["video_key"], self.first.key)

    def test_verified_short_alias_recovers_legacy_cache_and_message_mapping(self):
        alias = "https://b23.tv/exact-short"
        job = self.legacy_material(alias)
        self.store.remember_message_job(UMO_A, "short-source", job["id"])
        material = self.store.find_video_material(
            UMO_A, VideoRef(self.first.bvid, 1), 3600, resolved_alias=alias
        )
        self.assertEqual(material["id"], job["id"])
        self.assertEqual(material["video_key"], self.first.key)
        self.assertTrue(material["material_ready"])
        self.assertEqual(
            self.store.message_job(UMO_A, "short-source", 3600)["video_key"], self.first.key
        )

    def test_verified_alias_requires_canonical_candidate_and_exact_original_url(self):
        alias = "https://b23.tv/exact-short"
        self.legacy_material(alias)
        self.assertIsNone(self.store.find_video_material(UMO_A, alias, 3600, resolved_alias=alias))
        self.assertIsNone(
            self.store.find_video_material(
                UMO_A, self.first.bvid, 3600, resolved_alias=alias + "?from=qq"
            )
        )
        self.assertIsNone(
            self.store.find_video_material(UMO_A, self.second.bvid, 3600, resolved_alias=alias)
        )

    def test_verified_alias_stays_in_same_conversation_and_requested_page(self):
        alias = "https://b23.tv/exact-short"
        job = self.legacy_material(alias)
        self.assertIsNone(
            self.store.find_video_material(UMO_B, self.first.bvid, 3600, resolved_alias=alias)
        )
        self.assertIsNone(
            self.store.find_video_material(
                UMO_A, VideoRef(self.first.bvid, 2), 3600, resolved_alias=alias
            )
        )
        self.assertEqual(self.store.job(job["id"])["video_key"], "")

    def test_verified_alias_still_requires_fresh_complete_material_and_job(self):
        alias = "https://b23.tv/exact-short"
        job = self.legacy_material(alias)
        self.store.cache(
            self.first,
            Transcript("subtitle", "zh", [Segment(0, 2, "只有开头")], complete=False),
            "部分",
        )
        self.assertIsNone(
            self.store.find_video_material(UMO_A, self.first.bvid, 3600, resolved_alias=alias)
        )
        self.store.cache(
            self.first, Transcript("subtitle", "zh", [Segment(0, 30, "完整文字")]), "完整"
        )
        self.store.db.execute(
            "UPDATE videos SET updated_at=? WHERE key=?", (time.time() - 7200, self.first.key)
        )
        self.store.db.commit()
        self.assertIsNone(
            self.store.find_video_material(UMO_A, self.first.bvid, 3600, resolved_alias=alias)
        )
        self.store.cache(
            self.first, Transcript("subtitle", "zh", [Segment(0, 30, "完整文字")]), "完整"
        )
        self.store.db.execute(
            "UPDATE jobs SET created_at=? WHERE id=?", (time.time() - 7200, job["id"])
        )
        self.store.db.commit()
        self.assertIsNone(
            self.store.find_video_material(UMO_A, self.first.bvid, 3600, resolved_alias=alias)
        )

    def test_legacy_jobs_get_video_key_once_and_explicit_insert_columns_remain_valid(self):
        legacy = self.root / "legacy"
        legacy.mkdir()
        database = sqlite3.connect(legacy / "reader.sqlite3")
        database.execute("""CREATE TABLE jobs (
            id TEXT PRIMARY KEY,url TEXT NOT NULL,umo TEXT NOT NULL,sender TEXT NOT NULL,
            question TEXT NOT NULL,status TEXT NOT NULL,stage TEXT NOT NULL,title TEXT NOT NULL,
            progress INTEGER NOT NULL,error TEXT NOT NULL,result TEXT NOT NULL,
            created_at REAL NOT NULL,updated_at REAL NOT NULL)""")
        database.execute(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "old",
                self.first.bvid,
                UMO_A,
                "111",
                "",
                "completed",
                "完成",
                "旧视频",
                100,
                "",
                "旧结果",
                time.time(),
                time.time(),
            ),
        )
        database.commit()
        database.close()
        for _ in range(2):
            migrated = Store(legacy)
            try:
                self.assertEqual(migrated.job("old")["video_key"], "")
                columns = [row[1] for row in migrated.db.execute("PRAGMA table_info(jobs)")]
                self.assertEqual(columns.count("video_key"), 1)
                job = migrated.create_job(self.first.bvid, UMO_A, publish_result=True)
                self.assertTrue(job["publish_result"])
                self.assertEqual(job["video_key"], "")
            finally:
                migrated.close()


if __name__ == "__main__":
    unittest.main()
