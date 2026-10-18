"""Income period scope across clauses, sentence boundaries and project switches."""
import unittest

from zhiyunbox.models import Evidence, Fact, Watch, WatchCondition
from zhiyunbox.rules import decide, verify_candidate_fact


class TestIncomePeriodScope(unittest.TestCase):
    def fact(self, text, assertion="realized", value=None, period="2026H1", name="f"):
        watch = Watch(watch_id="w", owner_id="u", company_id="c", project_id="p",
                      project_name="一期项目", condition=WatchCondition(mode="income_evidence"))
        fact = Fact(fact_id=name, company_id="c", project_id="p", event_type="project_income",
                    income_assertion=assertion, effective_period=period, value=value,
                    unit="万元" if value is not None else "", source_span=text)
        verify_candidate_fact(fact, Evidence(evidence_id="e", content=text), watch)
        return watch, fact

    def status(self, text, **kwargs):
        return self.fact(text, **kwargs)[1].verification_status.value

    def test_comparison_adverb_scopes_following_clause(self):
        for marker in ("上年同期", "去年同期", "上期"):
            for comma in ("，", ","):
                text = f"一期项目2026年上半年报告披露：{marker}{comma}已实现收入1200万元。"
                for value in (None, 1200):
                    with self.subTest(text=text, value=value):
                        self.assertEqual(self.status(text, value=value), "unresolved")

    def test_negative_and_zero_cannot_borrow_report_period(self):
        for wording in ("未实现收入", "收入为零", "实现收入0万元"):
            text = f"一期项目2026年上半年报告披露：上年同期，{wording}。"
            for value in (None, 0):
                with self.subTest(wording=wording, value=value):
                    self.assertEqual(self.status(text, assertion="none", value=value), "unresolved")

    def test_original_order_survives_repeated_project_name(self):
        text = "一期项目2026年上半年报告披露，上年同期，一期项目已实现收入1200万元。"
        self.assertEqual(self.status(text, value=1200), "unresolved")

    def test_explicit_new_period_overrides_comparison(self):
        text = "一期项目上年同期，未实现收入；2026年上半年已实现收入1500万元。"
        self.assertEqual(self.status(text, value=1500), "accepted")
        self.assertEqual(self.status(text, assertion="none"), "unresolved")

    def test_explicit_period_adverb_can_be_in_a_separate_clause(self):
        text = "2026年上半年，一期项目已实现收入1500万元。"
        self.assertEqual(self.status(text, value=1500), "accepted")

    def test_parenthesised_comparison_does_not_capture_later_current_fact(self):
        text = "一期项目2026年上半年已实现收入（上年同期，未实现收入），已实现收入1500万元。"
        self.assertEqual(self.status(text, value=1500), "accepted")
        self.assertEqual(self.status(text, assertion="none"), "unresolved")

    def test_sentence_ends_comparison_scope(self):
        text = "一期项目上年同期，未实现收入。2026年上半年，一期项目已实现收入1500万元。"
        self.assertEqual(self.status(text, value=1500), "accepted")

    def test_new_sentence_without_fact_period_does_not_borrow_prior_sentence(self):
        text = "一期项目2026年上半年已实现收入1200万元。该项目未实现收入。"
        self.assertEqual(self.status(text, assertion="none"), "unresolved")

    def test_other_project_cannot_provide_current_period(self):
        text = "一期项目上年同期，未实现收入；二期项目2026年上半年已实现收入800万元。"
        self.assertEqual(self.status(text, value=800), "unresolved")
        self.assertEqual(self.status(text, assertion="none"), "unresolved")

    def test_switching_back_to_project_requires_its_own_period(self):
        text = "一期项目上年同期未实现收入，二期项目2026年上半年已实现收入800万元，一期项目已实现收入。"
        self.assertEqual(self.status(text), "unresolved")

    def test_actual_current_empty_statements_still_work(self):
        for assertion, verb in (("realized", "已实现"), ("none", "未实现")):
            text = f"一期项目2026年上半年{verb}收入（上年同期为1200万元）。"
            self.assertEqual(self.status(text, assertion=assertion), "accepted")

    def test_wrong_candidate_does_not_create_conflict(self):
        wrong_text = "一期项目2026年上半年报告披露：上年同期，未实现收入。"
        watch, wrong = self.fact(wrong_text, assertion="none", name="wrong")
        _, right = self.fact("一期项目2026年上半年已实现收入1500万元。", value=1500, name="right")
        self.assertEqual(wrong.verification_status.value, "unresolved")
        result = decide(watch, [wrong, right])
        self.assertEqual(result.state.value, "matched")
        self.assertIn("1,500", result.reason)


if __name__ == "__main__":
    unittest.main()
