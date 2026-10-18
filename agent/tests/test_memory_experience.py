"""Readable, query-centered evidence excerpts; local and real ReMe BM25 only."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from test_business_rules import CORPUS, fresh_ctx, seed_watch
from zhiyunbox.app import AppContext
from zhiyunbox.memory import MemoryAdapter


class MemoryExperience(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="memory-experience-")
        self.addCleanup(temporary.cleanup)
        self.ctx = fresh_ctx(temporary.name, model_profile="")
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)
        self.memory = MemoryAdapter(self.ctx)

    def record(self, text, kind="fact", version=1):
        return self.memory.record(text, watch_id=self.watch.watch_id, kind=kind, business_version=version)

    def test_late_query_match_is_visible_with_original_body_offsets(self):
        body = "项目背景说明。" * 100 + "\n应收账款回款速度下降，需要继续核对现金流。"
        projection = self.record(body)
        hit = self.memory.search("回款速度", watch_id=self.watch.watch_id, limit=1)[0]
        self.assertIn("回款速度下降", hit["text"])
        self.assertIn("需要继续核对现金流。", hit["text"])
        self.assertIn("回款速度", hit["matched_terms"])
        self.assertLessEqual(len(hit["text"]), 400)
        self.assertEqual(body[hit["excerpt_start"]:hit["excerpt_end"]], hit["text"])
        self.assertTrue(hit["excerpt_truncated"])
        self.assertEqual(hit["file_ref"], projection.file_ref)
        self.assertEqual((hit["kind"], hit["business_version"], hit["watch_id"]),
                         ("fact", 1, self.watch.watch_id))

    def test_ordinary_chinese_question_is_not_ranked_by_generic_company_prefix(self):
        wanted = self.record("应收账款回款速度下降，需要继续核对现金流。")
        for i in range(8):
            self.record(f"我关注这家公司治理情况，第{i}条背景。")
        for query in ("我关注这家公司，回款能否改善", "关注 公司 回款"):
            with self.subTest(query=query):
                hits = self.memory.search(query, watch_id=self.watch.watch_id, limit=1)
                self.assertEqual(hits[0]["projection_id"], wanted.projection_id)
                self.assertIn("回款", hits[0]["matched_terms"])

    def test_casefold_length_changes_do_not_shift_original_excerpt(self):
        body = "ß" * 700 + "\nRevenue evidence is retained for this project."
        self.record(body)
        hit = self.memory.search("REVENUE", watch_id=self.watch.watch_id)[0]
        self.assertIn("Revenue evidence", hit["text"])
        self.assertIn("revenue", hit["matched_terms"])
        self.assertEqual(body[hit["excerpt_start"]:hit["excerpt_end"]], hit["text"])

    def test_high_matching_history_does_not_displace_current_rule(self):
        old = self.record("回款速度与库存周转需要一起关注。", kind="rule")
        self.watch.version = 2
        self.ctx.store.save_watch(self.watch)
        current = self.record("现行规则只关注回款。", kind="rule", version=2)
        hits = self.memory.search("回款速度 库存周转", watch_id=self.watch.watch_id, include_history=True)
        self.assertEqual(hits[0]["projection_id"], current.projection_id)
        self.assertTrue(hits[0]["valid"])
        previous = next(h for h in hits if h["projection_id"] == old.projection_id)
        self.assertFalse(previous["valid"])
        self.assertTrue(previous["historical"])
        self.assertIn("被当前", previous["superseded_reason"])

    def test_legacy_reason_is_projected_before_window_and_match_metadata(self):
        self.record("关注事项 问题=正式投产 理由=回归测试 原话=" + "背景说明。" * 100 + "正式投产时提醒我",
                    kind="reason")
        hit = self.memory.search("正式投产", watch_id=self.watch.watch_id)[0]
        self.assertEqual(hit["text"], "关注理由：回归测试")
        self.assertEqual(hit["matched_terms"], [])
        self.assertEqual(hit["excerpt_basis"], "reason_projection")
        self.assertIsNone(hit["excerpt_start"])
        self.assertIsNone(hit["excerpt_end"])

    def test_local_match_outside_recalled_chunk_keeps_honest_local_source(self):
        body = "这条登记背景不含目标业务词。\n" + "背景说明。" * 100 + "\n项目回款速度改善。"
        projection = self.record(body)
        self.memory._backend = SimpleNamespace(ready=True, search=lambda *args, **kwargs: [{
            "projection_id": projection.projection_id, "path": "notes/" + projection.projection_id + ".md",
            "text": "这条登记背景不含目标业务词。", "score": 100000}])
        hit = self.memory.search("回款速度", watch_id=self.watch.watch_id)[0]
        self.assertEqual(hit["source"], "local_projection")
        self.assertIn("回款速度改善", hit["text"])
        self.assertEqual(body[hit["excerpt_start"]:hit["excerpt_end"]], hit["text"])


class RealMemoryExperience(unittest.TestCase):
    def test_real_reme_excerpt_and_chinese_ranking_survive_restart(self):
        with tempfile.TemporaryDirectory(prefix="memory-experience-reme-") as directory:
            root = Path(directory)
            ctx = AppContext.load(root=root, db_path=root / "test.db", owner_id="memory-experience",
                corpus_dir=CORPUS, replay_path=root / "replay/unused.json",
                memory_working_dir=root / "memory", model_provider="heuristic", model_profile="",
                source_mode="corpus", memory_enabled=True, memory_backend="reme")
            try:
                watch = seed_watch(ctx)
                memory = MemoryAdapter(ctx)
                self.assertEqual(memory.status, "reme_bm25")
                body = "项目背景说明。" * 100 + "\n应收账款回款速度下降，需要继续核对现金流。"
                wanted = memory.record(body, watch_id=watch.watch_id, kind="fact", business_version=1)
                memory.record("我关注这家公司治理情况。", watch_id=watch.watch_id, kind="fact", business_version=1)
                for _ in range(2):
                    hit = memory.search("我关注这家公司，回款能否改善", watch_id=watch.watch_id, limit=1)[0]
                    self.assertEqual(hit["projection_id"], wanted.projection_id)
                    self.assertEqual(hit["source"], "reme")
                    self.assertIn("回款速度下降", hit["text"])
                    self.assertIn("回款", hit["matched_terms"])
                    self.assertEqual(body[hit["excerpt_start"]:hit["excerpt_end"]], hit["text"])
                    self.assertTrue(memory.describe()["backend"]["index_persisted"])
                    memory._backend.close()
                    memory._backend.start()
            finally:
                ctx.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
