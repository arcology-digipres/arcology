"""Acorn JSON adapter and logical-volume pipeline regressions."""

import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from worker.arcworker.analyses import extraction, partition
from worker.arcworker.tools import acorn


def volume(label='ADFS', filesystem='FileCore', **extra):
    row = dict(partition=label, filesystem=filesystem, map_type='old',
               dir_type='old', disc_name='Test', files_extracted=0)
    if filesystem == 'DFS':
        row.update(map_type='n/a', dir_type='single-sided', disc_size=204800)
    return dict(row, **extra)


def ntfs_boot():
    boot = bytearray(512)
    boot[3:11] = b'NTFS    '
    boot[11:13] = (512).to_bytes(2, 'little')
    boot[13] = 8
    boot[40:48] = (32768).to_bytes(8, 'little')
    boot[510:512] = b'\x55\xaa'
    return boot


class TestFilesystemDispatch(unittest.TestCase):
    def test_non_acorn_hints_and_signatures_bypass_dfs(self):
        for hint, contents in (
            ('ntfs', ntfs_boot()), ('unknown', ntfs_boot()),
            ('unknown', bytes(0x8000) + b'\x01CD001\x01'),
            ('hfs', bytes(512)),
        ):
            with self.subTest(hint=hint, size=len(contents)), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                image = root / 'disc.img'
                image.write_bytes(contents)
                worker = MagicMock()
                worker._resolve_partition_image.return_value = image
                with patch('worker.arcworker.utils.paths.get_output_path', return_value=root / 'out'), \
                        patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                        patch.object(extraction, 'extract_acorn') as acorn_extract, \
                        patch.object(extraction, 'extract_dos_7z', return_value={
                            'success': False, 'error': 'test stops after dispatch',
                        }) as seven_zip:
                    extraction.process_file_extraction(worker, {
                        'id': 1, 'hints': json.dumps({'filesystem': hint}),
                    }, {'uuid': 'art', 'artefact_type': 'raw_sector'}, root)
                seven_zip.assert_called_once_with(image, root / 'out')
                acorn_extract.assert_not_called()

    def test_acorn_with_embedded_zip_is_not_sent_to_7z(self):
        from ci.test_adfs_detection import _old_map

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / 'disc.img'
            image.write_bytes(_old_map(163840) + b'PK\x03\x04embedded archive')
            worker = MagicMock()
            worker._resolve_partition_image.return_value = image
            with patch('worker.arcworker.utils.paths.get_output_path', return_value=root / 'out'), \
                    patch.object(extraction, 'extract_acorn', return_value={'success': True}), \
                    patch.object(extraction, '_register_acorn_volumes') as register, \
                    patch.object(extraction, 'extract_dos_7z') as seven_zip:
                extraction.process_file_extraction(worker, {'id': 1}, {
                    'uuid': 'art', 'artefact_type': 'raw_sector',
                }, root)
            register.assert_called_once()
            seven_zip.assert_not_called()


