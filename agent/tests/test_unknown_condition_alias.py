"""Same original threshold aliases merge; independent unknown demands stay explicit.

Real draft/watch persistence and authorization, no API or financial check substitution claim.
"""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
from test_business_rules import fresh_ctx
from zhiyunbox.models import UnknownCondition, WatchCondition, WatchDraft
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.understand import merge_unknown_conditions

TEXT = '帮我盯住华曦新材料的一期项目，有项目收入超过1000万元时提醒我'
SPAN = '有项目收入超过1000万元时提醒我'
COMMAND = '删除项目收入超过1000万元'

def aliases(amount='1000', unit='万元'):
    short = f'超过{amount}{unit}'
    return [UnknownCondition(text=short, source_span=short, reason='金额阈值暂不支持'),
            UnknownCondition(text=f'项目收入{short}', source_span=f'有项目收入{short}时提醒我',
                             reason='金额阈值暂不支持')]

class UnknownAliasTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='zyb-unknown-alias-')
        self.addCleanup(self.temp.cleanup)
        self.ctx = fresh_ctx(self.temp.name, framework_mode='builtin')
        self.addCleanup(self.ctx.close)
        self.orch = Orchestrator(self.ctx)
        # We validate draft creation only; these calls perform no financial extraction/API.
        self.orch.executor.initial_check = lambda *a, **kw: {'status':'not_run'}
        self.orch.executor.wake = lambda *a, **kw: {'status':'not_run'}

    def legacy(self, extra=(), original=TEXT):
        draft = WatchDraft(draft_id='draft-legacy-alias', owner_id=self.ctx.owner_id,
            original_user_text=original, resolved_company_id='huaxi', resolved_project_id='huaxi-p1',
            resolved_company_name='华曦新材料', resolved_project_name='一期项目',
            condition=WatchCondition(mode='income_evidence', raw_text=SPAN, source_span=SPAN),
            unknown_conditions=aliases()+list(extra), status='needs_clarification',
            missing_required_fields=['unresolved_additional_condition'])
        self.ctx.store.save_draft(draft)
        return draft

    def test_actual_short_source_new_input_has_one_complete_constraint(self):
        class Candidate:
            def complete_json(self, *a, **kw):
                return {'intent':'create_watch', 'company_ref':'华曦新材料', 'project_ref':'一期项目',
                        'condition':{'mode':'income_evidence','source_span':SPAN},
                        'unknown':[aliases()[0].model_dump()]}
        self.ctx.model = Candidate()
        reply = self.orch.handle(TEXT)
        draft = self.ctx.store.get_draft(reply.data['draft_id'])
        self.assertEqual([(u.text,u.source_span) for u in draft.unknown_conditions],
                         [('项目收入超过1000万元', SPAN)])
        self.assertEqual(draft.next_question.count('超过1000万元'), 1)
        self.assertEqual(self.ctx.store.list_watches(self.ctx.owner_id), [])

    def test_heuristic_entry_also_deduplicates_actual_phrase(self):
        reply = self.orch.handle(TEXT)
        draft = self.ctx.store.get_draft(reply.data['draft_id'])
        self.assertEqual(len(draft.unknown_conditions), 1)
        self.assertEqual(draft.status.value, 'needs_clarification')

    def test_other_amounts_and_units_are_not_hardcoded(self):
        for amount, unit in [('2400.50','元'), ('0.26','亿元'), ('2500','万元')]:
            items = aliases(amount, unit)
            result = merge_unknown_conditions(items, source_text=items[1].source_span)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0].source_span, items[1].source_span)

    def test_no_source_context_does_not_guess_bare_metric(self):
        self.assertEqual(len(merge_unknown_conditions(aliases())), 2)

    def test_ambiguous_income_profit_bare_alias_stays_separate(self):
        profit = UnknownCondition(text='利润超过1000万元', source_span='利润超过1000万元')
        result = merge_unknown_conditions(aliases()+[profit], source_text=TEXT+'，利润超过1000万元也提醒我')
        self.assertEqual(len(result), 3)
        self.assertIn('超过1000万元', [u.text for u in result])

    def test_scope_negation_and_multiple_requirements_are_not_alias_proof(self):
        for source in ['一期项目收入超过1000万元，二期项目收入超过1000万元',
                       '2025年收入超过1000万元，2026年收入超过1000万元',
                       '不是项目收入超过1000万元时提醒我',
                       '项目收入超过1000万元且延期超过3个月时提醒我',
                       SPAN+'；'+SPAN]:
            with self.subTest(source=source):
                result = merge_unknown_conditions(aliases(), source_text=source)
                self.assertEqual(len(result), 2)

    def test_different_full_scope_sources_remain_distinct(self):
        for sources in [('一期项目收入超过1000万元','二期项目收入超过1000万元'),
                        ('收入超过1000万元','收入超过2000万元'),
                        ('收入超过1000万元','收入至少1000万元'),
                        ('收入超过1000万元','利润超过1000万元')]:
            items=[UnknownCondition(text=s,source_span=s) for s in sources]
            self.assertEqual(len(merge_unknown_conditions(items,source_text='，'.join(sources))),2)

    def test_legacy_one_exact_delete_creates_once_and_audits_both_original_aliases(self):
        draft = self.legacy()
        reply = self.orch.handle(COMMAND, draft_id=draft.draft_id)
        watch = self.ctx.store.get_watch(reply.data['watch_id'])
        saved = self.ctx.store.get_draft(draft.draft_id)
        self.assertEqual(saved.unknown_conditions, [])
        self.assertEqual(watch.unknown_conditions, [])
        self.assertEqual((watch.company_id,watch.project_id,watch.condition.mode.value),
                         ('huaxi','huaxi-p1','income_evidence'))
        self.assertNotIn('1000',watch.condition.raw_text+watch.condition.source_span)
        self.assertIn('超过1000万元',saved.clarification_answers[-1]['removed_unknown'])
        self.assertIn('项目收入超过1000万元',saved.clarification_answers[-1]['removed_unknown'])
        repeated=self.orch.handle(COMMAND,draft_id=draft.draft_id)
        self.assertEqual(repeated.data['watch_id'],watch.watch_id)
        self.assertEqual(len(self.ctx.store.list_watches(self.ctx.owner_id)),1)

    def test_legacy_removal_preserves_an_independent_requirement(self):
        delay=UnknownCondition(text='延期超过3个月',source_span='延期超过3个月也提醒我')
        draft=self.legacy([delay])
        reply=self.orch.handle(COMMAND,draft_id=draft.draft_id)
        saved=self.ctx.store.get_draft(draft.draft_id)
        self.assertNotIn('watch_id',reply.data)
        self.assertEqual([u.text for u in saved.unknown_conditions],[delay.text])
        self.assertNotIn('1000',saved.condition.raw_text+saved.condition.source_span)
        self.assertEqual(self.ctx.store.list_watches(self.ctx.owner_id),[])

    def test_legacy_ambiguous_bare_alias_is_not_removed_by_a_full_income_name(self):
        profit=UnknownCondition(text='利润超过1000万元',source_span='利润超过1000万元')
        draft=self.legacy([profit],original=TEXT+'，利润超过1000万元也提醒我')
        self.orch.handle(COMMAND,draft_id=draft.draft_id)
        saved=self.ctx.store.get_draft(draft.draft_id)
        self.assertEqual({u.text for u in saved.unknown_conditions},{'超过1000万元',profit.text})

    def test_invalid_removals_preserve_aliases_and_have_no_watch_side_effect(self):
        for command in ['不要'+COMMAND, COMMAND+'吗', '只是引用，'+COMMAND,
                        '“'+COMMAND+'”', '删除项目收入超过999万元']:
            with self.subTest(command=command):
                draft=self.legacy()
                self.orch.handle(command,draft_id=draft.draft_id)
                saved=self.ctx.store.get_draft(draft.draft_id)
                self.assertEqual(saved.unknown_conditions,draft.unknown_conditions)
                self.assertEqual(self.ctx.store.list_watches(self.ctx.owner_id),[])

    def test_removal_question_then_explicit_command_can_still_continue_legacy_draft(self):
        draft = self.legacy()
        self.orch.handle(COMMAND+'吗', draft_id=draft.draft_id)
        before = self.ctx.store.get_draft(draft.draft_id)
        self.assertEqual(before.unknown_conditions, draft.unknown_conditions)
        reply = self.orch.handle(COMMAND, draft_id=draft.draft_id)
        self.assertIn('watch_id', reply.data)
        self.assertEqual(self.ctx.store.get_draft(draft.draft_id).unknown_conditions, [])

    def test_bound_draft_repeating_condition_only_remains_one_removable_constraint(self):
        for repeat in (SPAN, '收入超过1000万元时提醒我'):
            with self.subTest(repeat=repeat):
                first = self.orch.handle(TEXT)
                did = first.data['draft_id']
                self.orch.handle(repeat, draft_id=did)
                draft = self.ctx.store.get_draft(did)
                self.assertEqual(len(draft.unknown_conditions), 1)
                reply = self.orch.handle(COMMAND, draft_id=did)
                self.assertIn('watch_id', reply.data)
                self.assertEqual(self.ctx.store.get_draft(did).unknown_conditions, [])

    def test_legacy_aliases_restatement_can_still_be_removed_once(self):
        draft = self.legacy()
        self.orch.handle(SPAN, draft_id=draft.draft_id)
        self.assertEqual(len(self.ctx.store.get_draft(draft.draft_id).unknown_conditions), 1)
        reply = self.orch.handle(COMMAND, draft_id=draft.draft_id)
        self.assertIn('watch_id', reply.data)

    def test_new_amount_is_retained_after_deleting_the_previous_requirement(self):
        first = self.orch.handle(TEXT)
        did = first.data['draft_id']
        self.orch.handle('有项目收入超过2000万元时提醒我', draft_id=did)
        self.assertEqual(len(self.ctx.store.get_draft(did).unknown_conditions), 2)
        reply = self.orch.handle(COMMAND, draft_id=did)
        draft = self.ctx.store.get_draft(did)
        self.assertNotIn('watch_id', reply.data)
        self.assertEqual([u.text for u in draft.unknown_conditions], ['项目收入超过2000万元'])

    def test_later_profit_bare_cannot_borrow_earlier_income_scope(self):
        profit = UnknownCondition(text='项目利润超过1000万元', source_span='有项目利润超过1000万元时提醒我')
        result = merge_unknown_conditions(aliases()+[profit], source_turns=[SPAN,profit.source_span])
        self.assertEqual(len(result), 3)
        self.assertIn('超过1000万元',[u.text for u in result])

    def test_same_amount_different_periods_or_projects_do_not_merge_across_turns(self):
        for turns in [('2025年收入超过1000万元时提醒我','2026年收入超过1000万元时提醒我'),
                      ('一期项目收入超过1000万元时提醒我','二期项目收入超过1000万元时提醒我')]:
            with self.subTest(turns=turns):
                narrow = [UnknownCondition(text='收入超过1000万元',source_span='收入超过1000万元') for _ in turns]
                self.assertEqual(len(merge_unknown_conditions(narrow,source_turns=turns)), 2)

    def test_real_wide_source_span_merges_by_original_position(self):
        for source in (TEXT, TEXT[TEXT.index('一期项目'):]):
            for candidate in ('超过1000万元','项目收入超过1000万元'):
                with self.subTest(source=source,candidate=candidate):
                    items = [UnknownCondition(text=candidate,source_span=source),aliases()[1]]
                    merged = merge_unknown_conditions(items,source_text=TEXT)
                    self.assertEqual([(u.text,u.source_span) for u in merged],
                                     [('项目收入超过1000万元',SPAN)])

    def test_legacy_wide_source_then_restatement_and_delete_can_continue(self):
        draft = self.legacy()
        draft.unknown_conditions[0].source_span = TEXT
        self.ctx.store.save_draft(draft)
        self.orch.handle(SPAN,draft_id=draft.draft_id)
        self.assertEqual(len(self.ctx.store.get_draft(draft.draft_id).unknown_conditions),1)
        reply=self.orch.handle(COMMAND,draft_id=draft.draft_id)
        self.assertIn('watch_id',reply.data)
        self.assertEqual(self.ctx.store.get_draft(draft.draft_id).unknown_conditions,[])

    def test_wide_source_must_be_real_and_unambiguous(self):
        for context, source in [
            (TEXT, '伪造出处：'+TEXT),
            (TEXT+'，利润超过1000万元也提醒我', TEXT+'，利润超过1000万元也提醒我'),
            ('一期项目收入超过1000万元，二期项目收入超过2000万元',
             '一期项目收入超过1000万元，二期项目收入超过2000万元'),
            ('2025年收入超过1000万元，2026年收入超过2000万元',
             '2025年收入超过1000万元，2026年收入超过2000万元'),
            (TEXT+'，利润超过1000万元也提醒我','利润超过1000万元也提醒我'),
        ]:
            with self.subTest(source=source):
                wide = UnknownCondition(text='超过1000万元',source_span=source)
                result=merge_unknown_conditions([wide,aliases()[1]],source_text=context)
                self.assertEqual(len(result),2)
                self.assertIn(wide,result)

    def test_missing_context_cannot_authorize_a_wide_source_alias(self):
        wide=UnknownCondition(text='超过1000万元',source_span=TEXT)
        self.assertEqual(len(merge_unknown_conditions([wide,aliases()[1]])),2)

if __name__ == '__main__':
    unittest.main()
