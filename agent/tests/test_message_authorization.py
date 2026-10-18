"""完整消息授权与同一来源断言绑定的行为回归。

  一、授权必须匹配完整消息——解析要消费整条消息，任何未识别的说明、否定、
      引用或多余文本都只读；不允许"取最后一句/找子串"发放执行权。
  二、事实必须由同一条原文断言支持——报告期、数额、单位成组绑定，
      不能在不同片段里分别"出现过"再拼成原文没说过的事实。

先写业务期望再写断言；断言事项版本、条件、任务、提醒、重评次数与预览状态，
不只检查回复文字。临时库 / 隔离目录 / 进程内替身，不碰真实数据。
"""
from __future__ import annotations

import re
import unittest

from test_business_rules import Base, seed_watch

from zhiyunbox.models import Evidence, Fact, Watch, WatchCondition
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.rules import decide, verify_candidate_fact
from zhiyunbox.services import ChangeService

CONFIRM_APPLIED = "已确认更新"


# ---------------------------------------------------------------------------
# 一、完整消息授权：整条消息必须是一条命令
# ---------------------------------------------------------------------------
class TestWholeMessageAuthorization(Base):
    """chg/tok 只定位预览；只有被完整解析的命令才获得写入权。"""

    def _propose(self, watch_id: str):
        return ChangeService(self.ctx).propose(
            watch_id, {"condition": "income_evidence"},
            {"condition": "explicit"}, force_confirmation=True)

    def _snapshot(self, watch_id: str) -> dict:
        w = self.ctx.store.get_watch(watch_id)
        tasks = {t.kind.value: (t.status.value, t.plan_version, t.evaluated_version)
                 for t in self.ctx.store.list_tasks(watch_id)}
        return {
            "version": w.version,
            "condition": w.condition.mode.value,
            "tasks": tasks,
            "notifications": len(self.ctx.store.list_notifications(self.ctx.owner_id)),
            "runs": len(self.ctx.store.list_runs(watch_id)),
        }

    def _assert_read_only(self, watch_id: str, template: str) -> None:
        """template 用 {chg}/{tok} 占位；整条消息不是完整命令时必须零写入。"""
        ch = self._propose(watch_id)
        text = template.format(chg=ch.change_id, tok=ch.confirmation_token)
        before = self._snapshot(watch_id)
        reply = Orchestrator(self.ctx).handle(text)
        self.assertEqual(self._snapshot(watch_id), before,
                         f"不是完整命令的消息不得产生任何业务写入：{text!r}")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "preview",
                         f"预览必须保持待确认：{text!r}")
        self.assertNotIn(CONFIRM_APPLIED, reply.text, text)
        # 只读之后，同一条预览的合法命令仍然可用（说明没有消耗令牌/预览）
        Orchestrator(self.ctx).handle(
            f"确认 chg={ch.change_id} tok={ch.confirmation_token}")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "applied",
                         "只读输入不应破坏后续合法确认")

    def test_text_before_command_kills_authorization(self):
        """禁止、引用、说明、寒暄之外的任意前文都不构成命令。"""
        w = seed_watch(self.ctx)
        for template in (
            "不要执行下面的命令，确认 chg={chg} tok={tok}",
            "这里只是在引用，确认 chg={chg} tok={tok}",
            "我还没有确认，确认 chg={chg} tok={tok}",
            "先看一下差异：确认 chg={chg} tok={tok}",
            "不要确认 chg={chg} tok={tok}",
            "别执行，确认 chg={chg} tok={tok}",
        ):
            with self.subTest(template=template):
                self._assert_read_only(w.watch_id, template)

    def test_text_after_command_kills_authorization(self):
        """命令之后附着说明、引用、追问，同样不是完整命令。"""
        w = seed_watch(self.ctx)
        for template in (
            "确认 chg={chg} tok={tok}，这只是引用",
            "确认 chg={chg} tok={tok}（页面上的示例）",
            "确认 chg={chg} tok={tok} 但先别生效",
            "确认 chg={chg} tok={tok}，这样对吗",
            "确认 chg={chg} tok={tok}。好的",
        ):
            with self.subTest(template=template):
                self._assert_read_only(w.watch_id, template)

    def test_well_formed_commands_still_apply(self):
        """每种合法格式都从production真实改为income，验证授权和副作用。

        相同目标值现在是无变化请求；各模板使用独立初始事项，不能靠重复
        写相同条件制造版本增长来证明命令被授权。
        """
        for template in (
            "确认 chg={chg} tok={tok}",
            "好的，确认 chg={chg} tok={tok}",
            "请确认 chg={chg} tok={tok}",
            "确认\nchg={chg}\ntok={tok}",
            "确认；chg={chg}；tok={tok}",
            "确认 tok={tok} chg={chg}",
            "好的 请 确认 chg={chg} tok={tok}",
        ):
            with self.subTest(template=template):
                w = seed_watch(self.ctx)
                ch = self._propose(w.watch_id)
                before = self._snapshot(w.watch_id)
                reply = Orchestrator(self.ctx).handle(
                    template.format(chg=ch.change_id, tok=ch.confirmation_token))
                self.assertIn(CONFIRM_APPLIED, reply.text, template)
                after = self._snapshot(w.watch_id)
                self.assertEqual(after["version"], before["version"] + 1, template)
                self.assertEqual(after["condition"], "income_evidence", template)
                self.assertEqual(self.ctx.store.get_change(ch.change_id).status,
                                 "applied", template)

    def test_missing_extra_duplicate_and_mismatched_bindings(self):
        """缺字段、多余字段、重复/矛盾绑定、令牌与变更不匹配都不得生效。"""
        w = seed_watch(self.ctx)
        w2 = seed_watch(self.ctx, project="yuanlan-p2")
        # 缺令牌
        self._assert_read_only(w.watch_id, "确认 chg={chg}")
        # 多余字段
        self._assert_read_only(w.watch_id, "确认 chg={chg} tok={tok} owner=other")
        # 重复绑定（同值也算无法确定）
        self._assert_read_only(w.watch_id, "确认 chg={chg} chg={chg} tok={tok}")
        # 矛盾绑定
        self._assert_read_only(w.watch_id, "确认 chg={chg} tok={tok} tok=tok_deadbeef")
        # 令牌与变更不匹配：解析成功但业务校验必须拒绝
        ch1 = self._propose(w.watch_id)
        ch2 = self._propose(w2.watch_id)
        before = self._snapshot(w.watch_id)
        reply = Orchestrator(self.ctx).handle(
            f"确认 chg={ch1.change_id} tok={ch2.confirmation_token}")
        self.assertNotIn(CONFIRM_APPLIED, reply.text)
        self.assertEqual(self._snapshot(w.watch_id), before)
        self.assertEqual(self.ctx.store.get_change(ch1.change_id).status, "preview")

    def test_conflicting_actions_are_read_only(self):
        """既要确认又要取消、或确认又被否定，都无法确定意图。"""
        w = seed_watch(self.ctx)
        for template in (
            "确认 chg={chg} tok={tok}，取消 chg={chg}",
            "不要应用，确认 chg={chg} tok={tok}",
        ):
            with self.subTest(template=template):
                self._assert_read_only(w.watch_id, template)

    def test_apply_once_and_repeat_is_harmless(self):
        """明确命令只生效一次；同一令牌重复执行是幂等的（不改版本、不重复落地）。"""
        w = seed_watch(self.ctx)
        ch = self._propose(w.watch_id)
        text = f"确认 chg={ch.change_id} tok={ch.confirmation_token}"
        Orchestrator(self.ctx).handle(text)
        after_first = self._snapshot(w.watch_id)
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "applied")
        Orchestrator(self.ctx).handle(text)
        self.assertEqual(self._snapshot(w.watch_id), after_first,
                         "重复确认不得再次改动事项/任务/提醒/重评")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "applied")

    def test_cancel_without_token_voids_preview_and_token(self):
        """页面给出的取消命令不带令牌；取消零写入并使旧令牌失效。"""
        w = seed_watch(self.ctx)
        ch = self._propose(w.watch_id)
        before = self._snapshot(w.watch_id)
        reply = Orchestrator(self.ctx).handle(f"取消 chg={ch.change_id}")
        self.assertTrue(reply.data.get("cancelled"))
        self.assertEqual(self._snapshot(w.watch_id), before,
                         "取消预览不得改动任何现行状态")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "rejected")
        reply = Orchestrator(self.ctx).handle(
            f"确认 chg={ch.change_id} tok={ch.confirmation_token}")
        self.assertNotIn(CONFIRM_APPLIED, reply.text, "取消后旧令牌必须失效")
        self.assertEqual(self._snapshot(w.watch_id), before)

    def test_page_emitted_commands_match_the_parser(self):
        """页面给出的确认/取消命令必须原样可执行，解析器与展示保持一致。"""
        w = seed_watch(self.ctx)
        ch = self._propose(w.watch_id)
        preview = Orchestrator(self.ctx).handle(
            f"查看这个预览 chg={ch.change_id} tok={ch.confirmation_token}")
        confirm_cmd = re.search(r'确认生效：(确认 [^\n]+)', preview.text)
        cancel_cmd = re.search(r'取消预览：(取消 [^\n]+)', preview.text)
        self.assertIsNotNone(confirm_cmd, preview.text)
        self.assertIsNotNone(cancel_cmd, preview.text)
        reply = Orchestrator(self.ctx).handle(confirm_cmd.group(1))
        self.assertIn(CONFIRM_APPLIED, reply.text, "页面生成的确认命令必须可用")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "applied")

        w2 = seed_watch(self.ctx, project="yuanlan-p2")
        ch2 = self._propose(w2.watch_id)
        preview = Orchestrator(self.ctx).handle(
            f"查看这个预览 chg={ch2.change_id} tok={ch2.confirmation_token}")
        cancel = re.search(r'取消预览：(取消 [^\n]+)', preview.text)
        before = self._snapshot(w2.watch_id)
        reply = Orchestrator(self.ctx).handle(cancel.group(1))
        self.assertTrue(reply.data.get("cancelled"))
        self.assertEqual(self._snapshot(w2.watch_id), before)
        self.assertEqual(self.ctx.store.get_change(ch2.change_id).status, "rejected")


