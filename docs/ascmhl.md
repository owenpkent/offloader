# ASC MHL v2.0

The format the ASC publishes and ARRI recommends. Classic MHL 1.1 records one
flat list of checksums; ASC MHL records a **history** — a numbered series of
manifests in an `ascmhl/` folder at the root of the managed data, tied together
by a chain file that identifies each manifest by its C4 ID.

```sh
offloader offload --source E:\ --dest D:\video\A001 --report pdf,ascmhl
```

```
D:\video\A001\
  Clips\...
  ascmhl\
    0001_A001_2026-08-07_231400Z.mhl
    0002_A001_2026-08-07_231401Z.mhl
    ascmhl_chain.xml
```

## Why it is worth the extra format

Every hash carries an `action` saying what it *means*:

| action | meaning |
| --- | --- |
| `original` | the first hash for this file anywhere in the history, or the first in a hash format no earlier generation used for it |
| `verified` | recomputed from the current copy and matched against a previous generation |
| `failed` | recomputed and **did not** match a previous generation |

So a delivery carries the evidence of *where in the chain* a file stopped
matching, not merely that it does not match now. Re-offload the same card to the
same archive and generation 2 records `verified` throughout. Let a file change
in between and that one file is recorded `failed` while its neighbours stay
`verified`.

A `failed` hash is recorded but never reused: the spec is explicit that only
`original` and `verified` hashes may serve as a verification reference, and a
failed file is excluded from the directory hashes so a directory hash can never
certify a tree known to contain a bad file.

A file whose copy to this destination failed is recorded `failed` too, with
the source hash, and one the offload could not hash at all (an unreadable
source, a file a cancel never reached, a folder the scan could not list) is
recorded as a bare `<path>` with no hash. Either way `verify` fails it, so a
history cannot read as complete for a copy that is missing a file. The
comparison with the previous generation is per algorithm: hex digests
case-insensitively, C4 exactly, so another tool's uppercase hex is not
recorded as `failed`.

Each generation names the job that wrote it, as `Job: <name>` in
`creatorinfo/comment`. The schema has no field for a job, and `comment` is its
free-text one. `verify` reads the name back to tie a rerun to an entry that
records no size or date (a file a cancel never reached, a folder that could not
be listed), so cancelling a job and running it again leaves the history
passing. The name is the job's own: a retry the app's queue shows as `A001-2`
still records `Job: A001`. The convention is only read from a generation whose
`creatorinfo/tool` is Offloader, since `comment` is free text and another
exporter's operator may have typed the same words; and a comment that does not
start with `Job: ` is never read as a name.

## Directory hashes

Each directory gets a `content` and a `structure` hash, and the root gets both
in `processinfo/roothash`.

- **content** — hash of the list of child hashes (file hashes for files, child
  content hashes for directories). Changes when any file's bytes change.
- **structure** — hash of the list of `hash(name || hash)` for each child.
  Changes when anything is renamed or moved, even if every byte is identical.

Both are built by Appendix G: sort the hashes lexicographically, write their raw
bytes into a fresh generator, digest.

`offloader verify` recomputes both from what is on disk and compares. The two
answers separate two different failures:

| content | structure | verdict | what happened |
| --- | --- | --- | --- |
| matches | matches | `ok` | n/a |
| matches | differs | `RENAMED` | every byte is intact; a name changed or a file moved |
| differs | differs | `CHANGED` | the bytes under this directory are not what was recorded |

Directory hashes and the root hash are recomputed over exactly the files the
manifest lists, the way the writer computed them, and nothing else is hashed.
A destination root shared with other jobs (a second card offloaded into the
same folder, an archive drive) therefore verifies on its own manifest, and
costs a directory walk rather than a re-read of everything on it. Files on disk
that the manifest does not list are reported by path as "not in manifest". That
is information, not a failure. Files matching a recorded `ignore` pattern, and
the junk the engine never copies (`.DS_Store`, `._*`, `Thumbs.db`,
`desktop.ini` and the like), are left out of that list.

A rename is caught as a missing listed file: the old name fails and the
directories above it differ. The new name appears in the unlisted list beside
it. Because unlisted files are not hashed, the verifier does not claim to have
proved that the bytes are the same under the new name.

The writer records where the job's own paperwork went. The PDF, CSV and
thumbnails are written into the destination *after* the manifest, so they are
on disk when a verifier runs. The manifest carries the report directory as an
`ignore` pattern for the same reason it carries `ascmhl`: neither is managed
data. A path rather than an assumed name, because `--report-dir` moves it.
Patterns are globs, so the writer escapes `*`, `?` and `[` in the recorded path
(a job called `Shoot [Day 1]` records `Shoot [[]Day 1]_Reports`), and the reader
matches an entry that equals the path or one of its components literally before
trying it as a glob, so manifests written before the escaping still work.

A directory whose mismatch is already accounted for by a file that failed on its
own hash says so, rather than reporting a fresh problem for every directory
between that file and the root.

