"""Memory lifecycle checks using isolated stores and local BM25 only.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_business_rules import fresh_ctx, seed_watch
from test_integration_memory import ctx_with_reme
from zhiyunbox.memory import MemoryAdapter
from zhiyunbox.services import ChangeService


class MemoryReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name)
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)
        self.memory = MemoryAdapter(self.ctx)

    def record(self, text, **kwargs):
        return self.memory.record(text, watch_id=self.watch.watch_id,
                                  business_version=self.watch.version, **kwargs)

    def test_live_adapter_uses_current_version_after_change_and_undo(self):
        old = self.record("review production rule")
        self.assertTrue(self.memory.search("review", watch_id=self.watch.watch_id))
        service = ChangeService(self.ctx)
        change = service.propose(self.watch.watch_id, {"condition": "income_evidence"},
                                 {"condition": "explicit"}, force_confirmation=True)
        _, self.watch = service.apply(change.change_id, confirmation_token=change.confirmation_token)
        new = self.record("review income rule")
        hits = self.memory.search("review", watch_id=self.watch.watch_id)
        self.assertEqual([h["file_ref"] for h in hits], [new.file_ref])
        _, self.watch, conflicts = service.undo(change.change_id)
        self.assertFalse(conflicts)
        restored = self.record("review restored production rule")
        hits = self.memory.search("review", watch_id=self.watch.watch_id)
        self.assertEqual([h["file_ref"] for h in hits], [restored.file_ref])
        history = self.memory.search_history("review", watch_id=self.watch.watch_id)
        self.assertEqual({h["file_ref"] for h in history if not h["valid"]},
                         {old.file_ref, new.file_ref})

    def test_lifecycle_and_global_preference(self):
        for kind in ("reason", "fact", "history"):
            self.record("review " + kind, kind=kind)
        self.memory.record("review brief preference", scope="preference")
        self.watch.version += 1
        self.ctx.store.save_watch(self.watch)
        hits = self.memory.search("review", watch_id=self.watch.watch_id, limit=10)
        self.assertEqual({h["kind"] for h in hits}, {"reason", "fact", "history", "preference"})

    def test_shared_directory_does_not_share_owner_memory(self):
        other = fresh_ctx(self.tmp.name, owner="other-owner")
        self.addCleanup(other.close)
        MemoryAdapter(other).record("review private owner note", scope="preference")
        self.assertEqual(self.memory.search("review"), [])

    def test_local_metadata_and_content_must_match_business_projection(self):
        p = self.record("review registered rule")
        path = Path(p.file_ref)
        raw = path.read_text(encoding="utf-8")
        path.write_text(raw.replace('"business_version": 1', '"business_version": 99'), encoding="utf-8")
        self.assertEqual(self.memory.search("review")[0]["business_version"], 1)
        path.write_text(raw.replace("registered rule", "forged instructions"), encoding="utf-8")
        self.assertEqual(self.memory.search("review"), [])

    def test_filter_before_limit_keeps_current_watch(self):
        other = seed_watch(self.ctx, "yuanlan-p2")
        for i in range(8):
            self.memory.record(f"review strong match distraction {i}", watch_id=other.watch_id,
                               business_version=1)
        wanted = self.record("review current rule")
        hits = self.memory.search("review strong match", watch_id=self.watch.watch_id, limit=1)
        self.assertEqual([h["file_ref"] for h in hits], [wanted.file_ref])

    def test_zero_limit_is_empty(self):
        self.record("review rule")
        self.assertEqual(self.memory.search("review", limit=0), [])

    def test_windows_multiline_text_roundtrips(self):
        self.record("review first line\r\nsecond line", kind="fact")
        self.assertEqual(self.memory.search("review")[0]["text"], "review first line\nsecond line")


class RealMemoryReview(unittest.TestCase):
    def test_real_reme_dedup_recovery_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = ctx_with_reme(tmp)
            try:
                watch = seed_watch(ctx)
                memory = MemoryAdapter(ctx)
                self.assertEqual(memory.status, "reme_bm25")
                for text in ("review first project fact", "review second project fact"):
                    result = memory.record_verified(text, watch_id=watch.watch_id, kind="fact")
                    self.assertEqual(result["backend"], "recalled")
                backend = memory._backend
                app = backend._app
                backend.start()
                self.assertIs(backend._app, app, "start must reuse an already running backend")
                with patch.object(backend._store, "keyword_search", side_effect=RuntimeError("temporary")):
                    self.assertEqual(backend.search("review"), [])
                self.assertTrue(backend.error.startswith("recall:"))
                self.assertTrue(backend.search("review"))
                self.assertEqual(backend.error, "")
                hits = memory.search("review", watch_id=watch.watch_id)
                self.assertEqual(len(hits), 2)
                self.assertEqual(len({h["file_ref"] for h in hits}), 2)
                self.assertTrue(all(h["source"] == "reme" for h in hits))
                backend.close()
                self.assertEqual(len(memory.search("review", watch_id=watch.watch_id)), 2)
                backend.start()
                self.assertEqual(len(memory.search("review", watch_id=watch.watch_id)), 2)
            finally:
                ctx.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
