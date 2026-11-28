# Changelog

Notable changes to this project. Format follows [Keep a Changelog][kac]; this
project uses [semantic versioning][semver].

[kac]: https://keepachangelog.com/en/1.1.0/
[semver]: https://semver.org/spec/v2.0.0.html

## [Unreleased]

### Added

- **An Explorer right-click entry: `offloader shell --install`.** Adds "Offload
  this card" to a drive's context menu and "Offload this folder" to a
  directory's, each opening the app with that path already in the source field.
  Written under `HKEY_CURRENT_USER`, so it needs no administrator and touches
  no other account, and removed again by `--uninstall`. Windows 11 lists
  registry verbs under "Show more options", which the command says rather than
  leaving the operator hunting a menu that looks like it failed to install.
  The command passes `"%V\."`, not `"%V"`: a drive root expands to `E:\`, and
  Windows argument parsing reads `\"` as an escaped quote, so the app would have
  received `E:"` and opened without selecting the card.
- **An icon, drawn rather than shipped.** The filmstrip from the PDF header,
  rendered to a multi-size `.ico` (16 to 256, simplifying as it shrinks) with
  `zlib` and `struct` — no Pillow, no new dependency and no binary artwork in
  the repository. The desktop app now uses the same mark as its window icon,
  built in memory, so the shell entry, the window and the report header finally
  agree on what this tool looks like.
- **A file list beside the queue, showing both checksums.** The interface could
  say a job was "Verified" but never showed the evidence — the source hash and
  the destination's, per file — which was only in the CSV and the PDF. The
  selected job's files now sit next to the queue: size, both hashes head:tail
  (`3F2A:05D1`, because a prefix cannot distinguish a match from a near-miss),
  the full values and every destination path in the tooltip, and a doubled
  check mark for a copy that was written *and* read back. That mark depends on
  the job's verification mode: a source-only job, whose "verified" never reads
  the destination, shows a single check and a summary that says so.
  Destinations that
  disagree with one another read `mismatch` rather than showing the first and
  hiding the rest.
- **A stall is reported instead of looking like a slow link.** A hung network
  handle raises nothing — it just stops returning bytes — so nothing could be
  retried and the job sat at a stale throughput figure. Source reads are now
  taken in 1 MiB sub-reads and timed: a gap past `--stall-after` (15 s by
  default) reports a `stalled` stage, the queue shows "no data for 34s" in
  place of a rate that has stopped being true, and the file is named in the
  job's warnings afterwards. Timing *bytes* rather than chunks is what makes it
  trustworthy — an 8 MiB chunk over a degraded link legitimately takes half a
  minute, and a chunk-granularity timer would call a working copy stalled.

  The duration shown counts from the last byte, not from the warning. The first
  report only fires once the threshold has already passed, so timing it from
  there displayed "no data for 0s" on a source that had been silent for fifteen
  seconds, and stayed that far short for as long as the outage lasted. That
  figure is what someone reads to decide whether to go and look at the cable,
  so the engine carries the silence it has already measured and the queue
  backdates its clock by it.

### Changed

- **Full verification is the default.** The read-back is the only mode that
  proves what is on the destination device, and the default should be the one
  whose "Verified" means the most. Applies to the engine's options, new
  presets, Simple mode and the CLI's `--verify`; `source-only` remains one
  flag or one dropdown away for the run that is racing a deadline. The cost
  is one extra read of each copy at the destination's own read speed.
- **Jobs offloaded from a card's root are named after the volume label.** A
  root has no folder name, so the job, and every report named after it,
  was called "Offload". It is now called what the operator calls the card:
  the label, e.g. "A003". Applies to the engine, the queue's naming
  templates (`{card}`), and Simple mode's placeholder.
- **The PDF's document title carries the route and the date.** A stack of
  reports in a file manager all read "Offload Job Report"; the title is now
  "A003 Job Report, E:\ → D:\skate video, 2026-08-09".

### Fixed

- **The file list no longer implies stronger evidence than the engine
  produced.** A cancelled job's summary says "cancelled after 2 of 5 files"
  instead of "verified 2 of 2". A full verification whose page cache could not
  be evicted (`Job.cache_eviction_failed`) shows one check and says the
  read-back could not be confirmed. A checksum of "none" shows `≈` and
  "size-checked", not a double check. The destination column is green only for
  a verified, read-back, checksummed match; failed destinations show no
  checksum; a source-only or unchecked job labels the column "As written";
  a source/destination difference reads `mismatch` in red; warnings are
  counted in the header with the list in a tooltip; C4 identifiers keep their
  case when abbreviated.
