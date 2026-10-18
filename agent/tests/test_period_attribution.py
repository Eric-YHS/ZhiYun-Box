"""报告所属期间不等于事实所属期间。

金额留空时，对照期收入断言不能被回填成本期事实。
"…2026年上半年报告披露：上年同期已实现收入1200万元"里，报告期只是这份材料
的所属期间，收入事实属于上年同期；否定句"上年同期未实现收入"同样不能
被回填成本期为零。

机制：先定整条断言（项目、指标谓词、肯否、期间），再决定是否取金额。
无金额分支同样先看片段起点的期间锚点——锚到对照期就整条排除，不再用
inherited/fallback/唯一显式期间兜底。本期真正的无金额断言不受影响。

先写业务期望再写断言；断言核验状态、原因与 Decision；离线、进程内、不落业务库。
"""
from __future__ import annotations

import unittest

from zhiyunbox.models import Evidence, Fact, Watch, WatchCondition
from zhiyunbox.rules import decide, verify_candidate_fact

PRIOR_ONLY = "一期项目2026年上半年报告披露：上年同期已实现收入1200万元。"
PRIOR_ONLY_NEG = "一期项目2026年上半年报告披露：上年同期未实现收入。"
BOTH = "一期项目2026年上半年已实现收入1500万元（上年同期为1200万元）。"
CURRENT_EMPTY = "一期项目2026年上半年已实现收入（上年同期为1200万元）。"
CURRENT_ZERO = "一期项目2026年上半年未实现收入（上年同期为1200万元）。"


class _IncomeCase(unittest.TestCase):
    def _watch(self, project: str = "一期项目") -> Watch:
        return Watch(watch_id="w", owner_id="u", company_id="c", project_id="p",
                     project_name=project,
                     condition=WatchCondition(mode="income_evidence"))

    def _fact(self, span: str, period: str, value, unit: str,
              assertion: str = "realized", name: str = "f",
              project: str = "一期项目") -> Fact:
        fact = Fact(fact_id=name, company_id="c", project_id="p",
                    event_type="project_income", statement_type="actual",
                    income_assertion=assertion, effective_period=period,
                    value=value, unit=unit, source_span=span)
        verify_candidate_fact(fact, Evidence(evidence_id=f"e-{name}", content=span),
                              self._watch(project))
        return fact

    def _status(self, span: str, period: str, value, unit: str,
                assertion: str = "realized") -> str:
        return self._fact(span, period, value, unit, assertion).verification_status.value

    def _reason(self, span: str, period: str, value, unit: str,
                assertion: str = "realized") -> str:
        return self._fact(span, period, value, unit, assertion).note or ""


