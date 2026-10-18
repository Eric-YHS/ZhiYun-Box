"""Historical ingestion labels stay distinct from saved check conclusions."""
from unittest.mock import patch

from test_business_rules import Base, seed_watch
from zhiyunbox.models import CheckRun, Fact, WatchStatus
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.services import WatchService


class WatchHistoryDisplay(Base):
    def setUp(self):
        super().setUp()
        self.watch = seed_watch(self.ctx, mode="income_evidence")
        self.orch = Orchestrator(self.ctx)
        self.ctx.store.save_fact(Fact(fact_id="old-positive", owner_id=self.ctx.owner_id,
            watch_id=self.watch.watch_id, evidence_id="old-original", company_id="huaxi",
            project_id="huaxi-p1", event_type="project_income", effective_period="2026H1",
            income_assertion="realized", metric="营业收入", value=300, unit="万元",
            verification_status="accepted"))

    def save_run(self, **fields):
        run = CheckRun(run_id="saved-run", owner_id=self.ctx.owner_id, watch_id=self.watch.watch_id,
            task_id="existing-retrieval", rule_version=1, started_at="2026-10-18T07:00:00+08:00", **fields)
        self.ctx.store.save_run(run)
        return run

    def test_saved_unresolved_and_ingestion_status_are_separate_without_reverification(self):
        self.save_run(status="committed", decision="unresolved", decision_reason="现行核验不支持旧候选")
        before = WatchService(self.ctx).context(self.watch.watch_id)
        with patch("zhiyunbox.checks.verify_candidate_fact", side_effect=AssertionError("No read-time verification")):
            reply = self.orch._query(self.watch.watch_id)
        self.assertEqual(reply.data, before)
        self.assertEqual(reply.data["facts"][0]["status"], "accepted")
        for text in ("历史入库记录", "入库时 accepted", "不代表当前查证可用", "最近保存的查证",
                     "2026-10-18T07:00:00+08:00", "规则v1", "committed/ok", "记录判定 unresolved", "现行核验不支持旧候选"):
            self.assertIn(text, reply.text)

    def test_failed_and_stale_runs_keep_actual_status_and_recorded_version(self):
        for status, source in (("failed", "incomplete"), ("stale", "ok")):
            with self.subTest(status=status):
                self.save_run(status=status, source_status=source, decision_reason="未取得本轮有效结论")
                self.watch.version = 2
                self.ctx.store.save_watch(self.watch)
                text = self.orch._query(self.watch.watch_id).text
                self.assertIn(status + "/" + source, text)
                self.assertIn("规则v1", text)
                self.assertIn("未取得本轮有效结论", text)
                self.assertNotIn("实时", text)

    def test_foreign_run_is_not_displayed(self):
        self.save_run(status="committed", decision_reason="OWNED_REASON")
        self.ctx.store.save_run(CheckRun(run_id="foreign-run", owner_id="foreign-owner",
            watch_id=self.watch.watch_id, task_id="foreign-task", started_at="2099-01-01T00:00:00+08:00",
            decision_reason="FOREIGN_SECRET"))
        text = self.orch._query(self.watch.watch_id).text
        self.assertIn("OWNED_REASON", text)
        self.assertNotIn("FOREIGN_SECRET", text)

    def test_explicit_stopped_watch_is_readable_without_restoring_or_mutating_history(self):
        self.watch.status = WatchStatus.STOPPED
        self.ctx.store.save_watch(self.watch)
        before = self.ctx.store.get_watch(self.watch.watch_id).model_dump_json()
        facts = [f.model_dump_json() for f in self.ctx.store.list_facts(self.ctx.owner_id)]
        reply = self.orch._query(self.watch.watch_id)
        self.assertIn("stopped", reply.text)
        self.assertIn("入库时 accepted", reply.text)
        self.assertEqual(self.ctx.store.get_watch(self.watch.watch_id).model_dump_json(), before)
        self.assertEqual([f.model_dump_json() for f in self.ctx.store.list_facts(self.ctx.owner_id)], facts)
        self.assertEqual(self.orch._query("").text, "当前没有进行中的关注事项。")

    def test_explicit_foreign_watch_still_rejects_when_no_active_watch_exists(self):
        self.watch.status = WatchStatus.STOPPED
        self.ctx.store.save_watch(self.watch)
        self.ctx.settings.owner_id = "another-owner"
        with self.assertRaises(PermissionError):
            self.orch._query(self.watch.watch_id)