- The stalled stage now clears as soon as bytes resume on a slow link, instead
  of staying up until the whole 8 MiB chunk has assembled.
- Time spent paused no longer counts toward the stall watchdog, so resuming a
  healthy copy no longer reports a stall.
- **A source on a network share survives its session dropping.** The retry
  machinery reopened a dead handle and resumed from the last delivered chunk
  already; the classifier just did not recognise a dropped SMB session as
  transient, so the retry never fired and the file failed outright. The
  network-mount codes now qualify — including `ERROR_UNEXP_NET_ERR`, which
  Explorer reports as **0x8007003B** before abandoning the whole transfer, and
  `ECONNRESET`, `ENETRESET`, `EPIPE` and `ESTALE` on a POSIX mount. Observed
  offloading from a NAS over a VPN link: the path pings clean either side of
  the drop, which is exactly why the retry is worth making. Recovery costs one
  re-read of the chunk in flight.
- **A cancel is noticed while a read is hung.** The consumer blocked on the
  chunk queue without a timeout and teardown then joined the reader thread
  without a deadline, so cancelling a job whose source had stopped responding
  waited for the operating system's timeout — the very thing the operator was
  trying to escape. The queue is polled, the checkpoint is checked while
  waiting, and a reader still blocked after a second is left behind: it is a
  daemon holding one source handle, which it closes itself.
- **`offloader report` and `engine.rescan` now read the destination back.**
  They used to mark every present file Verified without hashing it. They now
  hash the destination bytes and mark a copy Verified only on a match, record a
  destination file that is gone as failed ("missing at destination"), and label
  the job's verification Full only when every present destination was hashed.
  `offloader report` exits 1 if any file failed.
- **A copy that did not arrive can no longer verify from its manifest.** A
  failed or cancelled copy is still listed, so the manifest never reads as
  complete, but with the source checksum rather than the destination's own,
  and ASC MHL labels it `failed` instead of `original`. A later
  `offloader verify` of that destination fails.
- **Pause and cancel stay responsive during retry waits.** The back-off between
  attempts no longer sleeps through a pause or cancel request.
- **`offloader verify` handles unlisted files, junk and glob characters.** Files
  the manifest does not list are reported as unlisted (informational, not a
  failure) and are not hashed. OS junk files (`.DS_Store`, `._*`, `Thumbs.db`)
  are ignored, and a job name containing `*`, `?` or `[` is recorded as an
  escaped ignore pattern rather than matching unrelated files.
- **A cancel during a second destination's reread left the file reading as
  Verified.** Only the destinations already promoted were recorded, and a
  file's status is its weakest recorded copy, so the copy that was never made
  could not lower it. The missing copies are now recorded as cancelled.
- **`offloader verify` stayed silent when it could not evict the page cache.**
  The offload warns that a read-back may have come from memory; verify
  discarded the same result. It now reports the same warning.
- **Pause and cancel are honoured during rereads.** A cancel issued during the
  `--paranoid` source reread or the full-verification destination reread was
  ignored, and the file was promoted and reported Verified. Both rereads now
  check for pause and cancel at every chunk, and a cancel discards the partials.
- **A report directory more than one level down failed its own verification.**
  The writer records a relocated report directory as a relative path, so
  `--report-dir` two levels below the destination was recorded as
  `delivery/reports`. That matched neither the whole path nor any single
  component of `delivery/reports/JobReport.pdf`, so the verifier folded the
  report it had just written into the recomputed directory hashes and an
  unchanged delivery failed. Recorded exclusions now carry down to everything
  beneath them, which also repairs manifests already on disk. A file arriving
  anywhere else is still caught.
- **A reopen that failed spent the offload rather than an attempt.** Recovery
  ran where the retry loop invokes it outside the clause that catches `OSError`,
  so a source that did not come back on the first reopen escaped with most of
  its budget unspent, and the failure closed the whole-file retry as well. A
  reader that is briefly off the bus now costs one attempt of the chunk's own
  budget, and the chunk resumes at its own offset.
