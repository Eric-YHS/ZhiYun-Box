"""Local memory remains searchable with ordinary Chinese questions."""
import tempfile
import unittest

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.memory import MemoryAdapter


class MemoryQuery(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.ctx = fresh_ctx(directory.name)
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)
        self.memory = MemoryAdapter(self.ctx)
        self.memory.record("数字智慧工厂有望提升生产效率", kind="fact", watch_id=self.watch.watch_id,
                           business_version=self.watch.version)

    def test_chinese_question_matches_terms_without_exact_sentence(self):
        hits = self.memory.search("生产效率有没有提升", watch_id=self.watch.watch_id)
        self.assertEqual(len(hits), 1)
        self.assertIn("生产效率", hits[0]["text"])

    def test_short_chinese_keyword_remains_supported(self):
        self.assertEqual(len(self.memory.search("工厂", watch_id=self.watch.watch_id)), 1)

    def test_latin_search_is_case_insensitive(self):
        self.memory.record("Revenue evidence retained", kind="fact", watch_id=self.watch.watch_id,
                           business_version=self.watch.version)
        hits = self.memory.search("revenue", watch_id=self.watch.watch_id)
        self.assertEqual(len(hits), 1)

    def test_generic_question_does_not_match_only_the_common_word_company(self):
        self.memory.record("公司项目关注记录", kind="fact", watch_id=self.watch.watch_id,
                           business_version=self.watch.version)
        self.assertFalse(self.memory.search("为什么关注这家公司", watch_id=self.watch.watch_id))

    def test_unrelated_question_does_not_match(self):
        self.assertFalse(self.memory.search("资金回款速度如何", watch_id=self.watch.watch_id))


if __name__ == "__main__":
    unittest.main()
