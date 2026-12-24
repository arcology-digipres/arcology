"""The file list offers both the original 1WP file and a gated PDF export."""

import base64
import json
import os
import unittest
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from flask import url_for
from arcology_shared.enums import AnalysisStatus, AnalysisType, ArtefactType
from arcology_shared.onewp_pdf import render_download_pdf
from arcology_shared.storage import LocalStorage
from myapp import create_app, db
from myapp.database import (
    Analysis,
    Artefact,
    ExtractedFile,
    ExtractedFileRestriction,
    FilesystemType,
    Item,
    Partition,
    RestrictionType,
    User,
    UserArtefactBypass,
)

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'ci-onewp-download-test-secret-key')

_PDF = b'%PDF-1.7\nFixture PDF\n'
_DOC = (b'\x1f06601030305800\n\x1f9[....]011\n'
        b'Graphics test\n\x1f80003000021WP_pics.Testcard\nExpected text\n')
_PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jV34AAAAASUVORK5CYII=')


class TestOneWordPlusDownload(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = create_app()
        self.app.config.update(TESTING=True, PUBLIC_MODE=True, PUBLIC_DOWNLOADS=True)
        outputs = Path(temp.name) / 'outputs'
        self.app.config['OUTPUT_FOLDER'] = str(outputs)
        self.app.storage = LocalStorage(uploads_dir=Path(temp.name) / 'uploads', outputs_dir=outputs)
        ctx = self.app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.addCleanup(db.drop_all)
        self.client = self.app.test_client()
        renderer = patch('myapp.services.onewp_download.render_download_pdf', return_value=_PDF)
        self.render_pdf = renderer.start()
        self.addCleanup(renderer.stop)
        db.create_all()

        item = Item(name='Original release')
        db.session.add(item)
        db.session.flush()
        artefact = Artefact(item_id=item.id, label='Program disc', artefact_type=ArtefactType.RAW_SECTOR,
                            original_filename='Disc.adf', storage_path='Disc.adf')
        db.session.add(artefact)
        db.session.flush()
        partition = Partition(artefact_id=artefact.id, partition_index=0, filesystem=FilesystemType.UNKNOWN)
        db.session.add(partition)
        db.session.flush()
        document = ExtractedFile(partition_id=partition.id, filename='Printtest', path='1WP_docs/Printtest',
                                 risc_os_filetype='af8', file_size=len(_DOC))
        sprite = ExtractedFile(partition_id=partition.id, filename='Testcard', path='1WP_pics/Testcard',
                               risc_os_filetype='ff9')
        db.session.add_all([document, sprite])
        db.session.flush()
        self.artefact_id, self.partition_id = artefact.id, partition.id
        self.document_id, self.sprite_id = document.id, sprite.id

        layout = f'{item.uuid}/{artefact.uuid}'
        extraction = layout + '/extraction'
        self.extraction_dir = outputs / extraction
        sprite_output = layout + '/testcard.png'
        path = outputs / extraction / (document.path + ',af8')
        path.parent.mkdir(parents=True)
        path.write_bytes(_DOC)
        (outputs / sprite_output).write_bytes(_PNG)
        db.session.add_all([
            Analysis(artefact_id=artefact.id, analysis_type=AnalysisType.FILE_EXTRACTION,
                     status=AnalysisStatus.COMPLETED, success=True, output_path=extraction),
            Analysis(artefact_id=artefact.id, analysis_type=AnalysisType.FORMAT_CONVERT,
                     status=AnalysisStatus.COMPLETED, success=True,
                     hints=json.dumps({'partition_uuid': partition.uuid}),
                     details=json.dumps({'outputs': [
                         {'type': 'image', 'tool': 'spritefile', 'source_file': sprite.path, 'filename': sprite_output},
                     ]})),
        ])
        db.session.commit()
        with self.app.test_request_context():
            self.original = url_for('myapp_blueprints_artefacts.download_file', uuid=document.uuid)
            self.export = url_for('myapp_blueprints_artefacts.download_file', uuid=document.uuid, format='pdf')
            self.file_list = url_for('myapp_blueprints_artefacts.view', item_id=item.uuid, artefact_id=artefact.uuid,
                                     path='1WP_docs/')

    def test_file_list_downloads_original_and_pdf_with_existing_sprite(self):
        with self.client.get(self.file_list, follow_redirects=True) as listing:
            self.assertEqual(listing.status_code, 200)
            self.assertIn(f'href="{self.original}"'.encode(), listing.data)
            self.assertIn(f'href="{self.export}"'.encode(), listing.data)
        with self.client.get(self.original) as original:
            self.assertEqual(original.status_code, 200)
            self.assertEqual(original.data, _DOC)
        with self.client.get(self.export) as pdf:
            self.assertEqual(pdf.status_code, 200)
            self.assertEqual(pdf.mimetype, 'application/pdf')
            self.assertEqual(pdf.headers['Content-Disposition'], 'attachment; filename=Printtest.pdf')
            self.assertTrue(pdf.cache_control.no_store)
            self.assertEqual(pdf.data, _PDF)
        source = self.render_pdf.call_args.args[0]
        self.assertIn('Expected text', source)
        self.assertIn('data:image/png;base64,' + base64.b64encode(_PNG).decode(), source)
        with self.client.get(self.original + '?format=html') as old_link:
            self.assertEqual(old_link.status_code, 308)
            self.assertEqual(old_link.location, self.export)

    def test_download_renders_a_pdf_with_the_existing_sprite(self):
        try:
            from weasyprint import HTML  # noqa: F401
        except (ImportError, OSError):
            self.skipTest('WeasyPrint and its system libraries are required for rendering')
        with patch('myapp.services.onewp_download.render_download_pdf', wraps=render_download_pdf), \
                self.client.get(self.export) as response:
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data.startswith(b'%PDF-'))
            self.assertIn(b'/Subtype /Image', response.data)

    def test_failed_pdf_renders_leave_the_original_downloadable(self):
        self.render_pdf.side_effect = ValueError('invalid output')
        with self.client.get(self.export) as pdf:
            self.assertEqual(pdf.status_code, 503)
        with self.client.get(self.original) as original:
            self.assertEqual(original.data, _DOC)

    def test_restricted_sprite_blocks_pdf_even_if_images_cannot_be_embedded(self):
        db.session.add(ExtractedFileRestriction(extracted_file_id=self.sprite_id,
                                               restriction_type=RestrictionType.COPYRIGHT))
        db.session.commit()
        with patch('myapp.services.onewp_download._MAX_PICTURE_BYTES', 0), self.client.get(self.export) as pdf:
            self.assertEqual(pdf.status_code, 403)
        self.render_pdf.assert_not_called()
        with self.client.get(self.original) as original:
            self.assertEqual(original.data, _DOC)

    def test_restricted_document_blocks_original_and_pdf(self):
        db.session.add(ExtractedFileRestriction(extracted_file_id=self.document_id,
                                               restriction_type=RestrictionType.COPYRIGHT))
        db.session.commit()
        for url in (self.original, self.export):
            with self.client.get(url) as blocked:
                self.assertEqual(blocked.status_code, 302)
        self.render_pdf.assert_not_called()

    def _grant_copyright_bypass_for(self, file_id):
        user = User(username='reader', password_hash='unused')
        db.session.add(user)
        db.session.flush()
        db.session.add_all([
            ExtractedFileRestriction(extracted_file_id=file_id, restriction_type=RestrictionType.COPYRIGHT),
            UserArtefactBypass(user_id=user.id, artefact_id=self.artefact_id, restriction_type=RestrictionType.COPYRIGHT),
        ])
        db.session.commit()
        with self.client.session_transaction() as session:
            session['_user_id'] = str(user.id)
            session['_fresh'] = True

    def test_restricted_sprite_requires_confirmation_even_with_a_bypass(self):
        self._grant_copyright_bypass_for(self.sprite_id)
        confirmed = self.export + '&confirm_bypass=1'
        with self.client.get(self.export) as response:
            self.assertEqual(response.status_code, 403)
            self.assertIn('Confirm PDF download', response.text)
            self.assertIn(f'href="{escape(confirmed)}"', response.text)
        self.render_pdf.assert_not_called()
        with self.client.get(confirmed) as response:
            self.assertEqual(response.data, _PDF)
        self.assertIn('data:image/png;base64,' + base64.b64encode(_PNG).decode(), self.render_pdf.call_args.args[0])

    def test_per_artefact_grant_exposes_both_confirmed_downloads(self):
        self._grant_copyright_bypass_for(self.document_id)
        original = self.original + '?confirm_bypass=1'
        pdf = self.export + '&confirm_bypass=1'
        with self.client.get(self.file_list, follow_redirects=True) as listing:
            self.assertEqual(listing.status_code, 200)
            for url in (original, pdf):
                self.assertIn(f'href="{escape(url)}"', listing.text)
        with self.client.get(self.export) as blocked:
            self.assertEqual(blocked.status_code, 302)
        with self.client.get(original) as response:
            self.assertEqual(response.data, _DOC)
        with self.client.get(pdf) as response:
            self.assertEqual(response.data, _PDF)

    def test_impression_and_techwriter_file_list_downloads_originals(self):
        for name, filetype in (('Impression', 'bc5'), ('Directory/!DocData', 'd87'), ('TechWriter', 'd01')):
            with self.subTest(filetype=filetype):
                data = (name + ' original').encode()
                relative_path = Path('1WP_docs') / name
                row = ExtractedFile(partition_id=self.partition_id, filename=relative_path.name,
                                    path=relative_path.as_posix(), risc_os_filetype=filetype, file_size=len(data))
                db.session.add(row)
                db.session.commit()
                stored_path = self.extraction_dir / f'{relative_path},{filetype}'
                stored_path.parent.mkdir(exist_ok=True)
                stored_path.write_bytes(data)
                with self.app.test_request_context():
                    original = url_for('myapp_blueprints_artefacts.download_file', uuid=row.uuid)
                    artefact = row.partition.artefact
                    file_list = url_for('myapp_blueprints_artefacts.view', item_id=artefact.item.uuid,
                                        artefact_id=artefact.uuid, path=f'{relative_path.parent.as_posix()}/')
                with self.client.get(file_list, follow_redirects=True) as listing:
                    self.assertEqual(listing.status_code, 200)
                    self.assertIn(f'href="{original}"', listing.text)
                    self.assertNotIn(f'href="{original}?format=pdf"', listing.text)
                with self.client.get(original) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.data, data)
