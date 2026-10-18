"""Reported speakers retain scope across commas; explicit self-return is local.

No API: controlled understanding candidates with real Draft/Watch/Event/local
memory and normal no-material initial check. No seeded financial Fact.
"""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'tests')]
from test_business_rules import fresh_ctx
from test_coverage_and_authorization import LocalSource
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.understand import heuristic_understanding, validate_user_condition
from zhiyunbox.models import UnderstandingResult
import tempfile

BASE='帮我关注华曦新材料的一期项目，正式投产时提醒我。'
EFFICIENCY='我关心它的生产效率提升'
CASHFLOW='我在意它的现金流改善'


class ReportedReasonScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='zyb-reported-reason-');self.addCleanup(self.temp.cleanup)
        self.ctx=fresh_ctx(self.temp.name,framework_mode='builtin',model_profile='')
        self.addCleanup(self.ctx.close);self.ctx.source=LocalSource([])

    def create(self,tail,reason=EFFICIENCY):
        text=BASE+tail
        payload=dict(intent='create_watch',company_ref='华曦新材料',project_ref='一期项目',
                     reason=reason,reason_source_span=reason,
                     condition=dict(mode='production',raw_text='正式投产时提醒我',source_span='正式投产时提醒我'))
        with patch.object(self.ctx.model,'complete_json',return_value=payload):
            reply=Orchestrator(self.ctx).handle(text)
        watch=self.ctx.store.get_watch(reply.data['watch_id']);draft=self.ctx.store.get_draft(reply.data['draft_id'])
        self.assertEqual(watch.reason_original,watch.reason_current)
        self.assertEqual(draft.reason,watch.reason_current)
        self.assertEqual(watch.condition.mode.value,'production')
        self.assertEqual(watch.unknown_conditions,[])
        events=[json.loads(r[0]) for r in self.ctx.store.conn.execute('SELECT data FROM business_event')]
        self.assertTrue(any(e['object_id']==watch.watch_id and e['confirmed_fields']['reason']==watch.reason_current for e in events))
        memories=[p for p in self.ctx.store.list_projections(self.ctx.owner_id,watch.watch_id) if p.kind=='reason']
        self.assertEqual([p.reason_snapshot for p in memories],[watch.reason_current] if watch.reason_current else [])
        return watch

    def test_shared_reporter_frames_do_not_turn_commas_into_user_preference(self):
        for frame in ('有人说','有人认为','有位用户说','有一位用户表示','他说','转述：有人说','据他转述'):
            with self.subTest(frame=frame):
                watch=self.create(frame+'，'+EFFICIENCY+'。')
                self.assertEqual((watch.reason_current,watch.reason_source),('',''))

    def test_reported_scope_also_protects_existing_cause_relations(self):
        for tail in ('有人说，因为看好新增产能。','有人表示，由于我需要评估产能，我想持续关注这个项目。'):
            with self.subTest(tail=tail):
                self.assertEqual(self.create(tail,reason='因为看好新增产能').reason_current,'')

    def test_explicit_return_to_self_ends_report_without_borrowing_it(self):
        for ending in ('。以上是转述。'+CASHFLOW,'，但'+CASHFLOW,'，而'+CASHFLOW,
                       '，至于我，'+CASHFLOW,'，我自己在意它的现金流改善'):
            with self.subTest(ending=ending):
                watch=self.create('有人说，'+EFFICIENCY+ending+'。',reason='')
                self.assertIn('现金流改善',watch.reason_current)
                self.assertNotIn('生产效率',watch.reason_current)
                self.assertIn(watch.reason_source,BASE+'有人说，'+EFFICIENCY+ending+'。')

    def test_closed_report_and_direct_self_assertion_are_not_globally_denied(self):
        for prefix in ('','有人说过这个项目。','“转述”是文章标题，','这不是转述，','我没有引用他人，'):
            with self.subTest(prefix=prefix):
                self.assertEqual(self.create(prefix+EFFICIENCY+'。').reason_current,EFFICIENCY)

    def test_reporter_word_inside_attention_object_does_not_erase_reason(self):
        text=BASE+'我关心被转述的技术风险。'
        self.assertEqual(heuristic_understanding(text)['reason'],'我关心被转述的技术风险')

    def test_contrast_without_explicit_self_does_not_end_speaker_scope(self):
        reported='有人说，我关心它的效率，但担心回款风险。'
        self.assertEqual(self.create(reported,reason='担心回款风险').reason_current,'')
        explicit='有人说，我关心它的效率，但我担心回款风险。'
        self.assertEqual(self.create(explicit,reason='').reason_current,'担心回款风险')

    def test_semicolons_do_not_supply_a_missing_user_subject(self):
        for separator in ('；',';'):
            with self.subTest(separator=separator):
                reported='有人说，我关心效率提升'+separator+'但担心现金流恶化。'
                self.assertEqual(self.create(reported,reason='担心现金流恶化').reason_current,'')
                explicit='有人说，我关心效率提升'+separator+'但我担心现金流恶化。'
                self.assertEqual(self.create(explicit,reason='').reason_current,'担心现金流恶化')
        sentence='有人说，我关心效率提升。但我担心现金流恶化。'
        self.assertEqual(self.create(sentence,reason='').reason_current,'担心现金流恶化')

    def test_false_candidate_cannot_fallback_to_reported_quoted_or_denied_relation(self):
        for phrase in ('有人说，'+EFFICIENCY,'“'+EFFICIENCY+'”','并非'+EFFICIENCY):
            with self.subTest(phrase=phrase):
                checked=validate_user_condition(UnderstandingResult(reason='伪造理由',reason_source_span='伪造出处'),BASE+phrase)
                self.assertEqual((checked.reason,checked.reason_source_span),('',''))
        checked=validate_user_condition(UnderstandingResult(reason='伪造理由',reason_source_span='伪造出处'),BASE+EFFICIENCY)
        self.assertEqual((checked.reason,checked.reason_source_span),(EFFICIENCY,EFFICIENCY))


if __name__=='__main__':unittest.main()
