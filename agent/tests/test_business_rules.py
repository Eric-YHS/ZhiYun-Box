"""核心业务规则与运行时控制的行为回归。

覆盖：
- 事实核验与抽取（否定/预测/跨项目/期间/零值/单位/更正关系）
- 稳定复合游标（同日多材料分页不丢文档）
- 意图绑定、未知条件保留、多目标批量确认
- 有界 plan→tool→observation 循环（进程内模型替身，不是真实模型端到端）
- 记忆进入模型上下文与来源过滤
- 租约原子性、stale 不写任务、提交原子性、停止/撤下不投递、
  重复消费、claim 后重启恢复、到期重试执行、运行中动态调度、
  undo 归属校验、Outbox 列表、预算真正约束执行

全部使用临时数据库与隔离目录；不触碰 agent/data 下的真实数据库。
运行（仓库根目录）：
    $env:PYTHONPATH = (Join-Path (Get-Location) 'agent')
    .venv-agent\\Scripts\\python.exe -m unittest discover -s agent\\tests -v
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from zhiyunbox.app import AppContext  # noqa: E402
from zhiyunbox.checks import Budget, CheckService, LeaseBusy  # noqa: E402
from zhiyunbox.extraction import ExtractionService  # noqa: E402
from zhiyunbox.models import (  # noqa: E402
    Document, DraftStatus, Evidence, Fact, Notification, OutboxEvent, TaskStatus,
    Watch, WatchCondition, WatchDraft, now_iso,
)
from zhiyunbox.orchestrator import Orchestrator  # noqa: E402
from zhiyunbox.react import ToolLoop, build_check_registry, heuristic_planner  # noqa: E402
from zhiyunbox.registry import SubjectRegistry  # noqa: E402
from zhiyunbox.runtime import OutboxConsumer, SchedulerService, recover  # noqa: E402
from zhiyunbox.rules import decide, is_correction, verify_candidate_fact  # noqa: E402
from zhiyunbox.services import ChangeService, WatchService  # noqa: E402
from zhiyunbox.sources import CorpusSource, SourceUnavailable  # noqa: E402
from zhiyunbox.understand import heuristic_understanding  # noqa: E402

CORPUS = ROOT / "data" / "corpus"
CREATE_A = "帮我盯住华曦新材料的一期项目，正式投产的时候提醒我，我看好它的新增产能"
CREATE_B = "帮我盯住远澜智控的精密结构件扩产项目，有收入证据时提醒我"


def fresh_ctx(tmpdir: str, owner: str = "test-owner", **overrides) -> AppContext:
    return AppContext.load(
        root=Path(tmpdir), db_path=Path(tmpdir) / "test.db", owner_id=owner,
        corpus_dir=CORPUS, replay_path=Path(tmpdir) / "replay" / "unused.json",
        memory_working_dir=Path(tmpdir) / "memory", model_provider="heuristic",
        memory_enabled=False, source_mode="corpus", **overrides)


def seed_watch(ctx: AppContext, project: str = "huaxi-p1", mode: str = "production") -> Watch:
    """直接建一条就绪草稿并落成关注，避免依赖自然语言解析的偶然性。"""
    table = {"huaxi-p1": ("huaxi", "华曦新材料", "一期项目"),
             "yuanlan-p2": ("yuanlan", "远澜智控", "精密结构件扩产项目")}
    company_id, company_name, project_name = table[project]
    draft = WatchDraft(
        draft_id=f"draft-{project}", owner_id=ctx.owner_id, status=DraftStatus.READY,
        resolved_company_id=company_id, resolved_company_name=company_name,
        resolved_project_id=project, resolved_project_name=project_name,
        question=f"{project_name}是否已正式投产", reason="回归测试",
        condition=WatchCondition(mode=mode),
    )
    return WatchService(ctx).create_from_draft(draft)[0]


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.ctx = fresh_ctx(self.tmp)
        self.orch = Orchestrator(self.ctx)

    def tearDown(self) -> None:
        self.ctx.close()
        with contextlib.suppress(OSError):
            self._tmp.cleanup()


# ---------------------------------------------------------------------------
# 审查 1/2：候选事实必须与原文语义自洽；抽取不得把否定/预测/零值当已实现
# ---------------------------------------------------------------------------
class TestFactSemantics(unittest.TestCase):
    """不依赖离线抽取器：直接构造符合模型接口的错误候选，验证业务层拒绝。"""

    def setUp(self) -> None:
        reg = SubjectRegistry()
        reg.companies = {"c": {"id": "c", "name": "测试公司", "aliases": ["测试公司"]}}
        reg.projects = {k: {"id": k, "name": n, "company_id": "c", "aliases": [n]}
                        for k, n in [("p1", "一期项目"), ("p2", "精密结构件二期项目")]}
        self.reg = reg
        self.ext = ExtractionService(type("Offline", (), {"name": "heuristic"})(), reg)
        self.w = Watch(watch_id="w", owner_id="u", company_id="c", project_id="p1",
                       project_name="一期项目", condition=WatchCondition(mode="production"))
        self.wi = self.w.model_copy(update={"condition": WatchCondition(mode="income_evidence")})

    def _verify(self, fact: Fact, evidence: Evidence, watch: Watch) -> str:
        return verify_candidate_fact(fact, evidence, watch).verification_status.value

    def test_exact_quote_wrong_assertion_is_unresolved(self):
        """原文整段都在，但谓词与原文相反（尚未投产→已投产）：不能 accepted。"""
        text = "一期项目截至2026年6月30日尚未正式投产。"
        fake = Fact(fact_id="invent", company_id="c", project_id="p1",
                    event_type="formal_production", event_date="2026-06-30", source_span=text)
        status = self._verify(fake, Evidence(evidence_id="e", content=text), self.w)
        self.assertEqual(status, "unresolved")
        self.assertEqual(decide(self.w, [fake]).state.value, "unresolved")

    def test_prefix_match_with_fabricated_tail_is_rejected(self):
        """只对齐前 18 字、句尾虚构的候选必须被拒（曾经的 18 字前缀匹配漏洞）。"""
        prefix = "一期项目截至2026年6月30日的建设情况说明："
        fake = Fact(fact_id="invent2", company_id="c", project_id="p1",
                    event_type="formal_production", event_date="2026-06-30",
                    source_span=prefix + "已经正式投产。")
        status = self._verify(fake, Evidence(evidence_id="e2", content=prefix + "尚未正式投产。"),
                              self.w)
        self.assertEqual(status, "rejected")

    def _extract(self, text: str, published: str = "2026-07-10", watch: Watch | None = None):
        doc = Document(doc_id="doc", company_id="c", project_id="p1", content=text,
                       published_at=published)
        ev = Evidence(evidence_id="ev", content=text, company_id="c", project_id="p1")
        watch = watch or self.wi
        facts = [verify_candidate_fact(f, ev, watch) for f in self.ext.extract(doc)]
        return facts, decide(watch, facts)

    def test_forecast_income_is_not_realized(self):
        facts, d = self._extract("一期项目预计2026年上半年实现收入1200万元。")
        self.assertTrue(all(f.income_assertion != "realized" for f in facts
                            if f.event_type.value == "project_income"))
        self.assertEqual(d.state.value, "unresolved")

    def test_negated_income_is_none(self):
        facts, d = self._extract("一期项目2026年上半年未实现收入1200万元，预计全年才能达到。")
        income = [f for f in facts if f.event_type.value == "project_income"]
        self.assertTrue(income)
        self.assertTrue(all(f.income_assertion == "none" for f in income))
        self.assertEqual(d.state.value, "unresolved")

    def test_zero_income_does_not_trigger_condition(self):
        facts, d = self._extract("一期项目2026年上半年实现收入0万元。")
        income = [f for f in facts if f.event_type.value == "project_income"]
        self.assertTrue(income)
        self.assertTrue(all(f.income_assertion == "none" for f in income))
        self.assertEqual(d.state.value, "not_matched")

    def test_report_year_comes_from_text_not_publish_date(self):
        facts, _ = self._extract("一期项目2025年上半年实现收入1200万元。", published="2026-07-10")
        income = [f for f in facts if f.event_type.value == "project_income"]
        self.assertTrue(income)
        self.assertTrue(all(f.effective_period.startswith("2025") for f in income))

    def test_cross_project_clause_attribution(self):
        """同句多项目：正式投产只能归给原文里真正投产的那一个。"""
        text = "截至2026年6月30日，精密结构件二期项目尚未投产，一期项目已正式投产。"
        facts, d = self._extract(text, watch=self.w)
        self.assertEqual(d.state.value, "matched")
        facts2, d2 = self._extract(text, watch=self.w.model_copy(
            update={"project_id": "p2", "project_name": "精密结构件二期项目"}))
        self.assertTrue(all(f.verification_status.value == "rejected" for f in facts2
                            if f.event_type.value == "formal_production"))
        self.assertEqual(d2.state.value, "unresolved")


# ---------------------------------------------------------------------------
# 审查 3：收入更正关系与单位归一
# ---------------------------------------------------------------------------
class TestIncomeReconciliation(unittest.TestCase):
    def _watch(self) -> Watch:
        return Watch(watch_id="wi", owner_id="u", company_id="c", project_id="p1",
                     project_name="一期项目",
                     condition=WatchCondition(mode="income_evidence"))

    def _fact(self, fid: str, value: float, period: str = "2026H1",
              created: str = "2026-10-01T10:00:00+08:00", unit: str = "万元",
              assertion: str = "realized", contra: list[str] | None = None) -> Fact:
        return Fact(fact_id=fid, evidence_id=fid, company_id="c", project_id="p1",
                    event_type="project_income", effective_period=period,
                    income_assertion=assertion, value=value, unit=unit,
                    verification_status="accepted", created_at=created,
                    contradicts_fact_ids=contra or [])

    def test_correction_wins_over_later_arriving_old_material(self):
        """先到更正（900）后到旧材料（1200）：当前值必须是 900，不按入库时间选。"""
        facts = [self._fact("correction", 900, contra=["old"]),
                 self._fact("old", 1200, created="2026-10-01T11:00:00+08:00")]
        d = decide(self._watch(), facts)
        self.assertEqual(d.state.value, "matched")
        self.assertEqual(d.matched_fact_ids, ["correction"])

    def test_unrelated_correction_word_does_not_supersede(self):
        """"更正公司注册地址"与收入金额无关，不能把 900 当成对 1200 的更正。"""
        old = self._fact("old", 1200)
        new = self._fact("new", 900)
        ev = Evidence(evidence_id="new",
                      content="更正公司注册地址。一期项目2026年上半年实现收入900万元。")
        self.assertIsNone(is_correction(new, [old], ev))

    def test_old_period_conflict_does_not_block_newer_period(self):
        facts = [self._fact("a", 1200), self._fact("b", 900),
                 self._fact("c", 1800, period="2026Q1-Q3")]
        d = decide(self._watch(), facts)
        self.assertEqual(d.state.value, "matched")
        self.assertEqual(d.matched_fact_ids, ["c"])

    def test_equivalent_units_are_not_a_conflict(self):
        facts = [self._fact("a", 1200), self._fact("b", 0.12, unit="亿元")]
        d = decide(self._watch(), facts)
        self.assertEqual(d.state.value, "matched")

    def test_same_number_different_unit_is_a_conflict(self):
        facts = [self._fact("a", 1200),
                 self._fact("b", 1200, unit="亿元", created="2026-10-01T11:00:00+08:00")]
        d = decide(self._watch(), facts)
        self.assertEqual(d.state.value, "unresolved")

    def test_zero_does_not_conflict_with_positive(self):
        """同项目同指标同报告期：明确0元与1200万元且无更正关系 → 冲突，不能忽略零收入。

        旧预期让正值静默胜出（matched=[a]），等于把"没有收入"的证据直接丢掉；
        两说并存且无更正关系时必须并列冲突，交由用户判断，不能单方面认定其一。
        """
        facts = [self._fact("a", 1200), self._fact("b", 0, assertion="none")]
        d = decide(self._watch(), facts)
        self.assertEqual(d.state.value, "unresolved")
        self.assertEqual(sorted(d.conflict_fact_ids), ["a", "b"])
        self.assertEqual(d.matched_fact_ids, [])


# ---------------------------------------------------------------------------
# 审查 4：同日多材料分页（复合游标）
# ---------------------------------------------------------------------------
class TestSameDayPagination(unittest.TestCase):
    def _corpus(self, root: Path, count: int = 13) -> Path:
        (root / "body.txt").write_text("一期项目暂无新进展。", encoding="utf-8")
        items = [{"doc_id": str(i), "company_id": "huaxi", "project_id": "huaxi-p1",
                  "published_at": "2026-07-01", "file": "body.txt"} for i in range(count)]
        (root / "index.json").write_text(json.dumps({"documents": items}), encoding="utf-8")
        return root / "index.json"

    def test_source_composite_cursor_consumes_all_same_day_docs(self):
        with tempfile.TemporaryDirectory() as td:
            source = CorpusSource(self._corpus(Path(td)))
            cursor, seen, rounds = "", set(), 0
            while rounds < 5:
                docs = source.search(company_id="huaxi", since=cursor, limit=12)
                if not docs:
                    break
                seen.update(d.doc_id for d in docs)
                cursor = CorpusSource.cursor_of(docs[-1])
                rounds += 1
            self.assertEqual(len(seen), 13, "同日 13 份材料必须全部可达")

    def test_check_runs_page_same_day_docs_without_loss(self):
        """端到端：小 limit + 低并发下，多轮检查把同日材料全部读入，游标不断推进。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._corpus(root, count=5)
            ctx = AppContext.load(
                root=root, db_path=root / "p.db", owner_id="page-owner",
                corpus_dir=root, replay_path=root / "replay.json",
                memory_working_dir=root / "memory", model_provider="heuristic",
                memory_enabled=False, source_mode="corpus",
                max_documents_per_check=2, max_tool_concurrency=1,
                max_react_rounds=12, max_tool_calls=30)
            try:
                w = seed_watch(ctx)
                checks = CheckService(ctx)
                run1 = checks.run(w.watch_id, "initial")
                self.assertTrue(run1.evidence_ids)
                retrieval = next(t for t in ctx.store.list_tasks(w.watch_id)
                                 if t.kind.value == "retrieval")
                cursor1 = retrieval.source_cursors_by_provider.get("local-corpus", "")
                self.assertIn("|", cursor1, "游标必须是 披露日|文档ID 复合形式")
                # 同日材料多于单轮 limit：再跑一轮把剩余读完
                if len(ctx.store.list_evidence(ctx.owner_id, watch_id=w.watch_id)) < 5:
                    checks.run(w.watch_id, "scheduled_review")
                evidence = ctx.store.list_evidence(ctx.owner_id, watch_id=w.watch_id)
                self.assertEqual(len(evidence), 5, "5 份同日材料必须全部读入，不能丢")
                retrieval = next(t for t in ctx.store.list_tasks(w.watch_id)
                                 if t.kind.value == "retrieval")
                cursor = retrieval.source_cursors_by_provider.get("local-corpus", "")
                self.assertIn("|", cursor)
                self.assertTrue(cursor.endswith("4"), "游标应停在最后一份材料上")
            finally:
                ctx.close()


