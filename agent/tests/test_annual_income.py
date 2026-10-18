"""A calendar year is supported only when that exact income assertion says so.

The matrix was declared and evaluated before annual implementation. Unsupported
YTD/month/date/multi-year scopes must never become a whole year by year fallback.
"""
from __future__ import annotations

import unittest
from datetime import date

from zhiyunbox.models import Evidence, Fact, Watch, WatchCondition
from zhiyunbox.rules import decide, verify_candidate_fact
from zhiyunbox.timeutil import normalize_period, period_bounds, periods_overlap


# name, source span, candidate period, amount, assertion, expected verification
ANNUAL_CASES = [
    ("explicit_year", "2025年，一期项目实现营业收入35,026.18万元。", "2025", 35026.18, "realized", "accepted"),
    ("year_label", "一期项目2025年度已实现收入1200万元。", "2025年度", 1200, "realized", "accepted"),
    ("whole_year", "一期项目2025年全年已实现收入1200万元。", "2025全年", 1200, "realized", "accepted"),
    ("fy_candidate", "一期项目2025年已实现收入1200万元。", "FY2025", 1200, "realized", "accepted"),
    ("fy_source", "一期项目FY2025已实现收入1200万元。", "2025FY", 1200, "realized", "accepted"),
    ("annual_empty_amount", "一期项目2025年已实现收入。", "2025", None, "realized", "accepted"),
    ("annual_none_empty", "一期项目2025年未实现收入。", "2025", None, "none", "accepted"),
    ("annual_none_zero", "一期项目2025年度收入为零。", "2025", 0, "none", "accepted"),
    ("unit_conversion", "一期项目2025年已实现收入0.12亿元。", "2025", 1200, "realized", "accepted"),
    ("wrong_unit", "一期项目2025年已实现收入1200万元。", "2025", 1200, "realized", "accepted"),
    ("trailing_annual", "一期项目已实现收入1200万元为2025年度收入。", "2025", 1200, "realized", "accepted"),
    ("parenthetic_annual", "一期项目已实现收入1200万元（2025年）。", "2025", 1200, "realized", "accepted"),
    ("explicit_prior_year", "一期项目2025年实现收入1200万元，2026年实现收入1500万元。", "2025", 1200, "realized", "accepted"),
    ("explicit_current_year", "一期项目2025年实现收入1200万元，2026年实现收入1500万元。", "2026", 1500, "realized", "accepted"),
    ("wrong_year_amount", "一期项目2025年实现收入1200万元，2026年实现收入1500万元。", "2026", 1200, "realized", "unresolved"),
    ("current_vs_prior", "一期项目2026年已实现收入1500万元（上年同期为1200万元）。", "2026", 1500, "realized", "accepted"),
    ("prior_amount", "一期项目2026年已实现收入1500万元（上年同期为1200万元）。", "2026", 1200, "realized", "unresolved"),
    ("prior_only_empty", "一期项目2026年度报告披露：上年同期已实现收入1200万元。", "2026", None, "realized", "unresolved"),
    ("prior_only_none", "一期项目2026年度报告披露：去年未实现收入。", "2026", None, "none", "unresolved"),
    ("comparison_adverb", "一期项目2026年度报告披露，上期，已实现收入1200万元。", "2026", 1200, "realized", "unresolved"),
    ("trailing_comparison", "一期项目2026年已实现收入1500万元（1200万元为上年同期收入）。", "2026", 1200, "realized", "unresolved"),
    ("parentheses_restore", "一期项目2026年已实现收入（上年同期，未实现收入），已实现收入1500万元。", "2026", 1500, "realized", "accepted"),
    ("year_then_ytd", "一期项目2026年度报告披露，2026年初至今已实现收入1200万元。", "2026", 1200, "realized", "unresolved"),
    ("ytd_empty", "一期项目2026年初至今已实现收入1200万元。", "2026", None, "realized", "unresolved"),
    ("ytd_none", "一期项目2026年初至今未实现收入。", "2026", None, "none", "unresolved"),
    ("month_range", "一期项目2026年1—4月已实现收入1200万元。", "2026", 1200, "realized", "unresolved"),
    ("month_interval_inherited", "一期项目2026年度，1至4月已实现收入1200万元。", "2026", 1200, "realized", "unresolved"),
    ("asof_date", "截至2026年6月30日，一期项目已实现收入1200万元。", "2026", 1200, "realized", "unresolved"),
    ("asof_year", "截至2026年，一期项目累计实现收入1200万元。", "2026", 1200, "realized", "unresolved"),
    ("two_years", "一期项目2026年累计近两年已实现收入1200万元。", "2026", 1200, "realized", "unresolved"),
    ("two_year_total", "一期项目2025年与2026年合计实现收入2500万元。", "2026", 2500, "realized", "unresolved"),
    ("two_year_total_empty", "一期项目2025与2026年累计已实现收入。", "2026", None, "realized", "unresolved"),
    ("trailing_unknown", "一期项目2026年已实现收入1200万元为1至4月收入。", "2026", 1200, "realized", "unresolved"),
    ("new_annual_restores", "一期项目2026年初至今未实现收入；2025年已实现收入1200万元。", "2025", 1200, "realized", "accepted"),
    ("half_is_not_annual", "一期项目2026年上半年已实现收入1200万元。", "2026", 1200, "realized", "unresolved"),
    ("annual_is_not_half", "一期项目2026年已实现收入1200万元。", "2026H1", 1200, "realized", "unresolved"),
    ("fy_not_half", "一期项目2026年上半年已实现收入1200万元。", "FY2026", 1200, "realized", "unresolved"),
    ("wrong_metric", "一期项目2025年已实现净利润1200万元。", "2025", 1200, "realized", "unresolved"),
    ("other_project", "一期项目2025年未实现收入；二期项目2026年已实现收入800万元。", "2026", 800, "realized", "unresolved"),
    ("project_switch", "一期项目2025年未实现收入，二期项目2026年实现收入800万元，一期项目已实现收入。", "2026", None, "realized", "unresolved"),
    ("sentence_boundary", "一期项目2025年已实现收入1200万元。该项目已实现收入。", "2025", None, "realized", "accepted"),
    ("invalid_candidate_ytd", "一期项目2026年已实现收入1200万元。", "2026年初至今", 1200, "realized", "unresolved"),
    ("invalid_candidate_month", "一期项目2026年已实现收入1200万元。", "2026年1—4月", 1200, "realized", "unresolved"),
    ("invalid_candidate_asof", "一期项目2026年已实现收入1200万元。", "截至2026年6月30日", 1200, "realized", "unresolved"),
    ("invalid_candidate_total", "一期项目2026年已实现收入1200万元。", "2025与2026合计", 1200, "realized", "unresolved"),
    ("half_control", "一期项目2026年上半年已实现收入1200万元。", "2026H1", 1200, "realized", "accepted"),
    ("prior_half_control", "一期项目2026年上半年报告披露：上年同期已实现收入1200万元。", "2026H1", None, "realized", "unresolved"),
]


