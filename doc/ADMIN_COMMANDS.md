# Admin Commands

Flask CLI commands for managing the Arcology instance. In Docker, prefix
each command with `docker compose exec web`.

## set-password

Forcibly set the local-authentication password for an existing user. Use this
to recover a locked-out account without needing shell database access.

```bash
flask set-password alice                         # interactive prompt
flask set-password alice --password 'newpassword123'

# Bypass the 12-character minimum (emergency recovery only):
flask set-password alice --no-min-length --password 'short'
```

The `--no-min-length` flag exists purely for account recovery edge cases where
a short password must be set temporarily. Change it to a strong password
immediately after regaining access.

## create-admin

Create an administrator user account. Idempotent — skips if a user already
exists.

```bash
flask create-admin                    # interactive prompt
flask create-admin --username admin --password 'mysecurepassword'

# Non-interactive (Docker / CI): set ADMIN_USERNAME and ADMIN_PASSWORD env vars
```

## rebuild-search-index

Rebuild the search index tables (protection, mastering, partition detection,
document full-text index, document font usage) from completed analysis results.
Run after migrations or to fix inconsistencies.

```bash
flask rebuild-search-index
```

## document-fonts

Report fonts referenced by converted documents (Impression text styles and
DrawFile text objects), read from the normalised `document_fonts` table. A
"missing" font is derived at query time. Impression uses its own font
resolver, including internal name aliases, loadable mapped fonts, and
standard PDF base names. DrawFile uses the requested fontconfig family and
the deployed worker’s fontconfig inventory, including system families and
configured aliases. If availability differs by format,
the report shows separate rows so `--missing` identifies the affected formats.
The Documents column counts individual extracted source paths within each
partition as well as standalone documents.

```bash
flask document-fonts                               # used fonts table
flask document-fonts --missing                     # only fonts absent from manifest
flask document-fonts --format drawfile             # filter impression/drawfile
flask document-fonts --font Plantin --json         # JSON report
flask document-fonts --font-dir worker/build/fonts # explicit font manifest root
```

By default font roots are `RISCOS_IMPRESSION_FONT_DIR`, `/usr/share/fonts/arcology`
and (when running from the repo) `worker/build/fonts`. When no mapping/font
files are found, Impression availability is reported as unknown. Use
`--font-dir` to point at the worker font files. Without a deployed worker
inventory, the DrawFile report confirms families found in the supplied files
and leaves other families unknown.

With the standard Compose deployment, the web app and workers mount the same
read-only font directory. When the host directory is empty, workers use the
fonts bundled in their image. For that deployment, use `--font-dir` with a
copy of the bundled font directory to check Impression availability from the
web app. Stop workers before editing the shared directory and start them again
afterwards so they reload the font set and publish the new DrawFile inventory. A worker image rebuild is only needed for
standalone workers that use the fonts bundled in their image. For remote
workers with a separate font set, pass the matching directory to `--font-dir`.

## backfill-document-fonts

Rebuild `document_fonts` from completed `FORMAT_CONVERT` analysis details that
already carry `fonts_used` (e.g. after deploying used-font extraction or
migrating an existing database). This does not re-run conversions; documents
converted before used-font extraction was added need a re-analysis first.

After upgrading an existing font index to partition-aware storage, run this
command to restore partition identities and recover usage from completed
conversions whose paths previously collided.

```bash
flask backfill-document-fonts
```

## rebuild-similarity

Rebuild the artefact content-set similarity cache. Recomputes size-weighted
Jaccard similarity between artefacts — and between directory-subtree
"components" (e.g. RISC OS `!Apps`) — from the current `ExtractedFile` data,
replacing the `artefact_similarity`, `artefact_components`, and
`component_similarity` tables.

Two artefacts are scored by how much of their *decoded file content* they
share, not by their container bytes, so differing compression (Spark vs ZIP) or
floppy flux timing noise does not affect the result. Run after extraction has
populated file listings, or to refresh after importing more artefacts.

```bash
flask rebuild-similarity
```

Results surface on each artefact page (the "Similar Artefacts" sidebar card and
the full `…/similar` page). Only file listings already present are used — run
`rescan-hashes` / analysis first if extracted-file hashes are missing.

## refresh-similarity

