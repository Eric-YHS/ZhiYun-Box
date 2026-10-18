"""CLI resource ownership and isolation: no real business database or network."""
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zhiyunbox import cli
from zhiyunbox.app import AppContext
from zhiyunbox.storage import NotFound


class CommandResources(unittest.TestCase):
    def test_success_closes_context_once(self):
        ctx = Mock()
        with patch.object(cli.AppContext, "load", return_value=ctx), \
                patch("zhiyunbox.status.collect_status", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["status"]), 0)
        ctx.close.assert_called_once_with()

    def test_errors_and_interrupt_close_context_once(self):
        for error in (RuntimeError("broken status"), NotFound("missing"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                ctx = Mock()
                with patch.object(cli.AppContext, "load", return_value=ctx), \
                        patch("zhiyunbox.status.collect_status", side_effect=error), \
                        contextlib.redirect_stdout(io.StringIO()):
                    if isinstance(error, KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            cli.main(["status"])
                    else:
                        self.assertEqual(cli.main(["status"]), 1)
                ctx.close.assert_called_once_with()

    def test_cleanup_failure_does_not_report_success(self):
        ctx = Mock()
        ctx.close.side_effect = RuntimeError("store close failed")
        with patch.object(cli.AppContext, "load", return_value=ctx), \
                patch("zhiyunbox.status.collect_status", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["status"]), 1)
        ctx.close.assert_called_once_with()

    def test_context_assembly_failure_closes_store(self):
        with tempfile.TemporaryDirectory() as td:
            for component in ("build_source", "build_model"):
                with self.subTest(component=component):
                    store = Mock()
                    with patch("zhiyunbox.app.Store", return_value=store), \
                            patch("zhiyunbox.app." + component, side_effect=RuntimeError("assembly failed")):
                        with self.assertRaises(RuntimeError):
                            AppContext.load(db_path=Path(td) / "isolated.db",
                                            model_provider="heuristic", model_profile="",
                                            source_mode="corpus")
                    store.close.assert_called_once_with()

    def test_close_is_idempotent_even_when_backend_close_fails(self):
        backend = Mock()
        backend.close.side_effect = RuntimeError("index failed")
        store = Mock()
        ctx = AppContext(None, store, None, None, None, None, memory_backend=backend)
        ctx.close()
        ctx.close()
        backend.close.assert_called_once_with()
        store.close.assert_called_once_with()

    def test_trial_error_after_load_closes_context(self):
        with tempfile.TemporaryDirectory() as td:
            ctx = Mock()
            with patch.object(cli.AppContext, "load", return_value=ctx), \
                    patch("zhiyunbox.status.collect_status", side_effect=RuntimeError("status failed")), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["trial", "--dir", td, "--source", "corpus"]), 1)
            ctx.close.assert_called_once_with()

    def test_undo_projects_each_restored_target(self):
        watches = {wid: SimpleNamespace(watch_id=wid, version=3,
                                       condition=SimpleNamespace(label=lambda: "restored"))
                   for wid in ("a", "b")}
        ctx = Mock()
        ctx.store.get_watch.side_effect = watches.__getitem__
        change = SimpleNamespace(change_id="c", after={}, inverse_patch={}, watch_id="a",
                                 target_watch_ids=["a", "b"])
        service = Mock()
        service.undo.return_value = (change, watches["a"], [])
        memory = Mock()
        with patch.object(cli.AppContext, "load", return_value=ctx), \
                patch("zhiyunbox.services.ChangeService", return_value=service), \
                patch("zhiyunbox.memory.MemoryAdapter", return_value=memory), \
                patch("zhiyunbox.orchestrator.format_change_lines", return_value=[]) as display, \
                patch.object(cli, "_print_watch_continuation") as continuation, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["undo", "c"]), 0)
        self.assertEqual([call.args[1].watch_id for call in memory.project_change.call_args_list],
                         ["a", "b"])
        self.assertTrue(all(call.kwargs == {"undo": True}
                            for call in memory.project_change.call_args_list))
        self.assertEqual([call.args[1].watch_id for call in display.call_args_list], ["a", "b"])
        self.assertTrue(all(call.kwargs == {"undo": True} for call in display.call_args_list))
        continuation.assert_called_once_with(ctx, [watches["a"], watches["b"]])
        ctx.close.assert_called_once_with()


