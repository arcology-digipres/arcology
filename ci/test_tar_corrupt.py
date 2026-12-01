"""Regression tests for TAR extraction and Unix filesystem backups."""

import io
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from arcology_shared.content_categories import ContentCategory
from worker.arcworker.analyses import extraction
from worker.arcworker.tools.archives import extract_7z, extract_rar, extract_tar, extract_zip


class TestTarExtraction(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.out_dir = self.tmp / 'out'

    def tearDown(self):
        self._tmp.cleanup()

    def test_corrupt_tar_returns_failure_result(self):
        bad_tar = self.tmp / 'corrupt.tar'
        bad_tar.write_bytes(b'this is not a tar archive' * 40)

        result = extract_tar(bad_tar, self.out_dir)

        self.assertFalse(result['success'])
        self.assertEqual(result['tool'], 'tar')
        self.assertIn('TAR', result['error'])

    def test_truncated_tar_returns_failure_result(self):
        good_tar = self.tmp / 'good.tar'
        member = self.tmp / 'member.txt'
        member.write_text('hello')
        with tarfile.open(good_tar, 'w') as tf:
            tf.add(member, arcname='member.txt')

        truncated = self.tmp / 'truncated.tar'
        truncated.write_bytes(good_tar.read_bytes()[:100])

        result = extract_tar(truncated, self.out_dir)

        self.assertFalse(result['success'])
        self.assertEqual(result['tool'], 'tar')

    def test_truncated_gzip_footer_returns_failure_result(self):
        archive_path = self.tmp / 'truncated.tar.gz'
        with tarfile.open(archive_path, 'w:gz') as archive:
            archive.addfile(tarfile.TarInfo('file'))
        archive_path.write_bytes(archive_path.read_bytes()[:-4])

        result = extract_tar(archive_path, self.out_dir, 'tar_gz')
        self.assertFalse(result['success'])
        self.assertEqual(result['tool'], 'tar')

    def test_filesystem_backup_extracts_files_and_skips_unix_special_entries(self):
        archive_path = self.tmp / 'backup.tar.gz'
        payload = b'backup contents\n'
        with tarfile.open(archive_path, 'w:gz') as archive:
            for name, entry_type, target in (
                ('./', tarfile.DIRTYPE, ''),
                ('./bin', tarfile.SYMTYPE, '/usr/bin'),
                ('./relative-link', tarfile.SYMTYPE, '../outside'),
                ('./dev/null', tarfile.CHRTYPE, ''),
                ('./dev/pipe', tarfile.FIFOTYPE, ''),
                ('./usr/bin/alias', tarfile.LNKTYPE, './usr/bin/command'),
                ('./usr/bin/another-alias', tarfile.LNKTYPE, './usr/bin/alias'),
            ):
                entry = tarfile.TarInfo(name)
                entry.type = entry_type
                entry.linkname = target
                archive.addfile(entry)
            entry = tarfile.TarInfo('./usr/bin/command')
            entry.mode = 0o4755
            entry.mtime = 123456789
            entry.size = len(payload)
            archive.addfile(entry, io.BytesIO(payload))

        result = extract_tar(archive_path, self.out_dir, 'tar_gz')
        self.assertTrue(result['success'], result)
        self.assertEqual(result['file_count'], 3)
        command = self.out_dir / 'usr/bin/command'
        self.assertEqual(command.read_bytes(), payload)
        self.assertEqual(command.stat().st_mode & 0o7777, 0o755)
        self.assertEqual(command.stat().st_mtime, 123456789)
        for name in ('alias', 'another-alias'):
            self.assertTrue(command.samefile(command.with_name(name)))
        for name in ('bin', 'relative-link', 'dev/null', 'dev/pipe'):
            self.assertFalse(os.path.lexists(self.out_dir / name))

    def test_repeated_paths_replace_previous_members(self):
        archive_path = self.tmp / 'repeated.tar'
        with tarfile.open(archive_path, 'w') as archive:
            directory = tarfile.TarInfo('file')
            directory.type = tarfile.DIRTYPE
            archive.addfile(directory)
            archive.addfile(tarfile.TarInfo('file'))
            archive.addfile(tarfile.TarInfo('old-name'))
            alias = tarfile.TarInfo('alias')
            alias.type = tarfile.LNKTYPE
            alias.linkname = 'old-name'
            archive.addfile(alias)
            replacement = tarfile.TarInfo('old-name')
            replacement.type = tarfile.SYMTYPE
            replacement.linkname = 'file'
            archive.addfile(replacement)

        result = extract_tar(archive_path, self.out_dir)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['file_count'], 2)
        self.assertTrue((self.out_dir / 'file').is_file())
        self.assertTrue((self.out_dir / 'alias').is_file())
        self.assertFalse(os.path.lexists(self.out_dir / 'old-name'))

    def test_tar_analysis_registers_text_and_requests_conversion(self):
        archive_path = self.tmp / 'backup.tar'
        with tarfile.open(archive_path, 'w') as archive:
            for name, payload in (
                ('README', b'System notes\n'),
                ('src/conf.h', '/* café */\n'.encode()),
                ('object.o', b'printable header\n\x00binary'),
            ):
                member = tarfile.TarInfo(name)
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))

        worker = Mock()
        worker.get_input_path.return_value = archive_path
        worker._sniff_archive_magic.side_effect = extraction._sniff_archive_magic
        worker._relative_output_path.side_effect = lambda path: str(path.relative_to(self.out_dir))
        worker.api.register_file_listing.return_value = ({'uuid': 'partition'}, {})
        archive_type = extraction.ArchiveType.TAR
        with patch('worker.arcworker.config.OUTPUT_DIR', self.out_dir):
            extraction._extract_top_level_archive(
                worker, {'id': 1, 'uuid': 'analysis'}, {'uuid': 'artefact'},
                self.tmp, archive_type, extraction.get_archive_info(archive_type),
                extract_zip, extract_tar, extract_rar, extract_7z,
            )

        worker.fail_analysis.assert_not_called()
        worker.complete_analysis.assert_called_once()
        files = {f['path']: f for f in worker.api.register_file_listing.call_args.args[1]}
        for path in ('README', 'src/conf.h'):
            self.assertEqual(files[path]['unix_metadata'], {'text_encoding': 'utf-8'})
            self.assertNotIn('risc_os_filetype', files[path])
        self.assertNotIn('unix_metadata', files['object.o'])
        categories = worker.queue_partition_follow_ups.call_args.kwargs['categories']
        self.assertIn(ContentCategory.CONVERTIBLE, categories)

    def test_unsafe_member_and_hardlink_paths_fail(self):
        for name, link_target in (('../outside', None), ('alias', '../outside')):
            with self.subTest(name=name, link_target=link_target):
                archive_path = self.tmp / 'unsafe.tar'
                with tarfile.open(archive_path, 'w') as archive:
                    entry = tarfile.TarInfo(name)
                    if link_target:
                        entry.type = tarfile.LNKTYPE
                        entry.linkname = link_target
                    archive.addfile(entry)

                result = extract_tar(archive_path, self.out_dir)
                self.assertFalse(result['success'])
                self.assertIn('Unsafe path', result['error'])
                self.assertFalse((self.tmp / 'outside').exists())
                self.assertFalse((self.out_dir / 'alias').exists())


if __name__ == '__main__':
    unittest.main()

# vim: ts=4 sw=4 et
