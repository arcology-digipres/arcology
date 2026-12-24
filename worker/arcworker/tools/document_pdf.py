"""Render printable copies with the pinned Impression and Writer tools."""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import arcology_shared.onewp_pdf

_MAX_RENDER_BYTES = 64 * 1024 * 1024


def _run_renderer(command: list[str], directory: Path) -> None:
    from .base import run_tool

    with TemporaryDirectory(dir=directory, prefix='pdf-log-') as logs:
        with (Path(logs) / 'output').open('w+b') as output, (Path(logs) / 'errors').open('w+b') as errors:
            result = run_tool(
                ['prlimit', '--as=1073741824', f'--fsize={_MAX_RENDER_BYTES}', '--', *command],
                timeout=45, write_dirs=(directory,), stdout_file=output, stderr_file=errors,
            )
            if result.returncode:
                errors.seek(0)
                lines = errors.read(4096).decode('utf-8', errors='replace').strip().splitlines()
                raise ValueError(lines[-1][:500] if lines else f'{command[0]} exited with status {result.returncode}')


def render_document_pdf(source: Path, destination: Path, *, impression: bool) -> None:
    """Render a PDF in a bounded subprocess before publishing the output."""
    from ..utils.text import decode_riscos_latin1

    with TemporaryDirectory(dir=destination.parent, prefix='document-pdf-') as tmp:
        directory = Path(tmp)
        pdf = directory / 'document.pdf'
        if impression:
            _run_renderer(['riscos-impression', 'convert', '--format', 'pdf', '--log-level', 'error',
                           '--output', str(pdf), '--', str(source)], directory)
        else:
            html = directory / 'document.html'
            css = directory / 'document.css'
            _run_renderer(['tw2html.py', str(source), str(html), str(css)], directory)
            for export in (html, css):
                converted = export.with_name('utf8-' + export.name)
                with export.open('rb') as raw, converted.open('w', encoding='utf-8') as text:
                    for chunk in iter(lambda: raw.read(65536), b''):
                        text.write(decode_riscos_latin1(chunk))
            _run_renderer([sys.executable, str(Path(__file__).resolve()),
                           str(directory / 'utf8-document.html'), str(directory / 'utf8-document.css'), str(pdf)], directory)
        with pdf.open('rb') as stream:
            if stream.read(5) != b'%PDF-':
                raise ValueError('The renderer returned an invalid PDF')
        pdf.replace(destination)


def render_onewp_pdf(html: str, destination: Path) -> None:
    """Render a 1st Word Plus PDF in the worker's write sandbox."""
    with TemporaryDirectory(dir=destination.parent, prefix='onewp-pdf-') as tmp:
        directory = Path(tmp)
        source = directory / 'document.html'
        pdf = directory / 'document.pdf'
        source.write_text(html, encoding='utf-8')
        _run_renderer([sys.executable, str(arcology_shared.onewp_pdf.__file__), str(source), str(pdf)], directory)
        with pdf.open('rb') as stream:
            if stream.read(5) != b'%PDF-':
                raise ValueError('The renderer returned an invalid PDF')
        pdf.replace(destination)


def _render_writer_pdf(html: Path, css: Path, destination: Path) -> None:
    from weasyprint import CSS, HTML

    def block_external_resource(url):
        raise OSError('External resources are unavailable in Writer PDF exports')

    try:
        from weasyprint.urls import URLFetcher
    except ImportError:
        fetcher = block_external_resource  # older system packages used a callback
    else:
        fetcher = URLFetcher(allowed_protocols=())

    stylesheet = CSS(filename=css, encoding='utf-8', url_fetcher=fetcher)
    document = HTML(filename=html, encoding='utf-8', url_fetcher=fetcher)
    document.write_pdf(destination, stylesheets=[stylesheet])


if __name__ == '__main__':
    _render_writer_pdf(*(Path(arg) for arg in sys.argv[1:]))
