# Offloader

[![CI](https://github.com/owenpkent/offloader/actions/workflows/ci.yml/badge.svg)](https://github.com/owenpkent/offloader/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/downloads/)
[![Licence](https://img.shields.io/badge/licence-MIT-green)](LICENSE)

Verified copy for large data transfers. Read every byte once, checksum it, fan
it out to one or more destinations, and read it back to prove what landed —
then produce the paperwork: a CSV manifest, MHL and ASC MHL manifests for
re-verification downstream, and a self-contained HTML page.

The flagship use is camera-card offload, with job reports that match the layout
of [ShotPut Pro][spp]'s `JobReport.pdf` — a PDF contact sheet with per-clip
metadata, ffprobe media details and Blackmagic RAW container checks. But that
media layer is a profile, not the engine: `--profile data` (shorthand
`--generic`) offloads any large one-way transfer — datasets, disk images,
render output, backups — with the same verified copy and manifests, and nothing
depending on ffmpeg. See [Generic data transfers](#generic-data-transfers).

[spp]: https://www.imagineproducts.com/product/shotput-pro/windows

## Status

Engine, CLI, reports and the desktop interface are complete and tested.

The PDF is built against measurements taken from a real ShotPut Pro 2021.2.6
report, documented in [`docs/report-layout.md`](docs/report-layout.md) and
asserted in `tests/test_reports.py`. Checksums agree digit-for-digit: offloading
the same clips with `--hash xxh64` reproduces the reference report's XXHash-64
values exactly.

## Install

```sh
pip install -e .            # engine + CLI
pip install -e ".[gui]"     # and the desktop app
```

Python 3.10+. `ffmpeg` and `ffprobe` on `PATH` enable metadata and thumbnails —
without them the offload still runs and verifies, it just reports less. Verdana
(standard on Windows and macOS) makes the PDF metrically identical to the
reference; elsewhere it falls back to DejaVu Sans.

Check what was found on this machine:

```sh
offloader info
```

## Quick start

Offload a card to two destinations, verifying both off the platter:

```sh
offloader offload \
  --source E:\ \
  --dest D:\video\080426\A001 \
  --dest \\nas\archive\080426\A001 \
  --name A001 \
  --hash xxh3-64 \
  --verify full \
  --report pdf,csv,ascmhl
```

Reports land in `<first destination>/<name>_Reports/`, so the command above
writes `D:\video\080426\A001\A001_Reports\JobReport.pdf`. Manifests are written
beside *every* copy, since a manifest that lives only with the first one cannot
re-verify the second.

Then, before the card is reformatted:

```sh
offloader verify D:\video\080426\A001
```

## Commands

| Command | What it does |
| --- | --- |
| `offload` | copy and verify a source to one or more destinations |
| `verify` | re-check an offloaded tree against its manifests |
| `report` | regenerate paperwork for an existing tree, copying nothing |
| `info` | show tool and environment status |
| `gui` | launch the desktop app (also `offloader-gui`) |
| `shell` | add or remove the Explorer right-click entry (Windows) |

### `offload` and `report`

| Flag | Meaning |
| --- | --- |
| `--source PATH` | card or folder to offload |
| `--dest PATH` | destination root; repeat for multiple copies |
| `--hash ALGO` | `xxh3-64` (default), `xxh3-128`, `xxh64`, `xxh64be`, `md5`, `sha1`, `sha256`, `c4`, `none` |
| `--verify MODE` | `full` (default), `source-only`, `none` |
| `--profile P` | `media` (default: ffprobe, thumbnails, BRAW) or `data` (generic transfer, no media probing) |
| `--generic` | shorthand for `--profile data` |
| `--report FMT[,FMT]` | `pdf` (default), `csv`, `mhl`, `ascmhl`, `html` |
| `--report-dir PATH` | override the report location |
| `--thumbs N` | frames per clip, 0 to disable (default 4) |
| `--name NAME` | job name; defaults to the source folder name, or the volume label for a card offloaded from its root |
| `--logo PATH` | image for the PDF header |
| `--footer TEXT` | footer line for the PDF |
| `--exclude GLOB` | extra filename pattern to skip; repeatable |
| `--flat` | do not recreate the source folder structure |
| `--skip-existing` | skip files already present at matching size |
| `--paranoid` | read each source file twice and compare (offload only) |
| `--retries N` | attempts per file on a transient read failure (default 3, 1 disables) |
| `--retry-wait SECONDS` | pause before the first retry, backing off after (default 2) |
| `--stall-after SECONDS` | report a source that stops delivering bytes without failing, as a hung network mount does (default 15, 0 disables) |
| `--no-probe` | skip ffprobe metadata and thumbnails |
| `--quiet` | suppress progress |

Exit status is `0` on success, `1` if any file failed verification, `2` on a
usage or I/O error, `3` if a destination was refused as unsafe.

### `verify`

```sh
offloader verify PATH [--allow-cache] [--quiet]
```

`PATH` is an `.mhl` file or a folder to search for them. Re-hashes everything the
manifest lists and exits non-zero if anything is off, so a format script can gate
on it. `--allow-cache` skips the page-cache eviction — faster, and may verify
memory rather than the device.

For an ASC MHL history it also recomputes the directory content and structure
hashes, which is the only check that catches a rename or a moved file, every
file involved still hashes exactly as recorded. See
[`docs/ascmhl.md`](docs/ascmhl.md#directory-hashes).

### `shell` — the Explorer right-click entry

```sh
offloader shell --install      # add it, and write the icon it uses
offloader shell                # say whether it is installed
offloader shell --uninstall    # remove it
```

Adds **Offload this card** to a drive's context menu and **Offload this folder**
to a directory's, both opening the desktop app with that path already in the
source field. Everything goes under `HKEY_CURRENT_USER`, so it needs no
administrator and affects no other account.

The icon is the same filmstrip the PDF header draws, rendered to a multi-size
`.ico` at install time rather than shipped — the repository carries no binary
artwork.

Windows 11 builds its short context menu from packaged COM handlers, so a
registry verb like this one appears under **Show more options** (or Shift+F10,
which opens the classic menu directly).

### Verification modes

| Mode | What it does | Catches |
| --- | --- | --- |
| `none` | copy only | nothing |
| `source-only` | hashes the source as it is read and the bytes as they are written | corruption in transit |
| `full` (default) | additionally re-reads each destination file off disk and hashes it | the above, plus bad media and lying write caches |

`full` is the honest one, the only mode that proves what is actually on the
destination, which is why it is the default. The cost is one extra read of
each copy at the destination's own speed: a fast SSD destination adds a few
percent to the job, a spinning disk can approach doubling it. `source-only`
is there for the run that is racing a deadline.

`--paranoid` is orthogonal to all three. Every mode above compares against the
source's checksum, which is computed from whatever the read returned, so a read
that hands back wrong bytes *without raising* produces a destination that
faithfully matches a corrupted source and verifies clean everywhere. Reading the
source a second time is the only thing that sees it. It costs a full extra pass,
which is why it is opt-in. See
[`docs/data-safety.md`](docs/data-safety.md#reading-the-source-twice).

## Reports

- **PDF** — the parity target. Header summary, one banded row per clip with a
  four-frame contact sheet and metadata, then a full source/destination listing
  with per-file verdicts.
- **CSV** — one row per source/destination pair, with checksums, media and
  camera metadata, and status. For spreadsheets and ingest scripts.
- **MHL** — Media Hash List 1.1, paths relative to the file's own directory so
  it travels with the media. Written per destination.
- **ASC MHL** — the format the ASC publishes and ARRI recommends. A numbered
  history in an `ascmhl/` folder with a C4-identified chain file, directory and
  root hashes, and every hash labelled `original`, `verified` or `failed`, so a
  delivery shows *where* in the chain a file stopped matching. Validated
  byte-for-byte against the reference implementation's worked example — see
  [`docs/ascmhl.md`](docs/ascmhl.md).
- **HTML** — self-contained; thumbnails inlined as data URIs, light and dark
  themes, no external requests.

Sidecars and proxies are shown with the clip they belong to rather than as
unrelated files, matched by stem. A clip that copies while a file belonging to it
does not is a job warning: a BRAW delivered without its `.sidecar` has silently
lost its grade.

## Generic data transfers

The copy engine has never been camera-specific: it streams the source once,
checksums it, writes N destinations in the same pass, evicts the page cache and
reads each copy back off the platter. Everything that made this a *camera* tool
— ffprobe metadata, contact-sheet thumbnails, the BRAW container check — sits in
a layer above it.

`--profile data` (or `--generic`) switches that layer off:

```sh
offloader offload \
  --source /mnt/instrument/run_1440 \
  --dest /archive/2026/run_1440 \
  --dest /nas/cold/run_1440 \
  --generic \
  --verify full \
  --hash sha256 \
  --report csv,ascmhl
```

Nothing is treated as a clip, ffmpeg is never invoked, and the run does not need
it installed, including the sidecar and proxy grouping above, which links a
file to the clip it belongs to by stem and would otherwise announce that
`capture.xmp` belongs to `capture.h5` on no more evidence than a shared name. What you still get is the whole point of the tool: every byte
read once and fanned out, both copies verified off disk, a checksum manifest
beside each one, and `offloader verify` to re-check the archive months later for
bit rot. The PDF, CSV, MHL, ASC MHL and HTML reports all render a plain file
listing — the per-clip metadata block simply does not appear.

This is a **one-way, write-once** transfer: the same model the tool has always
assumed, now stated for any large data rather than only camera originals. It is
deliberately not a sync tool — no two-way reconciliation, conflict resolution or
partial-file updates. See [`ROADMAP.md`](ROADMAP.md).

## The desktop app

```sh
offloader-gui          # or: offloader gui
```

![Preset mode: the drive panel, saved presets and the job queue](docs/images/app-preset-mode.png)

Two modes, switched from the header:

- **Preset mode** — saved workflows, each with its own destinations, checksum,
  verification depth, reports and colour. Drop a card straight onto a preset row
  to queue it, or pick both and press **Add to queue**. Sort by name, colour or
  how often a preset gets used.
- **Simple mode** — source, destinations and options on one screen, for a
  one-off where building a preset would be more work than the job.

![Simple mode: source, destinations and options on one screen](docs/images/app-simple-mode.png)

A preset is edited in three blocks, what it is, how it copies, what paperwork
it leaves:

<img src="docs/images/app-preset-editor.png"
     alt="The preset editor, grouped into Preset, Copying and Reports" width="430">

Down the left is the **drive panel**: every mounted volume with a capacity bar
(amber past 80 %, red past 95 %) and one-click *Source* / *Destination* buttons.
Volumes that look like camera media are badged `CARD` and sorted to the top —
detected by the marker directories cameras write (`DCIM`, `PRIVATE`, `XDROOT`
and friends) or by a root full of camera originals, since a Blackmagic card
writes clips straight to the root and a reader in a dock reports as a fixed
disk.

Along the bottom is the **queue**. Jobs run one at a time — offloads are I/O
bound, and running two at once against the same bus makes both slower and the
progress readout meaningless. Each row shows live throughput and ETA, and the
transport controls pause, resume, cancel, reprioritise, and open the reports
folder. Pause takes effect within one 8 MiB chunk; cancel deletes the partial
destination file rather than leaving something that looks complete. A source
that stops delivering bytes reads as `Stalled on …` with the time since the
last one, rather than a throughput figure that has quietly stopped being true.

Beside it, the **file list** for the selected job: every file with its size,
the source checksum and the destination's next to each other, and a doubled
check mark for a copy that was both written and read back (full verification).
A source-only job gets a single check and its summary says "verified in transit
(source only, not read back)": the bytes written matched the source, but the
destination was never re-read. Hashes are shown
head:tail (`3F2A:05D1`) because a prefix alone cannot tell a matching pair from
a near-miss; the full values are in the tooltip, along with every destination
path. Destinations that disagree with each other read `mismatch` — both copies
came from one read, so they cannot legitimately differ. This is the same
evidence the CSV and the PDF carry, in front of the person deciding whether to
reformat the card.

What each mark means: `✓✓` written and read back from the destination and the
checksums matched (the destination column is green only then); `✓` written but
not read back (source-only, or full verification whose cache eviction failed,
so the re-read may have come from memory); `≈` size matched but the algorithm
produced no checksum; `✕` failed, with no destination checksum shown; `⊘`
cancelled; `–` skipped. A source-only or no-verification job labels the column
"As written": that hash is of the bytes handed to the writer, not of the file on
disk. `mismatch` in red means a destination differs from the source or from
another destination. A cancelled job's summary reads "cancelled after 2 of 5
files", and a warning count in the header lists every warning in its tooltip.

Two guards run before anything is queued:

- **Duplicate offload protection.** The source's file listing — names and sizes,
  never contents — is fingerprinted and checked against past offloads. Re-pulling
  a card you already have gets a warning naming the earlier job and when it ran.
  Only successful offloads count; a cancelled attempt is a reason to run again.
- **Space and containment checks.** A destination inside the source is refused
  outright; one without room prompts before queueing.

Presets, history and settings live in `%APPDATA%\Offloader` (or
`~/.config/offloader`). A corrupt config file is treated as an empty one — it
must never stand between someone and their card.

## Data safety

The tool is held to one standard: someone reformats a card because it said
"Verified". [`docs/data-safety.md`](docs/data-safety.md) is the threat model —
what is guaranteed, what is not, and two real bugs that were found and fixed
(the engine could destroy the card it was copying, and a failed copy could
destroy the good archive copy it was replacing).

The short version:

- A destination equal to, inside, or duplicating another destination is refused
  by the engine, so the CLI, GUI and library callers cannot disagree about it.
- Files are written under a `.offloader-partial` name and only moved into place
  once complete and verified. A failed or interrupted copy never damages what
  was already there and never leaves a plausible-looking filename.
- `--verify full` evicts each file from the page cache before reading it back,
  because a read straight after a write is otherwise served from memory and
  proves nothing about the device.
- Empty files, and verifications that may have been served from cache, are
  reported as warnings rather than folded into a "Verified" verdict.
- Reads that fail for a transient reason are retried, and a file that only
  succeeded on a later attempt is reported — a card that needs retries today is
  a card to stop using.
- Destinations past Windows' 260-character limit use the extended-length path
  prefix. `offloader info` reports whether your machine needs it.

`offloader verify` catches a single flipped bit in a file whose size never
changed. Run it before erasing a card, and again on the archive months later to
catch bit rot.

## Blackmagic RAW

ffprobe returns an empty document for `.braw` — not an error, nothing — so a
general-purpose tool reports a filename, a size, and a placeholder icon.
[`docs/braw.md`](docs/braw.md) covers what this one does instead:

- **Metadata straight from the container.** Camera model and firmware, lens,
  reel/scene/take, good-take flag, resolution, compression ratio and bitrate,
  colour science generation and embedded LUT — 44 keys in all. Only the `moov`
  is read, so a 28 GB clip costs the same as a 5 MB one.
- **Thumbnails from the matching proxy.** Nothing but Blackmagic's SDK decodes
  BRAW, so the contact sheet comes from the proxy the camera wrote beside it
  (matched by stem). The report says so explicitly, because frames from a proxy
  are not evidence the original decoded.
- **A structural check checksums cannot do.** A clip whose recording was
  interrupted has no `moov` atom. It copies perfectly, verifies perfectly, and
  will not play. Every `.braw` is checked during the offload and a failure
  becomes a job warning — while the card is still in your hand.

## Documentation

| Document | What is in it |
| --- | --- |
| [`ROADMAP.md`](ROADMAP.md) | What is next, why, and what this will not become |
| [`docs/data-safety.md`](docs/data-safety.md) | Threat model: what is guaranteed, what is not, and the bugs behind each guarantee |
| [`docs/report-layout.md`](docs/report-layout.md) | Every coordinate of the PDF, measured off the reference report |
| [`docs/performance.md`](docs/performance.md) | Why not robocopy, with benchmarks and the confounds that made the first run worthless |
| [`docs/braw.md`](docs/braw.md) | Blackmagic RAW container parsing, proxy pairing, and the interrupted-recording check |
| [`docs/ascmhl.md`](docs/ascmhl.md) | ASC MHL v2.0, and how it was validated against the reference implementation |

## Library

The CLI is a thin wrapper. The engine is importable:

```python
from pathlib import Path
from offloader import engine
from offloader.models import VerificationMode
from offloader.reports import write_pdf

job = engine.run(
    Path("E:/"),
    engine.OffloadOptions(
        destinations=[Path("D:/video/A001")],
        verification=VerificationMode.FULL,
        algorithm="xxh3-64",
    ),
    progress=lambda e: print(e.stage, e.file_name),
)
write_pdf(job, Path("D:/video/A001/A001_Reports/JobReport.pdf"))
```

`engine.run` returns a `Job`, which is the single input every report writer
takes. `engine.rescan` builds the same structure from an existing tree, which is
what makes the report layer testable without moving bytes. A rescan reads the
destination back: it hashes the bytes, marks a copy Verified only on a match,
records a missing file as failed ("missing at destination"), and labels the job
Full verification only when every present destination was hashed.
`offloader report` exits 1 if any file failed.

## Development

```sh
pip install -e ".[dev]"
pytest                      # 629 tests
pytest --fuzz               # same suite, 3000 examples per property (~2 min)
ruff check src tests
pytest --cov=offloader --cov-report=term-missing
```

629 tests at 87% line coverage. They cover formatting against the reference's
exact strings, checksum vectors and streaming equivalence, copy/verify
behaviour including simulated destination corruption, pause/resume/cancel
concurrency, retry discrimination, BRAW container parsing, ffprobe parsing,
preset and history persistence, card detection, PDF geometry read back with
PyMuPDF, the CLI, and the GUI.

The GUI tests run on Qt's offscreen platform and drive the real queue
controller — the worker thread actually copies files — so they cover the wiring
between interface and engine, not just that the modules import.

Where a format has a reference implementation, the tests are pinned to *its*
output rather than to a reading of the spec: ASC MHL manifests are diffed
against the ones `ascmitc/mhl` ships, and the BRAW parser is checked against a
real camera file when one is present.

### Property-based testing

`tests/test_fuzz.py` uses [Hypothesis][hyp] to assert invariants over generated
input rather than over a handful of fixtures. Filenames come off camera cards,
which in practice means any Unicode at all — accented takes, CJK slates, emoji
from a naming macro, and the occasional control character from a corrupt
directory entry.

The properties worth knowing about:

- Every report writer survives arbitrary filenames. The PDF must never draw
  outside the page; the CSV must keep its column count whatever commas, quotes
  or newlines a name contains; the MHL must stay parseable; the HTML's element
  set must not change with input.
- Chunked hashing equals whole-buffer hashing for every algorithm at arbitrary
  chunk boundaries — the engine's boundaries fall wherever a read lands.
- `sanitize()` always returns a legal filename, and `build()` never collides
  with a name already taken.
- Presets survive a JSON round trip, and load from arbitrary garbage without
  raising — a hand-edited or version-skewed config must not brick the app.

This found a real bug: XML 1.0 cannot represent most C0 control characters even
as character references, so a control byte in one filename produced an MHL that
no parser would read — stranding verification of the entire delivery, not just
that file. Names are now sanitised into the XML character range.

[hyp]: https://hypothesis.readthedocs.io/

## Roadmap

[`ROADMAP.md`](ROADMAP.md) is prioritised by one question — does this make the
"Verified" verdict more trustworthy? — and every item on it comes from a limit
already documented in `docs/`, not from a wishlist. It also says what this
deliberately will **not** become.

Nearest up: making `--skip-existing` compare checksums rather than sizes,
writing `previousPath` so a rename survives a generation, and a lock file so two
instances pointed at one destination know about each other.

## Contributing

Issues and pull requests are welcome. [`CONTRIBUTING.md`](CONTRIBUTING.md)
covers the setup, how to fake camera hardware in tests, and the one rule that
shapes everything else: **someone reformats a card because this tool said
"Verified"**, so anything touching the copy or verification path needs a test
that fails against the old code.

Found data loss or a wrong verdict? Please read [`SECURITY.md`](SECURITY.md) and
report it privately first.

- [Code of conduct](CODE_OF_CONDUCT.md)
- [Changelog](CHANGELOG.md)

## Licence

MIT. Not affiliated with or endorsed by Imagine Products, Inc.; ShotPut Pro is
their trademark. This project interoperates with the report format, it contains
none of their code or artwork.
