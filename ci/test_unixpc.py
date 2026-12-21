"""AT&T UNIX PC VHB partitioning, track geometry and BBT handling."""

import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from worker.arcworker.tools.filesystems import (
    Identification,
    partition_type_metadata,
)
from worker.arcworker.tools.partition import (
    _detect_unixpc_partitions,
    detect_acorn_partitions,
    extract_unixpc_logical_slice,
)
from worker.arcworker.tools.sysv import DdrescueMap, translate_unixpc_ddrescue_map

MAGIC = bytes.fromhex('55515651')


def make_vhb(*, cyls=40, heads=2, psectrk=8, starts=None, old_parts=None,
             name='Floppy', flags=None, sector_size=512, bbt=None,
             image_size=None, extra_bytes=None):
    """Build a synthetic UNIX PC VHB and physical image."""
    header = bytearray(1024)
    header[:4] = MAGIC
    header[8:14] = name.encode()[:6].ljust(6, b'\0')
    pseccyl = psectrk * heads
    struct.pack_into('>HHHH', header, 14, cyls, heads, psectrk, pseccyl)
    if flags is None:
        flags = 0x08  # NEWPARTTAB
    header[22] = flags
    header[23] = 0
    struct.pack_into('>H', header, 24, sector_size)
    if old_parts is not None:
        for index, (strk, nsecs) in enumerate(old_parts[:16]):
            struct.pack_into('>HH', header, 0x1a + index * 4, strk, nsecs)
    else:
        starts = list(starts or [0, 1])
        starts = (starts + [0] * 16)[:16]
        struct.pack_into('>16I', header, 0x1a, *starts)
    bbt_block = None
    if bbt is not None:
        struct.pack_into('>IH', header, 0x5a + 6, 1, 1)  # resmap[1]: block 1, len 1
        bbt_block = bytearray(1024)
        for index, (cyl, badblk, altblk) in enumerate(bbt, 1):
            struct.pack_into('>HHHH', bbt_block, index * 8, cyl, badblk, altblk, 0)
        rest = sum(struct.unpack_from('>I', bbt_block, 4 * index)[0]
                   for index in range(1, 256)) & 0xffffffff
        struct.pack_into('>I', bbt_block, 0, (0xffffffff - rest) & 0xffffffff)
    # Checksum: sum of all 256 BE words is 0xffffffff.
    struct.pack_into('>I', header, 4, 0)
    total = sum(struct.unpack_from('>I', header, index * 4)[0]
                for index in range(256)) & 0xffffffff
    struct.pack_into('>I', header, 4, (0xffffffff - total) & 0xffffffff)
    track_bytes = psectrk * sector_size
    if image_size is None:
        image_size = cyls * heads * track_bytes
    image = bytearray(image_size)
    image[:1024] = header
    if bbt_block is not None and image_size >= 2048:
        # Logical block 1 of slice 0 is at physical offset 1024 on track 0.
        image[1024:2048] = bbt_block
    if extra_bytes:
        for offset, payload in extra_bytes:
            if offset < len(image):
                image[offset:offset + len(payload)] = payload
    return image


