"""V7/PDP-11, 2048-byte SysV, dump tapes and fsck-style integrity audit."""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'sysv-s5fs-test-secret')
os.environ.setdefault('WORKER_API_KEY', 'sysv-s5fs-test-worker')

FS_CLEAN_MAGIC = 0x7c269d38
DUMP_MAGIC = 60011
DUMP_CHECKSUM = 84446


def put16(raw, offset, value, byteorder):
    order = 'little' if byteorder == 'pdp11' else byteorder
    raw[offset:offset + 2] = int(value & 0xffff).to_bytes(2, order)


def put32(raw, offset, value, byteorder):
    value &= 0xffffffff
    if byteorder == 'pdp11':
        raw[offset:offset + 4] = bytes((
            value >> 16 & 0xff, value >> 24 & 0xff,
            value & 0xff, value >> 8 & 0xff,
        ))
    else:
        raw[offset:offset + 4] = value.to_bytes(4, byteorder)


def putptr(raw, offset, value, byteorder):
    value &= 0xffffff
    if byteorder == 'pdp11':
        raw[offset:offset + 3] = bytes((
            value >> 16 & 0xff, value & 0xff, value >> 8 & 0xff))
    else:
        raw[offset:offset + 3] = value.to_bytes(3, byteorder)


def put_inode(data, number, mode, size, ptrs=(), *, block_size,
              byteorder, nlink=1, uid=1000, gid=100, mtime=900000000):
    offset = 2 * block_size + (number - 1) * 64
    put16(data, offset, mode, byteorder)
    put16(data, offset + 2, nlink, byteorder)
    put16(data, offset + 4, uid, byteorder)
    put16(data, offset + 6, gid, byteorder)
    put32(data, offset + 8, size, byteorder)
    for index, pointer in enumerate(ptrs):
        putptr(data, offset + 12 + index * 3, pointer, byteorder)
    put32(data, offset + 0x34, mtime - 100, byteorder)
    put32(data, offset + 0x38, mtime, byteorder)
    put32(data, offset + 0x3c, mtime + 50, byteorder)


def put_directory(data, block, entries, *, block_size, byteorder):
    offset = block * block_size
    data[offset:offset + block_size] = bytes(block_size)
    for index, (number, name) in enumerate(entries):
        entry = offset + index * 16
        put16(data, entry, number, byteorder)
        data[entry + 2:entry + 16] = name.ljust(14, b'\0')[:14]


def make_v7_pdp11_image(*, extra_entries=(), orphan=False, root_nlink=2):
    block_size = 1024
    fsize = 32
    isize = 4
    data = bytearray(fsize * block_size)
    sb = block_size  # block 1
    put16(data, sb, isize, 'pdp11')
    put32(data, sb + 2, fsize, 'pdp11')
    put32(data, sb + 418, 20, 'pdp11')  # s_tfree
    put16(data, sb + 422, 10, 'pdp11')  # s_tinode
    data[sb + 428:sb + 440] = b'PDP11'.ljust(12, b'\0')

    put_inode(data, 2, 0o40755, (3 + len(extra_entries)) * 16, (4,),
              block_size=block_size, byteorder='pdp11', nlink=root_nlink)
    put_inode(data, 3, 0o100644, 5 * block_size, (5, 6, 7, 8, 9),
              block_size=block_size, byteorder='pdp11')
    root_entries = [(2, b'.'), (2, b'..'), (3, b'bigfile'), *extra_entries]
    put_directory(data, 4, root_entries, block_size=block_size, byteorder='pdp11')
    for index, block in enumerate((5, 6, 7, 8)):
        data[block * block_size:(block + 1) * block_size] = bytes([65 + index]) * block_size
    # Single-indirect pointer is slot 4 (UCB_NKB 1024 profile: 4 direct slots).
    put32(data, 9 * block_size, 10, 'pdp11')
    data[10 * block_size:11 * block_size] = b'E' * block_size
    if orphan:
        put_inode(data, 5, 0o100600, 0, (), block_size=block_size,
                  byteorder='pdp11', nlink=1)
    return data


