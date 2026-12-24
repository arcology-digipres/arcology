# 1st Word Plus conversion

The standalone converter reads Acorn RISC OS 1st Word Plus documents
(`1WPDoc`, filetype `&AF8`). The output extension selects self-contained HTML
or a PDF with selectable text.

Arcology also extracts the document text for the viewer and `content:` search,
including documents found inside discs and archives. In the file list, use
**HTML** to download a browser-readable copy or the download icon to retrieve
the original file. The HTML includes PNGs already rendered by the Sprite worker
when the referenced files are available and downloadable. To select existing
artefacts for text reanalysis, use `flask reanalyse --contains-format 1wp --dry-run`.

Run from the Arcology checkout in an environment with the worker's Python
dependencies. For text-only HTML, `requests` is sufficient in a fresh virtual
environment. PDF output also requires
[WeasyPrint and its system dependencies](https://doc.courtbouillon.org/weasyprint/stable/first_steps.html).

```sh
python -m worker.arcworker.onewp 'Letter,af8' Letter.html
python -m worker.arcworker.onewp 'Letter,af8' Letter.pdf
```

To include pictures, install Pillow and make the `spritefile` module from
[Arcology's drawfile-render revision](https://github.com/arcology-digipres/drawfile-render/tree/5d23499441f710b7eb7c0bf867a5c05a42c76eff)
importable. The worker image already includes both. Keep the extracted directory
tree intact. If pictures are in a sibling directory, set `--sprite-root` to the
extracted disc root. Outside the worker image, add the drawfile-render checkout
to `PYTHONPATH`.

```sh
python -m worker.arcworker.onewp \
    Disc/1WP_docs/Printtest,af8 Printtest.html --sprite-root Disc
```

## Format and rendering

- **Text.** The common opening record is `0x1F` followed by fourteen decimal
  digits and a line feed. Arcology had 126 distinct `&AF8` files by SHA-256
  during investigation. Of those, 115 had this opening record. One of the
  outliers began with Draw's signature. The converter checks the opening record
  before reading document content. It retains the original text lines and
  style controls. It renders header and footer text once and approximates
  pagination, tab stops, margins, and formatting. [Acorn's RISC OS 3 User Guide, Appendix I](https://croz.co.uk/wp-content/uploads/2021/11/RISC-OS-3-User-Guide-Application-Guide-opt-1.pdf#page=268)
- **Sprites and Draw.** The Release 2 manual describes external picture files
  and says Draw pictures cannot be imported. The original `Printtest` sample
  contains a standalone `0x1F 8` record followed by `000300002` and
  `1WP_pics.Testcard`. That name resolves to an ordinary `&FF9` Sprite file
  on the same disc. The converter places the first Sprite from each referenced
  file at the record's position in the text, and shows a placeholder when the
  Sprite is unavailable. The numeric placement fields still need verification,
  so exact overlays and offsets are outside this renderer's layout support.
  [Release 2 manual, pp. 44–45](https://www.4corn.co.uk/archive/docs/1st%20Word%20Plus%20%28Release%202%29-opt.pdf#page=51)
- **Footnotes.** The original application edits notes in separate windows and
  places them at the bottom of the page. Acorn's closely related Fancy Text
  print format describes a four-byte reference beginning with `0x18`. The
  converter renders that reference as a superscript and reports the limitation.
  The intact Arcology samples had no `0x18` records, so the native body
  encoding remains unverified. `0x1F F` occurs even in documents without
  references and appears to hold footnote separator settings.
  [Release 2 manual, pp. 31–36](https://www.4corn.co.uk/archive/docs/1st%20Word%20Plus%20%28Release%202%29-opt.pdf#page=38)
  [Fancy Text appendix transcription](https://groups.google.com/g/comp.sys.acorn.programmer/c/m8ZtdeMJEJo)
