# Not losing footage

The standard this tool is held to: **someone reformats a card because it said
"Verified".** Everything below follows from that. A tool that merely copies
files can be wrong and waste an hour. A tool that certifies copies can be wrong
and destroy the only take.

ARRI puts the failure mode plainly — the way productions lose data is that
"missing or corrupt files weren't noticed before the original recording media
was erased."

## Two bugs that were really there

Both were found by attacking this codebase rather than by reasoning about it,
and both are now regression tests in `tests/test_data_safety.py`.

### 1. The tool destroyed the card it was copying

Pointing a destination at the source — `--source E:\ --dest E:\ --flat`, or a
mis-clicked folder — produced this:

```
source clip before: 110,000 bytes
source clip after :       0 bytes
checksum recorded : 2d06800538d394c2      <- xxh3-64 of nothing at all
```

The copy opened every destination with `"wb"`, which truncates. When the
destination *was* the source, the original was gone before a single byte had
been read. The reader then read an empty file, and the empty-file checksum was
dutifully recorded as the clip's.

It ran under `--verify full`, the strictest setting available.

**Fix.** `engine.assert_safe_destinations()` refuses a destination equal to or
inside the source, and refuses two destinations that resolve to the same
directory. `_copy_fanout` independently refuses to write to a path that is its
own source. The check lives in the engine, not the interface, so the CLI, the
GUI and library callers all get it — previously only the GUI checked, and the
CLI had nothing.

Comparing resolved paths is not enough on its own. POSIX `realpath` keeps the
case a path was typed in, so on APFS or exFAT `--source /Volumes/A001 --dest
/Volumes/a001` passed both checks; each staging file was written beside its
clip, and promotion replaced the clip with its own copy. Everything read
Verified and nothing existed off the card. A bind mount or a substituted drive
hides an alias from `realpath` on any platform. So destinations are also
compared with the source, and with each other, by identity (device and file
id): a destination that is the source, a destination with the source among its
existing ancestors, and two destinations that are one folder are all refused.
A destination that does not exist yet is judged by its nearest existing
ancestors. Those ancestors are taken from the effective path, with links and
`..` parts resolved, not from the spelling: `card/../backup` is the sibling
folder `backup` and is copied to, while `card/../card` and
`backup/../card/inner` still resolve into the source and are refused.

A safe destination root can still hold a folder that leads back into the
source: `dst/Clips` as a junction or symlink to `src/Clips`. Before anything is
staged or created in a folder, the copy checks that folder, by resolved path
and by identity along its existing ancestors, and refuses one that is or is
inside the source. A refused file fails at every destination with the reason,
so the job reads Failed, and nothing is created for it. `_copy_fanout`'s own
check now compares the staging path *and* the final name it will be promoted
to, by resolved path and by identity. Filesystems that report a file id of 0
are judged by resolved path alone.

### 2. A failed copy destroyed the good copy it was replacing

Re-running an offload over an existing archive, with the card failing partway:

```
existing archive copy: 66,000 bytes
after failed copy    :      0 bytes
job reports          : Failed
```

The destination was truncated up front, so by the time the read failed, the
previous good copy was already gone. The job correctly reported failure — after
destroying the data.

**Fix.** Files are written to `<name>.offloader-partial`, verified there, and
only then moved into place with `os.replace` (atomic within a filesystem). A
failed, cancelled or interrupted copy deletes its partial and never touches what
was already there.

This closes a second hazard too: an interrupted copy used to leave a file with
the *right name* and the wrong length. That is the most dangerous artefact an
offload tool can produce — it survives a visual check, and it survives a
size-only comparison on the next run.

Cleanup deletes staging files and promotion replaces them, which is only safe
while no real final file carries the suffix. So a source file whose name ends
in `.offloader-partial` (compared case-insensitively) is never copied. It is a
leftover from an interrupted offload, typically on a shuttle drive being
offloaded again. It used to be copied like any other file, under a final name
that a later file's staging name could equal; that file was then truncated or
deleted after being reported Verified. Each one found by the scan is named in
a job warning saying it was not copied. It does not fail the job and has no
manifest entry: it is not card content, and an unhashed entry could never be
answered by a rerun. The scan applies the rule, so the copy, `report` and the
app's duplicate-card check all see the same file list.

A timeline selection is different, because every entry in it was chosen. One
whose source name or requested final name carries the suffix is never copied
and never skipped silently: it stays in the job as a file that failed at every
destination, with the reason, so the job reads Failed, the CLI exits 1, and
the manifest lists it. The rest of the selection is still copied and verified.

A file already sitting at a staging name at a destination is treated as this
tool's own leftover from a run that was killed mid-copy, and the next copy of
that file stages over it, as it always has. That is what keeps a crash from
stranding dead bytes on the destination. **Limit:** a version before this rule
could copy a leftover from a source and promote it under its staging name. If
such a file is still at a destination, a later copy of the file it shadows
(`x.mov` for `x.mov.offloader-partial`, in the same folder) overwrites it, and
the earlier manifest that listed it then fails `verify` as missing.

