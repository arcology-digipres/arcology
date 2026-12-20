"""System V filesystem identification, bounded extraction and Torch Unix routing."""

import hashlib
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'sysv-tests-secret-key')
os.environ.setdefault('WORKER_API_KEY', 'sysv-tests-worker-key')

BLOCK = 1024
FSIZE = 48
ISIZE = 4


def set_inode(data, number, mode, size, ptrs=(), *, nlink=1, uid=1000, gid=100, mtime=900000000):
    offset = 0x800 + (number - 1) * 64
    struct.pack_into('>HHHHI', data, offset, mode, nlink, uid, gid, size)
    for index, pointer in enumerate(ptrs):
        data[offset + 12 + index * 3:offset + 15 + index * 3] = pointer.to_bytes(3, 'big')
    struct.pack_into('>III', data, offset + 0x34, mtime - 100, mtime, mtime + 50)


def set_directory(data, block, entries):
    offset = block * BLOCK
    data[offset:offset + BLOCK] = bytes(BLOCK)
    for index, (number, name) in enumerate(entries):
        struct.pack_into('>H14s', data, offset + index * 16, number, name)


def make_sysv_image():
    data = bytearray(FSIZE * BLOCK)
    # Primary superblock in block 0 at offset 0x200.
    sb = 0x200
    struct.pack_into('>HI', data, sb, ISIZE, FSIZE)
    data[sb + 0x1f8:sb + 0x1fc] = bytes.fromhex('fd187e20')
    struct.pack_into('>I', data, sb + 0x1fc, 2)

    set_inode(data, 2, 0o40755, 13 * 16, (4,), nlink=3)
    set_inode(data, 3, 0o100644, 5, (5,), nlink=2)
    set_inode(data, 4, 0o20600, 0, (0x0202,))
    set_inode(data, 5, 0o120777, 5, (6,))
    set_inode(data, 6, 0o60600, 0, (0x0801,))
    set_inode(data, 7, 0o140600, 0, ())
    set_inode(data, 8, 0o10600, 0, ())
    set_inode(data, 9, 0o100600, 10 * BLOCK + 5, tuple(range(10, 20)) + (20, 0, 0))
    set_inode(data, 10, 0o100600, 2 * BLOCK, (22, 0))
    set_inode(data, 11, 0o40755, 3 * 16, (23,), nlink=2)
    text = 'RISC iX — welcome\n'.encode()
    set_inode(data, 12, 0o100644, len(text), (24,))
    set_inode(data, 13, 0o100644, 5, (25,))

    root_entries = [
        (2, b'.'), (2, b'..'), (3, b'file'), (3, b'alias'), (4, b'device'),
        (5, b'link'), (6, b'blockdev'), (7, b'socket'), (8, b'fifo'),
        (9, b'big'), (10, b'hole'), (11, b'subdir'), (12, b'text'),
    ]
    set_directory(data, 4, root_entries)
    set_directory(data, 23, [(11, b'.'), (2, b'..'), (13, b'bad\xff.txt')])

    data[5 * BLOCK:5 * BLOCK + 5] = b'hello'
    data[6 * BLOCK:6 * BLOCK + 5] = b'/bad\xff'
    for offset, block in enumerate(range(10, 20)):
        data[block * BLOCK:(block + 1) * BLOCK] = bytes([65 + offset]) * BLOCK
    # Indirect block 20 points at data block 21 as logical block 10.
    data[20 * BLOCK:20 * BLOCK + 4] = (21).to_bytes(4, 'big')
    data[21 * BLOCK:21 * BLOCK + 5] = b'world'
    data[22 * BLOCK:(22 * BLOCK) + BLOCK] = b'H' * BLOCK
    data[24 * BLOCK:24 * BLOCK + len(text)] = text
    data[25 * BLOCK:25 * BLOCK + 5] = b'bytes'
    return data


def expected_big_content():
    content = b''.join(bytes([65 + offset]) * BLOCK for offset in range(10))
    return content + b'world'


