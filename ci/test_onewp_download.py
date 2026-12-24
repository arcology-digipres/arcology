"""The file list offers both the original 1WP file and a gated HTML export."""

import base64
import json
import os
import unittest
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from flask import url_for
from arcology_shared.enums import AnalysisStatus, AnalysisType, ArtefactType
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
            self.export = url_for('myapp_blueprints_artefacts.download_file', uuid=document.uuid, format='html')
            self.file_list = url_for('myapp_blueprints_artefacts.view', item_id=item.uuid, artefact_id=artefact.uuid,
                                     path='1WP_docs/')

    def test_file_list_downloads_original_and_html_with_existing_sprite(self):
        with self.client.get(self.file_list, follow_redirects=True) as listing:
            self.assertEqual(listing.status_code, 200)
            self.assertIn(f'href="{self.original}"'.encode(), listing.data)
            self.assertIn(f'href="{self.export}"'.encode(), listing.data)
        with self.client.get(self.original) as original:
            self.assertEqual(original.status_code, 200)
            self.assertEqual(original.data, _DOC)
        with self.client.get(self.export) as html:
            self.assertEqual(html.status_code, 200)
            self.assertIn('attachment; filename=Printtest.html', html.headers['Content-Disposition'])
            self.assertIn('Expected text', html.text)
            self.assertIn('data:image/png;base64,' + base64.b64encode(_PNG).decode(), html.text)

    def test_file_and_sprite_restrictions(self):
        db.session.add(ExtractedFileRestriction(extracted_file_id=self.sprite_id,
                                               restriction_type=RestrictionType.COPYRIGHT))
        db.session.commit()
        with self.client.get(self.export) as html:
            self.assertEqual(html.status_code, 200)
            self.assertIn('Sprite unavailable', html.text)
            self.assertNotIn('data:image/png', html.text)

        db.session.add(ExtractedFileRestriction(extracted_file_id=self.document_id,
                                               restriction_type=RestrictionType.COPYRIGHT))
        db.session.commit()
        for url in (self.original, self.export):
            with self.client.get(url) as blocked:
                self.assertEqual(blocked.status_code, 302)
                self.assertNotIn('Expected text', blocked.text)

    def test_per_artefact_grant_exposes_both_confirmed_downloads(self):
        user = User(username='reader', password_hash='unused')
        db.session.add(user)
        db.session.flush()
        db.session.add_all([
            ExtractedFileRestriction(extracted_file_id=self.document_id, restriction_type=RestrictionType.COPYRIGHT),
            UserArtefactBypass(user_id=user.id, artefact_id=self.artefact_id, restriction_type=RestrictionType.COPYRIGHT),
        ])
        db.session.commit()
        with self.client.session_transaction() as session:
            session['_user_id'] = str(user.id)
            session['_fresh'] = True

        original = self.original + '?confirm_bypass=1'
        html = self.export + '&confirm_bypass=1'
        with self.client.get(self.file_list, follow_redirects=True) as listing:
            self.assertEqual(listing.status_code, 200)
            for url in (original, html):
                self.assertIn(f'href="{escape(url)}"', listing.text)
        with self.client.get(self.export) as blocked:
            self.assertEqual(blocked.status_code, 302)
        with self.client.get(original) as response:
            self.assertEqual(response.data, _DOC)
        with self.client.get(html) as response:
            self.assertIn('Expected text', response.text)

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
                    self.assertNotIn(f'href="{original}?format=html"', listing.text)
                with self.client.get(original) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.data, data)