class TestUnixPcVhb(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'disc.img'

    def test_even_floppy_layout_skips_reserved_slice_zero(self):
        self.path.write_bytes(make_vhb(cyls=40, heads=2, psectrk=8, starts=[0, 1]))
        result = detect_acorn_partitions(self.path)
        self.assertTrue(result['detected'])
        self.assertEqual(result['scheme'], 'unixpc')
        self.assertEqual(result['sector_size'], 512)
        self.assertEqual(result['warnings'], [])
        self.assertEqual(len(result['partitions']), 1)
        part = result['partitions'][0]
        self.assertEqual(part['index'], 1)
        self.assertEqual(part['start_byte'], 1 * 8 * 512)
        self.assertEqual(part['size_bytes'], 79 * 8 * 512)
        self.assertEqual(part['logical_size_bytes'], 79 * 8 * 512)
        geom = part['vhb_geometry']
        self.assertEqual(geom['usable_sectors_per_track'], 8)
        self.assertEqual(geom['start_track'], 1)
        self.assertEqual(geom['end_track'], 80)
        self.assertEqual(part['partition_type']['scheme'], 'unixpc')
        self.assertEqual(part['partition_type']['description'], 'UNIX PC slice 1')
        self.assertEqual(result['config']['partition_table_style'], 'new')

    def test_old_style_partition_table(self):
        # 5 logical 1024-byte blocks per track at 10 sectors/track, 2 heads.
        self.path.write_bytes(make_vhb(
            cyls=40, heads=2, psectrk=10, flags=0x00,
            old_parts=[(0, 0), (1, 10)],
        ))
        result = _detect_unixpc_partitions(self.path)
        self.assertTrue(result['detected'])
        self.assertEqual(result['config']['partition_table_style'], 'old')
        part = result['partitions'][0]
        self.assertEqual(part['index'], 1)
        self.assertEqual(part['start_byte'], 1 * 10 * 512)
        self.assertEqual(part['size_bytes'], 2 * 10 * 512)
        self.assertEqual(part['logical_size_bytes'], 10 * 1024)
        self.assertEqual(part['vhb_geometry']['tracks'], 2)

    def test_odd_hard_disk_geometry_and_bbt(self):
        # 4 cylinders, 2 heads, 5 physical sectors/track -> 4 usable/track.
        # Slice 1 starts at track 1; slice 2 at track 5.
        self.path.write_bytes(make_vhb(
            cyls=4, heads=2, psectrk=5, starts=[0, 1, 5],
            name='WINCHE',
            bbt=[(0, 1 * 5 + 2, 7)],
        ))
        result = _detect_unixpc_partitions(self.path)
        self.assertEqual(result['warnings'], [])
        self.assertEqual([p['index'] for p in result['partitions']], [1, 2])
        first, second = result['partitions']
        track_bytes = 5 * 512
        self.assertEqual(first['start_byte'], 1 * track_bytes)
        self.assertEqual(first['size_bytes'], 4 * track_bytes)
        self.assertEqual(first['logical_size_bytes'], 4 * 4 * 512)
        self.assertEqual(first['vhb_geometry']['usable_sectors_per_track'], 4)
        self.assertEqual(second['start_byte'], 5 * track_bytes)
        self.assertEqual(second['logical_size_bytes'], 3 * 4 * 512)
        bbt = result['config']['bad_block_table']
        self.assertTrue(bbt['valid'])
        self.assertEqual(bbt['count'], 1)
        self.assertEqual(bbt['entries'][0], {
            'cylinder': 0, 'bad_sector': 7, 'alternate_track': 7, 'next_index': 0,
        })

    def test_invalid_checksum_truncated_and_out_of_image(self):
        image = make_vhb(starts=[0, 1])
        image[7] ^= 0xff
        self.path.write_bytes(image)
        result = _detect_unixpc_partitions(self.path)
        self.assertTrue(result['detected'])
        self.assertFalse(result['config']['checksum_valid'])
        self.assertEqual(result['partitions'], [])
        self.assertTrue(any('checksum' in warning for warning in result['warnings']))

        self.path.write_bytes(make_vhb(starts=[0, 1])[:100])
        result = _detect_unixpc_partitions(self.path)
        self.assertTrue(result['detected'])
        self.assertEqual(result['partitions'], [])
        self.assertTrue(any('truncated' in warning for warning in result['warnings']))

        # Slice extends beyond a truncated image: clipped with a warning.
        full = make_vhb(cyls=40, heads=2, psectrk=8, starts=[0, 1])
        self.path.write_bytes(full[:20000])
        result = _detect_unixpc_partitions(self.path)
        part = result['partitions'][0]
        self.assertEqual(part['start_byte'] + part['size_bytes'], 20000)
        self.assertIn('declared_size_bytes', part)
        self.assertTrue(any('truncated' in warning for warning in result['warnings']))

    def test_even_sector_bbt_is_ignored(self):
        self.path.write_bytes(make_vhb(
            cyls=40, heads=2, psectrk=8, starts=[0, 1],
            bbt=[(0, 2, 3)],
        ))
        result = _detect_unixpc_partitions(self.path)
        self.assertTrue(any('even-sector' in warning for warning in result['warnings']))
        self.assertEqual(result['config']['bad_block_table']['entries'], [])

    def test_logical_view_skips_spare_and_substitutes_bbt_alternate(self):
        # 4 cylinders, 1 head, 5 physical sectors/track -> 4 usable sectors.
        # Slice 1 covers tracks 1..2; track 1 sector 2 is remapped to the
        # alternate (last) sector of track 3 (outside the slice).
        cyls, heads, psectrk = 4, 1, 5
        usable = 4
        sectorsz = 512
        track_bytes = psectrk * sectorsz
        image_size = cyls * heads * track_bytes
        image = bytearray(image_size)
        for track in range(cyls * heads):
            for sec in range(psectrk):
                fill = ((track << 4) | sec) & 0xff
                offset = track * track_bytes + sec * sectorsz
                image[offset:offset + sectorsz] = bytes([fill]) * sectorsz
        vhb_image = make_vhb(
            cyls=cyls, heads=heads, psectrk=psectrk, starts=[0, 1, 3],
            image_size=image_size,
            bbt=[(1, 0 * psectrk + 2, 3)],
        )
        image[:2048] = vhb_image[:2048]
        self.path.write_bytes(image)
        result = _detect_unixpc_partitions(self.path)
        part = result['partitions'][0]
        self.assertEqual(part['vhb_geometry']['start_track'], 1)
        self.assertEqual(part['vhb_geometry']['end_track'], 3)
        out = self.root / 'logical.img'
        extract_unixpc_logical_slice(
            self.path, out, part['vhb_geometry'],
            start_track=1, end_track=3,
            logical_size_bytes=part['logical_size_bytes'],
        )
        data = out.read_bytes()
        self.assertEqual(len(data), 2 * usable * sectorsz)
        sectors = [data[i * sectorsz:(i + 1) * sectorsz] for i in range(8)]
        # Track 1, sectors 0,1,2,3: sector 2 comes from track 3's spare.
        self.assertEqual(sectors[0], bytes([0x10]) * sectorsz)
        self.assertEqual(sectors[1], bytes([0x11]) * sectorsz)
        self.assertEqual(sectors[2], bytes([0x34]) * sectorsz)  # track3 spare
        self.assertEqual(sectors[3], bytes([0x13]) * sectorsz)
        self.assertEqual(sectors[4], bytes([0x20]) * sectorsz)
        self.assertEqual(sectors[5], bytes([0x21]) * sectorsz)

        # ddrescue map translation: damage to the alternate maps to the
        # logical sector; damage to the original bad sector and unused spares
        # is ignored; normal damage maps linearly.
        damage = DdrescueMap([
            (3 * track_bytes + 4 * sectorsz, 3 * track_bytes + 5 * sectorsz),
            (1 * track_bytes + 2 * sectorsz, 1 * track_bytes + 3 * sectorsz),
            (1 * track_bytes + 4 * sectorsz, 1 * track_bytes + 5 * sectorsz),
            (2 * track_bytes + 4 * sectorsz, 2 * track_bytes + 5 * sectorsz),
            (2 * track_bytes + 1 * sectorsz, 2 * track_bytes + 2 * sectorsz),
        ])
        translated = translate_unixpc_ddrescue_map(damage, part['vhb_geometry'])
        self.assertEqual(translated.bad_ranges, [
            (2 * sectorsz, 3 * sectorsz),
            (5 * sectorsz, 6 * sectorsz),
        ])

    def test_unknown_unixpc_partition_gets_raw_only_skip_reason(self):
        from worker.arcworker.analyses.partition import _identify_partition
        self.path.write_bytes(bytes(4096))
        partition = {
            'index': 1, 'start_byte': 0, 'size_bytes': 4096,
            'filesystem': 'unknown',
            'partition_type': partition_type_metadata(
                'unixpc', '1', source='vhb_partition_table'),
        }
        with patch('worker.arcworker.analyses.partition.identify_filesystem',
                   return_value=Identification('unknown', None, [])):
            _identify_partition(partition, self.path, '')
        self.assertIn('UNIX PC', partition['extraction_skip_reason'])


class TestUnixPcPipeline(unittest.TestCase):
    def test_cpio_slice_registers_cpio_download_name_and_geometry_hint(self):
        from ci.test_cpio import _archive, _old_ascii_entry
        from worker.arcworker.analyses import partition as handler

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image_path = root / 'floppy.img'
            cpio = _archive(_old_ascii_entry, _old_ascii_entry)
            image = make_vhb(cyls=40, heads=2, psectrk=10, starts=[0, 7])
            start = 7 * 10 * 512
            image[start:start + len(cpio)] = cpio
            image_path.write_bytes(image)
            worker = MagicMock()
            worker.get_input_path.return_value = image_path
            worker._decompression_info = None
            worker.api.register_derived_artefact.return_value = {
                'artefact': {'uuid': 'part1'},
            }
            with patch.object(handler, 'detect_format_file_cmd', return_value={}), \
                    patch.object(handler, 'is_region_uniform', return_value=(True, 0)), \
                    patch.object(handler, 'queue_extraction_or_protection_remove') as queue:
                handler.process_partition_detect(
                    worker, {'id': 1}, {'uuid': 'art', 'label': 'UNIX PC disk'}, root)
            register = worker.api.register_derived_artefact.call_args
            self.assertEqual(register.kwargs['original_filename'],
                             'UNIX_PC_disk_partition_1.cpio')
            self.assertEqual(queue.call_args.kwargs['container_format'], 'CPIO Archive')
            geometry = queue.call_args.kwargs['sysv_geometry']
            self.assertEqual(geometry['start_track'], 7)
            self.assertEqual(geometry['usable_sectors_per_track'], 10)
            self.assertEqual((root / 'partition_1.img').stat().st_size,
                             (80 - 7) * 10 * 512)
            details = json.loads(worker.complete_analysis.call_args.kwargs['details'])
            self.assertEqual(details['acorn_partitions']['scheme'], 'unixpc')
            self.assertEqual(details['partitions'][0]['download_suffix'], '.cpio')

    def test_odd_geometry_slice_carves_logical_view(self):
        from worker.arcworker.analyses import partition as handler

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image_path = root / 'hard.img'
            # 4 cyl * 2 heads * 5 sectors/track = 20480 bytes; slices 1..5.
            image = make_vhb(cyls=4, heads=2, psectrk=5, starts=[0, 1, 5])
            image_path.write_bytes(image)
            worker = MagicMock()
            worker.get_input_path.return_value = image_path
            worker._decompression_info = None
            worker.api.register_derived_artefact.return_value = {
                'artefact': {'uuid': 'part'},
            }
            with patch.object(handler, 'detect_format_file_cmd', return_value={}), \
                    patch.object(handler, 'is_region_uniform', return_value=(True, 0)), \
                    patch.object(handler, 'queue_extraction_or_protection_remove') as queue:
                handler.process_partition_detect(
                    worker, {'id': 1}, {'uuid': 'art', 'label': 'disk'}, root)
            # Slice 1 spans 4 tracks: logical = 4 tracks * 4 usable sectors.
            self.assertEqual((root / 'partition_1.img').stat().st_size,
                             4 * 4 * 512)
            self.assertEqual((root / 'partition_2.img').stat().st_size,
                             3 * 4 * 512)
            geometries = [call.kwargs['sysv_geometry'] for call in queue.call_args_list]
            self.assertTrue(all(g['usable_sectors_per_track'] == 4 for g in geometries))
            self.assertTrue(all(g['sectors_per_track'] == 5 for g in geometries))


class TestSysVLayouts(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'image'

    @staticmethod
    def make_fs(block_size=1024, byteorder='big', magic_off=0x1f8,
                type_off=0x1fc, stype=2, fsize=64, isize=4):
        total = fsize * block_size
        data = bytearray(total)

        def put(offset, value, size):
            data[offset:offset + size] = value.to_bytes(size, byteorder)

        sb = 0x200
        put(sb, isize, 2)
        put(sb + 2, fsize, 4)
        put(sb + magic_off, 0xfd187e20, 4)
        put(sb + type_off, stype, 4)
        inode_table = 2 * block_size

        def set_inode(number, mode, size, ptrs):
            offset = inode_table + (number - 1) * 64
            put(offset, mode, 2)
            put(offset + 2, 2, 2)
            put(offset + 8, size, 4)
            for index, pointer in enumerate(ptrs):
                put(offset + 12 + index * 3, pointer, 3)
            for index in range(3):
                put(offset + 0x34 + index * 4, 900000000 + index, 4)

        root_block = isize
        file_block = isize + 1
        set_inode(2, 0o40755, 3 * 16, (root_block,))
        set_inode(3, 0o100644, 5, (file_block,))

        def entry(index, ino, name):
            offset = root_block * block_size + index * 16
            put(offset, ino, 2)
            data[offset + 2:offset + 16] = name.encode().ljust(14, b'\0')

        entry(0, 2, '.')
        entry(1, 2, '..')
        entry(2, 3, 'file')
        data[file_block * block_size:file_block * block_size + 5] = b'hello'
        return bytes(data)

    def test_big_and_little_endian_unixpc_and_512_byte_blocks(self):
        from worker.arcworker.tools.filesystems import identify_filesystem
        from worker.arcworker.tools.sysv import extract_sysv
        cases = (
            (1024, 'big', 0x1f8, 0x1fc, 2, 64, 4),
            (1024, 'little', 0x1f8, 0x1fc, 2, 64, 4),
            (512, 'big', 0x1f0, 0x1f4, 1, 64, 8),
            (512, 'little', 0x1f8, 0x1fc, 1, 64, 8),
        )
        for index, (block_size, byteorder, magic_off, type_off, stype,
                    fsize, isize) in enumerate(cases):
            with self.subTest(block_size=block_size, byteorder=byteorder):
                image = self.root / f'image_{index}'
                image.write_bytes(self.make_fs(
                    block_size=block_size, byteorder=byteorder,
                    magic_off=magic_off, type_off=type_off, stype=stype,
                    fsize=fsize, isize=isize,
                ))
                decision = identify_filesystem(image)
                self.assertEqual(decision.filesystem, 'sysv')
                result = extract_sysv(image, self.root / f'out_{index}')
                self.assertTrue(result['success'], result)
                records = {row['path']: row for row in result['files']}
                self.assertEqual((self.root / f'out_{index}' / 'file').read_bytes(), b'hello')
                self.assertEqual(records['file']['size'], 5)
                self.assertEqual(result['layout']['block_size'], block_size)
                self.assertEqual(result['layout']['byteorder'], byteorder)


if __name__ == '__main__':
    unittest.main()
