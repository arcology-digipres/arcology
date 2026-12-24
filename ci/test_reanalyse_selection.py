"""Regression tests for source-format and recorded-font reanalysis selection."""

import os
import sys
import unittest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'ci-reanalyse-impression-test-secret')
os.environ.setdefault('WORKER_API_KEY', 'ci-test-worker-key')


class TestReanalyseSelection(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from myapp.app import create_app
        from myapp.extensions import db as _db
        cls.app = create_app()
        cls.app.config['TESTING'] = True
        cls.db = _db
        with cls.app.app_context():
            _db.create_all()

    def setUp(self):
        self.ctx = self.app.app_context()
        self.ctx.push()
        self._clear()
        from arcology_shared.enums import ArtefactType
        from myapp.database import (
            Artefact,
            ExtractedFile,
            FilesystemType,
            Item,
            Partition,
        )
        self.item = Item(name='Impression containers')
        self.db.session.add(self.item)
        self.db.session.flush()

        def add_artefact(label, files, parent=None):
            art = Artefact(
                item_id=self.item.id,
                label=label,
                parent_artefact_id=parent.id if parent else None,
                artefact_type=ArtefactType.ZIP,
                original_filename=f'{label}.zip',
                storage_path=f'uploads/{label}.zip',
            )
            self.db.session.add(art)
            self.db.session.flush()
            part = Partition(
                artefact_id=art.id, partition_index=0,
                filesystem=FilesystemType.ARCHIVE,
            )
            self.db.session.add(part)
            self.db.session.flush()
            for filename, filetype in files:
                self.db.session.add(ExtractedFile(
                    partition_id=part.id,
                    path=filename,
                    filename=filename,
                    risc_os_filetype=filetype,
                    is_directory=False,
                ))
            return art

        self.matches = {
            add_artefact('by-filetype-bc5', [('DOCUMENT', 'bc5'), ('ReadMe', 'fff')]),
            add_artefact('by-filetype-d87', [('!DocData', 'd87')]),
            add_artefact('by-comma-suffix', [('Report,BC5', None)]),
            add_artefact('by-extension', [('Manual.IMP', None)]),
            add_artefact('by-header', [('!DOCDATA', None)]),
        }
        self.nested_root = add_artefact('nested-root', [])
        middle = add_artefact('derived-middle', [], self.nested_root)
        self.nested_doc = add_artefact(
            'derived-doc', [('Book', 'bc5'), ('Second.imp', None)], middle,
        )
        self.matches.add(self.nested_root)
        directory_holder = add_artefact('directory-holder', [('Folder.IMP', None)])
        directory = ExtractedFile.query.join(Partition).filter(
            Partition.artefact_id == directory_holder.id,
        ).one()
        directory.is_directory = True
        symlink_holder = add_artefact('symlink-holder', [('!DocData', 'd87')])
        symlink = ExtractedFile.query.join(Partition).filter(
            Partition.artefact_id == symlink_holder.id,
        ).one()
        symlink.entry_type = 'symlink'
        self.word = add_artefact('word', [('Report.DOCX', None)])
        self.rtf = add_artefact('rtf', [('Report.RTF', None)])
        self.techwriter = add_artefact('techwriter', [('Report', 'd01'), ('Letter', 'd01')])
        self.techwriter_filename = add_artefact('techwriter-filename', [('Report.D01', None)])
        add_artefact('techwriter-template', [('Template', 'd00')])
        self.onewp = add_artefact('onewp', [('Report', 'af8')])
        self.onewp_filename = add_artefact('onewp-filename', [('Report,AF8', None)])
        add_artefact('onewp-companions', [('Driver', 'd0b'), ('Dictionary', 'd0c')])
        self.onewp_upload = Artefact(
            item_id=self.item.id, label='onewp-upload', artefact_type=ArtefactType.UNKNOWN,
            original_filename='Report.AF8', storage_path='uploads/Report.AF8',
        )
        self.db.session.add(self.onewp_upload)
        self.draw = add_artefact('draw-only', [('Story,aff', 'aff'), ('Wrong.IMP', 'aff')])
        self.non_matches = {
            directory_holder,
            symlink_holder,
            add_artefact('extensionless-dotfile', [('..imp', None)]),
            self.draw,
            add_artefact('stories-companion', [('Story,D88', 'd88')]),
        }
        # A direct artefact with no extracted files must not match.
        self.direct = Artefact(
            item_id=self.item.id,
            label='direct',
            artefact_type=ArtefactType.RAW_SECTOR,
            original_filename='disc.img',
            storage_path='uploads/disc.img',
        )
        self.db.session.add(self.direct)
        self.db.session.commit()

    def tearDown(self):
        self.db.session.rollback()
        self._clear()
        self.ctx.pop()

    def _clear(self):
        from myapp.database import (
            Analysis,
            Artefact,
            DocumentFont,
            ExtractedFile,
            Item,
            Partition,
        )
        Analysis.query.delete()
        DocumentFont.query.delete()
        ExtractedFile.query.delete()
        Partition.query.delete()
        Artefact.query.delete()
        Item.query.delete()
        self.db.session.commit()

    def test_techwriter_dry_run_matches_document_files(self):
        runner = self.app.test_cli_runner()
        from myapp.cli.reanalyse import reanalyse

        result = runner.invoke(reanalyse, ['--contains-format', 'techwriter', '--dry-run'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(self.techwriter.uuid, result.output)
        self.assertIn(self.techwriter_filename.uuid, result.output)
        self.assertNotIn('techwriter-template', result.output)

    def test_onewp_dry_run_matches_documents_and_existing_uploads(self):
        from myapp.cli.reanalyse import reanalyse

        result = self.app.test_cli_runner().invoke(reanalyse, ['--contains-format', '1wp', '--dry-run'])
        self.assertEqual(result.exit_code, 0, result.output)
        for artefact in (self.onewp, self.onewp_filename, self.onewp_upload):
            self.assertIn(artefact.uuid, result.output)
        self.assertNotIn('onewp-companions', result.output)

    def test_selection_by_extracted_file_metadata(self):
        from arcology_shared.enums import ArtefactType
        from myapp.cli._selection import build_artefact_query

        found = set(build_artefact_query(
            contains_format=ArtefactType.ACORN_IMPRESSION, root_only=True).all())
        self.assertEqual(found, self.matches)
        self.assertFalse(found & self.non_matches)
        self.assertNotIn(self.direct, found)

    def test_cli_dry_run_and_queue(self):
        from arcology_shared.enums import AnalysisType
        from myapp.database import Analysis
        from myapp.services.artefact_lifecycle import reanalysis_reset_marker

        runner = self.app.test_cli_runner()
        result = runner.invoke(args=[
            'reanalyse', '--contains-format', 'impression', '--dry-run'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('Found 6 artefact(s) to reanalyse', result.output)
        for label in ('by-filetype-bc5', 'by-filetype-d87',
                      'by-comma-suffix', 'by-extension', 'by-header', 'nested-root'):
            self.assertIn(label, result.output)
        self.assertNotIn('derived-doc', result.output)
        self.assertNotIn('draw-only', result.output)
        self.assertNotIn('stories-companion', result.output)
        self.assertEqual(Analysis.query.count(), 0)

        result = runner.invoke(args=['reanalyse', '--contains-format', 'impression'])
        self.assertEqual(result.exit_code, 0, result.output)
        queued = Analysis.query.filter_by(analysis_type=AnalysisType.CLEANUP).all()
        self.assertEqual(len(queued), len(self.matches))
        queued_artefact_ids = {analysis.artefact_id for analysis in queued}
        self.assertEqual(queued_artefact_ids, {art.id for art in self.matches})
        self.assertTrue(all(reanalysis_reset_marker(a) is not None for a in queued))

    def test_other_formats_and_recorded_fonts(self):
        from myapp.database import DocumentFont

        self.db.session.add_all([
            DocumentFont(artefact_id=self.nested_doc.id, file_path='Book',
                         font_name='Homerton.Bold', family='Homerton'),
            DocumentFont(artefact_id=self.nested_doc.id, file_path='Second.imp',
                         font_name='Homerton.Medium', family='Homerton'),
            DocumentFont(artefact_id=self.draw.id, file_path='Story,aff',
                         font_name='Homerton.Bold', family='Homerton'),
        ])
        self.db.session.commit()
        runner = self.app.test_cli_runner()
        for name, art in [('DrawFile', self.draw), ('RTF', self.rtf), ('word', self.word)]:
            result = runner.invoke(args=['reanalyse', '--contains-format', name, '--dry-run'])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn('Found 1 artefact(s)', result.output)
            self.assertIn(art.uuid, result.output)

        result = runner.invoke(args=['reanalyse', '--uses-font', 'hOMERTON', '--dry-run'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('Found 2 artefact(s)', result.output)
        self.assertIn(self.nested_root.uuid, result.output)
        self.assertIn(self.draw.uuid, result.output)
        result = runner.invoke(args=[
            'reanalyse', '--uses-font', 'Homerton.Bold',
            '--contains-format', 'impression', '--dry-run',
        ])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('Found 1 artefact(s)', result.output)
        self.assertIn(self.nested_root.uuid, result.output)

    def test_font_selector_casefolds_unicode(self):
        from myapp.database import DocumentFont

        self.db.session.add(DocumentFont(
            artefact_id=self.draw.id, font_name='Élan.Bold', family='Élan',
        ))
        self.db.session.commit()
        result = self.app.test_cli_runner().invoke(args=[
            'reanalyse', '--uses-font', 'éLAN', '--dry-run',
        ])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(self.draw.uuid, result.output)

    def test_unknown_upload_is_reclassified_only_when_reset_runs(self):
        from arcology_shared.enums import AnalysisType, ArtefactType
        from myapp.database import Analysis, Artefact
        from myapp.services.artefact_lifecycle import apply_deferred_reanalysis_reset

        upload = Artefact(
            item_id=self.item.id, label='older-upload', original_filename='Manual.IMP',
            storage_path='uploads/older-upload', artefact_type=ArtefactType.UNKNOWN,
        )
        runner = self.app.test_cli_runner()
        self.db.session.add(upload)
        self.db.session.commit()
        result = runner.invoke(args=['reanalyse', '--contains-format', 'impression'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(upload.artefact_type, ArtefactType.UNKNOWN)
        [trigger] = Analysis.query.filter_by(artefact_id=upload.id).all()
        apply_deferred_reanalysis_reset(trigger)
        self.assertEqual(upload.artefact_type, ArtefactType.ACORN_IMPRESSION)
        self.assertEqual(Analysis.query.filter_by(
            artefact_id=upload.id, analysis_type=AnalysisType.FORMAT_CONVERT,
        ).count(), 1)


if __name__ == '__main__':
    unittest.main()

# vim: ts=4 sw=4 et
