"""Cancellation cannot strand writes or poison the next transaction."""
import asyncio
import tempfile
import unittest
from pathlib import Path

from zhiyunbox.storage import Store


class InterruptedTransactions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "state.db"
        self.store = Store(path)
        self.observer = Store(path)
        self.addCleanup(self.observer.close)
        self.addCleanup(self.store.close)
        self.store.put_idempotent("committed_before", {"keep": True})

    def assert_interruption_is_atomic(self, error_type, nested=False):
        with self.assertRaises(error_type):
            with self.store.tx():
                self.store.put_idempotent("discard", {"value": "cancelled"})
                if nested:
                    with self.store.tx():
                        self.store.put_idempotent("nested_discard", {"value": "cancelled"})
                        raise error_type("controlled interruption")
                raise error_type("controlled interruption")
        for reader in (self.store, self.observer):
            self.assertIsNone(reader.get_idempotent("discard"))
            self.assertIsNone(reader.get_idempotent("nested_discard"))
            self.assertEqual(reader.get_idempotent("committed_before"), {"keep": True})
        # A different connection must acquire the write lock, then this Store
        # must start a new independent transaction rather than a stale nested one.
        self.observer.put_idempotent("other_connection", {"committed": True})
        self.store.put_idempotent("committed_after", {"keep": "later"})
        self.assertEqual(self.store.get_idempotent("other_connection"), {"committed": True})
        self.assertEqual(self.observer.get_idempotent("committed_after"), {"keep": "later"})

    def test_keyboard_interrupt_rolls_back_and_allows_later_writes(self):
        self.assert_interruption_is_atomic(KeyboardInterrupt)

    def test_nested_keyboard_interrupt_rolls_back_outer_transaction(self):
        self.assert_interruption_is_atomic(KeyboardInterrupt, nested=True)

    def test_system_exit_does_not_leave_a_transaction_open(self):
        self.assert_interruption_is_atomic(SystemExit)

    def test_nested_system_exit_does_not_leave_a_transaction_open(self):
        self.assert_interruption_is_atomic(SystemExit, nested=True)

    def test_async_cancellation_preserves_prior_commits_and_allows_recovery(self):
        self.assert_interruption_is_atomic(asyncio.CancelledError)

    def test_ordinary_exception_retains_the_same_rollback_contract(self):
        self.assert_interruption_is_atomic(RuntimeError, nested=True)


if __name__ == "__main__":
    unittest.main()
