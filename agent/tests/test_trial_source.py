"""The explicit trial source must survive argument placement and reach app setup."""
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zhiyunbox import cli


class TrialSourceSelection(unittest.TestCase):
    def test_source_before_or_after_trial_reaches_actual_context(self):
        cases = [(["--source", "corpus", "trial"], "corpus"),
                 (["trial", "--source", "corpus"], "corpus"),
                 (["--source", "announcements", "trial"], "announcements"),
                 (["trial"], "announcements"),
                 (["--source", "announcements", "trial", "--source", "corpus"], "corpus")]
        for arguments, expected in cases:
            with self.subTest(arguments=arguments), tempfile.TemporaryDirectory() as td:
                with patch.object(cli.AppContext, "load", side_effect=RuntimeError("stop before business")) as loader, \
                        contextlib.redirect_stdout(io.StringIO()):
                    code = cli.main(arguments + ["--dir", str(Path(td) / "trial")])
                self.assertEqual(code, 1)
                self.assertEqual(loader.call_args.kwargs["source_mode"], expected)

    def test_unsupported_global_source_is_rejected_without_creating_trial(self):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td) / "trial"
            with patch.object(cli.AppContext, "load") as loader, \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                code = cli.main(["--source", "http", "trial", "--dir", str(directory)])
            self.assertEqual(code, 1)
            self.assertIn("资料来源", output.getvalue())
            loader.assert_not_called()
            self.assertFalse(directory.exists())


if __name__ == "__main__":
    unittest.main()
