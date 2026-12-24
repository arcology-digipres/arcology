"""Render the print layout of a 1st Word Plus document."""

from pathlib import Path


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


if __name__ == '__main__':
    import sys

    source, destination = map(Path, sys.argv[1:])
    destination.write_bytes(render_pdf(source.read_text(encoding='utf-8')))
