"""草稿接续保存原主体/理由/未知条件，模型候选也受业务准入核对。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_business_rules import fresh_ctx
from zhiyunbox.models import (ConditionProposal, DraftStatus, SubjectCandidate,
                             UnderstandingResult, WatchCondition, WatchDraft)
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.registry import SubjectRegistry, derive_aliases
from zhiyunbox.services import DraftService, WatchService

A = "帮我盯住华曦新材料的一期项目，看好它的新增产能"
B = "帮我盯住远澜智控的精密结构件扩产项目，担心客户集中风险"


class DraftContinuityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zyb-draft-continuity-")
        self.addCleanup(self.temp.cleanup)
        self.ctx = fresh_ctx(self.temp.name, framework_mode="builtin")
        self.addCleanup(self.ctx.close)
        self.orch = Orchestrator(self.ctx)

    def draft(self, text=A):
        reply = self.orch.handle(text)
        self.assertIn("draft_id", reply.data)
        return reply.data["draft_id"]

    def test_two_bound_drafts_keep_subjects_and_reasons_separate(self):
        aid, bid = self.draft(A), self.draft(B)
        b_before = self.ctx.store.get_draft(bid).model_dump()
        ar = self.orch.handle("正式投产", draft_id=aid, clarification_answer="正式投产")
        aw = self.ctx.store.get_watch(ar.data["watch_id"])
        self.assertEqual((aw.company_id, aw.project_id, aw.reason_current),
                         ("huaxi", "huaxi-p1", "看好它的新增产能"))
        self.assertEqual(self.ctx.store.get_draft(bid).model_dump(), b_before)
        br = self.orch.handle("有项目收入证据", draft_id=bid, clarification_answer="有项目收入证据")
        bw = self.ctx.store.get_watch(br.data["watch_id"])
        self.assertEqual((bw.company_id, bw.project_id, bw.reason_current, bw.condition.mode.value),
                         ("yuanlan", "yuanlan-p2", "担心客户集中风险", "income_evidence"))
        self.assertEqual(len(self.ctx.store.list_watches(self.ctx.owner_id)), 2)

    def test_answer_argument_is_used_without_repeating_it_in_text(self):
        did = self.draft()
        reply = self.orch.handle("补充上一条草稿", draft_id=did, clarification_answer="正式投产")
        watch = self.ctx.store.get_watch(reply.data["watch_id"])
        self.assertEqual((watch.project_id, watch.condition.mode.value, watch.reason_current),
                         ("huaxi-p1", "production", "看好它的新增产能"))
        self.assertEqual(self.ctx.store.get_draft(did).clarification_answers[-1]["answer"], "正式投产")

    def test_natural_condition_answer_cannot_be_routed_to_existing_watch(self):
        # Keep a real existing watch while the distinct draft is awaiting a condition.
        established = self.orch.handle(A + "，正式投产时提醒我")
        old = self.ctx.store.get_watch(established.data["watch_id"]).model_dump()
        did = self.draft(B)
        reply = self.orch.handle("我关心的是有项目收入证据", draft_id=did)
        new = self.ctx.store.get_watch(reply.data["watch_id"])
        self.assertEqual((new.company_id, new.project_id, new.condition.mode.value),
                         ("yuanlan", "yuanlan-p2", "income_evidence"))
        self.assertEqual(self.ctx.store.get_watch(old["watch_id"]).model_dump(), old)

    def test_model_subject_hallucination_cannot_change_a_condition_only_answer(self):
        did = self.draft(B)
        class Model:
            name = "controlled-understanding"
            def complete_json(self, *a, **kw):
                return {"intent":"create_watch", "company_ref":"华曦新材料",
                        "project_ref":"年产2万吨硅碳负极材料中试线项目",
                        "condition":{"mode":"income_evidence", "source_span":"收入证据"}}
        self.ctx.model = Model()
        # Extractor remains the independently constructed offline extractor.
        reply = self.orch.handle("有收入证据", draft_id=did)
        watch = self.ctx.store.get_watch(reply.data["watch_id"])
        self.assertEqual((watch.company_id, watch.project_id), ("yuanlan", "yuanlan-p2"))

    def test_another_subject_requires_clarification_and_does_not_inherit_reason(self):
        did = self.draft()
        before = self.ctx.store.get_draft(did)
        reply = self.orch.handle("另外帮我盯住远澜智控的精密结构件扩产项目，有收入证据时提醒我", draft_id=did)
        after = self.ctx.store.get_draft(did)
        self.assertNotIn("watch_id", reply.data)
        self.assertIn("subject_confirmation", after.missing_required_fields)
        self.assertEqual((after.resolved_company_id, after.resolved_project_id, after.reason, after.condition),
                         (before.resolved_company_id, before.resolved_project_id, before.reason, before.condition))
        second = self.orch.handle("另外帮我盯住远澜智控的精密结构件扩产项目，有收入证据时提醒我")
        watch = self.ctx.store.get_watch(second.data["watch_id"])
        self.assertEqual((watch.project_id, watch.reason_current), ("yuanlan-p2", ""))

    def test_unknown_requests_merge_and_specific_delete_preserves_other_kind(self):
        did = self.draft(A + "，如果延期超过3个月也提醒我")
        self.orch.handle("正式投产", draft_id=did)
        self.orch.handle("另外股价涨超过20%也提醒我", draft_id=did)
        draft = self.ctx.store.get_draft(did)
        self.assertEqual([u.text for u in draft.unknown_conditions], ["延期超过3个月", "涨超过20%"])
        self.assertEqual(draft.reason, "看好它的新增产能")
        self.orch.handle("删除延期条件", draft_id=did)
        draft = self.ctx.store.get_draft(did)
        self.assertEqual([u.text for u in draft.unknown_conditions], ["涨超过20%"])
        self.assertEqual(draft.status, DraftStatus.NEEDS_CLARIFICATION)
        self.assertEqual(self.ctx.store.list_watches(self.ctx.owner_id), [])
        final = self.orch.handle("删除股价条件", draft_id=did)
        self.assertIn("watch_id", final.data)
        self.assertEqual(self.ctx.store.get_draft(did).unknown_conditions, [])

    def test_subject_conflict_stays_pending_until_registered_subject_is_confirmed(self):
        did = self.draft()
        self.orch.handle("另外帮我盯住远澜智控的精密结构件扩产项目，有收入证据时提醒我", draft_id=did)
        short = self.orch.handle("有收入证据", draft_id=did)
        self.assertNotIn("watch_id", short.data)
        draft = self.ctx.store.get_draft(did)
        self.assertIn("subject_confirmation", draft.missing_required_fields)
        resolved = self.orch.handle("保留华曦新材料的一期项目，正式投产时提醒我", draft_id=did)
        watch = self.ctx.store.get_watch(resolved.data["watch_id"])
        self.assertEqual((watch.company_id, watch.project_id, watch.reason_current),
                         ("huaxi", "huaxi-p1", "看好它的新增产能"))

    def test_model_drop_boolean_does_not_authorize_unknown_deletion(self):
        did = self.draft(A + "，如果延期超过3个月也提醒我")
        class Model:
            name = "controlled-understanding"
            def complete_json(self, *a, **kw):
                return {"intent":"create_watch", "drop_unknown_conditions":True,
                        "condition":{"mode":"production", "source_span":"正式投产"}}
        self.ctx.model = Model()
        self.orch.handle("正式投产", draft_id=did)
        draft = self.ctx.store.get_draft(did)
        self.assertEqual([u.text for u in draft.unknown_conditions], ["延期超过3个月"])
        self.assertEqual(draft.status, DraftStatus.NEEDS_CLARIFICATION)

    def test_business_admission_rejects_inconsistent_company_project(self):
        u = UnderstandingResult(subject_candidates=[SubjectCandidate(
            company_id="yuanlan", project_id="huaxi-p2")],
            condition=ConditionProposal(mode="production", supported=True))
        draft = DraftService(self.ctx).save(self.ctx.owner_id,
                    "远澜智控的年产2万吨硅碳负极材料中试线项目，正式投产时提醒我", u)
        self.assertEqual(draft.status, DraftStatus.NEEDS_CLARIFICATION)
        self.assertIn("subject_confirmation", draft.missing_required_fields)
        forged = WatchDraft(draft_id="forged-ready", owner_id=self.ctx.owner_id, status="ready",
                            resolved_company_id="yuanlan", resolved_project_id="huaxi-p2",
                            condition=WatchCondition(mode="production"))
        with self.assertRaisesRegex(ValueError, "归属不一致"):
            WatchService(self.ctx).create_from_draft(forged)
        self.assertEqual(self.ctx.store.list_watches(self.ctx.owner_id), [])

    def test_ambiguous_project_alias_does_not_choose_insertion_order(self):
        registry = SubjectRegistry()
        registry.companies = {"c":{"id":"c", "name":"测试材料", "aliases":["测试材料"]}}
        registry.projects = {pid:{"id":pid, "name":name,"company_id":"c","aliases":derive_aliases(name)}
                             for pid,name in [("p1","北区材料项目（一期）"),("p2","南区材料项目（一期）")]}
        self.assertIsNone(registry.match_project("一期项目", "c"))
        self.assertEqual(registry.match_project("北区材料项目（一期）", "c"), "p1")
        self.ctx.registry = registry
        result = Orchestrator(self.ctx).handle("帮我盯住测试材料的一期项目，正式投产时提醒我")
        self.assertNotIn("watch_id", result.data)
        draft = self.ctx.store.get_draft(result.data["draft_id"])
        self.assertIn("project", draft.missing_required_fields)

    def test_completed_draft_retry_reuses_watch_without_side_effects(self):
        did = self.draft()
        first = self.orch.handle("正式投产", draft_id=did)
        counts = lambda: {table:self.ctx.store.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                          for table in ("watch","task","check_run","notification","outbox")}
        before = counts()
        again = self.orch.handle("正式投产", draft_id=did, clarification_answer="正式投产")
        self.assertEqual(again.data["watch_id"], first.data["watch_id"])
        self.assertTrue(again.data["already_created"])
        self.assertEqual(counts(), before)

    def test_normal_creation_and_condition_correction_keep_existing_contract(self):
        first = self.orch.handle(A + "，正式投产时提醒我")
        wid = first.data["watch_id"]
        self.orch.handle("我关心的是这条产线能否贡献收入，不是投产就提醒", active_watch_id=wid)
        watch = self.ctx.store.get_watch(wid)
        self.assertEqual((watch.company_id, watch.project_id, watch.reason_current, watch.condition.mode.value, watch.version),
                         ("huaxi", "huaxi-p1", "看好它的新增产能", "income_evidence", 2))

    def test_two_cli_processes_resume_different_drafts_in_same_database(self):
        aid, bid = self.draft(A), self.draft(B)
        db = self.ctx.settings.db_path
        owner = self.ctx.owner_id
        self.ctx.close()
        env = {k:v for k,v in os.environ.items() if not k.startswith(("ZHIYUNBOX_","PYTHONPATH","PYTHONHOME"))
               and not any(term in k.upper() for term in ("API_KEY","TOKEN","SECRET","PASSWORD","CREDENTIAL"))}
        env.update(PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8", PYTHONNOUSERSITE="1",
                   ZHIYUNBOX_FRAMEWORK="builtin", ZHIYUNBOX_MODEL_PROVIDER="heuristic", ZHIYUNBOX_MEMORY="0",
                   ZHIYUNBOX_REPLAY=str(Path(self.temp.name)/"unused.json"), ZHIYUNBOX_MEMORY_DIR=str(Path(self.temp.name)/"memory"))
        ids = []
        for did, answer in [(aid,"正式投产"),(bid,"有项目收入证据")]:
            proc = subprocess.run([sys.executable,"-m","zhiyunbox.cli","--db",str(db),"--owner",owner,
                                   "--source","corpus","ask","补充草稿","--draft",did,"--answer",answer,"--json"],
                                  env=env,capture_output=True,text=True,encoding="utf-8",timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ids.append(json.loads(proc.stdout.split("--- 结构化结果 ---",1)[1])["watch_id"])
        ctx = fresh_ctx(self.temp.name, framework_mode="builtin")
        self.addCleanup(ctx.close)
        watches = [ctx.store.get_watch(wid) for wid in ids]
        self.assertEqual([(w.company_id,w.project_id,w.reason_current) for w in watches],
                         [("huaxi","huaxi-p1","看好它的新增产能"),("yuanlan","yuanlan-p2","担心客户集中风险")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