class TestAcornAdapter(unittest.TestCase):
    def run_extract(self, rows, code=0, files=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        output = root / 'out'
        (root / 'input.img').write_bytes(bytes(512))

        def run(cmd, **kwargs):
            self.assertEqual(kwargs['write_dirs'], (output,))
            for name, contents in (files or {}).items():
                path = output / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(contents)
            stdout = json.dumps(rows).encode()
            # Process logs may be truncated; parse the actual subprocess output.
            return subprocess.CompletedProcess(cmd, code, stdout, b''), {'stdout': 'truncated'}

        with patch.object(acorn, 'run_tool_with_output', side_effect=run):
            return acorn.extract_acorn(root / 'input.img', output)

    def test_empty_and_nonempty_hybrid_roots(self):
        afs = volume('AFS', 'AFS3')
        afs['files_extracted'] = 1
        afs['dir_type'] = 'sequential'
        result = self.run_extract([volume(), afs], files={
            'AFS/hello': b'data',
            'AFS/hello.inf': b'hello FFFABC00 00000000 00000004 95\n',
        })
        self.assertTrue(result['success'])
        adfs, afs = result['volumes']
        self.assertEqual(adfs['inf_metadata'], {})
        self.assertEqual(afs['inf_metadata']['hello']['attributes'], '19')
        self.assertTrue((Path(afs['output_dir']) / 'hello').exists())
        self.assertFalse((Path(afs['output_dir']) / 'hello.inf').exists())

    def test_native_locked_and_execute_flags(self):
        result = self.run_extract([volume()], files={
            'one': b'a', 'one.inf': b'one 00000000 00000000 00000001 45\n',
        })
        self.assertEqual(result['inf_metadata']['one']['attributes'], '0D')

    def test_dfs_default_access(self):
        dfs = volume('DFS', 'DFS')
        dfs['dir_type'] = 'single-sided'
        result = self.run_extract([dfs], files={
            'one': b'a', 'one.inf': b'one 00000000 00000000 00000001 00\n',
        })
        self.assertEqual(result['inf_metadata']['one']['attributes'], '03')

    def test_failure_even_if_partial_files_exist(self):
        self.assertFalse(self.run_extract([volume()], code=1,
                                         files={'partial': b'x'})['success'])

    def test_invalid_volume_lists_fail(self):
        for rows in ([], {}, [volume('../escape')], [volume(), volume()]):
            with self.subTest(rows=rows):
                self.assertFalse(self.run_extract(rows)['success'])

    def test_valid_empty_disc_succeeds(self):
        self.assertTrue(self.run_extract([volume()])['success'])

    def test_dfs_guess_rejected_for_ntfs_but_empty_dfs_preserved(self):
        for contents, expected in ((ntfs_boot(), False), (bytes(512), True)):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                image = root / 'disc.img'
                image.write_bytes(contents)
                completed = subprocess.CompletedProcess([], 0,
                    json.dumps([volume('DFS', 'DFS')]).encode(), b'')
                with patch.object(acorn, 'run_tool_with_output', return_value=(completed, {})):
                    # Identification retains weak evidence so the resolver can
                    # explain why NTFS won; extraction still refuses the guess.
                    self.assertTrue(acorn.probe_acorn_volumes(image)['success'])
                    self.assertEqual(acorn.extract_acorn(image, root / 'out')['success'], expected)

    def test_dfs_capacity_bounds_apply_to_both_probe_and_extraction(self):
        # Catalogue capacity is advisory: retain trimmed, padded and Watford
        # dumps, but reject a whole hard disc that merely looks like DFS.
        for kind, declared, size, expected in (
            ('single-sided', 204800, 204800, True),
            ('single-sided', 204800, 4096, True),
            ('single-sided', 102400, 204800, True),
            ('double-sided', 409600, 409600, True),
            ('double-sided', 409600, 819200, True),
            ('single-sided', 204800, 32 * 1024 * 1024, False),
            ('double-sided', 409600, 32 * 1024 * 1024, False),
            ('single-sided', 32 * 1024 * 1024, 204800, False),
        ):
            with self.subTest(kind=kind, declared=declared, size=size), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                image = root / 'disc.img'
                with image.open('wb') as stream:
                    stream.truncate(size)
                row = volume('DFS', 'DFS', dir_type=kind, disc_size=declared)
                completed = subprocess.CompletedProcess([], 0, json.dumps([row]).encode(), b'')
                with patch.object(acorn, 'run_tool_with_output', return_value=(completed, {})):
                    self.assertEqual(acorn.probe_acorn_volumes(image)['success'], expected)
                    self.assertEqual(acorn.extract_acorn(image, root / 'out')['success'], expected)

    def test_standard_labels_survive_probe_and_extraction(self):
        from ci.test_adfs_detection import _new_map

        for letter, size, spt, zones, big in (
            ('E', 819200, 5, 1, False), ('F', 1638400, 10, 4, False),
            ('E+', 819200, 5, 1, True), ('F+', 1638400, 10, 4, True),
        ):
            with self.subTest(letter=letter), tempfile.TemporaryDirectory() as tmp:
                image = Path(tmp) / 'disc.img'
                with image.open('wb') as stream:
                    stream.write(_new_map(size, spt, zones, big, boot=zones > 1))
                    stream.truncate(size)
                row = volume()
                row.update(map_type='new', dir_type='big' if big else 'new')
                completed = subprocess.CompletedProcess([], 0, json.dumps([row]).encode(), b'')
                with patch.object(acorn, 'run_tool_with_output', return_value=(completed, {})):
                    probed = acorn.probe_acorn_volumes(image)
                    extracted = acorn.extract_acorn(image, Path(tmp) / 'out')
                for result in (probed, extracted):
                    self.assertTrue(result['success'])
                    self.assertEqual(acorn.acorn_volume_format(result['volumes'][0]),
                                     ('adfs', f'Acorn ADFS {letter}'))


class TestLogicalVolumes(unittest.TestCase):
    def detect_with_weak_dfs(self, table, adfs=None, contents=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / 'disc.img'
            image.write_bytes(contents if contents is not None else bytes(4096))
            worker = MagicMock()
            worker.get_input_path.return_value = image
            worker._decompression_info = None
            # The initial whole-image candidate is mocked separately from the
            # later probe of an accepted table extent. Keep host tools out of
            # both paths so their installation cannot change this regression.
            with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                    patch.multiple(partition,
                                detect_acorn_partitions=MagicMock(return_value={'detected': False}),
                                detect_acorn_adfs=MagicMock(return_value=adfs or {'adfs_detected': False}),
                                detect_format_file_cmd=MagicMock(return_value={}),
                                probe_acorn_volumes=MagicMock(return_value={
                                    'success': True, 'volumes': [volume('DFS', 'DFS')]}),
                                detect_partitions_sfdisk=MagicMock(return_value=table),
                                queue_extraction_or_protection_remove=MagicMock()):
                partition.process_partition_detect(worker, {'id': 1}, {'uuid': 'art'}, root)
                sfdisk_calls = partition.detect_partitions_sfdisk.call_count
                queued = partition.queue_extraction_or_protection_remove.call_args_list
            details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
            return details, sfdisk_calls, queued

    def test_mbr_and_gpt_override_empty_dfs_guess(self):
        # A whole-disc partition avoids carving here; this tests which source
        # is authoritative and which filesystem is queued for extraction.
        for table_type in ('dos', 'gpt'):
            with self.subTest(table_type=table_type):
                table = {'success': True, 'table_type': table_type, 'partitions': [{
                    'index': 0, 'start_byte': 0, 'size_bytes': 4096,
                    'filesystem': 'unknown', 'description': 'Unidentified filesystem',
                }]}
                details, calls, queued = self.detect_with_weak_dfs(table)
                self.assertEqual(calls, 1)
                self.assertEqual(details['partitions'], table['partitions'])
                self.assertEqual(queued[0].args[3], 'unknown')

    def test_empty_dfs_still_works_without_partition_table(self):
        details, calls, queued = self.detect_with_weak_dfs({'success': False})
        self.assertEqual(calls, 1)
        self.assertEqual(details['partitions'][0]['filesystem'], 'dfs')
        self.assertEqual(queued[0].args[3], 'dfs')

    def test_ntfs_signature_overrides_weak_dfs(self):
        details, calls, queued = self.detect_with_weak_dfs(
            {'success': False}, contents=ntfs_boot())
        self.assertEqual(calls, 0)
        self.assertEqual(details['partitions'][0]['filesystem'], 'ntfs')
        self.assertEqual(queued[0].args[3], 'ntfs')

    def test_weak_dfs_does_not_override_existing_filecore_evidence(self):
        details, calls, queued = self.detect_with_weak_dfs(
            {'success': False}, {'adfs_detected': True, 'container_format': 'Acorn ADFS S'})
        self.assertEqual(calls, 0)
        self.assertEqual(details['partitions'][0]['container_format'], 'Acorn ADFS S')
        self.assertEqual(queued[0].args[3], 'adfs')

    def test_partition_detection_never_carves_hybrid_and_queues_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / 'disc.img'
            image.write_bytes(bytes(1024))
            worker = MagicMock()
            worker.get_input_path.return_value = image
            worker._decompression_info = None
            with patch.multiple(partition,
                                detect_acorn_partitions=MagicMock(return_value={'detected': False}),
                                detect_acorn_adfs=MagicMock(return_value={'adfs_detected': True}),
                                detect_format_file_cmd=MagicMock(return_value={}),
                                probe_acorn_volumes=MagicMock(return_value={
                                    'success': True, 'volumes': [volume(), volume('AFS', 'AFS3')]}),
                                detect_partitions_sfdisk=MagicMock(),
                                extract_partition_range=MagicMock(),
                                queue_extraction_or_protection_remove=MagicMock()):
                partition.process_partition_detect(worker, {'id': 1}, {'uuid': 'art'}, root)
                partition.extract_partition_range.assert_not_called()
                partition.detect_partitions_sfdisk.assert_not_called()
                partition.queue_extraction_or_protection_remove.assert_called_once()
            details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
            self.assertEqual([p['filesystem'] for p in details['partitions']], ['adfs', 'afs'])
            worker.api.register_derived_artefact.assert_not_called()

    def test_registration_and_followups_have_separate_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            volumes = [volume(), volume('AFS', 'AFS3')]
            for v in volumes:
                path = root / v['partition']
                path.mkdir()
                v.update(output_dir=str(path), inf_metadata={})
            (root / 'AFS' / 'hello').write_bytes(b'content')
            worker = MagicMock()
            worker.api.register_file_listing.side_effect = [({'uuid': 'p0'}, {}), ({'uuid': 'p1'}, {})]
            worker._relative_output_path.side_effect = lambda p: str(p.relative_to(root))
            with patch.object(extraction, 'detect_and_queue_archives') as archives:
                extraction._register_acorn_volumes(
                    worker, 1, {'uuid': 'art'}, {'volumes': volumes}, root, 3,
                    datetime.now(timezone.utc), json.dumps,
                )
            calls = worker.api.register_file_listing.call_args_list
            self.assertEqual([c.kwargs['partition_index'] for c in calls], [3, 4])
            self.assertEqual(calls[0].args[1], [])
            self.assertEqual(calls[1].args[1][0]['path'], 'hello')
            self.assertEqual([c.kwargs['extraction_path'] for c in archives.call_args_list],
                             ['ADFS', 'AFS'])
            self.assertIn('Extracted 1 files', worker.complete_analysis.call_args.kwargs['summary'])
            details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
            self.assertEqual([(v['partition_uuid'], v['output_subdir'])
                              for v in details['volumes']], [('p0', 'ADFS'), ('p1', 'AFS')])

    def test_registration_failure_is_not_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = MagicMock()
            worker.api.register_file_listing.return_value = (None, {})
            v = volume(output_dir=tmp, inf_metadata={})
            extraction._register_acorn_volumes(worker, 1, {'uuid': 'art'}, {'volumes': [v]},
                                               Path(tmp), 0, datetime.now(timezone.utc),
                                               lambda obj=None: json.dumps(obj))
            worker.fail_analysis.assert_called_once()
            worker.complete_analysis.assert_not_called()


class TestAcornDownloads(unittest.TestCase):
    def test_s3_upload_cleanup_preserves_listings_and_download_keys(self):
        from arcology_shared.enums import AnalysisType, ArtefactType
        from arcology_shared.storage import S3Storage
        from myapp.app import create_app
        from myapp.database import (
            Analysis,
            AnalysisStatus,
            Artefact,
            ExtractedFile,
            FilesystemType,
            Item,
            Partition,
            StorageDirectory,
        )
        from myapp.extensions import db
        from myapp.services.artefact_storage import resolve_extracted_file_path
        from worker.arcworker.analysis import AnalysisWorker

        app = create_app()
        with tempfile.TemporaryDirectory() as tmp, app.app_context():
            db.create_all()
            try:
                objects = {}
                storage = object.__new__(S3Storage)
                storage.bucket = 'test'
                storage._upload_concurrency = 1
                storage._client = MagicMock()

                def upload(source, bucket, key, **kwargs):
                    objects[key] = Path(source).read_bytes()

                def download(bucket, key, destination):
                    Path(destination).write_bytes(objects[key])

                storage._client.upload_file.side_effect = upload
                storage._client.download_file.side_effect = download
                worker = object.__new__(AnalysisWorker)
                worker.outputs = Path(tmp)
                worker.storage = storage
                worker.api = MagicMock()
                worker.api.download_extracted_file.return_value = None
                worker.progress = MagicMock()
                worker.complete_analysis = MagicMock()
                worker.queue_partition_follow_ups = MagicMock()
                paths = ('short', '/'.join(['abcdefghij'] * 85) + '/file')
                for labels in (('ADFS',), ('ADFS', 'AFS')):
                    with self.subTest(labels=labels):
                        root = Path(tmp) / ('i' * 60) / ('a' * 60) / f'extract{len(labels)}'
                        item = Item(name='S3 hybrid')
                        db.session.add(item)
                        db.session.flush()
                        art = Artefact(
                            item_id=item.id, label='Hybrid', artefact_type=ArtefactType.RAW_SECTOR,
                            storage_directory=StorageDirectory.UPLOADS, storage_path='hybrid.img',
                            original_filename='hybrid.img',
                        )
                        db.session.add(art)
                        db.session.flush()
                        analysis = Analysis(artefact_id=art.id,
                                            analysis_type=AnalysisType.FILE_EXTRACTION,
                                            status=AnalysisStatus.RUNNING)
                        db.session.add(analysis)
                        db.session.flush()
                        files = []

                        def register(artefact_uuid, listing, filesystem, *, art=art, files=files, **kwargs):
                            self.assertEqual(len(listing), len(paths))
                            part = Partition(artefact_id=art.id,
                                             partition_index=kwargs['partition_index'],
                                             filesystem=FilesystemType(filesystem))
                            db.session.add(part)
                            db.session.flush()
                            for entry in listing:
                                ef = ExtractedFile(partition_id=part.id, filename=Path(entry['path']).name,
                                                   path=entry['path'])
                                db.session.add(ef)
                                files.append(ef)
                            db.session.flush()
                            return {'uuid': part.uuid}, {}

                        worker.api.register_file_listing.side_effect = register
                        volumes = []
                        for label in labels:
                            volume_root = root / label if len(labels) > 1 else root
                            for path in paths:
                                destination = volume_root / path
                                destination.parent.mkdir(parents=True, exist_ok=True)
                                destination.write_text(label)
                            volumes.append(volume(label, 'AFS3' if label == 'AFS' else 'FileCore',
                                                  output_dir=str(volume_root), inf_metadata={}))
                        with patch.object(extraction, 'detect_and_queue_archives'):
                            extraction._register_acorn_volumes(
                                worker, analysis.id, {'uuid': art.uuid}, {'volumes': volumes},
                                root, 0, datetime.now(timezone.utc), json.dumps,
                            )
                        for v in volumes:
                            self.assertFalse(Path(v['output_dir']).exists())
                        payload = worker.complete_analysis.call_args.kwargs
                        self.assertTrue(payload['summary'].startswith(
                            f'Extracted {len(paths) * len(labels)} files ('))
                        for key, value in payload.items():
                            setattr(analysis, key, value)
                        analysis.status = AnalysisStatus.COMPLETED
                        with patch.object(app, 'storage', storage), patch(
                            'myapp.services.artefact_storage._cleanup_temp_after_response',
                        ):
                            for ef in files:
                                label = labels[ef.partition.partition_index]
                                web_path = Path(resolve_extracted_file_path(ef))
                                try:
                                    self.assertEqual(web_path.read_text(), label)
                                finally:
                                    web_path.unlink()
                                    web_path.parent.rmdir()
                                base = root / label if len(labels) > 1 else root
                                worker_path = worker._resolve_single_extraction_file(
                                    worker._relative_output_path(base), ef.path, Path(tmp) / 'downloads')
                                self.assertEqual(worker_path.read_text(), label)
                        self.assertTrue(any('__arcology_longpaths__' in key for key in objects))
            finally:
                db.session.remove()
                db.drop_all()

    def test_same_filename_resolves_only_within_owning_volume(self):
        from arcology_shared.enums import AnalysisType, ArtefactType
        from myapp.app import create_app
        from myapp.database import (
            Analysis,
            AnalysisStatus,
            Artefact,
            ExtractedFile,
            FilesystemType,
            Item,
            Partition,
            StorageDirectory,
        )
        from myapp.extensions import db
        from myapp.services.artefact_storage import resolve_extracted_file_path

        app = create_app()
        with tempfile.TemporaryDirectory() as tmp, app.app_context():
            app.config['OUTPUT_FOLDER'] = tmp
            root = Path(tmp) / 'extract'
            for label in ('ADFS', 'AFS'):
                (root / label).mkdir(parents=True)
                (root / label / 'same').write_text(label)
            # A flat file must not shadow either volume's file.
            (root / 'same').write_text('wrong root')
            db.create_all()
            try:
                item = Item(name='Hybrid')
                db.session.add(item)
                db.session.flush()
                art = Artefact(item_id=item.id, label='Hybrid',
                               artefact_type=ArtefactType.RAW_SECTOR,
                               storage_directory=StorageDirectory.UPLOADS,
                               storage_path='hybrid.img', original_filename='hybrid.img')
                db.session.add(art)
                db.session.flush()
                parts = [Partition(artefact_id=art.id, partition_index=i, filesystem=fs)
                         for i, fs in enumerate((FilesystemType.ADFS, FilesystemType.AFS))]
                db.session.add_all(parts)
                db.session.flush()
                analysis = Analysis(
                    artefact_id=art.id, analysis_type=AnalysisType.FILE_EXTRACTION,
                    status=AnalysisStatus.RUNNING,
                )
                db.session.add(analysis)
                worker = MagicMock()
                worker._relative_output_path.side_effect = str
                worker.api.register_file_listing.side_effect = [({'uuid': p.uuid}, {}) for p in parts]
                rows = [volume(output_dir=str(root / 'ADFS'), inf_metadata={}),
                        volume('AFS', 'AFS3', output_dir=str(root / 'AFS'), inf_metadata={})]
                with patch.object(extraction, 'detect_and_queue_archives'):
                    extraction._register_acorn_volumes(
                        worker, analysis.id, {'uuid': art.uuid}, {'volumes': rows}, root,
                        0, datetime.now(timezone.utc), json.dumps,
                    )
                # Consume the actual completion payload, including its output path.
                for key, value in worker.complete_analysis.call_args.kwargs.items():
                    setattr(analysis, key, value)
                analysis.status = AnalysisStatus.COMPLETED
                for p, label in zip(parts, ('ADFS', 'AFS'), strict=True):
                    ef = ExtractedFile(partition_id=p.id, filename='same', path='same')
                    db.session.add(ef)
                    db.session.flush()
                    self.assertEqual(resolve_extracted_file_path(ef), str(root / label / 'same'))
                (root / 'AFS' / 'same').unlink()
                self.assertIsNone(resolve_extracted_file_path(ef))

                from arcology_shared.storage import S3Storage

                analysis.output_path = 'item/art/extract'
                analysis.details = json.dumps({'volumes': [
                    {'partition_uuid': ef.partition.uuid, 'output_subdir': '.'},
                ]})
                storage = MagicMock(spec=S3Storage)

                def get(key, destination):
                    self.assertEqual(key, 'outputs/item/art/extract/same')
                    Path(destination).write_bytes(b's3 content')

                storage.get.side_effect = get
                with patch.object(app, 'storage', storage), patch(
                    'myapp.services.artefact_storage._cleanup_temp_after_response',
                ):
                    downloaded = Path(resolve_extracted_file_path(ef))
                    try:
                        self.assertEqual(downloaded.read_bytes(), b's3 content')
                    finally:
                        downloaded.unlink()
                        downloaded.parent.rmdir()
            finally:
                db.session.remove()
                db.drop_all()


# vim: ts=4 sw=4 et
