"""CLI follow-ups retain effective scope; real Windows PowerShell 5.1 execution."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_business_rules import CORPUS, seed_watch
from zhiyunbox import cli
from zhiyunbox.app import AppContext
from zhiyunbox.config import Settings
from zhiyunbox.models import CheckRun, Notification, WatchStatus
from zhiyunbox.orchestrator import AgentReply, Orchestrator
from zhiyunbox.services import ChangeService


class DerivedDefaults(unittest.TestCase):
    def test_explicit_root_and_owner_precede_all_derived_paths(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=True):
            root = Path(td) / "root O'Neil"
            settings = Settings.load(root=str(root), owner_id="owner O'Neil")
            self.assertEqual(settings.root, root.resolve())
            self.assertEqual(settings.db_path, root / "data/zhiyunbox.db")
            self.assertEqual(settings.corpus_dir, root / "data/corpus")
            self.assertEqual(settings.replay_path, root / "data/replay/default.json")
            self.assertEqual(settings.memory_working_dir, root / "data/memory/owner O'Neil")
            self.assertEqual(settings.announcement_registry, root / "data/announcements/registry.json")
            self.assertEqual(settings.announcement_dir, root / "data/announcements")
            explicit = Settings.load(root=root, owner_id="other", memory_working_dir=root / "chosen-memory")
            self.assertEqual(explicit.memory_working_dir, root / "chosen-memory")


class CLIContext(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="cli-context-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "体验 O'Neil [甲] $box"
        self.root.mkdir()
        self.registry = self.root / "subjects.json"
        self.registry.write_text(json.dumps({"subjects": [{"code": "000000", "company_id": "huaxi",
            "company_name": "华曦新材料", "projects": [{"project_id": "huaxi-p1", "project_name": "一期项目"}]}]}, ensure_ascii=False), encoding="utf-8")
        self.ctx = AppContext.load(root=self.root, db_path=self.root / "trial.db", owner_id="体验 O'Neil $user",
            corpus_dir=CORPUS, replay_path=self.root / "replay/unused.json", model_provider="heuristic", model_profile="",
            source_mode="announcements", announcement_registry=self.registry, announcement_dir=self.root / "announcements",
            memory_enabled=True, memory_backend="reme", memory_working_dir=self.root / "memory",
            framework_mode="builtin", framework_model="offline")
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)
        self.watch.status = WatchStatus.STOPPED  # no disclosure/model request during CLI confirmation
        self.ctx.store.save_watch(self.watch)
        cli._drain(self.ctx)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("ZHIYUNBOX_") and key not in ("OPENAI_API_KEY", "DASHSCOPE_API_KEY", "PYTHONPATH")}
        self.env.update(PYTHONIOENCODING="utf-8", ZHIYUNBOX_ROOT=str(self.base / "wrong-default"),
            ZHIYUNBOX_OWNER="wrong-owner", ZHIYUNBOX_MODEL_PROVIDER="none",
            ZHIYUNBOX_MODEL_PROFILE="must-not-load-this-profile", ZHIYUNBOX_SOURCE="http",
            ZHIYUNBOX_MEMORY="0", ZHIYUNBOX_MEMORY_BACKEND="local")

    def shell(self, command):
        result = subprocess.run(["powershell.exe", "-NoLogo", "-NoProfile", "-Command", command],
            cwd=self.base, env=self.env, capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def snapshot(self):
        watch = self.ctx.store.get_watch(self.watch.watch_id)
        return (watch.version, watch.condition.mode.value,
                [task.model_dump(mode="json") for task in self.ctx.store.list_tasks(watch.watch_id)],
                len(self.ctx.store.list_runs(watch.watch_id)), len(self.ctx.store.list_notifications(self.ctx.owner_id)))

    def preview(self, condition="income_evidence"):
        watch = self.ctx.store.get_watch(self.watch.watch_id)
        change = ChangeService(self.ctx).propose(watch.watch_id, {"condition": condition}, {"condition": "explicit"},
                                               expected_version=watch.version, force_confirmation=True)
        reply = Orchestrator(self.ctx)._show_preview(change.change_id)
        return change, reply

    def test_full_context_doctor_round_trip_and_no_secret_in_hint(self):
        self.ctx.settings.model_api_key = "DO_NOT_EMIT_PRIVATE_KEY"
        cwd = Path.cwd()
        database, memory_dir = self.ctx.settings.db_path, self.ctx.settings.memory_working_dir
        try:
            os.chdir(self.root)
            self.ctx.settings.db_path, self.ctx.settings.memory_working_dir = Path("trial.db"), Path("memory")
            command = cli._command(self.ctx, "doctor")
        finally:
            os.chdir(cwd)
            self.ctx.settings.db_path, self.ctx.settings.memory_working_dir = database, memory_dir
        self.assertNotIn("DO_NOT_EMIT_PRIVATE_KEY", command)
        self.assertIn("--db=" + str(database).replace("'", "''"), command)
        self.assertIn("'--model-profile='", command)
        result = json.loads(self.shell(command))
        self.assertEqual(result["db_path"], str(self.ctx.settings.db_path))
        self.assertEqual(result["owner"], self.ctx.owner_id)
        self.assertEqual(result["source_mode"], "announcements")
        self.assertEqual(result["memory"]["working_dir"], str(self.root / "memory"))
        self.assertEqual(result["memory"]["status"], "reme_bm25")
        self.assertEqual(result["model_in_use"].split("（")[0], "heuristic")
        args = cli.build_parser().parse_args(cli._context_args(self.ctx) + ["doctor"])
        restored = Settings.load(**{field: getattr(args, flag) for flag, (field, _type) in cli._CONTEXT_FLAGS.items()})
        for flag, (field, _type) in cli._CONTEXT_FLAGS.items():
            expected = getattr(self.ctx.settings, field)
            self.assertEqual(getattr(restored, field) or "", expected or "", field)
        self.assertFalse((self.base / "wrong-default/data/zhiyunbox.db").exists())

    def test_cli_emitted_confirmation_applies_once_and_cancel_is_read_only(self):
        change, reply = self.preview()
        self.assertNotIn("python", reply.text)
        commands = dict(cli._reply_commands(self.ctx, reply))
        before = self.snapshot()
        output = self.shell(cli._command(self.ctx, *commands["确认生效"]))
        self.assertIn("已确认更新", output)
        self.assertEqual(self.ctx.store.get_change(change.change_id).status, "applied")
        self.assertEqual(self.ctx.store.get_watch(self.watch.watch_id).version, before[0] + 1)
        self.assertEqual(self.ctx.store.get_watch(self.watch.watch_id).condition.mode.value, "income_evidence")
        after = self.snapshot()
        self.shell(cli._command(self.ctx, *commands["确认生效"]))
        self.assertEqual(self.snapshot(), after)
        cancelled, reply = self.preview("production")
        commands = dict(cli._reply_commands(self.ctx, reply))
        before_cancel = self.snapshot()
        self.shell(cli._command(self.ctx, *commands["取消预览"]))
        self.assertEqual(self.ctx.store.get_change(cancelled.change_id).status, "rejected")
        self.assertEqual(self.snapshot(), before_cancel)
        output = self.shell(cli._command(self.ctx, *commands["确认生效"]))
        self.assertNotIn("已确认更新", output)
        self.assertEqual(self.snapshot(), before_cancel)

    def test_emitted_undo_keeps_projection_files_inside_original_memory(self):
        change = ChangeService(self.ctx).propose(self.watch.watch_id, {"reason": "新的隔离理由"}, {"reason": "explicit"})
        ChangeService(self.ctx).apply(change.change_id)
        before = self.ctx.store.get_watch(self.watch.watch_id).version
        output = self.shell(cli._command(self.ctx, "undo", change.change_id))
        self.assertIn("关注理由", output)
        self.assertNotIn("{'reason':", output)
        self.assertNotIn("production", output)
        self.assertEqual(self.ctx.store.get_watch(self.watch.watch_id).version, before + 1)
        projections = self.ctx.store.list_projections(self.ctx.owner_id)
        self.assertTrue(projections)
        self.assertTrue(all(Path(p.file_ref).is_relative_to(self.root / "memory") for p in projections))
        self.assertFalse((self.base / "wrong-default").exists())

    def test_incomplete_reply_emits_working_continue_command_in_same_context(self):
        self.watch.status = WatchStatus.ACTIVE
        self.ctx.store.save_watch(self.watch)
        self.ctx.settings.source_mode = "corpus"
        reply = AgentReply(text="资料还未读完，进度已保存。", data={
            "watch_id": self.watch.watch_id,
            "first_check": {"status": "failed", "source_status": "incomplete"},
        })
        actions = dict(cli._reply_commands(self.ctx, reply))
        result = json.loads(self.shell(cli._command(self.ctx, *actions["继续查证"])))
        self.assertEqual(result["watch_id"], self.watch.watch_id)
        self.assertEqual((result["status"], result["decision"], result["unread_documents"]),
                         ("committed", "matched", 0))
        self.assertTrue(self.ctx.store.list_runs(self.watch.watch_id))
        self.assertFalse((self.base / "wrong-default").exists())
        for source_status in ("ok", "no_material", "failed"):
            reply.data["first_check"]["source_status"] = source_status
            self.assertNotIn("继续查证", dict(cli._reply_commands(self.ctx, reply)))

    def test_change_runs_and_notification_reads_reject_wrong_owner(self):
        change, _reply = self.preview()
        self.ctx.store.save_run(CheckRun(run_id="private-run", task_id="t", owner_id=self.ctx.owner_id,
                                        watch_id=self.watch.watch_id, decision_reason="PRIVATE_RUN_DETAIL"))
        self.ctx.store.save_notification(Notification(notification_id="private-notification", owner_id=self.ctx.owner_id,
            watch_id=self.watch.watch_id, title="PRIVATE_NOTIFICATION_DETAIL"))
        for arguments in (("change", change.change_id), ("runs", self.watch.watch_id), ("read", "private-notification")):
            with self.subTest(arguments=arguments), contextlib.redirect_stdout(io.StringIO()) as output:
                code = cli.main(cli._context_args(self.ctx) + ["--owner=wrong-owner", *arguments])
                self.assertEqual(code, 1)
                self.assertNotIn("PRIVATE_", output.getvalue())
                self.assertNotIn(change.confirmation_token, output.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
