"""General CLI follow-ups preserve actual business state and effective context."""
import contextlib
import io
import tempfile
import unittest
from unittest.mock import patch

from test_business_rules import fresh_ctx, seed_watch
from test_coverage_and_authorization import LocalSource
from zhiyunbox import cli
from zhiyunbox.models import WatchStatus
from zhiyunbox.orchestrator import AgentReply, Orchestrator
from zhiyunbox.services import ChangeService, WatchService


class GeneralContinuation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = fresh_ctx(self.temp.name, model_profile="", framework_mode="builtin", framework_model="offline")
        self.addCleanup(self.ctx.close)
        self.ctx.source = LocalSource([])
        self.watch = seed_watch(self.ctx)

    def command(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.main(cli._context_args(self.ctx) + list(args))
        return code, output.getvalue()

    def apply(self, reason):
        change = ChangeService(self.ctx).propose(self.watch.watch_id, {"reason": reason}, {"reason": reason})
        return ChangeService(self.ctx).apply(change.change_id)[0]

    def test_real_undo_offers_contextual_view_and_one_schedule_without_running_it(self):
        change = self.apply("关注现金回收")
        runs = len(self.ctx.store.list_runs(self.watch.watch_id))
        code, text = self.command("undo", change.change_id)
        self.assertEqual(code, 0)
        self.assertIn("已撤销", text)
        self.assertIn("查看事项：", text)
        self.assertEqual(text.count("启动本用户调度（15分钟）："), 1)
        self.assertIn("本用户活动事项的到期任务与队列补办", text)
        self.assertNotIn("重评已完成", text)
        self.assertEqual(self.ctx.store.get_watch(self.watch.watch_id).version, 3)
        self.assertEqual(self.ctx.store.get_change(change.change_id).status, "undone")
        self.assertEqual(len(self.ctx.store.list_runs(self.watch.watch_id)), runs)
        action = ("serve", "--seconds", "900")
        args = cli.build_parser().parse_args(cli._context_args(self.ctx) + list(action))
        self.assertEqual((args.db, args.owner, args.source, args.provider, args.seconds),
                         (str(self.ctx.settings.db_path), self.ctx.owner_id, "corpus", "heuristic", 900))

    def test_conflict_and_repeated_undo_do_not_get_success_continuation(self):
        old = self.apply("关注现金回收")
        current = self.apply("关注订单稳定性")
        code, text = self.command("undo", old.change_id)
        self.assertEqual(code, 2)
        self.assertIn("存在冲突", text)
        self.assertNotIn("启动本用户调度", text)
        self.assertNotIn("查看事项：", text)
        self.assertEqual(self.command("undo", current.change_id)[0], 0)
        code, text = self.command("undo", current.change_id)
        self.assertEqual(code, 1)
        self.assertNotIn("启动本用户调度", text)

    def test_stopped_undo_views_history_and_resume_already_active_preserves_version(self):
        WatchService(self.ctx).stop(self.watch.watch_id)
        change = self.apply("关注成本改善")
        code, text = self.command("undo", change.change_id)
        self.assertEqual(code, 0)
        self.assertIn("查看事项：", text)
        self.assertNotIn("启动本用户调度", text)
        self.assertEqual(self.ctx.store.get_watch(self.watch.watch_id).status, WatchStatus.STOPPED)
        code, text = self.command("resume", self.watch.watch_id)
        self.assertEqual(code, 0)
        self.assertIn("当前为进行中", text)
        self.assertIn("启动本用户调度", text)
        before = self.ctx.store.get_watch(self.watch.watch_id).model_dump_json()
        pending = [e.model_dump_json() for e in self.ctx.store.list_outbox(self.ctx.owner_id)]
        code, text = self.command("resume", self.watch.watch_id)
        self.assertEqual(code, 0)
        self.assertIn("当前为进行中", text)
        self.assertNotIn("重新排队", text)
        self.assertEqual(self.ctx.store.get_watch(self.watch.watch_id).model_dump_json(), before)
        self.assertEqual([e.model_dump_json() for e in self.ctx.store.list_outbox(self.ctx.owner_id)], pending)

    def test_successful_correction_gets_generic_schedule_but_preview_and_failure_do_not(self):
        reply = Orchestrator(self.ctx).handle("关注理由改为成本改善", active_watch_id=self.watch.watch_id)
        actions = cli._reply_commands(self.ctx, reply)
        self.assertTrue(any(args == ("serve", "--seconds", "900") for _label, args in actions))
        change = ChangeService(self.ctx).propose(self.watch.watch_id, {"reason": "现金回收"}, {"reason": "现金回收"}, force_confirmation=True)
        preview = Orchestrator(self.ctx)._show_preview(change.change_id)
        actions = dict(cli._reply_commands(self.ctx, preview))
        self.assertEqual(set(actions), {"确认生效", "取消预览"})
        self.assertFalse(any(a[0] == "serve" for a in actions.values()))
        self.assertEqual(cli._reply_commands(self.ctx, AgentReply(text="未生效", data={"change_id": change.change_id})), [])

    def test_mixed_and_foreign_watch_scopes_do_not_restore_or_expose_them(self):
        stopped = self.watch.model_copy(update={"watch_id": "watch_stopped", "status": WatchStatus.STOPPED})
        foreign = self.watch.model_copy(update={"watch_id": "watch_foreign", "owner_id": "someone-else"})
        before = self.watch.model_dump_json()
        actions = cli._watch_continuation_actions(self.ctx, [self.watch, stopped, foreign, self.watch])
        self.assertEqual([a[1] for _label, a in actions if a[0] == "watch"], [self.watch.watch_id, stopped.watch_id])
        self.assertEqual(sum(a[0] == "serve" for _label, a in actions), 1)
        self.assertEqual(self.watch.model_dump_json(), before)
        self.assertEqual(stopped.status, WatchStatus.STOPPED)
        self.assertEqual(cli._watch_continuation_actions(self.ctx, [foreign]), [])

    def test_sensitive_url_suppression_is_shared_without_auto_start_or_secret_echo(self):
        self.ctx.settings.model_base_url = "https://USER:CANARY_PRIVATE@example.invalid/v1?token=CANARY_QUERY"
        with patch.object(cli, "cmd_serve") as serve, contextlib.redirect_stdout(io.StringIO()) as output:
            cli._print_watch_continuation(self.ctx, [self.watch])
        serve.assert_not_called()
        text = output.getvalue()
        for value in ("CANARY_PRIVATE", "CANARY_QUERY", "None", "& "):
            self.assertNotIn(value, text)
        self.assertIn("未生成可复制命令", text)
        self.assertIn("查看事项、启动本用户调度", text)
        self.assertIn(self.watch.watch_id, text)


if __name__ == "__main__":
    unittest.main()
