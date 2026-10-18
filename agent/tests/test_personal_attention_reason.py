"""First-person attention is a grounded reason, not a condition or question.

Controlled understanding output; real offline raw-source extraction and business
services. No API, seeded Fact, official fetch, or historical watch rewriting.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from zhiyunbox.app import AppContext
from zhiyunbox.llm import HeuristicModel
from zhiyunbox.models import UnderstandingResult
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.runtime import OutboxConsumer
from zhiyunbox.services import DraftService
from zhiyunbox.understand import heuristic_understanding, parse_understanding, validate_user_condition

PROJECT='玻璃绝缘子胶装车间数字智慧工厂升级改造项目'
BASE=f'帮我关注金利华电的{PROJECT}，正式投产时提醒我。'
REASON='我关心它的生产效率提升'


class Candidate(HeuristicModel):
    def __init__(self,payload):super().__init__();self.payload=payload
    def complete_json(self,system,user,**kwargs):
        return copy.deepcopy(self.payload) if '需求理解' in system else super().complete_json(system,user,**kwargs)


class PersonalAttentionReasonTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='zyb-personal-reason-');self.addCleanup(self.temp.cleanup)
        folder=Path(self.temp.name);corpus=folder/'corpus';corpus.mkdir()
        (corpus/'text.md').write_text(PROJECT+'于2025年1月17日正式投入生产。',encoding='utf-8')
        (corpus/'index.json').write_text(json.dumps(dict(source_id='controlled-attention',documents=[dict(
            doc_id='production',file='text.md',company_id='sz300069',company_name='金利华电',project_id='sz300069-smart-factory',
            project_name=PROJECT,published_at='2025-01-17',title='受控投产正文')]),ensure_ascii=False),encoding='utf-8')
        self.ctx=AppContext.load(root=folder,db_path=folder/'state.db',owner_id='attention-tests',corpus_dir=corpus,
            model_provider='heuristic',model_profile='',source_mode='corpus',memory_enabled=True,memory_backend='local',
            memory_working_dir=folder/'memory',framework_mode='builtin')
        self.addCleanup(self.ctx.close)

    def payload(self,reason='',span=''):
        return dict(intent='create_watch',company_ref='金利华电',project_ref=PROJECT,reason=reason,reason_source_span=span,
                    condition=dict(mode='production',source_span='正式投产时提醒我'))

    def test_omitted_and_literal_candidates_reach_all_business_layers(self):
        for reason in ('',REASON):
            with self.subTest(candidate=reason):
                self.ctx.model=Candidate(self.payload(reason,REASON if reason else ''))
                orch=Orchestrator(self.ctx);reply=orch.handle(BASE+REASON+'。');OutboxConsumer(self.ctx).process()
                watch=self.ctx.store.get_watch(reply.data['watch_id']);draft=self.ctx.store.get_draft(reply.data['draft_id'])
                self.assertEqual((watch.reason_current,watch.reason_original,watch.reason_source),(REASON,REASON,REASON))
                self.assertEqual((draft.reason,draft.reason_source_span),(REASON,REASON))
                events=[json.loads(r[0]) for r in self.ctx.store.conn.execute('SELECT data FROM business_event')]
                self.assertTrue(any(e['object_id']==watch.watch_id and e['confirmed_fields']['reason']==REASON for e in events))
                projections=[p for p in self.ctx.store.list_projections(self.ctx.owner_id) if p.watch_id==watch.watch_id and p.kind=='reason']
                self.assertEqual(len(projections),1);self.assertEqual(projections[0].reason_snapshot,REASON)
                self.assertIn(REASON,Path(projections[0].file_ref).read_text(encoding='utf-8'))
                notices=self.ctx.store.list_notifications(self.ctx.owner_id,watch_id=watch.watch_id)
                self.assertEqual(len(notices),1);self.assertEqual(notices[0].reason_snapshot,REASON)
                self.assertEqual(notices[0].delivery_state,'sent')
                self.assertEqual(self.ctx.store.list_runs(watch.watch_id)[0].decision.value,'matched')

    def test_complete_predicate_and_complete_object_are_source_grounded(self):
        for value in (REASON,'关心它的生产效率提升','它的生产效率提升'):
            with self.subTest(value=value):
                u=UnderstandingResult(reason=value,reason_source_span=REASON)
                checked=validate_user_condition(u,BASE+REASON)
                self.assertEqual((checked.reason,checked.reason_source_span),(value,REASON))

    def test_fallback_uses_unique_literal_relation_not_model_paraphrase_or_fragment(self):
        for value,span in [('看好效率提升','虚假出处'),('生产效率','生产效率')]:
            with self.subTest(value=value):
                checked=validate_user_condition(UnderstandingResult(reason=value,reason_source_span=span),BASE+REASON)
                self.assertEqual((checked.reason,checked.reason_source_span),(REASON,REASON))
        twice=BASE+REASON+'。'+REASON+'。'
        self.assertEqual(validate_user_condition(UnderstandingResult(reason='编造'),twice).reason,'')

    def test_first_person_variants_preserve_negative_content_not_negative_relation(self):
        for phrase in ('我在意这个项目的回款风险','我们更关心它的成本改善','我关心它没有足够产能的问题',
                       '我在意它因为产能不足而无法交付的风险','我在意它出于监管要求而延期的风险'):
            with self.subTest(phrase=phrase):
                parsed=heuristic_understanding(BASE+phrase)
                self.assertEqual((parsed['reason'],parsed['reason_source_span']),(phrase,phrase))

    def test_denial_report_quote_otherperson_and_ambiguity_grant_no_reason(self):
        phrases=('我不关心它的生产效率提升','并非'+REASON,'他说'+REASON,'他说，'+REASON,
                 '她在意这个项目的回款风险','只是引用：“'+REASON+'”',REASON+'？',
                 '我关心一期项目和二期项目的效率','我在意一期和二期的回款',
                 '帮我关注两个项目。'+REASON,'不是因为'+REASON)
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                checked=validate_user_condition(UnderstandingResult(reason=phrase,reason_source_span=phrase),BASE+phrase)
                self.assertEqual(checked.reason,'')

    def test_question_condition_and_reminder_threshold_are_not_reasons(self):
        for phrase in ('我关心的是正式投产','我关心的是有项目收入证据','我关心它是否正式投产',
                       '我在意它能否产生收入','我关心项目收入超过1000万元时提醒我'):
            with self.subTest(phrase=phrase):
                checked=validate_user_condition(UnderstandingResult(reason=phrase,reason_source_span=phrase),BASE+phrase)
                self.assertEqual(checked.reason,'')
        text=BASE+'我关心项目收入超过1000万元时提醒我'
        parsed=parse_understanding(self.payload(REASON,REASON),self.ctx.registry,text)
        draft=DraftService(self.ctx).save(self.ctx.owner_id,text,parsed)
        self.assertTrue(any('1000万元' in u.source_span for u in draft.unknown_conditions))
        self.assertIn('unresolved_additional_condition',draft.missing_required_fields)

    def test_reason_optional_and_bound_short_answer_keeps_existing_reason(self):
        orch=Orchestrator(self.ctx)
        first=orch.handle(f'帮我关注金利华电的{PROJECT}。'+REASON+'。')
        draft=self.ctx.store.get_draft(first.data['draft_id']);self.assertEqual(draft.reason,REASON)
        reply=orch.handle('正式投产',draft_id=draft.draft_id)
        watch=self.ctx.store.get_watch(reply.data['watch_id']);self.assertEqual(watch.reason_current,REASON)
        ordinary=orch.handle(BASE)
        self.assertEqual(self.ctx.store.get_watch(ordinary.data['watch_id']).reason_current,'')


if __name__=='__main__':unittest.main()