def make_sysv_2048_image():
    block_size = 2048
    fsize = 20
    isize = 4
    data = bytearray(fsize * block_size)
    sb = 0x200
    put16(data, sb, isize, 'big')
    put32(data, sb + 2, fsize, 'big')
    put32(data, sb + 0x1f8, 0xfd187e20, 'big')
    put32(data, sb + 0x1fc, 3, 'big')  # Fs4b
    now = 900000000
    put32(data, sb + 414, now, 'big')
    put32(data, sb + 426, 12, 'big')
    put16(data, sb + 430, 8, 'big')
    data[sb + 432:sb + 438] = b'FS4B\0\0'
    data[sb + 438:sb + 444] = b'PACK\0\0'
    put32(data, sb + 500, (FS_CLEAN_MAGIC - now) & 0xffffffff, 'big')

    put_inode(data, 2, 0o40755, 3 * 16, (4,), block_size=block_size,
              byteorder='big', nlink=2)
    put_inode(data, 3, 0o100644, 3000, (5, 6), block_size=block_size,
              byteorder='big')
    put_directory(data, 4, [(2, b'.'), (2, b'..'), (3, b'large')],
                  block_size=block_size, byteorder='big')
    content = b'X' * block_size + b'Y' * (3000 - block_size)
    data[5 * block_size:5 * block_size + block_size] = b'X' * block_size
    data[6 * block_size:6 * block_size + 3000 - block_size] = b'Y' * (3000 - block_size)
    return data, content


def make_dinode(byteorder, mode, nlink, uid, gid, size, ptrs=(), mtime=900000000):
    raw = bytearray(64)
    put16(raw, 0, mode, byteorder)
    put16(raw, 2, nlink, byteorder)
    put16(raw, 4, uid, byteorder)
    put16(raw, 6, gid, byteorder)
    put32(raw, 8, size, byteorder)
    for index, pointer in enumerate(ptrs):
        putptr(raw, 12 + index * 3, pointer, byteorder)
    put32(raw, 52, mtime - 100, byteorder)
    put32(raw, 56, mtime, byteorder)
    put32(raw, 60, mtime + 50, byteorder)
    return raw


