"""UFS byte identification, content-only extraction and catalogue download gates."""

import hashlib
import json
import os
import shutil
import stat
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'ufs-tests-secret-key')
os.environ.setdefault('WORKER_API_KEY', 'ufs-tests-worker-key')


def make_image():
    """Small, independently constructed old-format UFS1 volume."""
    data = bytearray(128 * 1024)
    for offset, value in {16: 16, 36: 128, 44: 1, 48: 4096, 52: 1024, 56: 4,
                          116: 1024, 120: 32, 184: 32, 188: 128, 1372: 0x11954}.items():
        struct.pack_into('<I', data, 8192 + offset, value)
    for number, mode, size, pointer in [(2, 0o40755, 512, 24), (3, 0o100600, 5, 28),
                                        (4, 0o60600, 0, 0xfc1f), (5, 0o120777, 5, 29),
                                        (6, 0o140600, 0, 0), (7, 0o10600, 0, 0)]:
        offset = 16384 + number * 128
        struct.pack_into('<HHHHQ', data, offset, mode, 1, 3, 4, size)
        struct.pack_into('<I', data, offset + 24, 900000000)
        struct.pack_into('<I', data, offset + 40, pointer)
    entries = [(2, b'.'), (2, b'..'), (3, b'file'), (4, b'device'),
               (5, b'link'), (6, b'socket'), (7, b'fifo')]
    offset = 24 * 1024
    for index, (number, name) in enumerate(entries):
        length = 24 * 1024 + 512 - offset if index == len(entries) - 1 else (9 + len(name) + 3) & ~3
        struct.pack_into('<IHH', data, offset, number, length, len(name))
        data[offset + 8:offset + 8 + len(name)] = name
        offset += length
    data[28 * 1024:28 * 1024 + 5] = b'hello'
    data[29 * 1024:29 * 1024 + 5] = b'/file'
    return data


def make_byte_name_image():
    """Nested Unix names plus literal names that resemble escaped/storage names."""
    from arcology_shared.unix_paths import storage_component
    data = make_image()
    for number, mode, size, pointer in [(8, 0o40755, 512, 32), (9, 0o100600, 5, 36)]:
        offset = 16384 + number * 128
        struct.pack_into('<HHHHQ', data, offset, mode, 1, 3, 4, size)
        struct.pack_into('<I', data, offset + 24, 900000000)
        struct.pack_into('<I', data, offset + 40, pointer)
    data[36 * 1024:36 * 1024 + 5] = b'world'
    target = b'/bad\xff.txt'
    struct.pack_into('<Q', data, 16384 + 5 * 128 + 8, len(target))
    data[29 * 1024:29 * 1024 + len(target)] = target
    for block, entries in [(24, [(2, b'.'), (2, b'..'), (3, b'bad\xff.txt'),
                                 (3, b'bad\\xff.txt'),
                                 (3, storage_component(b'bad\xff.txt').encode()),
                                 (8, b'dir\xfe'), (4, b'device\xff'), (5, b'link\xff')]),
                            (32, [(8, b'.'), (2, b'..'), (9, b'child\xff.txt')])]:
        data[block * 1024:(block + 1) * 1024] = bytes(1024)
        offset = block * 1024
        for index, (number, name) in enumerate(entries):
            length = block * 1024 + 512 - offset if index == len(entries) - 1 else (9 + len(name) + 3) & ~3
            struct.pack_into('<IHH', data, offset, number, length, len(name))
            data[offset + 8:offset + 8 + len(name)] = name
            offset += length
    return data


