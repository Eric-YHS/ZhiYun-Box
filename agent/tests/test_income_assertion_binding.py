"""收入事实必须绑定同一来源断言。

  A. 比较期间不能串用金额——"而上年同期为1000万元"里的对照金额不得当作
     本期金额核实。能确定期间就绑定，不能唯一确定就待核实。
  B. 否定收入在金额为空时仍受断言绑定——value=None 只表示金额未披露，
     不免除项目、期间、指标与肯否的绑定，也不能拿正向句的期间去配
     另一句的否定。

先定义业务期望再写断言；断言"哪条断言支持了哪个候选"这类机制结果
（含原因文本里的对照记号）。离线、无临时落盘。
"""
from __future__ import annotations

import unittest

from zhiyunbox.models import Evidence, Fact, Watch, WatchCondition
from zhiyunbox.rules import decide, verify_candidate_fact


class _IncomeCase(unittest.TestCase):
    """收入候选核验的公共夹具：一个候选只对着自己引的那段原文核。"""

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
# 一、对照期间的金额不属于本期
# ---------------------------------------------------------------------------
class TestComparisonPeriodOwnership(_IncomeCase):
    """对照记号（上年同期/去年/同比/环比…）后面的金额归对照期。

    归属只看记号位置，与括号、逗号、分句边界无关——同一句话的四种写法
    必须得到同一个结论，否则说明判定依赖了标点而不是断言。
    """

    CURRENT, PRIOR = 1200, 1000

    def _formulations(self) -> list[str]:
        return [
            "一期项目2026年上半年实现收入1200万元而上年同期为1000万元。",
            "一期项目2026年上半年实现收入1200万元（上年同期为1000万元）。",
            "一期项目2026年上半年实现收入1200万元，上年同期为1000万元。",
            "一期项目2026年上半年实现收入1200万元（上年同期收入为1000万元）。",
        ]

    def test_current_amount_survives_every_comparison_formulation(self):
        for span in self._formulations():
            with self.subTest(span=span):
                self.assertEqual(
                    self._status(span, "2026H1", self.CURRENT, "万元"), "accepted",
                    "对照表述不能把本期金额挤掉")

    def test_comparison_amount_is_never_accepted_as_current(self):
        for span in self._formulations():
            with self.subTest(span=span):
                self.assertEqual(
                    self._status(span, "2026H1", self.PRIOR, "万元"), "unresolved",
                    "对照期金额不能作为本期收入证据")
                self.assertIn("对照期间", self._reason(span, "2026H1", self.PRIOR, "万元"),
                              "待核实的原因要指出这是对照期间金额")

    def test_comparison_before_the_current_assertion_also_binds(self):
        """对照期写在前面（跨分句）时归属同样成立，正反序结论一致。"""
        for span in ("一期项目上年同期实现收入1000万元，2026年上半年实现收入1200万元。",
                     "一期项目2026年上半年实现收入1200万元，上年同期实现收入1000万元。"):
            with self.subTest(span=span):
                self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "accepted")
                self.assertEqual(self._status(span, "2026H1", 1000, "万元"), "unresolved")

    def test_increment_wording_does_not_lend_its_amount(self):
        """同比增量/减少额是与本期不同的量，不能顶替本期收入。"""
        span = "一期项目2026年上半年实现收入1200万元，同比增长200万元。"
        self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "accepted")
        self.assertEqual(self._status(span, "2026H1", 200, "万元"), "unresolved",
                         "同比增长额不是本期收入")

    def test_unit_conversion_still_works_next_to_a_comparison(self):
        """对照期间在场时，本期金额的等价换算仍须可用。"""
        span = "一期项目2026年上半年实现收入0.12亿元而上年同期为1000万元。"
        self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "accepted")
        self.assertEqual(self._status(span, "2026H1", 0.12, "亿元"), "accepted")
        self.assertEqual(self._status(span, "2026H1", 1000, "万元"), "unresolved")

    def test_year_start_is_baseline_not_a_reporting_period(self):
        """"年初"作基线时是参照数，作区间（年初至今）时不能定位到某一期。

        两种情况都不能把金额记成"本期收入"，但都不能被说成"对照期间金额"——
        年初至今根本没有与之对应的报告期，能确定的只有"对不上 2026H1"。
        """
        baseline = "一期项目2026年上半年实现收入1200万元，年初为1000万元。"
        self.assertEqual(self._status(baseline, "2026H1", 1200, "万元"), "accepted")
        self.assertEqual(self._status(baseline, "2026H1", 1000, "万元"), "unresolved")
        self.assertIn("对照期间", self._reason(baseline, "2026H1", 1000, "万元"))

        growth = "一期项目2026年上半年实现收入1200万元，较年初增长200万元。"
        self.assertEqual(self._status(growth, "2026H1", 1200, "万元"), "accepted")
        self.assertEqual(self._status(growth, "2026H1", 200, "万元"), "unresolved")

        ytd = "一期项目2026年年初至今实现收入1200万元。"
        self.assertEqual(self._status(ytd, "2026H1", 1200, "万元"), "unresolved",
                         "年初至今不等于上半年，不能直接算作 2026H1")
        self.assertNotIn("对照期间", self._reason(ytd, "2026H1", 1200, "万元"),
                         "年初至今是区间表述，不是对照期金额")


