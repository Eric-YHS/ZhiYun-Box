"""Optional index failures stay visible without compromising DB cleanup."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from zhiyunbox.app import AppContext
from zhiyunbox.config import Settings
from zhiyunbox.storage import Store


class MemoryCloseObservability(unittest.TestCase):
    def verify_close(self, mode):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.db"
            store = Store(path)
            store.put_idempotent("business", {"retained": True})
            connection = store.conn
            backend = SimpleNamespace(status="ready", error="CANARY_SECRET", calls=0)

            def close():
                backend.calls += 1
                if mode == "raises":
                    raise RuntimeError("CANARY_SECRET")
                backend.status = "close_failed:RuntimeError" if mode == "status" else "closed"

            backend.close = close
            ctx = AppContext(Settings(), store, None, None, None, None, memory_backend=backend)
            capture = self.assertNoLogs("zhiyunbox.app") if mode == "ok" else self.assertLogs("zhiyunbox.app")
            with capture as logs:
                ctx.close()
                ctx.close()
            if mode != "ok":
                self.assertEqual(logs.output, ["WARNING:zhiyunbox.app:记忆后端未正常关闭"])
                self.assertNotIn("CANARY", "".join(logs.output))
            self.assertEqual(backend.calls, 1)
            self.assertIsNone(ctx.memory_backend)
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")
            observer = Store(path)
            try:
                self.assertEqual(observer.get_idempotent("business"), {"retained": True})
            finally:
                observer.close()

    def test_backend_reported_failure_is_visible(self):
        self.verify_close("status")

    def test_backend_exception_is_visible_without_echoing_sensitive_details(self):
        self.verify_close("raises")

    def test_healthy_close_has_no_warning_and_remains_idempotent(self):
        self.verify_close("ok")


if __name__ == "__main__":
    unittest.main()
