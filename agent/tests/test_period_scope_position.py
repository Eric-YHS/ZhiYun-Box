"""期间限定的位置不改变归属。

  - 期间限定写在金额后面（"1000万元为上年同期收入"）时，金额不得当成本期
    收入。前置（"上年同期收入为1000万元"）与后置是同义语序，归属必须一致；
    能唯一确定就绑定，确定不了就待核实。
  - 排除对照金额时不能把"本期无金额的肯否断言"一起丢掉：
    "2026年上半年未实现收入（上年同期为1200万元）"里本期明确未实现收入，
    不能因为同句有一个被排除的对照金额就判成"原文未明示"。

先写业务期望再写断言；断言核验状态、原因与 Decision。离线、进程内、不落业务库。
"""
from __future__ import annotations

import unittest

from zhiyunbox.models import Evidence, Fact, Watch, WatchCondition
from zhiyunbox.rules import decide, verify_candidate_fact

TRAILING = "一期项目2026年上半年实现收入1200万元（1000万元为上年同期收入）。"
LEADING = "一期项目2026年上半年实现收入1200万元（上年同期收入为1000万元）。"


class _IncomeCase(unittest.TestCase):
    def _watch(self) -> Watch:
        return Watch(watch_id="w", owner_id="u", company_id="c", project_id="p",
                     project_name="一期项目",
                     condition=WatchCondition(mode="income_evidence"))

    def _fact(self, span: str, period: str, value, unit: str,
              assertion: str = "realized", name: str = "f") -> Fact:
        fact = Fact(fact_id=name, company_id="c", project_id="p",
                    event_type="project_income", statement_type="actual",
                    income_assertion=assertion, effective_period=period,
                    value=value, unit=unit, source_span=span)
        verify_candidate_fact(fact, Evidence(evidence_id=f"e-{name}", content=span),
                              self._watch())
        return fact

    def _status(self, span: str, period: str, value, unit: str,
                assertion: str = "realized") -> str:
        return self._fact(span, period, value, unit, assertion).verification_status.value

    def _reason(self, span: str, period: str, value, unit: str,
                assertion: str = "realized") -> str:
        return self._fact(span, period, value, unit, assertion).note or ""


# ---------------------------------------------------------------------------
# 一、后置限定与前置限定必须等价
# ---------------------------------------------------------------------------
class TestTrailingPeriodQualifier(_IncomeCase):
    """限定词在金额前还是在金额后，只影响语序，不影响归属。"""

    def test_trailing_and_leading_qualifiers_agree(self):
        for span in (TRAILING, LEADING,
                     "一期项目2026年上半年实现收入1200万元，1000万元为上年同期收入。",
                     "一期项目2026年上半年实现收入1200万元，1000万元系上年同期数。"):
            with self.subTest(span=span):
                self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "accepted",
                                 "本期金额不能因为旁边有对照限定而被否掉")
                self.assertEqual(self._status(span, "2026H1", 1000, "万元"), "unresolved",
                                 "对照期金额不能作为本期收入证据")
                self.assertIn("对照期间", self._reason(span, "2026H1", 1000, "万元"))

    def test_trailing_qualifier_does_not_reach_the_previous_amount(self):
        """后置限定只修饰它紧跟的那个金额，不能把前面的本期金额一起吞掉。"""
        span = "一期项目2026年上半年实现收入1200万元（1000万元为上年同期收入）。"
        self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "accepted")
        self.assertEqual(self._status(span, "2026H1", 800, "万元"), "unresolved")

    def test_comma_separates_trailing_qualifier(self):
        """逗号是分句边界：后一句的限定不能反过来管到前一句的金额。"""
        span = "一期项目2026年上半年实现收入1200万元，上年同期为1000万元。"
        self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "accepted")
        self.assertEqual(self._status(span, "2026H1", 1000, "万元"), "unresolved")

    def test_coordinated_amounts_share_one_trailing_qualifier(self):
        """"1200万元、1000万元为上年同期收入"：并列的两个金额都属对照期。"""
        span = "一期项目2026年上半年实现收入800万元（1200万元、1000万元为上年同期收入）。"
        self.assertEqual(self._status(span, "2026H1", 800, "万元"), "accepted")
        for amount in (1200, 1000):
            self.assertEqual(self._status(span, "2026H1", amount, "万元"), "unresolved",
                             f"{amount}万元 属于对照期")

    def test_trailing_qualifier_written_before_the_current_assertion(self):
        """限定在后置位置且出现在本期断言之前，结论仍然一致。"""
        span = "一期项目1000万元为上年同期收入，2026年上半年实现收入1200万元。"
        self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "accepted")
        self.assertEqual(self._status(span, "2026H1", 1000, "万元"), "unresolved")


