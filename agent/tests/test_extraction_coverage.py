"""Whole-text coverage, resumable candidates, and original evidence boundaries."""
from __future__ import annotations

import copy
import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zhiyunbox.config import Settings
from zhiyunbox.extraction import DOC_BEGIN, DOC_END, ExtractionService
from zhiyunbox.llm import HeuristicModel, ModelError, OpenAICompatClient
from zhiyunbox.models import Document, Evidence, Watch, WatchCondition
from zhiyunbox.registry import SubjectRegistry
from zhiyunbox.rules import verify_candidate_fact


def registry():
    reg = SubjectRegistry()
    reg.companies = {"c": {"id": "c", "name": "测试公司", "aliases": ["测试公司"]}}
    reg.projects = {pid: {"id": pid, "company_id": "c", "name": name, "aliases": [name]}
                    for pid, name in (("p1", "一期项目"), ("p2", "二期项目"))}
    return reg


def doc(content):
    return Document(doc_id="coverage", company_id="c", project_id="p1", content=content,
                    published_at="2026-08-28")


def candidate(span, **overrides):
    return {"event_type": "formal_production", "statement_type": "actual",
            "source_span": span, "project_ref": "p1", "event_date": "2026-06-30", **overrides}


def verify(fact, document, project="p1"):
    watch = Watch(watch_id="w", owner_id="o", company_id="c", project_id=project,
                  project_name="一期项目" if project == "p1" else "二期项目",
                  condition=WatchCondition(mode="production"))
    return verify_candidate_fact(fact, Evidence(evidence_id="e", content=document.content,
                                published_at=document.published_at), watch)


class Model:
    name = "mock"
    model = "fixture-v1"

    def __init__(self, behavior=None):
        self.calls = []
        self.behavior = behavior or (lambda body: {"facts": []})

    def complete_json(self, system, user, *, max_tokens=1500, timeout=None):
        body = user.split(DOC_BEGIN + "\n", 1)[1].rsplit("\n" + DOC_END, 1)[0]
        start, end = map(int, re.search(r"document_range: \[(\d+), (\d+)\)", user).groups())
        self.calls.append({"body": body, "start": start, "end": end,
                           "timeout": timeout, "max_tokens": max_tokens})
        return self.behavior(body)