Incrementally refresh the similarity cache for artefacts whose extracted-file
set has changed since it was last computed (the `similarity_dirty` flag),
recomputing each one's similarity rows in full. Unlike `rebuild-similarity`
(a full O(n²) recompute), this only touches changed artefacts, so it is cheap
enough to run periodically — e.g. from cron, or via the task runner's
`TASKRUNNER_SIMILARITY_DELTA_INTERVAL`.

```bash
flask refresh-similarity                 # drain all stale artefacts
flask refresh-similarity --max-artefacts 500   # bound one run
```

Per-artefact recompute is exact for content changes. **Global** parameter changes
— a hash database's "exclude from similarity" flag, or `SIMILARITY_USE_IDF` —
affect every score and still require a full `rebuild-similarity`.

## similarity-stats

Read-only diagnostics for evaluating similarity on a real collection (no database
changes). Reports collection scale and per-artefact size distributions, the
candidate-pair cost, score and document-frequency histograms, the most ubiquitous
files, component coverage, and a list of the top matches to hand-label for
precision. Run after `rebuild-similarity` has populated the cache.

```bash
flask similarity-stats              # human-readable report
flask similarity-stats --top 50     # list more ubiquitous hashes / top matches
flask similarity-stats --json > stats.json   # structured output
```

These numbers are what the later cost-control work uses to pick its thresholds —
gather them before tuning anything.

## backfill-tlsh

Compute artefact-level TLSH fuzzy hashes for existing artefacts (uploaded before
TLSH was added). TLSH enables byte-level *near-duplicate* detection of individual
files — "which one file changed between two otherwise-identical discs?".

```bash
flask backfill-tlsh                # fill in missing artefact tlsh digests
flask backfill-tlsh --force        # recompute even if already set
```

Flux artefact types (SCP/DFI/A2R) are skipped — their raw bytes carry timing
noise. Requires the optional `py-tlsh` library (installed in the Docker images).
`ExtractedFile` TLSH cannot be backfilled without re-extraction; it populates
going forward as new artefacts are analysed.

## backfill-artefact-sha1

Compute artefact-level SHA-1 digests for existing artefacts. New uploads get
their SHA-1 from the worker's CHECKSUM_COMPUTE analysis (alongside MD5/SHA-256);
this command fills in artefacts that predate SHA-1 tracking, and derived
artefacts whose hashes come from a blob record that carries no SHA-1. It streams
each artefact's stored bytes, so no re-analysis is needed.

```bash
flask backfill-artefact-sha1                     # fill in missing artefact SHA-1s
flask backfill-artefact-sha1 --dry-run           # preview without changes
flask backfill-artefact-sha1 --artefact UUID     # a single artefact
flask backfill-artefact-sha1 --batch-size 100    # smaller commit batches
```

Safe to re-run — artefacts that already have a SHA-1 are skipped, as are files
whose storage object can't be read (logged as `SKIP`).

## backfill-slugs

Populate the `slug` column for Items and Artefacts where it is NULL.  This
affects rows created before slug-on-write was added to the creation paths.

Run once after deploying the slug-on-write fix to bring legacy rows up to date.
The command is idempotent — rows that already have a slug are skipped.

```bash
flask backfill-slugs                         # assign slugs to all NULL rows
flask backfill-slugs --dry-run               # preview without changes
flask backfill-slugs --batch-size 200        # smaller commit batches
```

Slugs are assigned using the same `ensure_unique_slug` logic as new rows:
Items use global uniqueness; Artefacts are scoped per item (so two artefacts
labelled "Disc 1" in different items each get `disc-1`, not `disc-1` and
`disc-1-2`).

## rescan-hashes

Re-link extracted files to active hash databases without re-analysing.
Useful after importing new hash databases.

```bash
flask rescan-hashes                          # all artefacts
flask rescan-hashes --artefact <UUID>        # single artefact
flask rescan-hashes --batch-size 1000        # larger batches
```

## reconcile-counts

Rebuild the denormalised partition counters (`total_files`, `unique_files`)
from the actual extracted-file rows. These are caches kept for cheap display
and the "partitions with files" filter; they are maintained incrementally and
refreshed on hash rescans, but this command rebuilds them from scratch if they
ever drift. Safe to re-run at any time.

(`HashDatabase.file_count` is a derived value with no stored column, so it
never needs reconciling.)

