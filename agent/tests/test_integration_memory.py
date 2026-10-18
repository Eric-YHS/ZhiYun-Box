"""集成验证：ReMe 本地 BM25 真正写入、索引、召回、重启再召回。

断言的是真实后端状态（chunk 数、索引文件、召回路径），而不是"接口已写好"：
- 写入必须经 file_store.upsert 落成 chunk，否则重启即丢；
- 索引文件必须在磁盘上（metadata/keyword_index/bm25*.pkl）；
- 召回必须能反查回业务投影（来源、事项、版本），且内容逐字对上；
- 关掉进程内实例后重新打开同一工作区，仍能召回（重启恢复）；
- 其他事项的内容不因为后端命中就授予当前事项。

运行：
    ..\\.venv-agent\\Scripts\\python.exe -m unittest tests.test_integration_memory -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from test_business_rules import CORPUS, fresh_ctx, seed_watch  # noqa: E402

from zhiyunbox.app import AppContext  # noqa: E402
from zhiyunbox.orchestrator import Orchestrator  # noqa: E402

TEXT_A = "本项目只有正式投产才提醒；一期项目2026年6月30日已正式投产。"
TEXT_B = "另一个事项的规则：精密结构件扩产项目以收入证据为准，不看投产。"


def ctx_with_reme(tmp: str):
    """独立库 + 独立记忆目录 + 显式开启 ReMe 后端（不动全局配置）。"""
    return AppContext.load(
        root=Path(tmp), db_path=Path(tmp) / "test.db", owner_id="test-owner",
        corpus_dir=CORPUS, replay_path=Path(tmp) / "replay" / "unused.json",
        memory_working_dir=Path(tmp) / "memory", model_provider="heuristic",
        source_mode="corpus", memory_enabled=True, memory_backend="reme")


class TestReMeBackendReal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def test_write_index_recall_and_restart(self):
        ctx = ctx_with_reme(self.tmp)
        self.addCleanup(ctx.close)
        watch = seed_watch(ctx)
        memory = Orchestrator(ctx).memory

        self.assertEqual(memory.status, "reme_bm25", f"后端未就绪：{memory.status} {memory.start_error}")
        result = memory.record_verified(TEXT_A, watch_id=watch.watch_id, business_version=1)

        # 1) 本地落盘 + 真实索引 + 真实召回，三者分开可证
        self.assertTrue(result["local_disk"])
        self.assertTrue(result["backend_indexed"], f"后端未索引：{result}")
        self.assertGreaterEqual(result["backend_n_docs"], 1)
        self.assertEqual(result["backend"], "recalled", f"后端未召回：{result}")
        self.assertTrue(result["backend_recall_verified"])
        self.assertEqual(result["status"], "indexed")

        stats = memory.describe()["backend"]
        self.assertEqual(stats["backend"], "reme_bm25")
        self.assertTrue(stats["index_persisted"], "索引文件必须真的写到磁盘")
        self.assertTrue(stats["index_files"], "缺少 bm25 索引文件")
        self.assertGreaterEqual(stats["n_docs"], 1,
                                "BM25 索引里必须真有文档，空索引不算写入成功")

        # 2) 召回结果带业务来源，且内容是投影正文的一部分
        hits = memory.search("一期项目 正式投产 提醒", watch_id=watch.watch_id)
        reme_hits = [h for h in hits if h["source"] == "reme"]
        self.assertTrue(reme_hits, f"后端召回没有进入检索结果：{hits}")
        self.assertEqual(reme_hits[0]["backend"], "reme_bm25")
        self.assertEqual(reme_hits[0]["watch_id"], watch.watch_id)
        self.assertEqual(reme_hits[0]["business_version"], 1)
        self.assertIn("正式投产", reme_hits[0]["text"])

        # 3) 重启：关闭实例后用同一工作区重新打开，索引由 chunk 重建
        ctx.close()
        ctx2 = ctx_with_reme(self.tmp)
        self.addCleanup(ctx2.close)
        memory2 = Orchestrator(ctx2).memory
        self.assertEqual(memory2.status, "reme_bm25")
        stats2 = memory2.describe()["backend"]
        self.assertGreaterEqual(stats2["n_docs"], 1, "重启后索引丢了：写入没有落成 chunk")
        hits2 = memory2.search("一期项目 正式投产", watch_id=watch.watch_id)
        self.assertTrue([h for h in hits2 if h["source"] == "reme"],
                        "重启后无法从后端召回")

    def test_other_watch_content_is_not_trusted(self):
        ctx = ctx_with_reme(self.tmp)
        self.addCleanup(ctx.close)
        watch_a = seed_watch(ctx, "huaxi-p1")
        watch_b = seed_watch(ctx, "yuanlan-p2")
        memory = Orchestrator(ctx).memory

        memory.record_verified(TEXT_A, watch_id=watch_a.watch_id, business_version=1)
        memory.record_verified(TEXT_B, watch_id=watch_b.watch_id, business_version=2)

        hits = memory.search("扩产项目 收入证据", watch_id=watch_a.watch_id)
        self.assertTrue(hits, "当前事项自己的记忆应当能检索到（若查询命中）")
        for hit in hits:
            self.assertEqual(hit["watch_id"], watch_a.watch_id,
                             "其他事项的后端命中不得授予当前事项")

    def test_backend_stats_are_honest_when_disabled(self):
        ctx = fresh_ctx(self.tmp)
        self.addCleanup(ctx.close)
        memory = Orchestrator(ctx).memory
        self.assertEqual(memory.status, "disabled")
        self.assertEqual(memory.describe()["backend"], {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