# ---------------------------------------------------------------------------
# 一、只有对照期断言时，不能生成本期事实
# ---------------------------------------------------------------------------
class TestPriorOnlyDoesNotBecomeCurrent(_IncomeCase):
    """报告所属期间只是上下文；对照期的收入表述不能回填成本期。"""

    def test_prior_only_realized_without_amount_is_not_current(self):
        """"上年同期已实现收入1200万元"、候选金额留空：本期仍没有事实。"""
        self.assertEqual(self._status(PRIOR_ONLY, "2026H1", None, ""), "unresolved")
        reason = self._reason(PRIOR_ONLY, "2026H1", None, "")
        self.assertTrue("同属一条收入断言" in reason or "对照期间" in reason,
                        f"应说明本期没有可绑定的断言，实际：{reason}")

    def test_prior_only_realized_amount_is_not_current(self):
        """同一句、候选带上 1200 万元：仍不能用，理由点明是对照期间。"""
        self.assertEqual(self._status(PRIOR_ONLY, "2026H1", 1200, "万元"), "unresolved")
        self.assertIn("对照期间", self._reason(PRIOR_ONLY, "2026H1", 1200, "万元"))

    def test_prior_only_negation_without_amount_is_not_current(self):
        """对照期"未实现收入"不能变成"本期收入为零"。"""
        self.assertEqual(self._status(PRIOR_ONLY_NEG, "2026H1", None, "", "none"),
                         "unresolved")
        self.assertIn("对照期间",
                      self._reason(PRIOR_ONLY_NEG, "2026H1", None, "", "none"))

    def test_prior_only_negation_survives_other_comparison_words(self):
        """换对照词（去年同期/上一年同期/上一期）结论一致，不是对某个词特判。"""
        for word in ("去年同期", "上一年同期", "上一期"):
            span = f"一期项目2026年上半年报告披露：{word}未实现收入。"
            with self.subTest(word=word):
                self.assertEqual(self._status(span, "2026H1", None, "", "none"),
                                 "unresolved")
                self.assertIn(word, self._reason(span, "2026H1", None, "", "none"))

    def test_amount_and_no_amount_share_one_binding_rule(self):
        """有金额与无金额的候选受同一约束：都不能落到本期。"""
        for value, unit in ((None, ""), (1200, "万元"), (0, "万元")):
            with self.subTest(value=value):
                self.assertEqual(self._status(PRIOR_ONLY, "2026H1", value, unit),
                                 "unresolved", "对照期断言不能作为本期证据")
        for value, unit in ((None, ""), (0, "万元"), (1200, "万元")):
            with self.subTest(value=value, assertion="none"):
                self.assertEqual(
                    self._status(PRIOR_ONLY_NEG, "2026H1", value, unit, "none"),
                    "unresolved", "对照期否定也不能作为本期为零的证据")


# ---------------------------------------------------------------------------
# 二、本期与对照期都有独立表述时，分别归属
# ---------------------------------------------------------------------------
class TestBothPeriodsKeepTheirOwnFacts(_IncomeCase):
    """顺序、括号、分句只是语序，归属不能串。"""

    def test_parenthesised_comparison(self):
        self.assertEqual(self._status(BOTH, "2026H1", 1500, "万元"), "accepted")
        self.assertEqual(self._status(BOTH, "2026H1", 1200, "万元"), "unresolved")

    def test_comparison_written_first(self):
        span = "一期项目上年同期实现收入1200万元，2026年上半年实现收入1500万元。"
        self.assertEqual(self._status(span, "2026H1", 1500, "万元"), "accepted")
        self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "unresolved")

    def test_clause_split_with_semicolon(self):
        span = "一期项目2026年上半年已实现收入1500万元；上年同期实现收入1200万元。"
        self.assertEqual(self._status(span, "2026H1", 1500, "万元"), "accepted")
        self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "unresolved")

    def test_current_amount_left_empty_next_to_comparison(self):
        """本期金额留空、对照期有金额：本期这条断言仍然在，对照金额仍不可用。"""
        self.assertEqual(self._status(CURRENT_EMPTY, "2026H1", None, ""), "accepted")
        self.assertEqual(self._status(CURRENT_EMPTY, "2026H1", 1200, "万元"),
                         "unresolved")

    def test_comparison_first_with_current_amount_left_empty(self):
        span = "一期项目上年同期实现收入1200万元（2026年上半年已实现收入）。"
        self.assertEqual(self._status(span, "2026H1", None, ""), "accepted")
        self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "unresolved")