class TestSysVIdentification(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.image = self.root / 'image'

    def test_matches_primary_superblock_and_geometry(self):
        from worker.arcworker.tools.filesystems import signature_candidates
        self.image.write_bytes(make_sysv_image())
        candidates, probes = signature_candidates(self.image)
        self.assertEqual([c.filesystems for c in candidates], [('sysv',)])
        self.assertEqual(candidates[0].container_format, 'System V')
        self.assertIn({'probe': 'sysv_superblock', 'status': 'match'}, probes)
        volume_candidates, _ = signature_candidates(self.image, require_volume=True)
        self.assertEqual([c.filesystems for c in volume_candidates], [('sysv',)])

    def test_zeroed_root_is_incomplete_for_volume_validation_only(self):
        from worker.arcworker.tools.filesystems import signature_candidates
        data = make_sysv_image()
        data[4 * BLOCK:5 * BLOCK] = bytes(BLOCK)
        self.image.write_bytes(data)
        candidates, probes = signature_candidates(self.image)
        self.assertEqual([c.filesystems for c in candidates], [('sysv',)])
        volume_candidates, volume_probes = signature_candidates(self.image, require_volume=True)
        self.assertEqual(volume_candidates, [])
        self.assertIn({'probe': 'sysv_superblock', 'status': 'incomplete'}, volume_probes)

    def test_truncated_geometry_is_not_accepted(self):
        from worker.arcworker.tools.filesystems import signature_candidates
        self.image.write_bytes(make_sysv_image()[:40 * BLOCK])
        candidates, probes = signature_candidates(self.image)
        self.assertEqual(candidates, [])
        self.assertIn({'probe': 'sysv_superblock', 'status': 'invalid'}, probes)
        volume_candidates, volume_probes = signature_candidates(self.image, require_volume=True)
        self.assertEqual(volume_candidates, [])
        self.assertIn({'probe': 'sysv_superblock', 'status': 'incomplete'}, volume_probes)

    def test_invalid_geometry_and_stale_secondary_copy_do_not_match(self):
        from worker.arcworker.tools.filesystems import signature_candidates
        data = make_sysv_image()
        struct.pack_into('>HI', data, 0x200, 2, FSIZE)
        self.image.write_bytes(data)
        self.assertEqual(signature_candidates(self.image)[0], [])

        data = make_sysv_image()
        # Move the superblock to the start of block 1; the authoritative
        # offset 0x200 now holds only zeros.
        data[0x400:0x600] = data[0x200:0x400]
        data[0x200:0x400] = bytes(0x200)
        self.image.write_bytes(data)
        candidates, probes = signature_candidates(self.image)
        self.assertEqual(candidates, [])
        self.assertFalse(any(p['probe'] == 'sysv_superblock' for p in probes))


class TestSysVExtraction(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.image = self.root / 'image'
        self.image.write_bytes(make_sysv_image())
        self.output = self.root / 'out'

    def test_extracts_all_entry_types_and_metadata(self):
        from worker.arcworker.tools.sysv import extract_sysv
        result = extract_sysv(self.image, self.output)
        self.assertTrue(result['success'], result)
        records = {row['path']: row for row in result['files']}
        self.assertEqual(len(records), 12)

        regular = records['file']
        self.assertEqual(regular['entry_type'], 'regular')
        self.assertEqual(regular['size'], 5)
        self.assertEqual(regular['md5'], hashlib.md5(b'hello').hexdigest())
        self.assertEqual(regular['sha1'], hashlib.sha1(b'hello').hexdigest())
        self.assertEqual(regular['sha256'], hashlib.sha256(b'hello').hexdigest())
        self.assertEqual((self.output / 'file').read_bytes(), b'hello')
        self.assertEqual((self.output / 'alias').read_bytes(), b'hello')
        self.assertEqual(regular['unix_metadata']['inode'], 3)
        self.assertEqual(regular['unix_metadata']['nlink'], 2)
        self.assertEqual(regular['unix_metadata']['mode'], 0o100644)
        self.assertEqual(regular['unix_metadata']['uid'], 1000)
        self.assertEqual(regular['unix_metadata']['gid'], 100)
        self.assertEqual(regular['unix_metadata']['path_encoding'], 'unix-bytes-v1')
        self.assertEqual(regular['unix_metadata']['path_hex'], b'/file'.hex())
        self.assertEqual(regular['unix_metadata']['atime'], 900000000 - 100)
        self.assertIn('mtime', regular['unix_metadata'])
        self.assertIn('ctime', regular['unix_metadata'])
        self.assertIn('modified_time', regular)

        big = records['big']
        self.assertEqual(big['size'], len(expected_big_content()))
        self.assertEqual(big['sha256'], hashlib.sha256(expected_big_content()).hexdigest())
        self.assertEqual((self.output / 'big').read_bytes(), expected_big_content())

        hole = records['hole']
        self.assertEqual(hole['size'], 2 * BLOCK)
        self.assertEqual((self.output / 'hole').read_bytes(), b'H' * BLOCK + bytes(BLOCK))

        text = records['text']
        self.assertEqual(text['unix_metadata']['text_encoding'], 'utf-8')
        self.assertEqual((self.output / 'text').read_text(encoding='utf-8'), 'RISC iX — welcome\n')

        link = records['link']
        self.assertEqual(link['entry_type'], 'symlink')
        self.assertIsNone(link['size'])
        self.assertNotIn('sha256', link)
        self.assertEqual(link['unix_metadata']['symlink_target'], '/bad\\xff')
        self.assertEqual(link['unix_metadata']['symlink_target_hex'], b'/bad\xff'.hex())
        self.assertFalse((self.output / 'link').exists())

        char = records['device']
        self.assertEqual(char['entry_type'], 'character')
        self.assertEqual(char['unix_metadata']['device_major'], 2)
        self.assertEqual(char['unix_metadata']['device_minor'], 2)
        block = records['blockdev']
        self.assertEqual(block['entry_type'], 'block')
        self.assertEqual(block['unix_metadata']['device_major'], 8)
        self.assertEqual(block['unix_metadata']['device_minor'], 1)
        self.assertEqual(records['socket']['entry_type'], 'socket')
        self.assertEqual(records['fifo']['entry_type'], 'fifo')
        self.assertFalse((self.output / 'device').exists())
        self.assertFalse((self.output / 'fifo').exists())

        self.assertEqual(records['subdir']['entry_type'], 'directory')
        self.assertTrue(records['subdir']['is_directory'])
        byte_name = b'bad\xff.txt'
        from arcology_shared.unix_paths import storage_component
        mapped = 'subdir/' + storage_component(byte_name)
        self.assertIn(mapped, records)
        self.assertEqual(records[mapped]['unix_metadata']['path_hex'], (b'/subdir/' + byte_name).hex())
        self.assertEqual((self.output / mapped).read_bytes(), b'bytes')
        self.assertFalse((self.output / 'link').is_symlink())
        self.assertEqual(len([p for p in self.output.rglob('*') if p.is_file()]), 6)

    def test_root_zero_or_corrupt_content_fails_without_partial_tree(self):
        from worker.arcworker.tools.sysv import extract_sysv
        for mutate, message in (
            (lambda data: data.__setitem__(slice(4 * BLOCK, 5 * BLOCK), bytes(BLOCK)),
             'root directory'),
            (lambda data: data.__setitem__(slice(0x800 + (3 - 1) * 64 + 12, 0x800 + (3 - 1) * 64 + 15),
                                           (999).to_bytes(3, 'big')),
             'outside the data area'),
        ):
            with self.subTest(message=message):
                data = make_sysv_image()
                mutate(data)
                self.image.write_bytes(data)
                result = extract_sysv(self.image, self.output)
                self.assertFalse(result['success'])
                self.assertIn(message, result['error'])
                self.assertNotIn('files', result)
                self.assertFalse(self.output.exists())

    def test_truncated_image_fails_without_partial_tree(self):
        from worker.arcworker.tools.sysv import extract_sysv
        self.image.write_bytes(make_sysv_image()[:40 * BLOCK])
        result = extract_sysv(self.image, self.output)
        self.assertFalse(result['success'])
        self.assertIn('truncated', result['error'])
        self.assertFalse(self.output.exists())

    def test_storage_collision_is_rejected_before_publication(self):
        from worker.arcworker.tools.sysv import extract_sysv
        with patch('worker.arcworker.tools.sysv.storage_component', return_value='collision'):
            result = extract_sysv(self.image, self.output)
        self.assertFalse(result['success'])
        self.assertIn('collision', result['error'])
        self.assertFalse(self.output.exists())

    def test_nonempty_destination_is_preserved(self):
        from worker.arcworker.tools.sysv import extract_sysv
        self.output.mkdir()
        existing = self.output / 'existing'
        existing.write_bytes(b'keep me')
        result = extract_sysv(self.image, self.output)
        self.assertFalse(result['success'])
        self.assertEqual(existing.read_bytes(), b'keep me')

    def test_extraction_handler_routes_sysv_and_uses_records(self):
        from worker.arcworker.analyses import extraction
        from worker.arcworker.tools import acorn
        records = [
            {'path': 'file', 'entry_type': 'regular', 'size': 5,
             'md5': 'a', 'sha1': 'b', 'sha256': 'c'},
            {'path': 'device', 'entry_type': 'character', 'size': None},
        ]
        worker = MagicMock()
        worker._resolve_partition_image.return_value = self.image
        worker.api.register_file_listing.return_value = ({'uuid': 'partition'}, {})
        with patch.object(acorn, 'probe_acorn_volumes', return_value={'success': False}), \
                patch('worker.arcworker.utils.paths.get_output_path', return_value=self.root / 'out'), \
                patch.object(extraction, 'extract_sysv', return_value={
                    'success': True, 'tool': 'sysv_extract', 'files': records}) as extractor, \
                patch.object(extraction, 'extract_dos_7z') as seven, \
                patch.object(extraction, 'enumerate_extracted_files') as enumerate_files:
            extraction.process_file_extraction(worker, {'id': 1}, {
                'uuid': 'art', 'artefact_type': 'raw_sector'}, self.root)
        extractor.assert_called_once()
        seven.assert_not_called()
        enumerate_files.assert_not_called()
        self.assertEqual(worker.api.register_file_listing.call_args.args[1:3], (records, 'sysv'))
        self.assertEqual(
            worker.api.register_file_listing.call_args.kwargs['container_format'],
            'System V (Torch Unix)')
        worker.complete_analysis.assert_called_once()
        worker.fail_analysis.assert_not_called()


class TestSysVEnum(unittest.TestCase):
    def test_sysv_filesystem_enum_value(self):
        from myapp.enums import FilesystemType
        self.assertEqual(FilesystemType('sysv'), FilesystemType.SYSV)
        self.assertEqual(FilesystemType.SYSV.value, 'sysv')


if __name__ == '__main__':
    unittest.main()