class CoverageAndResume(unittest.TestCase):
    def test_every_character_is_read_including_irrelevant_pages(self):
        document = doc("[[page 1]]\n普通经营页。" * 900 + "\n[[page 134]]\n尾页无项目。")
        model = Model()
        result = ExtractionService(model, registry()).extract(document)
        self.assertTrue(result.coverage["complete"])
        covered = bytearray(len(document.content))
        for call in model.calls:
            self.assertEqual(call["body"], document.content[call["start"]:call["end"]])
            self.assertLessEqual(len(call["body"]), 6000)
            covered[call["start"]:call["end"]] = b"1" * (call["end"] - call["start"])
        self.assertTrue(all(covered))
        self.assertEqual(result.coverage["next_offset"], len(document.content))
        self.assertEqual(result.coverage["semantic_completeness"], "not_guaranteed")

    def test_partial_candidates_resume_without_replaying_completed_prefix(self):
        span = "一期项目已于2026年6月30日正式投产。"
        document = doc(span + "普通正文。" * 2200)
        model = Model()
        def behavior(body):
            if len(model.calls) == 2:
                raise ModelError("请求超时")
            return {"facts": [candidate(span)] if span in body else []}
        model.behavior = behavior
        service = ExtractionService(model, registry())
        partial = service.extract(document, "p1")
        self.assertFalse(partial.coverage["complete"])
        self.assertEqual(partial.coverage["completed_chunks"], 1)
        self.assertEqual(len(partial), 1)
        saved = json.loads(json.dumps(partial.checkpoint, ensure_ascii=False))
        original = copy.deepcopy(saved)
        model.calls.clear()
        model.behavior = lambda body: {"facts": []}
        complete = service.extract(document, "p1", checkpoint=saved)
        self.assertTrue(complete.coverage["complete"])
        self.assertEqual(model.calls[0]["start"], 5400)
        self.assertEqual(saved, original)
        self.assertEqual(len(complete), 1)
        self.assertEqual(complete[0].verification_status.value, "candidate")

    def test_changed_identity_and_corrupt_prefix_restart_safely(self):
        document = doc("普通正文。" * 2200)
        model = Model()
        service = ExtractionService(model, registry())
        complete = service.extract(document, "p1")
        mutations = [lambda cp: cp.update(doc_hash="changed"),
                     lambda cp: cp.update(project_id="p2"),
                     lambda cp: cp.update(model="another-model"),
                     lambda cp: cp.update(next_offset=10),
                     lambda cp: cp.update(spans=[[0, 100], [200, 300]]),
                     lambda cp: cp.update(plan_spans=[[0, len(document.content)]])]
        for mutate in mutations:
            saved = copy.deepcopy(complete.checkpoint)
            mutate(saved)
            model.calls.clear()
            resumed = service.extract(document, "p1", checkpoint=saved)
            self.assertTrue(resumed.coverage["complete"])
            self.assertEqual(model.calls[0]["start"], 0)

    def test_complete_checkpoint_is_read_only_and_still_unverified(self):
        span = "一期项目已于2026年6月30日正式投产。"
        model = Model(lambda body: {"facts": [candidate(span)]})
        service = ExtractionService(model, registry())
        result = service.extract(doc(span))
        result.checkpoint["facts"][0].update(verification_status="accepted", owner_id="untrusted", evidence_id="untrusted")
        model.calls.clear()
        resumed = service.extract(doc(span), checkpoint=result.checkpoint)
        self.assertTrue(resumed.coverage["complete"])
        self.assertEqual(model.calls, [])
        self.assertEqual(resumed[0].verification_status.value, "candidate")
        self.assertEqual(resumed[0].owner_id, "")
        self.assertEqual(resumed[0].evidence_id, "")

    def test_truncated_chunk_is_split_and_all_ranges_eventually_complete(self):
        document = doc("无项目的普通正文。" * 1800)
        model = Model()
        def behavior(body):
            if len(body) > 2400:
                raise ModelError("输出截断", category="response_truncated")
            return {"facts": []}
        model.behavior = behavior
        result = ExtractionService(model, registry()).extract(document)
        self.assertTrue(result.coverage["complete"])
        self.assertTrue(any(call["end"] - call["start"] == 6000 for call in model.calls))
        self.assertTrue(all(end - start <= 2400 for start, end in result.coverage["spans"]))
        self.assertEqual(result.coverage["spans"][-1][1], len(document.content))
        self.assertEqual(result.coverage["completed_chunks"], result.coverage["total_chunks"])

    def test_adapted_prefix_survives_checkpoint_round_trip(self):
        document = doc("普通正文。" * 2200)
        model = Model()
        successes = []
        def behavior(body):
            if len(body) > 2400:
                raise ModelError("截断", category="response_truncated")
            if successes:
                raise ModelError("网络失败")
            successes.append(True)
            return {"facts": []}
        model.behavior = behavior
        service = ExtractionService(model, registry())
        partial = service.extract(document)
        self.assertEqual(partial.coverage["spans"], [[0, 1500]])
        saved = json.loads(json.dumps(partial.checkpoint))
        model.behavior = lambda body: {"facts": []}
        model.calls.clear()
        complete = service.extract(document, checkpoint=saved)
        self.assertTrue(complete.coverage["complete"])
        self.assertEqual(model.calls[0]["start"], 900)
        self.assertEqual(complete.coverage["spans"][0], [0, 1500])

    def test_persistent_truncation_stops_at_minimum_without_fake_success(self):
        model = Model(lambda body: (_ for _ in ()).throw(ModelError("截断", category="response_truncated")))
        result = ExtractionService(model, registry()).extract(doc("文" * 6000))
        self.assertFalse(result.coverage["complete"])
        self.assertEqual(result.coverage["completed_chunks"], 0)
        self.assertEqual(len(model.calls), 3)
        self.assertTrue(result.coverage["error"])

    def test_same_document_deadline_is_not_reset_for_each_chunk(self):
        clock = [0.0]
        model = Model()
        def behavior(body):
            clock[0] += 0.2
            return {"facts": []}
        model.behavior = behavior
        with patch("zhiyunbox.extraction.time.monotonic", side_effect=lambda: clock[0]):
            result = ExtractionService(model, registry()).extract(doc("文" * 20000), timeout=0.5)
        self.assertFalse(result.coverage["complete"])
        self.assertEqual(result.coverage["completed_chunks"], 2)
        self.assertEqual(len(model.calls), 3)
        self.assertGreater(model.calls[0]["timeout"], model.calls[1]["timeout"])
        self.assertGreater(model.calls[1]["timeout"], model.calls[2]["timeout"])

    def test_zero_budget_does_not_call_model(self):
        model = Model()
        result = ExtractionService(model, registry()).extract(doc("正文"), timeout=0)
        self.assertFalse(result.coverage["complete"])
        self.assertEqual(model.calls, [])