## C4

The chain file identifies each manifest by its C4 ID (SMPTE ST 2114): a SHA-512
digest in base58, prefixed `c4`, always 90 characters. It is also available as a
file checksum in its own right — `--hash c4`.

With `--hash c4` the directory and root hashes are built the way the reference
implementation's `hasher.py` builds them: each C4 ID is decoded to its 64
SHA-512 bytes (not hashed as text), the IDs are sorted as strings, and their
bytes are fed to a fresh C4 hasher. A structure entry is the UTF-8 name followed
by those bytes. This matches the reference's source; no reference-generated C4
history has been compared byte for byte here, so interop for C4 directory
hashes rests on that reading of the code.

The chain is **append-only**. Each generation's entry is written once, when the
generation is, and pins that manifest's C4 ID as it stood then. Writing the next
generation keeps every recorded entry exactly as it is and appends only the
generations that have none. It does not rehash what is on disk and rewrite the
record, which would hand a manifest that was edited or bit-rotted a fresh,
matching C4 and let a deleted one vanish from the chain.

The file is replaced atomically: the new chain is written to a uniquely named
temporary file in the `ascmhl/` folder, created exclusively so that nothing
already there is opened, followed or removed, and moved over the old one. A
failed write (a full disk) leaves the existing chain exactly as it was, and
only a temporary file this write created is cleaned up. Over an existing
chain the temporary file is given that chain's access before any content goes
into it: its owner, group, access list and permission bits on POSIX, its access
rules on Windows. Permission bits alone do not say who can read a file, so
copying only those would change the chain's readers whenever the new file's
group or its folder's defaults differ. The file is never more accessible than
the chain it replaces, and the chain is readable by the same people afterwards.
It is created open to its owner alone; on macOS, where an entry a folder hands
down is granted regardless of those bits, it is created refusing inheritance,
so it takes nothing from its folder even for a moment. A failure to read an
access list is an error, never taken to mean there is none.
When that access cannot be reproduced (on POSIX, a chain owned by another
user, whose ownership only that user or root can give a file) the update is
refused, the old chain is kept and the job reports the failure. A new
history's file gets the ordinary creation mode. On Windows the chain is then replaced with `ReplaceFileW`, which keeps
the access rules set on the file itself (when the user may write the chain but
not change its permissions, the update still goes through with the copy of
the rules made when it began, and a job warning says so). The replace is always given a backup name, so each failure it documents
leaves the old chain in place or puts it back. Long paths are handled:
the temporary name is longer than the chain's, and it is opened through the
extended-length form. A
new generation's sequence number is above both the highest manifest on disk
and the highest number the chain records, so a number is never reused, even
after a generation file is deleted. Numbers are compared by value, so a
recorded `0002` blocks a file numbered 2; the recorded text is written back
unchanged. A recorded number that is not an integer is kept as written and
reported in a warning.

Where the chain and the disk disagree, the entry is kept and the job gets a
warning, which the terminal prints and the app shows when the job ends (the
PDF, HTML and CSV reports do not print job warnings):

- a recorded generation's file is missing, or hashes to something other than
  its recorded C4: the chain no longer matches it;
- a manifest on disk is not in the chain by name, but its number is already
  recorded for a different file: the chain is kept as recorded and the file is
  not added;
- the chain file is missing while earlier generations exist: a new chain is
  written for the generations present, and those earlier ones are attested only
  from now.

When the new generation cannot be recorded at all, because the chain file
exists but cannot be read (it is left byte for byte as it was) or the
replacement could not be written, that is a report failure, not a warning: the
generation file is still listed as written, the job reads
`Verified, reports failed` and the CLI exits `5`.

`offloader verify` does not read the chain file yet, so a tampered or missing
generation is reported at write time only; verification does not check it.

## Verification

`offloader verify` reads ASC MHL histories as well as classic MHL:

```sh
offloader verify D:\video\A001
```