```bash
flask reconcile-counts                       # rebuild all partition counters
flask reconcile-counts --dry-run             # report drift without writing
flask reconcile-counts --batch-size 1000     # larger commit batches
```

## reanalyse

Reset and re-queue analysis for artefacts.

**Single-analysis retry** — retry one specific failed analysis without
disturbing other completed work on the same artefact:

```bash
flask reanalyse --analysis ANALYSIS_UUID
flask reanalyse --analysis ANALYSIS_UUID --dry-run
```

This deletes only that analysis and any artefacts it produced, then queues
a fresh job of the same type.  Use `arco debug errors ARTEFACT_UUID` to
find the analysis UUID.

**Full artefact reset** — re-runs analysis from scratch for each matched
artefact (all analyses, derived artefacts, partitions and output files).  At
least one filter or `--all` is required.

This is **deferred**: rather than clearing each artefact up front, it queues a
single trigger job per artefact and leaves the existing results fully visible.
When a worker eventually picks the trigger up, the old results are cleared and
the fresh analyses are queued in one atomic step.  So a large re-analysis no
longer blanks the catalogue for the whole time its jobs sit in the queue — each
artefact keeps its current results until the moment its re-analysis actually
starts.

Combine with `--priority low` so a bulk re-analysis only runs when the workers
have no higher-priority work.  The queue is ordered by priority (highest first),
so low-priority triggers — and the fresh analyses they queue — yield to normal
uploads and API/CLI submissions:

```bash
flask reanalyse --all --priority low         # yield to all other work
```

```bash
# Reanalyse everything
flask reanalyse --all
flask reanalyse --all --dry-run              # preview without changes

# Filter by item (accepts URL identifiers or full UUIDs)
flask reanalyse --item ca0dcd66-test
flask reanalyse --item ca0dcd66

# Filter by artefact type
flask reanalyse --artefact-type SCP
flask reanalyse --artefact-type HFE

# Backfill previews for legacy documents
flask reanalyse --contains-format impression --dry-run
flask reanalyse --contains-format impression --priority low
flask reanalyse --contains-format draw --priority low
flask reanalyse --contains-format techwriter --dry-run
flask reanalyse --contains-format 1wp --dry-run

# Regenerate previews that used a font after installing or replacing it
flask reanalyse --uses-font "Homerton" --dry-run
flask reanalyse --uses-font "Homerton.Bold" --contains-format impression --priority low

# Filter by taxonomy
flask reanalyse --platform "Acorn Archimedes"
flask reanalyse --tag "needs-review"
flask reanalyse --category "Games"

# Combine filters (ANDed together)
flask reanalyse --platform "Acorn Archimedes" --artefact-type SCP
flask reanalyse --tag "needs-review" --artefact-type IMG
```

Options:

| Flag | Description |
|------|-------------|
| `--analysis UUID` | Retry a single analysis by UUID (lightweight, preserves other results) |
| `--all` | Select every artefact in the database |
| `--item UUID` | Restrict to artefacts belonging to a single item |
| `--tag NAME` | Restrict to items with this tag |
| `--platform NAME` | Restrict to items on this platform |
| `--category NAME` | Restrict to items in this category |
| `--artefact-type TYPE` | Restrict to this artefact type (e.g. `SCP`, `HFE`, `IMG`) |
| `--contains-format FORMAT` | Match a standalone source or an extracted file by format. Examples include `impression`, `techwriter`, `1wp`, `draw`, `rtf`, and `word`. See `flask reanalyse --help` for all supported values. |
| `--uses-font NAME` | Match a recorded font name or family exactly, ignoring case. |
| `--priority TIER` | Queue priority for the re-analysis: `low`, `normal` (default), `high`, `urgent`. Use `low` for a background bulk re-analysis that yields to other work |
| `--dry-run` | Show what would be requeued without making changes |

Format selection uses indexed filenames and RISC OS filetypes, so it can find
documents indexed before preview conversion or font tracking was added.
Native Impression documents use RISC OS filetypes `&BC5` or `&D87`, with
`!DocData` as the directory-mode header. Arcology treats `.imp` and `.bc5` as
filename hints for copies that have lost their RISC OS metadata. EasiWriter
and TechWriter documents use `&D01`, with `,d01` and `.d01` filename hints.
1st Word Plus documents use `&AF8`, with `,af8` and `.af8` filename hints.
Font selection requires previously recorded font usage. Both selectors match
across the root and its derived artefacts, and each matching root is queued once.
When combined, both filters must match somewhere under the same root.