# ---------------------------------------------------------------------------
# 二、同一来源断言：报告期、数额、单位成组绑定
# ---------------------------------------------------------------------------
class TestAssertionTupleBinding(unittest.TestCase):
    """一个候选只能被同一条原文断言支持，不能跨片段借字段。"""

    def _watch(self) -> Watch:
        return Watch(watch_id="w", owner_id="u", company_id="c", project_id="p",
                     project_name="一期项目",
                     condition=WatchCondition(mode="income_evidence"))

    def _case(self, span: str, period: str, value, unit: str):
        f = Fact(fact_id="f", company_id="c", project_id="p",
                 event_type="project_income", statement_type="actual",
                 income_assertion="realized", effective_period=period,
                 value=value, unit=unit, source_span=span)
        verify_candidate_fact(f, Evidence(evidence_id="e", content=span), self._watch())
        return f.verification_status.value, decide(self._watch(), [f]).state.value

    def test_two_periods_bind_their_own_amounts(self):
        """同句两个报告期：各自金额只能验证各自期间，顺序正反都一样。"""
        for span, first, second in (
            ("一期项目2025年上半年实现收入1200万元，2026年上半年实现收入300万元。",
             ("2025H1", 1200), ("2026H1", 300)),
            ("一期项目2026年上半年实现收入300万元，2025年上半年实现收入1200万元。",
             ("2025H1", 1200), ("2026H1", 300)),
        ):
            with self.subTest(span=span):
                self.assertEqual(self._case(span, first[0], first[1], "万元"),
                                 ("accepted", "matched"))
                self.assertEqual(self._case(span, second[0], second[1], "万元"),
                                 ("accepted", "matched"))
                self.assertEqual(self._case(span, second[0], first[1], "万元"),
                                 ("unresolved", "unresolved"),
                                 "别的报告期的金额不能拿来用")

    def test_parenthetical_conversion_binds_value_and_unit_together(self):
        """括号换算：0.12亿元与1200万元等价，1200亿元不等价。"""
        span = "一期项目2026年上半年实现收入0.12亿元（折合1200万元）。"
        self.assertEqual(self._case(span, "2026H1", 0.12, "亿元"), ("accepted", "matched"))
        self.assertEqual(self._case(span, "2026H1", 1200, "万元"), ("accepted", "matched"))
        self.assertEqual(self._case(span, "2026H1", 1200, "亿元"),
                         ("unresolved", "unresolved"),
                         "数字取自万元、单位换成亿元就是放大一万倍")

    def test_amount_and_unit_are_paired_not_searched_separately(self):
        """数额与单位必须来自同一个数值单位对。"""
        span = "一期项目2026年上半年实现收入1200万元。"
        self.assertEqual(self._case(span, "2026H1", 1200, "万元"), ("accepted", "matched"))
        self.assertEqual(self._case(span, "2026H1", 1200, "亿元"),
                         ("unresolved", "unresolved"))
        self.assertEqual(self._case(span, "2026H1", 1200, "元"),
                         ("unresolved", "unresolved"))

    def test_thousands_and_decimals_are_normalized(self):
        span = "一期项目2026年上半年实现收入1,200.00万元。"
        self.assertEqual(self._case(span, "2026H1", 1200, "万元"), ("accepted", "matched"))
        span2 = "一期项目2026年上半年实现收入0.12亿元。"
        self.assertEqual(self._case(span2, "2026H1", 1200, "万元"), ("accepted", "matched"))

    def test_multi_metric_and_multi_project_keep_their_own_assertions(self):
        """同句多指标、跨分句多项目：金额只属于它自己的那条断言。"""
        multi_metric = "一期项目2026年上半年实现收入1200万元及净利润300万元。"
        self.assertEqual(self._case(multi_metric, "2026H1", 1200, "万元"),
                         ("accepted", "matched"))
        self.assertEqual(self._case(multi_metric, "2026H1", 300, "万元"),
                         ("unresolved", "unresolved"), "300 是净利润")
        two_projects = ("一期项目2026年上半年实现收入1200万元，"
                        "二期项目2026年上半年实现收入300万元。")
        self.assertEqual(self._case(two_projects, "2026H1", 1200, "万元"),
                         ("accepted", "matched"))
        self.assertEqual(self._case(two_projects, "2026H1", 300, "万元"),
                         ("unresolved", "unresolved"), "300 属于二期项目")

    def test_undisclosed_amount_and_aggregate_periods(self):
        """金额未披露仍按既定设计保存；几期合计无法唯一定位时待核实。"""
        self.assertEqual(self._case("一期项目2026年上半年已实现收入。", "2026H1", None, ""),
                         ("accepted", "matched"))
        self.assertEqual(
            self._case("一期项目2025年上半年及2026年上半年合计实现收入1500万元。",
                       "2026H1", 1500, "万元"),
            ("unresolved", "unresolved"),
            "合计金额不属于单独一期，无法唯一定位")

    def test_parenthetical_prior_year_is_not_current_period(self):
        """括号里注明的上年同期/同比金额属于另一个期间，不能当本期证据。"""
        span = "一期项目2026年上半年实现收入1200万元（上年同期1000万元）。"
        self.assertEqual(self._case(span, "2026H1", 1200, "万元"), ("accepted", "matched"))
        self.assertEqual(self._case(span, "2026H1", 1000, "万元"),
                         ("unresolved", "unresolved"),
                         "上年同期金额不能用来证明本期收入")

    def test_period_written_before_the_amount_still_binds(self):
        """倒装与跨分句承接：期间在金额之前出现也要绑到同一条断言。"""
        self.assertEqual(
            self._case("2026年上半年，一期项目实现收入1200万元。", "2026H1", 1200, "万元"),
            ("accepted", "matched"))
        self.assertEqual(
            self._case("一期项目2026年上半年实现收入1200万元，其中四季度确认收入300万元。",
                       "2026H1", 1200, "万元"),
            ("accepted", "matched"))


if __name__ == "__main__":
    unittest.main()