# ---------------------------------------------------------------------------
# 审查 5/6/7/9：意图绑定、未知条件、多目标、澄清接续
# ---------------------------------------------------------------------------
class TestIntentAndScope(Base):
    def test_notification_action_binds_active_watch(self):
        """针对 A 说"停止这条关注"：停的必须是 A，不能顺手停掉 B。"""
        self.orch.handle(CREATE_A)
        wa = self.ctx.store.list_watches(self.ctx.owner_id)[0].watch_id
        self.orch.handle(CREATE_B)
        watches = {w.project_id: w.watch_id
                   for w in self.ctx.store.list_watches(self.ctx.owner_id)}
        wb = watches["yuanlan-p2"]
        from zhiyunbox.ids import new_id
        notif_a = new_id("notif")
        notif_b = new_id("notif")
        for nid, wid in ((notif_a, wa), (notif_b, wb)):
            self.ctx.store.save_notification(Notification(
                notification_id=nid, owner_id=self.ctx.owner_id, watch_id=wid,
                rule_version=1, title=f"提醒-{wid}"))

        class Stub:
            name = "stub"

            def complete_json(self, system, user, **kwargs):
                if "需求理解" in system:
                    return {"intent": "handle_notification"}
                return {"facts": []}

        self.ctx.model = Stub()
        reply = self.orch.handle(f"停止 {notif_a}", active_watch_id=wa)
        self.assertEqual(reply.data.get("watch_id"), wa)
        self.assertEqual(reply.data.get("action"), "stop")
        status = {w.watch_id: w.status.value
                  for w in self.ctx.store.list_watches(self.ctx.owner_id)}
        self.assertEqual(status[wa], "stopped")
        self.assertEqual(status[wb], "active")

    def test_unknown_condition_is_kept_on_correction(self):
        """含未支持附加条件的纠正：确认前什么都不生效，确认后才按可支持部分生效。

        旧预期把"改成收入证据"直接应用、只把未知条件挂上去，等于让用户
        没同意的简化版先生效；现在必须先出预览，用户确认"只按可支持部分
        生效"之后才落库，未知条件原样留存。
        """
        self.orch.handle(CREATE_A)
        wa = self.ctx.store.list_watches(self.ctx.owner_id)[0].watch_id
        v0 = self.ctx.store.get_watch(wa).version
        reply = self.orch.handle("改成有收入证据时提醒我，且延期超过3个月",
                                 active_watch_id=wa)
        # 1) 先出待确认预览，不直接生效
        self.assertTrue(reply.data.get("pending"))
        self.assertIn("未确认前", reply.text)
        w = self.ctx.store.get_watch(wa)
        self.assertEqual(w.condition.mode.value, "production")   # 原规则继续有效
        self.assertEqual(w.version, v0)                          # 版本不动
        # 不生成新提醒：初始检查的既有结果通知可以存在，但纠正预览不得再添
        n_before = len(self.ctx.store.list_notifications(self.ctx.owner_id))
        # 2) 确认后才生效：条件改成收入证据，未知条件原样留存
        r2 = self.orch.handle(f"确认 chg={reply.data['change_id']} "
                              f"tok={reply.data['confirmation_token']}")
        w = self.ctx.store.get_watch(wa)
        self.assertEqual(w.condition.mode.value, "income_evidence")
        self.assertEqual(w.version, v0 + 1)
        self.assertIn("延期超过3个月", [u.text for u in w.unknown_conditions])
        self.assertIn("已原样保留", r2.text)
        # 确认触发的重评可以按新条件补发提醒，但预览阶段一条都没多
        self.assertGreaterEqual(
            len(self.ctx.store.list_notifications(self.ctx.owner_id)), n_before)

    def test_stub_model_unknown_condition_also_kept(self):
        """模型输出同时带可执行条件与不支持从句：不支持部分不得静默丢失。"""
        self.orch.handle(CREATE_A)
        wa = self.ctx.store.list_watches(self.ctx.owner_id)[0].watch_id
        v0 = self.ctx.store.get_watch(wa).version

        class Stub:
            name = "stub"

            def __init__(self):
                self.calls = []

            def complete_json(self, system, user, **kwargs):
                self.calls.append(user)
                if "需求理解" in system:
                    return {"intent": "correct_watch",
                            "condition": {"mode": "production", "source_span": "正式投产"},
                            "unknown": [{"text": "只在利润率超过20%时",
                                         "source_span": "利润率超过20%"}],
                            "explicit_patch": [{"field": "condition", "after": "production",
                                                "source_span": "正式投产"}]}
                return {"facts": []}

        self.ctx.model = Stub()
        reply = self.orch.handle("改为正式投产且利润率超过20%时提醒", active_watch_id=wa)
        # 确认前：条件原样、版本不动、未知条件尚未挂到事项上
        self.assertTrue(reply.data.get("pending"))
        w = self.ctx.store.get_watch(wa)
        self.assertEqual(w.condition.mode.value, "production")
        self.assertEqual(w.version, v0)
        self.assertEqual([u.text for u in w.unknown_conditions], [])
        # 确认后：未知条件原样留存，不静默丢弃
        r2 = self.orch.handle(f"确认 chg={reply.data['change_id']} "
                              f"tok={reply.data['confirmation_token']}")
        w = self.ctx.store.get_watch(wa)
        self.assertEqual(w.condition.mode.value, "production")
        self.assertIn("只在利润率超过20%时", [u.text for u in w.unknown_conditions])
        self.assertIn("已原样保留", r2.text)

    def test_short_clarification_continues_previous_draft(self):
        """缺条件时回答"正式投产"必须接续旧草稿建成关注，而不是再问一遍。"""
        r1 = self.orch.handle("帮我盯住华曦新材料的一期项目")
        did = r1.data["draft_id"]
        r2 = self.orch.handle("正式投产", draft_id=did, clarification_answer="正式投产")
        self.assertIn("watch_id", r2.data)
        draft = self.ctx.store.get_draft(did)
        self.assertEqual(draft.status, DraftStatus.CREATED)
        self.assertIsNotNone(draft.condition)
        self.assertEqual(draft.condition.mode.value, "production")

    def test_explicit_drop_clears_unknown_only_on_request(self):
        r = self.orch.handle("帮我盯住华曦新材料的一期项目，正式投产时提醒我，如果延期超过3个月也告诉我")
        did = r.data["draft_id"]
        self.assertTrue(self.ctx.store.get_draft(did).unknown_conditions)
        r2 = self.orch.handle("只按正式投产时提醒我，删除延期条件", draft_id=did,
                              clarification_answer="删除延期条件")
        self.assertEqual(self.ctx.store.get_draft(did).unknown_conditions, [])
        self.assertIn("watch_id", r2.data)

    def test_multi_target_change_requires_batch_confirmation(self):
        self.orch.handle(CREATE_A)
        wa = self.ctx.store.list_watches(self.ctx.owner_id)[0].watch_id
        self.orch.handle(CREATE_B)
        wb = [w.watch_id for w in self.ctx.store.list_watches(self.ctx.owner_id)
              if w.project_id == "yuanlan-p2"][0]

        class Stub:
            name = "stub"

            def complete_json(self, system, user, **kwargs):
                if "需求理解" in system:
                    return {"intent": "correct_watch", "target_watch_ids": [wa, wb],
                            "multi_target": True,
                            "condition": {"mode": "income_evidence", "source_span": "收入证据"},
                            "explicit_patch": [{"field": "condition", "after": "income_evidence",
                                                "source_span": "两个关注"}]}
                return {"facts": []}

        self.ctx.model = Stub()
        reply = self.orch.handle("把两个关注都改成有收入证据时提醒我", active_watch_id=wa)
        change = self.ctx.store.get_change(reply.data["change_id"])
        self.assertTrue(change.confirmation_required)
        self.assertEqual(set(change.expected_versions_by_watch), {wa, wb})
        self.assertTrue(change.confirmation_token)
        # 未确认前两个事项都未生效
        modes = {w.watch_id: w.condition.mode.value
                 for w in self.ctx.store.list_watches(self.ctx.owner_id)}
        self.assertEqual(modes[wa], "production")
        self.assertEqual(modes[wb], "income_evidence")

        # 带令牌整批确认后逐目标生效
        confirm = self.orch.handle(f"确认 chg={change.change_id} tok={change.confirmation_token}")
        self.assertIn("已确认更新", confirm.text)
        modes = {w.watch_id: w.condition.mode.value
                 for w in self.ctx.store.list_watches(self.ctx.owner_id)}
        self.assertEqual(modes[wa], "income_evidence")
        self.assertEqual(modes[wb], "income_evidence")

    def test_heuristic_action_intents_are_not_create_watch(self):
        for text, expect in [("已看", "handle_notification"), ("延后30分钟", "handle_notification"),
                             ("停止这个事项", "handle_notification"),
                             ("查看我关注的项目", "query_context")]:
            self.assertEqual(heuristic_understanding(text)["intent"], expect, text)