class IsolatedExperience(unittest.TestCase):
    def test_reset_refuses_unmarked_user_directory(self):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            (directory / "memory").mkdir()
            important = directory / "memory" / "user.txt"
            important.write_text("keep", encoding="utf-8")
            with self.assertRaises(ValueError):
                cli._reset_trial(directory)
            with self.assertRaises(ValueError):
                cli._prepare_trial(directory)
            self.assertEqual(important.read_text(encoding="utf-8"), "keep")

    def test_owned_reset_removes_known_artifacts_and_keeps_unrelated_files(self):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            cli._prepare_trial(directory)
            (directory / "trial.db").write_text("sample", encoding="utf-8")
            (directory / "memory").mkdir()
            (directory / "memory" / "index").write_text("sample", encoding="utf-8")
            (directory / "notes.txt").write_text("keep", encoding="utf-8")
            removed = cli._reset_trial(directory)
            self.assertEqual(set(removed), {"trial.db", "memory"})
            self.assertEqual((directory / "notes.txt").read_text(encoding="utf-8"), "keep")
            self.assertEqual(json.loads((directory / cli.TRIAL_MARKER).read_text(encoding="utf-8")),
                             cli.TRIAL_FORMAT)
            cli._prepare_trial(directory)

    @unittest.skipUnless(os.name == "nt", "Windows junction boundary")
    def test_junction_escape_aborts_all_deletion(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            directory = base / "trial"
            cli._prepare_trial(directory)
            outside = base / "outside"
            outside.mkdir()
            (outside / "user.txt").write_text("keep", encoding="utf-8")
            db = directory / "trial.db"
            db.write_text("keep too", encoding="utf-8")
            junction = directory / "memory"
            quote = lambda path: "'" + str(path).replace("'", "''") + "'"
            result = subprocess.run(["powershell.exe", "-NoLogo", "-NoProfile", "-Command",
                                     "New-Item -ItemType Junction -Path " + quote(junction) +
                                     " -Target " + quote(outside) + " | Out-Null"],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            try:
                with self.assertRaises(ValueError):
                    cli._reset_trial(directory)
                with self.assertRaises(ValueError):
                    cli._prepare_trial(directory)
                self.assertTrue(db.exists(), "preflight must finish before deleting any target")
                self.assertEqual((outside / "user.txt").read_text(encoding="utf-8"), "keep")
            finally:
                # rmdir removes only the junction itself, never its destination.
                junction.rmdir()

    def test_demo_refuses_existing_database_and_sidecars(self):
        for suffix in ("", "-wal", "-shm"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as td:
                db = Path(td) / "user.db"
                original = Path(str(db) + suffix)
                original.write_bytes(b"user data")
                with patch.object(cli.AppContext, "load") as load, \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(["demo", "--db", str(db)]), 1)
                load.assert_not_called()
                self.assertEqual(original.read_bytes(), b"user data")

    def test_demo_explicit_new_path_overrides_ambient_services(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "new.db"
            ctx = Mock()
            with patch.object(cli.AppContext, "load", return_value=ctx) as load, \
                    patch.object(cli, "Orchestrator", side_effect=RuntimeError("stop before action")), \
                    patch("zhiyunbox.orchestrator.Orchestrator", side_effect=RuntimeError("stop before action")), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["demo", "--db", str(db)]), 1)
            self.assertEqual(load.call_args.kwargs["db_path"], db.resolve())
            self.assertEqual(load.call_args.kwargs["source_mode"], "corpus")
            self.assertEqual(load.call_args.kwargs["model_provider"], "heuristic")
            self.assertFalse(load.call_args.kwargs["memory_enabled"])
            ctx.close.assert_called_once_with()

    def test_trial_overrides_ambient_database_memory_and_model(self):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            with patch.object(cli.AppContext, "load", side_effect=RuntimeError("stop before open")) as load, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["trial", "--dir", td, "--source", "corpus"]), 1)
            overrides = load.call_args.kwargs
            for key, name in (("db_path", "trial.db"), ("memory_working_dir", "memory"),
                              ("announcement_dir", "announcements")):
                self.assertEqual(overrides[key], directory / name)
            self.assertEqual(overrides["model_provider"], "heuristic")
            self.assertEqual(overrides["framework_model"], "offline")

    def test_demo_subprocess_uses_same_isolation(self):
        with patch.dict(os.environ, {"ZHIYUNBOX_SOURCE": "http", "ZHIYUNBOX_MEMORY": "1",
                                     "ZHIYUNBOX_MODEL_PROVIDER": "openai_compat"}), \
                patch("subprocess.run", return_value=SimpleNamespace(stdout="ok", stderr="", returncode=0)) as run:
            cli._subprocess_read(Path("isolated.db"), "watch", "a")
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["ZHIYUNBOX_SOURCE"], "corpus")
        self.assertEqual(env["ZHIYUNBOX_MEMORY"], "0")
        self.assertEqual(env["ZHIYUNBOX_MODEL_PROVIDER"], "heuristic")
        self.assertEqual(env["ZHIYUNBOX_FRAMEWORK"], "builtin")

    def test_demo_subprocess_failure_is_not_a_successful_step(self):
        with patch("subprocess.run", return_value=SimpleNamespace(stdout="", stderr="failed", returncode=1)):
            with self.assertRaises(RuntimeError):
                cli._subprocess_read(Path("isolated.db"), "check", "a")


if __name__ == "__main__":
    unittest.main(verbosity=2)
