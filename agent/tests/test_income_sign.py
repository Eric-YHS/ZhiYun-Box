"""The disclosed amount keeps its sign when matching a candidate and unit."""
import unittest

from zhiyunbox.models import Evidence, Fact, Watch, WatchCondition
from zhiyunbox.rules import decide, is_correction, verify_candidate_fact


class IncomeSignBinding(unittest.TestCase):
    def verify(self, text, value, *, unit="万元", assertion="realized", period="2026H1"):
        watch = Watch(watch_id="w", owner_id="u", company_id="c", project_id="p",
                      project_name="一期项目", condition=WatchCondition(mode="income_evidence"))
        fact = Fact(fact_id="f", company_id="c", project_id="p", event_type="project_income",
                    income_assertion=assertion, effective_period=period, value=value,
                    unit=unit, source_span=text)
        verify_candidate_fact(fact, Evidence(evidence_id="e", content=text), watch)
        return fact, decide(watch, [fact])

    def test_minus_cannot_verify_unsigned_value(self):
        for sign in ("-", "−", "－", "﹣", "负"):
            with self.subTest(sign=sign):
                fact, decision = self.verify(f"一期项目2026年上半年已实现收入{sign}725万元。", 725)
                self.assertEqual(fact.verification_status.value, "unresolved")
                self.assertEqual(decision.state.value, "unresolved")

    def test_signed_amount_is_preserved(self):
        for amount in ("-725", "−725", "－725", "﹣725", "负725", "- 725", "负 725"):
            with self.subTest(amount=amount):
                fact, decision = self.verify(f"一期项目2026年上半年已实现收入{amount}万元。", -725)
                self.assertEqual(fact.verification_status.value, "accepted")
                self.assertEqual(fact.value, -725)
                self.assertIn("-725", decision.reason)

    def test_negative_amount_unit_conversion(self):
        text = "一期项目2026年上半年已实现收入负0.0725亿元。"
        right, _ = self.verify(text, -725)
        wrong, _ = self.verify(text, 725)
        self.assertEqual(right.verification_status.value, "accepted")
        self.assertEqual(wrong.verification_status.value, "unresolved")

    def test_signed_zero_remains_zero(self):
        for amount in ("-0", "＋0.00", "负 0", "−0.0"):
            with self.subTest(amount=amount):
                fact, decision = self.verify(f"一期项目2026年上半年实现收入{amount}万元。", 0,
                                             assertion="none")
                self.assertEqual(fact.verification_status.value, "accepted")
                self.assertEqual(decision.state.value, "not_matched")

    def test_negative_nonzero_is_not_zero(self):
        for amount in ("-725", "负725"):
            with self.subTest(amount=amount):
                fact, decision = self.verify(f"一期项目2026年上半年未实现收入{amount}万元。", 0,
                                             assertion="none")
                self.assertEqual(fact.verification_status.value, "unresolved")
                self.assertEqual(decision.state.value, "unresolved")

    def test_positive_and_explicit_plus_still_match(self):
        for amount in ("725", "+725", "＋725", "+ 725"):
            with self.subTest(amount=amount):
                fact, decision = self.verify(f"一期项目2026年上半年已实现收入{amount}万元。", 725)
                self.assertEqual(fact.verification_status.value, "accepted")
                self.assertEqual(decision.state.value, "matched")

    def test_sign_does_not_remove_period_binding(self):
        text = "一期项目2026年上半年实现收入725万元，上年同期实现收入-600万元。"
        current, _ = self.verify(text, 725)
        borrowed, _ = self.verify(text, -600)
        self.assertEqual(current.verification_status.value, "accepted")
        self.assertEqual(borrowed.verification_status.value, "unresolved")

    def test_sign_does_not_remove_project_or_metric_binding(self):
        for text in ("二期项目2026年上半年已实现收入-725万元。",
                     "一期项目2026年上半年已实现净利润-725万元。"):
            with self.subTest(text=text):
                fact, decision = self.verify(text, -725)
                self.assertNotEqual(fact.verification_status.value, "accepted")
                self.assertEqual(decision.state.value, "unresolved")

    def test_malformed_adjacent_signs_do_not_yield_positive_amount(self):
        for amount in ("--725", "-+725", "负-725"):
            with self.subTest(amount=amount):
                fact, decision = self.verify(f"一期项目2026年上半年已实现收入{amount}万元。", 725)
                self.assertEqual(fact.verification_status.value, "unresolved")
                self.assertEqual(decision.state.value, "unresolved")

    def test_explicit_correction_continuation_keeps_signed_amount(self):
        for amount, unit in (("-725", "万元"), ("负0.0725", "亿元")):
            with self.subTest(amount=amount):
                text = (f"一期项目2026年上半年已实现收入{amount}{unit}，"
                        f"收入原为800万元，现更正为{amount}{unit}。")
                current, _ = self.verify(text, -725)
                old = current.model_copy(update={"fact_id": "old", "value": 800})
                watch = Watch(watch_id="w", owner_id="u", company_id="c", project_id="p",
                              project_name="一期项目", condition=WatchCondition(mode="income_evidence"))
                self.assertEqual(current.verification_status.value, "accepted")
                match = is_correction(current, [old], Evidence(evidence_id="e", content=text), watch)
                self.assertIsNotNone(match)
                self.assertEqual(match.fact_id, "old")


if __name__ == "__main__":
    unittest.main()