# ---------------------------------------------------------------------------
# 三、本期明确的无金额断言继续通过
# ---------------------------------------------------------------------------
class TestCurrentEmptyAssertionStillPasses(_IncomeCase):
    """不能为了挡住对照期回填，就把本期无金额的断言一起拒掉。"""

    def test_current_empty_realized(self):
        for span in (CURRENT_EMPTY, "一期项目2026年上半年已实现收入。"):
            with self.subTest(span=span):
                self.assertEqual(self._status(span, "2026H1", None, ""), "accepted")

    def test_current_empty_negation(self):
        for span in (CURRENT_ZERO, "一期项目2026年上半年未实现收入。"):
            with self.subTest(span=span):
                self.assertEqual(self._status(span, "2026H1", None, "", "none"),
                                 "accepted")
                self.assertEqual(self._status(span, "2026H1", 0, "万元", "none"),
                                 "accepted")

    def test_current_empty_realized_does_not_become_zero(self):
        self.assertEqual(self._status(CURRENT_EMPTY, "2026H1", None, "", "none"),
                         "unresolved", "已实现收入（金额未披露）不是收入为零")

    def test_aggregate_amounts_still_block_the_empty_channel(self):
        """合计/累计无法归期时，无金额通道也不能放行。"""
        span = "一期项目2025年上半年及2026年上半年合计实现收入1500万元。"
        self.assertEqual(self._status(span, "2026H1", None, ""), "unresolved")


# ---------------------------------------------------------------------------
# 四、决策层：错误候选不制造伪冲突，真冲突保留
# ---------------------------------------------------------------------------
class TestDecisionAttribution(_IncomeCase):
    def test_prior_only_empty_candidate_does_not_poison_decision(self):
        wrong = self._fact(PRIOR_ONLY, "2026H1", None, "", name="wrong")
        right = self._fact(BOTH, "2026H1", 1500, "万元", name="right")
        self.assertEqual(wrong.verification_status.value, "unresolved")
        self.assertEqual(right.verification_status.value, "accepted")
        decision = decide(self._watch(), [wrong, right])
        self.assertEqual(decision.state.value, "matched")
        self.assertIn("1,500", decision.reason)

    def test_prior_only_negation_candidate_does_not_poison_decision(self):
        wrong = self._fact(PRIOR_ONLY_NEG, "2026H1", None, "", "none", name="wrong")
        right = self._fact(BOTH, "2026H1", 1500, "万元", name="right")
        self.assertEqual(wrong.verification_status.value, "unresolved")
        decision = decide(self._watch(), [wrong, right])
        self.assertEqual(decision.state.value, "matched")
        self.assertNotIn("冲突", decision.reason or "")

    def test_verified_current_zero_yields_not_matched(self):
        wrong = self._fact(PRIOR_ONLY, "2026H1", 1200, "万元", name="wrong")
        zero = self._fact(CURRENT_ZERO, "2026H1", None, "", "none", name="zero")
        self.assertEqual(zero.verification_status.value, "accepted")
        decision = decide(self._watch(), [wrong, zero])
        self.assertEqual(decision.state.value, "not_matched",
                         "本期明确未实现收入：条件不满足，不是「需先核实」")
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


# ---------------------------------------------------------------------------
# 五、既有能力不回退（等价换算、后置限定、多项目隔离）
# ---------------------------------------------------------------------------
class TestExistingBehaviourUnchanged(_IncomeCase):
    def test_equivalent_unit_conversion_with_comparison_present(self):
        span = "一期项目2026年上半年已实现收入0.12亿元（上年同期为1200万元）。"
        self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "accepted")
        self.assertEqual(self._status(span, "2026H1", 1200, "万元", "realized"),
                         "accepted")

    def test_trailing_comparison_qualifier_still_excluded(self):
        span = "一期项目2026年上半年实现收入1200万元（1000万元为上年同期收入）。"
        self.assertEqual(self._status(span, "2026H1", 1200, "万元"), "accepted")
        self.assertEqual(self._status(span, "2026H1", 1000, "万元"), "unresolved")

    def test_other_project_amount_is_not_accepted(self):
        span = ("一期项目2026年上半年已实现收入（上年同期为1200万元），"
                "二期项目2026年上半年已实现收入800万元。")
        self.assertEqual(self._status(span, "2026H1", None, ""), "accepted")
        self.assertEqual(self._status(span, "2026H1", 800, "万元"), "unresolved")


if __name__ == "__main__":
    unittest.main()
