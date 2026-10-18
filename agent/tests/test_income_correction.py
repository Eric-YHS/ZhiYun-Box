"""Correction edges prove a directed, same-scope economic change, not keywords."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zhiyunbox.models import Evidence, Fact, Watch, WatchCondition
from zhiyunbox.quote_location import locate_quote
from zhiyunbox.rules import (build_fingerprint, decide, is_correction, materialize_event,
                            reconcile_income_facts, sentence_containing,
                            verify_candidate_fact)
from zhiyunbox.status import _locate
from zhiyunbox.storage import Store


class TestIncomeCorrection(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zyb-income-correction-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "isolated.db")
        self.addCleanup(self.store.close)
        self.watch = Watch(watch_id="w", owner_id="isolated", company_id="c", project_id="p",
                           project_name="一期项目", condition=WatchCondition(mode="income_evidence"))
        self.store.save_watch(self.watch)

    def fact(self, fid, value, unit="万元", *, text=None, period="2026H1", **fields):
        return Fact(fact_id=fid, evidence_id=fid, owner_id=self.watch.owner_id,
                    watch_id=self.watch.watch_id, company_id="c", project_id="p",
                    event_type="project_income", effective_period=period,
                    income_assertion="realized", value=value, unit=unit,
                    source_span=text or f"一期项目2026年上半年已实现收入{value}{unit}。", **fields)

    def add(self, fact, date, content=None):
        ev = Evidence(evidence_id=fact.evidence_id, owner_id=self.watch.owner_id,
                      watch_id=self.watch.watch_id, doc_id=fact.evidence_id,
                      published_at=date, content=content or fact.source_span)
        verify_candidate_fact(fact, ev, self.watch)
        self.assertEqual(fact.verification_status.value, "accepted", fact.note)
        self.store.save_evidence(ev)
        self.store.save_fact(fact)
        materialize_event(self.store, fact, ev)
        return ev

    def decision(self):
        return decide(self.watch, self.store.list_current_facts(self.watch.owner_id, self.watch.watch_id))

    def test_pdf_normalized_positions_and_split_marker(self):
        quote = "一期项目2026年上半年收入由1200万元更正为900万元。"
        raw = quote.replace("收入", "收 入").replace("更正", "更\n正").replace("万元", "万\n元")
        content = "无关更正地址。" + " \n\t" * 80 + "[[page 2]]\n" + raw + "二期项目仍在建设。"
        location = locate_quote(content, quote)
        self.assertEqual(content[location.start:location.end], raw)
        presented = _locate(content, quote)
        self.assertEqual(presented["start"], location.start)
        self.assertEqual(presented["end"], location.end)
        self.assertEqual(presented["page_start"], 2)
        self.assertNotIn("无关", sentence_containing(content, quote))
        self.add(self.fact("old", 1200), "2026-08-01")
        self.add(self.fact("new", 900, text=quote), "2026-09-01", content)
        self.assertEqual(self.store.get_fact("new").contradicts_fact_ids, ["old"])
        self.assertEqual(self.decision().matched_fact_ids, ["new"])

    def test_duplicate_quote_cannot_borrow_either_context(self):
        span = "收入由1200万元更正为900万元"
        content = "一期项目2026年上半年" + span + "。二期项目2026年上半年" + span + "。"
        self.assertFalse(locate_quote(content, span).unique)
        self.assertEqual(sentence_containing(content, span), "")
        self.assertIsNone(is_correction(self.fact("new", 900, text=span), [self.fact("old", 1200)],
                                        Evidence(evidence_id="e", content=content), self.watch))

    def test_complete_quote_repeated_with_identical_scope_is_usable(self):
        text = "一期项目2026年上半年收入由1200万元更正为900万元。"
        self.add(self.fact("old", 1200), "2026-08-01")
        self.add(self.fact("new", 900, text=text), "2026-09-01", text + text.replace("更正", "更\n正"))
        self.assertEqual(self.store.get_fact("new").contradicts_fact_ids, ["old"])
        self.assertEqual(self.decision().matched_fact_ids, ["new"])

    def test_accepted_financial_paraphrases_remain_usable(self):
        for index, phrase in enumerate(("从1200万元更正为900万元", "由原披露的1200万元更正为900万元")):
            with self.subTest(phrase=phrase):
                year = str(2024 + index)
                old = self.fact(f"old-{index}", 1200, period=year,
                                text=f"一期项目{year}年已实现收入1200万元。")
                new = self.fact(f"new-{index}", 900, period=year,
                                text=f"一期项目{year}年收入{phrase}。")
                self.add(old, "2026-08-01")
                self.add(new, "2026-09-01")
                self.assertEqual(self.store.get_fact(new.fact_id).contradicts_fact_ids, [old.fact_id])

    def test_foreign_scopes_do_not_resolve_current_conflict(self):
        target = "一期项目2026年上半年已实现收入900万元"
        suffixes = ["，二期项目2026年上半年收入由1200万元更正为900万元。",
                    "，净利润由1200万元更正为900万元。",
                    "，2025年上半年收入由1200万元更正为900万元。"]
        for index, suffix in enumerate(suffixes):
            with self.subTest(suffix=suffix):
                # Separate events/DBs are not needed: all unmatched 900 facts
                # remain opposed to 1200; none may write an old→new edge.
                if index == 0:
                    self.add(self.fact("old", 1200), "2026-08-01")
                new = self.fact(f"new-{index}", 900, text=target)
                self.add(new, "2026-09-01", target + suffix)
                self.assertEqual(self.store.get_fact(new.fact_id).contradicts_fact_ids, [])
                self.assertEqual(self.decision().state.value, "unresolved")

    def test_reverse_direction_and_fact_company_are_checked(self):
        text = "一期项目2026年上半年收入由900万元更正为1200万元。"
        ev = Evidence(evidence_id="e", content=text)
        self.assertIsNone(is_correction(self.fact("new", 900, text=text), [self.fact("old", 1200)], ev, self.watch))
        old = self.fact("old", 900).model_copy(update={"company_id": "different"})
        self.assertIsNone(is_correction(self.fact("new", 1200, text=text), [old], ev, self.watch))

    def test_unit_changes_work_in_both_arrival_orders(self):
        cases = [(1200, "万元", 900, "万元"), (0.12, "亿元", 0.09, "亿元"),
                 (1200, "万元", 1200, "元")]
        for index, (a, au, b, bu) in enumerate(cases):
            for reverse in (False, True):
                with self.subTest(unit=bu, reverse=reverse):
                    # A distinct period isolates each case while retaining real
                    # materialization and current-fact reconciliation.
                    year = 2020 + index * 2 + int(reverse)
                    old = self.fact(f"old-{year}", a, au, period=str(year),
                                    text=f"一期项目{year}年已实现收入{a}{au}。")
                    new = self.fact(f"new-{year}", b, bu, period=str(year),
                                    text=f"一期项目{year}年收入由{a}{au}更正为{b}{bu}。")
                    entries = [(old, "2026-08-01"), (new, "2026-09-01")]
                    for fact, date in entries[::-1] if reverse else entries:
                        self.add(fact, date)
                    reconcile_income_facts(self.store, self.watch)
                    self.assertEqual(self.store.get_fact(new.fact_id).contradicts_fact_ids, [old.fact_id])

    def test_equal_economic_value_has_no_revision_edge(self):
        self.add(self.fact("old", 1200), "2026-08-01")
        self.add(self.fact("new", 0.12, "亿元", text="一期项目2026年上半年收入由1200万元更正为0.12亿元。"), "2026-09-01")
        reconcile_income_facts(self.store, self.watch)
        self.assertEqual(self.store.get_fact("new").contradicts_fact_ids, [])
        self.assertEqual(self.decision().state.value, "matched")
        self.assertEqual(self.store.find_event(build_fingerprint(self.store.get_fact("new")),
                                              owner_id=self.watch.owner_id, watch_id=self.watch.watch_id).event_revision, 1)

    def test_unknown_unit_and_empty_number_cannot_prove_edge(self):
        text = "一期项目2026年上半年收入由1200万元更正为900万元。"
        ev = Evidence(evidence_id="e", content=text)
        for unit, value in (("", 900), ("美元", 900), ("万元", None)):
            with self.subTest(unit=unit):
                self.assertIsNone(is_correction(self.fact("new", value, unit, text=text),
                                                [self.fact("old", 1200)], ev, self.watch))

    def test_large_amount_does_not_allow_wrong_candidate_five_yuan_away(self):
        text = "一期项目2026年上半年已实现收入1000000万元。"
        wrong = self.fact("wrong", 999999.9995, text=text)
        verify_candidate_fact(wrong, Evidence(evidence_id="wrong", content=text), self.watch)
        self.assertEqual(wrong.verification_status.value, "unresolved")

    def test_large_amount_real_five_yuan_correction_is_materialized(self):
        self.add(self.fact("new", 999999.9995,
                           text="一期项目2026年上半年收入由1000000万元更正为999999.9995万元。"), "2026-09-01")
        self.add(self.fact("old", 1000000), "2026-08-01")
        reconcile_income_facts(self.store, self.watch)
        self.assertEqual(self.store.get_fact("new").contradicts_fact_ids, ["old"])
        self.assertEqual(self.decision().matched_fact_ids, ["new"])

    def test_explicit_one_cent_correction_is_not_rounded_away(self):
        self.add(self.fact("old", 1000000), "2026-08-01")
        text = "一期项目2026年上半年收入由1000000万元更正为9999999999.99元。"
        self.add(self.fact("new", 9999999999.99, "元", text=text), "2026-09-01")
        self.assertEqual(self.store.get_fact("new").contradicts_fact_ids, ["old"])
        self.assertEqual(self.decision().matched_fact_ids, ["new"])

    def test_none_assertion_rejects_same_nonzero_money_in_every_unit(self):
        text = "一期项目2026年上半年未实现收入。"
        for value, unit in ((0.01, "元"), (1e-6, "万元"), (1e-10, "亿元"), (1e-9, "亿元")):
            with self.subTest(value=value, unit=unit):
                fact = self.fact("not-zero", value, unit, text=text).model_copy(update={"income_assertion": "none"})
                verify_candidate_fact(fact, Evidence(evidence_id="e", content=text), self.watch)
                self.assertEqual(fact.verification_status.value, "unresolved")
                self.assertEqual(decide(self.watch, [fact]).state.value, "unresolved")

    def test_true_zero_and_undisclosed_value_keep_their_none_semantics(self):
        text = "一期项目2026年上半年未实现收入。"
        for value, unit in ((0, "元"), (0, "万元"), (0, "亿元"), (None, "")):
            with self.subTest(value=value, unit=unit):
                fact = self.fact("zero", value, unit, text=text).model_copy(update={"income_assertion": "none"})
                verify_candidate_fact(fact, Evidence(evidence_id="e", content=text), self.watch)
                self.assertEqual(fact.verification_status.value, "accepted", fact.note)
                self.assertEqual(decide(self.watch, [fact]).state.value, "not_matched")

    def test_float_conversion_noise_is_accepted_but_real_subcent_difference_is_conflict(self):
        equal_text = "一期项目2026年上半年已实现收入3000万元。"
        self.add(self.fact("converted", 0.1 + 0.2, "亿元", text=equal_text), "2026-08-01")
        self.add(self.fact("exact", 3000, text=equal_text), "2026-08-02")
        self.assertEqual(self.decision().state.value, "matched")
        # 0.005 yuan was formerly hidden by round(..., 6) in the decision path.
        text = "一期项目2026年上半年已实现收入3000.0000005万元。"
        self.add(self.fact("different", 3000.0000005, text=text), "2026-08-03")
        self.assertEqual(self.decision().state.value, "unresolved")

    def test_unreferenced_old_amount_survives_reconciliation(self):
        self.add(self.fact("new", 900, text="一期项目2026年上半年收入由1200万元更正为900万元。"), "2026-09-01")
        self.add(self.fact("old", 1200), "2026-08-01")
        self.add(self.fact("independent", 1300), "2026-08-02")
        reconcile_income_facts(self.store, self.watch)
        self.assertEqual(self.store.get_fact("new").contradicts_fact_ids, ["old"])
        self.assertEqual(self.decision().state.value, "unresolved")
        self.assertIn("independent", self.decision().conflict_fact_ids)

    def test_three_step_chain_is_rebuilt_per_edge_and_idempotent(self):
        entries = [(self.fact("final", 800, text="一期项目2026年上半年收入由900万元更正为800万元。"), "2026-10-01"),
                   (self.fact("original", 1200), "2026-08-01"),
                   (self.fact("middle", 900, text="一期项目2026年上半年收入由1200万元更正为900万元。"), "2026-09-01")]
        for fact, date in entries:
            self.add(fact, date)
        reconcile_income_facts(self.store, self.watch)
        self.assertEqual(self.store.get_fact("final").contradicts_fact_ids, ["middle"])
        self.assertEqual(self.store.get_fact("middle").contradicts_fact_ids, ["original"])
        self.assertEqual(self.decision().matched_fact_ids, ["final"])
        from zhiyunbox.rules import build_fingerprint
        before = self.store.find_event(build_fingerprint(entries[0][0]),
                                       owner_id=self.watch.owner_id, watch_id=self.watch.watch_id).model_dump()
        self.assertEqual(reconcile_income_facts(self.store, self.watch), [])
        self.assertEqual(self.store.find_event(build_fingerprint(entries[0][0]),
                                              owner_id=self.watch.owner_id, watch_id=self.watch.watch_id).model_dump(), before)
        self.assertEqual(len(self.store.list_facts(self.watch.owner_id, watch_id=self.watch.watch_id)), 3)

    def test_another_copy_of_old_value_does_not_create_another_revision(self):
        self.add(self.fact("old", 1200), "2026-08-01")
        new = self.fact("new", 900, text="一期项目2026年上半年收入由1200万元更正为900万元。")
        self.add(new, "2026-09-01")
        self.add(self.fact("old-copy", 1200), "2026-08-02")
        reconcile_income_facts(self.store, self.watch)
        self.assertEqual(set(self.store.get_fact("new").contradicts_fact_ids), {"old", "old-copy"})
        self.assertEqual(self.store.find_event(build_fingerprint(new),
                                              owner_id=self.watch.owner_id, watch_id=self.watch.watch_id).event_revision, 2)

    def test_same_document_revision_still_works_without_publication_dates(self):
        old = self.fact("old", 1200)
        old_ev = self.add(old, "")
        new = self.fact("new", 900)
        ev = Evidence(evidence_id="new", owner_id=self.watch.owner_id, watch_id=self.watch.watch_id,
                      doc_id=old_ev.doc_id, source_id=old_ev.source_id, content=new.source_span,
                      supersedes_evidence_id=old_ev.evidence_id)
        verify_candidate_fact(new, ev, self.watch)
        self.assertEqual(new.verification_status.value, "accepted")
        self.store.save_evidence(ev)
        self.store.save_fact(new)
        materialize_event(self.store, new, ev)
        self.assertEqual(self.store.get_fact("new").contradicts_fact_ids, ["old"])
        self.assertEqual(self.store.get_evidence("new").supersedes_evidence_id, "old")
        self.assertEqual(self.decision().matched_fact_ids, ["new"])
        self.assertEqual(len(self.store.list_evidence(self.watch.owner_id, self.watch.watch_id)), 2)

    def test_unknown_or_same_disclosure_date_cannot_guess_order(self):
        for index, dates in enumerate((("", ""), ("2026-09-01", "2026-09-01"), ("invalid", "zzzz"))):
            with self.subTest(dates=dates):
                year = str(2024 + index)
                old = self.fact(f"old-{index}", 1200, period=year,
                                text=f"一期项目{year}年已实现收入1200万元。")
                new = self.fact(f"new-{index}", 900, period=year,
                                text=f"一期项目{year}年收入由1200万元更正为900万元。")
                self.add(new, dates[1])
                self.add(old, dates[0])
                reconcile_income_facts(self.store, self.watch)
                self.assertEqual(self.store.get_fact(new.fact_id).contradicts_fact_ids, [])


if __name__ == "__main__":
    unittest.main()