### Backfill document PDF downloads

After deploying the PDF-capable worker, reanalyse existing documents to add PDF
links beside the originals in the file list. The viewer also offers the PDF
when the conversion succeeds. Text previews and indexing continue to use the
separate text conversion output.

```sh
flask reanalyse --contains-format impression --priority low
flask reanalyse --contains-format techwriter --priority low
```


## cancel-analysis

Delete PENDING analyses without resetting artefact data or re-queuing
anything. Useful for clearing a backlog or removing unwanted jobs queued in
error.

Cancels PENDING analyses by default. Add `--include-running` to also cancel
analyses already claimed by a worker (the worker will finish processing but
its result will be silently discarded).

Exactly one selection method is required.

```bash
# Single analysis by UUID
flask cancel-analysis --analysis ANALYSIS_UUID

# All pending analyses on one artefact
flask cancel-analysis --artefact ARTEFACT_UUID

# All pending analyses matching artefact filters (same flags as reanalyse)
flask cancel-analysis --all
flask cancel-analysis --all --dry-run
flask cancel-analysis --item ITEM_UUID
flask cancel-analysis --platform "Acorn Archimedes"
flask cancel-analysis --tag needs-review --artefact-type HFE

# Also cancel RUNNING analyses
flask cancel-analysis --all --include-running
```

Options:

| Flag | Description |
|------|-------------|
| `--analysis UUID` | Cancel a single analysis by UUID |
| `--artefact UUID` | Cancel all pending analyses on one artefact |
| `--all` | Select every artefact in the database |
| `--item UUID` | Restrict to a single item (URL identifier or full UUID) |
| `--tag NAME` | Restrict to items with this tag |
| `--platform NAME` | Restrict to items on this platform |
| `--category NAME` | Restrict to items in this category |
| `--artefact-type TYPE` | Restrict to this artefact type (e.g. `SCP`, `HFE`) |
| `--include-running` | Also cancel RUNNING analyses |
| `--dry-run` | Show what would be cancelled without making changes |

## reassign-ownership

Bulk-transfers all items and artefacts owned by one user to another. Use
this when a curator leaves and their private collection work needs to be
handed over to a colleague. The source user's account is not modified.

Also accessible via the admin web UI at `/admin/reassign-ownership`.

```bash
# Reassign everything from alice to bob
flask reassign-ownership --from alice --to bob

# Preview without making changes
flask reassign-ownership --from alice --to bob --dry-run

# Release to unowned (no new owner assigned)
flask reassign-ownership --from alice --to none

# Skip the interactive confirmation prompt
flask reassign-ownership --from alice --to bob --yes
```

Options:

| Flag | Description |
|------|-------------|
| `--from USERNAME` | User whose items and artefacts will be transferred (required) |
| `--to USERNAME\|none` | Receiving user, or `none` to leave items unowned (required) |
| `--dry-run` | Show counts without making any changes |
| `--yes` | Skip the interactive confirmation prompt |

## backfill-blobs

Assigns blob records to hashed artefacts that have none. After the global
blob deduplication migration (`00006a25a2c0`), artefacts whose SHA-256 was
NULL at migration time (not yet computed by CHECKSUM_COMPUTE) have no blob
record. Once the worker fills in their hashes, run this to create the
missing records without a full re-analysis. Safe to re-run — artefacts that
already have a blob are skipped.

```bash
flask backfill-blobs                  # assign missing blob records
flask backfill-blobs --dry-run        # preview without changes
flask backfill-blobs --batch-size 200 # tune commit batch size
```

Options:

| Flag | Description |
|------|-------------|
| `--batch-size N` | Number of rows to commit per batch (default: 500) |
| `--dry-run` | Show what would be updated without making changes |

## dedup-artefacts

Reports repeated artefact content and optionally prunes legacy duplicate
storage objects left over from uploads that predated the blob deduplication
migration. Artefact rows are never deleted — identical content may
intentionally exist as separate artefacts with different owners, privacy,
labels, and lineage. Only orphaned physical files (storage paths that do not
match any blob record) are removed.

```bash
flask dedup-artefacts          # report duplicates and preview removals
flask dedup-artefacts --apply  # delete non-canonical objects from storage
```