## What "verified" actually means

Three modes, and it is worth being precise about what each proves.

| Mode | Reads | Proves |
| --- | --- | --- |
| `none` | source once | nothing |
| `source-only` | source once | the bytes written matched the bytes read |
| `full` (default) | source once, destination again | the bytes **on the destination** match the source |

`source-only` hashes the source as it is read and hashes each buffer as it is
handed to `write()`. It catches corruption in transit. It cannot catch anything
that happens after the write call returns.

### The page-cache problem

`full` mode re-reads the destination — but a file read straight after being
written is normally served from the page cache. That compares memory with
memory and proves nothing about the device. Microsoft's own guidance is explicit:
data read back "may end up being read out of the disk cache, in which case
you're not actually verifying physical media."

So the read-back is now preceded by `integrity.evict_from_cache()`, which opens
the file briefly with `FILE_FLAG_NO_BUFFERING` on Windows (whose documented side
effect is evicting that file) or `posix_fadvise(DONTNEED)` elsewhere. If the
eviction fails, the job records a warning rather than quietly claiming a
guarantee it did not deliver.

**Honest limit:** this removes the operating system from the path. A drive or
RAID controller with its own volatile cache can still serve the read from there.
Eviction is a large improvement, not a proof of what is on the platter.

### Checksums

xxHash is not cryptographic. That is the right trade here — the threat is
accidental corruption, not a forger — and it is fast enough to be free next to
the I/O. If the requirement is tamper evidence rather than integrity, use
`--hash sha256`.

## Re-verifying later

An offload verifies at the moment it happens. Bit rot, a failing drive, and a
bad cable on the way to the archive all happen afterwards. That is what the MHL
manifest is for, and why `offloader verify` exists:

```sh
offloader verify D:\video\080426\A001
```

It re-hashes every file the manifest lists, compares, and exits non-zero if
anything is off — designed to be the gate a format script checks:

```
  3 checked: 1 mismatch, 1 missing, 1 ok
  MISMATCH  ...\Clips\A001_C001.mov
            expected 41e3b7200d21e67c
            actual   ea585f5aa8bb784c
  MISSING   ...\Clips\A001_C002.mov

NOT VERIFIED — do not erase the source
```

A single flipped bit, with the file size unchanged, is caught. Nothing but a
checksum finds that.

It also reports files present on disk that the manifest does not list, and it
evicts each file before reading so a freshly written tree is read off the device,
and warns when the eviction failed, since the verdicts then say nothing about
the device. The unlisted-file scan starts at the root the manifest belongs to (the folder
holding `<name>_Reports`), not at the common folder of the files it lists, which
for a one-file manifest was the file itself and found nothing.

Unlisted files are a diagnostic, not a failure. What makes a missing clip fail is
that the manifest lists it; see "A manifest lists what did not arrive" below.

Where the manifest is an ASC MHL history, the directory hashes are recomputed
too, and they catch the one class of change no checksum can. Rename a clip and
every file still hashes exactly as recorded, the bytes did not move. The
structure hash folds each name in with its hash, so it does not agree:

```
  3 checked: 1 missing, 2 ok; 2 of 2 directory hashes differ
  MISSING   ...\Clips\A001_C001.mov
  CHANGED   (root)
            the bytes under this directory are not what was recorded
  CHANGED   Clips/
            the bytes under this directory are not what was recorded
  not in manifest: ...\Clips\A001_C001_take2.mov

NOT VERIFIED: do not erase the source
```

The listed file is missing, so the verdict fails, and the new name is shown
beside it. Whether a rename matters depends on the delivery: a tree whose bytes
are intact but whose names are not is still wrong to hand to an archive that
will look for them by path. The verifier does not hash the unlisted file, so it
does not prove the bytes are unchanged under the new name.

Directory and root hashes cover only the files the manifest lists, as the
writer's did. Files the manifest does not list are never hashed, and are
reported as "not in manifest" without failing the verdict, so a root shared with
another card or an archive is neither a false NOT VERIFIED nor a full re-read.
The consequence is that something added to a managed folder is mentioned but
does not change a directory hash. OS junk the engine never copies (`.DS_Store`,
`._*`, `Thumbs.db`, `desktop.ini`) is not mentioned at all.

### The manifest has to travel

An MHL that records absolute paths is useless the moment the drive gets a
different letter or the tree moves. This was broken here: reports live in
`<name>_Reports/` while the media sits one level up, so `Path.relative_to`
failed and silently fell back to absolute paths. Entries are now relative, like
`../Clips/A001_C001.mov`, so the manifest works wherever the tree is mounted. The
relative path is computed lexically: `os.path.relpath` goes through Windows'
path normalisation, which would record `clip.mov.` as `clip.mov`.