class TestUfsFormatIdentification(unittest.TestCase):
    def test_upload_without_disk_extension_queues_partition_detection(self):
        from worker.arcworker.analyses.metadata import process_format_identify

        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            image = root / 'a680v1'
            image.write_bytes(make_image())
            for decompression, artefact_type in (
                (None, 'raw_sector'),
                ({'compression_format': '.gz'}, 'raw_sector_gz'),
            ):
                with self.subTest(artefact_type=artefact_type):
                    worker = MagicMock()
                    worker.get_input_path.return_value = image
                    worker._decompression_info = decompression
                    worker._sniff_archive_magic.return_value = None
                    worker.api.update_artefact_type.return_value = {'artefact_type': artefact_type}

                    process_format_identify(worker, {'id': 1}, {'uuid': 'artefact'}, root)

                    worker.api.update_artefact_type.assert_called_once_with('artefact', artefact_type)
                    worker.api.queue_analysis.assert_called_once_with('artefact', 'partition_detect')
                    details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
                    self.assertEqual(details['detected'], 'ufs')


    def test_superblock_without_root_inode_is_incomplete_for_promotion(self):
        from worker.arcworker.tools.filesystems import signature_candidates

        image_data = make_image()
        root_inode = 16384 + 2 * 128
        image_data[root_inode:root_inode + 128] = bytes(128)
        with tempfile.TemporaryDirectory() as scratch:
            image = Path(scratch) / 'image'
            image.write_bytes(image_data)
            candidates, probes = signature_candidates(image, require_volume=True)
            self.assertFalse(candidates)
            self.assertIn({'probe': 'ufs1_superblock', 'status': 'incomplete'}, probes)
            self.assertEqual(signature_candidates(image)[0][0].filesystems, ('ufs',))


