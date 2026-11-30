"""Real isolated SQLite contention and loopback uploads; never production data."""
import sqlite3
import threading
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from cloud_sync import CloudSyncService
import test_monitoring as fixtures


class UploadWorkerRecoveryTests(unittest.TestCase):
    setUp = fixtures.CloudSyncTests.setUp
    tearDown = fixtures.CloudSyncTests.tearDown

    def test_locked_ack_and_failed_log_retry_after_unlock_preserves_records(self):
        service = CloudSyncService(self.db_path, f'http://127.0.0.1:{self.server.server_port}',
                                   'test-token', 'site-001', lambda *_: None)
        @contextmanager
        def short_connection():
            db = sqlite3.connect(self.db_path, timeout=.05)
            db.row_factory = sqlite3.Row
            try:
                with db:
                    yield db
            finally:
                db.close()
        service.connect = short_connection
        lock = sqlite3.connect(self.db_path, check_same_thread=False)
        lock.execute('BEGIN IMMEDIATE')
        lock.execute('UPDATE readings SET sync_error=sync_error')
        log_failed = threading.Event()
        def locked_log(*_):
            try:
                with short_connection() as db:
                    db.execute('UPDATE readings SET sync_error=sync_error')
            except sqlite3.OperationalError:
                log_failed.set()
                raise
            finally:
                lock.rollback()
        service.add_log = locked_log
        completed = threading.Event()
        def action():
            n = service.sync_once()
            if n:
                completed.set()
                service._stop.set()
            return n
        worker = threading.Thread(target=service._run_channel, args=('readings', action, .01, True))
        try:
            with self.assertLogs('cloud_sync', level='ERROR'):
                worker.start()
                self.assertTrue(completed.wait(6), 'worker must retry after logging itself fails')
            self.assertTrue(log_failed.is_set())
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertEqual(service.pending_count(), 0)
            self.assertEqual(service.sync_once(), 0)
            # Lost local ACK resends the same idempotency key, not a new record.
            self.assertEqual(len(self.received), 2)
            self.assertEqual(self.received[0]['readings'], self.received[1]['readings'])
            with short_connection() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM readings').fetchone()[0], 2)
                self.assertIsNone(db.execute("SELECT synced_at FROM readings WHERE site_id='old-site'").fetchone()[0])
                self.assertEqual(db.execute('SELECT count(*) FROM readings WHERE sync_quarantined_at IS NOT NULL').fetchone()[0], 0)
        finally:
            service._stop.set()
            lock.rollback()
            worker.join(2)
            lock.close()

    def test_supervisor_restarts_only_exited_channel_and_stops_cleanly(self):
        service = CloudSyncService(self.db_path, 'https://example.invalid', 'test-token',
                                   'site-001', lambda *_: None, remote_discovery_enabled=False)
        calls = {}
        restarted = threading.Event()
        def channel(name, *_):
            calls[name] = calls.get(name, 0) + 1
            if name == 'readings' and calls[name] == 1:
                return  # Unexpected exit; no outbound calls in this test.
            if name == 'readings':
                restarted.set()
            service._stop.wait()
        with patch.object(service, '_run_channel', side_effect=channel):
            service.start()
            try:
                self.assertTrue(restarted.wait(4))
                self.assertEqual(calls['latest'], 1)
                self.assertEqual(calls['heartbeat'], 1)
                self.assertEqual(calls['readings'], 2)
            finally:
                service.stop()
        self.assertFalse(service._thread.is_alive())
        self.assertTrue(all(not worker.is_alive() for worker in service._workers.values()))

    def test_failed_fallback_logger_cannot_escape(self):
        service = CloudSyncService(self.db_path, 'https://example.invalid', 'test-token',
                                   'site-001', lambda *_: None)
        service.add_log = lambda *_: (_ for _ in ()).throw(sqlite3.OperationalError('locked'))
        with patch('cloud_sync.logging.getLogger', side_effect=OSError('stderr closed')):
            service._log_channel_error('cloud_sync_failed', 'readings failure')