A manifest is also written **per destination**, always inside that destination
(`<dest>/<name>_Reports/JobReport.mhl`), so each copy can be verified on its own.
One that lives only with the first copy cannot re-verify the second, and the
second copy is the one that exists precisely so it can be checked independently.
`--report-dir` moves the PDF, CSV and HTML. It receives a manifest only for the
destination it sits inside, if any. It used to receive destination 1's manifest
even when it sat inside destination 2, which then skipped its own: `verify` on
destination 2 re-hashed destination 1's copy and passed while its own copy was
corrupt.

### A folder is verified only by what is inside it

`verify D2` checks every manifest found under `D2`, and a manifest's paths
were never confined: one listing `D1`'s files, by absolute path or a run of
`..`, made `verify D2` hash `D1` and say VERIFIED about a folder it never read.
When `verify` is given a folder, an entry that resolves outside that folder now
fails as `OUTSIDE` and is not read, with the advice to verify the folder the
manifest describes or to name the manifest file itself. The check is on the
path as it would be opened (`..` resolved the way the long-path helpers
resolve it), not through links, so a destination reached through a junction
or a mapped drive still counts as itself.

Naming a classic manifest file directly is unconfined: its entries go wherever
its paths say, which is what an old manifest written to a separate report
folder, or one carrying absolute paths, needs. An ASC MHL path is always
confined to its history's root, the folder holding `ascmhl/`, file or folder,
because the format defines its paths as relative to it.

Nothing this tool writes is affected: a classic manifest always sits inside its
own destination and lists `../` paths that stay there, and a `--report-dir`
outside every destination receives no manifest. Pointing `verify` at a
`<name>_Reports` folder itself, rather than the destination holding it, now
fails as `OUTSIDE` instead of checking the media one level up.

### A manifest lists what did not arrive

A manifest used to list only the files that copied. A clip that failed was
simply absent, so `verify` on that destination checked everything it was told
about and said `VERIFIED`, and a format script gated on it would have erased a
card holding a clip that was never copied.

Every file the job scanned is now listed for each destination:

- A copy that failed is listed with the *source* checksum when one was taken,
  so `verify` reports it missing or mismatched. When none was (the source could
  not be read), it is listed with no checksum, which `verify` reports as
  `no hash` and fails. In ASC MHL the entry is labelled `failed`, or is a bare
  path with no hash.
- Files a cancelled job never reached, and folders the scan could not list, are
  listed with no checksum for the same reason.
- Files skipped by `--skip-existing` are **not** listed: nothing re-read them,
  and listing them would certify bytes nobody checked.

An unhashed entry has nothing to pass against, so on its own it keeps failing.
After a failed run has been resumed, its manifest still lists the files it could
not read. When `verify` checks a folder, such an entry is **superseded** if a
newer manifest for the same destination root lists the same path with a hash,
that file matches it now, and the two entries can be tied to the same source
(the same recorded size and last-modification date, or, for an entry that
records neither, the same job name). The entry is printed as `superseded by <manifest>`, not
dropped, and the older manifest passes only if nothing else in it failed.

Supersession runs one way only:

- Only an entry with no hash can be superseded. A hashed entry is never
  answered by a later manifest, so a copy corrupted since an earlier run still
  fails on that run's manifest, whatever a later run recorded.
- The size and date must agree because a path alone does not say which card a
  file came from. Both are the *source* file's, so a rerun of the same card
  records the same pair. Card A002 offloaded into the same root after card
  A001 failed has its own `Clips/C0001.MXF`; without the check its manifest
  answered A001's unhashed entry, and the tree read VERIFIED with A001's clip
  never copied. Dates are compared as instants, so the same moment written
  with a different UTC offset (MHL 1.1 writes local time, ASC MHL writes UTC)
  matches, and a date with an offset never matches one without. An entry that
  records one of the two and not the other is not superseded.
- A file a cancelled job never reached is recorded with neither a size nor a
  date: the job knew its path and nothing else. Cancel and rerun is the
  ordinary way to recover, so such an entry is superseded when the newer
  manifest lists the same path with a hash that matches and both manifests
  name the same job, the rule a folder marker gets below, with the same
  limit. The same holds inside an ASC MHL history, whose generations each
  record the job name as well, and between a history and a classic manifest.
