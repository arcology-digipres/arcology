"""CPIO archive detection/extraction, Unix compress wrappers and slice routing."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from arcology_shared.archive_formats import ArchiveType, get_archive_by_extension
from worker.arcworker.tools.cpio_extract import CPIOError, extract_cpio, sniff_cpio
from worker.arcworker.tools.filesystems import (
    EvidenceLevel,
    identify_filesystem,
    signature_candidates,
)


def _old_ascii_entry(name, mode, data=b'', ino=1, mtime=123456, *, dev=0, nlink=1):
    name_bytes = name.encode() + b'\0'
    header = (
        f'{0o070707:06o}{dev:06o}{ino:06o}{mode:06o}{0:06o}{0:06o}'
        f'{nlink:06o}{0:06o}{mtime:011o}{len(name_bytes):06o}{len(data):011o}'
    ).encode()
    return header + name_bytes + data


def _newc_entry(name, mode, data=b'', ino=1, mtime=123456):
    name_bytes = name.encode() + b'\0'
    fields = (
        ino, mode, 0, 0, 1, mtime, len(data), 0, 0, 0, 0, len(name_bytes), 0,
    )
    header = b'070701' + b''.join(f'{value:08x}'.encode() for value in fields)
    result = bytearray(header + name_bytes)
    while len(result) % 4:
        result.append(0)
    result.extend(data)
    while len(result) % 4:
        result.append(0)
    return bytes(result)


def _binary_entry(name, mode, data=b'', ino=1, mtime=123456, byteorder='big'):
    name_bytes = name.encode() + b'\0'

    def word(value):
        return value.to_bytes(2, byteorder)

    def longword(value):
        return word((value >> 16) & 0xffff) + word(value & 0xffff)

    magic = 0o070707.to_bytes(2, byteorder)
    header = (
        magic + word(0) + word(ino) + word(mode) + word(0) + word(0)
        + word(1) + word(0) + longword(mtime) + word(len(name_bytes))
        + longword(len(data))
    )
    result = bytearray(header + name_bytes)
    if len(result) % 2:
        result.append(0)
    result.extend(data)
    if len(result) % 2:
        result.append(0)
    return bytes(result)


def _archive(entry_builder, trailer_builder, symlink=False):
    builder = entry_builder
    payload = builder('dir', 0o040755, b'', 1)
    payload += builder('dir/file.txt', 0o100644, b'hello world', 2)
    if symlink:
        payload += builder('dir/link', 0o120777, b'', 3)
    payload += trailer_builder('TRAILER!!!', 0, b'', 0)
    return payload


def _compress_lzw(data: bytes, maxbits: int = 12, block_mode: bool = True) -> bytes:
    """Small Unix-compress-compatible LZW encoder (used for test fixtures)."""
    table = {bytes([index]): index for index in range(256)}
    free_ent = 257 if block_mode else 256
    nbits = 9
    maxcode = 1 << nbits
    bitbuf = 0
    bitcount = 0
    out = bytearray()

    def emit(code, width):
        nonlocal bitbuf, bitcount
        bitbuf |= code << bitcount
        bitcount += width
        while bitcount >= 8:
            out.append(bitbuf & 0xff)
            bitbuf >>= 8
            bitcount -= 8

    def widen():
        nonlocal nbits, maxcode
        if free_ent > maxcode and nbits < maxbits:
            nbits += 1
            maxcode = 1 << nbits

    word = b''
    for byte in data:
        candidate = bytes([byte])
        combined = word + candidate
        if combined in table:
            word = combined
        else:
            widen()
            emit(table[word], nbits)
            if free_ent < (1 << maxbits):
                table[combined] = free_ent
                free_ent += 1
            word = candidate
    if word:
        widen()
        emit(table[word], nbits)
    if bitcount:
        out.append(bitbuf & 0xff)
    flags = maxbits | (0x80 if block_mode else 0)
    return b'\x1f\x9d' + bytes([flags]) + bytes(out)


class TestCpioExtraction(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def _write_and_extract(self, payload, name='archive.cpio', **kwargs):
        path = self.root / name
        path.write_bytes(payload)
        out = self.root / (name + '_out')
        skipped = extract_cpio(path, out, **kwargs) if kwargs else extract_cpio(path, out)
        return path, out, skipped

    def test_old_ascii_archive_and_trailing_padding(self):
        payload = _archive(_old_ascii_entry, _old_ascii_entry, symlink=True)
        path, out, skipped = self._write_and_extract(payload + bytes(4096))
        self.assertEqual(sniff_cpio(path), '.cpio')
        self.assertEqual(skipped, 1)
        self.assertEqual((out / 'dir/file.txt').read_bytes(), b'hello world')
        self.assertFalse((out / 'dir/link').exists())

    def test_new_ascii_and_binary_archives(self):
        for label, builder in (
            ('newc', _newc_entry),
            ('binary-big', lambda *a, **k: _binary_entry(*a, byteorder='big', **k)),
            ('binary-little', lambda *a, **k: _binary_entry(*a, byteorder='little', **k)),
        ):
            with self.subTest(fmt=label):
                path, out, _ = self._write_and_extract(
                    _archive(builder, builder), name=f'{label}.cpio')
                self.assertEqual(sniff_cpio(path), '.cpio')
                self.assertEqual((out / 'dir/file.txt').read_bytes(), b'hello world')

    def test_unix_compress_wrapped_archive(self):
        body = b'hello world' * 500  # exercises LZW code-width growth.
        raw = (_old_ascii_entry('dir', 0o040755, b'', 1)
               + _old_ascii_entry('dir/file.txt', 0o100644, body, 2)
               + _old_ascii_entry('TRAILER!!!', 0, b'', 0))
        compressed = _compress_lzw(raw, maxbits=12) + bytes(4096)
        path, out, _ = self._write_and_extract(compressed, name='archive.cpio.Z')
        self.assertEqual(sniff_cpio(path), '.cpio.Z')
        self.assertEqual((out / 'dir/file.txt').read_bytes(), body)

    def test_hard_links_share_content_in_either_entry_order(self):
        payload = b'hardlink payload'
        for data_first in (False, True):
            with self.subTest(data_first=data_first):
                data_entry = _old_ascii_entry(
                    'linked/data', 0o100644, payload, ino=42, dev=2, nlink=2)
                zero_entry = _old_ascii_entry(
                    'linked/alias', 0o100644, b'', ino=42, dev=2, nlink=2)
                archive = (data_entry + zero_entry if data_first
                           else zero_entry + data_entry)
                archive += _old_ascii_entry('TRAILER!!!', 0, b'', 0)
                path, out, _ = self._write_and_extract(
                    archive, name=f'hardlink_{data_first}.cpio')
                self.assertEqual((out / 'linked/data').read_bytes(), payload)
                self.assertEqual((out / 'linked/alias').read_bytes(), payload)
                self.assertEqual((out / 'linked/data').stat().st_ino,
                                 (out / 'linked/alias').stat().st_ino)

        # A hard-link group with no data-bearing member still produces files.
        empty = _old_ascii_entry('empty/a', 0o100644, b'', ino=7, dev=2, nlink=2)
        empty += _old_ascii_entry('empty/b', 0o100644, b'', ino=7, dev=2, nlink=2)
        empty += _old_ascii_entry('TRAILER!!!', 0, b'', 0)
        path, out, _ = self._write_and_extract(empty, name='empty_links.cpio')
        self.assertEqual((out / 'empty/a').read_bytes(), b'')
        self.assertEqual((out / 'empty/b').read_bytes(), b'')

    def test_directory_payload_is_consumed(self):
        archive = _old_ascii_entry('dir', 0o040755, b'junk', 1)
        archive += _old_ascii_entry('dir/file', 0o100644, b'ok', 2)
        archive += _old_ascii_entry('TRAILER!!!', 0, b'', 0)
        path, out, _ = self._write_and_extract(archive, name='dir_data.cpio')
        self.assertTrue((out / 'dir').is_dir())
        self.assertEqual((out / 'dir/file').read_bytes(), b'ok')

    def test_binary_magic_alone_is_not_detected_as_cpio(self):
        fake = self.root / 'random.bin'
        fake.write_bytes(b'\x71\xc7' + bytes(120))
        self.assertIsNone(sniff_cpio(fake))
        candidates, _ = signature_candidates(fake)
        self.assertFalse(any(c.filesystems == ('archive',) for c in candidates))

        bad_ascii = self.root / 'not.cpio'
        bad_ascii.write_bytes(b'070707' + b'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx')
        self.assertIsNone(sniff_cpio(bad_ascii))

    def test_path_traversal_is_rejected_and_truncation_fails(self):
        bad = _old_ascii_entry('../escape', 0o100644, b'bad', 1)
        bad += _old_ascii_entry('TRAILER!!!', 0, b'', 0)
        path = self.root / 'bad.cpio'
        path.write_bytes(bad)
        with self.assertRaises(CPIOError):
            extract_cpio(path, self.root / 'bad_out')

        truncated = _old_ascii_entry('file', 0o100644, b'hello', 1)
        path.write_bytes(truncated)
        with self.assertRaises(CPIOError):
            extract_cpio(path, self.root / 'trunc_out')

    def test_archive_formats_and_sniff(self):
        from worker.arcworker.analyses.extraction import _sniff_archive_magic
        plain = _archive(_old_ascii_entry, _old_ascii_entry)
        compressed = _compress_lzw(plain)
        for label, data, expected_suffix in (
            ('plain', plain, '.cpio'),
            ('compressed', compressed, '.cpio.Z'),
        ):
            with self.subTest(kind=label):
                path = self.root / f'{label}.cpio'
                path.write_bytes(data)
                self.assertIs(_sniff_archive_magic(path), ArchiveType.CPIO)
                self.assertEqual(sniff_cpio(path), expected_suffix)
        self.assertIs(get_archive_by_extension('disk.cpio'), ArchiveType.CPIO)
        self.assertIs(get_archive_by_extension('disk.cpio.Z'), ArchiveType.CPIO)

    def test_archives_wrapper_extracts_through_script(self):
        from worker.arcworker.tools.archives import extract_cpio as archive_extract
        path = self.root / 'wrapped.cpio'
        path.write_bytes(_archive(_old_ascii_entry, _old_ascii_entry))
        out = self.root / 'wrapped_out'
        result = archive_extract(path, out)
        self.assertTrue(result['success'], result)
        self.assertEqual((out / 'dir/file.txt').read_bytes(), b'hello world')

    def test_cpio_slice_identification_and_download_suffix(self):
        from worker.arcworker.analyses.partition import (
            _identify_partition,
            _partition_download_filename,
        )
        from worker.arcworker.tools.filesystems import partition_type_metadata
        plain = self.root / 'plain.bin'
        plain.write_bytes(_archive(_old_ascii_entry, _old_ascii_entry) + bytes(512))
        candidates, outcomes = signature_candidates(plain)
        cpio = [candidate for candidate in candidates if candidate.filesystems == ('archive',)]
        self.assertEqual(len(cpio), 1)
        self.assertEqual(cpio[0].level, EvidenceLevel.SIGNATURE)
        self.assertEqual(cpio[0].container_format, 'CPIO Archive')
        self.assertEqual(cpio[0].raw_container_suffix, '.cpio')
        decision = identify_filesystem(plain)
        self.assertEqual(decision.filesystem, 'archive')
        self.assertEqual(decision.backend, 'cpio')
        partition = {
            'index': 1, 'filesystem': 'unknown',
            'partition_type': partition_type_metadata(
                'unixpc', '1', source='vhb_partition_table'),
        }
        _identify_partition(partition, plain, '')
        self.assertEqual(partition['filesystem'], 'archive')
        self.assertEqual(partition['container_format'], 'CPIO Archive')
        self.assertEqual(partition['download_suffix'], '.cpio')
        self.assertEqual(_partition_download_filename('Disk Image', 1, '.cpio'),
                         'Disk_Image_partition_1.cpio')
        long_name = _partition_download_filename('very long label ' * 30, 12, '.cpio.Z')
        self.assertLessEqual(len(long_name), 255)
        self.assertTrue(long_name.endswith('_partition_12.cpio.Z'))

        compressed = self.root / 'compressed.bin'
        compressed.write_bytes(_compress_lzw(
            _archive(_old_ascii_entry, _old_ascii_entry)))
        candidates, _ = signature_candidates(compressed)
        cpio = [candidate for candidate in candidates if candidate.filesystems == ('archive',)]
        self.assertEqual(cpio[0].raw_container_suffix, '.cpio.Z')
        self.assertEqual(cpio[0].container_format, 'CPIO Archive (Unix compress)')

    def test_register_derived_artefact_preserves_cpio_download_name(self):
        from arcology_shared.enums import ArtefactType
        from worker.arcworker.api import ArcologyAPI
        src = self.root / 'slice.img'
        src.write_bytes(b'payload')
        api = ArcologyAPI('http://localhost', self.root / 'uploads', self.root / 'outputs')
        with patch.object(api, 'post', return_value={'artefact': {'uuid': 'x'}}) as post:
            api.register_derived_artefact(
                1, 'label', src, ArtefactType.RAW_SECTOR,
                auto_analyse=False, original_filename='disk_partition_1.cpio.Z',
            )
        payload = post.call_args.args[1]
        self.assertEqual(payload['original_filename'], 'disk_partition_1.cpio.Z')
        self.assertTrue(payload['blob_storage_path'].endswith('.Z'))


if __name__ == '__main__':
    unittest.main()