- **Originals filed under a folder called `Proxy` were reported as belonging to
  another clip.** The classification read the folder name alone, so a card that
  happens to file camera originals there had every one of them treated as a
  companion of whatever shared its stem. A proxy now has to be a proxy container
  as well, which is all the proxy search ever looks for.
- **A decoder ffmpeg lacks is probed once per job, not per clip.** Extracting
  thumbnails from BRAW with a stock ffmpeg fails identically for every clip;
  each one still paid four doomed process spawns. The first clip of a suffix
  that produces no frames now marks that suffix dead for the rest of the job
  (camera proxies, being ordinary MP4/MOV, are unaffected).

- **The queue's throughput and ETA measure the last five seconds, not the life
  of the job.** The old figure was `bytes / total elapsed`, which folds the
  pre-copy card scan and every between-file probe stall into the number
  forever, a real offload read 3.5 MB/s while clips were demonstrably flying
  past, and the ETA was wrong in the same direction. The rate now comes from a
  trailing window, decays visibly during a stall instead of freezing, and
  survives the copy→verify counter reset.

- **The drive panel no longer waits on the slowest network share.** Volume
  probes run concurrently instead of serially, the refresh costs the slowest
  probe, not the sum, and local drives are delivered before network shares,
  so the card reader next to the machine never queues behind an SMB
  round-trip. While the shares are still answering, the rows from the last
  scan stay up rather than flickering out, and the Refresh button says
  "Scanning…" instead of looking like a button that does nothing.
- **A running job is visible as one.** The queue panel now carries a summary
  line, stage, current file, percent, live rate and ETA, instead of leaving
  the evidence in a thin strip of 30 px rows. The progress bar gained a
  percent label and colours that survive the row being selected (the running
  row is auto-selected, and an accent bar on the accent selection was
  invisible on exactly the row that mattered). The rate and progress columns
  are fixed-width, so updating values no longer shove the numbers being read.
  A once-a-second repaint lets the displayed rate visibly decay during a
  stall instead of freezing at its last healthy value.
- **Simple mode's form rows no longer clip.** Inputs and checkboxes declare
  the height their styling actually needs; at fractional display scales
  (125%) the computed hint fell short and every field's text was sliced at
  the bottom.

### Added

- **"Start offload" says "Add to queue" when that is what it does.** Jobs run
  one at a time; while one is running the button enqueues, and the ready line
  says the job runs after the current one.
- **Checksum pickers say what the choice costs.** MD5 sat in the same list as
  XXHash3-64 looking like an equal choice; on the copy path, where every byte
  is hashed once per stream, it is ~40x slower and can cap copy speed. The
  desktop pickers, `--hash` help and `offloader info` now carry a speed note
  per algorithm ("fastest", "~40x slower, legacy compatibility only", …).

- **A `data` profile for generic large-data transfers.** The verified copy
  engine was never camera-specific — it reads every byte once, checksums it,
  fans it out to N destinations and reads it back — but the metadata layer
  assumed camera originals. `--profile data` (or the shorthand `--generic`)
  turns that layer off: no ffprobe, no thumbnails, no BRAW check, so a dataset,
  disk image, render output or backup is copied, checksummed, verified and
  documented (CSV, MHL, ASC MHL, PDF, HTML) with nothing depending on ffmpeg.
  The default stays `media`, so the camera-card workflow is unchanged. The
  profile is a first-class field on `OffloadOptions`, `Job` and saved presets,
  and is selectable in the desktop app's Simple mode and preset editor. This is
  a one-way verified transfer, not two-way sync — see `ROADMAP.md`.
- **`--paranoid` reads every source file twice and compares.** The gap it
  closes: a read that returns wrong bytes *without raising*. The checksum is
  computed from whatever came back, so the destination faithfully matches a
  corrupted source and verifies clean at every level, file hashes, directory
  hashes, the lot. Nothing but reading twice can see it. A disagreement is
  retried rather than adjudicated, because there is no basis for deciding which
  read was the true one; a source that will not read the same twice fails the
  file and leaves nothing behind. The page cache is dropped before the second
  read, and the job says so when it could not be, since a re-read served from
  memory compares the first read against itself. Costs a full second pass, which
  is why it is opt-in.
