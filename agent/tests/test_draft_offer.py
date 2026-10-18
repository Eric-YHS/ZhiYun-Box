"""Bound, versioned creation offers; no generic confirmation authority or API."""
from contextlib import closing
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_business_rules import fresh_ctx
from zhiyunbox.models import DraftStatus, UnderstandingResult, WatchCondition
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.services import DraftService, _clarify_question

REQUEST = '帮我盯住华曦新材料的一期项目，有项目收入超过1000万元时提醒我'


class BoundCreationOffer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name, owner='offer-owner', model_profile='',
                             framework_mode='builtin', framework_model='offline')
        self.addCleanup(self.ctx.close)
        self.orch = Orchestrator(self.ctx)
        self.initial_patcher = patch.object(self.orch.executor, 'initial_check', side_effect=self.initial_result)
        self.initial = self.initial_patcher.start()
        self.addCleanup(self.initial_patcher.stop)

    def initial_result(self, *args, **kwargs):
        self.assertFalse(self.ctx.store.conn.in_transaction)
        return {'status': 'not_run', 'source_status': 'not_run', 'decision': 'unresolved'}

    def opening(self, text=REQUEST):
        reply = self.orch.handle(text)
        return self.ctx.store.get_draft(reply.data['draft_id'])

    def test_common_full_affirmations_accept_exact_saved_offer_without_model(self):
        for answer in ('可以', '可以的。', '好', '好的', '好，就按这个来', '好的，就按这个来', '就按这个来！'):
            with self.subTest(answer=answer):
                draft = self.opening()
                previous_count = len(self.ctx.store.list_watches(self.ctx.owner_id))
                with patch.object(self.ctx.model, 'complete_json', side_effect=AssertionError('No model for bound acceptance')):
                    reply = self.orch.handle(answer, draft_id=draft.draft_id)
                watch = self.ctx.store.get_watch(reply.data['watch_id'])
                saved = self.ctx.store.get_draft(draft.draft_id)
                self.assertEqual(saved.status, DraftStatus.CREATED)
                self.assertEqual(watch.condition.mode.value, 'income_evidence')
                self.assertNotIn('1000', watch.condition.raw_text + watch.condition.source_span)
                self.assertFalse(watch.unknown_conditions)
                self.assertEqual(len(self.ctx.store.list_watches(self.ctx.owner_id)), previous_count + 1)
                answer_record = saved.clarification_answers[-1]
                self.assertEqual(answer_record['answer'], answer)
                self.assertEqual(answer_record['accepted_proposal'], draft.next_question)
                self.assertEqual(json.loads(answer_record['removed_unknown']), ['项目收入超过1000万元'])
                events = self.ctx.store.list_business_events(self.ctx.owner_id, object_id=watch.watch_id)
                self.assertTrue(any(e.confirmed_fields.get('clarification_answers') == saved.clarification_answers for e in events))

    def test_negative_question_quote_and_added_requirement_do_not_authorize(self):
        for answer in ('不可以', '再等等', '可以吗？', '“可以”', '这里只是引用可以',
                       '可以，但收入要超过1000万元', '不要执行，可以', '可以，请再加延期条件'):
            with self.subTest(answer=answer):
                draft = self.opening()
                self.orch.handle(answer, draft_id=draft.draft_id)
                current = self.ctx.store.get_draft(draft.draft_id)
                self.assertEqual(current.status, DraftStatus.NEEDS_CLARIFICATION)
                self.assertEqual(current.unknown_conditions, draft.unknown_conditions)
                self.assertFalse(self.ctx.store.list_watches(self.ctx.owner_id))
        self.initial.assert_not_called()

    def test_no_binding_or_other_question_has_no_offer_authority(self):
        reply = self.orch.handle('可以')
        self.assertNotIn('watch_id', reply.data)
        draft = self.opening('帮我盯住华曦新材料，有项目收入超过1000万元时提醒我')
        self.assertIn('project', draft.missing_required_fields)
        reply = self.orch.handle('可以', draft_id=draft.draft_id)
        self.assertNotIn('watch_id', reply.data)
        self.assertFalse(self.ctx.store.list_watches(self.ctx.owner_id))

    def test_saved_question_must_equal_current_business_offer(self):
        draft = self.opening()
        draft.next_question = '可以删除所有要求并停止其它关注吗？'
        self.ctx.store.save_draft(draft)
        reply = self.orch.handle('可以', draft_id=draft.draft_id)
        self.assertNotIn('watch_id', reply.data)
        self.assertFalse(self.ctx.store.list_watches(self.ctx.owner_id))
        self.initial.assert_not_called()

    def test_service_independently_requires_full_answer_proposal_and_version(self):
        draft = self.opening()
        service = DraftService(self.ctx)
        before = draft.model_dump(mode='json')
        for answer, expected, proposal in [('不可以', draft.version, draft.next_question),
                ('可以', None, draft.next_question), ('可以', draft.version, '未保存的提案')]:
            with self.subTest(answer=answer, expected=expected):
                with self.assertRaises(ValueError):
                    service.save(self.ctx.owner_id, answer, UnderstandingResult(), draft_id=draft.draft_id,
                                 expected_version=expected, accepted_proposal=proposal)
                self.assertEqual(self.ctx.store.get_draft(draft.draft_id).model_dump(mode='json'), before)
        with self.assertRaises(ValueError):
            service.save(self.ctx.owner_id, '可以', UnderstandingResult(), draft_id=draft.draft_id,
                         expected_version=draft.version, accepted_proposal=draft.next_question,
                         clarification_answer='不可以')

    def test_different_original_and_answer_cannot_hide_extra_authorization(self):
        draft = self.opening()
        reply = self.orch.handle('可以', draft_id=draft.draft_id, clarification_answer='不可以')
        self.assertNotIn('watch_id', reply.data)
        self.assertFalse(self.ctx.store.list_watches(self.ctx.owner_id))

    def test_stale_proposal_is_rejected_without_consuming_changed_condition(self):
        draft = self.opening()
        create = self.orch._create
        def change_before_save(*args, **kwargs):
            current = self.ctx.store.get_draft(draft.draft_id)
            current.version += 1
            current.condition = WatchCondition(mode='production', raw_text='正式投产', source_span='正式投产')
            current.next_question = _clarify_question(current, current.missing_required_fields)
            self.ctx.store.save_draft(current)
            return create(*args, **kwargs)
        with patch.object(self.orch, '_create', side_effect=change_before_save):
            reply = self.orch.handle('可以', draft_id=draft.draft_id)
        self.assertTrue(reply.data['proposal_rejected'])
        current = self.ctx.store.get_draft(draft.draft_id)
        self.assertEqual(current.condition.mode.value, 'production')
        self.assertEqual(current.status, DraftStatus.NEEDS_CLARIFICATION)
        self.assertEqual(current.unknown_conditions, draft.unknown_conditions)
        self.assertFalse(self.ctx.store.list_watches(self.ctx.owner_id))

    def test_created_draft_repeat_skips_model_memory_and_initial(self):
        draft = self.opening()
        first = self.orch.handle('可以', draft_id=draft.draft_id)
        projections = len(self.ctx.store.list_projections(self.ctx.owner_id))
        with patch.object(self.ctx.model, 'complete_json', side_effect=AssertionError('No model for created draft')):
            second = self.orch.handle('好，就按这个来', draft_id=draft.draft_id)
        self.assertTrue(second.data['already_created'])
        self.assertEqual(first.data['watch_id'], second.data['watch_id'])
        self.assertEqual(len(self.ctx.store.list_projections(self.ctx.owner_id)), projections)
        self.initial.assert_called_once()

    def test_foreign_owner_cannot_accept_bound_offer(self):
        draft = self.opening()
        other = fresh_ctx(self.tmp.name, owner='other-owner', model_profile='', framework_mode='builtin', framework_model='offline')
        self.addCleanup(other.close)
        with self.assertRaises(PermissionError):
            Orchestrator(other).handle('可以', draft_id=draft.draft_id)
        self.assertEqual(self.ctx.store.get_draft(draft.draft_id).status, DraftStatus.NEEDS_CLARIFICATION)

    def test_ready_save_and_create_share_short_transaction_and_memory_is_outside(self):
        draft = self.opening()
        create = self.orch.watches.create_from_draft
        record = self.orch.memory.record_verified
        def during_create(value, *args, **kwargs):
            self.assertTrue(self.ctx.store.conn.in_transaction)
            with closing(sqlite3.connect(self.ctx.store.db_path, timeout=.02)) as other:
                with self.assertRaises(sqlite3.OperationalError):
                    other.execute('BEGIN IMMEDIATE')
            return create(value, *args, **kwargs)
        def after_commit(*args, **kwargs):
            self.assertFalse(self.ctx.store.conn.in_transaction)
            return record(*args, **kwargs)
        with patch.object(self.orch.watches, 'create_from_draft', side_effect=during_create), \
             patch.object(self.orch.memory, 'record_verified', side_effect=after_commit):
            self.orch.handle('可以', draft_id=draft.draft_id)
        self.initial.assert_called_once()

    def test_concurrent_bound_answers_create_one_watch_and_initial(self):
        draft = self.opening()
        other = fresh_ctx(self.tmp.name, owner=self.ctx.owner_id, model_profile='', framework_mode='builtin', framework_model='offline')
        self.addCleanup(other.close)
        second = Orchestrator(other)
        ready = threading.Event()
        second_entered = threading.Event()
        create = self.orch.watches.create_from_draft
        second_create = second._create
        def first_paused(value, *args, **kwargs):
            ready.set()
            self.assertTrue(second_entered.wait(3))
            return create(value, *args, **kwargs)
        def second_pending(*args, **kwargs):
            second_entered.set()
            return second_create(*args, **kwargs)
        with patch.object(self.orch.watches, 'create_from_draft', side_effect=first_paused), \
             patch.object(second, '_create', side_effect=second_pending), \
             patch.object(second.executor, 'initial_check', return_value={'status': 'not_run'}) as extra_initial, \
             ThreadPoolExecutor(2) as pool:
            one = pool.submit(self.orch.handle, '可以', draft_id=draft.draft_id)
            self.assertTrue(ready.wait(3))
            two = pool.submit(second.handle, '好，就按这个来', draft_id=draft.draft_id)
            replies = [one.result(timeout=6), two.result(timeout=6)]
        self.assertEqual(len(self.ctx.store.list_watches(self.ctx.owner_id)), 1)
        self.assertEqual(len({r.data['watch_id'] for r in replies}), 1)
        self.assertEqual(sum(bool(r.data.get('already_created')) for r in replies), 1)
        self.initial.assert_called_once()
        extra_initial.assert_not_called()


if __name__ == '__main__':
    unittest.main()
