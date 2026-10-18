"""Source-bound zero semantics survive candidate labels without losing unknowns."""
import unittest

from zhiyunbox.models import Evidence, Fact, IncomeAssertion, Watch, WatchCondition
from zhiyunbox.rules import _fmt_amount, decide, format_fact, verify_candidate_fact


class SourceBoundIncomeZero(unittest.TestCase):
    def setUp(self):
        self.watch = Watch(watch_id="zero-watch", owner_id="zero-owner", company_id="c", project_id="p",
                           project_name="一期项目", condition=WatchCondition(mode="income_evidence"))

    def verify(self, text, value=None, *, assertion="realized", unit="万元", period="2026H1", name="f"):
        ev = Evidence(evidence_id="e-" + name, owner_id=self.watch.owner_id, watch_id=self.watch.watch_id,
                      company_id="c", project_id="p", content=text)
        fact = Fact(fact_id=name, evidence_id=ev.evidence_id, owner_id=self.watch.owner_id,
                    watch_id=self.watch.watch_id, company_id="c", project_id="p", event_type="project_income",
                    effective_period=period, income_assertion=assertion, value=value, unit=unit, source_span=text)
        return verify_candidate_fact(fact, ev, self.watch)

    def test_source_zero_has_one_semantics_for_both_labels_and_optional_amount(self):
        for assertion in ("realized", "none"):
            for value in (None, 0):
                with self.subTest(assertion=assertion, value=value):
                    fact = self.verify("一期项目2026年上半年实现营业收入0万元。", value, assertion=assertion)
                    self.assertEqual(fact.verification_status.value, "accepted")
                    self.assertEqual(fact.income_assertion, IncomeAssertion.NONE)
                    self.assertEqual(fact.value, value)
                    self.assertEqual(decide(self.watch, [fact]).state.value, "not_matched")

    def test_zero_words_and_equivalent_units_use_the_same_proof(self):
        for text, value, unit in (("收入为零", None, "万元"), ("收入为零", 0, "万元"),
                                  ("实现收入负0.00亿元", 0, "元"), ("实现收入＋0万元", None, "万元")):
            with self.subTest(text=text, value=value):
                fact = self.verify("一期项目2026年上半年" + text + "。", value, unit=unit)
                self.assertEqual(fact.verification_status.value, "accepted")
                self.assertEqual(fact.income_assertion, IncomeAssertion.NONE)
                self.assertEqual(decide(self.watch, [fact]).state.value, "not_matched")

    def test_nonzero_signed_amounts_and_unknown_amount_stay_positive_evidence(self):
        for text, value in (("实现收入-300万元", -300), ("实现收入125万元", 125),
                            ("实现收入-0.01元", None), ("已实现收入，金额未披露", None)):
            with self.subTest(text=text):
                fact = self.verify("一期项目2026年上半年" + text + "。", value)
                self.assertEqual(fact.verification_status.value, "accepted")
                self.assertEqual(fact.income_assertion, IncomeAssertion.REALIZED)
                self.assertEqual(decide(self.watch, [fact]).state.value, "matched")

    def test_source_nonzero_is_not_zero_under_candidate_float_tolerance(self):
        text = "一期项目2026年上半年实现收入-0.0000000001万元。"
        fact = self.verify(text, -0.0000000001)
        self.assertEqual(fact.verification_status.value, "accepted")
        self.assertEqual(fact.income_assertion, IncomeAssertion.REALIZED)
        self.assertEqual(decide(self.watch, [fact]).state.value, "matched")

    def test_candidate_zero_without_source_zero_cannot_grant_zero_semantics(self):
        for text in ("一期项目2026年上半年已实现收入，金额未披露。",
                     "一期项目2026年上半年实现收入125万元。"):
            with self.subTest(text=text):
                fact = self.verify(text, 0)
                self.assertEqual(fact.verification_status.value, "unresolved")
                self.assertEqual(fact.income_assertion, IncomeAssertion.REALIZED)

    def test_other_project_period_and_comparison_zero_never_normalize_current(self):
        for text in ("二期项目2026年上半年实现收入0万元。",
                     "一期项目2025年上半年实现收入0万元。",
                     "一期项目2026年上半年报告披露：上年同期实现收入0万元。"):
            with self.subTest(text=text):
                fact = self.verify(text, None)
                self.assertNotEqual(fact.verification_status.value, "accepted")
                self.assertEqual(fact.income_assertion, IncomeAssertion.REALIZED)

    def test_current_positive_does_not_borrow_comparison_zero_flag(self):
        text = "一期项目2026年上半年实现收入125万元，上年同期实现收入0万元。"
        for value in (None, 125):
            with self.subTest(value=value):
                fact = self.verify(text, value)
                self.assertEqual(fact.verification_status.value, "accepted")
                self.assertEqual(fact.income_assertion, IncomeAssertion.REALIZED)
        wrong = self.verify(text, 0)
        self.assertEqual(wrong.verification_status.value, "unresolved")

    def test_prediction_and_unknown_period_do_not_gain_zero_label(self):
        for text in ("一期项目预计2026年上半年实现收入0万元。",
                     "一期项目2026年年初至今实现收入0万元。"):
            with self.subTest(text=text):
                fact = self.verify(text, None)
                self.assertNotEqual(fact.verification_status.value, "accepted")
                self.assertEqual(fact.income_assertion, IncomeAssertion.REALIZED)

    def test_same_zero_labels_do_not_manufacture_conflict(self):
        text = "一期项目2026年上半年实现收入0万元。"
        facts = [self.verify(text, value, assertion=assertion, name=str(i))
                 for i, (value, assertion) in enumerate(((None, "realized"), (0, "none")))]
        decision = decide(self.watch, facts)
        self.assertEqual(decision.state.value, "not_matched")
        self.assertEqual(decision.conflict_fact_ids, [])

    def test_same_period_zero_and_nonzero_remain_true_conflict(self):
        zero = self.verify("一期项目2026年上半年实现收入0万元。", 0, name="zero")
        nonzero = self.verify("一期项目2026年上半年实现收入125万元。", 125, name="positive")
        decision = decide(self.watch, [zero, nonzero])
        self.assertEqual(decision.state.value, "unresolved")
        self.assertEqual(set(decision.conflict_fact_ids), {zero.fact_id, nonzero.fact_id})

    def test_omitted_amount_cannot_pick_zero_from_conflicting_source_assertions(self):
        text = "一期项目2026年上半年实现收入0万元；一期项目2026年上半年实现收入125万元。"
        fact = self.verify(text)
        self.assertEqual(fact.verification_status.value, "unresolved")
        self.assertEqual(fact.income_assertion, IncomeAssertion.REALIZED)
        self.assertIn("零与非零", fact.note)

    def test_verify_copy_preserves_raw_historical_json(self):
        raw = Fact(fact_id="history", company_id="c", project_id="p", event_type="project_income",
                   effective_period="2026H1", income_assertion="realized", value=None, unit="万元",
                   source_span="一期项目2026年上半年实现收入0万元。", verification_status="accepted")
        before = raw.model_dump_json()
        checked = verify_candidate_fact(raw.model_copy(deep=True), Evidence(evidence_id="e", content=raw.source_span), self.watch)
        self.assertEqual(checked.income_assertion, IncomeAssertion.NONE)
        self.assertEqual(raw.model_dump_json(), before)

    def test_human_summaries_do_not_infer_issuer_disclosure_from_candidate_null(self):
        unknown = self.verify("一期项目2026年上半年已实现收入，金额未披露。")
        omitted = self.verify("一期项目2026年上半年实现收入125万元。")
        for fact in (unknown, omitted):
            self.assertIn("金额尚未核定", format_fact(fact))
            self.assertEqual(_fmt_amount(fact), "金额尚未核定")
            self.assertNotIn("未披露", decide(self.watch, [fact]).reason)
        zero = self.verify("一期项目2026年上半年实现收入0万元。")
        self.assertEqual(format_fact(zero), "2026H1 收入为零")
        self.assertEqual(_fmt_amount(zero), "收入为零")


if __name__ == "__main__":
    unittest.main()
