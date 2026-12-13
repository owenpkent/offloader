"""Re-verify an offloaded tree against its MHL manifest.

This is the check that should stand between a card and the format button, and
the one to run again months later when the question is whether an archive has
rotted. Nothing here writes to the media it inspects.

An MHL is a chain-of-custody document: it records what each file hashed to at
the moment it was copied. Re-hashing later and comparing is the only way to
detect corruption that happened *after* the offload — bit rot, a failing drive,
a bad cable on the way to the archive.

An ASC MHL history records more than file hashes: every directory carries a
content hash and a structure hash. Those are re-checked here too, because they
catch what no file hash can, a rename, or a file moved between folders, where
every individual file is still perfectly intact.
"""

from __future__ import annotations

import datetime as _dt
import fnmatch
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import NamedTuple
from xml.etree import ElementTree as ET

from . import longpath
from .ascmhl import ASCMHL_DIRNAME, parse_manifest_xml
from .ascmhl import NAMESPACE as ASCMHL_NAMESPACE
from .ascmhl import directory_hashes as ascmhl_directory_hashes
from .ascmhl import existing_manifests as ascmhl_existing_manifests
from .ascmhl import job_name_from as ascmhl_job_name
from .engine import DEFAULT_EXCLUDES, is_excluded
from .hashers import ALGORITHMS, get_algorithm, hash_file
from .integrity import evict_from_cache

#: Where this tool files its own paperwork, as a pattern, for manifests that
#: do not record the directory itself. A current ASC MHL history carries the
#: real path, which handles `--report-dir` as this cannot.
REPORT_DIRECTORY_GLOB = "*_Reports"


class EntryResult(str, Enum):
    OK = "ok"
    MISMATCH = "mismatch"       # the file changed since it was recorded
    MISSING = "missing"         # the file is gone
    UNREADABLE = "unreadable"   # present but cannot be read
    NO_CHECKSUM = "no-checksum"  # the manifest recorded none
    OUTSIDE = "outside"         # the entry points outside what is verified


@dataclass
class FileVerdict:
    path: Path
    result: EntryResult
    expected: str | None = None
    actual: str | None = None
    expected_size: int | None = None
    actual_size: int | None = None
    #: The source file's last-modification date as the manifest recorded it,
    #: `None` when it recorded none or the value does not parse. With the
    #: size, it is what says two manifests' entries came from the same file.
    expected_modified: _dt.datetime | None = None
    detail: str = ""
    #: A later manifest for the same root hashed this file and it matched,
    #: which answers an entry this manifest could not check. Only ever set on
    #: a `NO_CHECKSUM` verdict; see `supersede`.
    superseded_by: Path | None = None
    #: The earlier ASC MHL generation this entry's latest record is in, when
    #: the generation being verified does not list the file. `None` for an
    #: entry of the manifest itself.
    recorded_in: Path | None = None
    #: Earlier generations of the same history that recorded the digest this
    #: entry was checked against, where they differ from `recorded_in` in job
    #: or source facts. A match on disk is evidence for each of them too, so
    #: `supersede` can credit a retry whose record a later job's replaced.
    agreed_by: tuple[_Witness, ...] = ()

    @property
    def ok(self) -> bool:
        return self.result is EntryResult.OK

    def describe(self) -> str:
        where = (f"  (recorded in {self.recorded_in.name})"
                 if self.recorded_in is not None else "")
        if self.superseded_by is not None:
            return (f"superseded {self.path}{where}  (no hash here; superseded by "
                    f"{self.superseded_by})")
        if self.result is EntryResult.OK:
            return f"ok        {self.path}{where}"
        if self.result is EntryResult.MISSING:
            return f"MISSING   {self.path}{where}"
        if self.result is EntryResult.UNREADABLE:
            return f"UNREADABLE {self.path}  ({self.detail}){where}"
        if self.result is EntryResult.NO_CHECKSUM:
            return f"no hash   {self.path}{where}"
        if self.result is EntryResult.OUTSIDE:
            return f"OUTSIDE   {self.path}{where}\n            {self.detail}"
        return (f"MISMATCH  {self.path}{where}\n"
                f"            expected {self.expected}\n"
                f"            actual   {self.actual}")


class DirectoryResult(str, Enum):
    OK = "ok"
    RENAMED = "renamed"    # the same bytes under a different name or layout
    CHANGED = "changed"    # the content itself no longer hashes the same
    MISSING = "missing"    # nothing of the directory is left on disk


@dataclass
class DirectoryVerdict:
    """One directory's recorded hashes against what its contents hash to now.

    The two hashes answer different questions. Content covers the file hashes
    alone, so it survives a rename. Structure folds each name in with its hash,
    so it does not. Content matching while structure does not is therefore a
    precise statement: nothing was corrupted, something was renamed or moved.
    """

    path: Path
    #: Relative to the root of the managed data; `"."` is that root.
    relative: str
    result: DirectoryResult
    expected_content: str | None = None
    actual_content: str | None = None
    expected_structure: str | None = None
    actual_structure: str | None = None
    #: A file inside already failed on its own hash, which is enough to account
    #: for this. Without it a single corrupt file reads as one failure per
    #: directory between it and the root.
    explained_by_files: bool = False

    @property
    def ok(self) -> bool:
        return self.result is DirectoryResult.OK

    def describe(self) -> str:
        label = f"{self.relative}/" if self.relative != "." else "(root)"
        if self.result is DirectoryResult.OK:
            return f"ok        {label}"
        if self.result is DirectoryResult.MISSING:
            return f"MISSING   {label}"
        if self.result is DirectoryResult.RENAMED:
            return (f"RENAMED   {label}\n"
                    "            every file still hashes as recorded, so a "
                    "name changed or a file moved")
        tail = ("\n            (accounted for by the file failures above)"
                if self.explained_by_files else "")
        actual = self.actual_content or "(no files remain)"
        return (f"CHANGED   {label}\n"
                f"            expected {self.expected_content}\n"
                f"            actual   {actual}{tail}")