# ---------------------------------------------------------------------------
# 二、本期无金额断言不能被对照金额挤掉
# ---------------------------------------------------------------------------
class TestEmptyAssertionSurvivesComparison(_IncomeCase):
    """排除旧期金额只说明"这个数不能用"，不等于本期没有表态。"""

    ZERO_WITH_COMPARISON = "一期项目2026年上半年未实现收入（上年同期为1200万元）。"

    def test_current_zero_survives_a_comparison_amount(self):
        self.assertEqual(self._status(self.ZERO_WITH_COMPARISON, "2026H1", None, "", "none"),
                         "accepted")
        self.assertEqual(self._status(self.ZERO_WITH_COMPARISON, "2026H1", 0, "万元", "none"),
                         "accepted")

    def test_comparison_amount_is_still_not_current_evidence(self):
        for value in (1200, 1000):
            self.assertEqual(
                self._status(self.ZERO_WITH_COMPARISON, "2026H1", value, "万元"),
                "unresolved", "本期是否定，旧期金额也不能变成本期已实现收入")

    def test_zero_assertion_keeps_its_own_period(self):
        self.assertEqual(self._status(self.ZERO_WITH_COMPARISON, "2025H1", None, "", "none"),
                         "unresolved", "本期未实现不能顶成旧期为零")

    def test_undisclosed_amount_with_comparison_present(self):
        span = "一期项目2026年上半年已实现收入（1000万元为上年同期收入）。"
        self.assertEqual(self._status(span, "2026H1", None, ""), "accepted")
        self.assertEqual(self._status(span, "2026H1", 1000, "万元"), "unresolved")

    def test_aggregate_amounts_still_block_the_assertion(self):
        """合计/累计金额无法归期时，不能借"无金额"通道把本期断言放过去。"""
        span = "一期项目2025年上半年及2026年上半年合计实现收入1500万元。"
        self.assertEqual(self._status(span, "2026H1", None, ""), "unresolved")
        self.assertEqual(self._status(span, "2026H1", 1500, "万元"), "unresolved")


# ---------------------------------------------------------------------------
# 三、决策层：错误候选不参与判定，真冲突保留
# ---------------------------------------------------------------------------
class TestDecisionScope(_IncomeCase):
    def test_wrong_comparison_candidate_does_not_poison_the_decision(self):
        wrong = self._fact(TRAILING, "2026H1", 1000, "万元", name="wrong")
        right = self._fact(TRAILING, "2026H1", 1200, "万元", name="right")
        self.assertEqual(wrong.verification_status.value, "unresolved")
        decision = decide(self._watch(), [wrong, right])
        self.assertEqual(decision.state.value, "matched")
        self.assertIn("1,200", decision.reason)

    def test_verified_zero_yields_not_matched_without_conflict(self):
        wrong = self._fact(TestEmptyAssertionSurvivesComparison.ZERO_WITH_COMPARISON,
                           "2026H1", 1200, "万元", name="wrong")
        zero = self._fact(TestEmptyAssertionSurvivesComparison.ZERO_WITH_COMPARISON,
                          "2026H1", None, "", "none", name="zero")
        self.assertEqual(zero.verification_status.value, "accepted")
        decision = decide(self._watch(), [wrong, zero])
        self.assertEqual(decision.state.value, "not_matched",
                         "本期明确为零：条件不满足，不是「需先核实」")
        self.assertNotIn("冲突", decision.reason or "")

    def test_real_same_period_conflict_is_preserved(self):
        span = "一期项目2026年上半年实现收入1200万元，2026年上半年实现收入800万元。"
        a = self._fact(span, "2026H1", 1200, "万元", name="a")
        b = self._fact(span, "2026H1", 800, "万元", name="b")
        self.assertEqual(a.verification_status.value, "accepted")
        self.assertEqual(b.verification_status.value, "accepted")
        decision = decide(self._watch(), [a, b])
        self.assertEqual(decision.state.value, "unresolved")
        self.assertIn("冲突", decision.reason)


if __name__ == "__main__":
    unittest.main()