- A folder marker (a source folder that could not be listed, or a skipped
  link, recorded as one unhashed entry at the folder's path) is superseded by a
  newer manifest for the same destination root when that manifest lists at
  least one hashed file under the folder, every entry it lists under the
  folder matched, and both manifests name the same job. Any unhashed, missing,
  mismatched or unreadable entry under the folder keeps the marker failing: a
  rerun lists the files inside a folder, never the folder itself, so
  exact-path matching could never clear it. A marker records no size or date,
  so the job name (MHL 1.1 `creatorinfo/name`; in ASC MHL the `Job: ` text
  in `creatorinfo/comment`) is what ties the rerun to the card. Only an entry that records neither is treated as a marker: a failed
  file records both, and files a later run lists under its path never answer
  it. Names are compared whole, ignoring case. A manifest records the job's
  own name: when the app's queue renames a second entry for a card `A001-2`
  to keep report folders apart, its manifest still says `A001`, so a queued
  retry names the same job as the run it repeats. The suffix is never worked
  back out of a name, since a card can really be called `A001-2` and
  `Shoot-100` and `Shoot-101` are two jobs. An ASC MHL generation
  written before the job name was recorded, or by another tool, names no job:
  a marker or never-reached entry in it is never answered and keeps failing
  `verify`, and it answers none in other manifests. **Limit:** two
  different cards given the same job name (a naming template without
  `{card}`, or `--name` reused) still clear each other's folder markers and
  never-reached entries; entries that record a size and date are protected
  by them.
- Manifests written by an earlier version of the app recorded the queue's
  name, suffix included. Such a manifest stored as `A001-2` is a different
  job from `A001` here, so its folder markers and never-reached entries stay
  unresolved after a retry on this version. That is the conservative
  result: nothing in the old manifest says whether the `-2` was the queue's.
- Only a hashed entry that matched can supersede. A later run that could not
  read the file lists it unhashed, and that entry fails on its own.
- "Newer" is the manifest's own recorded time (MHL 1.1 `finishdate`, ASC MHL
  `creationdate`). When those are equal (two runs inside one second) or
  missing, the numbering decides (`<name>_Reports-2`, `JobReport-2.mhl`), and
  only between manifests in the same numbered series. File modification times
  are never used. When neither says which is newer, nothing is superseded.
- "Newer" is judged entry by entry, by the manifest that recorded each one.
  An ASC MHL history is read as one view (below), so its entries come from
  several generations with different dates. A checksum generation 1 recorded
  never answers a failure written after generation 1, however many
  generations followed; and a repair written between two generations still
  answers generation 1's failure. `superseded by` names the manifest that
  recorded the answer.
- Same destination root means the root `verify` already derives for each
  manifest: the folder above `<name>_Reports*`, or the folder above `ascmhl/`.
  A manifest for a subfolder (another job whose destination was
  `dst/Clips`) does not answer one for `dst`, even about the same file.
- Directory hash failures are not touched: a manifest that has them still
  fails.

Verifying a single `.mhl` file checks that file alone, so its unhashed entries
fail as before. An ASC MHL generation is the exception, since it is never the
whole record on its own: see "An ASC MHL history is verified as one" below.

### An ASC MHL history is verified as one

A generation lists only what its own run handled. Card A002 offloaded into the
root card A001 used writes a generation that lists A002's files alone, and a
`--skip-existing` rerun writes one that lists only what it copied. `verify`
used to check only the newest generation, so a clip A001's run had recorded
as failed or unhashed was never looked at and the tree read VERIFIED, and a
copy the rerun skipped was never re-hashed, however corrupt.

`verify` now reads every generation of a history as one view. Each path that
any generation lists is judged by the latest generation that lists it:

- A path whose latest record is labelled `failed`, or has no hash, fails as
  `no hash`.
- An earlier failed or unhashed record is dropped only when the later record
  of that path has a hash and the same source size and modification date,
  the rule supersession uses between manifests. A different card's clip at
  the same relative path is a later record of the path and no evidence the
  first clip was copied, so the earlier failure is still reported, beside the
  check of the later file. An earlier record with no size or date (a file a
  cancelled job never reached, or a folder marker) has nothing of the source
  to compare, so the job name decides: it is dropped for a later generation
  that names the same job and lists the path with a hash, or lists hashed
  files under the folder and nothing unhashed there. Those files are then
  checked like any other. With no job name on either side it stays failing;
  see the limit on job names above.
- The record that answers an earlier failure need not be the latest one. When
  job A's retry copied a clip and job B later listed the same bytes under its
  own name, A's failure is still answered by A's retry, because the retry
  recorded the digest the path is checked against now. A record the latest
  one disagrees with answers nothing. The same goes for a folder marker: a
  retry that listed the folder's files answers it only while every one of
  those records still agrees with the latest record of its path, so content
  that later replaced one of them puts the marker back. All of this holds
  between a history and a classic manifest too: a classic folder marker is
  answered by a generation of the same job only while that generation's own
  listing of the folder still stands whole, not because some file under the
  folder happens to match. Another job's unhashed entry under the folder
  does not hold the marker open once that entry has itself been superseded;
  files are settled first, then folders.
- For this a report keeps, per path, one earlier record for each distinct
  job and source that agrees with the latest record: the one with the latest
  recorded time, so a generation with a later number and an earlier date
  (two hosts whose clocks disagree) does not hide a repair that is properly
  dated. A path listed by twelve differently named jobs carries eleven such
  records; listed twelve times by one job, none.
