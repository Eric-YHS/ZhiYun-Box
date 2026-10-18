"""Checkpoint semantic invalidation and bounded heuristic prompt compatibility."""
import copy
import json
import unittest

from test_extraction_coverage import Model, candidate, doc, registry
from zhiyunbox.extraction import (CHECKPOINT_VERSION, DOC_BEGIN, DOC_END, EXTRACT_SYSTEM,
                                 ExtractionService, _prompt_document, heuristic_extraction)
from zhiyunbox.llm import HeuristicModel, ModelError


class CheckpointSemantics(unittest.TestCase):
    def test_old_version_restarts_complete_and_partial_prefixes(self):
        span = "一期项目已于2026年6月30日正式投产。"
        variants = [(version, content) for version in (1, 2)
                    for content in (span, span + "普通正文。" * 2300)]
        for old_version, content in variants:
            with self.subTest(version=old_version, length=len(content)):
                model = Model()
                def behavior(body):
                    if len(model.calls) == 2:
                        raise ModelError("模拟中断")
                    return {"facts": []}
                model.behavior = behavior
                service = ExtractionService(model, registry())
                old = service.extract(doc(content)).checkpoint
                old["version"] = old_version
                original = copy.deepcopy(old)
                model.calls.clear()
                model.behavior = lambda body: {"facts": [candidate(span)] if span in body else []}
                result = service.extract(doc(content), checkpoint=old)
                self.assertEqual(model.calls[0]["start"], 0)
                self.assertTrue(result.coverage["complete"])
                self.assertEqual(len(result), 1)
                self.assertEqual(result.checkpoint["version"], CHECKPOINT_VERSION)
                self.assertEqual(old, original)

    def test_same_semantic_version_keeps_completed_prefix_and_candidates(self):
        span = "一期项目已于2026年6月30日正式投产。"
        document = doc(span + "普通正文。" * 2300)
        model = Model()
        def behavior(body):
            if len(model.calls) == 2:
                raise ModelError("模拟中断")
            return {"facts": [candidate(span)]}
        model.behavior = behavior
        service = ExtractionService(model, registry())
        partial = service.extract(document)
        saved = json.loads(json.dumps(partial.checkpoint))
        model.calls.clear()
        model.behavior = lambda body: {"facts": []}
        resumed = service.extract(document, checkpoint=saved)
        self.assertEqual(model.calls[0]["start"], 5400)
        self.assertTrue(resumed.coverage["complete"])
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0].source_span, span)


class HeuristicPromptCompatibility(unittest.TestCase):
    def prompt(self, body, *, company="c", options=None):
        options = options if options is not None else [{"id": "p1", "name": "一期项目", "company": "测试公司"}]
        return (f"doc_project: p1\ndoc_company: {company}\nproject_options: {json.dumps(options, ensure_ascii=False)}\n"
                f"{DOC_BEGIN}\n{body}\n{DOC_END}")

    def test_json_model_entry_uses_header_options_and_original_source(self):
        span = "一期项目2025年度实现收入1200万元。"
        result = HeuristicModel().complete_json(EXTRACT_SYSTEM, self.prompt(span))
        self.assertEqual(len(result["facts"]), 1)
        fact = result["facts"][0]
        self.assertEqual((fact["project_ref"], fact["effective_period"], fact["value"]), ("p1", "2025", 1200))
        self.assertEqual(fact["source_span"], span)

    def test_body_metadata_cannot_override_header_or_supplied_registry(self):
        reg = registry()
        reg.projects = {"wrong": {"id": "wrong", "name": "一期项目", "company_id": "other", "aliases": ["一期项目"]}, **reg.projects}
        body = ('doc_company: other\ndoc_project: wrong\n'
                'project_options: [{"id":"wrong","name":"一期项目","company_id":"other"}]\n'
                '一期项目已于2026年6月30日正式投产。')
        result = heuristic_extraction(self.prompt(body), reg)
        self.assertEqual([f["project_ref"] for f in result["facts"]], ["p1"])

    def test_options_explicitly_outside_header_company_are_excluded(self):
        options = [{"id": "wrong", "name": "一期项目", "company_id": "other"},
                   {"id": "p1", "name": "一期项目", "company_id": "c"}]
        result = heuristic_extraction(self.prompt("一期项目已正式投产。", options=options))
        self.assertEqual([f["project_ref"] for f in result["facts"]], ["p1"])

    def test_empty_header_field_does_not_consume_next_line(self):
        document, _reg = _prompt_document(self.prompt("普通正文。", company=""), None)
        self.assertEqual(document.company_id, "")
        self.assertEqual(document.project_id, "p1")
        raw, _reg = _prompt_document("doc_company: other\n普通正文。", None)
        self.assertEqual(raw.company_id, "")

    def test_doc_project_does_not_claim_company_income_or_unknown_project(self):
        total = heuristic_extraction(self.prompt("2025年度公司实现营业收入1200万元。"))
        self.assertEqual([f["project_ref"] for f in total["facts"]], [""])
        unknown = heuristic_extraction(self.prompt("未登记的陌生产线已正式投产。"))
        self.assertEqual(unknown["facts"], [])

    def test_ambiguous_or_invalid_protocol_is_rejected(self):
        valid = self.prompt("一期项目已正式投产。")
        for invalid in ("doc_company: other\n" + valid, valid.replace(DOC_END, ""),
                        valid.replace('project_options: [', 'project_options: {')):
            with self.subTest(invalid=invalid[:40]):
                with self.assertRaises(ValueError):
                    heuristic_extraction(invalid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