def dump_header(block_size, byteorder, record_type, *, inum=0, dinode=b'',
                count=0, flags=()):
    rec = bytearray(block_size)
    put16(rec, 0, record_type, byteorder)
    put32(rec, 2, 900000000, byteorder)
    put32(rec, 6, 0, byteorder)
    put16(rec, 10, 1, byteorder)
    put16(rec, 16, inum, byteorder)
    put16(rec, 18, DUMP_MAGIC, byteorder)
    put16(rec, 20, 0, byteorder)
    rec[22:22 + len(dinode)] = dinode
    put16(rec, 86, count, byteorder)
    for index, flag in enumerate(flags):
        rec[88 + index] = 1 if flag else 0
    total = 0
    for index in range(block_size // 2):
        word = int.from_bytes(rec[index * 2:index * 2 + 2], 'little'
                              if byteorder == 'pdp11' else byteorder)
        total += word
    put16(rec, 20, (DUMP_CHECKSUM - total) & 0xffff, byteorder)
    return bytes(rec)


def make_dump_records():
    block_size = 1024
    byteorder = 'pdp11'
    map_block = bytes(block_size)
    root_dinode = make_dinode(byteorder, 0o40755, 2, 0, 0, 4 * 16, (4,))
    file_dinode = make_dinode(byteorder, 0o100644, 1, 1000, 100, 5, (5,))
    device_dinode = make_dinode(byteorder, 0o20600, 1, 0, 0, 0, (0x0202,))
    root_block = bytearray(block_size)
    put16(root_block, 0, 2, byteorder)
    root_block[2:16] = b'.'.ljust(14, b'\0')
    put16(root_block, 16, 2, byteorder)
    root_block[18:32] = b'..'.ljust(14, b'\0')
    put16(root_block, 32, 3, byteorder)
    root_block[34:48] = b'file'.ljust(14, b'\0')
    put16(root_block, 48, 4, byteorder)
    root_block[50:64] = b'dev'.ljust(14, b'\0')
    file_block = b'hello' + bytes(block_size - 5)
    records = [
        dump_header(block_size, byteorder, 1, inum=4, count=0),
        dump_header(block_size, byteorder, 6, count=1),
        map_block,
        dump_header(block_size, byteorder, 3, count=1),
        map_block,
        dump_header(block_size, byteorder, 2, inum=2, dinode=root_dinode,
                    count=4, flags=(True, False, False, False)),
        bytes(root_block),
        dump_header(block_size, byteorder, 2, inum=3, dinode=file_dinode,
                    count=4, flags=(True, False, False, False)),
        file_block,
        dump_header(block_size, byteorder, 2, inum=4, dinode=device_dinode, count=0),
        dump_header(block_size, byteorder, 5, inum=4, count=0),
    ]
    return block_size, records


def wrap_simh_tap(records, block_size):
    output = bytearray()
    for start in range(0, len(records), 10):
        chunk = b''.join(records[start:start + 10])
        assert len(chunk) % block_size == 0
        length = len(chunk).to_bytes(4, 'little')
        output += length + chunk + length
    output += bytes(8)
    return bytes(output)


class TestS5FSFormats(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_2048_byte_sysv_superblock_type_3_and_metadata(self):
        from worker.arcworker.tools.filesystems import signature_candidates
        from worker.arcworker.tools.sysv import extract_sysv
        data, content = make_sysv_2048_image()
        image = self.root / 'sysv2048.img'
        image.write_bytes(data)
        candidates, probes = signature_candidates(image)
        self.assertEqual([c.filesystems for c in candidates], [('sysv',)])
        self.assertIn({'probe': 'sysv_superblock', 'status': 'match'}, probes)
        result = extract_sysv(image, self.root / 'out2048')
        self.assertTrue(result['success'], result)
        self.assertEqual(result['layout']['block_size'], 2048)
        self.assertEqual(result['superblock']['volume_label'], 'FS4B')
        self.assertEqual(result['superblock']['pack_name'], 'PACK')
        self.assertTrue(result['superblock']['clean'])
        self.assertEqual(result['superblock']['tfree'], 12)
        self.assertEqual(result['volume_label'], 'FS4B')
        records = {row['path']: row for row in result['files']}
        self.assertEqual((self.root / 'out2048' / 'large').read_bytes(), content)
        self.assertEqual(records['large']['size'], 3000)

    def test_2048_sysv_superblock_in_block1_offset(self):
        from worker.arcworker.tools.filesystems import signature_candidates
        from worker.arcworker.tools.sysv import extract_sysv
        data, content = make_sysv_2048_image()
        data[0x800:0xa00] = data[0x200:0x400]
        data[0x200:0x400] = bytes(0x200)
        image = self.root / 'sysv2048-block1.img'
        image.write_bytes(data)
        candidates, probes = signature_candidates(image)
        self.assertEqual([c.filesystems for c in candidates], [('sysv',)])
        self.assertEqual(candidates[0].probe, 'sysv_block1_superblock')
        self.assertIn({'probe': 'sysv_block1_superblock', 'status': 'match'}, probes)
        result = extract_sysv(image, self.root / 'out2048-block1', salvage=False)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['superblock']['superblock_offset'], 2048)
        self.assertEqual(result['superblock']['superblock_source'], 'primary')
        self.assertEqual((self.root / 'out2048-block1' / 'large').read_bytes(), content)

    def test_v7_pdp11_magicless_detection_and_ucb_nkb_profile(self):
        from worker.arcworker.tools.filesystems import signature_candidates
        from worker.arcworker.tools.sysv import extract_sysv
        image = self.root / 'v7pdp11.img'
        image.write_bytes(make_v7_pdp11_image())
        candidates, probes = signature_candidates(image)
        self.assertEqual([c.filesystems for c in candidates], [('sysv',)])
        self.assertEqual(candidates[0].probe, 'v7_superblock')
        self.assertEqual(candidates[0].container_format, 'V7/2.xBSD (PDP-11)')
        self.assertIn({'probe': 'v7_superblock', 'status': 'match'}, probes)
        result = extract_sysv(image, self.root / 'v7out')
        self.assertTrue(result['success'], result)
        self.assertEqual(result['layout']['flavor'], 'v7')
        self.assertEqual(result['layout']['byteorder'], 'pdp11')
        self.assertEqual(result['layout']['block_size'], 1024)
        self.assertEqual(result['layout']['direct_blocks'], 4)
        self.assertEqual(result['volume_label'], 'PDP11')
        expected = (b'A' * 1024 + b'B' * 1024 + b'C' * 1024
                    + b'D' * 1024 + b'E' * 1024)
        self.assertEqual((self.root / 'v7out' / 'bigfile').read_bytes(), expected)
        records = {row['path']: row for row in result['files']}
        self.assertEqual(records['bigfile']['unix_metadata']['inode'], 3)

    def test_v7_damaged_root_salvages_with_ucb_nkb_profile(self):
        from worker.arcworker.tools.sysv import extract_sysv
        data = make_v7_pdp11_image()
        data[4 * 1024:5 * 1024] = bytes(1024)
        image = self.root / 'v7-damaged-root.img'
        image.write_bytes(data)
        result = extract_sysv(image, self.root / 'v7-damaged-out')
        self.assertTrue(result['success'], result)
        self.assertEqual(result['recovery']['mode'], 'salvage')
        self.assertEqual(result['recovery']['layout']['flavor'], 'v7')
        self.assertEqual(result['recovery']['layout']['direct_blocks'], 4)
        expected = (b'A' * 1024 + b'B' * 1024 + b'C' * 1024
                    + b'D' * 1024 + b'E' * 1024)
        self.assertEqual(
            (self.root / 'v7-damaged-out' / 'lost+found' / 'inode_3').read_bytes(),
            expected)

    def test_integrity_audit_reports_dangling_orphan_links_and_deleted_names(self):
        from worker.arcworker.tools.sysv import extract_sysv
        image = self.root / 'damaged.img'
        data = make_v7_pdp11_image(
            extra_entries=((9, b'dangling'), (0, b'gone')),
            orphan=True, root_nlink=7)
        image.write_bytes(data)
        result = extract_sysv(image, self.root / 'audit')
        self.assertTrue(result['success'], result)
        integrity = result['integrity']
        self.assertFalse(integrity['ok'])
        self.assertGreaterEqual(integrity['dangling_entries'], 1)
        self.assertGreaterEqual(integrity['link_mismatches'], 1)
        self.assertIn(5, integrity['orphan_inodes'])
        self.assertTrue(any('dangling' in issue for issue in integrity['issues']))
        self.assertTrue(any('orphan' in issue for issue in integrity['issues']))
        self.assertEqual(
            [entry['name'] for entry in integrity['deleted_names']], ['gone'])

    def test_dump_tape_flat_and_simh_tap_detection_and_extraction(self):
        from worker.arcworker.tools.filesystems import signature_candidates
        from worker.arcworker.tools.sysv import extract_sysv, sniff_sysv_dump
        block_size, records = make_dump_records()
        variants = {
            'flat': (b''.join(records), 'flat', '2.9BSD dump tape'),
            'tap': (wrap_simh_tap(records, block_size), 'simh-tap',
                    '2.9BSD dump tape (SIMH .tap)'),
        }
        for name, (payload, container, label) in variants.items():
            with self.subTest(name=name):
                image = self.root / f'dump-{name}.tape'
                image.write_bytes(payload)
                info = sniff_sysv_dump(image)
                self.assertIsNotNone(info)
                self.assertEqual(info['container'], container)
                self.assertEqual(info['block_size'], block_size)
                self.assertEqual(info['byteorder'], 'pdp11')
                candidates, probes = signature_candidates(image)
                self.assertEqual([c.filesystems for c in candidates], [('sysv',)])
                self.assertEqual(candidates[0].probe, 'sysv_dump')
                self.assertEqual(candidates[0].container_format, label)
                self.assertIn({'probe': 'sysv_dump', 'status': 'match'}, probes)
                output = self.root / f'out-{name}'
                result = extract_sysv(image, output)
                self.assertTrue(result['success'], result)
                self.assertEqual(result['dump']['container'], container)
                self.assertEqual((output / 'file').read_bytes(), b'hello')
                records_by_path = {row['path']: row for row in result['files']}
                self.assertEqual(
                    records_by_path['file']['unix_metadata']['uid'], 1000)
                self.assertEqual(
                    records_by_path['file']['unix_metadata']['gid'], 100)
                self.assertEqual(
                    records_by_path['file']['unix_metadata']['inode'], 3)
                # Device node metadata comes from the embedded dinode.
                self.assertEqual(records_by_path['dev']['entry_type'], 'character')
                self.assertEqual(
                    records_by_path['dev']['unix_metadata']['device_major'], 2)
                self.assertEqual(
                    records_by_path['dev']['unix_metadata']['device_minor'], 2)
                self.assertFalse((output / 'dev').exists())

    def test_dump_tape_indirect_continuation_records(self):
        from worker.arcworker.tools.sysv import extract_sysv
        block_size = 1024
        byteorder = 'pdp11'
        root_dinode = make_dinode(byteorder, 0o40755, 2, 0, 0, 3 * 16, (4,))
        file_dinode = make_dinode(
            byteorder, 0o100644, 1, 1000, 100, 5 * block_size,
            (5, 6, 7, 8, 9))
        root_block = bytearray(block_size)
        put16(root_block, 0, 2, byteorder)
        root_block[2:16] = b'.'.ljust(14, b'\0')
        put16(root_block, 16, 2, byteorder)
        root_block[18:32] = b'..'.ljust(14, b'\0')
        put16(root_block, 32, 3, byteorder)
        root_block[34:48] = b'multi'.ljust(14, b'\0')
        records = [
            dump_header(block_size, byteorder, 1, inum=3, count=0),
            dump_header(block_size, byteorder, 6, count=1),
            bytes(block_size),
            dump_header(block_size, byteorder, 3, count=1),
            bytes(block_size),
            dump_header(block_size, byteorder, 2, inum=2,
                        dinode=root_dinode, count=4,
                        flags=(True, False, False, False)),
            bytes(root_block),
            dump_header(block_size, byteorder, 2, inum=3,
                        dinode=file_dinode, count=4,
                        flags=(True, True, True, True)),
            b'A' * block_size,
            b'B' * block_size,
            b'C' * block_size,
            b'D' * block_size,
            dump_header(block_size, byteorder, 4, inum=3, count=256,
                        flags=(True,)),
            b'E' * block_size,
            dump_header(block_size, byteorder, 5, inum=3, count=0),
        ]
        image = self.root / 'dump-multi.tape'
        image.write_bytes(b''.join(records))
        result = extract_sysv(image, self.root / 'out-multi')
        self.assertTrue(result['success'], result)
        expected = b''.join(bytes([65 + index]) * block_size for index in range(5))
        self.assertEqual((self.root / 'out-multi' / 'multi').read_bytes(), expected)

    def test_dump_tape_rejects_huge_sparse_inode_size(self):
        from worker.arcworker.tools.sysv import extract_sysv
        block_size = 1024
        byteorder = 'pdp11'
        huge_size = 100 * 1024 * 1024
        root_dinode = make_dinode(byteorder, 0o40755, 2, 0, 0, 4 * 16, (4,))
        file_dinode = make_dinode(
            byteorder, 0o100644, 1, 1000, 100, huge_size, ())
        small_dinode = make_dinode(byteorder, 0o100644, 1, 1000, 100, 2, (5,))
        root_block = bytearray(block_size)
        put16(root_block, 0, 2, byteorder)
        root_block[2:16] = b'.'.ljust(14, b'\0')
        put16(root_block, 16, 2, byteorder)
        root_block[18:32] = b'..'.ljust(14, b'\0')
        put16(root_block, 32, 3, byteorder)
        root_block[34:48] = b'huge'.ljust(14, b'\0')
        put16(root_block, 48, 5, byteorder)
        root_block[50:64] = b'small'.ljust(14, b'\0')
        records = [
            dump_header(block_size, byteorder, 1, inum=5, count=0),
            dump_header(block_size, byteorder, 6, count=1),
            bytes(block_size),
            dump_header(block_size, byteorder, 3, count=1),
            bytes(block_size),
            dump_header(block_size, byteorder, 2, inum=2,
                        dinode=root_dinode, count=4,
                        flags=(True, False, False, False)),
            bytes(root_block),
            dump_header(block_size, byteorder, 2, inum=3,
                        dinode=file_dinode, count=4,
                        flags=(False, False, False, False)),
            dump_header(block_size, byteorder, 2, inum=5,
                        dinode=small_dinode, count=4,
                        flags=(True, False, False, False)),
            b'ok' + bytes(block_size - 2),
            dump_header(block_size, byteorder, 5, inum=5, count=0),
        ]
        image = self.root / 'dump-huge.tape'
        image.write_bytes(b''.join(records))
        strict_out = self.root / 'out-huge-strict'
        strict = extract_sysv(image, strict_out, salvage=False)
        self.assertFalse(strict['success'])
        self.assertIn('size exceeds filesystem extent', strict['error'])
        self.assertFalse(strict_out.exists())

        salvage_out = self.root / 'out-huge-salvage'
        salvaged = extract_sysv(image, salvage_out)
        self.assertTrue(salvaged['success'], salvaged)
        self.assertEqual((salvage_out / 'small').read_bytes(), b'ok')
        self.assertFalse((salvage_out / 'huge').exists())
        self.assertFalse((salvage_out / 'lost+found' / 'huge').exists())

    def test_dump_tape_enforces_cumulative_logical_size_budget(self):
        from worker.arcworker.tools.sysv import extract_sysv
        block_size = 1024
        byteorder = 'pdp11'
        root_entries = [
            (2, b'.'), (2, b'..'), (3, b'big1'), (4, b'big2'), (5, b'big3'),
        ]
        root_dinode = make_dinode(
            byteorder, 0o40755, 2, 0, 0, len(root_entries) * 16, (4,))
        root_block = bytearray(block_size)
        for index, (number, name) in enumerate(root_entries):
            offset = index * 16
            put16(root_block, offset, number, byteorder)
            root_block[offset + 2:offset + 16] = name.ljust(14, b'\0')
        records = [
            dump_header(block_size, byteorder, 1, inum=5, count=0),
            dump_header(block_size, byteorder, 6, count=1),
            bytes(block_size),
            dump_header(block_size, byteorder, 3, count=1),
            bytes(block_size),
            dump_header(block_size, byteorder, 2, inum=2,
                        dinode=root_dinode, count=4,
                        flags=(True, False, False, False)),
            bytes(root_block),
        ]
        for number in (3, 4, 5):
            dinode = make_dinode(byteorder, 0o100644, 1, 1000, 100, 2000, ())
            records.append(dump_header(
                block_size, byteorder, 2, inum=number, dinode=dinode,
                count=4, flags=(False, False, False, False)))
        records.append(dump_header(block_size, byteorder, 5, inum=5, count=0))
        image = self.root / 'dump-budget.tape'
        image.write_bytes(b''.join(records))
        with patch('worker.arcworker.tools.sysv.DUMP_MIN_FILESYSTEM_BYTES', 4096):
            strict_out = self.root / 'out-budget-strict'
            strict = extract_sysv(image, strict_out, salvage=False)
            self.assertFalse(strict['success'])
            self.assertIn('logical content', strict['error'])
            self.assertFalse(strict_out.exists())

            salvage_out = self.root / 'out-budget-salvage'
            salvaged = extract_sysv(image, salvage_out)
            self.assertTrue(salvaged['success'], salvaged)
            self.assertEqual((salvage_out / 'big1').stat().st_size, 2000)
            self.assertEqual((salvage_out / 'big2').stat().st_size, 2000)
            self.assertFalse((salvage_out / 'big3').exists())

    def test_dump_tape_device_metadata_and_bad_checksum_rejected(self):
        from worker.arcworker.tools.filesystems import signature_candidates
        from worker.arcworker.tools.sysv import extract_sysv, sniff_sysv_dump
        block_size, records = make_dump_records()
        image = self.root / 'dump-bad.tape'
        payload = bytearray(b''.join(records))
        payload[20:22] = b'\x00\x00'  # break first header checksum
        image.write_bytes(bytes(payload))
        self.assertIsNone(sniff_sysv_dump(image))
        self.assertEqual(signature_candidates(image)[0], [])

        # Valid dump: check the special file is represented as metadata only.
        image.write_bytes(b''.join(records))
        result = extract_sysv(image, self.root / 'out-dev')
        self.assertTrue(result['success'], result)
        # Device nodes are not linked into the directory tree in this fixture,
        # so verify the parsed inode directly via the volume loader.
        from worker.arcworker.tools.sysv import _load_dump_volume
        with image.open('rb') as stream, tempfile.TemporaryFile() as scratch:
            volume = _load_dump_volume(stream, sniff_sysv_dump(image), scratch)
            self.assertEqual(stat.S_IFMT(volume.inode(4)['mode']), stat.S_IFCHR)
            self.assertEqual(volume.inode(4)['ptrs'][0], 0x0202)


if __name__ == '__main__':
    unittest.main()