@dataclass
class VerifyReport:
    manifest: Path
    algorithm: str
    verdicts: list[FileVerdict] = field(default_factory=list)
    #: Files present on disk that the manifest does not mention.
    unlisted: list[Path] = field(default_factory=list)
    #: One per directory hash the manifest recorded. Only ASC MHL has these.
    directories: list[DirectoryVerdict] = field(default_factory=list)
    #: Caveats on the evidence that do not change a verdict, such as a
    #: page-cache eviction that failed, so the bytes may have come from memory.
    warnings: list[str] = field(default_factory=list)
    #: The destination root the manifest describes, which is what decides
    #: whether another manifest is about the same copy.
    root: Path | None = None
    #: When the manifest says it was written (MHL 1.1 `finishdate`, ASC MHL
    #: `creationdate`), or `None` when it does not say or cannot be read.
    recorded_at: _dt.datetime | None = None
    #: The job name the manifest records (MHL 1.1 `creatorinfo/name`, the
    #: `Job: ` comment of an ASC MHL generation), or `None`.
    job_name: str | None = None
    #: For an ASC MHL history: each generation that names a job -> the
    #: folders it lists files under whose hashes still stand, and the folders
    #: it lists anything else under (see `_earlier_generation_entries`). What
    #: `supersede` needs to tell whether a generation still accounts for a
    #: folder another manifest could only mark. Folder names only, shared
    #: between generations that list the same ones.
    listings: dict[Path, tuple[frozenset[str], frozenset[str]]] = field(
        default_factory=dict)

    @property
    def checked(self) -> int:
        return len(self.verdicts)

    @property
    def failures(self) -> list[FileVerdict]:
        return [v for v in self.verdicts
                if not v.ok and v.superseded_by is None]

    @property
    def superseded(self) -> list[FileVerdict]:
        return [v for v in self.verdicts if v.superseded_by is not None]

    @property
    def directory_failures(self) -> list[DirectoryVerdict]:
        return [v for v in self.directories if not v.ok]

    @property
    def passed(self) -> bool:
        return (bool(self.verdicts) and not self.failures
                and not self.directory_failures)

    def counts(self) -> dict[str, int]:
        tally: dict[str, int] = {}
        for verdict in self.verdicts:
            name = ("superseded" if verdict.superseded_by is not None
                    else verdict.result.value)
            tally[name] = tally.get(name, 0) + 1
        return tally

    def summary(self) -> str:
        if not self.verdicts:
            return "manifest listed no files with checksums"
        if self.passed and self.superseded:
            # Never "all N files match": the superseded ones had nothing here
            # to match, and the line has to say where their check came from.
            line = (f"{self.checked - len(self.superseded)} files match the "
                    f"manifest; {len(self.superseded)} with no hash here "
                    "matched a later manifest")
            if self.directories:
                line += (f"; all {len(self.directories)} directory hashes "
                         "match")
            return line
        if self.passed:
            if self.directories:
                return (f"all {self.checked} files and all "
                        f"{len(self.directories)} directory hashes match the "
                        "manifest")
            return f"all {self.checked} files match the manifest"
        if not self.failures and self.directory_failures:
            # Every file matched and the report still did not pass. Listing the
            # file tally first would open "N checked: N ok", which reads as a
            # pass to anyone scanning, and this is the one verdict where the
            # file hashes agreeing is the point rather than the reassurance.
            files = (f"all {self.checked} files match" if not self.superseded
                     else "every file matches here or in a later manifest")
            return (f"{len(self.directory_failures)} of {len(self.directories)} "
                    f"directory hashes differ; {files}, "
                    "so the bytes are intact and the tree is not")
        parts = [f"{count} {name}" for name, count in sorted(self.counts().items())]
        line = f"{self.checked} checked: " + ", ".join(parts)
        if self.directory_failures:
            line += (f"; {len(self.directory_failures)} of "
                     f"{len(self.directories)} directory hashes differ")
        return line


#: MHL element name -> our algorithm key.
_TAG_TO_ALGORITHM = {
    algorithm.mhl_tag: key
    for key, algorithm in ALGORITHMS.items() if algorithm.mhl_tag
}


def find_manifests(root: Path) -> list[Path]:
    """Every manifest worth checking under `root`, newest last.

    An ASC MHL history holds one manifest per generation. Only the newest is
    returned, and `verify_manifest` reads the earlier generations through it
    as one merged view, so a three-generation history hashes each file once
    rather than three times and still checks what only an older generation
    records.
    """
    root = Path(root)
    histories: dict[Path, list[Path]] = {}
    standalone: list[Path] = []

    for candidate in root.rglob("*.mhl"):
        if candidate.parent.name == ASCMHL_DIRNAME:
            histories.setdefault(candidate.parent, []).append(candidate)
        else:
            standalone.append(candidate)

    newest = [max(generation, key=lambda p: p.name)
              for generation in histories.values()]
    return sorted(standalone + newest, key=lambda p: p.stat().st_mtime)


class _Entry(NamedTuple):
    """One manifest entry, as recorded."""

    path: Path
    algorithm: str | None
    digest: str | None
    size: int | None
    #: The source file's last-modification date, `None` when not recorded.
    modified: _dt.datetime | None
    #: The earlier ASC MHL generation the entry came from, `None` when it is
    #: the manifest's own. See `_earlier_generation_entries`.
    recorded_in: Path | None = None
    #: Set when the manifest has an entry that cannot be checked at all, such
    #: as one with no path. `path` is then the manifest itself, and the entry
    #: becomes a failure rather than disappearing from the result.
    problem: str | None = None


def _no_path(manifest: Path) -> _Entry:
    """A manifest entry with no path to check, kept as a failure. Dropping it
    would let a damaged manifest report that every file matches."""
    return _Entry(manifest, None, None, None, None, problem=(
        f"manifest {manifest.name} has an entry with no path, so what it "
        "recorded cannot be checked"))


