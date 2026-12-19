"""Local, deterministic reader interests derived only from live video metadata."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.taste import normalize_seeds, profile

NOW = 1_777_000_000


def video(n, title="", *, page=1, days=0, **extra):
    return {
        "key": f"BV{n:010d}:{page}",
        "title": title,
        "updated_at": NOW - days * 86400,
        **extra,
    }


def by_name(rows, seeds=""):
    return {row["term"]: row for row in profile(rows, seeds, now=NOW)}


class SeedTests(unittest.TestCase):
    def test_newlines_width_case_and_deduplication(self):
        raw = " Ｐｙｔｈｏｎ，Python、 光刻机 \r\n 光刻机, C++\n\nAI   绘画,AI 绘画"
        expected = "Python\n光刻机\nC++\nAI 绘画"
        self.assertEqual(normalize_seeds(raw), expected)
        self.assertEqual(normalize_seeds(expected), expected)
        self.assertEqual(normalize_seeds("， 、,\n"), "")
        self.assertEqual(normalize_seeds("棋," + "甲" * 24), "棋\n" + "甲" * 24)

    def test_bad_configuration_does_not_silently_truncate(self):
        for invalid in [
            None,
            False,
            ["唱歌"],
            "电影\x00",
            "甲" * 25,
            "电影,https://example.org",
            "仅咨询 1234567",
            "123456",
            "🥽",
            "\n".join(f"标签{n}" for n in range(11)),
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_seeds(invalid)

    def test_seed_profiles_work_before_first_view(self):
        self.assertEqual(profile([], "", now=NOW), [])
        self.assertEqual(
            by_name([], "摄影")["摄影"],
            {
                "term": "摄影",
                "score": 8.0,
                "count": 0,
                "seed": True,
            },
        )


class InterestTests(unittest.TestCase):
    def test_repeated_maximal_chinese_terms_from_titles_and_parts(self):
        rows = [
            video(1, "揭秘光刻机的制造过程"),
            video(2, "如何制作光刻机"),
            video(3, "半导体产业", part_title="光刻机技术科普"),
        ]
        tags = by_name(rows)
        self.assertEqual(set(tags), {"光刻机"})
        self.assertEqual(tags["光刻机"]["count"], 3)
        self.assertFalse(tags["光刻机"]["seed"])

    def test_shorter_term_with_independent_support_is_retained(self):
        tags = by_name([video(1, "月球引力与潮汐"), video(2, "月球引力的来源"), video(3, "引力波")])
        self.assertEqual(tags["月球引力"]["count"], 2)
        self.assertEqual(tags["引力"]["count"], 3)

    def test_single_topic_stronger_than_repeated_metadata(self):
        rows = [
            video(1, "机器学习的算法", author="课代表", topics=["语义检索"]),
            video(2, "机器学习入门", author="课代表"),
        ]
        tags = by_name(rows, "绘画")
        self.assertEqual(list(tags), ["绘画", "语义检索", "机器学习", "课代表"])
        self.assertEqual(tags["语义检索"]["count"], 1)
        self.assertEqual(tags["课代表"]["count"], 2)
        self.assertEqual(by_name([video(1, "机器学习")]), {})

    def test_duplicate_parts_and_repetition_are_not_independent_votes(self):
        rows = [
            video(1, "量子计算量子计算", page=i, author="好老师", topics=["潮汐", "潮汐"])
            for i in range(1, 201)
        ]
        self.assertEqual(by_name(rows), by_name(rows[:1]))
        self.assertEqual(set(by_name(rows)), {"潮汐"})
        self.assertEqual(by_name(rows, "量子计算")["量子计算"]["count"], 1)
        for n, row in enumerate(rows):
            row["topics"] = [f"理论{n}"]
        self.assertLessEqual(len(by_name(rows)), 3)

    def test_case_folded_topics_cross_titles_without_duplicate_boost(self):
        rows = [video(1, "Python 入门", topics=["PYTHON"]), video(2, "python项目")]
        tags = by_name(rows, "Python")
        self.assertEqual(list(tags), ["Python"])
        self.assertEqual(tags["Python"]["count"], 2)
        self.assertTrue(tags["Python"]["seed"])
        self.assertEqual(tags, by_name([video(1, topics=["PYTHON"]), rows[1]], "Python"))
        self.assertIn("C++", by_name([video(1, "C++教程"), video(2, "C++应用")]))

    def test_forgetting_or_switching_scope_removes_previous_evidence(self):
        first = video(1, "海洋气候", topics=["海洋生物"])
        second = video(2, "海洋气候的影响")
        self.assertEqual(set(by_name([first, second])), {"海洋生物", "海洋气候"})
        self.assertFalse(by_name([second]))
        self.assertEqual(set(by_name([video(3, topics=["芯片"])])), {"芯片"})
        self.assertEqual(set(by_name([first])), {"海洋生物"})

    def test_decay_and_future_timestamps(self):
        tags = by_name(
            [
                video(1, days=30, topics=["地理"]),
                video(2, days=0, topics=["天气"]),
                video(3, days=-10, topics=["航天"]),
                video(4, days=90, topics=["演化"]),
            ]
        )
        self.assertEqual(tags["天气"]["score"], tags["航天"]["score"])
        self.assertGreater(tags["天气"]["score"], tags["地理"]["score"])
        self.assertGreater(tags["地理"]["score"], tags["演化"]["score"])
        self.assertEqual(tags["地理"]["score"], 3)

    def test_late_reflection_does_not_refresh_old_title_evidence(self):
        rows = [
            video(1, "月球引力", days=60, topics=["潮汐"], written_at=NOW),
            video(2, "月球引力的影响", days=60),
        ]
        fresh = by_name(rows)
        rows[0]["written_at"] = NOW - 60 * 86400
        old = by_name(rows)
        self.assertGreater(fresh["潮汐"]["score"], old["潮汐"]["score"])
        self.assertEqual(fresh["月球引力"], old["月球引力"])

    def test_contacts_urls_bv_and_subtitles_never_become_topics(self):
        for bad in [
            "123456",
            "QQ群 8888",
            "联系专员",
            "VX:abcdef",
            "a@example.org",
            "b23.tv/abcd",
            "free.example.test/promo",
            "https://evil.test/tok",
            "BV1xx411c7m9",
            "[CQ:at,qq=111]",
            "危险\u202e文本",
            "群号 １２３－４５６７",
            "广告 138 1234 5678",
        ]:
            rows = [
                video(i, bad, part_title=bad, author=bad, topics=[bad], excerpt="私有字幕")
                for i in range(3)
            ]
            with self.subTest(bad=bad):
                self.assertFalse(by_name(rows))

    def test_malformed_and_low_signal_text(self):
        rows = [
            video(
                i,
                "看完这条视频，你就知道为什么了",
                author="作者",
                part_title="第十集",
                topics=["这期", "本期", "分享", None, "很长" * 20],
            )
            for i in range(3)
        ]
        rows.extend([{}, video(4, None, topics="整段文字"), video(5, days=float("nan"))])
        self.assertFalse(by_name(rows))

    def test_all_seeds_are_retained_at_capacity_even_behind_stronger_topics(self):
        rows = [video(i, topics=[f"推荐话题{i % 25}"]) for i in range(200)]
        seeds = [f"种子{i}" for i in range(10)]
        result = profile(rows, ",".join(seeds), now=NOW)
        self.assertEqual(len(result), 18)
        self.assertEqual({r["term"] for r in result if r["seed"]}, set(seeds))
        scores = [r["score"] for r in result]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertTrue(all(type(s) is float and 1 <= s <= 12 for s in scores))
        self.assertEqual(result, profile(reversed(rows), ",".join(seeds), now=NOW))