A history is checked as one view. A generation lists only what its own run
handled (a second card into the same root, a `--skip-existing` rerun), so the
newest one alone can omit a failure or a file an earlier one recorded. Every
path any generation lists is judged by the latest generation that lists it: a
`failed` or unhashed latest record fails, a hashed one is checked, and each
file is hashed once however many generations list it. An earlier failure is
dropped only for a later hashed record of the same source file (same size and
modification date) or, when it records neither, for a later generation of the
same job; otherwise it is still reported. Directory hashes are the
newest generation's, over the files it lists. The rules and limits are in
[data-safety.md](data-safety.md#an-asc-mhl-history-is-verified-as-one).

Digests, file and directory alike, are compared per algorithm rather than as
plain strings. Hex formats compare case-insensitively, because a manifest is an
interchange format and plenty of tools emit their hex uppercase: the same bytes
described in a different case are not a mismatch, and reporting one is the most
expensive false alarm this tool can raise. C4 compares exactly, since its base58
alphabet uses case to carry information and folding it would make genuinely
different identifiers compare equal.

## Validation

Implementing a standard from prose is how you end up with something that only
your own reader accepts, so this was checked against the reference
implementation's output rather than against my reading of the spec.
`ascmitc/mhl` ships a worked example (scenario 02) with known-good values. Every
one reproduces exactly:

| | |
| --- | --- |
| File hashes (xxh64) | match |
| `Clips` content / structure hashes | `4c226b42e27d7af3` / `906faa843d591a9f` |
| Root content / structure hashes | `8d02114c32e28cbe` / `f557f8ca8e5a88ef` |
| C4 of the manifest, vs the chain file | match, all 90 characters |

And the end-to-end check: rebuilding that scenario and diffing the manifest
against the one the reference project shipped produces **no differences** beyond
hostname, tool name, the job comment and file modification times. That test is in
`tests/test_ascmhl.py` and skips cleanly when the reference tree is not present.

Getting there took two corrections worth recording:

- ElementTree writes its XML declaration with single quotes; the reference and
  the spec's examples use double. Now matched, so a manifest can be diffed
  against another tool's output directly.
- `directoryhash/path` carries a `lastmodificationdate` attribute, which was
  missing at first.

And one real bug the round trip caught: failed entries were being dropped from
the manifest entirely rather than recorded with `action="failed"`. Excluding
them from directory hashes is correct; excluding them from the document destroys
the evidence the format exists to carry.

A second one came from fuzzing the round trip rather than diffing it. A
`<path>` is a filename off a filesystem, not validated text: a control
character in one produces a manifest no parser will read, and
`read_manifest_hashes` answers a parse failure by returning nothing, so that
file would leave the chain of custody with nothing to indicate it ever left. A
lone surrogate (what `os.listdir` hands back for any POSIX name that is not
valid UTF-8, and what NTFS accepts outright) failed earlier still, in the
UTF-8 encode, so no manifest was written at all.

Names are now filtered to the XML 1.0 character set, replacing anything outside
it with U+FFFD. The filter runs where a filename first enters the manifest, so
the structure hashes and the `<path>` text they describe are computed from the
same string; sanitising only at serialisation time would leave the two
disagreeing. It is the same filter the plain-MHL writer has always used, which
is the point: it now lives in `util` and covers the ASC MHL and CSV writers
too, rather than each having to rediscover it.

## Limits

- **A renamed directory is reported as two facts, not one.** The old name reads
  as `MISSING` and its parent as `CHANGED`; nothing states that the one became
  the other. `previousPath` is what the format has for that, and it is not
  written.
- **No nested histories.** The spec allows an `ascmhl` folder further down the
  tree with its own history, and permits a parent to take a child's root hash as
  its directory hash. One history per destination root is written here.
- **No `previousPath`.** Renames are not tracked across generations; a renamed
  file reads as a new `original` plus a missing old path.
- **No flatten operation.** `process` is recorded as `transfer` for an offload;
  `in-place` and `flatten` are defined but only `transfer` is produced.
- **A hash format new to a file is `original`.** A file is compared with the
  newest earlier generation that recorded it in the current format, however
  far back that is. A history that went xxh64, md5, xxh64 still holds the third
  generation to the first, and a card offloaded again into a root it shares
  with another card is held to its own earlier generation, not passed over
  because the newest one lists only the other card. When no generation used
  the current format for the file there is nothing to compare and the hash is written `original`, not `failed`. That
  this is the action the spec intends for a new format is not confirmed against
  the schema; it is the one that does not record a false failure. A mismatch in
  the same format is still `failed`.
- **One hash format per manifest.** The format allows several per file; this
  writes the job's algorithm.

## Reading manifests

A manifest or chain file comes off removable media, so it is read through one
bounded parser (`ascmhl.parse_manifest_xml`): a file over 1 GiB, or one that
declares a `DOCTYPE` (the only place an entity can be declared), is refused.
An entry is about 300 bytes, so the limit is a manifest of roughly three and a
half million files; a larger job's manifest is written but cannot be verified.
A refusal behaves as a parse error does at each reader: `verify` reports the
manifest as unreadable (exit 2). The writer is more forgiving, as it always
was: an earlier generation it cannot read gives it no hashes to compare, so
the new generation records its files as `original`. A manifest entry with no
path is a failure in `verify`, never skipped. Generation and classic manifests
are written to a staging file, flushed and renamed, so a failed write leaves
no file under the final name.

## Sources

- [ASC MHL specification v1.0](https://cdn.theasc.com/ASCMHL_Specification_v1.0.pdf)
- [ascmitc/mhl-specification](https://github.com/ascmitc/mhl-specification)
- [ascmitc/mhl — reference implementation and worked examples](https://github.com/ascmitc/mhl)
- [ARRI — Data Transfer and File Handling](https://www.arri.com/en/learn-help/learn-help-camera-system/pre-postproduction/data-transfer)
