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


class TestUfsAdapter(unittest.TestCase):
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
            output.mkdir()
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
