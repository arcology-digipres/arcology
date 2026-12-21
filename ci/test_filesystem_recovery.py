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

    def test_recovered_ufs_view_is_not_hidden_by_a_coexisting_adfs_record(self):
        from worker.arcworker.analyses import extraction
        from worker.arcworker.tools.filesystems import Candidate, EvidenceLevel, resolve
        candidates = [Candidate(('adfs',), EvidenceLevel.VALIDATED, 'filecore', ('Valid map',)),
                      Candidate(('ufs',), EvidenceLevel.SIGNATURE, 'ufs1_superblock', ('Magic',))]
        worker = MagicMock()
        worker._resolve_partition_image.return_value = self.path
        worker.api.register_file_listing.return_value = ({'uuid': 'partition'}, {})
        hints = {'filesystem': 'ufs', 'recovery_view': '0:65536:bsd44', 'ufs_reader_format': 'bsd44'}
        with patch.object(extraction, 'identify_filesystem', return_value=resolve(candidates)), \
                patch('worker.arcworker.utils.paths.get_output_path',
                      return_value=Path(self.temporary.name) / 'out'), \
                patch.object(extraction, 'extract_ufs', return_value={
                    'success': True, 'tool': 'ufsreader', 'files': []}) as ufs, \
                patch.object(extraction, 'extract_acorn') as acorn:
            extraction.process_file_extraction(worker, {'id': 1, 'hints': json.dumps(hints)},
                {'uuid': 'art', 'artefact_type': 'raw_sector'}, Path(self.temporary.name))
        ufs.assert_called_once()
        acorn.assert_not_called()
        self.assertEqual(worker.api.register_file_listing.call_args.args[2], 'ufs')
        details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
        self.assertEqual(details['identification']['filesystem'], 'ufs')
        self.assertEqual(details['source_identification']['filesystem'], 'adfs')

        worker.reset_mock()
        with patch.object(extraction, 'identify_filesystem', return_value=resolve(candidates[:1])), \
                patch('worker.arcworker.utils.paths.get_output_path',
                      return_value=Path(self.temporary.name) / 'out'), \
                patch.object(extraction, 'extract_acorn') as acorn:
            extraction.process_file_extraction(worker, {'id': 2, 'hints': json.dumps(hints)},
                {'uuid': 'art', 'artefact_type': 'raw_sector'}, Path(self.temporary.name))
        acorn.assert_not_called()
        worker.api.register_file_listing.assert_not_called()
        worker.fail_analysis.assert_called_once()

    @unittest.skipUnless(shutil.which('ufsreader'), 'ufsreader is not installed')
    def test_real_extraction_handler_creates_the_reset_output_directory(self):
        from ci.test_ufs_extraction import make_image
        from worker.arcworker.analyses import extraction
        from worker.arcworker.tools import acorn
        self.path.write_bytes(make_image())
        worker = MagicMock()
        worker._resolve_partition_image.return_value = self.path
        worker.api.register_file_listing.return_value = ({'uuid': 'partition'}, {})
        output = Path(self.temporary.name) / 'out'
        output.mkdir()
        (output / 'stale').write_text('previous run')
        with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                patch('worker.arcworker.utils.paths.get_output_path', return_value=output):
            extraction.process_file_extraction(worker, {'id': 1},
                {'uuid': 'art', 'artefact_type': 'raw_sector'}, Path(self.temporary.name))
        worker.fail_analysis.assert_not_called()
        worker.complete_analysis.assert_called_once()
        records = worker.api.register_file_listing.call_args.args[1]
        self.assertTrue(any(row['path'] == 'file' for row in records))
        self.assertEqual((output / 'file').read_bytes(), b'hello')
        self.assertFalse((output / 'stale').exists())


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
        job.details = json.dumps({'identification': {'filesystem': 'ufs', 'backend': 'ufsreader'}})
        db.session.commit()
        response = self.client.post(url, json=payload, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['uuid'], identifier)
        job.details = json.dumps({'identification': {'filesystem': 'adfs', 'backend': 'acornfsextract'}})
        db.session.commit()
        response = self.client.post(url, json=payload, headers=self.headers)
        self.assertEqual(response.status_code, 201)
        self.assertNotEqual(response.get_json()['uuid'], identifier)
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
        self.assertIn('class="collapse" id="historicalRecovery"', html)
        self.assertIn('aria-label="Toggle Historical filesystem recovery"', html)
        job = db.session.scalar(db.select(Analysis))
        details_url = f'/analysis/{job.uuid}/discovery'
        self.assertIn(details_url, html)
        response = self.client.get(details_url)
        self.assertEqual(response.status_code, 200)
        details = response.get_data(as_text=True)
        self.assertIn('Scan coverage', details)
        self.assertIn('Filesystem views', details)
        self.assertNotIn('&quot;validation_limited&quot;', details)

    def test_partition_navigation_and_filtering_use_the_selected_partition(self):
        from myapp.database import (
            Analysis,
            AnalysisStatus,
            AnalysisType,
            Artefact,
            ArtefactType,
            ExtractedFile,
            FilesystemType,
            Partition,
        )
        from myapp.extensions import db
        recovery = Analysis(artefact_id=self.art.id, analysis_type=AnalysisType.FILESYSTEM_RECOVERY,
                            status=AnalysisStatus.COMPLETED)
        db.session.add(recovery)
        db.session.flush()
        recovered = Artefact(item_id=self.art.item_id, label='Recovered filesystem',
                             artefact_type=ArtefactType.RAW_SECTOR, original_filename='unix.img',
                             storage_path='uploads/unix.img', derived_from_analysis_id=recovery.id,
                             parent_artefact_id=self.art.id)
        db.session.add(recovered)
        db.session.flush()
        first = Partition(artefact_id=self.art.id, partition_index=0, filesystem=FilesystemType.ADFS,
                          label='ADFS boot')
        second = Partition(artefact_id=recovered.id, partition_index=1001, filesystem=FilesystemType.UFS,
                           label='Recovered Unix')
        db.session.add_all([first, second])
        db.session.flush()
        db.session.add_all([
            ExtractedFile(partition_id=first.id, path='boot-only', filename='boot-only'),
            ExtractedFile(partition_id=second.id, path='unix-only', filename='unix-only'),
        ])
        db.session.commit()
        url = f'/items/{self.art.item.uuid}/artefacts/{self.art.uuid}'
        response = self.client.get(url + f'?partition_uuid={second.uuid}', follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('unix-only', html)
        self.assertNotIn('boot-only', html)
        self.assertIn(f'?partition_uuid={second.uuid}#files', html)
        self.assertNotIn("document.querySelector('form[method=", html)

        # A selected partition must retain its own root link, distinct from
        # "All files", both on a multi-partition parent and a single-partition child.
        for art, query in ((self.art, f'?partition_uuid={second.uuid}'), (recovered, '')):
            with self.subTest(artefact=art.uuid):
                response = self.client.get(f'/artefacts/{art.uuid}/dirtree.html{query}')
                self.assertEqual(response.status_code, 200)
                tree_html = response.get_data(as_text=True)
                self.assertIn(f'href="?partition_uuid={second.uuid}&amp;path="', tree_html)
                self.assertIn(f'data-partition="{second.uuid}"', tree_html)
                self.assertIn('dir-tree-partition-root', tree_html)
                self.assertIn('href="?" data-path=""', tree_html)

    def test_directory_tree_links_identify_their_partition(self):
        from myapp.database import ExtractedFile, FilesystemType, Partition
        from myapp.extensions import db
        first = Partition(artefact_id=self.art.id, partition_index=0,
                          filesystem=FilesystemType.ADFS, label='Boot')
        second = Partition(artefact_id=self.art.id, partition_index=2,
                           filesystem=FilesystemType.UFS, label='Unix')
        db.session.add_all([first, second])
        db.session.flush()
        db.session.add_all([
            ExtractedFile(partition_id=first.id, path='tmp/boot-file', filename='boot-file'),
            ExtractedFile(partition_id=second.id, path='tmp/unix-file', filename='unix-file'),
        ])
        db.session.commit()
        response = self.client.get(f'/artefacts/{self.art.uuid}/dirtree.html')
        self.assertEqual(response.status_code, 200)
        tree_html = response.get_data(as_text=True)
        for partition in (first, second):
            self.assertIn(
                f'href="?partition_uuid={partition.uuid}&amp;path=tmp/"',
                tree_html,
            )
            self.assertIn(
                f'data-partition="{partition.uuid}"',
                tree_html,
            )
        self.assertEqual(tree_html.count('data-path="tmp/"'), 2)

        # Navigating into a directory of one partition must leave every other
        # partition visible in the tree (the listing filter is not a tree filter).
        response = self.client.get(
            f'/artefacts/{self.art.uuid}/dirtree.html'
            f'?partition_uuid={first.uuid}&path=tmp/')
        self.assertEqual(response.status_code, 200)
        filtered_html = response.get_data(as_text=True)
        for partition in (first, second):
            self.assertIn(
                f'href="?partition_uuid={partition.uuid}&amp;path=tmp/"',
                filtered_html,
            )
            self.assertIn(f'data-partition="{partition.uuid}"', filtered_html)
        self.assertEqual(filtered_html.count('data-path="tmp/"'), 2)
        # Partition blocks are collapsible just like directory nodes.
        self.assertEqual(filtered_html.count('dir-tree-partition-block'), 2)
        self.assertEqual(filtered_html.count('aria-label="Collapse partition'), 2)
        self.assertIn('dir-tree-expand-all', filtered_html)
        self.assertIn('dir-tree-collapse-all', filtered_html)

    def test_directory_tree_archive_icons_are_partition_scoped(self):
        from myapp.database import ExtractedFile, FilesystemType, Partition
        from myapp.extensions import db
        first = Partition(artefact_id=self.art.id, partition_index=0,
                          filesystem=FilesystemType.ADFS, label='Boot')
        second = Partition(artefact_id=self.art.id, partition_index=1,
                           filesystem=FilesystemType.UFS, label='Unix')
        db.session.add_all([first, second])
        db.session.flush()
        db.session.add_all([
            ExtractedFile(partition_id=first.id, path='same.zip',
                          filename='same.zip', is_archive=True),
            ExtractedFile(partition_id=first.id, path='same.zip/item',
                          filename='item'),
            ExtractedFile(partition_id=second.id, path='same.zip/item',
                          filename='item'),
        ])
        db.session.commit()
        response = self.client.get(f'/artefacts/{self.art.uuid}/dirtree.html')
        self.assertEqual(response.status_code, 200)
        tree_html = response.get_data(as_text=True)
        self.assertEqual(tree_html.count('bi-file-zip-fill text-info'), 1)
        self.assertEqual(tree_html.count('bi-folder-fill text-warning'), 1)

    def test_partition_banner_shortens_existing_scsi_description(self):
        from myapp.database import Analysis, AnalysisStatus, AnalysisType, FilesystemType, Partition
        from myapp.extensions import db

        db.session.add(Partition(artefact_id=self.art.id, partition_index=0,
                                 filesystem=FilesystemType.UFS, label='Root'))
        db.session.add(Analysis(
            artefact_id=self.art.id, analysis_type=AnalysisType.PARTITION_DETECT,
            status=AnalysisStatus.COMPLETED, details=json.dumps({
                'acorn_partitions': {'detected': True, 'scheme': 'riscix',
                                     'description': 'RISC iX SCSIDM SCSI'},
            })))
        db.session.commit()
        response = self.client.get(f'/items/{self.art.item.uuid}/artefacts/{self.art.uuid}',
                                   follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('RISC iX SCSI', html)
        self.assertNotIn('RISC iX SCSIDM SCSI', html)

    def test_discovery_shows_live_failures_and_checks_detail_access(self):
        from myapp.database import Analysis, AnalysisStatus, AnalysisType, Artefact, ArtefactType
        from myapp.extensions import db
        job = Analysis(artefact_id=self.art.id, analysis_type=AnalysisType.FILESYSTEM_RECOVERY,
                       status=AnalysisStatus.COMPLETED)
        db.session.add(job)
        db.session.flush()
        child = Artefact(item_id=self.art.item_id, label='Recovered Unix',
                         artefact_type=ArtefactType.RAW_SECTOR, original_filename='unix.img',
                         storage_path='uploads/unix.img', derived_from_analysis_id=job.id)
        db.session.add(child)
        db.session.flush()
        db.session.add(Analysis(artefact_id=child.id, analysis_type=AnalysisType.FILE_EXTRACTION,
                                status=AnalysisStatus.FAILED, error_message='Missing extraction directory'))
        entries = parse_table(table(), 131072, 512)
        job.details = json.dumps({'complete': True, 'scanned_bytes': 65536, 'tables': [{
            'hash': 'a' * 64, 'timestamp': 1, 'copies': [512, 49152],
            'interpretations': [{'block_size': 512, 'entries': entries}]}], 'views': [{
            'start_byte': 32768, 'size_bytes': 16384, 'status': 'extraction_queued',
            'artefact_uuid': child.uuid, 'provenance': [{
                'table_hash': 'a' * 64, 'block_size': 512, 'entry': entries[0],
                'copies': [512, 49152]}], 'overlaps': [], 'normal_overlaps': [],
            'validation': {'reader_format': 'riscix', 'entries': 42, 'observed_size': 16384}}]})
        db.session.commit()
        url = f'/analysis/{job.uuid}/discovery'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('Missing extraction directory', html)
        self.assertIn('riscix', html)
        self.assertIn('Open recovered filesystem and files', html)
        self.assertIn('512-byte device blocks', html)
        self.assertIn('Root', html)
        self.assertIn('Active', html)
        self.assertIn('49152', html)
        self.assertIn('1970-01-01 00:00:01 UTC', html)
        with patch('myapp.services.recovery_reports.analysis_details_blocked_for', return_value=True):
            protected = self.client.get(url).get_data(as_text=True)
            self.assertNotIn('Missing extraction directory', protected)
            self.assertIn('Restricted', protected)
        child.is_private = True
        db.session.commit()
        hidden = self.client.get(url).get_data(as_text=True)
        self.assertNotIn('Open recovered filesystem and files', hidden)
        self.assertNotIn('Missing extraction directory', hidden)
        with patch('myapp.blueprints.analysis.analysis_details_blocked_for', return_value=True):
            self.assertEqual(self.client.get(url).status_code, 403)
        job.analysis_type = AnalysisType.FILE_EXTRACTION
        db.session.commit()
        self.assertEqual(self.client.get(url).status_code, 404)


# vim: ts=4 sw=4 et