class OriginalEvidence(unittest.TestCase):
    def test_same_clause_stage_and_income_are_both_preserved(self):
        document = doc("一期项目于2026年6月30日正式投产并于2026年上半年实现收入1200万元。")
        result = ExtractionService(HeuristicModel(), registry()).extract(document)
        self.assertEqual({f.event_type.value for f in result}, {"formal_production", "project_income"})
        self.assertTrue(all(verify(f, document).verification_status.value == "accepted" for f in result))

    def test_new_stage_candidate_uses_its_own_date_not_income_date(self):
        service = ExtractionService(HeuristicModel(), registry())
        for ending, expected in (("并于2026年6月30日正式投产。", "2026-06-30"),
                                 ("并正式投产。", "")):
            with self.subTest(ending=ending):
                document = doc("一期项目截至2025年12月31日实现收入1200万元" + ending)
                result = service.extract(document)
                stage = next(f for f in result if f.event_type.value == "formal_production")
                self.assertEqual(stage.event_date, expected)
                if not expected:
                    self.assertEqual(stage.effective_at, "")
                    self.assertEqual(verify(stage, document).verification_status.value, "unresolved")

    def test_long_source_span_keeps_predicate_and_date(self):
        document = doc("一期项目" + "本段说明设备安装情况" * 30 + "已于2026年6月30日正式投产。")
        result = ExtractionService(HeuristicModel(), registry()).extract(document)
        self.assertGreater(len(result[0].source_span), 120)
        self.assertEqual(result[0].source_span, document.content)
        self.assertEqual(verify(result[0], document).verification_status.value, "accepted")

    def test_nearby_unique_cross_page_title_retains_exact_source(self):
        document = doc("[[page 1]]\n一期项目\n[[page 2]]\n该项目已于2026年6月30日正式投产。")
        result = ExtractionService(HeuristicModel(), registry()).extract(document)
        self.assertEqual(len(result), 1)
        self.assertIn("[[page 2]]", result[0].source_span)
        self.assertIn(result[0].source_span, document.content)
        self.assertEqual(verify(result[0], document).verification_status.value, "accepted")

    def test_no_project_company_income_and_multi_project_negation_remain_safe(self):
        service = ExtractionService(HeuristicModel(), registry())
        company = doc("2026年上半年公司实现营业收入1200万元。")
        company_result = service.extract(company)
        self.assertEqual(company_result[0].project_id, "")
        self.assertEqual(verify(company_result[0], company).verification_status.value, "unresolved")
        mixed = doc("一期项目已于2026年6月30日正式投产，二期项目尚未正式投产。")
        result = service.extract(mixed)
        self.assertEqual([(f.project_id, f.event_type.value) for f in result], [("p1", "formal_production")])

    def test_overlap_catches_near_boundary_cross_page_source(self):
        span = "一期项目\n[[page 2]]\n该项目已于2026年6月30日正式投产。"
        document = doc("文" * 5980 + span + "后续普通正文" * 1000)
        model = Model(lambda body: {"facts": [candidate(span)] if span in body else []})
        result = ExtractionService(model, registry()).extract(document)
        self.assertTrue(result.coverage["complete"])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].source_span, span)

    def test_board_signature_comes_from_full_original_not_only_current_chunk(self):
        span = "一期项目现已正式投产。"
        document = doc(span + "\n" + "普通经营正文。" * 2000 + "\n董事会\n2026年8月27日")
        model = Model(lambda body: {"facts": [candidate(span, event_date="")] if span in body else []})
        result = ExtractionService(model, registry()).extract(document)
        self.assertEqual(result[0].event_date, "")
        self.assertEqual(result[0].effective_at, "2026-08-27")
        self.assertEqual(result[0].time_source_span, "2026年8月27日")
        self.assertEqual(verify(result[0], document).verification_status.value, "accepted")


class CompletionProtocol(unittest.TestCase):
    def test_valid_json_with_length_finish_is_rejected(self):
        client = object.__new__(OpenAICompatClient)
        client.settings = Settings()
        client.base_url, client.model, client.api_key = "http://unused.local", "mock", "synthetic"
        response = httpx.Response(200, json={"choices": [{"finish_reason": "length",
                                  "message": {"content": '{"facts":[]}'}}]},
                                  request=httpx.Request("POST", "http://unused.local"))
        with patch("zhiyunbox.llm.httpx.post", return_value=response):
            with self.assertRaises(ModelError) as raised:
                client.complete_json("s", "u")
        self.assertEqual(raised.exception.category, "response_truncated")


if __name__ == "__main__":
    unittest.main(verbosity=2)
