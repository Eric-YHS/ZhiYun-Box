"""First-run hints select their promised path; local recovery stays owner scoped."""
import contextlib
import io
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_business_rules import fresh_ctx, seed_watch
from test_trial_model import environment
from zhiyunbox import cli
from zhiyunbox.config import Settings
from zhiyunbox.memory import MemoryAdapter


class FirstRunHints(unittest.TestCase):
    def test_actual_demo_hint_selects_full_offline_corpus_and_keeps_context(self):
        with tempfile.TemporaryDirectory(prefix="first-run-display-") as temporary:
            root = Path(temporary) / "体验 O'Neil"
            database = root / "demo.db"
            with patch.dict(os.environ, environment(root), clear=True), \
                    patch.object(cli, "_subprocess_read", return_value="restored"), \
                    patch("httpx.post", side_effect=AssertionError("No HTTP")), \
                    patch("httpx.get", side_effect=AssertionError("No HTTP")), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                code = cli.main(["--owner", "owner O'Neil", "demo", "--db", str(database)])
            self.assertEqual(code, 0)
            line = next(line for line in output.getvalue().splitlines() if line.startswith("完整隔离体验"))
            self.assertIn("INSTALLATION.md", line)
            command = line[line.index("& "):]
            values = [value.replace("''", "'") for value in re.findall(r"'((?:[^']|'')*)'", command)]
            arguments = cli.build_parser().parse_args(values[2:])
            self.assertEqual(arguments.framework, "qwenpaw")
            self.assertEqual(arguments.framework_model, "offline")
            self.assertEqual(arguments.source, "corpus")
            self.assertEqual(arguments.provider, "heuristic")
            self.assertEqual(arguments.model_profile, "")
            self.assertEqual(arguments.owner, "owner O'Neil")
            self.assertEqual(Path(arguments.db), database)
            self.assertEqual(Path(arguments.memory_dir), database.parent / "memory")

    def test_explicit_full_trial_without_framework_fails_before_business_and_closes(self):
        with tempfile.TemporaryDirectory(prefix="first-run-missing-framework-") as temporary:
            root = Path(temporary)
            settings = Settings.load(root=root, model_profile="", model_provider="heuristic", framework_mode="qwenpaw")
            context = SimpleNamespace(settings=settings, close=Mock())
            with patch.dict(os.environ, environment(root), clear=True), \
                    patch.object(cli.AppContext, "load", return_value=context), \
                    patch("zhiyunbox.framework.availability", return_value=(False, "missing")), \
                    patch("zhiyunbox.orchestrator.Orchestrator") as orchestrator, \
                    patch("httpx.post") as post, contextlib.redirect_stdout(io.StringIO()) as output:
                code = cli.main(["--framework=qwenpaw", "trial", "--source", "corpus", "--dir", str(root / "trial")])
            self.assertEqual(code, 1)
            self.assertIn("INSTALLATION.md", output.getvalue())
            self.assertIn("requirements-framework.txt", output.getvalue())
            orchestrator.assert_not_called()
            post.assert_not_called()
            context.close.assert_called_once_with()


class LocalRecoveryDisplay(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="local-recovery-display-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.ctx = fresh_ctx(temporary.name, model_profile="")
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)
        self.memory = MemoryAdapter(self.ctx)

    def record(self, text="本地来源可核对的回款记录", kind="fact"):
        return self.memory.record(text, watch_id=self.watch.watch_id, kind=kind,
                                  business_version=self.watch.version)

    def test_disabled_backend_can_report_only_own_registered_verified_local_records(self):
        projection = self.record()
        foreign = projection.model_copy(update={"owner_id": "another-owner", "projection_id": "foreign"})
        self.ctx.store.save_projection(foreign)
        (Path(projection.file_ref).parent / "orphan.md").write_text("未登记孤立记录", encoding="utf-8")
        before = self.ctx.store.list_projections(self.ctx.owner_id)[0].model_dump()
        info = self.memory.describe()
        self.assertEqual(info["status"], "disabled")
        self.assertFalse(info["backend_enabled"])
        self.assertEqual(info["local_recovery"], {"available": True, "registered_projections": 1,
            "source_verified_projections": 1, "note": "只统计本用户业务登记且正文来源校验通过的记录，包含可回看的历史"})
        self.assertIn("后端：未开启", info["summary"])
        self.assertEqual(self.ctx.store.list_projections(self.ctx.owner_id)[0].model_dump(), before)
        self.assertTrue(self.memory.search("回款记录", watch_id=self.watch.watch_id))
        self.assertFalse(self.ctx.settings.memory_enabled)

    def test_missing_or_changed_files_do_not_claim_recovery(self):
        projection = self.record()
        path = Path(projection.file_ref)
        path.write_text(path.read_text(encoding="utf-8") + "内容已改变", encoding="utf-8")
        self.assertFalse(self.memory.describe()["local_recovery"]["available"])
        self.assertEqual(self.memory.describe()["local_recovery"]["source_verified_projections"], 0)
        path.unlink()
        info = self.memory.describe()
        self.assertFalse(info["local_recovery"]["available"])
        self.assertEqual(info["local_recovery"]["registered_projections"], 1)

    def test_recoverable_history_is_not_claimed_current_or_query_matching(self):
        self.record("旧正式投产规则", kind="rule")
        self.watch.version += 1
        self.ctx.store.save_watch(self.watch)
        info = self.memory.describe()
        self.assertTrue(info["local_recovery"]["available"])
        self.assertIn("当前有效性与本次查询命中另行判断", info["summary"])
        self.assertEqual(self.memory.search("正式投产", watch_id=self.watch.watch_id), [])


if __name__ == "__main__":
    unittest.main()
