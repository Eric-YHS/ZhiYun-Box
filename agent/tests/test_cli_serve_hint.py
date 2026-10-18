"""Creation replies offer bounded scheduling without granting new business actions."""
import contextlib
import io
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from zhiyunbox import cli
from zhiyunbox.config import Settings
from zhiyunbox.orchestrator import AgentReply


class CreationServeHint(unittest.TestCase):
    def setUp(self):
        self.ctx = SimpleNamespace(settings=Settings(), model=SimpleNamespace(name="heuristic"))

    def test_success_and_incomplete_creation_offer_same_bounded_schedule(self):
        for status in ("ok", "no_material", "failed", "incomplete"):
            with self.subTest(status=status):
                reply = AgentReply(text="已建立关注", data={"watch_id": "watch_scope",
                    "first_check": {"source_status": status}})
                actions = dict(cli._reply_commands(self.ctx, reply))
                self.assertEqual(actions["启动本用户调度（15分钟）"], ("serve", "--seconds", "900"))
                self.assertEqual("继续查证" in actions, status == "incomplete")
                self.assertEqual(actions["查看事项"], ("watch", "watch_scope"))

    def test_draft_preview_and_existing_watch_do_not_gain_schedule_action(self):
        cases = [
            {"draft_id": "draft_scope"},
            {"watch_id": "watch_scope", "already_created": True},
            {"watch_id": "watch_scope", "action": "stop", "status": "stopped"},
            {"change_id": "chg_scope", "pending": True, "confirmation_token": "tok_scope"},
            {"change_id": "chg_scope", "reevaluations": []},
        ]
        for data in cases:
            with self.subTest(data=data):
                actions = cli._reply_commands(self.ctx, AgentReply(text="原业务状态", data=data))
                self.assertFalse(any(args[0] == "serve" for _label, args in actions))
        preview = dict(cli._reply_commands(self.ctx, AgentReply(text="预览", data=cases[3])))
        self.assertEqual(preview["确认生效"], ("ask", "确认 chg=chg_scope tok=tok_scope"))
        self.assertEqual(preview["取消预览"], ("ask", "取消 chg=chg_scope"))

    def test_print_is_only_a_hint_and_explains_owner_scope_and_exit(self):
        reply = AgentReply(text="已建立关注", data={"watch_id": "watch_scope", "first_check": {}})
        with patch.object(cli, "cmd_serve") as serve, contextlib.redirect_stdout(io.StringIO()) as output:
            cli._print_reply(self.ctx, reply)
        serve.assert_not_called()
        rendered = output.getvalue()
        for text in ("不会驻留调度", "本用户活动事项", "到期任务与队列补办", "停止事项不会恢复"):
            self.assertIn(text, rendered)
        self.assertIn("'serve' '--seconds' '900'", rendered)
        actions = dict(cli._reply_commands(self.ctx, reply))
        parsed = cli.build_parser().parse_args(cli._context_args(self.ctx) + list(actions["启动本用户调度（15分钟）"]))
        self.assertEqual((parsed.cmd, parsed.seconds), ("serve", 900))

    def test_full_context_and_credential_suppression_are_shared(self):
        self.ctx.settings.owner_id = "owner O'Neil"
        reply = AgentReply(text="已建立关注", data={"watch_id": "watch_scope", "first_check": {}})
        args = dict(cli._reply_commands(self.ctx, reply))["启动本用户调度（15分钟）"]
        command = cli._command(self.ctx, *args)
        for value in cli._context_args(self.ctx):
            self.assertIn("'" + value.replace("'", "''") + "'", command)
        self.ctx.settings.model_base_url = "https://example.invalid/v1?token=SYNTHETIC_CANARY"
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli._print_reply(self.ctx, reply)
        rendered = output.getvalue()
        self.assertIn("启动本用户调度", rendered)
        self.assertIn("本次完整配置", rendered)
        self.assertNotIn("SYNTHETIC_CANARY", rendered)
        self.assertNotIn("& ", rendered)
        self.assertNotIn("None", rendered)


if __name__ == "__main__":
    unittest.main(verbosity=2)
