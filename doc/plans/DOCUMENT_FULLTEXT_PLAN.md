# Plan: Full-Text Search and Rendering of DTP / Document Formats

Status: **planning** (no code in this PR — this captures the agreed direction,
including a review of `gerph/riscos-impression` for Impression documents).

Goal: extend Arcology so that word-processor / DTP documents — Microsoft Word,
Impression, Ovation / Ovation Pro, TechWriter / EasiWriter, etc. — are

1. **full-text searchable** (their text content feeds the `content:` search), and
2. **viewable** in the browser, the way Sprite→PNG and DrawFile→SVG conversions
   already are.

These are two independent tracks with very different cost:

- **Track 1 — text extraction** (near-term): convert each document to plain text.
  Cheap, works in the public image, powers search *and* a basic text viewer.
- **Track 2 — faithful rendering** (long-term): run the real application inside an
  emulator to print the document to PostScript, then `ps2pdf` it. Heavy,
  licence-gated, but visually faithful.

The key finding from examining the code is that **the pipeline already
generalises**: everything downstream of "a file that converts to a text (or PDF)
output" is done. Adding a format is almost entirely about writing its converter.

> **Update — Impression is no longer a from-scratch parser job.** The
> MIT-licensed, pure-Python
> [`gerph/riscos-impression`](https://github.com/gerph/riscos-impression) already
> decodes both single-file and directory-mode Impression documents and converts
> them to Markdown, HTML, native PDF and DDL (plus per-story extraction). It can
> plug straight into the Track 1 text-output path, with its native PDF/HTML
> output offering a middle path toward Track 2 viewing. See
> [Impression via riscos-impression](#impression-via-riscos-impression).

---

## The existing pipeline (what we build on)

The convertible-file path, component by component:

| Stage | Where | What it does |
|---|---|---|
| **Type detection** | `arcology_shared/artefact_types.py` (`RISCOS_VIEWABLE_FILETYPES`, `VIEWABLE_EXTENSIONS`, `viewable_artefact_type()`) | Maps a file (by RISC OS filetype hex, then extension) to a convertible `ArtefactType`. |
| **Classification** | `arcology_shared/content_categories.py` (`classify_content` → `ContentCategory.CONVERTIBLE`) | Decides that a `FORMAT_CONVERT` job is worth queueing for an extraction. |
| **Conversion** | `worker/arcworker/analyses/images.py` (`_convert_file_to_outputs`, `process_format_convert`) | Dispatches on `ArtefactType`: Sprite→PNG, Draw→SVG, **Text→.txt**, image→PNG, document types in `_DOCUMENT_TEXT_CONVERTERS` → plain text via the shared `_text_output()`. Runs in Mode 1 (direct upload) and Mode 2 (extraction scan, tagging each output with `source_file` = the `ExtractedFile.path`). |
| **Search indexing** | `myapp/services/search_index.py` (`handle_search_documents`) | Indexes *any* `type: 'text'` output into `search_documents`; the `content:` search queries it (PostgreSQL FTS, SQLite ILIKE fallback). **Added by the document-FTS work (PR #708).** |
| **Viewing** | `myapp/templates/artefacts/viewer.html` (`type == 'text'` path) and `_file_listing.html` (the "View" link, gated on `viewable_filenames`) | Renders text outputs in the artefact viewer; the file-list row shows a magnifying-glass **"View"** link for any file that produced a `FORMAT_CONVERT` output. |

### Key insight: a text output is searchable *and* viewable, for free

`handle_search_documents` keys off the output's `type == 'text'`, and the viewer /
"View" link key off *any* completed `FORMAT_CONVERT` output. So the moment a
converter emits:

```python
{'type': 'text', 'text': <capped text>, 'text_truncated': <bool>, 'filename': <saved .txt>}
```

that file becomes **both full-text-searchable and viewable** with no new plumbing.
This is already true for `ACORN_TEXT` and the document types currently in
`_DOCUMENT_TEXT_CONVERTERS` (MS Word, PDF, Excel, PowerPoint, RTF, HTML), all
routed through `_text_output()`, and will be automatic for every new
text-producing format.

---

## Track 1 — Text extraction (near-term)

### What adding one format requires

Per format, the mechanical wiring is small (mirrors the flux-format checklist in
`CLAUDE.md`):

1. **`ArtefactType`** member in `arcology_shared/enums.py` (e.g. `MS_WORD`,
   `ACORN_IMPRESSION`, `ACORN_OVATION`, `ACORN_TECHWRITER`).
2. **Register detection** in `RISCOS_VIEWABLE_FILETYPES` + `RISCOS_VIEWABLE_SUFFIXES`
   (RISC OS filetypes — Impression, TechWriter `&D01`, …), `VIEWABLE_EXTENSIONS`
   (`.doc`, `.docx`), and `EXTENSION_MAP` / `ANALYSIS_MAP` (`→ [FORMAT_CONVERT]`)
   for direct uploads. Update the "intentionally omitted" note in
   `arcology_shared/artefact_types.py`.
3. **Converter tool** in `worker/arcworker/tools/` producing UTF-8 text.
4. **Converter registration:** add an entry to `_DOCUMENT_TEXT_CONVERTERS` (the
   generic branch in `_convert_file_to_outputs_inner()` already calls the
   shared `_text_output()` helper, which writes the `.txt`, caps the indexed
   `text` at `_INDEX_TEXT_CAP`, and sets `text_truncated`, so the FTS contract
   lives in one place). Only add a bespoke `elif` branch if the format also
   emits non-text outputs.
5. **Worker image dependency** for the tool (apt binary or pinned/vendored
   pure-Python package — see Impression below).
6. **Tests** (mirror `ci/test_document_search.py` + a converter unit test).

Steps 1, 2, 4, 5, 6 are boilerplate. **The whole difficulty is step 3, the
converter** — and it varies wildly by format.

### Converter feasibility

| Format | Difficulty | Approach |
|---|---|---|
| **MS Word `.doc`** | Easy (landed) | `antiword` / `catdoc` (small, purpose-built legacy-`.doc` → text). |
| **MS Word `.docx`** | Easy (landed) | `python-docx`, or unzip + `word/document.xml`, or LibreOffice headless (currently stdlib OOXML parsing). |
| **TechWriter / EasiWriter** (`&D01`/`&DDC`, Icon Technology) | Medium–hard | No off-the-shelf tool found; likely a bespoke parser, or find a community converter. The apps export RTF/text but that doesn't help offline. |
| **Impression** (Computer Concepts; `&BC5` single-file, `&D87` `!DocData` directory mode) | **Solved — integrate existing tool** | [`gerph/riscos-impression`](https://github.com/gerph/riscos-impression): MIT, pure Python 3.10+, no required runtime deps. Decodes both single-file and directory-mode documents and emits Markdown (whole-document text for FTS), HTML, native PDF and DDL; `extract` pulls per-story text/HTML/raw pictures/SVG. See below. |
| **Ovation / Ovation Pro** (David Pilling) | Hard | Proprietary DTP; bespoke parser (or Track 2 emulation). |

`LibreOffice --headless --convert-to txt` is a possible catch-all for the MS
formats (and RTF) but is a heavy container dependency; `antiword`/`catdoc` are far
lighter for the common `.doc` case. MS Word, PDF, Excel, PowerPoint, RTF and HTML
text conversion have since landed on master. Among the RISC OS DTP formats,
Impression now has a ready converter (below); Ovation and TechWriter still need
custom parsers or a Track 2 emulator — genuine research/reverse-engineering
effort.

### Impression via riscos-impression

Reviewed 2026-12: [`gerph/riscos-impression`](https://github.com/gerph/riscos-impression)
removes the main Track 1 blocker for Impression. It is a from-scratch decoder of
the Impression format (documented from the source of Impression's own TransIMP
converter), **MIT-licensed**, **pure Python >=3.10**, and has **no required
runtime dependencies** — so it fits the worker image without an external binary
or apt package. Its own test suite and real-document corpus are committed.
Optional extras (`riscos-artworks`, `riscos-dumpsprites`) are only needed for
higher-fidelity ArtWorks/Sprite picture rendering, not text extraction; without
them those pictures become labelled placeholder boxes.

What it provides:

- **Both storage layouts.** Single-file documents (`&BC5`) and directory-mode
  documents (`!DocData` plus `MasterChap`/`ChapterN` with `Text`/`StoryN` files).
  Directory-mode entry-point handling on the Arcology side is the one extra
  wiring wrinkle (see below).
- **Whole-document text.** `convert --format markdown` serialises the decoded
  chapters/pages/frames in reading order, with best-effort inferred headings and
  tables and `[picture]` placeholders. That is the right source for
  `_text_output()` → `search_documents` + the text viewer. (`html-scroll` is a
  linear HTML reflow; `extract` gives per-story `text/NNNN.txt` + HTML/raw
  pictures/SVG, but loses whole-document reading order, so it is less suitable
  as the primary search text.)
- **Native PDF/HTML rendering.** `--format pdf` writes a layout-preserving PDF
  natively (no external library), including real DrawFile vector content, with
  best-effort logging of approximations (standard-14 font substitution, etc.).
  This is a **middle path between Track 1 and Track 2**: for Impression we can
  offer paged PDF/HTML viewing from the public worker image without an emulator
  or RISC OS licences, though it is best-effort rather than pixel-faithful. It
  still needs the PDF/HTML viewer UI piece from Track 2 before the browser can
  display it.
- **CLI contract.** `convert`/`extract` exit `0` on a clean conversion, `1` if it
  could not start (or a `--strict` failure), and `2` if it completed with logged
  `error`-level entries; `--json-log` emits structured conversion logs, which map
  neatly onto worker warnings.

Integration checklist (Track 1):

1. **Detection/wiring:** add an `ACORN_IMPRESSION` (or generic document)
   `ArtefactType`; register `&BC5` single-file and `&D87` `!DocData` directory
   entry point in `RISCOS_VIEWABLE_FILETYPES` / `RISCOS_VIEWABLE_SUFFIXES` /
   `EXTENSION_MAP` / `ANALYSIS_MAP`, and remove Impression from the "intentionally
   omitted" note in `arcology_shared/artefact_types.py`.
2. **Text wrapper:** add `riscos_impression_to_text(path)` in
   `worker/arcworker/tools/documents.py` returning
   `tool_result(success, tool='riscos-impression', text=<markdown>)`, and
   register it in `_DOCUMENT_TEXT_CONVERTERS`. No new conversion branch is
   needed — `_text_output()` already handles capping and saving.
3. **Worker dependency:** not documented as a PyPI release — pin a git commit
   (or vendor the MIT source) in the worker build/requirements. Track 1 needs no
   optional extras and no external binary.
4. **Directory mode:** in Mode 2, an extracted directory-mode document appears as
   several `ExtractedFile` rows. When the entry point is `!DocData`/`&D87`, pass
   its *parent directory* to `riscos-impression` and do not convert the companion
   `Text`/`StoryN` files independently. Ensure sibling access stays within the
   extraction root, and verify the extraction tree preserves the
   `ChapterN/Text`/`StoryN` layout (open question below).
5. **Untrusted-input guards:** the decoder reads `!DocData` / the single file into
   memory (`read_bytes()`), so cap input size and reuse the per-file timeout;
   consider invoking its CLI in a subprocess (like the external text tools) for
   crash/timeout isolation if in-process parsing proves fragile.
6. **Optional rendering follow-up:** after text works, emit the native PDF or
   `html-scroll` output alongside/instead once the viewer has a PDF/HTML path.
   `extract`'s DrawFile→SVG and picture dumps could later feed derived-artefact
   extraction, but are not needed for search or viewing the document.

### Design decisions

- **Text-first.** For FTS, linear plain text is all that's needed, and it doubles
  as a serviceable viewer (same as `ACORN_TEXT` today). Richer rendering is a
  later output on the same converter where one exists (for Impression,
  `riscos-impression`'s native PDF/HTML), or Track 2 emulation — don't block
  indexing on it.
- **Files without RISC OS metadata.** Detection here is filetype/extension-based,
  which is reliable for RISC OS files but not for documents extracted from
  DOS/FAT images or generic ZIPs with no filetype. Full coverage there depends on
  **content/magic detection — the spike in issue #607.** Soft dependency, not a
  blocker for the RISC OS-native case.
- **Caps.** `_INDEX_TEXT_CAP` (currently 200 KB) bounds the *indexed* copy; the
  full text stays in the `.txt` output (viewable). DTP docs can be larger than
  retro text files — the cap only affects the search excerpt, flagged via
  `text_truncated`.

### Recommended staging (Track 1)

Already landed on master: the generalised text-output path (`_text_output()` +
`_DOCUMENT_TEXT_CONVERTERS`) and the MS Word, PDF, Excel, PowerPoint, RTF and
HTML text converters.

Remaining staging:

1. **Impression via `riscos-impression`** (PR): detection wiring + the Markdown
   text wrapper, then Mode 2 directory-mode handling; start with Markdown →
   `.txt` so Impression becomes searchable and viewable.
2. **Optional Impression rendering follow-up:** emit the native PDF/HTML output
   and add the viewer's PDF/HTML path (can share that UI work with Track 2).
3. **One PR per remaining RISC OS DTP format** (Ovation, TechWriter) as
   converters become available; find or write their decoders first.

---

## Track 2 — Faithful rendering via emulation (long-term)

### Approach

Run the real application headless inside a RISC OS emulator, print the document to
PostScript through RISC OS's printer-driver system, extract the `.ps`, and convert
it to PDF with `ps2pdf` (Ghostscript) *outside* the emulation.

Big advantage over per-format parsers: **the app is the spec.** One
emulation-render harness covers Impression, Ovation, TechWriter, ArtWorks — even
Draw/Sprite — because each app already knows how to print itself. No
reverse-engineering per format.

### How it fits the pipeline

It is just **another converted output**, with `type: 'pdf'` instead of `'text'`.
Output storage, content-gating (`output_blocked_for`), the file-list "View" link,
and `viewable_filenames` all apply unchanged. The only new UI piece is a
PDF-viewing path (embed / pdf.js / link) alongside the existing image/text/SVG
ones.

Given its weight and isolation needs it should be its **own analysis type** (like
`MEDIA_TRANSCODE` / `REPLAY_PROCESS` are separate heavy jobs), not a
`FORMAT_CONVERT` mode — different dependencies, much longer timeouts, sandbox.

### Considerations

- **Licensing is the real gate, not the tech.** The RISC OS ROM and the DTP app
  binaries can't ship in a public image. This likely has to be an **opt-in,
  self-hosted feature where the operator supplies the ROM + app images**, with the
  render analysis simply not offered when they're absent. Design a
  "capability present/absent" switch in from the start.
- **Untrusted-input sandboxing.** A real app parses arbitrary (possibly malicious)
  documents inside the emulator — the sandbox must contain both emulator escapes
  and the app's own parsing bugs. The worker's per-step deadline becomes
  load-bearing since GUI-app automation is flaky.
- **`pdftotext` is a bonus text source, not a reliable one.** If the PostScript
  drew real text operators, `pdftotext` on the PDF yields searchable text; if the
  RISC OS PS driver outlined the fonts, the PDF is all vectors and yields nothing.
  So Track 1 (direct text extraction) stays the reliable `content:` path; the
  render path may *also* feed FTS opportunistically.
- **Emulator choice.** RPCEmu (Risc PC / A7000-class, runs the 32-bit apps),
  scripted headless via Obey files, is the likely shape. Arculator (Archimedes)
  is an alternative for older content.

---

## Relationship between the tracks

The two tracks are independent and compose cleanly — both are just outputs hanging
off the same converted-output pipeline:

- **Text extraction** works in the public image, powers search, and gives a basic
  viewer. Do it first.
- **Native converters** (e.g. `riscos-impression`'s PDF/HTML for Impression) can
  provide layout-preserving viewing in the public image, using the same PDF/HTML
  viewer UI as Track 2 but without the emulator or licensing gate. Best-effort,
  not pixel-faithful.
- **Emulator rendering** gives faithful viewing for formats without a native
  converter, is heavy and self-hosted/opt-in, and can *optionally* contribute
  text. Do it much later.

None blocks the others.

## Open questions

- **Impression directory-mode storage:** `riscos-impression` handles both
  layouts, but does Arcology's extraction pipeline preserve directory-mode
  documents as a directory (`!DocData` + `ChapterN/Text`/`StoryN` siblings) where
  the converter can see them? Validate with a real directory-mode Impression
  document extracted from a disc image/archive. Ovation still needs the same
  answer for single-file vs directory layouts.
- **Impression native rendering scope:** emit `riscos-impression`'s best-effort
  native PDF/HTML alongside the search text? If so, sequence it with the PDF/HTML
  viewer UI (shared with Track 2), and decide whether to bundle the optional
  ArtWorks/Sprite extras for better picture fidelity.
- **Impression dependency pinning:** pin a git revision of `riscos-impression` in
  the worker build or vendor the MIT source? No required runtime deps either way.
- Is a single generic `DOCUMENT` artefact type (with sub-detection) preferable to
  one type per application, given the viewer treats them identically once
  converted?
- For Track 2: warm pooled emulator vs. cold boot per document; how to script
  load-and-print deterministically; where the operator supplies ROM/app images.
- Coverage for metadata-less documents depends on #607 (content-based type
  detection) — sequence accordingly.