Options:

| Flag | Description |
|------|-------------|
| `--apply` | Delete non-canonical legacy objects from the storage backend |

### Post-migration deduplication runbook

The blob-deduplication migration (`00006a25a2c0`) links existing **hashed**
artefacts to canonical blobs, but it does **not** delete duplicate physical
files — that is a separate, explicit step. To fully deduplicate storage (local
or S3) after upgrading:

1. `flask db upgrade` — applies the migration (links already-hashed artefacts).
2. Let the worker finish `CHECKSUM_COMPUTE` for artefacts whose SHA-256 was NULL
   at migration time.
3. `flask backfill-blobs --dry-run` then `flask backfill-blobs` — create blob
   records for the now-hashed artefacts.
4. `flask dedup-artefacts` then `flask dedup-artefacts --apply` — physically
   delete the non-canonical legacy upload objects, reclaiming space.

New uploads are deduplicated automatically as they are hashed; this runbook is
only needed once, to clean up content that predates the dedup model. Progress
and savings are visible on the staff/admin **Storage** page (`/storage`).

> **Note — this runbook covers uploaded artefacts only.** `backfill-blobs` and
> `dedup-artefacts` operate on `Artefact` rows. Transcoded media outputs (Acorn
> Replay / generic media → MP4/M4A) are *not* artefacts; they have their own
> dedup tooling below.

## dedup-transcode-outputs

Collapses **legacy duplicate media transcodes** onto shared, refcounted
`OutputBlob`s — without re-running the (expensive) transcode. New transcodes are
content-addressed on the source file's hash and deduplicated automatically at
write time, but outputs produced before content-addressing existed sit at
per-artefact paths, so the same source media transcoded under two artefacts is
stored twice. This command migrates those legacy outputs onto the canonical
`media/{source_sha256}/{tool_version}/` location.

Because identical source media transcodes to an equivalent output, the source
file's already-recorded SHA-256 (on the `ExtractedFile`, or the `Artefact` for a
direct upload) determines the canonical location — the transcoder is never run.
The one surviving copy per source is hashed to record its true output hash on the
blob; identical-source duplicates link to it and their redundant copies are
reclaimed. Rows whose source hash cannot be resolved unambiguously are skipped
and counted (a later `flask reanalyse` migrates them via the normal path).

```bash
flask dedup-transcode-outputs --dry-run   # report what would change
flask dedup-transcode-outputs             # apply
```

Options:

| Flag | Description |
|------|-------------|
| `--dry-run` | Report without modifying storage or the DB |
| `--batch-size N` | Rows to commit per batch (default: 200) |

Safe to re-run — rows already linked to a blob are skipped.

## redo-transcode

Discards an **incorrectly produced transcode** and re-encodes it from scratch.
Media transcodes are cached on `(source_sha256, tool_version)`, so a plain
`flask reanalyse` is a cache *hit* and re-serves the same bad output. This command
first **invalidates** the cached output (deletes the shared `OutputBlob`(s) and
files, clears every referencing row), then re-queues the transcode so the worker
re-encodes. A bad transcode of a given source is bad for *every* artefact sharing
that source, so invalidation is scoped by source hash.

```bash
flask redo-transcode --artefact UUID --dry-run    # preview
flask redo-transcode --artefact UUID              # invalidate + re-queue
flask redo-transcode --source-hash SHA256         # by source media hash
flask redo-transcode --artefact UUID --no-reanalyse  # only clear the cache
```

Specify the target by `--artefact` (every transcode the artefact owns) and/or
`--source-hash` (one source's output, across all artefacts that share it); at
least one is required.

Options:

| Flag | Description |
|------|-------------|
| `--artefact UUID` | Redo every transcode owned by this artefact |
| `--source-hash SHA` | Redo the transcode of this source media hash |
| `--no-reanalyse` | Only invalidate the cached output; do not re-queue |
| `--dry-run` | Report without modifying anything |

> To invalidate **every** cached transcode at once (e.g. after changing the
> ffmpeg flags or codec choices for all media), bump
> `MEDIA_TRANSCODE_TOOL_VERSION` in `arcology_shared/transcode_paths.py` instead:
> a new value routes all transcodes to a fresh namespace, and the old outputs are
> reclaimed by the storage GC once nothing references them.
