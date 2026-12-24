"""Original and PDF downloads for extracted Impression and Writer documents."""

import json
import os
import re
import unittest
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
)
from myapp.services.search_index import populate_search_index_from_analysis

os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
os.environ.setdefault('SECRET_KEY', 'ci-document-pdf-download-test-secret')

_PDF = b'%PDF-1.7\nDocument PDF\n'
_ORIGINAL = b'Original document bytes'


class TestDocumentPdfDownload(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.outputs = Path(temp.name) / 'outputs'
        app = create_app()
        app.config.update(TESTING=True, PUBLIC_MODE=True, PUBLIC_DOWNLOADS=True, OUTPUT_FOLDER=str(self.outputs))
        app.storage = LocalStorage(uploads_dir=Path(temp.name) / 'uploads', outputs_dir=self.outputs)
        context = app.app_context()
        context.push()
        self.addCleanup(context.pop)
        db.create_all()
        self.addCleanup(db.drop_all)
        self.app, self.client = app, app.test_client()
        self.item = Item(name='Document disc')
        db.session.add(self.item)
        db.session.flush()
        self.artefact = Artefact(item_id=self.item.id, label='Documents', artefact_type=ArtefactType.RAW_SECTOR,
                                 original_filename='disc.adf', storage_path='disc.adf')
        db.session.add(self.artefact)
        db.session.flush()
        self.partition = Partition(artefact_id=self.artefact.id, partition_index=0, filesystem=FilesystemType.UNKNOWN)
        db.session.add(self.partition)
        self.layout = f'{self.item.uuid}/{self.artefact.uuid}'
        db.session.add(Analysis(artefact_id=self.artefact.id, analysis_type=AnalysisType.FILE_EXTRACTION,
                                status=AnalysisStatus.COMPLETED, success=True,
                                output_path=f'{self.layout}/extraction'))
        db.session.commit()

    def _document(self, path, filetype, title, *, document_directory=False):
        row = ExtractedFile(partition_id=self.partition.id, filename=Path(path).name,
                            path=path, risc_os_filetype=filetype, file_size=len(_ORIGINAL))
        db.session.add(row)
        db.session.flush()
        source = self.outputs / f'{self.layout}/extraction/{path},{filetype}'
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(_ORIGINAL)
        filename = f'{self.layout}/{row.id}_document.pdf'
        (self.outputs / filename).write_bytes(_PDF)
        conversion = Analysis(
            artefact_id=self.artefact.id,
            analysis_type=AnalysisType.FORMAT_CONVERT,
            status=AnalysisStatus.COMPLETED,
            success=True,
            details=json.dumps({
                'partition_uuid': self.partition.uuid,
                'outputs': [{
                    'type': 'document_pdf', 'filename': filename, 'name': title,
                    'source_directory': document_directory, 'source_file': path, 'source_file_id': row.id,
                }],
            }),
        )
        db.session.add(conversion)
        db.session.flush()
        populate_search_index_from_analysis(conversion)
        self.assertEqual(conversion.output_sources_indexed, not document_directory)
        db.session.commit()
        with self.app.test_request_context():
            original = url_for('myapp_blueprints_artefacts.download_file', uuid=row.uuid)
            pdf = url_for('myapp_blueprints_artefacts.get_output_file', filename=filename, download=title)
            listing = url_for('myapp_blueprints_artefacts.view', item_id=self.item.uuid,
                              artefact_id=self.artefact.uuid, path=path.rpartition('/')[0] + '/')
        return original, pdf, listing

    def test_file_list_offers_distinct_original_and_pdf_downloads(self):
        for path, filetype, title in (('Docs/Example', 'bc5', 'Example.pdf'), ('Docs/Guide', 'd01', 'Guide.pdf')):
            with self.subTest(filetype=filetype):
                original, pdf, listing = self._document(path, filetype, title)
                with self.client.get(listing, follow_redirects=True) as response:
                    self.assertIn(f'href="{original}"', response.text)
                    self.assertRegex(
                        response.text,
                        rf'<a href="{re.escape(pdf)}"\s+[^>]*aria-label="Download PDF"[^>]*>'
                        r'<i class="bi bi-file-earmark-pdf"'
                        r' aria-hidden="true"></i></a>',
                    )
                with self.client.get(original) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.data, _ORIGINAL)
                with self.client.get(pdf) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.data, _PDF)
                    self.assertEqual(response.mimetype, 'application/pdf')
                    self.assertEqual(response.headers['Content-Disposition'], f'attachment; filename={title}')

    def test_impression_pdf_respects_companion_restrictions(self):
        original, pdf, listing = self._document('Book/!DocData', 'd87', 'Book.pdf', document_directory=True)
        story = ExtractedFile(partition_id=self.partition.id, filename='Story1', path='Book/Chapter1/Story1')
        db.session.add(story)
        db.session.flush()
        db.session.add(ExtractedFileRestriction(extracted_file_id=story.id,
                                               restriction_type=RestrictionType.COPYRIGHT))
        db.session.commit()
        with self.client.get(listing, follow_redirects=True) as response:
            self.assertIn(f'href="{original}"', response.text)
            self.assertNotIn(f'href="{pdf}"', response.text)
        with self.client.get(pdf) as response:
            self.assertEqual(response.status_code, 403)
