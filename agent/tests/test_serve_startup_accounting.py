"""Real CLI/service/scheduler startup, controlled source/extraction; no API.

Startup queue checks belong to the same heartbeat, deadline and statistics as
later ticks. Healthy saved prefixes remain incomplete, not fabricated success.
"""
import contextlib
from datetime import datetime
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import test_body_continuation as body
from test_initial_request import CountingSource
from test_business_rules import fresh_ctx, seed_watch
from test_source_revision import RevisionExtractor
from zhiyunbox import cli
from zhiyunbox.models import Document
from zhiyunbox.runtime import SchedulerService


class ServeStartupAccounting(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='serve-startup-')
        self.addCleanup(self.temp.cleanup)
        self.ctx = fresh_ctx(self.temp.name, framework_mode='builtin', model_profile='')
        self.addCleanup(self.ctx.close)
        self.source = CountingSource()
        self.ctx.source = self.source
        self.ctx.extractor = RevisionExtractor()
        self.watch = seed_watch(self.ctx)

    def args(self):
        return SimpleNamespace(seconds=.25, until='', heartbeat=str(Path(self.temp.name) / 'beat.json'),
                               stop_file='', tick=.05, heartbeat_every=.05)

    def serve(self, args=None, ctx=None):
        ctx = ctx or self.ctx
        with patch('zhiyunbox.cli._ctx', return_value=ctx), contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.cmd_serve(args or self.args())
        return code, output.getvalue()

    def beat(self, args):
        # Windows can briefly reject an open while the writer atomically replaces
        # this file. Retry only that transient read, without changing run budgets.
        deadline = time.monotonic()+.25
        while True:
            try:
                return json.loads(Path(args.heartbeat).read_text(encoding='utf-8'))
            except (PermissionError, FileNotFoundError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.002)

    def test_due_healthy_prefix_is_counted_without_becoming_success(self):
        self.assert_due_accounting('healthy_body')

    def test_due_model_timeout_is_counted_with_original_five_minute_retry(self):
        self.assert_due_accounting('model_timeout')

    def test_due_source_failure_is_counted_with_original_backoff(self):
        self.assert_due_accounting('source_failure')

    def assert_due_accounting(self, mode):
        case = body.NormalServe('runTest'); case.setUp()
        try:
            if mode == 'source_failure':
                case.source.fail = True
            case.start('request_timeout' if mode == 'model_timeout' else 'budget')
            before = len(case.ctx.store.list_runs(case.wid))
            body.Clock.current = datetime.fromisoformat(case.task().next_run_at)
            args = self.args()
            self.assertEqual(self.serve(args, case.ctx)[0], 0)
            beat = self.beat(args)
            runs = case.ctx.store.list_runs(case.wid)
            self.assertEqual(len(runs)-before, 1)
            self.assertEqual(beat['checks']['attempted'], 1)
            category = 'failed' if mode == 'source_failure' else 'incomplete'
            self.assertEqual(beat['checks'][category], 1)
            self.assertEqual(beat['errors'], 1)
            self.assertEqual(beat['last_failure']['run_id'], runs[0].run_id)
            self.assertFalse(case.task().last_success_at)
            delta = (datetime.fromisoformat(case.task().next_run_at)-body.Clock.current).total_seconds()
            expected = 30 if mode == 'healthy_body' else 300 if mode == 'model_timeout' else 900
            self.assertEqual(delta, expected)
            self.assertFalse(any(e.status == 'processing' for e in case.ctx.store.list_outbox(case.ctx.owner_id)))
        finally:
            case.tearDown()

    def test_empty_source_success_has_real_accounting(self):
        args = self.args()
        self.serve(args)
        runs = self.ctx.store.list_runs(self.watch.watch_id)
        beat = self.beat(args)
        self.assertGreater(len(runs), 0)
        self.assertEqual(beat['checks']['attempted'], len(runs))
        self.assertEqual(beat['checks']['committed'], len(runs))
        self.assertEqual(beat['checks']['no_material'], len(runs))
        self.assertEqual(beat['errors'], 0)

    def test_success_and_pending_dispatch_complete_normally_once(self):
        doc = Document(doc_id='formal', company_id='huaxi', project_id='huaxi-p1', source_id=self.source.source_id,
                       published_at='2026-07-01', content='一期项目已于2026年6月30日正式投产。')
        self.source.docs[doc.doc_id] = doc
        args = self.args()
        self.serve(args)
        runs = self.ctx.store.list_runs(self.watch.watch_id)
        beat = self.beat(args)
        self.assertEqual(beat['checks']['attempted'], len(runs))
        self.assertEqual(beat['checks']['committed'], len(runs))
        self.assertTrue(all(r.decision.value == 'matched' for r in runs))
        notes = self.ctx.store.list_notifications(self.ctx.owner_id, self.watch.watch_id)
        self.assertEqual(len(notes), 1)
        self.assertEqual((notes[0].delivery_state, notes[0].dispatch_claim_generation), ('sent', 1))
        self.assertEqual(beat['errors'], 0)

    def test_due_failure_recovery_uses_existing_request_and_succeeds(self):
        case = body.NormalServe('runTest'); case.setUp()
        try:
            case.source.fail = True; case.start()
            before = len(case.ctx.store.list_runs(case.wid))
            case.source.fail = False; case.source.docs = {}
            body.Clock.current = datetime.fromisoformat(case.task().next_run_at)
            args = self.args()
            self.serve(args, case.ctx)
            latest = case.ctx.store.list_runs(case.wid)[0]
            self.assertEqual(len(case.ctx.store.list_runs(case.wid))-before, 1)
            self.assertEqual((latest.status, latest.source_status), ('committed', 'no_material'))
            self.assertEqual(latest.request_event_id, case.root.event_id)
            self.assertEqual(self.beat(args)['checks']['committed'], 1)
            self.assertTrue(case.task().last_success_at)
            self.assertFalse(any(e.status in ('pending', 'processing') and e.payload.get('retry')
                                 for e in case.ctx.store.list_outbox(case.ctx.owner_id)))
        finally:
            case.tearDown()

    def test_zero_deadline_does_not_execute_startup_queue(self):
        args = self.args(); args.seconds = 0
        self.serve(args)
        self.assertEqual(self.source.search_calls, 0)
        self.assertEqual(self.ctx.store.list_runs(self.watch.watch_id), [])
        self.assertEqual(self.beat(args)['exit_reason'], 'deadline')

    def test_actual_zero_argv_without_heartbeat_is_bounded_and_executes_nothing(self):
        args = cli.build_parser().parse_args(['serve', '--seconds', '0'])
        self.assertEqual(args.heartbeat, '')
        service = SchedulerService(self.ctx)
        with patch('zhiyunbox.runtime.SchedulerService', return_value=service), patch.object(
                service, 'run_forever', side_effect=AssertionError('Zero seconds must never enter forever')):
            code, output = self.serve(args)
        self.assertEqual(code, 0)
        self.assertIn('"state": "stopped"', output)
        self.assertIn('"exit_reason": "deadline"', output)
        self.assertEqual(self.source.search_calls, 0)
        self.assertEqual(self.ctx.store.list_runs(self.watch.watch_id), [])
        self.assertEqual(service.stats['checks']['attempted'], 0)

    def test_actual_default_argv_keeps_forever_mode(self):
        args = cli.build_parser().parse_args(['serve'])
        self.assertIsNone(args.seconds)
        service = SchedulerService(self.ctx)
        with patch('zhiyunbox.runtime.SchedulerService', return_value=service), patch.object(
                service, 'run_forever') as forever, patch.object(service, 'run_until') as bounded:
            self.assertEqual(self.serve(args)[0], 0)
        forever.assert_called_once_with()
        bounded.assert_not_called()

    def test_existing_stop_file_does_not_execute_startup_queue(self):
        stop = Path(self.temp.name) / 'stop'; stop.touch()
        args = self.args(); args.stop_file = str(stop)
        self.serve(args)
        self.assertEqual(self.source.search_calls, 0)
        self.assertEqual(self.ctx.store.list_runs(self.watch.watch_id), [])
        self.assertEqual(self.beat(args)['exit_reason'], 'stop_file')

    def test_slow_startup_keeps_heartbeat_and_stop_drains_only_started_work(self):
        self.assert_slow_startup('stop_file')

    def test_slow_startup_counts_deadline_and_does_not_start_another_check(self):
        self.assert_slow_startup('deadline')

    def assert_slow_startup(self, reason):
        release = threading.Event()
        self.source.release = release
        stop = Path(self.temp.name) / 'stop'
        args = self.args(); args.seconds = 2 if reason == 'stop_file' else .18
        args.stop_file = str(stop)
        outcome, failures = [], []
        def run():
            try:
                outcome.append(self.serve(args))
            except BaseException as exc:
                failures.append(exc)
        worker = threading.Thread(target=run); worker.start()
        try:
            self.assertTrue(self.source.entered.wait(1))
            self.assertTrue(Path(args.heartbeat).exists(), 'First source call must have a heartbeat already')
            first = self.beat(args)
            deadline = time.monotonic()+1
            while time.monotonic() < deadline:
                current = self.beat(args)
                if current['uptime_seconds'] > first['uptime_seconds']:
                    break
                time.sleep(.01)
            self.assertGreater(current['uptime_seconds'], first['uptime_seconds'])
            if reason == 'stop_file':
                stop.touch()
            deadline = time.monotonic()+1
            while time.monotonic() < deadline and self.beat(args)['state'] != 'draining':
                time.sleep(.01)
            self.assertEqual(self.beat(args)['state'], 'draining')
            self.assertTrue(worker.is_alive(), 'Started check still owns storage until it finishes')
        finally:
            release.set(); worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(outcome[0][0], 0)
        beat = self.beat(args)
        self.assertEqual((beat['state'], beat['exit_reason']), ('stopped', reason))
        self.assertEqual(self.source.search_calls, 1)
        self.assertEqual(beat['checks']['attempted'], 1)
        self.assertEqual(beat['checks']['committed'], 1)
        self.assertFalse(any(e.status == 'processing' for e in self.ctx.store.list_outbox(self.ctx.owner_id)))
        if reason == 'deadline':
            self.assertGreater(beat['deadline_overrun_seconds'], 0)

    def test_default_forever_executes_first_queue_promptly_in_counted_job(self):
        service = SchedulerService(self.ctx)
        args = self.args(); args.seconds = None; args.heartbeat = ''
        def interrupt_after_first_queue(_seconds):
            self.assertTrue(self.source.entered.wait(1), 'First queue must not wait for the 30s interval')
            raise KeyboardInterrupt
        with patch('zhiyunbox.runtime.SchedulerService', return_value=service), patch(
                'zhiyunbox.runtime.time.sleep', side_effect=interrupt_after_first_queue):
            self.assertEqual(self.serve(args)[0], 0)
        self.assertGreaterEqual(service.stats['checks']['committed'], 1)
        self.assertFalse(service.sched.running)
        self.assertFalse(any(e.status == 'processing' for e in self.ctx.store.list_outbox(self.ctx.owner_id)))

    def test_heartbeat_writer_survives_real_brief_open_reader(self):
        service = SchedulerService(self.ctx)
        target = Path(self.temp.name) / 'writer.json'
        service._write_heartbeat(str(target), {'sequence': 1})
        entered, failures = threading.Event(), []
        def write():
            entered.set()
            try:
                service._write_heartbeat(str(target), {'sequence': 2})
            except BaseException as exc:
                failures.append(exc)
        with target.open('r', encoding='utf-8') as reader:
            self.assertEqual(json.load(reader), {'sequence': 1})
            worker = threading.Thread(target=write); worker.start()
            self.assertTrue(entered.wait(1))
            time.sleep(.08)
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'sequence': 2})

    @unittest.skipUnless(sys.platform == 'win32', 'Windows reader-sharing boundary')
    def test_heartbeat_sustained_reader_fails_bounded_and_keeps_previous_json(self):
        service = SchedulerService(self.ctx)
        target = Path(self.temp.name) / 'writer.json'
        service._write_heartbeat(str(target), {'sequence': 1})
        original = target.read_bytes()
        with target.open('r', encoding='utf-8'):
            started = time.monotonic()
            with self.assertRaises(PermissionError):
                service._write_heartbeat(str(target), {'sequence': 2})
            elapsed = time.monotonic()-started
            self.assertLess(elapsed, .7)
            self.assertEqual(target.read_bytes(), original)
        self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'sequence': 1})

    def test_other_heartbeat_replace_errors_are_not_silenced_or_retried(self):
        service = SchedulerService(self.ctx)
        target = Path(self.temp.name) / 'writer.json'
        service._write_heartbeat(str(target), {'sequence': 1})
        with patch.object(Path, 'replace', side_effect=OSError('controlled filesystem fault')) as replace:
            with self.assertRaisesRegex(OSError, 'controlled filesystem fault'):
                service._write_heartbeat(str(target), {'sequence': 2})
        replace.assert_called_once()
        self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'sequence': 1})


if __name__ == '__main__':
    unittest.main()