class TestUfsAdapter(unittest.TestCase):
    def test_extensionless_text_is_detected_queued_and_converted(self):
        from arcology_shared.content_categories import ContentCategory, present_content_categories
        from worker.arcworker.analyses import images
        from worker.arcworker.tools.ufs import extract_ufs

        payload = 'RISC iX — welcome\n'.encode()

        def tool(cmd, *, write_dirs, stdout_file):
            destination = Path(cmd[-1])
            (destination / 'etc').mkdir(parents=True)
            (destination / 'etc' / 'motd').write_bytes(payload)
            stdout_file.write(json.dumps({
                'schema_version': 1, 'path_hex': b'/etc/motd'.hex(),
                'inode': {'mode': stat.S_IFREG, 'mtime': 0, 'size': len(payload)},
                'sha256': hashlib.sha256(payload).hexdigest(),
            }).encode() + b'\n')
            return subprocess.CompletedProcess(cmd, 0, b'', b'')

        with tempfile.TemporaryDirectory() as scratch, patch(
                'worker.arcworker.tools.ufs.run_tool', side_effect=tool):
            root = Path(scratch)
            output = root / 'out'
            result = extract_ufs(root / 'image', output)
            self.assertTrue(result['success'], result)
            record = result['files'][0]
            self.assertEqual(record['unix_metadata']['text_encoding'], 'utf-8')
            self.assertNotIn('risc_os_filetype', record)
            self.assertIn(ContentCategory.CONVERTIBLE, present_content_categories(result['files']))

            # Exercise the real batch selector and text converter, including
            # the catalogue path used by the web viewer's ?file= filter.
            record['filename'] = 'motd'
            worker = MagicMock()
            worker._resolve_single_extraction_file.side_effect = (
                lambda base, path, work, **kw: Path(base) / path)
            worker.api.get_partition_files.return_value = [record, {
                'path': 'link.txt', 'filename': 'link.txt', 'entry_type': 'symlink'}]
            worker._convert_file_to_outputs.side_effect = lambda *args, **kw: images._convert_file_to_outputs(
                worker, *args, **kw)
            worker.save_output_file.return_value = 'converted/motd.txt'
            images.process_format_convert(worker, {
                'id': 1, 'uuid': 'conversion', 'hints': json.dumps({
                    'partition_uuid': 'partition', 'extraction_path': str(output)})}, {
                'artefact_type': 'raw_sector'}, root)
            worker.fail_analysis.assert_not_called()
            details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
            self.assertEqual(len(details['outputs']), 1)
            self.assertEqual(details['outputs'][0]['source_file'], 'etc/motd')
            self.assertEqual(details['outputs'][0]['text'], payload.decode())
            self.assertEqual(details['failed_conversions'], [])

    def test_text_probe_rejects_binary_and_oversized_files(self):
        from worker.arcworker.tools.base import compute_file_hashes_and_text
        from worker.arcworker.utils.text import TEXT_PROBE_LIMIT

        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / 'file'
            for payload in (b'a' * 65536 + b'\0binary', b'ELF\x01\x02', b'\xff\xfe', b''):
                with self.subTest(payload=payload):
                    path.write_bytes(payload)
                    _, encoding = compute_file_hashes_and_text(path)
                    self.assertIsNone(encoding)

            # The non-ASCII character starts at the end of a read chunk.
            payload = b'a' * 65535 + 'é'.encode()
            path.write_bytes(payload.ljust(TEXT_PROBE_LIMIT, b'a'))
            _, encoding = compute_file_hashes_and_text(path)
            self.assertEqual(encoding, 'utf-8')

            oversized = b'a' * (TEXT_PROBE_LIMIT + 1)
            path.write_bytes(oversized)
            with patch('worker.arcworker.tools.base.detect_text_encoding') as probe:
                (_, _, sha256, size), encoding = compute_file_hashes_and_text(path)
            probe.assert_not_called()
            self.assertIsNone(encoding)
            self.assertEqual(size, len(oversized))
            self.assertEqual(sha256, hashlib.sha256(oversized).hexdigest())

    def test_storage_and_display_names_are_distinct_and_bounded(self):
        from arcology_shared.unix_paths import display_bytes, storage_component, unix_path_parts
        names = [b'bad\xff.txt', b'bad\\xff.txt', b'normal.txt', 'café.txt'.encode(),
                 b'\xff' * 255, b'line\nname', b'~ufs-literal']
        names.append(storage_component(names[0]).encode())
        self.assertEqual(len({storage_component(name) for name in names}), len(names))
        self.assertTrue(all(len(storage_component(name).encode()) <= 255 for name in names))
        self.assertEqual(storage_component(b'normal.txt'), 'normal.txt')
        self.assertTrue(storage_component(b'disk\xff.dd.zst').endswith('.dd.zst'))
        self.assertNotEqual(display_bytes(names[0]), display_bytes(names[1]))
        self.assertNotEqual(display_bytes(b'\x85'), display_bytes('\u0085'.encode()))
        for bad in (b'/../x', b'/a//b', b'/a/./b', b'/a\0b', b'relative'):
            with self.assertRaises(ValueError):
                unix_path_parts(bad)

    def test_mapped_archive_and_compressed_disc_followups(self):
        from arcology_shared.unix_paths import storage_component
        from worker.arcworker.analyses.extraction import detect_and_queue_archives
        archive = storage_component(b'archive\xff.tar.gz')
        disc = storage_component(b'disc\xff.dd.zst')
        worker = MagicMock()
        detect_and_queue_archives(worker, 'artefact', [
            {'path': archive, 'entry_type': 'regular'},
            {'path': disc, 'entry_type': 'regular'}], {archive: 1, disc: 2}, 'partition')
        worker.api.queue_analysis.assert_called_once()
        worker.api.post.assert_called_once()
        self.assertEqual(worker.api.post.call_args.args[0], '/files/1/mark_archive')

    @unittest.skipUnless(shutil.which('ufsreader'), 'ufsreader binary not installed')
    def test_real_cli_byte_names_nested_paths_and_reserved_prefix(self):
        from arcology_shared.unix_paths import storage_component
        from worker.arcworker.tools.ufs import extract_ufs
        with tempfile.TemporaryDirectory() as scratch:
            image, output = Path(scratch) / 'image', Path(scratch) / 'out'
            image.write_bytes(make_byte_name_image())
            output.mkdir()
            result = extract_ufs(image, output)
            self.assertTrue(result['success'], result)
            records = {bytes.fromhex(row['unix_metadata']['path_hex']): row for row in result['files']}
            first = records[b'/bad\xff.txt']['path']
            literal = records[b'/' + first.encode()]['path']
            self.assertNotEqual(first, literal)
            self.assertEqual((output / first).read_bytes(), b'hello')
            self.assertEqual((output / literal).read_bytes(), b'hello')
            nested = records[b'/dir\xfe/child\xff.txt']['path']
            self.assertEqual(nested, storage_component(b'dir\xfe') + '/' + storage_component(b'child\xff.txt'))
            self.assertEqual((output / nested).read_bytes(), b'world')
            self.assertFalse((output / records[b'/device\xff']['path']).exists())
            link = records[b'/link\xff']
            self.assertEqual(link['unix_metadata']['symlink_target'], '/bad\\xff.txt')
            self.assertEqual(link['unix_metadata']['symlink_target_hex'], b'/bad\xff.txt'.hex())
            self.assertFalse((output / link['path']).exists())

    def test_byte_names_preserve_explicit_bsd44_reader_selection(self):
        from arcology_shared.unix_paths import storage_component
        from worker.arcworker.tools.ufs import extract_ufs

        def tool(cmd, *, write_dirs, stdout_file):
            self.assertEqual(cmd[cmd.index('--format') + 1], 'bsd44')
            destination = Path(cmd[-1])
            destination.mkdir()
            (destination / os.fsdecode(b'file\xff')).write_bytes(b'hello')
            stdout_file.write(json.dumps({
                'schema_version': 1, 'path_hex': b'/file\xff'.hex(),
                'inode': {'mode': stat.S_IFREG, 'mtime': 0, 'size': 5},
                'sha256': hashlib.sha256(b'hello').hexdigest(),
            }).encode() + b'\n')
            return subprocess.CompletedProcess(cmd, 0, b'', b'')

        with tempfile.TemporaryDirectory() as scratch, patch(
                'worker.arcworker.tools.ufs.run_tool', side_effect=tool):
            output = Path(scratch) / 'out'
            output.mkdir()
            result = extract_ufs(Path(scratch) / 'image', output, reader_format='bsd44')
            self.assertTrue(result['success'], result)
            self.assertEqual((output / storage_component(b'file\xff')).read_bytes(), b'hello')
            self.assertEqual(result['files'][0]['unix_metadata']['path_hex'], b'/file\xff'.hex())

    def test_storage_collision_is_rejected_before_publication(self):
        from worker.arcworker.tools.ufs import extract_ufs

        def tool(cmd, *, write_dirs, stdout_file):
            Path(cmd[-1]).mkdir()
            for name in (b'/a', b'/b'):
                stdout_file.write(json.dumps({'schema_version': 1, 'path_hex': name.hex(),
                    'inode': {'mode': stat.S_IFSOCK, 'mtime': 0}}).encode() + b'\n')
            return subprocess.CompletedProcess(cmd, 0, b'', b'')

        with tempfile.TemporaryDirectory() as scratch, patch(
                'worker.arcworker.tools.ufs.run_tool', side_effect=tool), patch(
                'worker.arcworker.tools.ufs.storage_component', return_value='collision'):
            output = Path(scratch) / 'new-parent' / 'out'
            result = extract_ufs(Path(scratch) / 'image', output)
            self.assertFalse(result['success'])
            self.assertIn('collision', result['error'])
            self.assertFalse(output.exists())

    def test_extraction_handler_routes_ufs_and_uses_manifest_records(self):
        from worker.arcworker.analyses import extraction
        from worker.arcworker.tools import acorn
        records = [{'path': 'socket.zip', 'entry_type': 'socket', 'size': None},
                   {'path': 'device.mp4', 'entry_type': 'block', 'size': None}]
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            image = root / 'disc.img'
            image.write_bytes(make_image())
            worker = MagicMock()
            worker._resolve_partition_image.return_value = image
            worker.api.register_file_listing.return_value = ({'uuid': 'partition'}, {})
            with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                    patch('worker.arcworker.utils.paths.get_output_path', return_value=root / 'out'), \
                    patch.object(extraction, 'extract_ufs', return_value={
                        'success': True, 'tool': 'ufsreader', 'files': records}) as extractor, \
                    patch.object(extraction, 'extract_dos_7z') as seven, \
                    patch.object(extraction, 'enumerate_extracted_files') as enumerate_files:
                extraction.process_file_extraction(worker, {'id': 1}, {
                    'uuid': 'art', 'artefact_type': 'raw_sector'}, root)
            extractor.assert_called_once()
            seven.assert_not_called()
            enumerate_files.assert_not_called()
            self.assertEqual(worker.api.register_file_listing.call_args.args[1:3], (records, 'ufs'))
            worker.api.mark_archive.assert_not_called()
            self.assertFalse(worker.queue_partition_follow_ups.call_args.kwargs['categories'])
            worker.complete_analysis.assert_called_once()

    def test_signature_requires_geometry_and_extent(self):
        from worker.arcworker.tools.filesystems import signature_candidates
        with tempfile.TemporaryDirectory() as scratch:
            image = Path(scratch) / 'image'
            data = make_image()
            image.write_bytes(data)
            self.assertEqual(signature_candidates(image)[0][0].filesystems, ('ufs',))
            struct.pack_into('<I', data, 8192 + 52, 0)
            image.write_bytes(data)
            self.assertFalse(signature_candidates(image)[0])
            image.write_bytes(make_image()[:16384])
            self.assertFalse(signature_candidates(image)[0])

    def test_manifest_metadata_and_only_regular_file_bytes(self):
        from worker.arcworker.tools.ufs import extract_ufs

        def tool(cmd, *, write_dirs, stdout_file):
            destination = Path(cmd[-1])
            destination.mkdir()
            (destination / 'file').write_bytes(b'hello')
            for name, mode, device in [('file', stat.S_IFREG, 0), ('device', stat.S_IFBLK, 0xfc1f),
                                       ('socket', stat.S_IFSOCK, 0), ('link', stat.S_IFLNK, 0)]:
                row = {'schema_version': 1, 'path_hex': ('/' + name).encode().hex(),
                       'inode': {'mode': mode, 'device_word': device, 'mtime': 0, 'size': 5},
                       'sha256': hashlib.sha256(b'hello').hexdigest(),
                       'symlink_target': '/file', 'symlink_target_hex': b'/file'.hex()}
                stdout_file.write(json.dumps(row).encode() + b'\n')
            return subprocess.CompletedProcess(cmd, 0, b'', b'')

        with tempfile.TemporaryDirectory() as scratch, patch(
                'worker.arcworker.tools.ufs.run_tool', side_effect=tool):
            output = Path(scratch) / 'out'
            output.mkdir()
            result = extract_ufs(Path(scratch) / 'image', output)
            self.assertTrue(result['success'], result)
            records = {row['path']: row for row in result['files']}
            self.assertEqual(records['device']['unix_metadata']['device_major'], 252)
            self.assertEqual(records['device']['unix_metadata']['device_minor'], 31)
            self.assertNotIn('sha256', records['device'])
            self.assertEqual(records['link']['unix_metadata']['symlink_target'], '/file')
            self.assertEqual([path.name for path in output.iterdir()], ['file'])

    def test_failed_extractor_discards_partial_results(self):
        from worker.arcworker.tools.ufs import extract_ufs
        with tempfile.TemporaryDirectory() as scratch, patch(
                'worker.arcworker.tools.ufs.run_tool', return_value=subprocess.CompletedProcess(
                    ['ufsreader'], 1, b'', b'corrupt inode')):
            output = Path(scratch) / 'out'
            output.mkdir()
            result = extract_ufs(Path(scratch) / 'image', output)
            self.assertFalse(result['success'])
            self.assertNotIn('files', result)
            self.assertFalse(output.exists())

    def test_non_object_manifest_discards_partial_results(self):
        from worker.arcworker.tools.ufs import extract_ufs

        def tool(cmd, *, write_dirs, stdout_file):
            destination = Path(cmd[-1])
            destination.mkdir()
            (destination / 'partial').write_bytes(b'unregistered content')
            stdout_file.write(b'[]\n')
            return subprocess.CompletedProcess(cmd, 0, b'', b'')

        with tempfile.TemporaryDirectory() as scratch, patch(
                'worker.arcworker.tools.ufs.run_tool', side_effect=tool):
            output = Path(scratch) / 'out'
            output.mkdir()
            result = extract_ufs(Path(scratch) / 'image', output)
            self.assertFalse(result['success'])
            self.assertNotIn('files', result)
            self.assertFalse(output.exists())
            self.assertEqual(list(Path(scratch).iterdir()), [])

    def test_nonempty_destination_is_preserved(self):
        from worker.arcworker.tools.ufs import extract_ufs
        with tempfile.TemporaryDirectory() as scratch, patch(
                'worker.arcworker.tools.ufs.run_tool') as tool:
            output = Path(scratch) / 'out'
            output.mkdir()
            existing = output / 'existing'
            existing.write_bytes(b'previous extraction')
            result = extract_ufs(Path(scratch) / 'image', output)
            self.assertFalse(result['success'])
            self.assertEqual(existing.read_bytes(), b'previous extraction')
            tool.assert_not_called()

    @unittest.skipUnless(shutil.which('ufsreader'), 'ufsreader binary not installed')
    def test_real_cli_synthetic_image(self):
        from worker.arcworker.tools.ufs import extract_ufs
        with tempfile.TemporaryDirectory() as scratch:
            image, output = Path(scratch) / 'image', Path(scratch) / 'out'
            image.write_bytes(make_image())
            result = extract_ufs(image, output)
            self.assertTrue(result['success'], result)
            records = {row['path']: row for row in result['files']}
            self.assertEqual((output / 'file').read_bytes(), b'hello')
            self.assertEqual(records['device']['unix_metadata']['device_major'], 252)
            self.assertEqual(records['socket']['entry_type'], 'socket')
            self.assertEqual(records['fifo']['entry_type'], 'fifo')
            self.assertFalse((output / 'device').exists())
            self.assertFalse((output / 'link').is_symlink())