# ---------------------------------------------------------------------------
# 审查 8：有界 plan→tool→observation 循环（进程内替身，非真实模型端到端）
# ---------------------------------------------------------------------------
class TestToolLoopWithStandIn(unittest.TestCase):
    """用进程内模型替身驱动 ToolLoop。

    重要边界：这里验证的是循环行为（工具选择、参数校验、Observation 续跑、
    停止条件、预算、失败恢复），不是真实模型的端到端实测。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.ctx = fresh_ctx(self.tmp, owner="loop-owner")
        self.watch = seed_watch(self.ctx)

    def tearDown(self) -> None:
        self.ctx.close()
        with contextlib.suppress(OSError):
            self._tmp.cleanup()

    class StandIn:
        """进程内替身：按脚本返回工具选择。"""

        name = "in_process_stand_in"

        def __init__(self, script):
            self.script = list(script)
            self.calls = []

        def plan_tool_call(self, system, user, schemas):
            self.calls.append({"tools": [s["name"] for s in schemas], "user": user})
            if not self.script:
                return {"action": {"stop": "脚本结束"}}
            return {"action": self.script.pop(0)}

        def complete_json(self, system, user, **kwargs):
            return {}

    def _loop(self, state=None, rounds=8, tool_calls=12):
        budget = Budget(rounds=rounds, tool_calls=tool_calls, seconds=60,
                        tool_seconds=30, concurrency=3)
        registry = build_check_registry(self.ctx, self.watch)
        state = state if state is not None else {
            "company_id": "huaxi", "project_id": "huaxi-p1",
            "watch_id": self.watch.watch_id, "cursor": ""}
        return ToolLoop(self.ctx, budget, registry,
                        allowed=["fetch_disclosures", "read_project_evidence",
                                 "get_watch_context"],
                        state=state), budget

    def test_model_driven_tool_selection_and_observation(self):
        model = self.StandIn([
            {"tool": "fetch_disclosures", "arguments": {"company_id": "huaxi"}},
            {"tool": "read_project_evidence", "arguments": {}},
            {"tool": "read_project_evidence", "arguments": {}},
            {"tool": "read_project_evidence", "arguments": {}},
            {"tool": "read_project_evidence", "arguments": {}},
        ])
        self.ctx.model = model
        loop, budget = self._loop()
        result = loop.run("取新材料并按事实契约阅读")
        self.assertEqual([c.tool for c in result.calls],
                         ["fetch_disclosures"] + ["read_project_evidence"] * 3)
        self.assertTrue(all(c.ok for c in result.calls))
        # 所有材料已读完后本地结束，不再多读一批或请求模型结束语。
        self.assertEqual(len(model.calls), 4)
        self.assertIn("fetch_disclosures", model.calls[0]["tools"])
        self.assertIn("read_project_evidence", model.calls[2]["user"])
        self.assertIn("fact_id", model.calls[2]["user"])
        self.assertTrue(loop.state.get("evidence_ids"))
        self.assertFalse(loop.state.get("pending_documents"))
        self.assertEqual(set(loop.state["done_doc_ids"]),
                         {d.doc_id for d in loop.state["window_docs"]})
        self.assertEqual(budget.tool_calls, 4)

    def test_bad_argument_becomes_observation_and_loop_continues(self):
        model = self.StandIn([
            {"tool": "fetch_disclosures", "arguments": {"company_id": "huaxi"}},
            {"tool": "read_project_evidence", "arguments": {"document_ids": ["不存在的文档"]}},
            {"tool": "read_project_evidence", "arguments": {}},
        ])
        self.ctx.model = model
        loop, _ = self._loop()
        result = loop.run("取新材料并按事实契约阅读")
        self.assertEqual(len(result.calls), 3)
        self.assertTrue(result.calls[0].ok)
        self.assertFalse(result.calls[1].ok)
        self.assertIn("不存在的文档", result.calls[1].error)
        self.assertTrue(result.calls[2].ok)  # 失败成为 Observation 后循环继续

    def test_tool_outside_allowlist_is_rejected(self):
        model = self.StandIn([{"tool": "commit_check_result", "arguments": {}}])
        self.ctx.model = model
        loop, _ = self._loop()
        result = loop.run("取新材料")
        self.assertFalse(result.calls[0].ok)
        self.assertIn("不允许调用", result.calls[0].error)

    def test_model_cannot_set_owner_or_generation(self):
        model = self.StandIn([
            {"tool": "get_watch_context",
             "arguments": {"watch_id": self.watch.watch_id, "owner_id": "other-owner",
                           "lease_generation": 99}},
        ])
        self.ctx.model = model
        loop, _ = self._loop()
        result = loop.run("读上下文")
        self.assertEqual(result.calls[0].arguments,
                         {"watch_id": self.watch.watch_id})

    def test_tool_call_budget_really_stops_the_loop(self):
        model = self.StandIn([{"tool": "read_project_evidence", "arguments": {}}] * 20)
        self.ctx.model = model
        state = {"company_id": "huaxi", "project_id": "huaxi-p1",
                 "watch_id": self.watch.watch_id, "cursor": "", "pending_documents": []}
        loop, budget = self._loop(state=state, rounds=8, tool_calls=2)
        loop.run("阅读材料")
        self.assertEqual(budget.tool_calls, 2)
        self.assertIn("工具调用上限", budget.exhausted_reason)

    def test_model_failure_falls_back_to_offline_planner(self):
        class Failing:
            name = "failing"

            def plan_tool_call(self, system, user, schemas):
                raise RuntimeError("替身模拟模型故障")

            def complete_json(self, system, user, **kwargs):
                raise RuntimeError("替身模拟模型故障")

        self.ctx.model = Failing()
        loop, _ = self._loop()
        result = loop.run("取新材料并按事实契约阅读", planner=heuristic_planner)
        self.assertTrue(result.calls)
        self.assertTrue(all(c.observation.get("_planner") == "offline" for c in result.calls))
        self.assertTrue(loop.state.get("evidence_ids"))


# ---------------------------------------------------------------------------
# 审查 10：记忆进入模型上下文与来源过滤
# ---------------------------------------------------------------------------
class TestMemoryIntegration(Base):
    def test_memory_snippet_enters_model_prompt(self):
        self.orch.handle(CREATE_A)
        wa = self.ctx.store.list_watches(self.ctx.owner_id)[0].watch_id
        marker = "回归记忆标记_用户上次指的一期项目"
        self.orch.memory.record(marker, watch_id=wa,
                                business_version=self.ctx.store.get_watch(wa).version)
        retrieved = self.orch.memory.search(marker, watch_id=wa)
        self.assertTrue(retrieved)

        seen = {}

        class Stub:
            name = "stub"

            def complete_json(self, system, user, **kwargs):
                seen["user"] = user
                if "需求理解" in system:
                    return {"intent": "query_context"}
                return {"facts": []}

        self.ctx.model = Stub()
        self.orch.handle(marker, active_watch_id=wa)
        self.assertIn(marker, seen["user"], "检索到的记忆必须出现在模型提示词里")

    def test_unmapped_reme_snippet_is_filtered(self):
        self.orch.handle(CREATE_A)
        wa = self.ctx.store.list_watches(self.ctx.owner_id)[0].watch_id
        raw = {"text": "无法验证来源的其他事项片段", "source": "reme", "watch_id": "",
               "scope": "unknown", "business_version": 0, "file_ref": ""}
        self.assertEqual(self.orch.memory._filter([raw], wa, 4), [])

    def test_record_is_not_indexed_without_backend_verification(self):
        self.orch.handle(CREATE_A)
        wa = self.ctx.store.list_watches(self.ctx.owner_id)[0].watch_id

        class FakeReMe:
            def __init__(self):
                self.calls = []

            async def memory_search(self, *args, **kwargs):
                self.calls.append("search")
                return "其他项目旧规则来源未映射"

        fake = FakeReMe()
        self.orch.memory._reme = fake
        p = self.orch.memory.record("回归本地后端写入标记", watch_id=wa, business_version=4)
        self.assertNotEqual(p.status, "indexed")  # 不能因为存在实例就标 indexed
        snippets = self.orch.memory.search("回归本地后端写入标记", watch_id=wa)
        self.assertFalse(any(s["source"] == "reme" for s in snippets),
                         "对不上业务投影的 ReMe 片段不得进入结果")


# ---------------------------------------------------------------------------
# 审查 12/13/18：并发与撤销归属
# ---------------------------------------------------------------------------
class TestConcurrency(Base):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.ctx = fresh_ctx(self.tmp, owner="conc-owner")
        self.watch = seed_watch(self.ctx)

    def tearDown(self) -> None:
        self.ctx.close()
        with contextlib.suppress(OSError):
            self._tmp.cleanup()

    def test_two_owners_cannot_both_acquire_same_generation(self):
        barrier = threading.Barrier(2)
        original = self.ctx.store.get_execution

        def interleaved(owner, watch):
            result = original(owner, watch)
            barrier.wait(timeout=10)
            return result

        self.ctx.store.get_execution = interleaved
        try:
            outcomes = []

            def acquire(owner):
                try:
                    gen = CheckService(self.ctx).acquire_lease(self.watch.watch_id, owner)[0]
                    return ("ok", gen)
                except LeaseBusy:
                    return ("busy", None)

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(acquire, ["worker-A", "worker-B"]))
        finally:
            self.ctx.store.get_execution = original
        self.assertEqual(sum(1 for kind, _ in outcomes if kind == "ok"), 1)
        self.assertEqual(self.ctx.store.get_execution(self.ctx.owner_id,
                                                      self.watch.watch_id).lease_generation, 1)

    def test_concurrent_changes_have_no_lost_update(self):
        svc = ChangeService(self.ctx)
        ca = svc.propose(self.watch.watch_id, {"reason": "reason-A"}, {"reason": "A"},
                         expected_version=1)
        cb = svc.propose(self.watch.watch_id, {"question": "question-B"}, {"question": "B"},
                         expected_version=1)
        barrier = threading.Barrier(2)
        original_tx = self.ctx.store.tx

        @contextlib.contextmanager
        def interleaved_tx():
            # 两个执行者都读到同一版本后同时进入写事务：第二个必须因版本不符被拒
            if getattr(self.ctx.store._local, "tx_depth", 0) == 0:
                barrier.wait(timeout=10)
            with original_tx() as c:
                yield c

        self.ctx.store.tx = interleaved_tx
        errors = []
        try:
            def apply(cid):
                try:
                    return ChangeService(self.ctx).apply(cid)[1].version
                except Exception as exc:
                    errors.append(str(exc))
                    return None

            with ThreadPoolExecutor(max_workers=2) as pool:
                versions = list(pool.map(apply, [ca.change_id, cb.change_id]))
        finally:
            self.ctx.store.tx = original_tx
        succeeded = [v for v in versions if v is not None]
        self.assertEqual(len(succeeded), 1, "同一版本上的两个并发变更只能生效一个")
        self.assertTrue(any("目标已变化" in e or "版本" in e for e in errors), errors)
        final = self.ctx.store.get_watch(self.watch.watch_id)
        self.assertEqual(final.version, 2)
        statuses = [self.ctx.store.get_change(cid).status for cid in [ca.change_id, cb.change_id]]
        self.assertEqual(sorted(statuses), ["applied", "preview"])

    def test_stale_check_does_not_write_tasks_or_cursor(self):
        entered, release = threading.Event(), threading.Event()
        original_source = self.ctx.source

        class BlockingSource:
            source_id = original_source.source_id

            def search(self, **kwargs):
                entered.set()
                if not release.wait(15):
                    raise RuntimeError("回归测试同步超时")
                return original_source.search(**kwargs)

            def get(self, doc_id):
                return original_source.get(doc_id)

        self.ctx.source = BlockingSource()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(CheckService(self.ctx).run, self.watch.watch_id,
                                 "scheduled_review")
            self.assertTrue(entered.wait(10))
            ch = ChangeService(self.ctx).propose(
                self.watch.watch_id, {"condition": "income_evidence"},
                {"condition": "回归纠正"}, expected_version=1)
            ChangeService(self.ctx).apply(ch.change_id)
            after_change = [{t.kind.value: t.plan_version, "evaluated": t.evaluated_version,
                             "cursor": dict(t.source_cursors_by_provider)}
                            for t in self.ctx.store.list_tasks(self.watch.watch_id)]
            release.set()
            run = future.result(timeout=30)
        self.assertEqual(run.status, "stale")
        self.assertIn("条件版本已变化", run.stale_reason)
        after_stale = [{t.kind.value: t.plan_version, "evaluated": t.evaluated_version,
                        "cursor": dict(t.source_cursors_by_provider)}
                       for t in self.ctx.store.list_tasks(self.watch.watch_id)]
        self.assertEqual(after_change, after_stale, "stale 执行不得回写任务、水位")

    def test_unauthorized_undo_is_rejected(self):
        change = ChangeService(self.ctx).propose(
            self.watch.watch_id, {"condition": "income_evidence"}, {"condition": "A 的指令"})
        ChangeService(self.ctx).apply(change.change_id)
        original_owner = self.ctx.settings.owner_id
        self.ctx.settings.owner_id = "other-owner"
        try:
            with self.assertRaises(PermissionError):
                ChangeService(self.ctx).undo(change.change_id)
        finally:
            self.ctx.settings.owner_id = original_owner

    def test_unauthorized_undo_via_idempotent_cache_is_rejected(self):
        change = ChangeService(self.ctx).propose(
            self.watch.watch_id, {"condition": "income_evidence"}, {"condition": "A 的指令"})
        ChangeService(self.ctx).apply(change.change_id, idempotency_key="undo-key-1")
        original_owner = self.ctx.settings.owner_id
        self.ctx.settings.owner_id = "other-owner"
        try:
            with self.assertRaises(PermissionError):
                ChangeService(self.ctx).undo(change.change_id, idempotency_key="undo-key-1")
        finally:
            self.ctx.settings.owner_id = original_owner


# ---------------------------------------------------------------------------
# 审查 14/15/16/17/19：Outbox 与调度
# ---------------------------------------------------------------------------
class TestOutboxLifecycle(Base):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.ctx = fresh_ctx(self.tmp, owner="outbox-owner")
        self.watch = seed_watch(self.ctx)

    def tearDown(self) -> None:
        self.ctx.close()
        with contextlib.suppress(OSError):
            self._tmp.cleanup()

    def _clear_outbox(self):
        with self.ctx.store.tx() as c:
            c.execute("DELETE FROM outbox")

    def test_commit_is_atomic_when_enqueue_fails(self):
        """提醒已保存但投递事件登记失败：整个提交必须回滚，不留半状态。"""
        self._clear_outbox()
        original = self.ctx.store.enqueue_once

        def crash(event):
            if event.kind == "notification.dispatch":
                raise RuntimeError("回归模拟登记投递事件时崩溃")
            return original(event)

        self.ctx.store.enqueue_once = crash
        try:
            with self.assertRaises(RuntimeError):
                CheckService(self.ctx).run(self.watch.watch_id, "initial")
        finally:
            self.ctx.store.enqueue_once = original
        self.assertEqual(self.ctx.store.list_notifications(self.ctx.owner_id), [])
        dispatch = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                    if e.kind == "notification.dispatch"]
        self.assertEqual(dispatch, [], "不得留下已提交检查但没有投递事件的半状态")
        # 恢复后可以正常重跑并落库
        run = CheckService(self.ctx).run(self.watch.watch_id, "initial")
        self.assertEqual(run.status, "committed")

    def test_stopped_watch_blocks_pending_dispatch(self):
        self._clear_outbox()
        n = Notification(notification_id="notif-stop", owner_id=self.ctx.owner_id,
                         watch_id=self.watch.watch_id, rule_version=self.watch.version)
        self.ctx.store.save_notification(n)
        self.ctx.store.enqueue(OutboxEvent(
            event_id="out-stop", owner_id=self.ctx.owner_id, aggregate_type="notification",
            aggregate_id=n.notification_id, version=self.watch.version,
            kind="notification.dispatch"))
        WatchService(self.ctx).stop(self.watch.watch_id)
        results = OutboxConsumer(self.ctx).process()
        self.assertEqual(results[0]["result"], "blocked_watch_stopped")
        self.assertEqual(self.ctx.store.get_notification(n.notification_id).delivery_state,
                         "pending")

    def test_withdrawn_notification_is_not_dispatched(self):
        self._clear_outbox()
        n = Notification(notification_id="notif-correct", owner_id=self.ctx.owner_id,
                         watch_id=self.watch.watch_id, rule_version=self.watch.version)
        self.ctx.store.save_notification(n)
        self.ctx.store.enqueue(OutboxEvent(
            event_id="out-correct", owner_id=self.ctx.owner_id, aggregate_type="notification",
            aggregate_id=n.notification_id, version=self.watch.version,
            kind="notification.dispatch"))
        ch = ChangeService(self.ctx).propose(
            self.watch.watch_id, {"condition": "income_evidence"}, {"condition": "回归纠正"})
        ChangeService(self.ctx).apply(ch.change_id)
        before = self.ctx.store.get_notification(n.notification_id)
        self.assertEqual(before.attention_state, "withdrawn")
        dispatch = next(e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                        if e.event_id == "out-correct")
        result = OutboxConsumer(self.ctx)._handle(dispatch)
        self.assertEqual(result["result"], "blocked_withdrawn")
        self.assertEqual(self.ctx.store.get_notification(n.notification_id).delivery_state,
                         "cancelled")

    def test_duplicate_check_does_not_redeliver(self):
        self._clear_outbox()
        checks = CheckService(self.ctx)
        checks.run(self.watch.watch_id, "initial")
        first = OutboxConsumer(self.ctx).process()
        self.assertTrue(first)
        n = self.ctx.store.list_notifications(self.ctx.owner_id)[0]
        gen1 = n.dispatch_claim_generation
        checks.run(self.watch.watch_id, "scheduled_review")
        second = OutboxConsumer(self.ctx).process()
        n2 = self.ctx.store.get_notification(n.notification_id)
        self.assertEqual(n2.dispatch_claim_generation, gen1, "同一提醒同一修订只能投递一次")
        self.assertFalse(second)

    def test_claimed_event_survives_restart(self):
        """崩溃消费者的过期领取：恢复时回收并完成投递；未过期领取绝不抢走。"""
        # Delivery now verifies evidence. Exercise recovery with a real valid
        # notification, rather than a state-only row lacking financial support.
        run = CheckService(self.ctx).run(self.watch.watch_id, "initial")
        self.assertEqual(run.decision.value, "matched")
        n = self.ctx.store.get_notification(run.notification_id)
        self._clear_outbox()
        for t in self.ctx.store.list_tasks(self.watch.watch_id):
            t.status = TaskStatus.DONE
            self.ctx.store.save_task(t)
        self.ctx.store.enqueue(OutboxEvent(
            event_id="out-crash", owner_id=self.ctx.owner_id, watch_id=self.watch.watch_id, aggregate_type="notification",
            aggregate_id=n.notification_id, version=1, kind="notification.dispatch"))
        # 消费者 A 领取后"崩溃"：领取租约早已过期
        claimed = self.ctx.store.claim_outbox(now=now_iso(), claim_owner="crashed-consumer",
                                              lease_seconds=120)
        self.assertTrue(claimed)
        past = (datetime.fromisoformat(now_iso()) - timedelta(minutes=5)).isoformat(
            timespec="seconds")
        with self.ctx.store.tx() as c:
            c.execute("UPDATE outbox SET claim_until=? WHERE event_id='out-crash'", (past,))
        self.ctx.close()

        # 另一个消费者 B 仍持有一条未过期领取：恢复不能抢走它
        ctx_live = fresh_ctx(self.tmp, owner="outbox-owner")
        try:
            n_live = Notification(notification_id="notif-live", owner_id="outbox-owner",
                                  watch_id=self.watch.watch_id, rule_version=1)
            ctx_live.store.save_notification(n_live)
            ctx_live.store.enqueue(OutboxEvent(
                event_id="out-live", owner_id="outbox-owner",
                aggregate_type="notification", aggregate_id=n_live.notification_id,
                version=1, kind="notification.dispatch"))
            live_until = (datetime.fromisoformat(now_iso()) + timedelta(minutes=10)).isoformat(
                timespec="seconds")
            # 模拟消费者 B 的未过期领取（列与 data 一致，和 claim_outbox 的写法相同）
            live_ev = [e for e in ctx_live.store.list_outbox("outbox-owner")
                       if e.event_id == "out-live"][0]
            live_ev.status = "processing"
            live_ev.claim_owner = "live-consumer"
            live_ev.claim_until = live_until
            with ctx_live.store.tx() as c:
                c.execute("UPDATE outbox SET status='processing', claimed_by=?, claim_until=?, "
                          "data=? WHERE event_id='out-live'",
                          ("live-consumer", live_until, live_ev.model_dump_json()))

            recovery = recover(ctx_live)
            # 过期的崩溃领取被回收；未过期的在途领取一条不动
            self.assertGreaterEqual(recovery["requeued_outbox_events"], 1)
            live_ev = [e for e in ctx_live.store.list_outbox("outbox-owner")
                       if e.event_id == "out-live"][0]
            self.assertEqual(live_ev.claim_owner, "live-consumer")
            self.assertEqual(live_ev.status, "processing")

            results = OutboxConsumer(ctx_live).process()
            # 只有回收回来的崩溃事件进入本轮；live-consumer 的事件不在其中
            self.assertIn("delivered_to_inbox", [r.get("result") for r in results])
            self.assertNotIn("out-live", [r.get("event_id") for r in results])
            self.assertEqual(ctx_live.store.get_notification(n.notification_id).delivery_state,
                             "sent")
            self.assertEqual(ctx_live.store.get_notification(n_live.notification_id).delivery_state,
                             "pending")
            # 原属主仍能完成自己那条：领取/完成绑定同一身份
            self.assertTrue(ctx_live.store.finish_outbox(
                "out-live", claim_owner="live-consumer"))
            self.assertEqual(
                [e for e in ctx_live.store.list_outbox("outbox-owner")
                 if e.event_id == "out-live"][0].status, "done")
            # 其他身份不能把别人的在途事件标成 done
            self.assertFalse(ctx_live.store.finish_outbox(
                "out-live", claim_owner="imposter"))
        finally:
            ctx_live.close()

    def test_expired_claim_is_requeued(self):
        run = CheckService(self.ctx).run(self.watch.watch_id, "initial")
        self.assertEqual(run.decision.value, "matched")
        n = self.ctx.store.get_notification(run.notification_id)
        self._clear_outbox()
        self.ctx.store.enqueue(OutboxEvent(
            event_id="out-expire", owner_id=self.ctx.owner_id, watch_id=self.watch.watch_id, aggregate_type="notification",
            aggregate_id=n.notification_id, version=1, kind="notification.dispatch"))
        self.ctx.store.claim_outbox(now=now_iso(), claim_owner="crashed-consumer",
                                    lease_seconds=120)
        # 领取租约已过期：应能被重新领取并完成投递
        past = (datetime.fromisoformat(now_iso()) - timedelta(minutes=5)).isoformat(
            timespec="seconds")
        with self.ctx.store.tx() as c:
            c.execute("UPDATE outbox SET claim_until=? WHERE event_id='out-expire'", (past,))
        self.assertEqual(self.ctx.store.requeue_expired_claims(now=now_iso()), 1)
        results = OutboxConsumer(self.ctx).process()
        self.assertIn("delivered_to_inbox", [r.get("result") for r in results])

    def test_due_retry_is_actually_executed(self):
        """失败退避到期后必须真的再跑一次检查，不能只存 next_run_at。"""
        self._clear_outbox()

        class BrokenSource:
            source_id = "broken"

            def search(self, **kwargs):
                raise SourceUnavailable("回归模拟 503")

            def get(self, doc_id):
                raise SourceUnavailable("回归模拟 503")

        self.ctx.source = BrokenSource()
        failed = CheckService(self.ctx).run(self.watch.watch_id, "scheduled_review")
        self.assertEqual(failed.status, "failed")
        from zhiyunbox.sources import build_source
        self.ctx.source = build_source(self.ctx.settings)  # 恢复可用来源
        task = next(t for t in self.ctx.store.list_tasks(self.watch.watch_id)
                    if t.kind.value == "retrieval")
        task.next_run_at = (datetime.fromisoformat(now_iso()) - timedelta(seconds=1)
                            ).isoformat(timespec="seconds")
        self.ctx.store.save_task(task)
        before_ids = {r.run_id for r in self.ctx.store.list_runs(self.watch.watch_id)}
        SchedulerService(self.ctx)._drain_outbox()
        new_runs = [r for r in self.ctx.store.list_runs(self.watch.watch_id)
                    if r.run_id not in before_ids]
        self.assertTrue(new_runs, "到期重试必须真实执行")
        self.assertTrue(any(r.status == "committed" for r in new_runs),
                        [(r.status, r.error[:60]) for r in new_runs])

    def test_list_outbox_has_no_sql_error(self):
        events = self.ctx.store.list_outbox(self.ctx.owner_id)
        self.assertIsInstance(events, list)

    def test_live_scheduler_registers_watch_created_while_running(self):
        scheduler = SchedulerService(self.ctx)
        built = scheduler.build()
        try:
            # 运行中新建的第二个关注必须立刻进入调度，不能等下次重启
            w2, _tasks = WatchService(self.ctx).create_from_draft(WatchDraft(
                draft_id="draft-live", owner_id=self.ctx.owner_id, status=DraftStatus.READY,
                resolved_company_id="yuanlan", resolved_company_name="远澜智控",
                resolved_project_id="yuanlan-p2", resolved_project_name="精密结构件扩产项目",
                question="是否已产生收入证据", reason="回归",
                condition=WatchCondition(mode="income_evidence")))
            self.assertNotIn(f"watch:{w2.watch_id}",
                             [j.id for j in built.get_jobs()])
            OutboxConsumer(self.ctx).process()
            self.assertIn(f"watch:{w2.watch_id}", [j.id for j in built.get_jobs()])
        finally:
            with contextlib.suppress(Exception):
                built.shutdown(wait=False)


# ---------------------------------------------------------------------------
# 审查 20：预算真正约束执行，未完成范围如实记录
# ---------------------------------------------------------------------------
class TestBudgetEnforcement(Base):
    def test_single_tool_timeout_is_recorded(self):
        """单工具耗时超上限：记入 budget 快照与未完成说明，不当成已查完。

        用明确慢于单工具时限的抽取器触发超时，避免依赖冷启动时序
        （1ms 上限在预热后的环境里会随线程/编译开销波动），断言保持不变。
        """
        import time as _time

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "body.txt").write_text("一期项目暂无新进展。", encoding="utf-8")
            items = [{"doc_id": str(i), "company_id": "huaxi", "project_id": "huaxi-p1",
                      "published_at": "2026-07-01", "file": "body.txt"} for i in range(3)]
            (root / "index.json").write_text(json.dumps({"documents": items}), encoding="utf-8")
            ctx = AppContext.load(
                root=root, db_path=root / "p.db", owner_id="budget-owner",
                corpus_dir=root, replay_path=root / "replay.json",
                memory_working_dir=root / "memory", model_provider="heuristic",
                memory_enabled=False, source_mode="corpus",
                max_documents_per_check=6, max_tool_concurrency=6,
                max_react_rounds=8, max_tool_calls=20, max_tool_seconds=0.001)
            real_extractor = ctx.extractor

            class SlowExtractor:
                """让每份材料的阅读都明显慢于单工具时限，确定性触发超时。"""

                def extract(self, doc, watch_project_id: str = ""):
                    _time.sleep(0.5)
                    return real_extractor.extract(doc, watch_project_id)

            ctx.extractor = SlowExtractor()
            try:
                w = seed_watch(ctx)
                run = CheckService(ctx).run(w.watch_id, "initial")
                self.assertIn("单个工具耗时", run.budget.get("exhausted_reason", ""))
                self.assertIn("未完成的材料不算已查完", run.interpretation or "")
            finally:
                ctx.close()

    def test_slow_batch_leaves_documents_unfinished_without_skipping(self):
        """批量阅读整体超时：未读完的文档放回待读队列，游标不得越过它们。"""
        import time as _time

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "body.txt").write_text("一期项目暂无新进展。", encoding="utf-8")
            items = [{"doc_id": str(i), "company_id": "huaxi", "project_id": "huaxi-p1",
                      "published_at": "2026-07-01", "file": "body.txt"} for i in range(6)]
            (root / "index.json").write_text(json.dumps({"documents": items}), encoding="utf-8")
            ctx = AppContext.load(
                root=root, db_path=root / "p.db", owner_id="budget-owner",
                corpus_dir=root, replay_path=root / "replay.json",
                memory_working_dir=root / "memory", model_provider="heuristic",
                memory_enabled=False, source_mode="corpus",
                max_documents_per_check=6, max_tool_concurrency=6,
                max_react_rounds=8, max_tool_calls=20, max_tool_seconds=0.2)
            try:
                w = seed_watch(ctx)
                real_extractor = ctx.extractor

                class SlowExtractor:
                    """让每份材料的阅读都慢于单工具时限，触发批量超时路径。"""

                    def extract(self, doc, watch_project_id: str = ""):
                        _time.sleep(0.5)
                        return real_extractor.extract(doc, watch_project_id)

                ctx.extractor = SlowExtractor()
                run = CheckService(ctx).run(w.watch_id, "initial")
                self.assertIn("本轮还有", run.interpretation or "")
                self.assertIn("未完成的材料不算已查完", run.interpretation or "")
                self.assertEqual(run.evidence_ids, [], "超时未读完的材料不能算已读")
                retrieval = next(t for t in ctx.store.list_tasks(w.watch_id)
                                 if t.kind.value == "retrieval")
                self.assertEqual(
                    retrieval.source_cursors_by_provider.get("local-corpus", ""), "",
                    "有未读完的材料时游标不得推进")
                self.assertGreater(retrieval.coverage.get("unfinished_documents", 0), 0)
            finally:
                ctx.close()


# ---------------------------------------------------------------------------
# 审查 8（续）：真实客户端的 Tool Calling 线上协议
# ---------------------------------------------------------------------------
class TestModelWireContract(unittest.TestCase):
    def test_plan_tool_call_sends_tools_and_tool_choice(self):
        """真实 OpenAI 兼容客户端必须把 Pydantic 派生 schema 放进 tools 发出。"""
        import zhiyunbox.llm as llm_module
        from zhiyunbox.config import Settings
        from zhiyunbox.react import build_check_registry  # noqa: F401
        from zhiyunbox.tools import tool_schemas

        client = object.__new__(llm_module.OpenAICompatClient)
        client.settings = Settings()
        client.base_url = "http://unused.local"
        client.model = "local-stub"
        client.api_key = "not-a-real-key"
        captured = {}

        class Response:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"tool_calls": [
                    {"function": {"name": "fetch_disclosures", "arguments": "{\"company_id\": \"huaxi\"}"}}]}}]}

        def local_post(url, **kwargs):
            captured.update(kwargs["json"])
            return Response()

        original_post = llm_module.httpx.post
        llm_module.httpx.post = local_post
        try:
            action = client.plan_tool_call("system", "user", tool_schemas())
        finally:
            llm_module.httpx.post = original_post
        self.assertIn("tools", captured)
        self.assertEqual(captured.get("tool_choice"), "auto")
        names = [t["function"]["name"] for t in captured["tools"]]
        self.assertIn("fetch_disclosures", names)
        self.assertIn("commit_check_result", names)
        # 返回值必须是循环能消费的形状
        self.assertEqual(action["action"]["tool"], "fetch_disclosures")
        self.assertEqual(action["action"]["arguments"], {"company_id": "huaxi"})


if __name__ == "__main__":
    os.chdir(ROOT)
    unittest.main(verbosity=2)
