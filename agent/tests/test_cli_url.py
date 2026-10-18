"""Synthetic credential URLs never enter printed follow-up commands."""
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_trial_model import TrialFixture, environment
from zhiyunbox import cli
from zhiyunbox.config import Settings
from zhiyunbox.orchestrator import AgentReply


URL_CASES = [
    ("https://synthetic-user:CANARY_PASSWORD_ONLY@example.invalid/v1", "CANARY_PASSWORD_ONLY"),
    ("https://example.invalid/v1?token=CANARY_TOKEN_ONLY", "CANARY_TOKEN_ONLY"),
    ("https://example.invalid/v1?api_key=CANARY_APIKEY_ONLY", "CANARY_APIKEY_ONLY"),
    ("https://example.invalid/v1?api%5Fkey=CANARY_ENCODED_ONLY", "CANARY_ENCODED_ONLY"),
]


def context():
    return SimpleNamespace(settings=Settings(), model=SimpleNamespace(name="heuristic"), close=Mock())


class URLHints(unittest.TestCase):
    def test_eight_credential_cases_are_suppressed_but_internal_parameters_are_exact(self):
        for field, flag in (("model_base_url", "--model-url="), ("http_base_url", "--source-url=")):
            for url, sentinel in URL_CASES:
                with self.subTest(field=field, url=url):
                    ctx = context()
                    setattr(ctx.settings, field, url)
                    self.assertIsNone(cli._command(ctx, "watch", "watch_safe"))
                    self.assertIn(flag + url, cli._context_args(ctx))
                    reply = AgentReply(text="业务已成功", data={"watch_id": "watch_safe"})
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        cli._print_reply(ctx, reply)
                    rendered = output.getvalue()
                    self.assertIn("业务已成功", rendered)
                    self.assertIn("watch_safe", rendered)
                    self.assertIn("本次完整配置", rendered)
                    self.assertNotIn(sentinel, rendered)
                    self.assertNotIn("None", rendered)
                    self.assertNotIn("& ", rendered)

    def test_plain_and_empty_urls_keep_copyable_commands(self):
        for value in (None, "", "http://127.0.0.1:12345/v1", "https://example.invalid/v1?"):
            with self.subTest(value=value):
                ctx = context()
                ctx.settings.model_base_url = ctx.settings.http_base_url = value
                command = cli._command(ctx, "watch", "watch_safe")
                self.assertIsNotNone(command)
                self.assertIn("'watch' 'watch_safe'", command)
                if value:
                    self.assertIn(value, command)

    def test_ordinary_query_is_conservatively_suppressed_without_claiming_secret(self):
        ctx = context()
        ctx.settings.model_base_url = "https://example.invalid/v1?api-version=2025-01-01"
        self.assertIsNone(cli._command(ctx, "watch", "watch_safe"))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli._print_reply(ctx, AgentReply(text="已建立", data={"watch_id": "watch_safe"}))
        self.assertIn("查询字段", output.getvalue())
        self.assertNotIn("凭据泄露", output.getvalue())

    def test_successful_ask_does_not_fail_because_hint_is_suppressed(self):
        ctx = context()
        ctx.settings.model_base_url = URL_CASES[0][0]
        reply = AgentReply(text="已更新", data={"change_id": "chg_safe", "reevaluation": {}})
        with patch.object(cli.AppContext, "load", return_value=ctx), patch.object(cli, "Orchestrator") as orch, \
                patch.object(cli, "_drain"), contextlib.redirect_stdout(io.StringIO()) as output:
            orch.return_value.handle.return_value = reply
            result = cli.main(["ask", "更新理由"])
        self.assertEqual(result, 0)
        orch.return_value.handle.assert_called_once()
        ctx.close.assert_called_once_with()
        self.assertIn("已更新", output.getvalue())
        self.assertIn("chg_safe", output.getvalue())
        self.assertNotIn(URL_CASES[0][1], output.getvalue())
        self.assertNotIn("None", output.getvalue())

    def test_demo_without_copyable_commands_still_succeeds(self):
        with tempfile.TemporaryDirectory(prefix="demo-url-") as td:
            with patch.dict(os.environ, {**environment(Path(td)), "ZHIYUNBOX_MODEL_BASE_URL": URL_CASES[0][0]}, clear=True), \
                    patch.object(cli, "_subprocess_read", return_value="restored"), \
                    patch("zhiyunbox.llm.httpx.post") as post, contextlib.redirect_stdout(io.StringIO()) as output:
                code = cli.main(["demo", "--db", str(Path(td) / "demo.db")])
            self.assertEqual(code, 0)
            self.assertIn("数据库：", output.getvalue())
            self.assertIn("完整配置", output.getvalue())
            self.assertNotIn(URL_CASES[0][1], output.getvalue())
            self.assertNotIn("：None", output.getvalue())
            post.assert_not_called()


class TrialURLHints(TrialFixture):
    def test_trial_reset_without_copyable_command_keeps_directory_and_success(self):
        with patch.dict(os.environ, {"ZHIYUNBOX_MODEL_BASE_URL": URL_CASES[1][0]}), \
                patch("builtins.print") as printed:
            code, scheduler = self.run_trial()
        self.assertEqual(code, 0)
        scheduler.assert_called_once()
        reset_output = "\n".join(str(call.args[0]) for call in printed.call_args_list if call.args)
        self.assertIn(str(self.directory), reset_output)
        self.assertIn("完整配置", reset_output)
        self.assertNotIn(URL_CASES[1][1], reset_output)
        self.assertNotIn("：None", reset_output)
        self.assertIn("--model-url=" + URL_CASES[1][0], self.context and cli._context_args(self.context))


if __name__ == "__main__":
    unittest.main(verbosity=2)
