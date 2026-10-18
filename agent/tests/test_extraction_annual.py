"""Explicit annual extraction, unknown-range barriers, and unmodified PDF spans."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_extraction_coverage import Model, doc, registry
from zhiyunbox.extraction import EXTRACT_SYSTEM, ExtractionService
from zhiyunbox.llm import HeuristicModel
from zhiyunbox.models import Evidence, Watch, WatchCondition
from zhiyunbox.rules import verify_candidate_fact


def extract(text, reg=None):
    return ExtractionService(HeuristicModel(), reg or registry()).extract(doc(text))


def income(text, reg=None):
    return [f for f in extract(text, reg) if f.event_type.value == "project_income"]


ANNUAL_CASES = [
    (f"一期项目{period}实现收入1200万元。", "2025")
    for period in ("2025年", "2025年度", "2025全年", "2025年全年", "FY2025", "2025FY")
]
UNKNOWN_CASES = [
    f"一期项目{period}实现收入1200万元。"
    for period in ("", "2025年初至今", "2025年以来", "YTD", "2025年1—4月", "2025年四月",
                   "截至2025年12月31日", "2025-12-31", "截至目前", "2024—2025年合计",
                   "2024年与2025年合计", "过去两年累计", "2025年全年—2026年上半年合计")
]


class AnnualExtraction(unittest.TestCase):
    def test_explicit_annual_forms(self):
        for text, expected in ANNUAL_CASES:
            with self.subTest(text=text):
                facts = income(text)
                self.assertEqual(len(facts), 1)
                self.assertEqual(facts[0].effective_period, expected)
                self.assertIn(facts[0].source_span, text)

    def test_no_annual_from_publication_date_or_unknown_ranges(self):
        for text in UNKNOWN_CASES:
            with self.subTest(text=text):
                self.assertTrue(income(text))
                self.assertTrue(all(not f.effective_period for f in income(text)))

    def test_unknown_range_blocks_earlier_report_year(self):
        for period in ("YTD", "截至目前", "截至2025年12月31日", "1—4月", "过去两年累计"):
            text = f"一期项目2025年度报告披露，{period}实现收入1200万元。"
            with self.subTest(text=text):
                self.assertEqual([f.effective_period for f in income(text)], [""])

    def test_two_explicit_years_keep_their_own_amounts(self):
        text = "一期项目2024年度实现收入100万元，2025年度实现收入200万元。"
        facts = income(text)
        self.assertEqual([(f.effective_period, f.value) for f in facts], [("2024", 100), ("2025", 200)])
        self.assertTrue(all(f.source_span in text for f in facts))
        aggregate = "一期项目2024年度及2025年度合计实现收入300万元。"
        self.assertEqual([f.effective_period for f in income(aggregate)], [""])

    def test_annual_prefix_before_comma_is_retained_in_original_source(self):
        text = "2025 年，一期项目实现营业收入1200万元。"
        fact = income(text)[0]
        self.assertEqual(fact.effective_period, "2025")
        self.assertEqual(fact.source_span, text)
        watch = Watch(watch_id="w", owner_id="o", company_id="c", project_id="p1",
                      project_name="一期项目", condition=WatchCondition(mode="income_evidence"))
        verified = verify_candidate_fact(fact, Evidence(evidence_id="e", content=text,
                                        published_at="2026-08-28"), watch)
        self.assertEqual(verified.verification_status.value, "accepted")

    def test_pdf_whitespace_keeps_contiguous_original_span(self):
        reg = registry()
        reg.projects["p1"].update(name="江西FPC项目", aliases=["江西FPC项目"])
        text = "2025 年，江西 FPC 项目实现营业收入\n35,026.18 万元。"
        facts = income(text, reg)
        self.assertEqual(len(facts), 1)
        self.assertEqual((facts[0].project_id, facts[0].effective_period, facts[0].value),
                         ("p1", "2025", 35026.18))
        self.assertEqual(facts[0].source_span, text)
        wrapped_year = "2025 年\n一期项目实现收入\n1200 万元。"
        self.assertEqual([(f.effective_period, f.value) for f in income(wrapped_year)], [("2025", 1200)])
        self.assertEqual(income(wrapped_year)[0].source_span, wrapped_year)
        negative = income("一期项目2025年度未形成收入\n")[0]
        self.assertEqual((negative.effective_period, negative.income_assertion.value), ("2025", "none"))

    def test_half_year_and_quarter_regressions(self):
        for period, expected in (("2025年上半年", "2025H1"), ("2025年下半年", "2025H2"),
                                 ("2025年前三季度", "2025Q1-Q3"), ("2025年第二季度", "2025Q2"),
                                 ("上半年", "2026H1")):
            with self.subTest(period=period):
                self.assertEqual(income(f"一期项目{period}实现收入1200万元。")[0].effective_period, expected)

    def test_mixed_annual_and_subyear_does_not_borrow_one_period(self):
        for text in ("一期项目2025年与2026年上半年合计实现收入1200万元。",
                     "一期项目2025年度及2025年下半年合计实现收入1200万元。"):
            with self.subTest(text=text):
                self.assertEqual([f.effective_period for f in income(text)], [""])

    def test_model_prompt_declares_annual_and_unknown_range_contract(self):
        captured = []
        model = Model()
        original = model.complete_json
        def complete(system, user, **kwargs):
            captured.append(system)
            return original(system, user, **kwargs)
        model.complete_json = complete
        result = ExtractionService(model, registry()).extract(doc("一期项目2025年度实现收入1200万元。"))
        self.assertTrue(result.coverage["complete"])
        self.assertEqual(captured, [EXTRACT_SYSTEM])
        for phrase in ("全年", "YYYY", "YTD", "跨年", "发布日期"):
            self.assertIn(phrase, captured[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
