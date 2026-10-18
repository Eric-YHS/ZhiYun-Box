"""Timeout adaptation preserves coverage and never turns budget exhaustion into progress."""
import json
import unittest
from unittest.mock import patch

from test_extraction_coverage import Model, candidate, doc, registry
from zhiyunbox.extraction import ExtractionService
from zhiyunbox.llm import ModelError


class TimeoutAdaptation(unittest.TestCase):
    def extract(self, service, document, clock, checkpoint=None):
        with patch("zhiyunbox.extraction.time.monotonic", side_effect=lambda: clock[0]):
            return service.extract(document, timeout=20, checkpoint=checkpoint)

    def test_repeated_large_chunk_timeout_eventually_reaches_full_original_end(self):
        document = doc("普通正文。" * 2400)
        checkpoint = None
        rounds = []
        for _ in range(4):
            clock = [0.0]
            model = Model()
            def behavior(body):
                if len(body) > 3600:
                    clock[0] += model.calls[-1]["timeout"]
                    raise ModelError("隔离超时", category="request_timeout")
                clock[0] += 0.1
                return {"facts": []}
            model.behavior = behavior
            service = ExtractionService(model, registry())
            result = self.extract(service, document, clock, checkpoint)
            rounds.append((result, model.calls))
            checkpoint = json.loads(json.dumps(result.checkpoint))
            if result.coverage["complete"]:
                break
        self.assertTrue(result.coverage["complete"])
        self.assertEqual(result.coverage["next_offset"], len(document.content))
        first, calls = rounds[0]
        self.assertFalse(first.coverage["complete"])
        self.assertEqual(len(calls), 1, "超时后保存计划交下一轮，不立即硬重试")
        self.assertEqual(first.coverage["spans"], [])
        self.assertEqual(first.checkpoint["plan_spans"][:2], [[0, 3000], [2400, 6000]])
        covered = bytearray(len(document.content))
        for start, end in result.coverage["spans"]:
            covered[start:end] = b"1" * (end - start)
        self.assertTrue(all(covered))

    def test_timeout_after_success_keeps_normal_chunk_size_until_next_call(self):
        document = doc("普通正文。" * 2400)
        model = Model()
        clock = [0.0]
        def behavior(body):
            if len(model.calls) == 1:
                clock[0] += 17.8
                return {"facts": []}
            clock[0] += model.calls[-1]["timeout"]
            raise ModelError("剩余预算超时", category="request_timeout")
        model.behavior = behavior
        result = self.extract(ExtractionService(model, registry()), document, clock)
        self.assertFalse(result.coverage["complete"])
        self.assertEqual(result.coverage["spans"], [[0, 6000]])
        self.assertEqual(result.checkpoint["plan_spans"][1], [5400, 11400])
        self.assertLess(model.calls[1]["timeout"], 0.3)

    def test_restored_successful_prefix_and_candidates_survive_timeout_split(self):
        span = "一期项目已于2026年6月30日正式投产。"
        document = doc(span + "普通正文。" * 2400)
        initial = Model()
        initial.behavior = lambda body: {"facts": [candidate(span)]} if len(initial.calls) == 1 else (_ for _ in ()).throw(ModelError("中断"))
        saved = ExtractionService(initial, registry()).extract(document).checkpoint
        prefix = saved["spans"][:]
        timeout = Model(lambda body: (_ for _ in ()).throw(ModelError("超时", category="request_timeout")))
        result = self.extract(ExtractionService(timeout, registry()), document, [0.0], saved)
        self.assertEqual(result.coverage["spans"], prefix)
        self.assertEqual(result.coverage["next_offset"], 6000)
        self.assertEqual([f.source_span for f in result], [span])
        self.assertEqual(result.checkpoint["plan_spans"][:3], [[0, 6000], [5400, 8400], [7800, 11400]])
        self.assertEqual(len(timeout.calls), 1)
        resumed = ExtractionService(Model(), registry()).extract(document, checkpoint=result.checkpoint)
        self.assertTrue(resumed.coverage["complete"])
        self.assertEqual(resumed.coverage["spans"][0], [0, 6000])
        self.assertEqual([f.source_span for f in resumed], [span])

    def test_timeout_at_minimum_or_other_error_never_blindly_splits(self):
        for category, size in (("request_timeout", 1800), ("model_response_error", 6000)):
            with self.subTest(category=category):
                model = Model(lambda body: (_ for _ in ()).throw(ModelError("失败", category=category)))
                service = ExtractionService(model, registry(), chunk_chars=size, overlap=600, min_chunk_chars=1200)
                result = self.extract(service, doc("正文" * 2000), [0.0])
                self.assertFalse(result.coverage["complete"])
                self.assertEqual(result.checkpoint["plan_spans"][0], [0, min(size, 4000)])
                self.assertEqual(len(model.calls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
