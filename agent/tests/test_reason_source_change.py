"""Current reason provenance follows apply/undo with existing field snapshots.

Real service/SQLite state; normal no-material initial checks, no model API or Fact.
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'tests')]
from test_business_rules import fresh_ctx
from test_coverage_and_authorization import LocalSource
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.services import ChangeService

CREATE='帮我盯住华曦新材料的一期项目，正式投产时提醒我，我看好它的新增产能'
EDIT='关注理由改为现金回收确定性'
B='现金回收确定性'


class ReasonSourceChangeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='zyb-reason-source-');self.addCleanup(self.temp.cleanup)
        self.ctx=fresh_ctx(self.temp.name,framework_mode='builtin',model_profile='');self.addCleanup(self.ctx.close)
        self.ctx.source=LocalSource([]);self.orch=Orchestrator(self.ctx);self.changes=ChangeService(self.ctx)

    def watch(self,text=CREATE):
        reply=self.orch.handle(text)
        return self.ctx.store.get_watch(reply.data['watch_id'])

    def change(self,w,value=B,source=EDIT):
        ch=self.changes.propose(w.watch_id,{'reason':value},{'reason':source})
        return self.changes.apply(ch.change_id)

    def test_natural_correction_and_undo_keep_exact_current_reason_source_pair(self):
        original=self.watch();reply=self.orch.handle(EDIT,active_watch_id=original.watch_id)
        applied=self.ctx.store.get_watch(original.watch_id);ch=self.ctx.store.get_change(reply.data['change_id'])
        self.assertEqual((applied.reason_current,applied.reason_source),(B,ch.field_sources['reason']))
        self.assertEqual(applied.reason_source,EDIT)
        self.assertEqual(applied.reason_original,original.reason_original)
        state=ch.field_states_by_watch[original.watch_id]
        self.assertEqual(state['before'],{'reason':original.reason_current,'reason_source':original.reason_source})
        self.assertEqual(state['after'],{'reason':B,'reason_source':EDIT})
        _,restored,conflicts=self.changes.undo(ch.change_id)
        self.assertEqual(conflicts,[])
        self.assertEqual((restored.reason_current,restored.reason_source),(original.reason_current,original.reason_source))

    def test_same_value_new_source_is_versioned_and_old_undo_cannot_overwrite_it(self):
        original=self.watch();first,w=self.change(original)
        tasks_before={t.kind.value:t for t in self.ctx.store.list_tasks(w.watch_id)}
        second,later=self.change(w,source='现在明确的关注理由是'+B)
        self.assertEqual(later.version,w.version+1);self.assertEqual(second.changed_watch_ids,[w.watch_id])
        self.assertEqual(later.reason_source,second.field_sources['reason'])
        tasks_after={t.kind.value:t for t in self.ctx.store.list_tasks(w.watch_id)}
        self.assertEqual(tasks_after['retrieval'].plan_version,tasks_before['retrieval'].plan_version)
        self.assertEqual(tasks_after['verify'].plan_version,tasks_before['verify'].plan_version)
        self.assertEqual(tasks_after['notify'].plan_version,tasks_before['notify'].plan_version+1)
        snapshot=later.model_dump(mode='json')
        _,unchanged,conflicts=self.changes.undo(first.change_id)
        self.assertTrue(conflicts);self.assertEqual(unchanged.model_dump(mode='json'),snapshot)
        _,restored,conflicts=self.changes.undo(second.change_id)
        self.assertEqual(conflicts,[]);self.assertEqual((restored.reason_current,restored.reason_source),(B,EDIT))

    def test_apply_rechecks_source_snapshot_even_if_value_and_version_are_unchanged(self):
        w=self.watch();ch=self.changes.propose(w.watch_id,{'reason':B},{'reason':EDIT})
        w.reason_source='后来独立确认：'+w.reason_current;self.ctx.store.save_watch(w)
        snapshot=w.model_dump(mode='json')
        with self.assertRaisesRegex(ValueError,'来源'):self.changes.apply(ch.change_id)
        self.assertEqual(self.ctx.store.get_watch(w.watch_id).model_dump(mode='json'),snapshot)
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status,'preview')

    def test_missing_field_source_means_unknown_and_undo_restores_the_saved_pair(self):
        for same in (False,True):
            with self.subTest(same_value=same):
                w=self.watch();value=w.reason_current if same else B
                ch=self.changes.propose(w.watch_id,{'reason':value},{})
                _,applied=self.changes.apply(ch.change_id)
                self.assertEqual((applied.reason_current,applied.reason_source),(value,''))
                self.assertEqual(applied.version,w.version+1)
                _,restored,conflicts=self.changes.undo(ch.change_id)
                self.assertEqual(conflicts,[])
                self.assertEqual((restored.reason_current,restored.reason_source),(w.reason_current,w.reason_source))

    def test_batch_confirmation_and_per_watch_sources_restore_without_mixing(self):
        first=self.watch();second=self.watch('帮我关注远澜智控的精密结构件扩产项目，正式投产时提醒我，我担心回款风险')
        ch=self.changes.propose(first.watch_id,{'reason':B},{'reason':EDIT},target_watch_ids=[first.watch_id,second.watch_id])
        with self.assertRaisesRegex(ValueError,'令牌'):self.changes.apply(ch.change_id)
        self.assertEqual(self.ctx.store.get_watch(first.watch_id).version,first.version)
        self.assertEqual(self.ctx.store.get_watch(second.watch_id).version,second.version)
        applied,_=self.changes.apply(ch.change_id,confirmation_token=ch.confirmation_token)
        loaded=self.ctx.store.get_change(ch.change_id)
        for original in (first,second):
            current=self.ctx.store.get_watch(original.watch_id)
            self.assertEqual((current.reason_current,current.reason_source),(B,EDIT))
            self.assertEqual(loaded.field_states_by_watch[original.watch_id]['before']['reason_source'],original.reason_source)
        _,_,conflicts=self.changes.undo(applied.change_id);self.assertEqual(conflicts,[])
        for original in (first,second):
            current=self.ctx.store.get_watch(original.watch_id)
            self.assertEqual((current.reason_current,current.reason_source,current.reason_original),
                             (original.reason_current,original.reason_source,original.reason_original))

    def test_batch_noop_target_does_not_own_a_later_independent_source(self):
        _,first=self.change(self.watch());second=self.watch()
        ch=self.changes.propose(first.watch_id,{'reason':B},{'reason':EDIT},target_watch_ids=[first.watch_id,second.watch_id])
        ch,_=self.changes.apply(ch.change_id,confirmation_token=ch.confirmation_token)
        self.assertEqual(ch.changed_watch_ids,[second.watch_id])
        _,later=self.change(first,source='后来明确的理由：'+B)
        _,_,conflicts=self.changes.undo(ch.change_id);self.assertEqual(conflicts,[])
        self.assertEqual(self.ctx.store.get_watch(first.watch_id).model_dump(mode='json'),later.model_dump(mode='json'))
        restored=self.ctx.store.get_watch(second.watch_id)
        self.assertEqual((restored.reason_current,restored.reason_source),(second.reason_current,second.reason_source))

    def test_legacy_changes_apply_known_new_source_but_undo_cannot_invent_before_source(self):
        for empty in ({},None):
            with self.subTest(legacy_empty_map=empty is not None):
                w=self.watch();ch=self.changes.propose(w.watch_id,{'reason':B},{'reason':EDIT})
                old_states={} if empty is not None else {w.watch_id:{'before':{},'after':{}}}
                ch.field_states_by_watch=old_states;self.ctx.store.save_change(ch)
                _,applied=self.changes.apply(ch.change_id)
                self.assertEqual((applied.reason_current,applied.reason_source),(B,EDIT))
                _,restored,conflicts=self.changes.undo(ch.change_id)
                self.assertEqual(conflicts,[])
                self.assertEqual((restored.reason_current,restored.reason_source),(w.reason_current,''))
                self.assertEqual(restored.reason_original,w.reason_original)
                self.assertEqual(self.ctx.store.get_change(ch.change_id).field_states_by_watch,old_states)

    def test_cancel_and_duplicate_apply_do_not_write_reason_or_source_twice(self):
        w=self.watch();ch=self.changes.propose(w.watch_id,{'reason':B},{'reason':EDIT})
        self.changes.reject(ch.change_id)
        with self.assertRaises(ValueError):self.changes.apply(ch.change_id)
        self.assertEqual(self.ctx.store.get_watch(w.watch_id).model_dump(mode='json'),w.model_dump(mode='json'))
        applied,current=self.change(w)
        count=self.ctx.store.conn.execute('SELECT COUNT(*) FROM business_event').fetchone()[0]
        _,replayed=self.changes.apply(applied.change_id)
        self.assertEqual(replayed.model_dump(mode='json'),current.model_dump(mode='json'))
        self.assertEqual(self.ctx.store.conn.execute('SELECT COUNT(*) FROM business_event').fetchone()[0],count)


if __name__=='__main__':unittest.main()
