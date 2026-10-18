"""Correct reason candidates reach memory; only provably identical thresholds merge.

No API or financial extraction: creation checks are explicit substitutes.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from zhiyunbox.app import AppContext
from zhiyunbox.models import DraftStatus, UnderstandingResult, UnknownCondition
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.services import DraftService
from zhiyunbox.understand import merge_unknown_conditions, parse_understanding, validate_user_condition

BASE = "帮我关注华曦新材料的一期项目，正式投产时提醒我。"
REASONS = [
    ("由于我需要评估新增产能兑现进度，我想持续关注这个项目。",
     "我需要评估新增产能兑现进度", "由于我需要评估新增产能兑现进度"),
    ("出于对新增订单兑现进度的持续评估需要，我想持续关注这个项目。",
     "对新增订单兑现进度的持续评估需要", "出于对新增订单兑现进度的持续评估需要"),
]


class CandidateModel:
    def __init__(self, payload):
        self.payload = payload

    def complete_json(self, *args, **kwargs):
        return copy.deepcopy(self.payload)


def context(folder):
    folder = Path(folder)
    return AppContext.load(root=folder, db_path=folder / "test.db", owner_id="reason-unknown-owner",
        corpus_dir=ROOT / "data/corpus", replay_path=folder / "unused.json",
        source_mode="corpus", model_provider="heuristic", model_profile="",
        memory_enabled=True, memory_backend="local", memory_working_dir=folder / "memory",
        framework_mode="builtin", framework_model="offline")


class ReasonUnknownFidelityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zyb-reason-unknown-")
        self.addCleanup(self.temp.cleanup)
        self.ctx = context(self.temp.name)
        self.addCleanup(self.ctx.close)
        self.orch = Orchestrator(self.ctx)
        self.orch.executor.initial_check = lambda *a, **kw: {"status": "not_run"}
        self.orch.executor.wake = lambda *a, **kw: {"status": "not_run"}

    def payload(self, reason="", span="", **extra):
        return {"intent": "create_watch", "company_ref": "华曦新材料", "project_ref": "一期项目",
                "reason": reason, "reason_source_span": span,
                "condition": {"mode": "production", "source_span": "正式投产时提醒我"}, **extra}

    def test_correct_non_discovery_reason_reaches_watch_and_memory(self):
        for phrase, reason, span in REASONS:
            with self.subTest(phrase=phrase):
                self.ctx.model = CandidateModel(self.payload(reason, span))
                reply = self.orch.handle(BASE + phrase)
                watch = self.ctx.store.get_watch(reply.data["watch_id"])
                self.assertEqual((watch.reason_current, watch.reason_source), (reason, span))
                projections = [p for p in self.ctx.store.list_projections(self.ctx.owner_id)
                               if p.watch_id == watch.watch_id and p.kind == "reason"]
                self.assertEqual(len(projections), 1)
                self.assertEqual(projections[0].reason_snapshot, reason)
                self.assertIn(reason, Path(projections[0].file_ref).read_text(encoding="utf-8"))
                hits = self.orch.memory.search(reason, watch_id=watch.watch_id, limit=10)
                self.assertTrue(any(hit["kind"] == "reason" and reason in hit["text"] for hit in hits))

    def test_reason_role_not_merely_literal_occurrence(self):
        phrase, reason, span = REASONS[0]
        for suffix, value, source in [
            (phrase, "新增产能", "新增产能"),
            ("新增产能预计五万吨。", "新增产能", "新增产能"),
            ("下面仅引用：“" + phrase + "”", reason, span),
            ("他说" + phrase, reason, span),
            ("你能否确认我是" + phrase.rstrip("。") + "？", reason, span),
            ("并不是" + phrase, reason, span),
            ("并不是由于我看好新增产能，我想持续关注这个项目。", "看好新增产能", "看好新增产能"),
            ("请按上述投产条件检查。", "正式投产", "正式投产"),
        ]:
            with self.subTest(suffix=suffix):
                text = BASE + suffix
                u = parse_understanding(self.payload(value, source), self.ctx.registry, text)
                draft = DraftService(self.ctx).save(self.ctx.owner_id, text, u)
                self.assertEqual((draft.reason, draft.reason_source_span), ("", ""))
                self.assertEqual(draft.condition.mode.value, "production")

    def test_denied_occurrence_cannot_borrow_an_affirmed_identical_phrase(self):
        text = BASE + "不是因为看好新增产能。而是因为看好新增产能才持续关注。"
        u = UnderstandingResult(reason="因为看好新增产能", reason_source_span="不是因为看好新增产能")
        checked = validate_user_condition(u, text)
        self.assertEqual(checked.reason, "")

    def test_invalid_candidate_is_not_replaced_by_another_unique_reason(self):
        text = BASE + "我看好新增产能。"
        u = UnderstandingResult(reason="一期项目", reason_source_span="一期项目")
        self.assertEqual(validate_user_condition(u, text).reason, "")
        missing = validate_user_condition(UnderstandingResult(), text)
        self.assertEqual(missing.reason, "看好新增产能")

    def test_causal_question_remains_reason_not_reminder_or_unknown(self):
        source = "由于我想知道是否产生收入"
        text = "帮我关注华曦新材料的一期项目。" + source + "，我想持续关注这个项目。"
        u = parse_understanding(self.payload("我想知道是否产生收入", source,
            question="是否产生收入", question_source_span=source,
            condition={"mode":"income_evidence", "source_span":"是否产生收入"},
            unknown=[{"text":"是否产生收入", "source_span":source}]), self.ctx.registry, text)
        draft = DraftService(self.ctx).save(self.ctx.owner_id, text, u)
        self.assertEqual(draft.reason, "我想知道是否产生收入")
        self.assertIsNone(draft.condition)
        self.assertEqual(draft.question, "")
        self.assertEqual(draft.unknown_conditions, [])
        self.assertEqual(draft.missing_required_fields, ["condition"])

    def test_actual_threshold_model_short_text_and_helper_merge_in_business(self):
        text = "帮我盯住华曦新材料的一期项目，有项目收入超过1000万元时提醒我"
        source = "有项目收入超过1000万元时提醒我"
        self.ctx.model = CandidateModel(self.payload(condition={"mode": "income_evidence", "source_span": source},
            unknown=[{"text": "超过1000万元", "source_span": source, "reason": "金额阈值本版不支持"}]))
        reply = self.orch.handle(text)
        draft = self.ctx.store.get_draft(reply.data["draft_id"])
        self.assertEqual(draft.status, DraftStatus.NEEDS_CLARIFICATION)
        self.assertEqual(len(draft.unknown_conditions), 1)
        self.assertEqual(draft.unknown_conditions[0].source_span, source)
        self.assertEqual(draft.next_question.count("超过1000万元"), 1)
        self.assertEqual(self.ctx.store.list_watches(self.ctx.owner_id), [])

    def test_threshold_comparison_amount_and_units_are_bound(self):
        phrases = ["有项目收入超过1000万元时提醒我", "收入高于0.1亿元时提醒我",
                   "收入至少1000万元时提醒我", "收入超过2000万元时提醒我",
                   "收入超过1000万美元时提醒我", "收入增长超过10%时提醒我"]
        merged = merge_unknown_conditions([UnknownCondition(text=text, source_span=text) for text in phrases])
        self.assertEqual(len(merged), 5)
        self.assertTrue(any("至少1000万元" in item.text for item in merged))
        self.assertTrue(any("2000万元" in item.text for item in merged))
        self.assertTrue(any("万美元" in item.text for item in merged))
        self.assertTrue(any("10%" in item.text for item in merged))

    def test_same_source_does_not_swallow_other_requirements(self):
        for source in ("收入超过1000万元且延期超过3个月时提醒我",
                       "收入超过1000万元或延期超过3个月时提醒我",
                       "收入超过1000万元且利润超过1000万元时提醒我"):
            with self.subTest(source=source):
                second = "延期超过3个月" if "延期" in source else "利润超过1000万元"
                items = [UnknownCondition(text="收入超过1000万元", source_span=source),
                         UnknownCondition(text=second, source_span=source),
                         UnknownCondition(text=source, source_span=source)]
                merged = merge_unknown_conditions(items)
                self.assertEqual([item.text for item in merged], [item.text for item in items])

    def test_unresolved_scope_keeps_period_and_project_requirements(self):
        phrases = ["一期项目收入超过1000万元", "二期项目收入超过1000万元",
                   "2025年收入超过1000万元", "2026年收入超过1000万元",
                   "每年收入超过1000万元", "累计收入超过1000万元"]
        merged = merge_unknown_conditions([UnknownCondition(text=text, source_span=text) for text in phrases])
        self.assertEqual([item.text for item in merged], phrases)
        scoped = [UnknownCondition(text="超过1000万元", source_span=text)
                  for text in ("2025年收入超过1000万元", "2026年收入超过1000万元")]
        self.assertEqual(len(merge_unknown_conditions(scoped)), 2)

    def test_cross_process_drafts_retain_reason_and_dedupe_only_their_own_requirements(self):
        ids = []
        for phrase, reason, span in REASONS:
            text = "帮我关注华曦新材料的一期项目。" + phrase + "有项目收入超过1000万元时提醒我"
            payload = self.payload(reason, span, condition={"mode":"income_evidence", "source_span":"有项目收入超过1000万元时提醒我"},
                unknown=[{"text":"超过1000万元", "source_span":"有项目收入超过1000万元时提醒我"}])
            ids.append(DraftService(self.ctx).save(self.ctx.owner_id, text,
                       parse_understanding(payload, self.ctx.registry, text)).draft_id)
        before_other = self.ctx.store.get_draft(ids[1]).model_dump(mode="json")
        self.ctx.close()
        env = {key:value for key,value in os.environ.items()
               if not key.startswith(("ZHIYUNBOX_", "PYTHONPATH", "PYTHONHOME"))
               and not any(term in key.upper() for term in ("API_KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL"))}
        env.update(PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8", PYTHONNOUSERSITE="1")
        script = """
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / 'tests'))
from test_reason_unknown_fidelity import context
from zhiyunbox.models import UnderstandingResult, ConditionProposal, UnknownCondition
from zhiyunbox.services import DraftService
ctx = context(sys.argv[2])
try:
    source = '收入高于0.1亿元时提醒我'
    u = UnderstandingResult(reason='我需要评估新增产能兑现进度', reason_source_span='我需要评估新增产能兑现进度',
        condition=ConditionProposal(mode='income_evidence', source_span=source),
        unknown_conditions=[UnknownCondition(text=source, source_span=source)])
    draft = DraftService(ctx).save(ctx.owner_id, source, u, draft_id=sys.argv[3])
    print(json.dumps(draft.model_dump(mode='json'), ensure_ascii=False))
finally:
    ctx.close()
"""
        completed = subprocess.run([sys.executable, "-c", script, str(ROOT), self.temp.name, ids[0]],
                                   env=env, text=True, encoding="utf-8", capture_output=True, timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        first = json.loads(completed.stdout)
        self.assertEqual(first["reason"], REASONS[0][1])
        self.assertEqual(len(first["unknown_conditions"]), 1)
        reopened = context(self.temp.name)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.store.get_draft(ids[1]).model_dump(mode="json"), before_other)
        # Explicit removal acts on only the selected draft; other draft remains pending.
        orch = Orchestrator(reopened)
        orch.executor.initial_check = lambda *a, **kw: {"status":"not_run"}
        reply = orch.handle("删除那个条件", draft_id=ids[0])
        self.assertIn("watch_id", reply.data)
        self.assertEqual(reopened.store.get_watch(reply.data["watch_id"]).reason_current, REASONS[0][1])
        self.assertEqual(reopened.store.get_draft(ids[1]).model_dump(mode="json"), before_other)


if __name__ == "__main__":
    unittest.main()
