"""Actual ReMe close faults through the default AppContext.close lifecycle."""
import asyncio
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_business_rules import fresh_ctx
from zhiyunbox.memory_reme import ReMeBm25Backend, _Loop


class ReMeCloseResources(unittest.TestCase):
    def make_backends(self, directory):
        a = ReMeBm25Backend(Path(directory) / 'A', owner_id='close-A')
        b = ReMeBm25Backend(Path(directory) / 'B', owner_id='close-B')
        self.assertEqual(a.start()['status'], 'ready')
        self.assertEqual(b.start()['status'], 'ready')
        self.assertTrue(b.upsert('other-owner', '独立第二用户资源检索标记')['indexed'])
        return a, b

    def context_cleanup_case(self, persistent):
        with tempfile.TemporaryDirectory() as directory:
            a, b = self.make_backends(directory)
            app = a._app
            original_close = app.close
            ctx = fresh_ctx(directory)
            ctx.memory_backend = a
            calls = []

            async def faulty_close():
                calls.append('attempt')
                if persistent or len(calls) == 1:
                    raise OSError('controlled shutdown error')
                await original_close()

            try:
                with patch.object(app, 'close', side_effect=faulty_close), \
                        self.assertLogs('zhiyunbox.app', level='WARNING') as logs:
                    ctx.close()
                self.assertIsNone(ctx.memory_backend)
                self.assertTrue(ctx._closed)
                self.assertEqual(calls, ['attempt', 'attempt'])
                self.assertEqual(a.status, 'close_failed:OSError')
                self.assertIn('记忆后端未正常关闭', logs.output[0])
                self.assertNotIn('controlled shutdown error', logs.output[0])
                self.assertEqual(app._started_components, [])
                self.assertIsNone(app.context.thread_pool)
                self.assertTrue(b.search('第二用户资源检索标记'))
                if persistent:
                    # The hook releases resources without falsifying app state.
                    self.assertTrue(app.is_started)
                    self.assertIs(a._app, app)
                    self.assertEqual(a.start()['status'], 'close_failed:OSError')
                    self.assertIs(a._app, app)
                else:
                    self.assertFalse(app.is_started)
                    self.assertIsNone(a._app)
                ctx.close()
                self.assertEqual(len(calls), 2)
            finally:
                _Loop.get().run(original_close(), timeout=5)
                b.close()
                ctx.close()

    def test_default_context_close_recovers_once_without_manual_second_close(self):
        self.context_cleanup_case(False)

    def test_persistent_outer_close_fault_releases_components_and_keeps_diagnostic(self):
        self.context_cleanup_case(True)

    def test_healthy_close_is_idempotent_and_can_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = ReMeBm25Backend(Path(directory), owner_id='healthy-close')
            self.assertEqual(backend.start()['status'], 'ready')
            app = backend._app
            backend.close()
            self.assertEqual(backend.status, 'closed')
            self.assertFalse(app.is_started)
            self.assertEqual(app._started_components, [])
            backend.close()
            self.assertEqual(backend.start()['status'], 'ready')
            self.assertIsNot(backend._app, app)
            backend.close()

    def test_context_cooperative_timeout_cancels_before_cleanup_in_original_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            a, b = self.make_backends(directory)
            app = a._app
            original_close, original_hook = app.close, app._close
            acknowledged, cleanup_order = threading.Event(), []
            ctx = fresh_ctx(directory)
            ctx.memory_backend = a

            async def hanging_close():
                try:
                    await asyncio.Event().wait()
                finally:
                    acknowledged.set()

            async def hook():
                cleanup_order.append(acknowledged.is_set())
                await original_hook()

            real_backend_close = a.close
            try:
                # The context still calls close once with no arguments. Only
                # shorten this test's default duration, never add another call.
                with patch.object(app, 'close', side_effect=hanging_close), \
                        patch.object(app, '_close', side_effect=hook), \
                        patch.object(a, 'close', side_effect=lambda: real_backend_close(timeout=.5)) as close, \
                        self.assertLogs('zhiyunbox.app', level='WARNING'):
                    started = time.monotonic()
                    ctx.close()
                    elapsed = time.monotonic() - started
                self.assertEqual(close.call_count, 1)
                self.assertLess(elapsed, .8)
                self.assertEqual(cleanup_order, [True])
                self.assertEqual(a.status, 'close_failed:TimeoutError')
                self.assertEqual(app._started_components, [])
                self.assertIsNone(app.context.thread_pool)
                self.assertTrue(b.search('第二用户资源检索标记'))
            finally:
                _Loop.get().run(original_close(), timeout=5)
                b.close()
                ctx.close()

    def test_unacknowledged_cancellation_never_reenters_cleanup_or_replaces_app(self):
        with tempfile.TemporaryDirectory() as directory:
            a, b = self.make_backends(directory)
            app = a._app
            original_close, original_hook = app.close, app._close
            entered, release, finished = threading.Event(), threading.Event(), threading.Event()
            hooks, calls = [], []

            async def resistant_close():
                calls.append('outer close')
                entered.set()
                try:
                    while not release.is_set():
                        try:
                            await asyncio.sleep(.005)
                        except asyncio.CancelledError:
                            continue
                finally:
                    finished.set()

            async def hook():
                hooks.append('must not overlap a live close')
                await original_hook()

            try:
                with patch.object(app, 'close', side_effect=resistant_close), \
                        patch.object(app, '_close', side_effect=hook):
                    started = time.monotonic()
                    a.close(timeout=.1)
                    self.assertLess(time.monotonic() - started, .4)
                    self.assertTrue(entered.is_set())
                    self.assertFalse(finished.is_set())
                    self.assertEqual(hooks, [])
                    self.assertEqual(a.status, 'close_failed:TimeoutError')
                    self.assertIs(a._app, app)
                    self.assertEqual(a.start()['status'], 'close_failed:TimeoutError')
                    self.assertEqual(len(app._started_components), 4)
                    a.close(timeout=.1)
                    self.assertEqual(calls, ['outer close'])
                    self.assertEqual(hooks, [])
                    self.assertTrue(b.search('第二用户资源检索标记'))
                    release.set()
                    self.assertTrue(finished.wait(1))
            finally:
                release.set()
                _Loop.get().run(original_close(), timeout=5)
                b.close()

    def test_expired_work_phase_hook_cleanup_is_not_reported_as_healthy_close(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = ReMeBm25Backend(Path(directory), owner_id='late-close-dispatch')
            self.assertEqual(backend.start()['status'], 'ready')
            app, loop = backend._app, _Loop.get()
            real_run = loop.run
            normal_calls = []

            async def close():
                normal_calls.append('must not begin beyond work deadline')

            def delayed_dispatch(coro, timeout):
                time.sleep(.46)
                return real_run(coro, timeout=max(0, timeout - .46))

            try:
                with patch.object(loop, 'run', side_effect=delayed_dispatch), \
                        patch.object(app, 'close', side_effect=close):
                    backend.close(timeout=.5)
                self.assertEqual(normal_calls, [])
                self.assertEqual(backend.status, 'close_failed:TimeoutError')
                self.assertTrue(app.is_started)
                self.assertIs(backend._app, app)
                self.assertEqual(app._started_components, [])
                self.assertIsNone(app.context.thread_pool)
            finally:
                real_run(app.close(), timeout=5)


if __name__ == '__main__':
    unittest.main()
