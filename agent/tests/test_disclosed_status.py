"""A dated disclosure can establish status as of signing without inventing event dates."""
import tempfile
import unittest

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.extraction import ExtractionService
from zhiyunbox.models import Document, Evidence, EventType, Fact
from zhiyunbox.rules import decide, format_fact, verify_candidate_fact
from zhiyunbox.timeutil import signed_status_date


class DisclosedStatus(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name)
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)

    def fact(self, span="一期项目已于近日正式投入生产。", footer="董事会\n2025 年 1 月 17 日"):
        evidence = Evidence(evidence_id="ev-status", content=span + "\n特此公告。\n" + footer,
                            published_at="2025-01-20")
        fact = Fact(fact_id="fact-status", company_id=self.watch.company_id,
                    project_id=self.watch.project_id, event_type=EventType.FORMAL_PRODUCTION,
                    source_span=span, effective_at="2025-01-17",
                    time_source_span="2025 年 1 月 17 日")
        return fact, evidence

    def test_as_of_status_accepts_without_event_date(self):
        fact, ev = self.fact()
        result = verify_candidate_fact(fact, ev, self.watch)
        self.assertEqual(result.verification_status.value, "accepted")
        self.assertEqual(result.event_date, "")
        decision = decide(self.watch, [result])
        self.assertEqual(decision.state.value, "matched")
        self.assertEqual(decision.detail["event_date"], "")
        self.assertEqual(decision.detail["effective_at"], "2025-01-17")
        self.assertIn("具体投产日未披露", decision.reason)
        self.assertTrue(format_fact(result).startswith("截至"))

    def test_signature_is_not_event_date(self):
        fact, ev = self.fact()
        fact.event_date, fact.effective_at = fact.effective_at, ""
        self.assertEqual(verify_candidate_fact(fact, ev, self.watch).verification_status.value,
                         "unresolved")

    def test_web_published_date_is_not_signed_as_of(self):
        fact, ev = self.fact(footer="网页发布时间：2025 年 1 月 17 日")
        self.assertEqual(verify_candidate_fact(fact, ev, self.watch).verification_status.value,
                         "unresolved")

    def test_signature_after_published_date_is_not_a_verified_as_of(self):
        fact, ev = self.fact()
        ev.published_at = "2025-01-16"
        self.assertEqual(verify_candidate_fact(fact, ev, self.watch).verification_status.value,
                         "unresolved")

    def test_source_date_must_be_preserved(self):
        fact, ev = self.fact()
        fact.time_source_span = ""
        self.assertEqual(verify_candidate_fact(fact, ev, self.watch).verification_status.value,
                         "unresolved")

    def test_negative_forecast_history_and_other_project_do_not_pass(self):
        for span in ("一期项目尚未正式投入生产。", "一期项目预计近日正式投入生产。",
                     "一期项目曾经于近日正式投入生产。", "二期项目已于近日正式投入生产。"):
            with self.subTest(span=span):
                fact, ev = self.fact(span)
                self.assertNotEqual(verify_candidate_fact(fact, ev, self.watch).verification_status.value,
                                    "accepted")

    def test_different_date_and_unsigned_or_ambiguous_footer_do_not_pass(self):
        for footer in ("", "董事会\n2025年1月18日",
                       "董事会\n2025年1月17日\n董事会\n2025年1月18日"):
            with self.subTest(footer=footer):
                fact, ev = self.fact(footer=footer)
                self.assertNotEqual(verify_candidate_fact(fact, ev, self.watch).verification_status.value,
                                    "accepted")

    def test_invalid_date_does_not_establish_status(self):
        self.assertEqual(signed_status_date("董事会\n2025年2月30日", "现已正式投产"), ("", ""))

    def test_model_mislabels_planned_or_negated_input_as_actual(self):
        for text in ("一期项目计划于2025年1月17日正式投产。",
                     "一期项目将于2025年1月17日正式投入生产。",
                     "一期项目在2025年1月17日未能正式投入生产。",
                     "一期项目截至2025年1月17日尚未能够正式投产。"):
            with self.subTest(text=text):
                fact, ev = self.fact(text)
                fact.event_date, fact.effective_at = "2025-01-17", ""
                self.assertNotEqual(verify_candidate_fact(fact, ev, self.watch).verification_status.value,
                                    "accepted")

    def test_explicit_event_date_is_not_replaced_by_signature(self):
        self.assertEqual(signed_status_date("董事会\n2025年1月17日",
                                           "一期项目已于2025年1月10日正式投产"), ("", ""))

    def test_extractor_normalizes_blank_time_to_evidence_as_of(self):
        fact, ev = self.fact()
        doc = Document(doc_id="disclosure", company_id=self.watch.company_id,
                       project_id=self.watch.project_id, content=ev.content,
                       published_at=ev.published_at)
        extracted = ExtractionService(None, self.ctx.registry)._to_facts(
            {"facts": [{"event_type": "formal_production", "source_span": fact.source_span,
                        "project_ref": self.watch.project_id}]}, doc, [])
        self.assertEqual(extracted[0].event_date, "")
        self.assertEqual(extracted[0].effective_at, "2025-01-17")
        self.assertEqual(extracted[0].time_source_span, "2025 年 1 月 17 日")


if __name__ == "__main__":
    unittest.main()
