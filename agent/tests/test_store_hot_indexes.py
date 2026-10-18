"""Two indexes preserve old rows, deterministic runs and atomic queue selection."""
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from zhiyunbox.models import CheckRun, OutboxEvent
from zhiyunbox.storage import Store


class Rollback(Exception):
    pass


class StoreHotIndexes(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'old.db'
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def remove_new_indexes(self):
        self.store.conn.execute('DROP INDEX IF EXISTS idx_run_watch_started')
        self.store.conn.execute('DROP INDEX IF EXISTS idx_outbox_owner_active')

    def run_record(self, number):
        return CheckRun(run_id=f'run-{number:03}', task_id='task-A', owner_id='owner-A',
                        watch_id='watch-A', started_at='2026-10-18T09:00:00+08:00',
                        status='failed', source_status='incomplete')

    def event(self, name, *, owner='owner-A', status='pending', available='2026-10-18T09:00:00+08:00', claim=''):
        event = OutboxEvent(event_id=name, owner_id=owner, watch_id=f'watch-{owner}',
                            aggregate_type='watch', aggregate_id=f'watch-{owner}', version=1,
                            kind='check.requested', payload={'reason': 'scheduled_review'},
                            status=status, available_at=available, claim_until=claim,
                            created_at='2026-10-18T09:00:00+08:00')
        self.store.enqueue(event)
        return event

    def claim_rollback(self, **kwargs):
        try:
            with self.store.tx():
                selected = self.store.claim_outbox(**kwargs)
                values = [event.model_dump() for event in selected]
                raise Rollback()
        except Rollback:
            return values

    def test_reopening_old_indexless_database_is_idempotent_and_preserves_all_data(self):
        self.remove_new_indexes()
        self.store.save_run(self.run_record(1))
        self.event('old-pending')
        before = {table: [tuple(row) for row in self.store.conn.execute(f'SELECT * FROM {table}')]
                  for table in ('check_run', 'outbox')}
        self.store.close()
        for _ in range(2):
            reopened = Store(self.path)
            try:
                names = {row['name'] for row in reopened.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertTrue({'idx_run_watch_started', 'idx_outbox_owner_active'} <= names)
                for table, rows in before.items():
                    self.assertEqual([tuple(row) for row in reopened.conn.execute(f'SELECT * FROM {table}')], rows)
            finally:
                reopened.close()

    def test_equal_started_at_keeps_explicit_descending_rowid_order(self):
        self.remove_new_indexes()
        for number in range(80):
            self.store.save_run(self.run_record(number))
        before = [run.model_dump() for run in self.store.list_runs('watch-A')]
        self.assertEqual([run['run_id'] for run in before], [f'run-{i:03}' for i in range(79, 29, -1)])
        self.store.init_db()
        self.assertEqual([run.model_dump() for run in self.store.list_runs('watch-A')], before)
        self.assertEqual(self.store.list_runs('no-such-watch'), [])

    def test_owner_time_claim_null_and_equal_time_selection_matches_original_index(self):
        self.remove_new_indexes()
        self.event('pending')
        self.event('expired', status='processing', claim='2026-10-18T09:59:59+08:00')
        self.event('held', status='processing', claim='2026-10-18T10:00:01+08:00')
        self.event('future', available='2026-10-18T10:00:01+08:00')
        self.event('done', status='done')
        self.event('foreign', owner='owner-B')
        self.event('null-time', available='')
        # Old schemas explicitly permit null SQL availability/claim timestamps.
        self.store.conn.execute("UPDATE outbox SET available_at=NULL,claim_until=NULL WHERE event_id='null-time'")
        self.event('processing-null', status='processing')
        args = dict(now='2026-10-18T10:00:00+08:00', owner_id='owner-A', claim_owner='consumer', limit=20)
        before = self.claim_rollback(**args)
        self.assertEqual({event['event_id'] for event in before}, {'pending', 'expired', 'null-time', 'processing-null'})
        unfiltered = self.claim_rollback(**{**args, 'owner_id': ''})
        untouched = {name: self.store.get_outbox_event(name).model_dump() for name in ('held', 'future', 'foreign', 'done')}
        self.store.init_db()
        self.assertEqual(self.claim_rollback(**args), before)
        self.assertEqual(self.claim_rollback(**{**args, 'owner_id': ''}), unfiltered)
        claimed = self.store.claim_outbox(**args)
        self.assertEqual({event.event_id for event in claimed}, {event['event_id'] for event in before})
        self.assertTrue(all(event.claim_owner == 'consumer' and event.status == 'processing' for event in claimed))
        for name, row in untouched.items():
            self.assertEqual(self.store.get_outbox_event(name).model_dump(), row)
        self.assertEqual(self.store.claim_outbox(**args), [])

    def test_two_independent_connections_claim_each_event_only_once(self):
        for number in range(8):
            self.event(f'work-{number}')
        foreign = self.event('foreign', owner='owner-B').model_dump()
        other = Store(self.path)
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)
        batches, errors = [], []

        def claim(store, holder):
            try:
                barrier.wait(timeout=2)
                events = store.claim_outbox(limit=5, owner_id='owner-A', claim_owner=holder,
                                            now='2026-10-18T10:00:00+08:00')
                batches.append({event.event_id for event in events})
            except Exception as exc:
                errors.append(exc)

        workers = [threading.Thread(target=claim, args=(store, holder))
                   for store, holder in ((self.store, 'consumer-A'), (other, 'consumer-B'))]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(3)
            self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(batches), 2)
        self.assertEqual(batches[0] & batches[1], set())
        self.assertEqual(batches[0] | batches[1], {f'work-{n}' for n in range(8)})
        self.assertEqual(self.store.get_outbox_event('foreign').model_dump(), foreign)

    def test_legacy_outbox_missing_created_at_migrates_before_index_creation(self):
        self.legacy_outbox_upgrade(all_missing=False)

    def test_legacy_outbox_missing_all_four_migration_columns_upgrades_safely(self):
        self.legacy_outbox_upgrade(all_missing=True)

    def legacy_outbox_upgrade(self, *, all_missing):
        path = Path(self.directory.name) / 'legacy-columns.db'
        conn = sqlite3.connect(path)
        watch = '' if all_missing else 'watch_id TEXT, '
        claims = '' if all_missing else 'claimed_by TEXT, claim_until TEXT, '
        conn.execute('CREATE TABLE outbox (event_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, ' + watch +
                     'aggregate_type TEXT, aggregate_id TEXT, version INTEGER, kind TEXT, '
                     'status TEXT NOT NULL, available_at TEXT, ' + claims + 'data TEXT NOT NULL)')
        event = OutboxEvent(event_id='legacy-event', owner_id='legacy-owner', watch_id='legacy-watch',
                            aggregate_type='watch', aggregate_id='legacy-watch', version=1,
                            kind='check.requested', available_at='2026-10-18T09:00:00+08:00')
        names = [row[1] for row in conn.execute('PRAGMA table_info(outbox)')]
        columns = ','.join(names)
        raw = dict(event_id=event.event_id, owner_id=event.owner_id, watch_id=event.watch_id,
                   aggregate_type=event.aggregate_type, aggregate_id=event.aggregate_id,
                   version=event.version, kind=event.kind, status=event.status,
                   available_at=event.available_at, claimed_by=event.claim_owner,
                   claim_until=event.claim_until, data=event.model_dump_json())
        values = tuple(raw[name] for name in names)
        conn.execute('INSERT INTO outbox VALUES (' + ','.join('?' for _ in names) + ')', values)
        conn.commit()
        conn.close()
        for _ in range(2):
            migrated = Store(path)
            try:
                self.assertEqual(tuple(migrated.conn.execute(f'SELECT {columns} FROM outbox').fetchone()), values)
                self.assertIsNone(migrated.conn.execute('SELECT created_at FROM outbox').fetchone()[0])
                self.assertEqual(migrated.get_outbox_event(event.event_id).model_dump(), event.model_dump())
                index_columns = [row['name'] for row in migrated.conn.execute('PRAGMA index_info(idx_outbox_owner_active)')]
                self.assertEqual(index_columns, ['owner_id', 'status', 'available_at', 'created_at'])
                self.assertEqual([row['name'] for row in migrated.conn.execute('PRAGMA index_info(idx_outbox_watch)')],
                                 ['watch_id', 'status'])
                if all_missing:
                    self.assertEqual(tuple(migrated.conn.execute('SELECT watch_id,claimed_by,claim_until,created_at FROM outbox').fetchone()),
                                     (None, None, None, None))
            finally:
                migrated.close()


if __name__ == '__main__':
    unittest.main()
