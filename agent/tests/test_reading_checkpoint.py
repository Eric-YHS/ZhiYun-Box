"""Incomplete reading is resumable progress, never a successful evidence revision."""
import tempfile
import unittest
from types import SimpleNamespace

from test_business_rules import fresh_ctx, seed_watch
from test_coverage_and_authorization import LocalSource
from test_source_revision import RevisionExtractor
from zhiyunbox.checks import Budget, CheckService
from zhiyunbox.models import Document, Evidence
from zhiyunbox.react import CheckToolkit


class ReadingResult(list):
    def __init__(self, facts, doc, project, complete):
        super().__init__(facts)
        self.coverage = {"complete": complete, "doc_hash": doc.document_hash,
                         "project_id": project, "model": "checkpoint-fixture",
                         "spans": [[0, len(doc.content) if complete else 8]],
                         "next_offset": len(doc.content) if complete else 8,
                         "error": "" if complete else "本轮只读完第一块"}
        self.checkpoint = {**self.coverage, "facts": [f.model_dump(mode="json") for f in facts]}


class ResumableExtractor(RevisionExtractor):
    def __init__(self):
        self.seen = []

    def extract(self, doc, project="", *, timeout=None, checkpoint=None):
        self.seen.append((timeout, checkpoint))
        return ReadingResult(super().extract(doc, project), doc, project, bool(checkpoint))


class ReplaySource(LocalSource):
    def search(self, *args, **kwargs):
        return list(self.docs.values())


class ReadingCheckpoint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name)
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)
        self.doc = Document(doc_id="long-document", company_id="huaxi", project_id="huaxi-p1",
                            content="一期项目已于2026年6月30日正式投产。", published_at="2026-07-01")
        self.ctx.source = ReplaySource([self.doc])
        self.ctx.extractor = ResumableExtractor()

    def retrieval(self):
        return next(t for t in self.ctx.store.list_tasks(self.watch.watch_id)
                    if t.kind.value == "retrieval")

    def test_partial_has_no_authoritative_side_effects_and_next_round_resumes(self):
        first = CheckService(self.ctx).run(self.watch.watch_id, "initial")
        self.assertEqual((first.status, first.source_status), ("failed", "incomplete"))
        self.assertFalse(self.ctx.store.list_evidence(self.ctx.owner_id, self.watch.watch_id))
        self.assertFalse(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=self.watch.watch_id))
        self.assertFalse(self.ctx.store.list_notifications(self.ctx.owner_id))
        task = self.retrieval()
        self.assertFalse(task.last_success_at)
        saved = task.coverage["document_states"][self.doc.doc_id]
        self.assertEqual(saved["status"], "extract_partial")
        self.assertEqual(saved["checkpoint"]["next_offset"], 8)
        second = CheckService(self.ctx).run(self.watch.watch_id, "scheduled_review")
        self.assertEqual((second.status, second.decision.value), ("committed", "matched"))
        self.assertEqual(self.ctx.extractor.seen[-1][1]["next_offset"], 8)
        evidence = self.ctx.store.list_current_evidence(self.ctx.owner_id, self.watch.watch_id)
        self.assertTrue(evidence[0].read_coverage["complete"])
        self.assertEqual(evidence[0].read_coverage["next_offset"], len(self.doc.content))

    def test_new_context_reads_checkpoint_from_database(self):
        CheckService(self.ctx).run(self.watch.watch_id, "initial")
        self.ctx.close()
        restarted = fresh_ctx(self.tmp.name)
        self.addCleanup(restarted.close)
        restarted.source = ReplaySource([self.doc])
        restarted.extractor = ResumableExtractor()
        second = CheckService(restarted).run(self.watch.watch_id, "scheduled_review")
        self.assertEqual(second.decision.value, "matched")
        self.assertEqual(restarted.extractor.seen[0][1]["next_offset"], 8)

    def test_missing_pdf_pages_do_not_replace_prior_successful_evidence(self):
        self.ctx.extractor = RevisionExtractor()
        first = CheckService(self.ctx).run(self.watch.watch_id, "initial")
        old = self.ctx.store.list_current_evidence(self.ctx.owner_id, self.watch.watch_id)[0]
        partial = self.doc.model_copy(update={"content": "一期项目已于2026年7月2日进入试生产。",
                                              "coverage_complete": False, "coverage_note": "第2页无法读取"})
        self.ctx.source.docs[self.doc.doc_id] = partial
        second = CheckService(self.ctx).run(self.watch.watch_id, "source_update")
        self.assertEqual((second.status, second.source_status), ("failed", "incomplete"))
        current = self.ctx.store.list_current_evidence(self.ctx.owner_id, self.watch.watch_id)
        self.assertEqual([e.evidence_id for e in current], [old.evidence_id])
        self.assertEqual(self.ctx.store.get_notification(first.notification_id).attention_state, "unread")

    def test_known_hashes_survive_pruned_document_states_and_use_project_scope(self):
        observed = {}

        class Source:
            source_id = "known-hash-fixture"

            def search(_, company_id="", project_id="", since="", limit=20,
                       timeout=None, known_hashes=None):
                observed.update(project_id=project_id, known_hashes=known_hashes)
                return []

        self.ctx.source = Source()
        for ident, digest in (("old", "hash-old"), ("new", "hash-new")):
            self.ctx.store.save_evidence(Evidence(evidence_id=ident, owner_id=self.ctx.owner_id,
                watch_id=self.watch.watch_id, doc_id="same-id", document_hash=digest,
                supersedes_evidence_id="old" if ident == "new" else ""))
        kit = CheckToolkit(self.ctx, self.watch, budget=Budget(4, 12, 10, 5, 3))
        kit.fetch_disclosures(SimpleNamespace(company_id=self.watch.company_id, since_cursor=None),
                              {"document_states": {}})
        self.assertEqual(observed["known_hashes"], {"same-id": "hash-new"})
        self.assertEqual(observed["project_id"], self.watch.project_id)

    def test_batch_never_raises_small_or_zero_tool_budget_to_a_floor(self):
        kit = CheckToolkit(self.ctx, self.watch, budget=Budget(4, 12, 10, 5, 3))
        for seconds in (0, 0.001, 0.03):
            self.ctx.settings.max_tool_seconds = seconds
            self.assertEqual(kit._batch_timeout(), seconds)
        for seconds in (-1, float("inf"), float("nan")):
            self.ctx.settings.max_tool_seconds = seconds
            self.assertEqual(kit._batch_timeout(), 0)


if __name__ == "__main__":
    unittest.main()