def _moment(text: str | None) -> _dt.datetime | None:
    """An ISO 8601 date as a manifest writes it, or `None`. A value that will
    not parse is absent, never guessed at."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _entries(manifest: Path) -> Iterator[_Entry]:
    """Every entry in a manifest, in document order.

    Handles both classic MHL 1.1 (`<hash><file>`) and ASC MHL v2
    (`<hash><path>`, namespaced, and living in an `ascmhl/` folder so its paths
    are relative to the folder above).
    """
    root = parse_manifest_xml(manifest)
    if root.tag == f"{{{ASCMHL_NAMESPACE}}}hashlist":
        yield from _ascmhl_entries(manifest, root)
        return

    base = manifest.parent
    for node in root.iter("hash"):
        relative = node.findtext("file")
        if not relative or not relative.strip():
            yield _no_path(manifest)
            continue
        size_text = node.findtext("size")
        try:
            size = int(size_text) if size_text else None
        except ValueError:
            size = None

        algorithm_key = digest = None
        for tag, key in _TAG_TO_ALGORITHM.items():
            value = node.findtext(tag)
            if value:
                algorithm_key, digest = key, value.strip()
                break
        yield _Entry(base / relative, algorithm_key, digest, size,
                     _moment(node.findtext("lastmodificationdate")))


def _as_opened(path: Path) -> str:
    """The absolute path a read of `path` opens, normalised the way `longpath`
    normalises it: lexically when a name in it is one Win32 would rewrite,
    through `abspath` otherwise. So the containment check below judges the
    file that would actually be read, `..` included."""
    text = str(path)
    if longpath.needs_literal(text):
        return os.path.normpath(os.path.join(os.getcwd(), text))
    return os.path.abspath(text)


def _inside(path: Path, folder: Path) -> bool:
    """Whether `path` is `folder` or below it, by path rather than by link.

    Lexical on purpose: a destination reached through a junction or a mapped
    drive is still the folder the operator named, and following links would
    call it outside. What this guards against is a manifest's own path text,
    an absolute path or a run of `..`, pointing at another folder or drive.
    """
    target = os.path.normcase(_as_opened(path))
    base = os.path.normcase(_as_opened(folder)).rstrip(os.sep)
    return target == base or target.startswith(base + os.sep)


def verify_manifest(
    manifest: Path,
    *,
    progress: Callable[[int, int, Path], None] | None = None,
    bypass_cache: bool = True,
    find_unlisted: bool = True,
    check_directories: bool = True,
    confine_to: Path | None = None,
) -> VerifyReport:
    """Re-hash everything an MHL describes and compare.

    `bypass_cache` evicts each file before reading it, so a freshly written tree
    is read off the device rather than out of memory.

    `check_directories` recomputes an ASC MHL manifest's directory hashes from
    the files the manifest lists, mirroring the writer, whose directory hashes
    and root hash cover only the job's own files. Files the manifest does not
    list are never hashed: they are reported as unlisted, which is information
    and not a failure, because a shared root legitimately holds other jobs. A
    rename still fails, as a missing listed file, with the new name shown
    alongside it as unlisted.

    An ASC MHL generation is read together with the generations before it in
    its history, so passing the newest one verifies the whole history: each
    path is judged by the latest generation that lists it, and each file is
    hashed once. Directory hashes stay the verified generation's own.

    `confine_to` is the folder a tree verify was asked about. A classic entry
    that resolves outside it fails as `OUTSIDE` and is never read: a manifest
    found under one destination must not pass that destination on the
    strength of files somewhere else. Verifying a manifest file directly
    passes no folder, and its entries go wherever its paths say. An ASC MHL
    entry is always confined to the history's own root, the folder holding
    `ascmhl/`, because the format defines its paths as relative to it.
    """
    manifest = Path(manifest)
    entries = list(_entries(manifest))
    #: Path -> earlier generations that agree with its latest record.
    witnesses: dict[str, list[_Witness]] = {}
    parsed = _ascmhl_root(manifest)
    if parsed is not None:
        # One view of the whole history, see `_earlier_generation_entries`.
        # Appended after the manifest's own entries, so the algorithm below
        # is still this generation's whenever it hashed anything.
        history = _earlier_generation_entries(manifest, entries)
        entries += history.entries
        witnesses = history.witnesses

    # ASC MHL keeps its manifests in `ascmhl/` at the root of the managed data,
    # so the folder above is what the recorded paths are relative to.
    managed_root = manifest.parent.parent
    #: Entry index -> why it is not read at all.
    outside: dict[int, str] = {}
    for index, entry in enumerate(entries):
        if entry.problem:
            continue
        if parsed is not None and not _inside(entry.path, managed_root):
            outside[index] = (f"outside the history's root {managed_root}: an "
                              "ASC MHL path must stay inside the folder holding "
                              f"{ASCMHL_DIRNAME}/")
        elif confine_to is not None and not _inside(entry.path, confine_to):
            outside[index] = (f"outside {confine_to}: this manifest does not "
                              "describe the folder being verified; verify the "
                              "folder it describes, or pass the manifest file "
                              "itself")
    report = VerifyReport(manifest=manifest,
                          algorithm=next((e.algorithm for i, e in enumerate(entries)
                                          if e.algorithm and i not in outside),
                                         "unknown"))
    #: What this generation itself hashed with, None when it hashed nothing.
    #: Its directory hashes are only recomputed against that: an entry
    #: inherited from an earlier generation says nothing about them.
    own_algorithm = next((e.algorithm for i, e in enumerate(entries)
                          if e.algorithm and i not in outside
                          and e.recorded_in is None), None)

    # Only what will be read describes the root: an entry pointing at another
    # drive would otherwise widen the unlisted scan to everything between.
    listed = {e.path.resolve() for i, e in enumerate(entries) if i not in outside}
    report.root = (managed_root if parsed is not None
                   else _described_root(manifest, listed))
    report.recorded_at = _recorded_at(manifest)
    report.job_name = _recorded_job_name(manifest)
    if parsed is not None:
        report.listings = history.listings
    ascmhl_root = parsed if check_directories else None
    recorded: dict[str, tuple[str, str]] = {}
    if ascmhl_root is not None:
        recorded, directory_algorithm = _ascmhl_directory_hashes(ascmhl_root)
        # Recomputing is only meaningful when the directory hashes and the file
        # hashes were taken with the same algorithm, by this generation. One
        # that hashed nothing of its own (every file it lists failed) has
        # directory hashes over no files; an inherited entry's algorithm used
        # to switch the check on for it, and a tree a later manifest had
        # repaired was then reported as changed.
        if not recorded or directory_algorithm != own_algorithm:
            ascmhl_root, recorded = None, {}

    #: Relative POSIX path -> what it hashes to now, feeding the directory pass.
    on_disk: dict[str, str] = {}
    #: Paths that can no longer stand as evidence, so that one bad file is not
    #: re-reported as a fresh failure for every directory above it.
    unsound: set[str] = set()

    def note(entry: _Entry, digest: str | None) -> str | None:
        """Record what a file hashes to now, a `digest` of `None` meaning it
        cannot stand as evidence at all. Returns the key it was filed under.

        Only the verified generation's own entries are noted. Its directory
        hashes cover its own files and nothing an earlier generation listed,
        so folding those in would fail every directory above them in a tree
        that is exactly as recorded."""
        if ascmhl_root is None or entry.recorded_in is not None:
            return None
        try:
            relative = entry.path.relative_to(managed_root).as_posix()
        except ValueError:
            return None
        if digest is None:
            unsound.add(relative)
        else:
            on_disk[relative] = digest
        return relative

    def _evict(path: Path) -> None:
        # A failed eviction leaves the verdicts alone but must stay visible:
        # a read served from the page cache checks memory against itself and
        # proves nothing about the device. Offload says so; verify must too.
        if not evict_from_cache(path) and not report.warnings:
            report.warnings.append(
                "could not evict files from the page cache on this platform, "
                "so this verification may have read from memory rather than "
                "the device")

    for index, entry in enumerate(entries):
        path, algorithm_key, expected = entry.path, entry.algorithm, entry.digest
        as_recorded = dict(expected_size=entry.size,
                           expected_modified=entry.modified,
                           recorded_in=entry.recorded_in,
                           agreed_by=tuple(witnesses.get(_entry_key(path), ())))
        if progress:
            progress(index, len(entries), path)

        if entry.problem:
            report.verdicts.append(FileVerdict(path, EntryResult.UNREADABLE,
                                               detail=entry.problem,
                                               **as_recorded))
            continue
        if index in outside:
            report.verdicts.append(FileVerdict(path, EntryResult.OUTSIDE,
                                               expected=expected,
                                               detail=outside[index],
                                               **as_recorded))
            continue
        if algorithm_key is None or not expected:
            # Including a hash the manifest itself disowned would contradict the
            # writer, which left it out of the directory hashes for the same
            # reason. Deliberately not noted either way. The recorded size and
            # date are kept: `supersede` needs them to tell a rerun of the same
            # card from a different card's file at the same path.
            report.verdicts.append(FileVerdict(path, EntryResult.NO_CHECKSUM,
                                               **as_recorded))
            continue
        if not longpath.exists(path):
            note(entry, None)
            report.verdicts.append(
                FileVerdict(path, EntryResult.MISSING, expected=expected,
                            **as_recorded))
            continue

        try:
            actual_size = longpath.stat(path).st_size
            if bypass_cache:
                _evict(path)
            actual = hash_file(path, algorithm_key)
        except OSError as exc:
            note(entry, None)
            report.verdicts.append(
                FileVerdict(path, EntryResult.UNREADABLE, expected=expected,
                            detail=str(exc), **as_recorded))
            continue

        # Case-folded for hex, exact for C4. An MHL is an interchange format,
        # and plenty of tools write their hex uppercase: comparing those with
        # `==` calls every byte-identical file a mismatch.
        matched = get_algorithm(algorithm_key).digests_match(actual, expected)
        relative = note(entry, actual)
        if not matched and relative is not None:
            unsound.add(relative)
        report.verdicts.append(FileVerdict(
            path,
            EntryResult.OK if matched else EntryResult.MISMATCH,
            expected=expected, actual=actual, actual_size=actual_size,
            **as_recorded,
        ))

    # Listing only (see the docstring): unlisted files are reported, never
    # hashed, so only a caller that asked for them pays for the walk.
    if find_unlisted:
        patterns = _ignore_patterns(ascmhl_root) if ascmhl_root is not None else []
        scan_root = (managed_root if ascmhl_root is not None
                     else _described_root(manifest, listed))
        # A classic manifest scans from the root it describes, which also
        # holds the tool's paperwork. A PDF is not a file the manifest forgot.
        paperwork = ([] if ascmhl_root is not None
                     else [REPORT_DIRECTORY_GLOB, REPORT_DIRECTORY_GLOB + "-[0-9]*"])
        own_folder = manifest.parent.resolve()

        # Listing only: nothing found here is hashed or folded into a directory
        # hash, so a root shared with other jobs costs a directory walk and not
        # a re-read of everything on it.
        for candidate in scan_root.rglob("*"):
            if not candidate.is_file() or candidate.suffix.lower() == ".mhl":
                continue
            # The history's own bookkeeping is not managed data.
            if ASCMHL_DIRNAME in candidate.parts:
                continue
            resolved = candidate.resolve()
            if resolved in listed:
                continue
            relative = candidate.relative_to(scan_root).as_posix()
            if _ignored(relative, patterns):
                continue
            if paperwork and (resolved.parent == own_folder
                              or _ignored(relative, paperwork)):
                continue
            # What the engine never copies is not a stowaway: Finder and
            # Explorer create these just by browsing the folder.
            if any(is_excluded(Path(part), DEFAULT_EXCLUDES)
                   for part in relative.split("/")):
                continue
            report.unlisted.append(candidate)

    if recorded:
        report.directories = _directory_verdicts(
            managed_root, recorded, report.algorithm, on_disk, unsound)

    return report


def _ascmhl_root(manifest: Path) -> ET.Element | None:
    """The parsed manifest, but only if it is an ASC MHL one.

    Classic MHL 1.1 has no concept of a directory hash, so there is nothing to
    re-check and nothing to read.
    """
    root = parse_manifest_xml(manifest)
    return root if root.tag == f"{{{ASCMHL_NAMESPACE}}}hashlist" else None


def _ascmhl_directory_hashes(
        root: ET.Element) -> tuple[dict[str, tuple[str, str]], str | None]:
    """The recorded (content, structure) per directory, and their algorithm.

    The root of the managed data is written as `<roothash>` inside
    `<processinfo>` rather than as one of the `<directoryhash>` elements, so it
    is keyed `"."` here to line up with what `ascmhl.directory_hashes` returns.
    """
    prefix = f"{{{ASCMHL_NAMESPACE}}}"
    recorded: dict[str, tuple[str, str]] = {}
    algorithm_key: str | None = None

    def pair(element: ET.Element) -> tuple[str, str] | None:
        nonlocal algorithm_key
        sides: list[str] = []
        for side in ("content", "structure"):
            holder = element.find(f"{prefix}{side}")
            if holder is None:
                return None
            for child in holder:
                name = child.tag.split("}")[-1]
                if name in _TAG_TO_ALGORITHM and child.text:
                    sides.append(child.text.strip())
                    algorithm_key = algorithm_key or _TAG_TO_ALGORITHM[name]
                    break
        return (sides[0], sides[1]) if len(sides) == 2 else None

    for element in root.iter(f"{prefix}roothash"):
        values = pair(element)
        if values:
            recorded["."] = values

    for element in root.iter(f"{prefix}directoryhash"):
        path_element = element.find(f"{prefix}path")
        if path_element is None or not path_element.text:
            continue
        values = pair(element)
        if values:
            recorded[path_element.text.strip().strip("/")] = values

    return recorded, algorithm_key


def _ignore_patterns(root: ET.Element) -> list[str]:
    """What the writer recorded as excluded from the managed data.

    Honouring it matters more here than for the unlisted list: a file the
    manifest deliberately ignored is not evidence, and folding it into a
    recomputed directory hash would make every directory above it mismatch.
    """
    prefix = f"{{{ASCMHL_NAMESPACE}}}"
    return [element.text.strip()
            for info in root.iter(f"{prefix}processinfo")
            for element in info.iter(f"{prefix}pattern")
            if element.text and element.text.strip()]


def _ignored(relative: str, patterns: list[str]) -> bool:
    """A pattern matches the path, any one component, or any ancestor of it.

    The ancestor case is what carries an excluded directory down to its
    contents. `--report-dir` two levels below the destination is recorded as
    `delivery/reports`, which matches neither the whole path nor any single
    component of `delivery/reports/JobReport.pdf`; without it the verifier
    folds the report it just wrote into the recomputed directory hashes.
    """
    parts = relative.split("/")
    ancestors = ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]
    for pattern in patterns:
        # An entry naming the path or a component exactly is taken literally
        # first. Manifests written before the writer escaped glob characters
        # hold names like `Shoot [Day 1]_Reports`, where fnmatch would read
        # `[Day 1]` as a character class and never match the folder.
        if pattern in ancestors or pattern in parts:
            return True
        if any(fnmatch.fnmatch(path, pattern) for path in ancestors):
            return True
        if any(fnmatch.fnmatch(part, pattern) for part in parts):
            return True
    return False


def _within(relative: str, directory: str) -> bool:
    return (directory == "."
            or relative == directory
            or relative.startswith(f"{directory}/"))


def _directory_verdicts(base: Path, recorded: dict[str, tuple[str, str]],
                        algorithm_key: str, on_disk: dict[str, str],
                        unsound: set[str]) -> list[DirectoryVerdict]:
    """Every recorded directory hash against the listed files as they stand now.

    `on_disk` holds only files the manifest lists, as the writer's tree did, so
    unrelated content under the same root cannot move a hash."""
    computed = ascmhl_directory_hashes(
        [(Path(relative), digest) for relative, digest in on_disk.items()],
        algorithm_key)

    # The same per-algorithm comparison the file hashes get: a directory hash
    # another tool wrote in uppercase hex describes the same tree.
    same = get_algorithm(algorithm_key).digests_match
    verdicts: list[DirectoryVerdict] = []
    for relative in sorted(recorded):
        expected_content, expected_structure = recorded[relative]
        path = base if relative == "." else base / relative
        # Explained when a file underneath was already reported by its own
        # verdict (missing, unreadable or mismatched).
        explained = any(_within(bad, relative) for bad in unsound)
        found = computed.get(relative)

        if found is None:
            # Nothing hashable is left underneath. Whether the folder itself
            # survives is the difference between emptied and gone.
            verdicts.append(DirectoryVerdict(
                path, relative,
                DirectoryResult.CHANGED if path.is_dir() else DirectoryResult.MISSING,
                expected_content=expected_content,
                expected_structure=expected_structure,
                explained_by_files=explained))
            continue

        actual_content, actual_structure = found
        if not same(actual_content, expected_content):
            result = DirectoryResult.CHANGED
        elif not same(actual_structure, expected_structure):
            result = DirectoryResult.RENAMED
        else:
            result = DirectoryResult.OK

        verdicts.append(DirectoryVerdict(
            path, relative, result,
            expected_content=expected_content, actual_content=actual_content,
            expected_structure=expected_structure, actual_structure=actual_structure,
            explained_by_files=explained and result is not DirectoryResult.OK))
    return verdicts


def _ascmhl_entries(manifest: Path, root: ET.Element) -> Iterator[_Entry]:
    """ASC MHL paths are relative to the root of the managed data, which is the
    parent of the `ascmhl` folder the manifest sits in."""
    base = manifest.parent.parent
    tag_prefix = f"{{{ASCMHL_NAMESPACE}}}"

    for node in root.iter(f"{tag_prefix}hash"):
        path_element = node.find(f"{tag_prefix}path")
        if path_element is None or not (path_element.text or "").strip():
            yield _no_path(manifest)
            continue
        try:
            size = int(path_element.get("size", ""))
        except ValueError:
            size = None

        algorithm_key = digest = None
        for child in node:
            name = child.tag.split("}")[-1]
            if name == "path" or not child.text:
                continue
            # A hash the manifest itself marked failed is not a reference.
            if child.get("action") == "failed":
                continue
            if name in _TAG_TO_ALGORITHM:
                algorithm_key = _TAG_TO_ALGORITHM[name]
                digest = child.text.strip()
                break
        yield _Entry(base / path_element.text.strip(), algorithm_key, digest,
                     size, _moment(path_element.get("lastmodificationdate")))


_GENERATION_NUMBER = re.compile(r"^([0-9]+)_")


def _earlier_generations(manifest: Path) -> list[Path]:
    """The generations of `manifest`'s history up to it, oldest first, not
    including `manifest` itself.

    A generation numbered the same as `manifest` is included: a history with
    two of one number is damaged, and leaving either out would hide what it
    records. A manifest without a number (not one this tool or the spec names)
    is taken as the newest, which is how `find_manifests` chose it.
    """
    if manifest.parent.name != ASCMHL_DIRNAME:
        return []
    match = _GENERATION_NUMBER.match(manifest.name)
    own = int(match.group(1)) if match else None
    itself = os.path.normcase(str(manifest.resolve()))
    earlier: list[Path] = []
    for candidate in ascmhl_existing_manifests(manifest.parent.parent):
        if os.path.normcase(str(candidate.resolve())) == itself:
            continue
        number = int(_GENERATION_NUMBER.match(candidate.name).group(1))
        if own is None or number <= own:
            earlier.append(candidate)
    return earlier


class _History(NamedTuple):
    """What `_earlier_generation_entries` learned from a history."""

    #: Entries of earlier generations to check with the manifest's own.
    entries: list[_Entry]
    #: Path -> the earlier records that agree with its latest one.
    witnesses: dict[str, tuple[_Witness, ...]]
    #: Generation -> its folder evidence, see `VerifyReport.listings`.
    listings: dict[Path, tuple[frozenset[str], frozenset[str]]]


def _earlier_generation_entries(manifest: Path, own: list[_Entry]) -> _History:
    """What earlier generations of an ASC MHL history record and `manifest`
    does not, the latest record of each path.

    A generation lists only what its own run handled. Card A002 offloaded into
    the root card A001 used writes a generation listing A002's files alone,
    and a `--skip-existing` rerun one listing only what it copied. Checking
    the newest generation by itself therefore passed a tree where A001's clip
    had failed, and never rechecked the files the rerun skipped. So a history
    is verified as one view: every path any generation lists, judged by the
    latest generation that lists it. A path whose latest record is failed or
    unhashed fails, exactly as an unhashed entry of the newest one does; one
    whose latest record has a hash is checked against it.

    An earlier *failure* is only dropped for a later record of the same
    source file: one with a hash, the same size and the same modification
    date, the rule `supersede` applies between manifests. Card A002's clip
    landing on the path card A001's clip failed at is a later record of that
    path and no evidence at all that A001's clip was copied, so A001's failed
    entry stays, and fails, beside it.

    An earlier failure that records no size or date has nothing of the source
    to compare. It is a file a cancelled job never reached, or a marker for a
    folder that could not be listed, and the job name each generation records
    (`ascmhl.job_name_from`) is what ties a rerun to it, as it is between
    classic manifests in `supersede`. It is dropped for a later generation
    that names the same job and lists the same path with a hash, or lists
    hashed files under the folder and nothing unhashed there. A generation
    with no job name (another tool's, or one written before the name was
    recorded) answers nothing this way, and nothing answers it.

    The record that answers a failure need not be the latest one. Job A's
    retry copies the clip its cancelled run never reached; job B later lists
    the same file, byte for byte, under its own name. B's is now the latest
    record of the path, and A's failure is still answered by A's retry,
    because the retry recorded the digest the path is being checked against.
    A record the latest one disagrees with answers nothing: what it described
    is no longer what is at the path. That holds for a folder marker as well:
    a retry that listed the folder's files answers the marker only while
    every one of those records still agrees with the latest record of its
    path. Once later content has replaced a file the retry listed, the retry
    is no evidence about the folder any more, and the marker stands.

    Of the records that agree with the latest one, one is kept per path for
    each distinct job and source (`FileVerdict.agreed_by`): the one with the
    latest recorded time, since `supersede` orders evidence by that time and
    a generation with a later number can carry an earlier date when two
    hosts' clocks disagree. So a path listed by twelve differently named
    jobs carries eleven, and one listed twelve times by the same job none.

    Failures are told apart by job as well as by path. Two jobs cancelled at
    one path are two failures, each answered by its own rerun; folded into
    one line, whichever job was repaired cleared the only record of both.

    Only a record per path and a set of folders per job is kept while
    reading, never a generation's whole list: a history of many generations
    that all list the same files costs what one of them does.

    An earlier generation that cannot be read is an error, never skipped: it
    may be the only record of a failure.
    """
    root_key = _entry_key(manifest.parent.parent)
    own_job = _recorded_job_name(manifest)
    #: Generation (None for `manifest` itself) -> the job it names.
    jobs: dict[Path | None, str | None] = {None: own_job}
    #: Generation -> when it says it was written.
    moments: dict[Path | None, _dt.datetime | None] = {
        None: _recorded_at(manifest)}
    #: Path -> the record it is judged by, the latest one.
    latest: dict[str, _Entry] = {}
    #: Path -> earlier hashed records that agree with the latest on the
    #: digest, by (job, size, date): who else recorded what is at the path
    #: now. One per identity, the one with the latest recorded time.
    repairs: dict[str, dict[_Identity, _Witness]] = {}
    #: Generation -> its folder evidence, for the caller.
    evidence: dict[Path, tuple[frozenset[str], frozenset[str]]] = {}
    #: So generations listing the same folders share one set.
    shared: dict[frozenset[str], frozenset[str]] = {}
    #: (job, folders it lists files under whose hashes still stand, folders
    #: it lists anything else under), for the generations read so far. A hash
    #: stands while the latest record of its path agrees with it.
    listings: set[tuple[str, frozenset[str], frozenset[str]]] = set()
    #: Failures already reported, so one source failing in three generations
    #: is one line.
    failed: set[tuple[str, int | None, _dt.datetime | None, str | None]] = set()

    def mark(key: str, entry: _Entry, job: str | None,
             ) -> tuple[str, int | None, _dt.datetime | None, str | None]:
        # An entry with a size and date is its source, whoever listed it.
        # One with neither is only told apart by the job.
        return (key, entry.size, entry.modified,
                (job or "").casefold() if _nameless(entry) else None)

    def listed(generation: Path, job: str | None, hashed_in: set[str],
               unhashed_in: set[str]) -> None:
        if job:
            pair = tuple(shared.setdefault(folders, folders) for folders in
                         (frozenset(hashed_in), frozenset(unhashed_in)))
            evidence[generation] = pair
            listings.add((job.casefold(), *pair))

    hashed_in: set[str] = set()
    unhashed_in: set[str] = set()
    for entry in own:
        key = _entry_key(entry.path)
        judged = latest.setdefault(key, entry)
        if own_job:
            _add_folders(key, hashed_in if _stands(entry, judged)
                         else unhashed_in, root_key)
        if not _hashed(entry):
            failed.add(mark(key, entry, own_job))
    listed(manifest, own_job, hashed_in, unhashed_in)

    found: list[_Entry] = []
    for generation in reversed(_earlier_generations(manifest)):
        try:
            root = parse_manifest_xml(generation)
        except ET.ParseError as exc:
            raise ValueError(f"earlier generation {generation.name} of this "
                             f"history cannot be read: {exc}") from exc
        if root.tag != f"{{{ASCMHL_NAMESPACE}}}hashlist":
            raise ValueError(f"earlier generation {generation.name} of this "
                             "history is not an ASC MHL manifest")
        job = jobs[generation] = ascmhl_job_name(root)
        moment = moments[generation] = _recorded_at_root(root)
        hashed_in, unhashed_in = set(), set()
        for entry in _ascmhl_entries(generation, root):
            key = _entry_key(entry.path)
            judged = latest.get(key)
            if job:
                _add_folders(key, hashed_in if _stands(entry, judged or entry)
                             else unhashed_in, root_key)
            if _hashed(entry):
                if judged is None:
                    entry = entry._replace(recorded_in=generation)
                    latest[key] = entry
                    found.append(entry)
                elif _hashed(judged) and _same_digest(entry, judged):
                    # A hash a later generation replaced with the same one:
                    # the later record is what the path is checked against,
                    # and this one says who else vouched for those bytes.
                    # One per job and source. Of two alike, the one with
                    # the later recorded time, and a record like the latest
                    # one only when it is dated after it.
                    identity = _identity(job, entry)
                    rival = repairs.get(key, {}).get(identity)
                    if rival is not None:
                        wanted = _later(moment, rival.moment)
                    elif identity == _identity(jobs[judged.recorded_in], judged):
                        wanted = _later(moment, moments[judged.recorded_in])
                    else:
                        wanted = True
                    if wanted:
                        repairs.setdefault(key, {})[identity] = _Witness(
                            job, entry.size, entry.modified, generation, moment)
                continue

            if judged is None:
                if _nameless(entry) and _folder_listed(key, job, listings):
                    continue
                latest[key] = entry = entry._replace(recorded_in=generation)
            elif _hashed(judged) and any(
                    _answers(witness, entry, job) for witness in (
                        _Witness(jobs[judged.recorded_in], judged.size,
                                 judged.modified, judged.recorded_in),
                        *repairs.get(key, {}).values())):
                continue
            else:
                entry = entry._replace(recorded_in=generation)
            marked = mark(key, entry, job)
            if marked in failed:
                continue
            failed.add(marked)
            found.append(entry)
        # Only now: a marker is answered by a later generation, never by the
        # one it is in.
        listed(generation, job, hashed_in, unhashed_in)
    return _History(found,
                    {key: tuple(kept.values()) for key, kept in repairs.items()},
                    evidence)


#: (job, size, date) of a hashed record: what it can answer a failure by.
_Identity = tuple[str, "int | None", "_dt.datetime | None"]


def _identity(job: str | None, entry: _Entry) -> _Identity:
    return ((job or "").casefold(), entry.size, entry.modified)


def _later(moment: _dt.datetime | None, than: _dt.datetime | None) -> bool:
    """Whether `moment` is known to be after `than`. A record with no date is
    never preferred; one with a date is preferred to one without."""
    if moment is None:
        return False
    if than is None:
        return True
    try:
        return moment > than
    except TypeError:        # one carries a UTC offset, the other does not
        return False


class _Witness(NamedTuple):
    """A hashed record of a path, as far as it can answer an earlier failure:
    the job that wrote it, the source facts it recorded, and the generation
    it is in (None for the generation being verified)."""

    job: str | None
    size: int | None
    modified: _dt.datetime | None
    recorded_in: Path | None = None
    #: When that generation says it was written.
    moment: _dt.datetime | None = None


def _stands(entry: _Entry, judged: _Entry) -> bool:
    """Whether `entry`'s hash is still the record of what is at its path:
    it has one, and the latest record of the path (`judged`, which may be
    the entry itself) has the same one."""
    if not _hashed(entry):
        return False
    return judged is entry or (_hashed(judged) and _same_digest(entry, judged))


def _answers(witness: _Witness, failure: _Entry, job: str | None) -> bool:
    """Whether a hashed record answers an earlier unhashed one of its path:
    the same source file, or, when the failure records nothing of its source,
    the same job."""
    return (_same_facts(failure.size, failure.modified,
                        witness.size, witness.modified)
            or (_nameless(failure) and _same_job(job, witness.job)))


def _nameless(entry: _Entry) -> bool:
    """Unhashed, with no size and no date: a file a cancelled job never
    reached, or a folder marker."""
    return (not _hashed(entry) and entry.size is None
            and entry.modified is None)


def _same_digest(a: _Entry, b: _Entry) -> bool:
    if a.algorithm != b.algorithm or not a.algorithm:
        return False
    try:
        return get_algorithm(a.algorithm).digests_match(a.digest, b.digest)
    except (KeyError, ValueError):
        return False


def _add_folders(key: str, into: set[str], stop: str) -> None:
    """Add every folder above the entry at `key`, up to the history's root.
    Stops at a folder already there, whose own ancestors were added with it."""
    folder = os.path.dirname(key)
    while len(folder) >= len(stop) and folder not in into:
        into.add(folder)
        above = os.path.dirname(folder)
        if above == folder:
            break
        folder = above


def _folder_listed(folder_key: str, job: str | None,
                   listings: set[tuple[str, frozenset[str], frozenset[str]]],
                   ) -> bool:
    """Whether a later generation of the same job lists the inside of a folder
    an earlier one could only mark: at least one hashed file under it, and
    nothing unhashed. Those files are then checked like any other."""
    if not job:
        return False
    folder, name = folder_key.rstrip(os.sep), job.casefold()
    return any(listed_by == name and folder in hashed_in
               and folder not in unhashed_in
               for listed_by, hashed_in, unhashed_in in listings)

def _hashed(entry: _Entry) -> bool:
    return bool(entry.algorithm and entry.digest)


def _described_root(manifest: Path, listed: set[Path]) -> Path:
    """The managed root a classic manifest belongs to.

    This tool files a manifest in `<name>_Reports/` (or `-2` and up) inside
    the destination, so the root is the folder holding that one; a manifest
    anywhere else describes its own folder. That root is used whenever every
    listed file is inside it.

    It used to be the common ancestor of the listed files, which is the file
    itself for a one-entry manifest (and a file has nothing under it to scan)
    and only a subfolder when every entry shares one, so files beside them
    were never reported as missing from the manifest. Failing the root test
    (an old manifest written to a separate report folder), the common
    ancestor of the listed files' *folders* is the fallback.
    """
    folder = manifest.parent
    root = (folder.parent
            if fnmatch.fnmatch(folder.name, REPORT_DIRECTORY_GLOB)
            or fnmatch.fnmatch(folder.name, REPORT_DIRECTORY_GLOB + "-[0-9]*")
            else folder)
    if not listed:
        return root
    try:
        resolved_root = root.resolve()
        if all(path.is_relative_to(resolved_root) for path in listed):
            return root
        return Path(os.path.commonpath([str(p.parent) for p in listed]))
    except (OSError, ValueError):
        return folder


def _recorded_at(manifest: Path) -> _dt.datetime | None:
    """When the manifest says it was written, from its own creator info.

    MHL 1.1 records `finishdate` (falling back to `startdate`); ASC MHL records
    `creationdate`. A value that will not parse is treated as absent rather
    than guessed at, and the file's mtime is never used: copying an archive
    to another drive rewrites mtimes, which says nothing about which run came
    later.
    """
    try:
        root = parse_manifest_xml(manifest)
    except (OSError, ET.ParseError):
        return None
    return _recorded_at_root(root)


def _recorded_at_root(root: ET.Element) -> _dt.datetime | None:
    """`_recorded_at` for a manifest that is already parsed."""
    prefix = (f"{{{ASCMHL_NAMESPACE}}}"
              if root.tag == f"{{{ASCMHL_NAMESPACE}}}hashlist" else "")
    info = root.find(f"{prefix}creatorinfo")
    if info is None:
        return None
    names = ("creationdate",) if prefix else ("finishdate", "startdate")
    for name in names:
        text = (info.findtext(f"{prefix}{name}") or "").strip()
        if not text:
            continue
        return _moment(text)
    return None


def _recorded_job_name(manifest: Path) -> str | None:
    """The job name a manifest records: `creatorinfo/name` in a classic one,
    the `Job: ` comment in an ASC MHL generation (`ascmhl.job_name_from`).

    None when it records none. A generation written before the name was
    recorded, or by another tool, has none, and nothing that depends on job
    identity can match it.
    """
    try:
        root = parse_manifest_xml(manifest)
    except (OSError, ET.ParseError):
        return None
    if root.tag == f"{{{ASCMHL_NAMESPACE}}}hashlist":
        return ascmhl_job_name(root)
    name = (root.findtext("creatorinfo/name") or "").strip()
    return name or None


_NUMBERED = re.compile(r"^(?P<base>.*)-(?P<number>[0-9]+)$")


def _numbering(manifest: Path) -> tuple[tuple[str, ...], tuple[int, ...]]:
    """(series, position) of a manifest in this tool's numbering.

    A classic manifest is `<name>_Reports[-N]/JobReport[-N].mhl`; two of them
    are in one series when everything but the numbers matches, and the later
    numbers are the later run. An ASC MHL generation is numbered by its
    `0001_` prefix within its own `ascmhl/` folder. Only a manifest in the
    same series can be ordered by name; across series the answer is unknown.
    """
    folder = manifest.parent
    if folder.name == ASCMHL_DIRNAME:
        match = re.match(r"^([0-9]+)_", manifest.name)
        number = int(match.group(1)) if match else 0
        return ("ascmhl", os.path.normcase(str(folder))), (number,)

    folder_name, folder_number = folder.name, 1
    match = _NUMBERED.match(folder.name)
    if match and fnmatch.fnmatch(match.group("base"), REPORT_DIRECTORY_GLOB):
        folder_name, folder_number = match.group("base"), int(match.group("number"))

    stem, file_number = manifest.stem, 1
    match = _NUMBERED.match(manifest.stem)
    if match:
        stem, file_number = match.group("base"), int(match.group("number"))

    series = ("mhl", os.path.normcase(str(folder.parent)),
              os.path.normcase(folder_name), os.path.normcase(stem))
    return series, (folder_number, file_number)


def _is_newer(candidate: Path, than: Path,
              when: Callable[[Path], _dt.datetime | None] = _recorded_at) -> bool:
    """Whether manifest `candidate` is known to have been written after `than`.

    The manifests' own timestamps (`when`) decide when both have one and they
    differ. Otherwise (equal to the second, which two quick runs manage, or
    missing) the numbering decides, and only within one series. Anything else
    is not known to be newer, which keeps the older entry failing.
    """
    a, b = when(candidate), when(than)
    if a is not None and b is not None:
        try:
            if a != b:
                return a > b
        except TypeError:
            # One carries a UTC offset and the other does not.
            pass
    series_a, position_a = _numbering(candidate)
    series_b, position_b = _numbering(than)
    return series_a == series_b and position_a > position_b


def _same_root(a: VerifyReport, b: VerifyReport) -> bool:
    if a.root is None or b.root is None:
        return False
    try:
        return (os.path.normcase(str(a.root.resolve()))
                == os.path.normcase(str(b.root.resolve())))
    except OSError:
        return False


def _entry_key(path: Path) -> str:
    # Lexical on purpose, as `reports.mhl._relative` is: `abspath` trims a
    # trailing dot on Windows and would make `clip.mov.` match `clip.mov`.
    return os.path.normcase(os.path.normpath(str(path)))


def _same_instant(a: _dt.datetime | None, b: _dt.datetime | None) -> bool:
    """Both recorded, and the same moment.

    Two aware values are compared as instants, so the same moment written
    with a different UTC offset (MHL 1.1 writes local time, ASC MHL writes
    UTC) still matches. An aware value never matches a naive one: there is no
    knowing which instant the naive one meant.
    """
    if a is None or b is None:
        return False
    if (a.utcoffset() is None) != (b.utcoffset() is None):
        return False
    return a == b


def _same_source(older: FileVerdict, newer: FileVerdict) -> bool:
    """Whether two entries for one path describe the same source file.

    Both sizes and modification dates come from the *source* file, so a
    genuine rerun of the same card records the same pair, and a different
    card's clip at the same relative path almost never does. Either value
    missing on either side is not a match: the older entry keeps failing.
    """
    return _same_facts(older.expected_size, older.expected_modified,
                       newer.expected_size, newer.expected_modified)


def _same_facts(size_a: int | None, modified_a: _dt.datetime | None,
                size_b: int | None, modified_b: _dt.datetime | None) -> bool:
    return (size_a is not None and size_a == size_b
            and _same_instant(modified_a, modified_b))


def _records_nothing(entry: FileVerdict) -> bool:
    """An entry with neither a size nor a modification date.

    That is how a file a cancelled job never reached is written: the job knew
    its path and nothing else. There is no source fact to compare, so only
    the job name can tie a rerun's entry to it; see `supersede`.
    """
    return entry.expected_size is None and entry.expected_modified is None


def _same_job(a: str | None, b: str | None) -> bool:
    """Two recorded job names are the same job, ignoring case. A manifest
    that records no job name matches nothing.

    The names are compared whole. A manifest records the job's own name
    (`Job.recorded_name`), without the `-2` the queue adds to a name that is
    taken, so a rerun already carries the name of the run it repeats. Taking
    a trailing number off here instead made `Shoot-100` and `Shoot-101` one
    job, and kept a card really called `A001-2` from ever matching its own
    rerun, `A001-2-2`."""
    if not a or not b:
        return False
    return a.casefold() == b.casefold()


def _folder_answered(folder_key: str, newer: VerifyReport,
                     counts: Callable[[Path], bool]) -> Path | None:
    """The manifest that answers a folder marker from `newer`, or None.

    Everything `newer` lists under the folder must be accounted for: matched
    now, or an unhashed entry that has itself been superseded. A missing,
    mismatched or unreadable entry there, or an unhashed one nothing has
    answered, means the folder is not; and at least one file must have
    matched. And a manifest that `counts`, that is, one that names the
    marker's job and was written after it, must be what accounts for it.

    The superseded entries matter in a history, whose report holds every
    job's records. Job B failing to read its own clip in the folder, and
    repairing it, leaves an unhashed entry there that B's repair answers.
    That entry is settled, and is no reason to take back the credit job A's
    retry earned for the folder. So `supersede` settles files before
    folders.

    For a classic manifest that is the manifest itself. An ASC MHL report
    lists files from every generation of its history, and a file matching
    now says nothing about which generation it is evidence for. So there the
    answer is a generation that counts and whose own listing of the folder
    still stands whole (`VerifyReport.listings`): it lists hashed files
    under the folder, and every one of them is still the latest record of
    its path. A retry that listed two clips, one of which later content has
    replaced, no longer accounts for the folder, though its other clip still
    matches.
    """
    prefix = folder_key.rstrip(os.sep) + os.sep
    under = [v for v in newer.verdicts if _entry_key(v.path).startswith(prefix)]
    matched = [v for v in under if v.result is EntryResult.OK and v.expected]
    settled = [v for v in under if v.result is EntryResult.NO_CHECKSUM
               and v.superseded_by is not None]
    if not matched or len(matched) + len(settled) != len(under):
        return None
    if not newer.listings:
        return newer.manifest if counts(newer.manifest) else None
    folder = folder_key.rstrip(os.sep)
    for generation, (standing, other) in newer.listings.items():
        if folder in standing and folder not in other and counts(generation):
            return generation
    return None


def supersede(reports: list[VerifyReport]) -> None:
    """Let a later manifest answer an earlier one's unhashed entries.

    A failed run writes the files it could not read with no hash, and a rerun
    that copies them writes a new manifest beside the old one rather than over
    it. Without this the old manifest's unhashed entries fail `verify` forever.

    One direction only. An entry is superseded when it has no hash in its own
    manifest, and a newer manifest for the same destination root lists the
    same path with a hash that matched just now, and both entries record the
    same size and the same last-modification date. Those two come from the
    source file, so they are what ties the entries to one card: without them
    card A002's clip would answer card A001's failed clip at the same relative
    path, and the tree would pass with A001's clip never copied. An entry
    that records one of the two and not the other is not superseded.

    An entry that records neither is a file a cancelled job never reached.
    Cancel and rerun is the ordinary way to recover, so that entry is answered
    by a matching file in a newer manifest that names the same job
    (`_same_job`), the same rule a folder marker gets below.

    A hashed entry is never superseded, so a copy corrupted since an earlier
    run cannot hide behind a later manifest; and an unhashed entry never
    answers anything. Directory hash failures are untouched, so a manifest
    that has them still fails.

    A source folder that could not be listed (or was a skipped link) is
    recorded as one unhashed entry at the folder's path, and a rerun lists the
    files inside it, never the folder. So such a marker is also superseded by a
    newer manifest for the same root that lists at least one hashed file under
    that folder, when every entry it lists under the folder matched and none of
    them is unhashed. A marker records no size or date, so here the two
    manifests must also name the same job (`_same_job`); a manifest that
    records no job name (an ASC MHL generation written before the name was
    recorded, or by another tool) answers no marker and has none answered.
    Only an entry that records no size or date is treated as a marker: a
    failed *file* records both, and is answered by the same source file or
    not at all.

    "Later" is judged entry by entry, by the manifest that *recorded* each
    one. An ASC MHL report carries the entries of every generation of its
    history (`FileVerdict.recorded_in`), so the report's own date is only its
    newest generation's. Going by that date let a checksum recorded in
    generation 1 answer a failure written after it, once any later generation
    existed, and stopped a repair written between two generations from
    answering generation 1's failure. `superseded_by` names the manifest
    that recorded the answer. The job name is read the same way, from the
    manifest that recorded each entry.

    Entries of one ASC MHL history never answer each other here: that is
    settled when the history is read, by `_earlier_generation_entries`.
    """
    moments: dict[Path, _dt.datetime | None] = {
        report.manifest: report.recorded_at for report in reports}
    jobs: dict[Path, str | None] = {
        report.manifest: report.job_name for report in reports}

    def when(manifest: Path) -> _dt.datetime | None:
        if manifest not in moments:
            moments[manifest] = _recorded_at(manifest)
        return moments[manifest]

    def job_of(manifest: Path) -> str | None:
        if manifest not in jobs:
            jobs[manifest] = _recorded_job_name(manifest)
        return jobs[manifest]

    def sweep(folders: bool) -> bool:
        """One pass over every pair of reports, answering files or folder
        markers. Returns whether anything was superseded."""
        changed = False
        for older in reports:
            pending = [v for v in older.verdicts
                       if v.result is EntryResult.NO_CHECKSUM
                       and v.superseded_by is None]
            if not pending:
                continue
            for newer in reports:
                if newer is older or not _same_root(newer, older):
                    continue
                matched = {_entry_key(v.path): v for v in newer.verdicts
                           if v.result is EntryResult.OK and v.expected}
                for verdict in pending:
                    if verdict.superseded_by is not None:
                        continue
                    failed_in = verdict.recorded_in or older.manifest

                    def same_job_later(manifest: Path,
                                       failed_in: Path = failed_in) -> bool:
                        return (_same_job(job_of(failed_in), job_of(manifest))
                                and _is_newer(manifest, failed_in, when))

                    key = _entry_key(verdict.path)
                    answer = matched.get(key)
                    if folders:
                        if answer is None and _records_nothing(verdict):
                            verdict.superseded_by = _folder_answered(
                                key, newer, same_job_later)
                    elif answer is not None:
                        # The record the file was checked against, then any
                        # earlier generation that recorded the same digest:
                        # job A's retry still answers A's failure after job B
                        # listed the same bytes and became the latest record.
                        candidates = [
                            (answer.recorded_in or newer.manifest,
                             answer.expected_size, answer.expected_modified),
                            *((w.recorded_in, w.size, w.modified)
                              for w in answer.agreed_by
                              if w.recorded_in is not None)]
                        for answered_in, size, modified in candidates:
                            if _same_facts(verdict.expected_size,
                                           verdict.expected_modified,
                                           size, modified):
                                if _is_newer(answered_in, failed_in, when):
                                    verdict.superseded_by = answered_in
                                    break
                            elif (_records_nothing(verdict)
                                  and same_job_later(answered_in)):
                                verdict.superseded_by = answered_in
                                break
                    changed = changed or verdict.superseded_by is not None
        return changed

    # Files first. A folder is accounted for only when everything listed
    # under it is, and an unhashed file there may be answered by a manifest
    # that comes later in the list than the one being asked about the
    # folder. Then folders, until nothing changes: a marker can sit under
    # another marker's folder.
    sweep(folders=False)
    while sweep(folders=True):
        pass


def verify_tree(root: Path, **options) -> list[VerifyReport]:
    """Verify every MHL found under `root`, with `supersede` applied. Every
    entry is confined to `root`; see `verify_manifest`."""
    options.setdefault("confine_to", Path(root))
    reports = [verify_manifest(manifest, **options)
               for manifest in find_manifests(root)]
    supersede(reports)
    return reports
