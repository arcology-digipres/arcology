"""Historical table copies, bounded scanning and independent recovery views."""

import json
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from worker.arcworker.analyses.recovery import process_filesystem_recovery
from worker.arcworker.exceptions import JobCancelledException
from worker.arcworker.tools.base import clear_cancel_event, set_cancel_event
from worker.arcworker.tools.recovery import discover_tables, parse_table, validate_ufs


def table(timestamp=1, start=64, length=32):
    raw = bytearray(232)
    struct.pack_into('<II', raw, 0, 0x4A657320, timestamp)
    struct.pack_into('<III16s', raw, 8, start, length, 1, b'Root')
    struct.pack_into('<III16s', raw, 8 + 7 * 28, 0, 256, 1, b'All')
    return raw


class TestFilesystemRecovery(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / 'disc.img'
        with self.path.open('wb') as output:
            output.truncate(256 * 1024)

    def write(self, offset, data):
        with self.path.open('r+b') as output:
            output.seek(offset)
            output.write(data)

    def test_exact_copies_not_timestamp_identity(self):
        self.write(512, table())
        self.write(49152, table())
        self.write(102400, table(start=65))
        report = discover_tables(self.path)
        self.assertTrue(report['complete'])
        self.assertEqual(len(report['tables']), 2)
        self.assertEqual(report['tables'][0]['copies'], [512, 49152])
        self.assertEqual(len(report['tables'][0]['interpretations']), 2)

    def test_invalid_entries_do_not_hide_valid_slices(self):
        raw = table()
        struct.pack_into('<III16s', raw, 8 + 28, 999999, 12, 1, b'Bad')
        entries = parse_table(raw, self.path.stat().st_size, 512)
        self.assertEqual([e['status'] for e in entries],
                         ['candidate', 'invalid', *(['inactive'] * 5), 'alias'])
        self.assertEqual(parse_table(raw, 1000, 256), [])

    def test_limits_and_cancellation(self):
        self.write(512, table())
        self.write(1024, table(timestamp=2))
        report = discover_tables(self.path, max_tables=1)
        self.assertFalse(report['complete'])
        self.assertTrue(report['limit_reached'])
        set_cancel_event()
        self.addCleanup(clear_cancel_event)
        with self.assertRaises(JobCancelledException):
            discover_tables(self.path)

    def test_missing_descriptor_and_overlapping_views_extract_separately(self):
        self.write(512, table())
        self.write(1024, table(timestamp=2, start=80))
        worker = MagicMock()
        worker.get_input_path.return_value = self.path
        worker.api.register_derived_artefact.return_value = {'artefact': {'uuid': 'derived'}}

        def validate(image, start, length, **kwargs):
            if (start, length) in ((32768, 16384), (40960, 16384)):
                return dict(status='validated', reader_format='riscix', observed_size=length)
            return None

        with patch('worker.arcworker.analyses.recovery.validate_ufs', side_effect=validate):
            process_filesystem_recovery(worker, {'id': 1}, {'uuid': 'source'}, Path(self.temporary.name))
        self.assertEqual(worker.api.register_derived_artefact.call_count, 2)
        report = json.loads(worker.complete_analysis.call_args.kwargs['details'])
        extracted = [v for v in report['views'] if v['status'] == 'extraction_queued']
        self.assertEqual(len(extracted), 2)
        self.assertTrue(all(v['overlaps'] for v in extracted))

    def test_normal_view_is_not_queued_twice(self):
        self.write(512, table())
        worker = MagicMock()
        worker.get_input_path.return_value = self.path
        worker.api.register_derived_artefact.return_value = {'artefact': {'uuid': 'derived'}}
        normal = dict(start_byte=32768, size_bytes=16384, filesystem='ufs')
        with patch('worker.arcworker.analyses.recovery.validate_ufs', return_value={
                'status': 'validated', 'reader_format': 'riscix', 'observed_size': 16384}):
            process_filesystem_recovery(worker, {'id': 1, 'hints': json.dumps({'normal_views': [normal]})},
                                        {'uuid': 'source'}, Path(self.temporary.name))
        report = json.loads(worker.complete_analysis.call_args.kwargs['details'])
        self.assertTrue(any(v['status'] == 'normal_pipeline' for v in report['views']))

    def test_reader_variants_and_timeout_are_not_silently_selected(self):
        from ci.test_ufs_extraction import make_image
        self.path.write_bytes(make_image())

        def run(cmd, **kwargs):
            row = {'schema_version': 1, 'inode': {'uid': 3 if cmd[2] == 'riscix' else 4}}
            kwargs['stdout_file'].write(json.dumps(row).encode() + b'\n')
            return subprocess.CompletedProcess(cmd, 0)

        with patch('worker.arcworker.tools.recovery.run_tool', side_effect=run):
            result = validate_ufs(self.path, 0, self.path.stat().st_size)
        self.assertEqual(result['status'], 'ambiguous')
        with patch('worker.arcworker.tools.recovery.run_tool',
                   side_effect=[subprocess.TimeoutExpired('reader', 1),
                                subprocess.CompletedProcess('reader', 1)]):
            result = validate_ufs(self.path, 0, self.path.stat().st_size)
        self.assertEqual(result['status'], 'unresolved')
        self.assertIn('timed out', result['errors'][0])
        with patch('worker.arcworker.tools.recovery.run_tool', return_value=
                   subprocess.CompletedProcess('reader', 1, stderr=b'Invalid root inode')):
            result = validate_ufs(self.path, 0, self.path.stat().st_size)
        self.assertEqual(result['status'], 'unreadable')
        self.assertEqual(len(result['rejected_interpretations']), 2)
        self.assertEqual(result['rejected_interpretations'][0]['error'], 'Invalid root inode')

    def test_different_reader_is_not_hidden_by_normal_ufs_claim(self):
        worker = MagicMock()
        worker.get_input_path.return_value = self.path
        worker.api.register_derived_artefact.return_value = {'artefact': {'uuid': 'derived'}}
        normal = dict(start_byte=0, size_bytes=self.path.stat().st_size, filesystem='ufs')
        with patch('worker.arcworker.analyses.recovery.validate_ufs', return_value={
                'status': 'validated', 'reader_format': 'bsd44', 'observed_size': 16384}):
            process_filesystem_recovery(worker, {'id': 1, 'hints': json.dumps({'normal_views': [normal]})},
                                        {'uuid': 'source'}, Path(self.temporary.name))
        worker.api.register_derived_artefact.assert_called_once()
        self.assertEqual(worker.api.queue_analysis.call_args.kwargs['hints']['container_format'],
                         'UFS1/FFS (bsd44)')

    @unittest.skipUnless(shutil.which('ufsreader'), 'ufsreader is not installed')
    def test_real_reader_validates_anonymous_old_ffs(self):
        from ci.test_ufs_extraction import make_image
        self.path.write_bytes(make_image())
        result = validate_ufs(self.path, 0, self.path.stat().st_size)
        self.assertEqual(result['status'], 'validated', result)
        self.assertEqual(result['reader_format'], 'riscix')

    def test_extraction_routes_reader_hint_independently_of_display_label(self):
        from ci.test_ufs_extraction import make_image
        from worker.arcworker.analyses import extraction
        from worker.arcworker.tools import acorn
        self.path.write_bytes(make_image())
        worker = MagicMock()
        worker._resolve_partition_image.return_value = self.path
        worker.api.register_file_listing.return_value = ({'uuid': 'partition'}, {})
        with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                patch('worker.arcworker.utils.paths.get_output_path',
                      return_value=Path(self.temporary.name) / 'out'), \
                patch.object(extraction, 'extract_ufs', return_value={
                    'success': True, 'tool': 'ufsreader', 'files': []}) as extractor:
            extraction.process_file_extraction(worker, {'id': 1, 'hints': json.dumps({
                'ufs_reader_format': 'bsd44', 'container_format': 'Recovered NetBSD volume'})},
                {'uuid': 'art', 'artefact_type': 'raw_sector'}, Path(self.temporary.name))
        self.assertEqual(extractor.call_args.kwargs['reader_format'], 'bsd44')


class TestRecoveryAPI(unittest.TestCase):
    def setUp(self):
        from myapp.app import create_app
        from myapp.database import Artefact, ArtefactType, Item
        from myapp.extensions import db
        self.app = create_app()
        self.app.config.update(TESTING=True, LOGIN_DISABLED=True, WTF_CSRF_ENABLED=False)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        item = Item(name='Recovered views')
        db.session.add(item)
        db.session.flush()
        self.art = Artefact(item_id=item.id, label='Historical disc',
                            artefact_type=ArtefactType.RAW_SECTOR, original_filename='disc.img',
                            storage_path='uploads/disc.img')
        db.session.add(self.art)
        db.session.commit()
        self.client = self.app.test_client()
        self.headers = {'X-API-Key': self.app.config['WORKER_API_KEY']}

    def tearDown(self):
        from myapp.extensions import db
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_background_priority_and_completed_recovery_listing_reuse(self):
        from myapp.database import Analysis, AnalysisStatus
        from myapp.extensions import db
        url = f'/api/artefacts/{self.art.uuid}/analysis'
        response = self.client.post(url, json={'analysis_type': 'filesystem_recovery'}, headers=self.headers)
        self.assertEqual(response.status_code, 201)

        job = db.session.scalar(db.select(Analysis))
        self.assertEqual(job.priority, -10)
        hints = json.dumps({'recovery_view': '0:65536:riscix', 'filesystem': 'ufs'})
        payload = {'analysis_type': 'file_extraction', 'hints': hints}
        response = self.client.post(url, json=payload, headers=self.headers)
        self.assertEqual(response.status_code, 201)
        identifier = response.get_json()['uuid']
        job = db.session.scalar(db.select(Analysis).filter_by(uuid=identifier))
        job.status = AnalysisStatus.COMPLETED
        db.session.commit()
        response = self.client.post(url, json=payload, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['uuid'], identifier)
        # Normal extraction requests retain intentional re-run semantics.
        job.hints = None
        db.session.commit()
        response = self.client.post(url, json={'analysis_type': 'file_extraction'}, headers=self.headers)
        self.assertEqual(response.status_code, 201)

    def test_recovery_report_renders_unresolved_variants_and_limits(self):
        from myapp.database import Analysis, AnalysisStatus, AnalysisType
        from myapp.extensions import db
        report = dict(complete=False, validation_limited=True, views=[dict(
            start_byte=32768, size_bytes=16384, provenance=[],
            validation={'status': 'ambiguous'}, status='unresolved', overlaps=[], normal_overlaps=[0])])
        db.session.add(Analysis(artefact_id=self.art.id, analysis_type=AnalysisType.FILESYSTEM_RECOVERY,
                                status=AnalysisStatus.COMPLETED, details=json.dumps(report)))
        db.session.commit()
        response = self.client.get(f'/items/{self.art.item.uuid}/artefacts/{self.art.uuid}',
                                   follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('Historical filesystem recovery', html)
        self.assertIn('Unresolved', html)
        self.assertIn('Validation or extraction reached a work limit', html)
        self.assertIn('Overlapping claims', html)


# vim: ts=4 sw=4 et
