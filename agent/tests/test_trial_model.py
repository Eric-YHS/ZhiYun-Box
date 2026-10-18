"""Explicit real-model selection and identical trial identity; fake HTTP only."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from zhiyunbox import cli
from zhiyunbox.config import Settings

# clear=True 把一个进程的 SystemRoot 也清掉后，任何导入 asyncio/socket 的真实
# 子进程都会在 Winsock 初始化时报 WinError 10106（本机可稳定复现）。真实子进程
# 需要的是最小系统环境，不是整份开发机环境；这里只保留系统自带的少数变量。
WINDOWS_SYSTEM_ENVIRONMENT = ("SystemRoot", "SystemDrive", "windir", "COMSPEC", "PATHEXT",
                              "TEMP", "TMP", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
                              "OS")


def environment(root):
    """最小 Windows 系统环境 + 体验身份；不复制模型凭据或个人配置。"""
    system = {name: os.environ[name] for name in WINDOWS_SYSTEM_ENVIRONMENT
              if name in os.environ}
    return {**system, "ZHIYUNBOX_ROOT": str(root), "ZHIYUNBOX_CORPUS": str(ROOT / "data/corpus"),
            "ZHIYUNBOX_OWNER": "ambient-owner"}


def status(ctx):
    return {"runtime": {"model": ctx.model.name},
            "memory": {"status": "mock", "backend": {}},
            "source": {"source_id": "local-corpus", "mode": "corpus"}}


class TrialFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="trial-entry-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / "trial"
        clean_environment = patch.dict(os.environ, environment(self.directory.parent), clear=True)
        clean_environment.start()
        self.addCleanup(clean_environment.stop)
        self.child_envs = []
        self.loads = []
        self.context = None

    def load(self, **overrides):
        self.loads.append(overrides)
        settings = Settings.load(**overrides)
        self.context = SimpleNamespace(owner_id=settings.owner_id, settings=settings,
            model=SimpleNamespace(name=settings.model_provider), model_ready=lambda: settings.model_provider == "openai_compat",
            source=SimpleNamespace(source_id="local-corpus"), store=Mock(), close=Mock())
        self.context.store.list_notifications.return_value = []
        self.context.store.get_idempotent.return_value = None
        self.context.store.list_drafts.return_value = []
        return self.context

    def child(self, *args, **kwargs):
        env = kwargs["env"]
        self.child_envs.append(env)
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({
            "owner_id": env["ZHIYUNBOX_OWNER"], "db": env["ZHIYUNBOX_DB"],
            "memory": {"status": "mock", "projections": 1, "backend": {"n_docs": 1}}}))

    def run_trial(self, *, real=False, child=None, actual_context=False):
        arguments = ["--owner", "explicit-owner", "trial", "--dir", str(self.directory),
                     "--source", "corpus", "--seconds", "0"] + (["--real-model"] if real else [])
        orch = Mock()
        orch.handle.return_value = SimpleNamespace(text="created", data={"watch_id": "w"})
        service = Mock()
        service.run_until.return_value = {"uptime_seconds": 0, "ticks": 0, "triggers": [],
            "errors": 0, "checks": {}, "last_failure": {}, "exit_reason": "deadline"}
        loader = contextlib.nullcontext() if actual_context else patch.object(cli.AppContext, "load", side_effect=self.load)
        def read_status(ctx):
            self.context = ctx
            return status(ctx)
        captured = io.StringIO()
        self.captured_stdout = ""
        with loader, \
                patch("zhiyunbox.status.collect_status", side_effect=read_status), \
                patch("zhiyunbox.status.collect_trace", return_value={}), \
                patch("zhiyunbox.orchestrator.Orchestrator", return_value=orch), \
                patch("zhiyunbox.runtime.SchedulerService", return_value=service) as scheduler, \
                patch("zhiyunbox.framework.availability", return_value=(True, "")), \
                patch("subprocess.run", side_effect=child or self.child), \
                contextlib.redirect_stdout(captured):
            code = cli.main(arguments)
        # 命令行把真实失败原因打印到 stdout；保留下来，断言失败时能直接看到。
        self.captured_stdout = captured.getvalue()
        return code, scheduler


class TrialModelSelection(TrialFixture):
    def test_default_ignores_global_provider_profile_and_bridge(self):
        with patch.dict(os.environ, {**environment(self.directory.parent),
                "ZHIYUNBOX_MODEL_PROVIDER": "openai_compat", "ZHIYUNBOX_MODEL_PROFILE": "must-not-read",
                "ZHIYUNBOX_FRAMEWORK_MODEL": "bridge"}, clear=True), \
                patch("zhiyunbox.model_profile.load_profile") as profile, \
                patch("zhiyunbox.llm.httpx.post") as post:
            code, _ = self.run_trial()
        self.assertEqual(code, 0)
        self.assertEqual(self.context.model.name, "heuristic")
        self.assertEqual(self.loads[0]["model_profile"], "")
        self.assertEqual(self.loads[0]["framework_model"], "offline")
        profile.assert_not_called()
        post.assert_not_called()

    def test_real_switch_uses_existing_profile_and_bridge(self):
        profile = SimpleNamespace(base_url="http://unused.local/v1", model="mock-qwen", api_key="synthetic")
        with patch.dict(os.environ, {**environment(self.directory.parent),
                "ZHIYUNBOX_MODEL_PROVIDER": "heuristic", "ZHIYUNBOX_MODEL_PROFILE": "enterprise-gateway",
                "ZHIYUNBOX_FRAMEWORK": "builtin"}, clear=True), \
                patch("zhiyunbox.model_profile.load_profile", return_value=profile) as reader, \
                patch("zhiyunbox.llm.httpx.post") as post:
            code, _ = self.run_trial(real=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.loads[0]["model_provider"], "openai_compat")
        self.assertEqual(self.loads[0]["framework_mode"], "qwenpaw")
        self.assertEqual(self.loads[0]["framework_model"], "bridge")
        self.assertNotIn("model_profile", self.loads[0], "use central Settings configuration")
        self.assertEqual(self.context.settings.model_profile, "enterprise-gateway")
        reader.assert_called_once_with("enterprise-gateway")
        post.assert_not_called()

    def test_actual_default_context_builds_heuristic_without_profile_or_http(self):
        with patch.dict(os.environ, {**environment(self.directory.parent),
                "ZHIYUNBOX_MODEL_PROVIDER": "openai_compat", "ZHIYUNBOX_MODEL_PROFILE": "must-not-read",
                "ZHIYUNBOX_MODEL_BASE_URL": "http://unused.local", "ZHIYUNBOX_MODEL": "synthetic-model",
                "ZHIYUNBOX_API_KEY": "synthetic-key"}, clear=True), \
                patch("zhiyunbox.model_profile.load_profile") as profile, \
                patch("zhiyunbox.llm.httpx.post") as post:
            code, _ = self.run_trial(actual_context=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.context.model.name, "heuristic")
        self.assertEqual(self.context.settings.model_profile, "")
        self.assertEqual(self.context.owner_id, "explicit-owner")
        profile.assert_not_called()
        post.assert_not_called()

    def test_real_switch_without_credentials_fails_before_business(self):
        with patch.dict(os.environ, environment(self.directory.parent), clear=True), \
                patch("zhiyunbox.llm.httpx.post") as post, \
                patch("zhiyunbox.orchestrator.Orchestrator") as orch, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.main(["trial", "--real-model", "--owner", "explicit-owner", "--dir", str(self.directory),
                             "--source", "corpus", "--seconds", "0"])
        self.assertEqual(code, 1)
        self.assertIn("模型配置不完整", output.getvalue())
        post.assert_not_called()
        orch.assert_not_called()

    def test_readback_uses_same_owner_database_and_explicitly_offline_model(self):
        with patch.dict(os.environ, environment(self.directory.parent), clear=True):
            code, _ = self.run_trial(real=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.context.owner_id, "explicit-owner")
        self.assertEqual(self.child_envs[0]["ZHIYUNBOX_OWNER"], "explicit-owner")
        self.assertEqual(Path(self.child_envs[0]["ZHIYUNBOX_DB"]), self.directory / "trial.db")
        self.assertEqual(self.child_envs[0]["ZHIYUNBOX_MODEL_PROVIDER"], "heuristic")
        self.assertEqual(self.child_envs[0]["ZHIYUNBOX_MODEL_PROFILE"], "")
        self.assertEqual(self.child_envs[0]["ZHIYUNBOX_FRAMEWORK_MODEL"], "offline")
        self.context.close.assert_called_once_with()

    def test_readback_wrong_owner_or_database_does_not_claim_recovery(self):
        for bad in ({"owner_id": "another-owner"}, {"db": "another.db"}):
            with self.subTest(bad=bad):
                def child(*args, **kwargs):
                    response = json.loads(self.child(*args, **kwargs).stdout)
                    response.update(bad)
                    return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(response))
                with patch.dict(os.environ, environment(self.directory.parent), clear=True):
                    code, scheduler = self.run_trial(child=child)
                self.assertEqual(code, 1)
                scheduler.assert_not_called()
                self.context.close.assert_called_once_with()

    def test_real_switch_cannot_silently_use_heuristic_client(self):
        def degraded_load(**overrides):
            ctx = self.load(**overrides)
            ctx.model.name = "heuristic"
            return ctx
        with patch.object(cli.AppContext, "load", side_effect=degraded_load), \
                patch("zhiyunbox.orchestrator.Orchestrator") as orch, \
                patch("zhiyunbox.framework.availability", return_value=(True, "")), \
                contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["trial", "--dir", str(self.directory), "--source", "corpus", "--real-model"])
        self.assertEqual(code, 1)
        orch.assert_not_called()
        self.context.close.assert_called_once_with()

    def test_real_switch_without_framework_fails_before_business(self):
        with patch.object(cli.AppContext, "load", side_effect=self.load), \
                patch("zhiyunbox.orchestrator.Orchestrator") as orch, \
                patch("zhiyunbox.framework.availability", return_value=(False, "missing")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.main(["trial", "--dir", str(self.directory), "--source", "corpus", "--real-model"])
        self.assertEqual(code, 1)
        self.assertIn("QwenPaw", output.getvalue())
        orch.assert_not_called()
        self.context.close.assert_called_once_with()

    def _trial_failure_detail(self, results) -> str:
        """把真实子进程的退出码/stderr 与已捕获的 CLI stdout 放进断言消息。"""
        child = results[-1] if results else None
        return ("真实子进程 UTF-8 传输未完成："
                f"child_returncode={getattr(child, 'returncode', None)!r} "
                f"child_stderr={getattr(child, 'stderr', '')!r} "
                f"cli_stdout={getattr(self, 'captured_stdout', '')[-1200:]!r}")

    def test_trial_real_subprocess_transports_unicode_json_with_utf8(self):
        original_run = subprocess.run
        results = []
        envs = []
        def child(*args, **kwargs):
            self.assertEqual(kwargs["encoding"], "utf-8")
            self.assertEqual(kwargs["env"]["PYTHONIOENCODING"], "utf-8")
            envs.append(dict(kwargs["env"]))
            code = ("import os,json,sys; "
                    "print(json.dumps({'owner_id':os.environ['ZHIYUNBOX_OWNER'],"
                    "'db':os.environ['ZHIYUNBOX_DB'],'memory':{'status':'中文🐾𠮷','backend':{}}},ensure_ascii=False)); "
                    "print('诊断🐾𠮷',file=sys.stderr)")
            try:
                completed = original_run([sys.executable, "-c", code], **kwargs)
            except BaseException as exc:
                results.append(SimpleNamespace(returncode=None, stdout="",
                                               stderr=f"{type(exc).__name__}: {exc}"))
                raise
            results.append(completed)
            return completed
        with patch.dict(os.environ, {**environment(self.directory.parent), "PYTHONIOENCODING": "gbk"}, clear=True):
            code, _ = self.run_trial(child=child)
        self.assertEqual(code, 0, self._trial_failure_detail(results))
        self.assertEqual(json.loads(results[0].stdout)["memory"]["status"], "中文🐾𠮷")
        self.assertEqual(results[0].stderr.strip(), "诊断🐾𠮷")
        # 子进程仍是隔离身份：系统变量之外只有体验配置，没有模型凭据或个人档案。
        # Windows 环境变量名不区分大小写，os.environ 里键名可能被规范化成大写。
        names = {key.casefold(): value for key, value in envs[0].items()}
        if os.name == "nt":
            self.assertTrue(names.get("systemroot"), "真实子进程缺少 SystemRoot")
        self.assertEqual(names.get("zhiyunbox_model_profile", ""), "")
        for key in ("zhiyunbox_api_key", "dashscope_api_key", "openai_api_key",
                    "zhiyunbox_model_base_url"):
            self.assertNotIn(key, names)

    def test_isolated_child_environment_can_import_asyncio(self):
        """清空环境的旧夹具让真实 CLI 子进程在 import asyncio 时 WinError 10106。"""
        original_run = subprocess.run
        results = []
        def child(*args, **kwargs):
            completed = original_run([sys.executable, "-c", "import asyncio; print('ok')"],
                                     capture_output=True, text=True, encoding="utf-8",
                                     env=kwargs["env"], timeout=60)
            results.append(completed)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(completed.stdout.strip(), "ok")
            return SimpleNamespace(
                returncode=0, stderr="",
                stdout=json.dumps({"owner_id": kwargs["env"]["ZHIYUNBOX_OWNER"],
                                   "db": kwargs["env"]["ZHIYUNBOX_DB"],
                                   "memory": {"status": "mock", "projections": 1,
                                              "backend": {"n_docs": 1}}}))
        with patch.dict(os.environ, {**environment(self.directory.parent), "PYTHONIOENCODING": "gbk"},
                        clear=True):
            code, _ = self.run_trial(child=child)
        self.assertEqual(code, 0, self._trial_failure_detail(results))
        self.assertTrue(results and results[0].returncode == 0)


class DemoIdentity(unittest.TestCase):
    def test_demo_parent_and_both_child_steps_share_explicit_owner(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, environment(Path(td)), clear=True), \
                patch.object(cli, "_subprocess_read", return_value="restored") as child, \
                patch("zhiyunbox.llm.httpx.post") as post, \
                contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["--owner", "explicit-owner", "demo", "--db", str(Path(td) / "demo.db")])
        self.assertEqual(code, 0)
        self.assertEqual(child.call_count, 2)
        self.assertTrue(all(call.kwargs["owner_id"] == "explicit-owner" for call in child.call_args_list))
        post.assert_not_called()

    def test_demo_subprocess_owner_overrides_ambient_owner(self):
        with patch.dict(os.environ, {"ZHIYUNBOX_OWNER": "ambient-owner"}), \
                patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="ok", stderr="")) as child:
            cli._subprocess_read(Path("isolated.db"), "watch", "w", owner_id="explicit-owner")
        self.assertEqual(child.call_args.kwargs["env"]["ZHIYUNBOX_OWNER"], "explicit-owner")

    def test_owner_before_and_after_experience_subcommand_is_supported(self):
        for command in ("demo", "trial"):
            for arguments in (["--owner", "explicit-owner", command],
                              [command, "--owner", "explicit-owner"]):
                with self.subTest(arguments=arguments):
                    self.assertEqual(cli.build_parser().parse_args(arguments).owner, "explicit-owner")

    def test_demo_real_subprocess_transports_unicode_json_with_utf8(self):
        original_run = subprocess.run
        results = []
        def child(*args, **kwargs):
            self.assertEqual(kwargs["encoding"], "utf-8")
            self.assertEqual(kwargs["env"]["PYTHONIOENCODING"], "utf-8")
            completed = original_run([sys.executable, "-c", "import json,sys; print(json.dumps({'text':'中文🐾𠮷'},ensure_ascii=False)); print('诊断🐾𠮷',file=sys.stderr)"], **kwargs)
            results.append(completed)
            return completed
        with patch.dict(os.environ, {"PYTHONIOENCODING": "gbk"}), patch("subprocess.run", side_effect=child):
            output = cli._subprocess_read(Path("isolated.db"), "watch", "w", owner_id="explicit-owner")
        self.assertEqual(json.loads(output)["text"], "中文🐾𠮷")
        self.assertEqual(results[0].stderr.strip(), "诊断🐾𠮷")


if __name__ == "__main__":
    unittest.main(verbosity=2)
