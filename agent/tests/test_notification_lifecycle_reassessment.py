"""Reassessment preserves generation snapshots and real queued defer intent."""
from datetime import datetime, timedelta
import tempfile
import unittest
from unittest.mock import patch

from test_business_rules import fresh_ctx
from test_coverage_and_authorization import LocalSource
from test_source_revision import RevisionExtractor
from zhiyunbox.checks import CheckService
from zhiyunbox.models import Document
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.runtime import OutboxConsumer
from zhiyunbox.services import NotificationService


class NotificationLifecycleReassessment(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctx=fresh_ctx(self.tmp.name,framework_mode='builtin',model_profile='')
        self.addCleanup(self.ctx.close)
        self.ctx.extractor=RevisionExtractor()
        self.source=LocalSource([Document(doc_id='proof',company_id='huaxi',project_id='huaxi-p1',
            source_id='lifecycle-proof',title='formal production proof',published_at='2026-07-01',
            content='一期项目已于2026年6月30日正式投产。')])
        self.ctx.source=self.source
        self.orch=Orchestrator(self.ctx)
        reply=self.orch.handle('帮我盯住华曦新材料的一期项目，正式投产时提醒我，我看好新增产能')
        self.wid=reply.data['watch_id']
        self.old=self.ctx.store.list_notifications(self.ctx.owner_id,self.wid)[0]
        self.consumer=OutboxConsumer(self.ctx)

    def change(self,value='现金回收确定性'):
        reply=self.orch.handle('关注理由改为'+value,active_watch_id=self.wid)
        self.assertEqual(self.ctx.store.get_watch(self.wid).reason_current,value)
        return reply

    def notices(self):
        return self.ctx.store.list_notifications(self.ctx.owner_id,self.wid)

    def pending_dispatch(self,n):
        return next(e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
            if e.kind=='notification.dispatch' and e.aggregate_id==n.notification_id and e.status=='pending')

    def test_withdrawn_old_pending_gets_distinct_current_feedback_once(self):
        original=self.old.model_dump(mode='json')
        self.change()
        self.assertEqual(len(self.notices()),2)
        old=self.ctx.store.get_notification(self.old.notification_id)
        current=next(n for n in self.notices() if n.notification_id!=old.notification_id)
        self.assertEqual((old.delivery_state,old.attention_state),('cancelled','withdrawn'))
        self.assertEqual((old.rule_version,old.reason_snapshot,old.body),
                         (1,original['reason_snapshot'],original['body']))
        self.assertEqual((current.rule_version,current.reason_snapshot,current.delivery_state),
                         (2,'现金回收确定性','pending'))
        self.assertIn('现金回收确定性',current.body)
        self.consumer.process()
        self.consumer.process()
        sent=[n for n in self.notices() if n.delivery_state=='sent']
        self.assertEqual([n.notification_id for n in sent],[current.notification_id])
        self.assertEqual(sent[0].dispatch_claim_generation,1)
        self.assertEqual(len(self.notices()),2)

    def test_sent_read_and_snoozed_history_is_never_relabelled_or_resent(self):
        self.consumer.process()
        for action,value in ((None,'现金回收确定性'),('read','客户稳定性'),('snooze','订单持续性')):
            if action:NotificationService(self.ctx).handle(self.old.notification_id,action,snooze_minutes=60)
            before=self.ctx.store.get_notification(self.old.notification_id).model_dump_json()
            self.change(value)
            self.consumer.process()
            after=self.ctx.store.get_notification(self.old.notification_id)
            self.assertEqual(after.model_dump_json(),before)
            self.assertEqual(after.rule_version,1)
            self.assertEqual(after.dispatch_claim_generation,1)
            self.assertEqual(len(self.notices()),1)

    def test_pending_read_stays_read_with_original_snapshots(self):
        NotificationService(self.ctx).handle(self.old.notification_id,'read')
        before=self.ctx.store.get_notification(self.old.notification_id).model_dump_json()
        self.change()
        self.consumer.process()
        self.assertEqual(self.ctx.store.get_notification(self.old.notification_id).model_dump_json(),before)
        self.assertEqual(len(self.notices()),1)
        self.assertFalse(any(n.delivery_state=='sent' for n in self.notices()))

    def test_same_event_reassessment_keeps_future_snooze_then_sends_exactly_once(self):
        snoozed=NotificationService(self.ctx).handle(self.old.notification_id,'snooze',snooze_minutes=60)
        self.change()
        current=next(n for n in self.notices() if n.notification_id!=self.old.notification_id)
        self.assertEqual((current.attention_state,current.snooze_until),('snoozed',snoozed.snooze_until))
        results=self.consumer.process()
        self.assertTrue(any(r.get('deferred') and r.get('deferred_until')==snoozed.snooze_until for r in results))
        event=self.pending_dispatch(current)
        self.assertEqual((event.available_at,event.attempts,event.claim_owner),
                         (snoozed.snooze_until,0,''))
        self.assertFalse(any(n.delivery_state=='sent' for n in self.notices()))
        due=datetime.fromisoformat(snoozed.snooze_until)
        with patch('zhiyunbox.runtime.now_iso',return_value=(due-timedelta(seconds=1)).isoformat(timespec='seconds')):
            self.assertEqual(self.consumer.process(),[])
        with patch('zhiyunbox.runtime.now_iso',return_value=due.isoformat(timespec='seconds')):
            delivered=self.consumer.process()
            self.assertEqual(sum(r.get('result')=='delivered_to_inbox' for r in delivered),1)
            self.assertEqual(self.consumer.process(),[])
        final=self.ctx.store.get_notification(current.notification_id)
        self.assertEqual((final.delivery_state,final.dispatch_claim_generation),('sent',1))
        self.assertEqual(final.reason_snapshot,'现金回收确定性')

    def test_second_reassessment_does_not_drop_or_extend_original_snooze(self):
        snoozed=NotificationService(self.ctx).handle(self.old.notification_id,'snooze',snooze_minutes=60)
        self.change()
        self.consumer.process()
        self.change('客户稳定性')
        self.consumer.process()
        pending=[n for n in self.notices() if n.delivery_state=='pending']
        self.assertEqual(len(pending),1)
        self.assertEqual((pending[0].rule_version,pending[0].snooze_until),(3,snoozed.snooze_until))
        self.assertEqual(self.pending_dispatch(pending[0]).available_at,snoozed.snooze_until)

    def test_new_event_does_not_inherit_other_events_snooze(self):
        NotificationService(self.ctx).handle(self.old.notification_id,'snooze',snooze_minutes=60)
        self.change()
        self.consumer.process()
        self.source.docs['new-proof']=Document(doc_id='new-proof',company_id='huaxi',project_id='huaxi-p1',
            source_id='lifecycle-proof',title='different formal-production event',published_at='2026-08-01',
            content='一期项目已于2026年7月31日正式投产。')
        run=CheckService(self.ctx).run(self.wid,'source_update')
        self.assertEqual(run.decision.value,'matched')
        new=self.ctx.store.get_notification(run.notification_id)
        self.assertNotEqual(new.event_fingerprint,self.old.event_fingerprint)
        self.assertEqual((new.attention_state,new.snooze_until),('unread',''))
        result=self.consumer.process()
        self.assertTrue(any(r.get('notification_id')==new.notification_id and r.get('result')=='delivered_to_inbox' for r in result))


if __name__=='__main__':unittest.main()
