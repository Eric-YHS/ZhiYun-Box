"""Original deadline governs actual IO start, not just caller result waiting."""
import inspect
import threading
import time
import unittest
from unittest.mock import patch

from zhiyunbox import deadline


class DeadlineStartBoundary(unittest.TestCase):
    def delayed_batch(self,count):
        release=threading.Event();workers=[];calls=[];errors=[]
        original_run=threading.Thread.run
        def scheduled(thread):
            if thread.name=='zhiyunbox-io':
                workers.append(thread)
                if not release.wait(2):raise RuntimeError('test scheduling barrier expired')
            return original_run(thread)
        def io():calls.append('must not start after caller timeout')
        def caller():
            try:deadline.call_within_budget(io,timeout=.04)
            except deadline.DeadlineExceeded as exc:errors.append(str(exc))
        callers=[threading.Thread(target=caller,name='deadline-test-caller') for _ in range(count)]
        with patch.object(threading.Thread,'run',scheduled):
            try:
                for thread in callers:thread.start()
                for thread in callers:thread.join(1);self.assertFalse(thread.is_alive())
                self.assertEqual(len(errors),count)
                self.assertEqual(len(workers),count)
                self.assertEqual(deadline._IO_CAPACITY._value,16-count)
                if count==16:
                    with self.assertRaisesRegex(deadline.DeadlineExceeded,'容量已满'):
                        deadline.call_within_budget(io,timeout=.1)
            finally:
                release.set()
                for thread in callers+workers:thread.join(1)
        self.assertEqual(calls,[])
        self.assertEqual(deadline._IO_CAPACITY._value,16)
        self.assertEqual(deadline.call_within_budget(lambda:'healthy',timeout=1),'healthy')

    def test_late_start_is_rejected(self):
        self.delayed_batch(1)

    def test_real_full_capacity_holds_until_late_threads_exit_then_recovers(self):
        self.delayed_batch(16)

    def test_signature_setup_exhaustion_never_starts_io(self):
        class Client:
            called=False
            @property
            def __signature__(self):
                time.sleep(.05)
                return inspect.Signature()
            def __call__(self):self.called=True
        client=Client()
        with self.assertRaisesRegex(deadline.DeadlineExceeded,'调用准备'):
            deadline.call_within_budget(client,timeout=.02)
        self.assertFalse(client.called)
        self.assertEqual(deadline._IO_CAPACITY._value,16)

    def test_native_timeout_uses_remaining_original_budget(self):
        class Client:
            observed=None
            @property
            def __signature__(self):
                time.sleep(.04)
                return inspect.Signature([inspect.Parameter('timeout',inspect.Parameter.KEYWORD_ONLY,default=None)])
            def __call__(self,*,timeout=None):self.observed=timeout;return 'ok'
        client=Client()
        self.assertEqual(deadline.call_within_budget(client,timeout=.5),'ok')
        self.assertGreater(client.observed,0)
        self.assertLess(client.observed,.48)

    def test_already_started_timeout_holds_slot_until_true_exit(self):
        release=threading.Event();entered=threading.Event();workers=[]
        def io():
            workers.append(threading.current_thread());entered.set()
            release.wait(1)
            return 'late result'
        try:
            with self.assertRaises(deadline.DeadlineExceeded):deadline.call_within_budget(io,timeout=.04)
            self.assertTrue(entered.is_set())
            self.assertEqual(deadline._IO_CAPACITY._value,15)
        finally:
            release.set()
            for thread in workers:thread.join(1)
        self.assertEqual(deadline._IO_CAPACITY._value,16)
        self.assertEqual(deadline.call_within_budget(lambda:'new valid result',timeout=1),'new valid result')

    def test_exception_and_cancellation_propagate_and_release(self):
        for exc in (RuntimeError('controlled failure'),KeyboardInterrupt('controlled cancellation')):
            def io():raise exc
            with self.assertRaises(type(exc)) as caught:deadline.call_within_budget(io,timeout=1)
            self.assertIs(caught.exception,exc)
            self.assertEqual(deadline._IO_CAPACITY._value,16)

    def test_failed_thread_start_releases_original_reservation(self):
        original=threading.Thread.start
        def start(thread):
            if thread.name=='zhiyunbox-io':raise RuntimeError('controlled start failure')
            return original(thread)
        with patch.object(threading.Thread,'start',start):
            with self.assertRaisesRegex(RuntimeError,'controlled start failure'):
                deadline.call_within_budget(lambda:'must not start',timeout=1)
        self.assertEqual(deadline._IO_CAPACITY._value,16)
        self.assertEqual(deadline.call_within_budget(lambda:'healthy',timeout=1),'healthy')

    def test_interrupted_start_keeps_running_io_reserved_until_exit(self):
        entered = threading.Event()
        release = threading.Event()
        workers, thread_errors = [], []
        original_thread = threading.Thread
        interruption = KeyboardInterrupt('controlled interruption after actual start')

        class InterruptedStart(original_thread):
            def start(self):
                workers.append(self)
                super().start()
                if not entered.wait(1):
                    raise RuntimeError('actual IO never entered')
                raise interruption

        def io():
            entered.set()
            if not release.wait(2):
                raise RuntimeError('test release barrier expired')

        with patch.object(deadline.threading, 'Thread', InterruptedStart), \
                patch.object(threading, 'excepthook', lambda args: thread_errors.append(args.exc_value)):
            try:
                with self.assertRaises(KeyboardInterrupt) as caught:
                    deadline.call_within_budget(io, timeout=1)
                self.assertIs(caught.exception, interruption)
                self.assertEqual(deadline._IO_CAPACITY._value, 15)
            finally:
                release.set()
                for worker in workers:
                    worker.join(1)
        self.assertEqual(thread_errors, [])
        self.assertEqual(deadline._IO_CAPACITY._value, 16)
        self.assertEqual(deadline.call_within_budget(lambda: 'healthy', timeout=1), 'healthy')


if __name__=='__main__':unittest.main()