- Failures with no size or date are kept apart by job: two jobs cancelled at
  the same path are two failures, and each is answered only by its own job.
- A path whose latest record has a hash is checked against it, missing,
  mismatched and unreadable all failing, even when the newest generation does
  not list it. The verdict names the generation the record came from.
- Each file is hashed once per history, however many generations list it.
- An earlier generation that cannot be read stops `verify` with an error
  (exit `2`) rather than being skipped, since it may hold the only record of
  a failure.

This also happens when the newest generation is passed as a file: it stands
for the history up to itself. Directory and root hashes are still the newest
generation's own, recomputed over the files it lists, because that is all
they ever covered; a file recorded only in an earlier generation is checked
by its file hash and does not move a directory hash.

Still not covered: the directory hashes an *earlier* generation recorded are
not rechecked, so a rename of a file only an earlier generation lists is
caught as a missing file, not as a structure change. A path is matched by its
text, so a generation that renamed a file is not linked to the old name.
Generations are ordered by their sequence number, not by date.

### A manifest is never overwritten

A rerun used to overwrite `JobReport.mhl`. With `--skip-existing` the new one
listed only what that run copied, so the only record of the skipped files was
gone, and a same-size corrupt copy that the size check skipped then verified
clean.

Now the job's paperwork folder is chosen before the copy: `<name>_Reports`, or
`<name>_Reports-2` and up when that name already exists in any destination or is
part of what is being copied. When a manifest would still land on an existing
file (a reused `--report-dir`), it is written as `JobReport-2.mhl` and up, and
the summary says so. `verify` on a folder checks every classic manifest under it,
so the earlier run's coverage is still checked, and a newer manifest can
supersede an earlier one's unhashed entries as described above.

Re-offloading a previous destination (a shuttle drive holding
`A001/A001_Reports/`) used to write the new reports over the copied folder,
replacing files the job had just certified, the shuttle's own manifest among
them. The folder choice above covers that case too, with a warning naming the
folder used. Copied folder names are compared casefolded and NFC-normalized on
every platform, as the flatten collision check compares paths, because the
destination may be case- or normalization-insensitive: a copied `a001_Reports/`
and a job named `A001` are one folder on APFS.

## Other things that are guarded