- **Sidecars and proxies are grouped with the clip they belong to.** A
  `.sidecar` carries a BRAW's grade; delivered without its clip it is nothing,
  and a clip delivered without it has silently lost the grade. Matching is by
  stem, reusing what proxy pairing already did, and an ambiguous stem is left
  unlinked rather than guessed at. A clip that copies while a file belonging to
  it does not is now a job warning instead of two rows twenty lines apart. The
  HTML report shows them together and the CSV gains a `Companion Of` column.
  Media profile only: a companion is a file belonging to a *clip*, and under
  `--profile data` nothing is a clip, so a dataset is not told that
  `capture.xmp` belongs to `capture.h5` on the strength of a shared stem.
- **`offloader verify` now re-checks the ASC MHL directory hashes**, which were
  written from the start and never read back. A rename or a moved file leaves
  every individual file hashing exactly as recorded, so no file-level check can
  object to it; the structure hash exists precisely to catch that, and now does.
  Content matching while structure does not is reported as `RENAMED`, which is a
  much stronger statement than the "not in manifest" line it used to produce.

  Directory hashes are recomputed over the files the manifest lists, honouring
  its own `ignore` patterns; files it does not list are never hashed. Directory
  hashes that a failed file already accounts for
  say so rather than repeating themselves up to the root.

  A manifest now records where the job's reports went, alongside `ascmhl`. They
  are written into the destination after it, so they are on disk when a verifier
  recomputes but were never in what it recomputes against, without the pattern,
  a card that had just been copied reported its own `JobReport.pdf` as a change
  to the tree. The path is recorded rather than the conventional name, since
  `--report-dir` moves it; histories written before it was recorded are read with
  `*_Reports` allowed for.

### Changed

- **The preset editor is grouped into Preset, Copying and Reports.** Sixteen
  fields in one flat column read as a wall, and the two or three bearing on any
  given change were never next to each other. Checkboxes now sit together under
  one label instead of each taking a blank one, `Job name` is called `Job name
  template` to distinguish it from Simple mode's literal job name, and
  `Skip files already present at matching size` carries a tooltip saying what it
  does not compare.
- **A transient read failure is retried at the chunk that failed, not by
  restarting the file.** Recovering a bad sector near the end of a 79 GB clip
  used to mean re-reading all 79 GB; it now costs one 8 MiB re-read. This turned
  out not to need the hasher rewind it looked like it would: a chunk is only
  hashed once it has been delivered whole, so a failed read has produced no
  state to unwind. The source is reopened and sought back to the failed offset,
  since a reader that dropped off the bus needs its handle re-established.
  Writes still restart the whole file, a write that fails part-way leaves the
  destination at a length the copy loop does not know. Once a chunk has had
  every attempt the policy allows, the whole-file retry no longer repeats them
  against the same fault.
- **A verify report that failed only on its directory hashes says so first.**
  It used to open with the file tally, `3 checked: 3 ok`, on a report that did
  not pass, which reads as a pass to anyone scanning. That combination is now
  stated as what it is: the bytes are intact and the tree is not. Reports with
  file failures are unchanged; they already led with them.
- **Recovered reads are reported once per file, not once per chunk.** A card
  failing over a contiguous stretch produced one warning every 8 MiB, burying
  every other warning in the job. A single bad sector still names its offset
  exactly, because there the byte is the useful fact; a run of them is bounded
  by the first and the last, because there it is not.

### Fixed

Found by adding CI on Linux and macOS — the suite had only ever run on Windows.

- **A preset with explicit nulls loaded unusable.** `dict.get(key, default)`
  returns None when the key is present with a null value, so a hand-edited or
  version-skewed `presets.json` produced a preset whose algorithm was None,
  which crashed when the job ran. Every field now falls back on missing *or*
  null. Caught by the property tests.
- **macOS badged the boot drive as a camera card.** The system volume also
  appears as `/Volumes/Macintosh HD`, a firmlink to `/`, so the system-volume
  guard missed it by string comparison — and macOS has a `/private` directory,
  which is an AVCHD marker. Volumes are now compared resolved and deduplicated.
- **The page-cache warning repeated once per file on macOS**, which has no
  `posix_fadvise`, burying the warnings that were about actual media. Now said
  once per job.