def verify_case(case):
    name, text, period, amount, assertion, expected = case
    watch = Watch(watch_id="annual-w", owner_id="annual-u", company_id="c", project_id="p",
                  project_name="一期项目", condition=WatchCondition(mode="income_evidence"))
    fact = Fact(fact_id=name, company_id="c", project_id="p", event_type="project_income",
                effective_period=period, value=amount, unit="万元" if amount is not None else "",
                income_assertion=assertion, source_span=text)
    verify_candidate_fact(fact, Evidence(evidence_id="annual-e", content=text), watch)
    return watch, fact, decide(watch, [fact])


class AnnualIncome(unittest.TestCase):
    def test_declared_annual_matrix(self):
        for case in ANNUAL_CASES:
            with self.subTest(name=case[0]):
                watch, fact, decision = verify_case(case)
                self.assertEqual(fact.verification_status.value, case[-1], fact.note)
                if case[-1] == "accepted":
                    self.assertEqual(decision.state.value, "not_matched" if case[4] == "none" else "matched")
                else:
                    self.assertEqual(decision.state.value, "unresolved")

    def test_explicit_year_aliases_are_canonical(self):
        for text in ("2025", "2025年", "2025年度", "2025年全年", "2025全年", "FY2025", "2025FY"):
            with self.subTest(text=text):
                self.assertEqual(normalize_period(text), "2025")
        for text in ("2026年初至今", "2026年1—4月", "截至2026年6月30日", "2025与2026合计", "累计近两年"):
            with self.subTest(text=text):
                self.assertEqual(normalize_period(text), "")
                self.assertEqual(period_bounds(text), (0, 0))

    def test_annual_bounds_overlap_and_chronological_decision(self):
        self.assertEqual(period_bounds("2025"), (date(2025, 1, 1).toordinal(), date(2025, 12, 31).toordinal()))
        self.assertTrue(periods_overlap("2025", "2025H1"))
        self.assertFalse(periods_overlap("2025", "2026H1"))
        cases = [ANNUAL_CASES[0], ("later-half", "一期项目2026年上半年已实现收入100万元。", "2026H1", 100, "realized", "accepted"),
                 ("later-year", "一期项目2026年已实现收入200万元。", "2026", 200, "realized", "accepted")]
        verified = [verify_case(c) for c in cases]
        for facts in ([v[1] for v in verified], [v[1] for v in reversed(verified)]):
            decision = decide(verified[0][0], facts)
            self.assertEqual(decision.detail["period"], "2026")
        decision = decide(verified[0][0], [verified[0][1], verified[1][1]])
        self.assertEqual(decision.detail["period"], "2026H1")
        same_end = verify_case(("same-end-half", "一期项目2026年下半年已实现收入100万元。", "2026H2", 100, "realized", "accepted"))[1]
        for facts in ([same_end, verified[2][1]], [verified[2][1], same_end]):
            self.assertEqual(decide(verified[0][0], facts).detail["period"], "2026",
                             "同日结束优先覆盖更长的完整报告期，不能依赖输入顺序")

    def test_annual_amount_and_unit_remain_bound(self):
        case = ("unit-wrong", "一期项目2025年已实现收入1200万元。", "2025", 1200, "realized", "unresolved")
        watch, fact, _ = verify_case(case)
        fact.unit = "亿元"
        verify_candidate_fact(fact, Evidence(evidence_id="e", content=fact.source_span), watch)
        self.assertEqual(fact.verification_status.value, "unresolved")

    def test_unsupported_scope_variants_do_not_inherit_annual_period(self):
        examples = [
            ("一期项目2026年度，截至目前已实现收入1200万元。", "2026", 1200),
            ("一期项目2026年一至四月已实现收入1200万元。", "2026", 1200),
            ("一期项目2026年度，一至四月已实现收入1200万元。", "2026", 1200),
            ("一期项目2026年度前四个月已实现收入1200万元。", "2026", 1200),
            ("一期项目FY2026报告，YTD已实现收入1200万元。", "2026", 1200),
            ("一期项目2025年与2026年上半年合计实现收入2500万元。", "2026H1", 2500),
            ("一期项目2026年上半年和下半年合计已实现收入。", "2026H2", None),
            ("一期项目已实现收入1200万元为2026年初至今收入。", "2026", 1200),
        ]
        for index, (text, period, amount) in enumerate(examples):
            with self.subTest(text=text):
                _, fact, decision = verify_case((f"interval-{index}", text, period, amount, "realized", "unresolved"))
                self.assertEqual(fact.verification_status.value, "unresolved", fact.note)
                self.assertEqual(decision.state.value, "unresolved")

    def test_yearly_cumulative_and_parenthesis_restoration_still_work(self):
        for text in ("一期项目2025年全年累计实现收入1200万元。",
                     "一期项目2025年已实现收入（截至2024年6月30日收入为零），已实现收入1200万元。"):
            with self.subTest(text=text):
                self.assertEqual(verify_case(("yearly", text, "2025", 1200, "realized", "accepted"))[1].verification_status.value,
                                 "accepted")

    def test_second_sentence_does_not_borrow_first_annual_scope(self):
        text = "一期项目2025年已实现收入1200万元。一期项目已实现收入。"
        watch = verify_case(ANNUAL_CASES[0])[0]
        fact = Fact(fact_id="second", company_id="c", project_id="p", event_type="project_income",
                    effective_period="2025", income_assertion="realized", source_span="一期项目已实现收入。")
        verify_candidate_fact(fact, Evidence(evidence_id="e", content=text), watch)
        self.assertEqual(fact.verification_status.value, "unresolved")

    def test_public_pdf_layout_keeps_raw_span_and_exact_project_binding(self):
        text = "2025 年，江西 FPC 项目实现营业收入\n35,026.18 万元"
        watch = Watch(watch_id="w", owner_id="u", company_id="300657", project_id="jiangxi-fpc",
                      project_name="江西FPC项目", condition=WatchCondition(mode="income_evidence"))
        fact = Fact(fact_id="raw-layout", company_id="300657", project_id="jiangxi-fpc",
                    event_type="project_income", effective_period="2025", income_assertion="realized",
                    value=35026.18, unit="万元", source_span=text)
        evidence = Evidence(evidence_id="e", content=text)
        verify_candidate_fact(fact, evidence, watch)
        self.assertEqual(fact.verification_status.value, "accepted", fact.note)
        self.assertEqual(fact.source_span, text)
        self.assertEqual(evidence.content, text)
        self.assertEqual(decide(watch, [fact]).state.value, "matched")
        other = watch.model_copy(update={"project_name": "二期项目"})
        verify_candidate_fact(fact, evidence, other)
        self.assertEqual(fact.verification_status.value, "unresolved")

    def test_annual_conflict_and_cross_year_zero_are_distinct(self):
        watch, actual, _ = verify_case(("annual-realized", "一期项目2025年已实现收入1200万元。", "2025", 1200, "realized", "accepted"))
        _, zero, _ = verify_case(("annual-zero", "一期项目2025年未实现收入。", "2025", None, "none", "accepted"))
        self.assertEqual(decide(watch, [actual, zero]).state.value, "unresolved")
        later = verify_case(("annual-later", "一期项目2026年已实现收入1500万元。", "2026", 1500, "realized", "accepted"))[1]
        result = decide(watch, [zero, later])
        self.assertEqual(result.state.value, "matched")
        self.assertEqual(result.detail["period"], "2026")


if __name__ == "__main__":
    unittest.main()
