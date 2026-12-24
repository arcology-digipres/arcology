# 1st Word Plus conversion

The standalone converter reads Acorn RISC OS 1st Word Plus documents
(`1WPDoc`, filetype `&AF8`). The output extension selects self-contained HTML
or a PDF with selectable text.

Arcology also extracts the document text for the viewer and `content:` search,
including documents found inside discs and archives. In the file list, use
**PDF** to download a copy with selectable text, or use the download icon to
retrieve the original file. Arcology generates the PDF at download time and
includes available PNGs already rendered by the Sprite worker. Download
restrictions on the document or its referenced Sprites also apply to the PDF.
Existing extracted documents can be downloaded
without reanalysis. To select existing artefacts for text reanalysis, use
`flask reanalyse --contains-format 1wp --dry-run`.

Run from the Arcology checkout in an environment with the worker's Python
dependencies. For text-only HTML, `requests` is sufficient in a fresh virtual
environment. For the PDF print layout, use
[WeasyPrint 67 or later and its system dependencies](https://doc.courtbouillon.org/weasyprint/stable/first_steps.html).

```sh
python -m worker.arcworker.onewp 'Letter,af8' Letter.html
python -m worker.arcworker.onewp 'Letter,af8' Letter.pdf
```

The print stylesheet uses US Letter with an eight-inch print area and a
six-lines-per-inch baseline grid. It prefers the fixed-pitch Corpus face
available with the worker's RISC OS fonts, with Courier-style and generic
monospace fallbacks. Character advances follow Epson FX-80 pitches of
10, 12, 17.16, and 6 CPI for Pica, Elite, Condensed, and Expanded. Horizontal
scaling keeps the text height and the Sprite aspect ratio independent of
pitch. The browser view retains a uniform screen pitch, as in 1WP.
[Release 2 manual, pp. 63–64](https://www.4corn.co.uk/archive/docs/1st%20Word%20Plus%20%28Release%202%29-opt.pdf#page=70)
[Epson FX-80 pitch table](https://files.support.epson.com/pdf/fx80__/fx80__uv.pdf#page=77)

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

For an absolute reference such as `ADFS::1WP_Prog.$.!1stWord+.1wp_sprite`,
pass `--sprite-volume 1WP_Prog` to map that volume name to the Sprite root.
Arcology uses the current partition's label for documents at disc level.

## Format and rendering

- **Text.** The common opening record is `0x1F` followed by fourteen decimal
  digits and a line feed. Arcology had 126 distinct `&AF8` files by SHA-256
  during investigation. Of those, 115 had this opening record. One of the
  outliers began with Draw's signature. The converter checks the opening record
  before reading document content. It retains the original text lines and
  style controls. It renders header and footer text once and approximates
  pagination, tab stops, margins, and formatting. [Acorn's RISC OS 3 User Guide, Appendix I](https://croz.co.uk/wp-content/uploads/2021/11/RISC-OS-3-User-Guide-Application-Guide-opt-1.pdf#page=268)
- **Rulers.** A body ruler starts with `0x1F 9`. The positions of `[` and
  `]` give its left and right columns. Regular tab stops are `0x7F` bytes
  at the corresponding columns. A ruler using a dotted tab leader fills the
  gaps with colons instead of periods. The three trailing digits hold pitch
  (`0` Pica, `1` Elite, `2` Condensed, `3` Expanded), flags (the
  fixture verifies `0` left ragged and `1` justified), and line spacing.
  With justification off and double spacing, the four pitches have suffixes
  `002`, `102`, `202`, and `302`. Their default ruler lengths are
  65, 78, 112, and 39 columns respectively. The saved ruler stores its actual
  length independently of the pitch code.
  HTML records these settings and uses the line spacing. Existing text
  spaces, dotted leaders, and line breaks are preserved.
  [Release 2 manual, pp. 58–66](https://www.4corn.co.uk/archive/docs/1st%20Word%20Plus%20%28Release%202%29-opt.pdf#page=65)
- **Page setup.** The first record of `1WpDoc,af8` is
  `0x1F 066 01 03 04 05 800 LF` (spaces added). At zero-based file offsets
  1–3 is the three-digit ASCII paper length. Offsets 4–5, 6–7, 8–9, and
  10–11 hold the TOF, Head, Foot, and BOF margins respectively, all in
  lines. The Page Layout dialogue calculates Lines/page as the paper length
  minus the four margins, giving `66 − 1 − 3 − 4 − 5 = 53` for this
  fixture. The bundled `Labelform` independently stores `009 00 00 00 00`,
  matching the manual's nine-line example with no margins. The header line
  counts toward the Head margin and the footer line toward the Foot margin.
  Saving `Printtest` with paper length 70 and margins 2, 4, 6, and 8
  produces `070 02 04 06 08 800` (`PrintRM`, 50 lines per page). The save
  also qualifies the Sprite path. In the 1WP editor, `PrintRM` displays a
  dotted soft break at “Italic,” body line 51. The saved stream has no break
  record there and retains the original hard break after body line 53.
  This confirms that 1WP calculates the soft break from the page layout.
  The final three digits at offsets 12–14 are separate from these settings.
  In 87 distinct local samples, all 73 records ending in `800` had a
  `0x1F F` footnote-format record and all 14 ending in `000` lacked one.
  The meaning of those digits is still unverified. PDF export currently
  uses a fixed Letter page and does not apply the stored margins.
  [Release 2 manual, pp. 55–58](https://www.4corn.co.uk/archive/docs/1st%20Word%20Plus%20%28Release%202%29-opt.pdf#page=62)
  [Bundled label example, p. 123](https://www.4corn.co.uk/archive/docs/1st%20Word%20Plus%20%28Release%202%29-opt.pdf#page=130)
- **Sprites and Draw.** The Release 2 manual describes external picture files
  and says Draw pictures cannot be imported. The original `Printtest` sample
  contains a standalone `0x1F 8` record followed by `000300002` and
  `1WP_pics.Testcard`. That name resolves to an ordinary `&FF9` Sprite file
  on the same disc. Release 2 selects the first Sprite in a referenced file.
  The converter places that Sprite from each referenced
  file at the record's position in the text, and shows a placeholder when the
  Sprite is unavailable. The reference fixture's `0023 00009` and
  `0007 00009` match horizontal character columns 23 and 7 in the editor.
  The renderer uses those columns for an approximate horizontal offset.
  Their stream positions differ while the trailing five digits match. In
  `1WpDoc2`, saved at the `HostFS::$` root, three paths under `PPJSite`
  use `00001` and three qualified `ADFS::1WP_Prog.$` paths use `00009`.
  `1WpDoc3`, `1WpDoc4`, and `1WpDoc5` preserve the same pictures while
  the document moves from the HostFS volume root into `foo` and then
  `foo.bar`. The five-digit value counts how many elements to remove from
  the document pathname before appending the stored path. In `1WpDoc5`,
  `00001 Tools22` resolves inside `foo.bar`, `00002 Tools` resolves inside
  `foo`, and `00003 PPJSite.!PPJunior.Sprites` resolves from the root.
  The converter applies the observed counts 1–3. Qualified ADFS paths carry
  `00009` and name their own volume. The graphic overlay is still approximate.
  [Release 2 manual, pp. 44–45](https://www.4corn.co.uk/archive/docs/1st%20Word%20Plus%20%28Release%202%29-opt.pdf#page=51)
- **Footnotes.** The Release 2 fixture stores native references as
  `0x18`, an ASCII pair such as `02,1`, and another `0x18`. The first
  field matches the number of lines in the note, and the second identifies it.
  The note text follows a `0x1F N` record with the matching number and three
  four-digit fields. In this fixture those fields match the reference column,
  document text line, and note length. A `0x1F E` record ends the block.
  The converter links references to the recovered notes in HTML and includes
  their text in indexing. The separator record in `1WpDocFN` is
  `0x1F F 0 2 3 0017`: after the unresolved leading zero, it stores two
  lines above, three lines below, and a 17-character rule. HTML applies
  these settings at the start of each footnote block. Exact placement at
  the bottom of the printed page remains approximate. The shorter reference
  described in the Fancy Text printing appendix still yields a superscript
  when its body is absent.
  [Release 2 manual, pp. 31–36](https://www.4corn.co.uk/archive/docs/1st%20Word%20Plus%20%28Release%202%29-opt.pdf#page=38)
  [Fancy Text appendix transcription](https://groups.google.com/g/comp.sys.acorn.programmer/c/m8ZtdeMJEJo)
