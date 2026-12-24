"""Render the print layout of a 1st Word Plus document."""

import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryFile

_MAX_PDF_BYTES = 32 * 1024 * 1024


def render_pdf(html: str) -> bytes:
    """Render converter-generated HTML with access to embedded images only."""
    try:
        from weasyprint import HTML
    except ImportError as exc:
        raise ValueError('PDF output requires WeasyPrint.') from exc

    try:
        from weasyprint.urls import URLFetcher
    except ImportError:
        from weasyprint import default_url_fetcher

        def fetch(url):
            if not url.startswith('data:image/png;base64,'):
                raise OSError('Only embedded Sprites are available.')
            return default_url_fetcher(url)
    else:
        fetch = URLFetcher(allowed_protocols=('data',))

    return HTML(string=html, url_fetcher=fetch).write_pdf()


def render_download_pdf(html: str) -> bytes:
    """Render a web download with limits separate from the web process."""
    with TemporaryFile() as output, TemporaryFile() as errors:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve())],
            input=html.encode('utf-8'), stdout=output, stderr=errors, check=False, timeout=20,
        )
        if result.returncode:
            errors.seek(0)
            diagnostic = errors.read(4096).decode('utf-8', errors='replace').strip()
            raise ValueError(diagnostic or f'PDF renderer exited with status {result.returncode}.')
        output.seek(0)
        pdf = output.read(_MAX_PDF_BYTES + 1)
    if len(pdf) > _MAX_PDF_BYTES or not pdf.startswith(b'%PDF-'):
        raise ValueError('The renderer did not produce a valid PDF within the size limit.')
    return pdf


if __name__ == '__main__':
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
    resource.setrlimit(resource.RLIMIT_FSIZE, (_MAX_PDF_BYTES, _MAX_PDF_BYTES))
    sys.stdout.buffer.write(render_pdf(sys.stdin.buffer.read().decode('utf-8')))