| Hazard | Handling |
| --- | --- |
| Empty (0-byte) source file | Warned. It hashes and verifies perfectly, and is still a lost take. |
| Destination without room | Checked before queueing; prompts. |
| Re-offloading a card already pulled | Fingerprinted by source name plus the listing's names and sizes, warned with the earlier job's name and date. Only successful offloads count. |
| Card pulled mid-copy | `OSError` fails that file; the partial is deleted; other files are unaffected. |
| Quit during an offload | Confirmed, then cancelled cleanly, partials removed. |
| Cancel | Deletes the in-flight partial rather than leaving plausible-looking media. Pause and cancel are also honoured during the `--paranoid` source reread and the full-verification destination reread, so a cancel there never promotes the file. A CLI job cancelled through `--control-file` exits 130, as Ctrl+C does, and its summary counts the files not attempted. |
| Timeline offload with references it cannot supply | Missing, ambiguous, offline, unsupported and non-file references, and proxies whose frame counts could not be checked, are listed in the terminal and in the CSV, HTML and PDF reports; the job reads `Incomplete`, never `Verified`, and exits 4. See [timeline.md](timeline.md). |
| `--control-file` pointing at real data | The control path is validated before anything is written. It may not be inside the source, alias selected timeline media or a destination root, be where a copy would land, or point (symlinks followed) at an existing file that is not empty or one of `run`, `pause`, `cancel`. A control file inside a destination root is allowed. Claiming never truncates anything that is not a control file; the job is refused with `UnsafeControlFile`. |
| Report writer crashing | Caught; a bad PDF never changes a file's status. Every failure is recorded on the job, which then reads `Verified, reports failed` rather than `Verified`; the GUI lists the failures when the job finishes and the CLI prints them and exits `5`. |
| A source folder that cannot be listed | The job fails, naming the folder, and the CLI exits `1`. Its manifests carry an unhashed entry for the folder, so `verify` fails too. It used to be dropped silently and the job read Verified. |
| A file deleted after the scan | That file fails with "source vanished after scan"; the rest of the job carries on and its paperwork is written. |
| A different card with the same folder layout | A finished copy never replaces an existing destination file whose content differs. The existing file is hashed and compared; identical content is replaced (that changes nothing), different content fails that file with the reason and keeps the existing copy. `--replace-existing` (in the app, *Replace existing files whose content differs*, off by default) overrides this. |
| A job name that is not one plain folder name | `--name`, the app's job name, the source folder's name and the volume label (removable-media metadata) all become `<name>_Reports` inside each destination. Every one goes through `naming.sanitize`, so `..\..\X` or `a/b` cannot put reports outside the destination and `a:b` or a trailing dot cannot fail on Windows. A typed name that had to change is named in a warning with the name used. |
| A source that already holds `<name>_Reports` | Reports go to `<name>_Reports-2` (or the next free number) with a warning; the copied folder is left as copied. |
| Same-named clips in different folders | Thumbnail files are named by a hash of each clip's relative path, so one clip's frames never replace another's in the report. |
| Corrupt config file | Treated as empty. Config must never stand between someone and their card. |
| Two source files mapping to one destination path | Refused before a byte moves, naming both sources. See below. |
| Metadata that will not parse | The file still copies and verifies; only its metadata is lost, and the job carries a warning. |
| A directory symlink or junction in the source | Never entered, and each one skipped is named in a warning. Nothing under it was copied, so it fails the job like a folder that could not be listed: the CLI exits `1` and each manifest gets an unhashed entry for it. A junction pointing at its own parent cannot loop, and an alias listed before its target (`A_alias -> Z_real`) can no longer claim the real folder: the real folder is always scanned under its real name. Cloud-storage placeholder folders are reparse points too but are real folders, so only links (name-surrogate reparse points) are skipped. |
| A manifest whose digests are uppercase | Compared case-insensitively for hex formats, exactly for C4. Another tool's casing is not corruption. |
| A filename or metadata value that a spreadsheet would run as a formula | A CSV cell (job name, name, path, error, any media metadata) starting with `=`, `+`, `-`, `@`, a tab, a carriage return, a line feed, or the full-width forms of `=`, `+`, `-` and `@` (U+FF1D, U+FF0B, U+FF0D, U+FF20) is written with a leading apostrophe, so opening the report cannot execute it. A script reading the CSV sees the apostrophe. |
| An ASC MHL chain that cannot be read or written | The chain is replaced atomically through a unique, exclusively created temporary file (an existing file or symlink is never opened or removed; before any content goes into it the temporary file is given the existing chain's access: its owner, group, access list and permission bits on POSIX, its access rules on Windows; it is never open to anyone the chain is not, and the chain is readable by the same people afterwards. Where that access cannot be reproduced (on POSIX, a chain owned by someone else) the update is refused and the old chain kept. On Windows, when the replace is denied the right to merge the rules, the update still goes through carrying the copy of them made when it began, and adds a job warning; long paths are handled), so a failed write keeps the old chain, and an unreadable chain is left untouched. The new generation then has no chain entry, which is a report failure: the job reads `Verified, reports failed` and the CLI exits `5`. Sequence numbers never reuse one the chain records, compared by value. |
| A filename XML or UTF-8 cannot carry | Filtered to U+FFFD in manifests and CSV, so one bad name cannot strand a delivery's paperwork. |
| A malformed chunk in a broadcast WAV | The walk advances on every step and is bounded, so a truncated file cannot hang it; the payload is capped, so a corrupt size field is not an allocation. The file still copies and verifies. |
| An `iXML` chunk carrying a doctype | Refused outright, closing billion-laughs entity expansion and XXE. No recorder writes one. See [`ixml.md`](ixml.md). |
| Card metadata rendered into the HTML report | Escaped. Scene, take and the mixer's note are attacker-controlled strings off a removable device. |

### Flattening is refused when it would lose a file

`--flat` maps every source onto `destination/name`. Two clips of the same name
in different folders therefore want the same destination path, and copying both
leaves one file where there were two. This is the worst shape a bug can take
here: each copy is verified as it lands, *before* the next overwrites it, so
both would be reported `Verified` and the report would attest to a file that is
no longer there.

The collision is detected against the scan, before any byte moves, and the
offload refuses with both source paths named. Paths are compared casefolded
and Unicode-normalized (NFC) on every platform, because the destination's case
sensitivity is unknown: two names differing only in case or composition are
distinct on the volume they came from but one file on APFS, exFAT or NTFS.
Refusing a flatten that would collide only on a case-insensitive volume is the
safe direction.

## What is still not protected

Stated plainly, because a list of guarantees is only useful if its edges are
known.

- **Controller and drive caches.** As above: `full` verification proves the
  operating system is not lying. It cannot prove the drive is not.
- **Source read errors that return garbage instead of raising**, unless
  `--paranoid` is on, which reads the source a second time and compares. Off by
  default because it costs a full extra pass over the card. See "Reading the
  source twice" below.
- **`skip_existing` compares size, not checksum.** It is a speed option, not a
  safety one, and should not be used on a tree whose integrity is in question.
  Skipped files are left out of the rerun's manifest and the job reads
  `Incomplete` (CLI exit `4`). An earlier classic manifest that covered them is
  kept and still checked, and so is an earlier ASC MHL generation that covered
  them: a history is verified as one view (see above), so the skipped files
  are re-hashed against the generation that last recorded them.
- **Concurrent instances.** One app instance serialises its queue. Two instances
  pointed at the same destination are not coordinated.
- **Duplicate detection is a heuristic.** The fingerprint is the source's
  folder name plus its file listing (paths and sizes, never contents), so a
  reformatted card that lists identically still matches, and a drive root such
  as `E:` has no name to add. An empty listing has no fingerprint and never
  matches. Entries saved by earlier versions (listing only) are still matched,
  and the history file is not rewritten. A missing warning costs an hour, not
  footage.
- **A source that changes while it is being read.** The checksum is of the
  bytes that were read, so a file modified mid-copy, or swapped between a
  retry's close and reopen, produces a destination that faithfully matches
  what was read rather than any one version of the source. The tool cannot
  freeze the source; offload from media nothing else is writing to. (In verified modes, a swap
  that changes the size is caught by the size check; with `--verify none`
  there is no such check.)
- **A read that stalls cannot be aborted, only reported.** Retrying needs an
  error to react to, and a hung network handle raises nothing — it simply stops
  returning bytes. The job now says so: reads are taken in 1 MiB sub-reads, and
  a gap longer than `--stall-after` (15 s by default) is reported as a stall
  rather than left looking like a slow link, with the file named in the job's
  warnings afterwards. The duration the queue shows counts from the last byte,
  not from the warning: the first report only fires once the threshold has
  already passed, so timing it from there would show "no data for 0s" on a
  source that had been silent for fifteen seconds, and stay that far short for
  as long as the outage lasted. It is the number someone reads to decide
  whether to go and look at the cable. A cancel is honoured during it too.
  The stalled stage clears as soon as bytes resume, not when the whole chunk
  has assembled, and time spent paused is not counted as silence from the
  source.
  What still cannot happen is aborting the read itself, so *recovery* waits on
  the operating system to turn the hang into one of the codes above — on Windows, the SMB
  client's `SessionTimeout`, 60 seconds by default. No data is at risk in the
  meantime; the wait is real.

## Marginal media and dropped links

Cards and readers fail intermittently long before they fail for good. A read
that fails for a transient-looking reason is retried — three attempts by
default, backing off from two seconds, matching robocopy's `/R` and `/W`. Tune
with `--retries` and `--retry-wait`, or per preset.

Those values are clamped where the policy is built, not where it is used:
at least one attempt, and no negative delay or backoff. `presets.json` is a
file people edit by hand, and the failure it prevents is a specific one, since
`time.sleep` raises on a negative argument. A nonsensical retry setting should
cost you the retry, not the transfer.

The discrimination matters more than the retrying. Retrying a missing file, a
permission denial or a full disk wastes time and buries the real fault in a
delay, so only errors with a plausible transient cause qualify: `EIO`, `EBUSY`,
`ETIMEDOUT`, and on Windows `ERROR_NOT_READY`, `ERROR_CRC`,
`ERROR_SHARING_VIOLATION` (usually antivirus, usually brief) and
`ERROR_IO_DEVICE`. `ENOENT` and `ENOSPC` fail immediately.

A source on a network share qualifies for the same treatment, because it fails
the same way: an SMB session over a VPN or a WAN link dies mid-transfer and
takes the open handle with it, while the path is perfectly reachable either side
of the drop. So the network-mount codes are retried too — `ERROR_BAD_NETPATH`,
`ERROR_NETWORK_BUSY`, `ERROR_BAD_NET_RESP`, `ERROR_UNEXP_NET_ERR`,
`ERROR_NETNAME_DELETED`, `ERROR_REQ_NOT_ACCEP`, the two unreachables and
`ERROR_NO_SYSTEM_RESOURCES`, plus `ECONNRESET`, `ENETRESET`, `EPIPE` and
`ESTALE` on a POSIX mount. A read proves the path resolved a moment earlier, so
mid-copy these are a session that died rather than a name that was never right.

`ERROR_UNEXP_NET_ERR` is the one Explorer reports as **0x8007003B**, "an
unexpected network error occurred", before abandoning the entire transfer. Here
it costs one re-read of the chunk in flight.

A failed *read* is retried at the chunk it failed on, not by restarting the
file. A chunk is only hashed once it has arrived whole, so a read that failed
produced no checksum state to unwind, recovering a bad sector near the end of a
79 GB clip costs one 8 MiB re-read rather than 79 GB. The source is reopened and
sought back to the offset, because a reader that dropped off the bus needs its
handle re-established. Once a chunk has had every attempt the policy allows, the
file is not started again from the top: that would only repeat the same attempts
against the same fault.

The budget is per chunk, not per file: a card with several marginal sectors gets
`--retries` attempts at each one, the way a recovery tool would, rather than one
budget the whole file must share. On a badly failing card that costs time, never
integrity, so pause and cancel are honoured during the backoff waits rather than
after them.

A failed *write* does restart the whole file, because a write that fails
part-way leaves the destination at a length the copy loop does not know. The
partial is discarded and the progress it claimed is given back, so a retry
cannot push the job past 100 %.

**A recovered file is still reported.** A card that reads on the third attempt
today is a card to stop using, so the job carries a warning naming it. Silent
recovery would be the wrong outcome.

## Reading the source twice

Everything above compares the destination against the source's checksum. That
checksum is computed from whatever the read returned, so a read that hands back
wrong bytes *without raising* produces a destination which faithfully matches a
corrupted source, and verifies clean at every level: file hashes, directory
hashes, read-back after cache eviction, all of it. The copy is a perfect reproduction
of something that was never on the card.

Nothing detects that except reading the source again:

```sh
offloader offload --source E:\ --dest D:\A001 --verify full --paranoid
```

The page cache is dropped before the second read, or it would compare the first
read against itself; where the platform cannot drop it the job says so rather
than claim the guarantee. A disagreement is not adjudicated, there is no basis
for deciding which read was true, so it is retried, and a source that will not
read the same twice fails that file and leaves nothing behind.

It costs a second full pass over the card, which is why it is opt-in rather than
the default. For irreplaceable material it is the strongest statement available.

## Files that belong together

A BRAW `.sidecar` carries the clip's grade. Delivered without its clip it is
nothing; the clip delivered without it has silently lost the grade. The same
goes for the proxy a camera writes beside the original.

These are matched to their clip by stem, the only relationship cameras actually
record, and a clip that copies while a file belonging to it does not is a job
warning, not two rows twenty lines apart in a table nobody reads to the end. An
ambiguous stem, two takes of the same name in different folders, is left
unlinked: naming the wrong clip would be worse than saying nothing, because the
only value of the link is that it can be trusted.

## Long paths

Windows caps a path at 260 characters unless the caller opts out with the
extended-length prefix, and camera-original trees reach that easily — a dated
project folder, a reel, a camera letter, a `Proxy` subdirectory and a long clip
name, with a NAS share on the front.

File operations go through helpers that add the prefix when a path approaches
the limit. The prefix disables path normalisation, so paths are made absolute
and normalised first, and UNC paths take the `UNC\server\share` form rather than
a doubled prefix.

Short paths take the prefix too when a name in them is one Windows would
rewrite: a trailing dot or space, or a reserved device name such as `NUL`,
`CON` or `COM1`. A card written by macOS or Linux can hold `clip.mov.` beside
`clip.mov`. Without the prefix, opening the first opens the second, so the
wrong bytes were read and certified, and `NUL` read as an empty device. The
scan, every source and destination open, stat and rename, cache eviction and
`verify` now address such names literally, so each copies as itself.

**Caveat on the evidence.** The development machine has `LongPathsEnabled = 1`
in the registry, so Windows accepts long paths there natively and *the original
failure could not be reproduced on it* — a 315-character destination worked
before the change as well as after. That registry key defaults to `0`, so most
Windows machines do need this. Treat it as tested insurance rather than as a fix
for a demonstrated failure: the transformation logic is covered directly, while
the end-to-end test passes either way. `offloader info` reports which case a
given machine is in.

## Working practice

The tool cannot enforce this, but it is what the tool is built to support:

1. Offload to **two** destinations, in one pass, with `--verify full`.
2. Write an MHL with the media (`--report pdf,mhl`).
3. Run `offloader verify` against each destination **before** reformatting.
4. Keep the MHLs. Re-run `offloader verify` on the archive periodically.

Do not erase the card until step 3 has passed on more than one copy.

A script can key off `offload`'s exit status: `0` Verified (or Copied under
`--verify none`) with every report written, `1` a file or source folder failed,
`2` could not run, `3` destination or control file refused, `4` nothing failed
but not everything was verified (unresolved timeline references, an empty
source, an all-skipped `--skip-existing` rerun), `5` the copies verified but a
report or manifest could not be written, `130` cancelled (Ctrl+C or a
control-file cancel). The full table is in the README.

## Sources

- [ARRI — Data Transfer and File Handling](https://www.arri.com/en/learn-help/learn-help-camera-system/pre-postproduction/data-transfer)
- [ASC Media Hash List specification](https://cdn.theasc.com/ASCMHL_Specification_v1.0.pdf)
- [MHL: Media Hash List](https://mediahashlist.org/mhl-specification/)
- [Does CopyFile verify that the data reached its final destination? — The Old New Thing](https://devblogs.microsoft.com/oldnewthing/20120919-00/?p=6563)
- [FILE_FLAG_NO_BUFFERING and FILE_FLAG_WRITE_THROUGH — The Old New Thing](https://devblogs.microsoft.com/oldnewthing/20210729-00/?p=105494)
- [Media Workflow Tips: Offloading and Verification — Glyph](https://glyphtech.com/a/blog/media-workflow-tips-offloading-and-verification)
