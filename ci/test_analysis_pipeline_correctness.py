"""
Analysis-pipeline correctness regressions.

* add_files truncates over-length worker-supplied strings to their column width.
  On PostgreSQL an over-length INSERT raises "value too long" and the worker
  retries the same batch forever until it dead-letters; SQLite silently accepts
  it, so this behaviour would ship untested without an explicit check.

* The cancel route deletes a pending analysis only if it is STILL pending at
  write time (rowcount-guarded), so a worker that atomically claims the job
  between the status read and the delete can't have a running job deleted out
  from under it.

Run:
    SQLALCHEMY_DATABASE_URI=sqlite:///:memory: SECRET_KEY=test WORKER_API_KEY=test \\
        python -m unittest ci.test_analysis_pipeline_correctness -v
"""

import json
import os
import sys
import unittest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'ci-pipeline-test-key')
os.environ.setdefault('WORKER_API_KEY', 'ci-test-worker-key')

_WORKER_KEY = os.environ['WORKER_API_KEY']
_AUTH = {'X-API-Key': _WORKER_KEY}


class TestExtractionAPI(unittest.TestCase):
    """File registration and conversion queue regressions."""

    @classmethod
    def setUpClass(cls):
        from arcology_shared.enums import ArtefactType
        from myapp.app import create_app
        from myapp.database import Artefact, FilesystemType, Item, Partition
        from myapp.extensions import db

        cls.app = create_app()
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.client = cls.app.test_client()
        cls.db = db
        with cls.app.app_context():
            db.create_all()
            item = Item(name='item')
            db.session.add(item)
            db.session.flush()
            art = Artefact(item_id=item.id, label='disc',
                           artefact_type=ArtefactType.RAW_SECTOR,
                           original_filename='d.img', storage_path='uploads/d.img')
            db.session.add(art)
            db.session.flush()
            part = Partition(artefact_id=art.id, partition_index=0,
                             filesystem=FilesystemType.UNKNOWN)
            db.session.add(part)
            db.session.commit()
            cls.partition_uuid = part.uuid
            cls.artefact_uuid = art.uuid

    def test_overlong_path_and_attributes_are_truncated(self):
        long_path = 'A' * 1500          # column is String(1000)
        long_attrs = 'W' * 200          # column is String(50)
        resp = self.client.post(
            f'/api/partitions/{self.partition_uuid}/files',
            json={'files': [{
                'path': long_path,
                'filename': 'F' * 400,   # column is String(255)
                'attributes': long_attrs,
            }]},
            headers=_AUTH,
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        with self.app.app_context():
            from myapp.database import ExtractedFile, Partition
            part = Partition.query.filter_by(uuid=self.partition_uuid).first()
            ef = ExtractedFile.query.filter_by(partition_id=part.id).first()
            self.assertIsNotNone(ef)
            self.assertEqual(len(ef.path), 1000)
            self.assertEqual(len(ef.filename), 255)
            self.assertEqual(len(ef.attributes), 50)

    def test_conversion_batch_reuses_successful_jobs_on_retry(self):
        from arcology_shared.hints import HintKey
        from myapp.database import Analysis, AnalysisStatus, ApiKey, ArtefactRestriction, User
        from myapp.enums import ApiKeyPermission, RestrictionType

        url = f'/api/artefacts/{self.artefact_uuid}/analysis'
        hints = {HintKey.CONVERSION_PARENT_UUID: 'parent-a', HintKey.CONVERSION_FILE_IDS: [1, 2]}
        payload = {'analysis_type': 'format_convert', 'hints': json.dumps(hints)}
        queued = self.client.post(url, json=payload, headers=_AUTH)
        self.assertEqual(queued.status_code, 201)
        identifier = queued.get_json()['uuid']
        with self.app.app_context():
            job = Analysis.query.filter_by(uuid=identifier).one()
            job.status, job.success = AnalysisStatus.COMPLETED, True
            job.details = json.dumps({'outputs': [{'type': 'text', 'text': 'restricted content'}]})
            self.db.session.add(ArtefactRestriction(
                artefact_id=job.artefact_id, restriction_type=RestrictionType.PII))
            contributor = User(username='conversion-contributor', password_hash='unused', can_use_api=True)
            self.db.session.add(contributor)
            self.db.session.flush()
            api_key, contributor_key = ApiKey.create(contributor.id, 'contributor', ApiKeyPermission.READ_UPLOAD)
            self.db.session.add(api_key)
            self.db.session.commit()

        retried = self.client.post(url, json=payload, headers=_AUTH)
        self.assertEqual(retried.status_code, 200)
        self.assertEqual(retried.get_json()['uuid'], identifier)
        restricted_retry = self.client.post(url, json=payload, headers={'X-API-Key': contributor_key})
        self.assertEqual(restricted_retry.status_code, 200)
        self.assertIsNone(restricted_retry.get_json()['details'])
        hints[HintKey.CONVERSION_PARENT_UUID] = 'parent-b'
        payload['hints'] = json.dumps(hints)
        rerun = self.client.post(url, json=payload, headers=_AUTH)
        self.assertEqual(rerun.status_code, 201)
        self.assertNotEqual(rerun.get_json()['uuid'], identifier)

    def test_conversion_batches_are_only_polled_and_claimed_by_compatible_workers(self):
        from arcology_shared.hints import CONVERSION_BATCH_WORKER_HEADER

        url = f'/api/artefacts/{self.artefact_uuid}/analysis/conversion-batch'
        batch = self.client.post(url, json={
            'analysis_type': 'format_convert',
            'hints': r'{"conversion_parent_uuid":"capability-test","\u0063onversion_file_ids":[3]}',
        }, headers=_AUTH)
        self.assertEqual(batch.status_code, 201, batch.data)
        batch_id = batch.get_json()['id']
        worker = {**_AUTH, CONVERSION_BATCH_WORKER_HEADER: '1'}
        pending = '/api/analysis/pending?types=FORMAT_CONVERT'
        old_jobs = self.client.get(pending, headers=_AUTH).get_json()['analyses']
        new_jobs = self.client.get(pending, headers=worker).get_json()['analyses']
        self.assertNotIn(batch_id, {job['id'] for job in old_jobs})
        self.assertIn(batch_id, {job['id'] for job in new_jobs})

        claim = {'claim_worker': True, 'status': 'running'}
        claim_url = f'/api/analysis/{batch_id}'
        self.assertFalse(self.client.put(claim_url, json=claim, headers=_AUTH).get_json()['claimed'])
        self.assertTrue(self.client.put(claim_url, json=claim, headers=worker).get_json()['claimed'])


class TestCancelRaceGuard(unittest.TestCase):
    """Cancelling a job that has since started running is a no-op."""

    @classmethod
    def setUpClass(cls):
        from arcology_shared.enums import ArtefactType
        from myapp.app import create_app
        from myapp.database import Artefact, Item, User, UserPermission
        from myapp.extensions import db

        cls.app = create_app()
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.client = cls.app.test_client()
        cls.db = db
        with cls.app.app_context():
            db.create_all()
            admin = User(username='pipe-admin', password_hash='x', is_admin=True,
                         permission=UserPermission.READ_WRITE)
            db.session.add(admin)
            item = Item(name='item', owner_id=None)
            db.session.add(item)
            db.session.flush()
            art = Artefact(item_id=item.id, label='disc',
                           artefact_type=ArtefactType.RAW_SECTOR,
                           original_filename='d.img', storage_path='uploads/d2.img')
            db.session.add(art)
            db.session.flush()
            db.session.commit()
            cls.admin_id = admin.id
            cls.artefact_id = art.id

    def _login(self):
        with self.client.session_transaction() as sess:
            sess['_user_id'] = str(self.admin_id)
            sess['_fresh'] = True

    def _make_analysis(self, status):
        from arcology_shared.enums import AnalysisType
        from myapp.database import Analysis, AnalysisStatus
        with self.app.app_context():
            a = Analysis(artefact_id=self.artefact_id,
                         analysis_type=AnalysisType.METADATA_EXTRACT,
                         status=getattr(AnalysisStatus, status))
            self.db.session.add(a)
            self.db.session.commit()
            return a.uuid, a.id

    def test_cancel_pending_deletes(self):
        self._login()
        uuid, aid = self._make_analysis('PENDING')
        resp = self.client.post(f'/analysis/{uuid}/cancel', follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            from myapp.database import Analysis
            self.assertIsNone(self.db.session.get(Analysis, aid))

    def test_cancel_running_is_a_noop(self):
        # A job that a worker has already claimed (RUNNING) must not be deleted
        # by a cancel that raced the claim. _require_analysis_status rejects it
        # up front here; the rowcount guard is the backstop for the TOCTOU where
        # the claim lands after that check.
        self._login()
        uuid, aid = self._make_analysis('RUNNING')
        self.client.post(f'/analysis/{uuid}/cancel', follow_redirects=False)
        with self.app.app_context():
            from myapp.database import Analysis
            self.assertIsNotNone(self.db.session.get(Analysis, aid),
                                 'a running analysis must survive a cancel')


if __name__ == '__main__':
    unittest.main()

# vim: ts=4 sw=4 et