# ---------------------------------------------------------------------------
# 二、肯否按断言绑定：none / realized / 明确零值走同一套核验
# ---------------------------------------------------------------------------
class TestAssertionLevelNegation(_IncomeCase):
    """一条候选只能被报告期、指标与肯否都对得上的那条断言支持。

    value=None 只是"金额未披露"，不放宽期间与肯否；反过来，同一句话里
    "旧期未实现"也不能把"本期已实现"判成否定。
    """

    MIXED = "一期项目2025年上半年未实现收入，一期项目2026年上半年已实现收入1200万元。"
    SWAPPED = "一期项目2026年上半年已实现收入1200万元，一期项目2025年上半年未实现收入。"
    ZERO = "一期项目2026年上半年实现收入0万元，2025年上半年实现收入1200万元。"
    ZERO_WORD = "一期项目2025年上半年收入为零，2026年上半年实现收入1200万元。"

    def test_none_binds_its_own_period_in_both_orders(self):
        for span in (self.MIXED, self.SWAPPED):
            with self.subTest(span=span):
                self.assertEqual(self._status(span, "2025H1", None, "", "none"),
                                 "accepted", "旧期确实未实现收入")
                self.assertEqual(self._status(span, "2026H1", None, "", "none"),
                                 "unresolved", "本期已实现，不能报成收入为零")

    def test_realized_binds_its_own_period_in_both_orders(self):
        for span in (self.MIXED, self.SWAPPED):
            with self.subTest(span=span):
                self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "accepted")
                self.assertEqual(self._status(span, "2025H1", 1200, "万元"), "unresolved",
                                 "旧期未实现，不能借本期金额")

    def test_explicit_zero_amount_belongs_to_its_own_period(self):
        """"实现收入0万元"是明确零值，只支持它自己的报告期。"""
        self.assertEqual(self._status(self.ZERO, "2026H1", None, "", "none"), "accepted")
        self.assertEqual(self._status(self.ZERO, "2026H1", 0, "万元", "none"), "accepted")
        self.assertEqual(self._status(self.ZERO, "2025H1", None, "", "none"), "unresolved",
                         "另一期的零值不能借给 2025H1")
        self.assertEqual(self._status(self.ZERO, "2025H1", 1200, "万元"), "accepted")

    def test_zero_wording_supports_zero_value_without_a_number(self):
        """"收入为零"没有数字，但候选写 0 与之一致；不是该期的 0 仍待核实。"""
        self.assertEqual(self._status(self.ZERO_WORD, "2025H1", 0, "万元", "none"),
                         "accepted")
        self.assertEqual(self._status(self.ZERO_WORD, "2025H1", None, "", "none"),
                         "accepted")
        self.assertEqual(self._status(self.ZERO_WORD, "2026H1", 0, "万元", "none"),
                         "unresolved")

    def test_negation_in_one_clause_does_not_deny_the_positive_clause(self):
        """旧期的"为零"不能把同句本期的已实现收入判成否定证据。"""
        self.assertEqual(self._status(self.ZERO_WORD, "2026H1", 1200, "万元"), "accepted")
        self.assertEqual(self._status(self.ZERO_WORD, "2026H1", 800, "万元"), "unresolved",
                         "金额仍须对上本期的断言")

    def test_undisclosed_amount_does_not_waive_period_binding(self):
        span = "一期项目2025年上半年未实现收入。"
        self.assertEqual(self._status(span, "2025H1", None, "", "none"), "accepted")
        self.assertEqual(self._status(span, "2026H1", None, "", "none"), "unresolved",
                         "金额未披露不等于可以换一个报告期")

    def test_negation_is_not_borrowed_across_clauses(self):
        """否定只在它自己的从句里成立：另一分句的正向收入不能被它吞掉。"""
        span = ("一期项目2025年上半年未实现收入。"
                "一期项目2026年上半年实现收入1200万元。")
        self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "accepted")
        self.assertEqual(self._status(span, "2026H1", None, "", "none"), "unresolved")


# ---------------------------------------------------------------------------
# 三、决策层：伪冲突必须消失，真冲突必须保留
# ---------------------------------------------------------------------------
class TestDecisionConflict(_IncomeCase):
    def test_unverified_negative_candidate_does_not_poison_the_decision(self):
        """错误候选先到也一样：它没被核实，就不能参与冲突判定。"""
        span = TestAssertionLevelNegation.MIXED
        wrong = self._fact(span, "2026H1", None, "", "none", name="wrong")
        right = self._fact(span, "2026H1", 1200, "万元", "realized", name="right")
        self.assertEqual(wrong.verification_status.value, "unresolved")
        decision = decide(self._watch(), [wrong, right])
        self.assertEqual(decision.state.value, "matched",
                         "未经核实的候选不能制造同期冲突")
        self.assertIn("2026H1", decision.reason)

    def test_cross_period_change_is_not_a_same_period_conflict(self):
        """旧期为零、本期已实现是正常的跨期变化，不能判成冲突。"""
        old = self._fact(TestAssertionLevelNegation.ZERO_WORD, "2025H1", 0, "万元",
                         "none", name="old")
        new = self._fact(TestAssertionLevelNegation.ZERO_WORD, "2026H1", 1200, "万元",
                         "realized", name="new")
        self.assertEqual(old.verification_status.value, "accepted")
        self.assertEqual(new.verification_status.value, "accepted")
        self.assertEqual(decide(self._watch(), [old, new]).state.value, "matched")

    def test_real_same_period_conflict_is_preserved(self):
        """同期两个不同金额且无更正关系：必须保留冲突，不能各自匹配。"""
        span = "一期项目2026年上半年实现收入1200万元，2026年上半年实现收入800万元。"
        a = self._fact(span, "2026H1", 1200, "万元", name="a")
        b = self._fact(span, "2026H1", 800, "万元", name="b")
        self.assertEqual(a.verification_status.value, "accepted")
        self.assertEqual(b.verification_status.value, "accepted")
        decision = decide(self._watch(), [a, b])
        self.assertEqual(decision.state.value, "unresolved",
                         "矛盾未澄清时不能给出匹配结论")
        self.assertIn("冲突", decision.reason)


if __name__ == "__main__":
    unittest.main()
