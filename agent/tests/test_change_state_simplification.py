"""Change/undo preserve field provenance and distinct task lease semantics."""
import tempfile
import unittest

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.models import UnknownCondition, WatchStatus
from zhiyunbox.services import ChangeService, WatchService


class ChangeStatePreservation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = fresh_ctx(self.temp.name, model_profile="", framework_mode="builtin", framework_model="offline")
        self.addCleanup(self.ctx.close)
        self.service = ChangeService(self.ctx)

    @staticmethod
    def fields(watch):
        return (watch.condition.model_dump(mode="json"), watch.question, watch.question_source,
                watch.reason_current, watch.reason_original, watch.reason_source, watch.schedule, watch.status)

    def test_batch_field_and_source_roundtrip_keeps_task_lease_difference(self):
        active = seed_watch(self.ctx)
        stopped = seed_watch(self.ctx, "yuanlan-p2")
        stopped = WatchService(self.ctx).stop(stopped.watch_id)
        watches = [active, stopped]
        original = {w.watch_id: self.fields(w) for w in watches}
        for w in watches:
            for task in self.ctx.store.list_tasks(w.watch_id):
                task.lease_generation = 9
                self.ctx.store.save_task(task)
        patch = {"condition": "income_evidence", "question": "项目是否贡献收入", "reason": "评估现金回收", "schedule": "0 18 * * *"}
        sources = {"condition": "收入证据时提醒", "question": "项目是否贡献收入", "reason": "评估现金回收"}
        change = self.service.propose(active.watch_id, patch, sources, target_watch_ids=[w.watch_id for w in watches])
        self.service.apply(change.change_id, confirmation_token=change.confirmation_token)
        for w in watches:
            current = self.ctx.store.get_watch(w.watch_id)
            self.assertEqual((current.question_source, current.reason_source), (sources["question"], sources["reason"]))
            self.assertEqual(current.reason_original, w.reason_original)
            for task in self.ctx.store.list_tasks(w.watch_id):
                self.assertEqual(task.lease_generation, 0)
                task.lease_generation = 7  # An existing task generation must survive undo's old contract.
                self.ctx.store.save_task(task)
        _, _, conflicts = self.service.undo(change.change_id)
        self.assertEqual(conflicts, [])
        for w in watches:
            current = self.ctx.store.get_watch(w.watch_id)
            self.assertEqual(self.fields(current), original[w.watch_id])
            for task in self.ctx.store.list_tasks(w.watch_id):
                self.assertEqual((task.lease_generation, task.evaluated_version), (7, 0))
                self.assertEqual(task.status.value, "pending" if current.status == WatchStatus.ACTIVE else "stopped")

    def test_metadata_only_removal_and_undo_do_not_rewrite_rule_or_tasks(self):
        watch = seed_watch(self.ctx)
        watch.unknown_conditions = [UnknownCondition(text="延期超过3个月", reason="本版不支持")]
        self.ctx.store.save_watch(watch)
        fields, version = self.fields(watch), watch.version
        tasks = [t.model_dump_json() for t in self.ctx.store.list_tasks(watch.watch_id)]
        queue = [e.model_dump_json() for e in self.ctx.store.list_outbox(self.ctx.owner_id)]
        change = self.service.propose(watch.watch_id, {}, {}, drop_unknown_texts=["延期超过3个月"])
        self.service.apply(change.change_id)
        self.assertEqual(self.ctx.store.get_watch(watch.watch_id).unknown_conditions, [])
        self.assertEqual(self.service.undo(change.change_id)[2], [])
        restored = self.ctx.store.get_watch(watch.watch_id)
        self.assertEqual([x.text for x in restored.unknown_conditions], ["延期超过3个月"])
        self.assertEqual((self.fields(restored), restored.version), (fields, version))
        self.assertEqual([t.model_dump_json() for t in self.ctx.store.list_tasks(watch.watch_id)], tasks)
        self.assertEqual([e.model_dump_json() for e in self.ctx.store.list_outbox(self.ctx.owner_id)], queue)


if __name__ == "__main__":
    unittest.main()
