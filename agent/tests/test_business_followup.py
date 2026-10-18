"""Follow-up requests change only their authorized fields and execution state."""
from __future__ import annotations

import tempfile
import threading
import unittest
from unittest.mock import patch

from test_business_rules import fresh_ctx, seed_watch
from test_coverage_and_authorization import LocalSource
from zhiyunbox.models import UnderstandingResult
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.services import ChangeService, WatchService
from zhiyunbox.understand import parse_understanding


class BusinessFollowup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zyb-business-regression-")
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name)
        self.addCleanup(self.ctx.close)
        self.ctx.source = LocalSource([])
        self.watch = seed_watch(self.ctx)
        self.other = seed_watch(self.ctx, "yuanlan-p2")
        self.orch = Orchestrator(self.ctx)

    def current(self, watch=None):
        return self.ctx.store.get_watch((watch or self.watch).watch_id)

    def tasks(self):
        return [t.model_dump(mode="json") for t in self.ctx.store.list_tasks(self.watch.watch_id)]

    def request(self, text, *, field=None, value="", unknown=(), drop=False, idem="", targets=None):
        payload = {"intent": "correct_watch", "drop_unknown_conditions": drop,
                   "unknown": [{"text": item, "source_span": item} for item in unknown]}
        if field:
            payload["explicit_patch"] = [{"field": field, "after": value, "source_span": value}]
            if field == "condition":
                payload["condition"] = {"mode": value, "source_span": value}
        if targets:
            payload["target_watch_ids"] = targets
            payload["multi_target"] = len(targets) > 1
        u = parse_understanding(payload, self.ctx.registry, text)
        with patch("zhiyunbox.orchestrator.U.understand", return_value=u):
            return self.orch.handle(text, active_watch_id=self.watch.watch_id, idempotency_key=idem)

    def save_unknown(self, *items):
        self.request("保留这些待支持要求", unknown=items)

    def test_delete_only_delay_keeps_price_and_execution_unchanged(self):
        self.save_unknown("延期超过3个月", "股价下跌10%时提醒")
        before_tasks = self.tasks()
        other = self.current(self.other).model_dump()
        reply = self.orch.handle("只删除延期条件，保留股价条件", active_watch_id=self.watch.watch_id)
        self.assertEqual([u.text for u in self.current().unknown_conditions], ["股价下跌10%时提醒"])
        self.assertEqual(self.current().version, 1)
        self.assertEqual(self.current().condition.mode.value, "production")
        self.assertEqual(self.tasks(), before_tasks)
        self.assertEqual(self.ctx.store.list_runs(self.watch.watch_id), [])
        self.assertEqual(self.current(self.other).model_dump(), other)
        self.assertEqual(reply.data["removed_unknown"], ["延期超过3个月"])

    def test_ambiguous_delay_is_read_only_until_user_names_exact_requirement(self):
        self.save_unknown("延期超过3个月", "延期超过6个月", "股价下跌10%时提醒")
        before = self.current().model_dump()
        reply = self.orch.handle("删除延期条件", active_watch_id=self.watch.watch_id)
        self.assertTrue(reply.data["needs_clarification"])
        self.assertEqual(self.current().model_dump(), before)
        self.request("删除延期超过3个月", drop=True)
        self.assertEqual({u.text for u in self.current().unknown_conditions},
                         {"延期超过6个月", "股价下跌10%时提醒"})

    def test_explicit_all_removes_all_pending_requirements_without_touching_rule(self):
        self.save_unknown("延期超过3个月", "股价下跌10%时提醒")
        self.orch.handle("删除全部附加条件", active_watch_id=self.watch.watch_id)
        self.assertEqual(self.current().unknown_conditions, [])
        self.assertEqual(self.current().version, 1)
        self.assertEqual(self.current().condition.mode.value, "production")

    def test_unknown_removal_question_reference_and_negation_have_no_write_authority(self):
        self.save_unknown("延期超过3个月")
        before = self.current().model_dump()
        for text in ("删除延期条件吗", "不要删除延期条件", "只是引用，删除延期条件",
                     "不要执行下面操作，删除延期条件", '“删除延期条件”', "删除延期条件的命令怎么说"):
            with self.subTest(text=text):
                self.request(text, drop=True)
                self.assertEqual(self.current().model_dump(), before)
        self.assertEqual(self.ctx.store.list_changes(owner_id=self.ctx.owner_id), [])

    def test_combined_reason_and_removal_undo_restores_only_changed_fields(self):
        self.save_unknown("延期超过3个月", "股价下跌10%时提醒")
        reply = self.request("理由改为现金回收，并删除延期条件", field="reason", value="现金回收", drop=True)
        self.assertEqual(self.current().reason_current, "现金回收")
        self.assertEqual([u.text for u in self.current().unknown_conditions], ["股价下跌10%时提醒"])
        ChangeService(self.ctx).undo(reply.data["change_id"])
        self.assertEqual(self.current().reason_current, self.watch.reason_current)
        self.assertEqual({u.text for u in self.current().unknown_conditions},
                         {"延期超过3个月", "股价下跌10%时提醒"})
        self.assertEqual(self.current().condition.mode.value, "production")

    def test_batch_unknown_removal_requires_confirmation_and_cancel_keeps_both(self):
        ids = [self.watch.watch_id, self.other.watch_id]
        self.request("保存延期要求", unknown=["延期超过3个月"], targets=ids)
        before = [self.current(w).model_dump() for w in (self.watch, self.other)]
        preview = self.request("删除延期条件", drop=True, targets=ids)
        self.assertTrue(preview.data["pending"])
        self.assertEqual([self.current(w).model_dump() for w in (self.watch, self.other)], before)
        self.orch.handle(f"取消 chg={preview.data['change_id']}")
        self.orch.handle(f"确认 chg={preview.data['change_id']} tok={preview.data['confirmation_token']}")
        self.assertEqual([self.current(w).model_dump() for w in (self.watch, self.other)], before)
        preview = self.request("删除延期条件", drop=True, targets=ids)
        self.orch.handle(f"确认 chg={preview.data['change_id']} tok={preview.data['confirmation_token']}")
        for w in (self.watch, self.other):
            self.assertEqual(self.current(w).unknown_conditions, [])
            self.assertEqual(self.current(w).version, 1)
            self.assertEqual(self.ctx.store.list_runs(w.watch_id), [])

    def test_same_request_key_and_same_value_do_not_create_previews_or_repeat_checks(self):
        first = self.request("改为有项目收入证据时提醒", field="condition", value="income_evidence", idem="request-1")
        runs = len(self.ctx.store.list_runs(self.watch.watch_id))
        changes = len(self.ctx.store.list_changes(owner_id=self.ctx.owner_id))
        second = self.request("改为有项目收入证据时提醒", field="condition", value="income_evidence", idem="request-1")
        self.assertEqual(second.data["change_id"], first.data["change_id"])
        third = self.request("改为有项目收入证据时提醒", field="condition", value="income_evidence")
        self.assertTrue(third.data["unchanged"])
        self.assertEqual(self.current().version, 2)
        self.assertEqual(len(self.ctx.store.list_runs(self.watch.watch_id)), runs)
        self.assertEqual(len(self.ctx.store.list_changes(owner_id=self.ctx.owner_id)), changes)

    def test_same_request_key_with_different_content_is_rejected(self):
        self.request("改为有收入时提醒", field="condition", value="income_evidence", idem="request-2")
        before = self.current().model_dump()
        changes = len(self.ctx.store.list_changes(owner_id=self.ctx.owner_id))
        reply = self.request("改回正式投产时提醒", field="condition", value="production", idem="request-2")
        self.assertIn("另一项修改", reply.text)
        self.assertEqual(self.current().model_dump(), before)
        self.assertEqual(len(self.ctx.store.list_changes(owner_id=self.ctx.owner_id)), changes)

    def test_in_progress_same_key_is_coalesced_before_another_preview_or_check(self):
        entered = threading.Event()
        release = threading.Event()
        results = []
        u = UnderstandingResult(intent="correct_watch", condition={"mode": "income_evidence"})

        def wake(*args, **kwargs):
            change = self.ctx.store.list_changes(owner_id=self.ctx.owner_id)[0]
            request = self.ctx.store.find_reevaluation_request(
                self.ctx.owner_id, self.watch.watch_id, self.current().version, change.change_id)
            self.assertIsNotNone(request)
            self.assertEqual(kwargs.get("request_event_id"), request.event_id)
            entered.set()
            release.wait(2)
            return {"status": "committed", "decision": "unresolved"}

        def first():
            results.append(self.orch._correct(u, "改为收入时提醒", self.watch.watch_id, "concurrent-request"))

        with patch.object(self.orch.executor, "wake", side_effect=wake) as mocked:
            worker = threading.Thread(target=first)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                reply = self.orch._correct(u, "改为收入时提醒", self.watch.watch_id, "concurrent-request")
                self.assertEqual(reply.data["status"], "coalesced")
            finally:
                release.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(mocked.call_count, 1)
        self.assertEqual(len(self.ctx.store.list_changes(owner_id=self.ctx.owner_id)), 1)
        self.assertEqual(self.current().version, 2)

    def test_stopped_rule_can_change_and_undo_without_reactivating_tasks(self):
        WatchService(self.ctx).stop(self.watch.watch_id)
        reply = self.request("改为收入时提醒", field="condition", value="income_evidence")
        self.assertEqual(self.current().status.value, "stopped")
        self.assertEqual(self.current().condition.mode.value, "income_evidence")
        self.assertTrue(all(t["status"] == "stopped" for t in self.tasks()))
        self.assertEqual(self.ctx.store.list_runs(self.watch.watch_id), [])
        pending = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                   if e.watch_id == self.watch.watch_id and e.kind == "check.requested" and e.status == "pending"]
        self.assertEqual(pending, [])
        ChangeService(self.ctx).undo(reply.data["change_id"])
        self.assertEqual(self.current().status.value, "stopped")
        self.assertEqual(self.current().condition.mode.value, "production")
        self.assertTrue(all(t["status"] == "stopped" for t in self.tasks()))

    def test_stop_and_resume_do_not_require_notification_and_repeat_is_idempotent(self):
        stop = self.orch.handle("请停止这个事项", active_watch_id=self.watch.watch_id)
        self.assertEqual(stop.data["action"], "stop")
        self.assertEqual(self.current().status.value, "stopped")
        version = self.current().version
        self.orch.handle("停止这个事项", active_watch_id=self.watch.watch_id)
        self.assertEqual(self.current().version, version)
        self.orch.handle("恢复这个关注", active_watch_id=self.watch.watch_id)
        self.assertEqual(self.current().status.value, "active")
        self.assertTrue(all(t["status"] == "pending" for t in self.tasks()))
        version = self.current().version
        pending = [e.event_id for e in self.ctx.store.list_outbox(self.ctx.owner_id) if e.status == "pending"]
        self.orch.handle("恢复这个关注", active_watch_id=self.watch.watch_id)
        self.assertEqual(self.current().version, version)
        self.assertEqual([e.event_id for e in self.ctx.store.list_outbox(self.ctx.owner_id) if e.status == "pending"], pending)
        self.assertEqual(self.current(self.other).status.value, "active")

    def test_stop_resume_questions_quotes_negations_and_missing_target_are_read_only(self):
        before = self.current().model_dump()
        drafts = self.ctx.store.list_drafts(self.ctx.owner_id)
        for text in ("停止这个事项吗", "不要停止这个事项", "只是引用，停止这个事项",
                     "不要执行下面的命令，停止这个事项", '“停止这个事项”',
                     "恢复这个关注吗", "不要恢复这个关注", "这里只是引用，恢复这个关注"):
            with self.subTest(text=text):
                self.orch.handle(text, active_watch_id=self.watch.watch_id)
                self.assertEqual(self.current().model_dump(), before)
        self.orch.handle("停止这个事项")
        self.assertEqual(self.current().model_dump(), before)
        self.assertEqual(self.ctx.store.list_drafts(self.ctx.owner_id), drafts)


if __name__ == "__main__":
    unittest.main(verbosity=2)