class TestUnixCatalogue(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from myapp.app import create_app
        from myapp.database import Artefact, ArtefactType, FilesystemType, Item, Partition
        from myapp.extensions import db
        cls.app = create_app()
        cls.app.config.update(TESTING=True, LOGIN_DISABLED=True, WTF_CSRF_ENABLED=False)
        cls.client = cls.app.test_client()
        cls.context = cls.app.app_context()
        cls.context.push()
        db.create_all()
        item = Item(name='Unix files')
        db.session.add(item)
        db.session.flush()
        art = Artefact(item_id=item.id, label='Unix', artefact_type=ArtefactType.RAW_SECTOR,
                       original_filename='unix.img', storage_path='uploads/unix.img')
        db.session.add(art)
        db.session.flush()
        cls.partition = Partition(artefact_id=art.id, filesystem=FilesystemType.UFS, partition_index=0)
        db.session.add(cls.partition)
        db.session.commit()
        cls.view_url = f'/items/{item.uuid}/artefacts/{art.uuid}'

    @classmethod
    def tearDownClass(cls):
        from myapp.extensions import db
        db.session.remove()
        db.drop_all()
        cls.context.pop()

    def test_byte_names_display_and_regular_file_downloads(self):
        from flask import url_for
        from arcology_shared.unix_paths import storage_component
        from myapp.database import Analysis, AnalysisStatus, AnalysisType, ExtractedFile
        from myapp.extensions import db
        from myapp.utils.api_serializers import file_to_dict
        raw = b'/dir\xfe/child\xff.txt'
        path = '/'.join(storage_component(part) for part in raw[1:].split(b'/'))
        response = self.client.post(f'/api/partitions/{self.partition.uuid}/files', json={'files': [{
            'path': path, 'filename': path.rsplit('/', 1)[-1], 'entry_type': 'regular',
            'file_size': 5, 'unix_metadata': {'path_hex': raw.hex(), 'path_encoding': 'unix-bytes-v1'}}]},
            headers={'X-API-Key': self.app.config['WORKER_API_KEY']})
        self.assertEqual(response.status_code, 200, response.get_json())
        entry = ExtractedFile.query.filter_by(partition_id=self.partition.id, path=path).one()
        analysis = Analysis(artefact_id=self.partition.artefact_id,
                            analysis_type=AnalysisType.FILE_EXTRACTION,
                            status=AnalysisStatus.COMPLETED, output_path='byte-names')
        db.session.add(analysis)
        db.session.commit()
        try:
            self.assertEqual(entry.display_path, 'dir\\xfe/child\\xff.txt')
            self.assertEqual(file_to_dict(entry)['display_filename'], 'child\\xff.txt')
            response = self.client.get(self.view_url, follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn('child\\xff.txt', response.get_data(as_text=True))
            self.assertIn('dir\\xfe', response.get_data(as_text=True))
            with tempfile.TemporaryDirectory() as scratch:
                content = Path(scratch) / 'byte-names' / path
                content.parent.mkdir(parents=True)
                content.write_bytes(b'hello')
                with self.app.test_request_context():
                    web_route = url_for('myapp_blueprints_artefacts.download_file', uuid=entry.uuid)
                with patch.dict(self.app.config, OUTPUT_FOLDER=scratch):
                    for route in (f'/api/files/{entry.uuid}/download', web_route):
                        response = self.client.get(route, headers={
                            'X-API-Key': self.app.config['WORKER_API_KEY']})
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.data, b'hello')
                        self.assertIn('child', response.headers['Content-Disposition'])
                        self.assertNotIn('~ufs-', response.headers['Content-Disposition'])
                        response.close()
        finally:
            db.session.delete(entry)
            db.session.delete(analysis)
            db.session.commit()

    def test_extensionless_text_listing_and_viewer(self):
        from flask import url_for
        from arcology_shared.storage import LocalStorage
        from myapp.database import Analysis, AnalysisStatus, AnalysisType, ExtractedFile
        from myapp.extensions import db

        entry = ExtractedFile(
            partition_id=self.partition.id, path='etc/motd', filename='motd',
            entry_type='regular', unix_metadata={'text_encoding': 'utf-8'})
        output_name = f'item/{self.partition.artefact.uuid}_unix/motd.txt'
        conversion = Analysis(
            artefact_id=self.partition.artefact_id, analysis_type=AnalysisType.FORMAT_CONVERT,
            status=AnalysisStatus.COMPLETED, success=True,
            details=json.dumps({'outputs': [{
                'type': 'text', 'filename': output_name, 'source_file': 'etc/motd',
                'name': 'motd', 'tool': 'builtin'}]}))
        db.session.add_all([entry, conversion])
        db.session.commit()
        try:
            with tempfile.TemporaryDirectory() as scratch:
                root = Path(scratch)
                content = root / 'outputs' / output_name
                content.parent.mkdir(parents=True)
                content.write_text('Welcome to RISC iX <hello>\n', encoding='utf-8')
                storage = LocalStorage(uploads_dir=root / 'uploads', outputs_dir=root / 'outputs')
                with patch.object(self.app, 'storage', storage):
                    response = self.client.get(self.view_url, follow_redirects=True)
                    self.assertEqual(response.status_code, 200)
                    html = response.get_data(as_text=True)
                    self.assertIn('Plain text detected from file contents', html)
                    self.assertIn('file=etc/motd', html)
                    with self.app.test_request_context():
                        viewer_url = url_for('myapp_blueprints_artefacts.viewer',
                                             item_id=self.partition.artefact.item.url_id,
                                             artefact_id=self.partition.artefact.url_slug)
                    response = self.client.get(viewer_url, query_string={'file': 'etc/motd'},
                                               follow_redirects=True)
                    self.assertEqual(response.status_code, 200)
                    html = response.get_data(as_text=True)
                    self.assertIn('Welcome to RISC iX &lt;hello&gt;', html)
                    self.assertNotIn('Conversion failed or has not been run yet.', html)
        finally:
            db.session.delete(conversion)
            db.session.delete(entry)
            db.session.commit()

    def test_directory_navigation_displays_original_names_but_links_storage_paths(self):
        from arcology_shared.unix_paths import storage_component
        from myapp.database import ExtractedFile
        from myapp.extensions import db

        directory = storage_component(b'nav\xfe')
        entries = [ExtractedFile(
            partition_id=self.partition.id, path=directory, filename=directory,
            is_directory=True, entry_type='directory',
            unix_metadata={'path_encoding': 'unix-bytes-v1', 'path_hex': b'/nav\xfe'.hex()}),
            ExtractedFile(
                partition_id=self.partition.id, path=directory + '/child', filename='child',
                entry_type='regular', unix_metadata={
                    'path_encoding': 'unix-bytes-v1', 'path_hex': b'/nav\xfe/child'.hex()})]
        db.session.add_all(entries)
        db.session.commit()
        try:
            response = self.client.get(self.view_url, query_string={
                'partition_uuid': self.partition.uuid}, follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            navigation = html.split('<div class="d-flex flex-wrap gap-2">', 1)[1].split('</div>', 1)[0]
            self.assertIn('nav\\xfe', navigation)
            self.assertIn('path=' + directory, navigation)
            self.assertNotIn('>\n                ' + directory, navigation)

            response = self.client.get(self.view_url, query_string={
                'partition_uuid': self.partition.uuid, 'path': directory + '/'},
                follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn('<code class="text-muted">nav\\xfe</code>', response.get_data(as_text=True))
        finally:
            for entry in entries:
                db.session.delete(entry)
            db.session.commit()

    def test_viewer_displays_original_names_without_changing_media_paths(self):
        from flask import url_for
        from arcology_shared.unix_paths import storage_component
        from myapp.database import ExtractedFile, MediaFile
        from myapp.extensions import db

        directory = storage_component(b'media\xfe')
        filename = storage_component(b'clip\xff.mp3')
        path = directory + '/' + filename
        entry = ExtractedFile(
            partition_id=self.partition.id, path=path, filename=filename, extension='mp3',
            entry_type='regular', unix_metadata={
                'path_encoding': 'unix-bytes-v1', 'path_hex': b'/media\xfe/clip\xff.mp3'.hex()})
        media = MediaFile(artefact_id=self.partition.artefact_id, file_path=path,
                          media_kind='audio', audio_codec='mp3', has_audio=True)
        db.session.add_all([entry, media])
        db.session.commit()
        try:
            with self.app.test_request_context():
                viewer_url = url_for('myapp_blueprints_artefacts.viewer',
                                     item_id=self.partition.artefact.item.url_id,
                                     artefact_id=self.partition.artefact.url_slug)
                stream_url = url_for('myapp_blueprints_artefacts.stream_file', uuid=entry.uuid)
            response = self.client.get(viewer_url, follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            self.assertIn('media\\xfe', html)
            self.assertIn('clip\\xff.mp3', html)
            # Media selection remains keyed by the portable storage name.
            self.assertIn(filename, html)
            response = self.client.get(viewer_url, query_string={'thumb': '1'}, follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn('mt-3">media\\xfe</h6>', response.get_data(as_text=True))
            response = self.client.get(viewer_url, query_string={'file': path}, follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            self.assertIn('clip\\xff.mp3', html)
            self.assertIn('media\\xfe</code>', html)
            self.assertIn(stream_url, html)
        finally:
            db.session.delete(media)
            db.session.delete(entry)
            db.session.commit()

    def test_worker_registration_and_all_download_routes(self):
        from flask import url_for
        from myapp.database import ExtractedFile
        from myapp.services.artefact_storage import resolve_extracted_file_path
        from myapp.utils.api_serializers import file_to_dict
        records = []
        for kind in ('block', 'character', 'socket', 'fifo', 'symlink', 'directory'):
            records.append({'path': kind, 'filename': kind, 'entry_type': kind,
                            'unix_metadata': {'device_major': 252, 'device_minor': 31},
                            'file_size': 100, 'sha256': 'f' * 64})
        url = f'/api/partitions/{self.partition.uuid}/files'
        response = self.client.post(url, json={'files': records},
                                    headers={'X-API-Key': self.app.config['WORKER_API_KEY']})
        self.assertEqual(response.status_code, 200, response.get_json())
        for entry in ExtractedFile.query.filter_by(partition_id=self.partition.id).all():
            with self.subTest(kind=entry.entry_type):
                self.assertFalse(entry.has_file_content)
                self.assertIsNone(entry.sha256)
                self.assertIsNone(entry.file_size)
                self.assertIsNone(resolve_extracted_file_path(entry))
                self.assertFalse(file_to_dict(entry)['has_file_content'])
                if entry.entry_type == 'block':
                    self.assertEqual(entry.entry_type_label, 'Unix block special 252,31')
                with self.app.test_request_context():
                    routes = [url_for('myapp_blueprints_artefacts.download_file', uuid=entry.uuid),
                              url_for('myapp_blueprints_artefacts.stream_file', uuid=entry.uuid)]
                routes.append(f'/api/files/{entry.uuid}/download')
                with patch('myapp.services.downloads.resolve_extracted_file_path') as resolve:
                    for route in routes:
                        response = self.client.get(route, headers={
                            'X-API-Key': self.app.config['WORKER_API_KEY']})
                        self.assertEqual(response.status_code, 404, route)
                    resolve.assert_not_called()
        response = self.client.get(self.view_url, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('Unix block special 252,31', html)
        self.assertIn('Unix socket', html)
        for entry in ExtractedFile.query.filter_by(partition_id=self.partition.id).all():
            self.assertNotIn(f'/files/{entry.uuid}/download', html)

    def test_legacy_regular_files_keep_content(self):
        from myapp.database import ExtractedFile
        self.assertTrue(ExtractedFile(is_directory=False).has_file_content)
        self.assertFalse(ExtractedFile(is_directory=True).has_file_content)

    def test_invalid_entry_type_returns_validation_error(self):
        for kind in (['block'], {'kind': 'block'}, [], {}, 0, False, '', 42, 'unknown'):
            with self.subTest(kind=kind):
                response = self.client.post(f'/api/partitions/{self.partition.uuid}/files',
                    json={'files': [{'path': 'bad', 'filename': 'bad', 'entry_type': kind}]},
                    headers={'X-API-Key': self.app.config['WORKER_API_KEY']})
                self.assertEqual(response.status_code, 400, response.get_json())


if __name__ == '__main__':
    unittest.main()

# vim: ts=4 sw=4 et