- **BRAW timing could have been read off the audio track.** `_read_timing` took
  the first track carrying samples, which worked only because every file to hand
  listed `vide` first. A real clip also has a `soun` track whose sample count is
  one per *audio* sample — 34,242,000 for an 11-minute take — so an audio-first
  file would have reported 34 million "frames" and a duration to match. The
  video track is now chosen by handler type. Found by running the parser over
  510 real clips, 2.84 TB, from two camera bodies.

### Changed

- ASC MHL v2.0 output, C4 checksums, retry on transient read failures, and
  Windows long-path support all landed after 0.1.0 was tagged and will ship in
  the next release.

## [0.1.0] — 2026-08-07

First release. Engine, CLI, five report formats, and the desktop app.

### Added

- **Offload engine.** Reads source bytes once and fans them out to every
  destination in the same pass, hashing source and each write in flight.
  Overlapped read-ahead so reads and writes do not serialise. Cooperative
  pause, resume and cancel.
- **Three verification depths.** `none`, `source-only`, and `full`, which
  re-reads each destination off disk after evicting it from the page cache.
- **Checksums.** xxh3-64 (default), xxh3-128, xxh64, xxh64be, MD5, SHA-1,
  SHA-256, and C4 (SMPTE ST 2114).
- **Reports.** PDF laid out to match ShotPut Pro's `JobReport.pdf` — geometry
  measured from a reference document and asserted in tests — plus CSV, MHL 1.1,
  ASC MHL v2.0, and self-contained HTML.
- **`offloader verify`.** Re-checks a tree against its manifests and exits
  non-zero, so a format script can gate on it. Catches a flipped bit in a file
  whose size never changed.
- **Blackmagic RAW.** ffprobe returns nothing for `.braw`, so metadata is read
  from the container: camera, lens, reel/scene/take, compression, colour
  science, and 40 more keys, reading only the `moov`. Thumbnails come from the
  matching proxy. Every clip is checked for the missing `moov` atom that an
  interrupted recording leaves behind.
- **Desktop app** (PySide6). Preset and Simple modes, job queue with
  pause/resume/priority, drive panel with camera-card detection, preset colour
  coding, auto-naming, and duplicate-offload protection.
- **Retry on transient read failures**, restricted to errors with a plausible
  transient cause. A file that only succeeded on a later attempt is reported.
- **Long-path support** on Windows for destinations past 260 characters.

### Fixed

These were found by attacking the code rather than by reasoning about it, and
each is a regression test now.

- **The engine could destroy the card it was copying.** A destination equal to
  the source truncated each source file before reading it, then recorded the
  checksum of the resulting empty file. It ran under the strictest verification
  setting.
- **A failed copy destroyed the good copy it was replacing.** Destinations were
  truncated up front, so a read failure afterwards had already taken out the
  previous archive copy.
- **An interrupted copy left a file with the right name and the wrong length** —
  the artefact that survives both a visual check and a size-only comparison.
- **`full` verification compared memory with memory.** A read straight after a
  write is served from the page cache.
- **A control character in a filename produced an unparseable MHL**, stranding
  verification of an entire delivery over one bad name. XML 1.0 cannot represent
  most C0 controls even as character references.
- **MHL recorded absolute paths**, so a manifest broke as soon as the tree moved
  or the drive changed letter.
- **A manifest was written only beside the first copy**, leaving the second with
  nothing to re-verify itself against.
- **ASC MHL dropped `failed` entries** instead of recording them — destroying
  the evidence the format exists to carry.
- **A deadlock in the copy read-ahead**, where a full queue at end-of-file
  dropped the sentinel and the consumer blocked forever.
- **A lifetime race in the drive panel**, where a scan task's signals object
  could be collected while the pool thread still held it.

### Known limits

Stated in full under "What is still not protected" in
[`docs/data-safety.md`](docs/data-safety.md). In brief: drive and controller
caches can still defeat read-back verification; `--skip-existing` compares size
rather than checksum; concurrent instances are not coordinated; ASC MHL
directory hashes are written but not re-verified; and BRAW decoding needs
Blackmagic's SDK, so thumbnails require a proxy.

[Unreleased]: https://github.com/owenpkent/offloader/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/owenpkent/offloader/releases/tag/v0.1.0
