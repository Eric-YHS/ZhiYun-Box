"""Repeated tool reads remain useful to the model and do not inflate run references."""
import tempfile
import unittest

from test_business_rules import fresh_ctx, seed_watch
from test_coverage_and_authorization import LocalSource
from test_source_revision import RevisionExtractor
from zhiyunbox.checks import Budget
from zhiyunbox.models import Document
from zhiyunbox.react import CheckToolkit
from zhiyunbox.tools import ReadProjectEvidenceInput


class ReadObservation(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.ctx = fresh_ctx(directory.name)
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)
        self.doc = Document(doc_id="read-observation", company_id="huaxi", project_id="huaxi-p1",
                            content="一期项目已于2026年6月30日正式投产。", published_at="2026-07-01")
        self.ctx.source = LocalSource([self.doc])
        self.calls = []
        self.ctx.extractor = RevisionExtractor()
        original = self.ctx.extractor.extract

        def extract(doc, project=""):
            self.calls.append(doc.doc_id)
            return original(doc, project)

        self.ctx.extractor.extract = extract
        self.kit = CheckToolkit(self.ctx, self.watch, budget=Budget(8, 12, 10, 5, 3))
        self.state = {"pending_documents": [self.doc]}

    def read(self, ids=None):
        return self.kit.read_project_evidence(ReadProjectEvidenceInput(
            document_ids=ids or [self.doc.doc_id], project_id=self.watch.project_id), self.state)

    def test_cached_read_returns_same_facts_without_reextracting_or_duplicate_references(self):
        first = self.read()
        second = self.read()
        self.assertEqual(first, second)
        self.assertEqual(second["documents"], [self.doc.doc_id])
        self.assertEqual(second["facts"][0]["event_date"], "2026-06-30")
        self.assertEqual(second["facts"][0]["source_span"], self.doc.content)
        self.assertEqual(self.calls, [self.doc.doc_id])
        self.assertEqual(len(self.state["facts"]), 1)
        self.assertEqual(len(self.state["evidence_ids"]), 1)
        self.assertEqual(len(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=self.watch.watch_id)), 1)

    def test_duplicate_input_ids_only_extract_once(self):
        result = self.read([self.doc.doc_id, self.doc.doc_id])
        self.assertEqual(result["documents"], [self.doc.doc_id])
        self.assertEqual(len(result["facts"]), 1)
        self.assertEqual(self.calls, [self.doc.doc_id])
        self.assertEqual(len(self.ctx.store.list_evidence(self.ctx.owner_id, self.watch.watch_id)), 1)

    def test_material_with_no_target_fact_still_returns_a_read_document_on_repeat(self):
        self.doc.content = "本期项目开展设备维护。"
        first, second = self.read(), self.read()
        self.assertEqual(first, second)
        self.assertEqual(second["documents"], [self.doc.doc_id])
        self.assertEqual(second["facts"], [])
        self.assertEqual(self.calls, [self.doc.doc_id])
        self.assertEqual(self.state["facts"], [])


if __name__ == "__main__":
    unittest.main()
