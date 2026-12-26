"""PostgreSQL regressions for the enqueue and extracted-file registration locks."""

import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import OperationalError
from arcology_shared.enums import ArtefactType
from arcology_shared.hints import HintKey
from myapp.database import Analysis, AnalysisStatus, Artefact, FilesystemType, Item, Partition
from myapp.extensions import db


class TestAnalysisEnqueueConcurrency(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from myapp.app import create_app

        cls.app = create_app()
        cls.app.config.update(TESTING=True, WORKER_API_KEY='enqueue-test-key')
        with cls.app.app_context():
            if db.engine.dialect.name != 'postgresql':
                raise unittest.SkipTest('PostgreSQL required for row-lock concurrency tests')
            cls.schema = 'enqueue_test_' + uuid.uuid4().hex
            cls.engine = db.engine
            with cls.engine.begin() as conn:
                conn.execute(text(f'CREATE SCHEMA {cls.schema}'))
            cls.engine.update_execution_options(schema_translate_map={None: cls.schema})
            db.create_all()

    @classmethod
    def tearDownClass(cls):
        with cls.engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA {cls.schema} CASCADE'))
        cls.engine.dispose()

    def setUp(self):
        with self.app.app_context():
            artefact = Artefact(item=Item(name=self._testMethodName), label='disc',
                                artefact_type=ArtefactType.RAW_SECTOR,
                                original_filename='disc.img', storage_path='disc.img')
            partition = Partition(artefact=artefact, filesystem=FilesystemType.UNKNOWN)
            db.session.add(partition)
            db.session.commit()
            self.artefact_id = artefact.id
            self.delete_artefact_url = f'/api/artefacts/{artefact.uuid}'
            self.enqueue_url = f'/api/artefacts/{artefact.uuid}/analysis'
            self.files_url = f'/api/partitions/{partition.uuid}/files'

    def _post(self, url, payload, *, bound_lock_wait=False):
        with self.app.app_context():
            if bound_lock_wait:
                db.session.execute(text("SET LOCAL lock_timeout = '1s'"))
            return self.app.test_client().post(url, json=payload,
                                               headers={'X-API-Key': 'enqueue-test-key'})

    def _pause_before_insert(self, table, url, payload):
        return self._pause_before_statement(f'INSERT INTO {self.schema}.{table} ', url, payload)

    @contextmanager
    def _pause_before_statement(self, prefix, url, payload):
        reached = Event()
        release = Event()

        def pause(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith(prefix) and not reached.is_set():
                reached.set()
                if not release.wait(10):
                    raise TimeoutError('paused request was not released')

        event.listen(self.engine, 'before_cursor_execute', pause)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                request = pool.submit(self._post, url, payload)
                try:
                    self.assertTrue(reached.wait(10), f'request never reached {prefix!r}')
                    yield request
                finally:
                    release.set()
        finally:
            event.remove(self.engine, 'before_cursor_execute', pause)

    def test_ordinary_and_conversion_batch_enqueues_share_idempotency_lock(self):
        import json

        payload = {'analysis_type': 'format_convert', 'hints': json.dumps({
            HintKey.CONVERSION_PARENT_UUID: 'test-parent', HintKey.CONVERSION_FILE_IDS: [123],
        })}
        conversion_url = f'{self.enqueue_url}/conversion-batch'
        with self._pause_before_insert('analyses', self.enqueue_url, payload) as first:
            # The first request has checked for duplicates and is paused before
            # it inserts. Let PostgreSQL report whether the second must wait.
            with self.assertRaises(OperationalError) as error:
                self._post(conversion_url, payload, bound_lock_wait=True)
            cause = error.exception.orig
            self.assertEqual(getattr(cause, 'sqlstate', None) or getattr(cause, 'pgcode', None), '55P03')

        created = first.result()
        reused = self._post(conversion_url, payload)
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(reused.status_code, 200, reused.data)
        self.assertEqual(reused.json['uuid'], created.json['uuid'])
        with self.app.app_context():
            count = db.session.scalar(select(func.count(Analysis.id)).where(Analysis.artefact_id == self.artefact_id))
            self.assertEqual(count, 1)

    def test_enqueue_can_finish_while_file_registration_holds_artefact_lock(self):
        payload = {'files': [{'path': 'a', 'filename': 'a'}]}
        with self._pause_before_insert('extracted_files', self.files_url, payload) as registration:
            queued = self._post(self.enqueue_url, {'analysis_type': 'metadata_extract'}, bound_lock_wait=True)
        registered = registration.result()
        self.assertEqual(queued.status_code, 201, queued.data)
        self.assertEqual(registered.status_code, 200, registered.data)
        self.assertEqual(registered.json['added'], 1)

    def test_artefact_deletion_cancels_job_from_in_flight_enqueue(self):
        payload = {'analysis_type': 'metadata_extract'}
        with self._pause_before_insert('analyses', self.enqueue_url, payload) as enqueue:
            # The enqueue holds the artefact row lock but its new job is not
            # visible yet. Deletion must wait before its cancellation sweep.
            with self.assertRaises(OperationalError) as error, self.app.app_context():
                db.session.execute(text("SET LOCAL lock_timeout = '1s'"))
                self.app.test_client().delete(self.delete_artefact_url, headers={'X-API-Key': 'enqueue-test-key'})
            cause = error.exception.orig
            self.assertEqual(getattr(cause, 'sqlstate', None) or getattr(cause, 'pgcode', None), '55P03')

        created = enqueue.result()
        self.assertEqual(created.status_code, 201, created.data)
        response = self.app.test_client().delete(self.delete_artefact_url, headers={'X-API-Key': 'enqueue-test-key'})
        self.assertEqual(response.status_code, 204, response.data)

        with self.app.app_context():
            job = Analysis.query.filter_by(uuid=created.json['uuid']).one()
            self.assertEqual(job.status, AnalysisStatus.FAILED)
            self.assertTrue(job.artefact.pending_deletion)
        self.assertEqual(self._post(self.enqueue_url, payload).status_code, 404)

    def test_enqueue_rechecks_artefact_deletion_after_loading_visibility(self):
        payload = {'analysis_type': 'metadata_extract'}
        with self._pause_before_statement('SELECT pg_advisory_xact_lock', self.enqueue_url, payload) as enqueue:
            # The initial lookup already accepted this artefact. Deletion can
            # still commit before enqueue reaches its guarded row lock.
            response = self.app.test_client().delete(
                self.delete_artefact_url, headers={'X-API-Key': 'enqueue-test-key'},
            )
            self.assertEqual(response.status_code, 204, response.data)
        response = enqueue.result()
        self.assertEqual(response.status_code, 404, response.data)

    def test_enqueue_conflicts_with_legacy_artefact_deletion_marker(self):
        payload = {'analysis_type': 'metadata_extract'}
        with self._pause_before_insert('analyses', self.enqueue_url, payload) as enqueue:
            with self.assertRaises(OperationalError) as error, self.app.app_context():
                db.session.execute(text("SET LOCAL lock_timeout = '1s'"))
                # The older delete route updates the non-key flag directly.
                db.session.execute(
                    update(Artefact).where(Artefact.id == self.artefact_id).values(pending_deletion=True)
                )
            cause = error.exception.orig
            self.assertEqual(getattr(cause, 'sqlstate', None) or getattr(cause, 'pgcode', None), '55P03')
        self.assertEqual(enqueue.result().status_code, 201)

    def test_overlapping_file_registrations_keep_both_partition_counter_deltas(self):
        first_payload = {'files': [{'path': 'first', 'filename': 'first'}]}
        second_payload = {'files': [{'path': 'second', 'filename': 'second'}]}
        first_inserting = Event()
        release_first = Event()
        second_read = Event()
        lock_count = 0
        insert_prefix = f'INSERT INTO {self.schema}.extracted_files '

        def coordinate_registrations(conn, cursor, statement, parameters, context, executemany):
            nonlocal lock_count
            if statement.startswith('SELECT pg_advisory_xact_lock'):
                lock_count += 1
                if lock_count == 2:
                    second_read.set()
            if statement.startswith(insert_prefix) and not first_inserting.is_set():
                first_inserting.set()
                if not release_first.wait(10):
                    raise TimeoutError('paused registration was not released')

        event.listen(self.engine, 'before_cursor_execute', coordinate_registrations)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self._post, self.files_url, first_payload)
                try:
                    self.assertTrue(first_inserting.wait(10), 'first request never reached its insert')
                    second = pool.submit(self._post, self.files_url, second_payload)
                    # The second request has read the old partition counters.
                    self.assertTrue(second_read.wait(10), 'second request never reached its lock')
                finally:
                    release_first.set()
        finally:
            event.remove(self.engine, 'before_cursor_execute', coordinate_registrations)

        for registered in (first.result(), second.result()):
            self.assertEqual(registered.status_code, 200, registered.data)
            self.assertEqual(registered.json['added'], 1)
        with self.app.app_context():
            partition = Partition.query.filter_by(artefact_id=self.artefact_id).one()
            self.assertEqual((partition.total_files, partition.unique_files), (2, 2))
