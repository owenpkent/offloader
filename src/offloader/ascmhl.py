"""ASC MHL v2.0 — the format ARRI and the ASC recommend.

Classic MHL 1.1 records one flat list of checksums. ASC MHL records a *history*:
a numbered series of manifests in an `ascmhl/` folder at the root of the managed
data, tied together by a chain file that identifies each manifest by its C4 ID.
Each generation labels every hash `original`, `verified` or `failed`, so a
delivery carries the evidence of where in the chain a file went wrong rather
than only that it did.

Everything here was validated against the reference implementation's own worked
example (`ascmitc/mhl`, scenario 02): file hashes, both directory hash variants,
the root hash, and the C4 in the chain file all reproduce byte for byte.
"""

from __future__ import annotations

import datetime as _dt
import errno
import glob
import os
import platform
import re
import secrets
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

from . import PRODUCT_NAME, __version__, longpath
from .hashers import (
    _C4_ALPHABET,
    ALGORITHMS,
    c4_of_bytes,
    get_algorithm,
    new_hasher,
)
from .models import Job
from .util import xml_safe

ASCMHL_DIRNAME = "ascmhl"
CHAIN_FILENAME = "ascmhl_chain.xml"
NAMESPACE = "urn:ASC:MHL:v2.0"
DIRECTORY_NAMESPACE = "urn:ASC:MHL:DIRECTORY:v2.0"
VERSION = "2.0"

#: The spec's ProcessType values.
PROCESS_TRANSFER = "transfer"    # data was copied, archived or restored
PROCESS_IN_PLACE = "in-place"    # a manifest taken over data that did not move
PROCESS_FLATTEN = "flatten"

#: HashFormatType action values.
ACTION_ORIGINAL = "original"
ACTION_VERIFIED = "verified"
ACTION_FAILED = "failed"

#: The largest manifest or chain file read. An entry is about 300 bytes with a
#: realistic path, so this is a job of some three and a half million files; it
#: exists so a file on a removable card cannot make the reader allocate without
#: limit. The element tree costs several times the file's size in memory.
MAX_MANIFEST_BYTES = 1024 * 1024 * 1024

_MANIFEST_PATTERN = re.compile(r"^(\d{4,})_.*\.mhl$", re.IGNORECASE)

#: How a generation names the job that wrote it, in `creatorinfo/comment`.
#: The schema has no field for a job; `comment` is its free-text one. `verify`
#: reads the name back, because it is the only thing that ties a rerun to an
#: entry that records no size or date (a file a cancelled job never reached,
#: a folder that could not be listed).
JOB_COMMENT_PREFIX = "Job: "


def job_name_from(root: ET.Element) -> str | None:
    """The job name an ASC MHL generation records, or None.

    None for a manifest another tool wrote, or one written before the name
    was recorded. `comment` is ordinary free text, and an operator of some
    other exporter may well have typed `Job: A001` into it, so the convention
    is only read from a generation whose `creatorinfo/tool` is this tool. A
    comment that does not start with the prefix is never taken for a name.
    """
    creator = f"{{{NAMESPACE}}}creatorinfo/{{{NAMESPACE}}}"
    if (root.findtext(f"{creator}tool") or "").strip() != PRODUCT_NAME:
        return None
    text = root.findtext(f"{creator}comment") or ""
    if not text.startswith(JOB_COMMENT_PREFIX):
        return None
    return text[len(JOB_COMMENT_PREFIX):].strip() or None


def parse_manifest_xml(path: Path | str) -> ET.Element:
    """The root element of a manifest or chain file, read with limits.

    A manifest comes off removable media, and ElementTree expands internal
    entities, so a hand-made one could ask for gigabytes of nested entities.
    An entity can only be declared inside a doctype and no real MHL writer
    emits one, so a doctype is refused, as is a file over
    `MAX_MANIFEST_BYTES`. A refusal raises `ET.ParseError`, exactly what an
    unparseable file raises, so every caller treats it the way it already
    treats a manifest it cannot read. `OSError` passes through as it always
    did.

    The parser itself reports the doctype, before anything declared in it can
    be used, so the check cannot be hidden by an encoding and is not fooled by
    the word appearing in a comment or a filename.
    """
    name = Path(path).name

    class _Refusing(ET.TreeBuilder):
        def doctype(self, *_declaration: object) -> None:
            raise ET.ParseError(
                f"{name} declares a DOCTYPE, which a manifest never needs; "
                "it was not read")

    parser = ET.XMLParser(target=_Refusing())
    read = 0
    with open(path, "rb") as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block:
                break
            read += len(block)
            if read > MAX_MANIFEST_BYTES:
                raise ET.ParseError(
                    f"{name} is larger than the {MAX_MANIFEST_BYTES} byte "
                    "limit for a manifest and was not read")
            parser.feed(block)
    return parser.close()


def _utc(when: _dt.datetime | float) -> _dt.datetime:
    if isinstance(when, (int, float)):
        when = _dt.datetime.fromtimestamp(when, tz=_dt.timezone.utc)
    if when.tzinfo is None:
        when = when.astimezone()
    return when.astimezone(_dt.timezone.utc)


def _iso(when: _dt.datetime | float) -> str:
    return _utc(when).replace(microsecond=0).isoformat()


def manifest_filename(sequence: int, folder_name: str,
                      when: _dt.datetime) -> str:
    """`0001_A002R2EC_2020-01-07_080228Z.mhl`, per section 6.3."""
    moment = _utc(when)
    return (f"{sequence:04d}_{folder_name}_{moment:%Y-%m-%d}_"
            f"{moment:%H%M%S}Z.mhl")


# ------------------------------------------------------------------ hashing


def _digest_bytes(digest: str, algorithm_key: str) -> bytes:
    """The raw bytes a digest stands for. Hex for most formats; a C4 ID is
    base58 text, decoded to its 64 SHA-512 bytes, which is what the reference
    implementation (`ascmhl/hasher.py`, `C4.bytes_from_string_digest`) feeds
    into a hash of hashes."""
    if algorithm_key != "c4":
        return bytes.fromhex(digest)
    if len(digest) != 90 or not digest.startswith("c4"):
        raise ValueError(f"not a C4 ID: {digest!r}")
    value = 0
    for character in digest[2:]:
        value = value * 58 + _C4_ALPHABET.index(character)
    try:
        return value.to_bytes(64, "big")
    except OverflowError:
        raise ValueError(f"not a C4 ID: {digest!r}") from None


def hash_of_hashes(digests: list[str], algorithm_key: str) -> str:
    """Appendix G: sort the hashes lexicographically, write their bytes into a
    fresh generator, digest."""
    hasher = new_hasher(algorithm_key)
    for digest in sorted(digests):
        hasher.update(_digest_bytes(digest, algorithm_key))
    return hasher.hexdigest()


def _structure_entry(name: str, digest: str, algorithm_key: str) -> str:
    """A child's encoded name concatenated with its encoded hash, hashed."""
    hasher = new_hasher(algorithm_key)
    hasher.update(name.encode("utf-8") + _digest_bytes(digest, algorithm_key))
    return hasher.hexdigest()


@dataclass
class _Node:
    """One directory in the managed data set."""

    name: str
    #: name -> (digest, action). The action is kept because a `failed` hash
    #: must still be *recorded* — that is the evidence of where the chain broke
    #: — while being excluded from any directory hash computed over it.
    files: dict[str, tuple[str, str]] = field(default_factory=dict)
    directories: dict[str, _Node] = field(default_factory=dict)

    def child(self, name: str) -> _Node:
        return self.directories.setdefault(name, _Node(name))


def _build_tree(entries: list[tuple[Path, str, str]]) -> _Node:
    root = _Node("")
    for relative, digest, action in entries:
        node = root
        for part in relative.parts[:-1]:
            node = node.child(part)
        node.files[relative.name] = (digest, action)
    return root


def _directory_hashes(node: _Node, algorithm_key: str, prefix: str = ".",
                      sink: dict[str, tuple[str, str]] | None = None,
                      ) -> tuple[str, str]:
    """(content, structure) for a directory, computed bottom-up.

    Only hashes that stand as evidence contribute: a `failed` hash means the
    file is not what it was, so folding it in would produce a directory hash
    that certifies a known-bad tree.

    `sink`, when given, collects every directory's pair on the way back up,
    keyed by relative POSIX path.
    """
    content_inputs: list[str] = []
    structure_inputs: list[str] = []

    for name in sorted(node.directories):
        child_content, child_structure = _directory_hashes(
            node.directories[name], algorithm_key,
            name if prefix == "." else f"{prefix}/{name}", sink)
        content_inputs.append(child_content)
        structure_inputs.append(
            _structure_entry(name, child_structure, algorithm_key))

    for name in sorted(node.files):
        digest, action = node.files[name]
        if action == ACTION_FAILED:
            continue
        content_inputs.append(digest)
        structure_inputs.append(_structure_entry(name, digest, algorithm_key))

    pair = (hash_of_hashes(content_inputs, algorithm_key),
            hash_of_hashes(structure_inputs, algorithm_key))
    if sink is not None:
        sink[prefix] = pair
    return pair


def directory_hashes(entries: list[tuple[Path, str]],
                     algorithm_key: str) -> dict[str, tuple[str, str]]:
    """Every directory's (content, structure) pair, keyed by relative POSIX
    path, with `"."` for the root of the managed data.

    Exposed so a verifier can recompute from what is on disk what the writer
    recorded. Only directories holding at least one file appear, which is
    exactly the set the writer emits a `directoryhash` for.

    Pass only hashes that stand as evidence, excluding a failed one is the
    caller's job here, the writer having already done it through the `action`
    it recorded.
    """
    sink: dict[str, tuple[str, str]] = {}
    tree = _build_tree([(relative, digest, ACTION_ORIGINAL)
                        for relative, digest in entries])
    _directory_hashes(tree, algorithm_key, ".", sink)
    return sink


# ------------------------------------------------------------------ history


def ascmhl_dir(root: Path) -> Path:
    return Path(root) / ASCMHL_DIRNAME


def _default_ignores(job: Job, root: Path, report_dir: Path | None) -> list[str]:
    """The history's own folder, plus the job's paperwork.

    Reports are written into the destination *after* this manifest, and they
    are not managed data: nothing lists them, and the directory hashes here do
    not cover them. Recording them as ignored is what stops a verifier folding
    the tool's own output back into a recomputed hash and reporting the report
    it just wrote as a change to the tree.

    Two entries rather than one because they can differ: `--report-dir` moves
    the PDF and CSV, while thumbnails always land in the job's own folder in
    the first copy (`<name>_Reports`, or `-2` and up when that name was taken
    or is part of the data being copied, in which case it is data). A report
    directory outside this copy needs no pattern, and one that *is* the copy
    cannot have one, ignoring `.` would ignore everything.
    """
    root = Path(root)
    patterns = [ASCMHL_DIRNAME]
    for candidate in (report_dir, job.report_dir_for(root)):
        if candidate is None:
            continue
        try:
            relative = Path(candidate).resolve().relative_to(root.resolve()).as_posix()
        except (ValueError, OSError):
            continue
        if relative in (".", ""):
            continue
        # Entries are glob patterns, and a folder called `Day [1]` would read
        # as a character class; escape so the name matches itself.
        relative = glob.escape(relative)
        if relative not in patterns:
            patterns.append(relative)
    return patterns


def existing_manifests(root: Path) -> list[Path]:
    """Manifests already in this history, in sequence order."""
    directory = ascmhl_dir(root)
    if not directory.is_dir():
        return []
    found: list[tuple[int, Path]] = []
    for candidate in directory.iterdir():
        match = _MANIFEST_PATTERN.match(candidate.name)
        if match and candidate.is_file():
            found.append((int(match.group(1)), candidate))
    return [path for _, path in sorted(found)]


def _recorded_numbers(root: Path) -> list[int]:
    """Every sequence number the chain records, whether or not its file is
    still on disk. Empty when the chain is absent or cannot be read."""
    target = ascmhl_dir(root) / CHAIN_FILENAME
    recorded = _read_chain(target) if target.is_file() else None
    numbers: list[int] = []
    for sequence, _name, _c4 in recorded or []:
        try:
            numbers.append(int(sequence))
        except ValueError:
            continue
    return numbers


def next_sequence(root: Path) -> int:
    """One above every number in use: on disk, and recorded in the chain.

    The chain outlives a deleted generation file, so counting files alone
    would hand the number of a removed generation to the next one and leave
    two chain entries with the same sequence.
    """
    used = [int(_MANIFEST_PATTERN.match(path.name).group(1))
            for path in existing_manifests(root)]
    used.extend(_recorded_numbers(root))
    return max(used, default=0) + 1


def read_manifest_hashes(manifest: Path) -> dict[str, dict[str, str]]:
    """{relative path: {algorithm tag: digest}} from an existing manifest.

    Only hashes labelled `original` or `verified` are returned: the spec is
    explicit that a `failed` hash may not be used for verification.
    """
    result: dict[str, dict[str, str]] = {}
    try:
        root = parse_manifest_xml(manifest)
    except (ET.ParseError, OSError):
        return result

    for node in root.iter(f"{{{NAMESPACE}}}hash"):
        path_element = node.find(f"{{{NAMESPACE}}}path")
        if path_element is None or not path_element.text:
            continue
        digests: dict[str, str] = {}
        for child in node:
            tag = child.tag.split("}")[-1]
            if tag == "path" or not child.text:
                continue
            if child.get("action", ACTION_ORIGINAL) == ACTION_FAILED:
                continue
            digests[tag] = child.text.strip()
        if digests:
            result[path_element.text.strip()] = digests
    return result


class _EarlierHashes:
    """What the history already holds for the files a new generation lists.

    A file is compared with the newest earlier generation that recorded it in
    the format being written. The newest generation alone is not enough in
    two ordinary cases, and calling the hash `original` in either would pass
    a changed file: a history that went xxh64, md5, xxh64 still has an xxh64
    value to hold the third generation to, and a root shared by two cards has
    generations that do not list the other card's files at all. Older
    generations are read only when the newest one does not settle it.
    """

    def __init__(self, root: Path) -> None:
        self._manifests = existing_manifests(root)
        self.newest: dict[str, dict[str, str]] = (
            read_manifest_hashes(self._manifests[-1]) if self._manifests else {})
        self._older: list[dict[str, dict[str, str]]] = []

    def digest(self, key: str, tag: str) -> str | None:
        """The newest earlier `tag` digest of `key`, or None when no
        generation holds one."""
        found = self.newest.get(key, {}).get(tag)
        if found is not None:
            return found
        for position, manifest in enumerate(reversed(self._manifests[:-1])):
            if position == len(self._older):
                self._older.append(read_manifest_hashes(manifest))
            found = self._older[position].get(key, {}).get(tag)
            if found is not None:
                return found
        return None


# ------------------------------------------------------------------ writing


def _sanitise_tree(element: ET.Element) -> None:
    """Filter every text node and attribute to what XML can actually carry.

    `<path>` text is a filename off a filesystem. A control character in one
    produces a manifest that will not parse, and `read_manifest_hashes`
    answers a parse failure with an empty dict, so the file would drop out of
    the chain of custody with nothing to show for it. A lone surrogate is
    worse still: it fails in the UTF-8 encode below, before the manifest
    exists at all.

    Done over the finished tree rather than at each assignment, so a call site
    added later cannot forget.
    """
    for node in element.iter():
        if node.text is not None:
            node.text = xml_safe(node.text)
        if node.tail is not None:
            node.tail = xml_safe(node.tail)
        for key, value in list(node.attrib.items()):
            node.attrib[key] = xml_safe(value)


class ChainUpdateError(Exception):
    """The new generation could not be recorded in the ASC MHL chain.

    Raised when the chain file cannot be read (it is then left untouched) or
    the replacement could not be written (the existing chain is then kept).
    """


def _serialise(element: ET.Element) -> bytes:
    # ElementTree writes the declaration with single quotes; the reference
    # implementation and the spec's examples use double. Match them, so a
    # manifest can be diffed against another tool's output directly.
    _sanitise_tree(element)
    ET.indent(element, space="  ")
    declaration = '<?xml version="1.0" encoding="UTF-8"?>\n'
    body = ET.tostring(element, encoding="unicode")
    return (declaration + body + "\n").encode("utf-8")


def write_bytes_atomically(path: Path, payload: bytes) -> None:
    """Write `payload` so that `path` holds either all of it or does not exist
    (or keeps its old content). The bytes go to a uniquely named file beside
    it, which is flushed to the device and then renamed over `path`, so a
    crash or a full disk leaves at most a stray `.tmp`, never a truncated file
    under a plausible final name. The staging file is removed on failure."""
    path = Path(path)
    longpath.makedirs(path.parent)
    temporary = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with longpath.open_binary(temporary, "xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        longpath.replace(temporary, path)
    except BaseException:
        _discard(temporary)
        raise


def _indent_and_write(element: ET.Element, path: Path) -> None:
    write_bytes_atomically(path, _serialise(element))


_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 4
_GENERIC_WRITE = 0x40000000
_CREATE_NEW = 1
_FILE_ATTRIBUTE_NORMAL = 0x80
_ERROR_ACCESS_DENIED = 5
#: `ReplaceFileW` could not move the replacement into place, and the file
#: being replaced now sits at the backup name.
_ERROR_UNABLE_TO_MOVE_REPLACEMENT_2 = 1177
_REPLACEFILE_IGNORE_ERRORS = 0x2 | 0x4  # MERGE_ERRORS | ACL_ERRORS


def _replace_file_w(replaced: str, replacement: str, backup: str, flags: int) -> int:
    """`ReplaceFileW`, returning 0 or the Win32 error code. Windows only."""
    import ctypes
    from ctypes import wintypes

    function = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
    function.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                         wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID]
    function.restype = wintypes.BOOL
    if function(replaced, replacement, backup, flags, None, None):
        return 0
    return ctypes.get_last_error() or -1


def _replace_file_windows(temporary: Path, path: Path) -> str | None:
    """Promote `temporary` over the existing `path` with `ReplaceFileW`.

    Unlike a rename it keeps the replaced file's access rules, attributes and
    creation time, so a reader granted access on the chain file itself keeps
    it. When the user may write the file but not change its permissions the
    first call is denied; it is then retried once, ignoring merge and ACL
    errors, so the update still goes through, and the returned warning says
    the replace could not merge the rules (the file still carries the copy
    made when `_create_staging` created it).

    A backup name is always given. Without one, a failure part-way
    (`ERROR_UNABLE_TO_MOVE_REPLACEMENT`) leaves no chain at all; with one,
    every documented failure leaves the old chain either under its own name
    or under the backup name, from where it is put back here. Either way the
    old chain is what is at `path` when this raises.
    """
    import ctypes

    backup = path.with_name(f"{path.name}.{secrets.token_hex(8)}.old")
    names = (longpath.extended(path), longpath.extended(temporary),
             longpath.extended(backup))
    warning = None
    error = _replace_file_w(*names, 0)
    if error == _ERROR_ACCESS_DENIED:
        error = _replace_file_w(*names, _REPLACEFILE_IGNORE_ERRORS)
        warning = (
            f"The access rules set on {path.name} itself could not be merged "
            "by the replace when it was updated (changing its permissions was "
            "denied); it carries the copy of those rules that was made when "
            "the update began.")
    if error == _ERROR_UNABLE_TO_MOVE_REPLACEMENT_2:
        try:
            longpath.replace(backup, path)
        except OSError as exc:
            raise ChainUpdateError(
                f"could not replace {path.name}, and the existing chain was "
                f"left at {backup}: rename it back to {path.name}. The new "
                f"generation was not recorded in it: {exc}") from exc
    if error:
        raise ctypes.WinError(error)
    # The old chain, now that the new one is in place.
    try:
        longpath.unlink(backup)
    except OSError:
        pass
    return warning


def _promote(temporary: Path, path: Path) -> str | None:
    """Put the finished temporary file at `path`. Returns a warning to pass
    on, or None."""
    if os.name == "nt" and longpath.exists(path):
        return _replace_file_windows(temporary, path)
    longpath.replace(temporary, path)
    return None


def _create_staging_windows(candidate: Path, chain: Path) -> int:
    """Create `candidate` exclusively, holding the DACL of the existing `chain`
    from the first open. Windows only.

    The file's rules are those of the chain it will replace, not the ones its
    folder would hand down, so it is never readable more widely than the
    chain while it holds the chain's content. If the chain's rules cannot be
    read this raises rather than creating an ordinary file, which is the
    exposure this exists to close.
    """
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD),
                    ("lpSecurityDescriptor", wintypes.LPVOID),
                    ("bInheritHandle", wintypes.BOOL)]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_security = advapi32.GetNamedSecurityInfoW
    get_security.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                             wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID,
                             wintypes.LPVOID, wintypes.LPVOID]
    get_security.restype = wintypes.DWORD
    create_file = kernel32.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                            wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    local_free = kernel32.LocalFree
    local_free.argtypes = [wintypes.HLOCAL]
    local_free.restype = wintypes.HLOCAL

    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    error = get_security(longpath.extended(chain), _SE_FILE_OBJECT,
                         _DACL_SECURITY_INFORMATION, None, None,
                         ctypes.byref(dacl), None, ctypes.byref(descriptor))
    if error:
        raise ctypes.WinError(error)
    try:
        attributes = SecurityAttributes(
            ctypes.sizeof(SecurityAttributes), descriptor.value, False)
        handle = create_file(longpath.extended(candidate), _GENERIC_WRITE, 0,
                             ctypes.byref(attributes), _CREATE_NEW,
                             _FILE_ATTRIBUTE_NORMAL, None)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        local_free(descriptor)
    try:
        return msvcrt.open_osfhandle(
            handle, os.O_WRONLY | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        close_handle(handle)
        longpath.unlink(candidate)
        raise


def _create_staging(candidate: Path, existing_chain: Path | None) -> int:
    """Create the staging file exclusively and return its descriptor.

    With an existing chain the file is given that chain's access before any
    content goes into it: its DACL on Windows; its owner, group, access list
    and permission bits on POSIX. At no moment is it open to anyone the chain
    is not, and the chain that replaces the old one is readable by the same
    people. Without an existing chain (a new history) it is an ordinary
    create and takes what its folder and the umask give.

    Raises `FileExistsError` when the name is taken, and `OSError` when the
    chain's access cannot be reproduced, in which case nothing is written and
    the existing chain stays as it is.
    """
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    if existing_chain is None:
        return os.open(longpath.extended(candidate), flags, 0o666)
    if os.name == "nt":
        return _create_staging_windows(candidate, existing_chain)
    return _create_staging_posix(candidate, existing_chain, flags)


def _create_staging_posix(candidate: Path, chain: Path, flags: int) -> int:
    """Create `candidate` and make it the existing `chain`'s twin in access.

    Permission bits alone do not say who can read a file. A file created
    here belongs to this user and this user's group (or the folder's, under
    setgid), and takes whatever access list the folder hands to new files;
    the chain it replaces may have another owner, another group and a list
    of its own. Copying the bits and renaming would then quietly change who
    can read the chain: `0640` means something else once the group has.

    So the file is created open to its owner alone (the owner half of the
    chain's bits), then given the chain's owner and group, then its access
    list, then its exact bits, all while it is empty. If any of that is
    refused the file is removed and the error raised: the old chain is kept
    rather than replaced by one with different readers.

    Owner-only bits are enough at creation on Linux, where a folder's default
    list reaches a new file only through its group bits, which are off. They
    are not on macOS: an entry a folder hands down is granted before the bits
    are looked at, and whoever it names could open the empty file and keep
    it open. There the file is created refusing inheritance; see
    `_create_uninherited_macos`.
    """
    recorded = os.stat(chain)
    mode = stat.S_IMODE(recorded.st_mode)
    if sys.platform == "darwin" and _macos_has_access_list(candidate.parent):
        descriptor = _create_uninherited_macos(candidate, flags, mode & 0o700)
    else:
        descriptor = os.open(longpath.extended(candidate), flags, mode & 0o700)
    try:
        created = os.fstat(descriptor)
        owner = recorded.st_uid if recorded.st_uid != created.st_uid else -1
        group = recorded.st_gid if recorded.st_gid != created.st_gid else -1
        if owner != -1 or group != -1:
            try:
                os.fchown(descriptor, owner, group)
            except OSError as exc:
                raise OSError(
                    exc.errno,
                    "could not give the new chain the owner and group of the "
                    f"existing one ({recorded.st_uid}:{recorded.st_gid}): "
                    f"{exc.strerror}") from exc
        try:
            _copy_access_list(chain, descriptor)
        except OSError as exc:
            raise OSError(
                exc.errno,
                "could not give the new chain the access list of the "
                f"existing one: {exc.strerror}") from exc
        # Last, and exact: the umask took bits off at creation, and on Linux
        # the group bits are the mask of the list just set.
        os.fchmod(descriptor, mode)
    except BaseException:
        os.close(descriptor)
        longpath.unlink(candidate)  # created here, not yet handed back
        raise
    return descriptor


#: Where Linux keeps a file's POSIX access list.
_ACL_XATTR = "system.posix_acl_access"
#: "This file has none" and "this volume keeps none", for an access list.
_NO_ACCESS_LIST = {code for code in (
    getattr(errno, "ENODATA", None), getattr(errno, "ENOATTR", None),
    getattr(errno, "ENOTSUP", None), getattr(errno, "EOPNOTSUPP", None))
    if code is not None}


def _copy_access_list(chain: Path, descriptor: int) -> None:
    """Make the open file's access list the same as `chain`'s: copied when
    the chain has one, removed when the chain has none and the folder gave
    the new file one. A volume that keeps no access lists has nothing to do.
    """
    if hasattr(os, "getxattr"):
        _copy_access_list_linux(chain, descriptor)
    elif sys.platform == "darwin":
        _copy_access_list_macos(chain, descriptor)


def _copy_access_list_linux(chain: Path, descriptor: int) -> None:
    try:
        recorded = os.getxattr(chain, _ACL_XATTR)
    except OSError as exc:
        if exc.errno not in _NO_ACCESS_LIST:
            raise
        recorded = None
    if recorded is not None:
        os.setxattr(descriptor, _ACL_XATTR, recorded)
        return
    try:
        os.removexattr(descriptor, _ACL_XATTR)
    except OSError as exc:
        if exc.errno not in _NO_ACCESS_LIST:
            raise


_ACL_TYPE_EXTENDED = 0x100          # the only kind macOS has
_ACL_FLAG_NO_INHERIT = 1 << 17
_FILESEC_MODE = 4
_FILESEC_ACL = 5


def _absent_access_list(code: int) -> bool:
    """What a failed macOS access-list lookup means: True when the file has
    no list (or its volume keeps none). Anything else is a real failure and
    is raised, never read as "no list": taking `ENOMEM` for an empty answer
    would let a list the folder handed down survive into the new chain.
    """
    if code in (0, errno.ENOENT) or code in _NO_ACCESS_LIST:
        return True
    raise OSError(code, os.strerror(code))


def _macos_acl_api():
    """libc's access-list calls, with their types declared. macOS only."""
    import ctypes

    pointer, integer = ctypes.c_void_p, ctypes.c_int
    signatures = {
        "acl_get_file": (pointer, [ctypes.c_char_p, integer]),
        "acl_get_fd_np": (pointer, [integer, integer]),
        "acl_set_fd_np": (integer, [integer, pointer, integer]),
        "acl_init": (pointer, [integer]),
        "acl_free": (integer, [pointer]),
        "acl_get_flagset_np": (integer, [pointer, ctypes.POINTER(pointer)]),
        "acl_add_flag_np": (integer, [pointer, integer]),
        "filesec_init": (pointer, []),
        "filesec_set_property": (integer, [pointer, integer, pointer]),
        "filesec_free": (None, [pointer]),
        "openx_np": (integer, [ctypes.c_char_p, integer, pointer]),
    }
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        for name, (restype, argtypes) in signatures.items():
            function = getattr(libc, name)
            function.restype, function.argtypes = restype, argtypes
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, f"access-list calls unavailable: {exc}") from exc
    return libc


def _macos_acl_of_path(libc, path: Path):
    """The access list at `path` (to be freed), or None when it has none."""
    import ctypes

    ctypes.set_errno(0)
    acl = libc.acl_get_file(os.fsencode(path), _ACL_TYPE_EXTENDED)
    if acl or _absent_access_list(ctypes.get_errno()):
        return acl or None
    return None


def _macos_acl_of_descriptor(libc, descriptor: int):
    """The access list of an open file (to be freed), or None."""
    import ctypes

    ctypes.set_errno(0)
    acl = libc.acl_get_fd_np(descriptor, _ACL_TYPE_EXTENDED)
    if acl or _absent_access_list(ctypes.get_errno()):
        return acl or None
    return None


def _macos_has_access_list(folder: Path) -> bool:
    """Whether `folder` has an access list, so may hand entries down."""
    libc = _macos_acl_api()
    acl = _macos_acl_of_path(libc, folder)
    if acl:
        libc.acl_free(acl)
    return bool(acl)


def _create_uninherited_macos(candidate: Path, flags: int, mode: int) -> int:
    """Create `candidate` exclusively, taking nothing from its folder.

    `openx_np` creates a file with its security given up front. An initial
    access list flagged `ACL_FLAG_NO_INHERIT` is how the kernel is told not
    to add the entries the folder hands to new files, so the file exists
    from its first moment with an empty list and the given bits, and nobody
    a folder entry names can open it.
    """
    import ctypes

    libc = _macos_acl_api()

    def check(result: int) -> None:
        if result != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))

    acl = libc.acl_init(0)
    security = libc.filesec_init()
    try:
        if not acl or not security:
            raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM))
        flagset = ctypes.c_void_p()
        check(libc.acl_get_flagset_np(acl, ctypes.byref(flagset)))
        check(libc.acl_add_flag_np(flagset, _ACL_FLAG_NO_INHERIT))
        boxed_acl = ctypes.c_void_p(acl)
        boxed_mode = ctypes.c_uint16(mode)
        check(libc.filesec_set_property(security, _FILESEC_ACL,
                                        ctypes.byref(boxed_acl)))
        check(libc.filesec_set_property(security, _FILESEC_MODE,
                                        ctypes.byref(boxed_mode)))
        ctypes.set_errno(0)
        # Close-on-exec, as `os.open` makes every descriptor: a helper
        # launched while the chain is written must not inherit this one and
        # keep a removable archive busy after the offload is over.
        close_on_exec = getattr(os, "O_CLOEXEC", 0)
        descriptor = libc.openx_np(os.fsencode(candidate),
                                   flags | close_on_exec, security)
        if descriptor < 0:
            code = ctypes.get_errno()
            # OSError picks FileExistsError for EEXIST, which the caller's
            # retry on a taken name relies on.
            raise OSError(code, os.strerror(code), str(candidate))
        _keep_from_children(descriptor, candidate, already=bool(close_on_exec))
        return descriptor
    finally:
        if security:
            libc.filesec_free(security)
        if acl:
            libc.acl_free(acl)


def _keep_from_children(descriptor: int, candidate: Path, *, already: bool) -> None:
    """Make sure a descriptor this module opened itself is not inherited.

    The open flag does it where there is one (`already`), and then nothing
    more is asked: setting it afterwards is a separate operation that can be
    refused on its own. Without the flag it is set here, and if that fails
    the file just created is closed and removed before the error goes up,
    since the caller has not been handed the descriptor or the name yet and
    could clean up neither. A descriptor left open would keep the archive's
    volume busy until the process ends.
    """
    if already:
        return
    try:
        os.set_inheritable(descriptor, False)
    except BaseException:
        os.close(descriptor)
        longpath.unlink(candidate)
        raise


def _copy_access_list_macos(chain: Path, descriptor: int) -> None:
    import ctypes

    libc = _macos_acl_api()
    recorded = _macos_acl_of_path(libc, chain)
    current = empty = None
    try:
        # Raises when the lookup fails: only a file known to have no list
        # may be left without one being set.
        current = _macos_acl_of_descriptor(libc, descriptor)
        if not recorded and not current:
            return                      # none on either: nothing to do
        wanted = recorded
        if not wanted:
            # An empty list is how one is removed (what `chmod -N` does).
            wanted = empty = libc.acl_init(0)
            if not wanted:
                raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM))
        if libc.acl_set_fd_np(descriptor, wanted, _ACL_TYPE_EXTENDED) != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
    finally:
        for acl in (recorded, current, empty):
            if acl:
                libc.acl_free(acl)


def _discard(temporary: Path | None) -> None:
    """Remove the staging file this call created, if it got as far as one."""
    if temporary is not None:
        try:
            longpath.unlink(temporary)
        except OSError:
            pass


def _replace_atomically(element: ET.Element, path: Path) -> str | None:
    """Write `element` over `path` so a failure leaves the old file as it was.

    The bytes go to a uniquely named temporary file in the same folder, which
    replaces the target in one step. The file is created exclusively (and
    without following a symlink), so nothing that already exists, a clip or a
    link to one included, is ever opened, truncated or removed; only a
    temporary file this call created is unlinked. Its name does not match the
    manifest pattern. A new history's file is created with the ordinary mode
    (`mkstemp` would make it owner-only, locking other users of a shared
    volume out). Over an existing chain it is given that chain's access
    before any content: its owner, group, access list and permission bits
    (POSIX) or its access rules (Windows). It is never more accessible than
    the chain, and the chain is readable by the same people afterwards; when
    that cannot be done the old chain is kept. See `_create_staging`. On
    Windows the chain is then replaced with `ReplaceFileW`, which keeps its
    access rules. Every operation on the temporary file goes
    through `longpath`, since its name is longer than the chain's.

    Returns a warning for the caller to pass on, or None.
    """
    temporary: Path | None = None
    try:
        payload = _serialise(element)
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path if longpath.exists(path) else None
        descriptor = -1
        for attempt in range(5):
            candidate = path.with_name(
                f"{path.name}.{secrets.token_hex(8)}.tmp")
            try:
                descriptor = _create_staging(candidate, existing)
            except FileExistsError:
                if attempt == 4:
                    raise
                continue
            temporary = candidate
            break
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        return _promote(temporary, path)
    except ChainUpdateError:
        # The replace failed and the old chain is where the message says; the
        # staging file this call created is still ours to remove.
        _discard(temporary)
        raise
    except OSError as exc:
        _discard(temporary)
        raise ChainUpdateError(
            f"could not write {path.name}, so the existing chain was kept "
            f"and the new generation was not recorded in it: {exc}") from exc


def _read_chain(path: Path) -> list[tuple[str, str, str]] | None:
    """The chain's recorded (sequencenr, path, c4) entries, in file order.

    None when the file does not parse into that shape. Values are kept as the
    strings that were written, so they can be written back unchanged.
    """
    try:
        root = parse_manifest_xml(path)
    except (ET.ParseError, OSError):
        return None
    if root.tag != f"{{{DIRECTORY_NAMESPACE}}}ascmhldirectory":
        return None
    recorded: list[tuple[str, str, str]] = []
    for node in root:
        sequence = node.get("sequencenr")
        name = node.find(f"{{{DIRECTORY_NAMESPACE}}}path")
        c4 = node.find(f"{{{DIRECTORY_NAMESPACE}}}c4")
        if (node.tag != f"{{{DIRECTORY_NAMESPACE}}}hashlist" or sequence is None
                or name is None or not name.text or c4 is None or not c4.text):
            return None
        recorded.append((sequence, name.text, c4.text))
    return recorded


def update_chain(root: Path) -> tuple[Path, list[str]]:
    """Append any generation the chain has not recorded, and say what is off.

    The chain pins each manifest's C4 ID as it stood when it was written, so
    it is append-only. Rebuilding it from whatever files are present now would
    hand a manifest that was altered or bit-rotted a fresh, matching C4, and
    let a deleted one drop out without a trace. Entries already recorded are
    therefore kept exactly as they are, even when their file is missing or no
    longer hashes to what was recorded; that is reported instead.

    Returns the chain path and a list of human-readable warnings. Raises
    `ChainUpdateError` when the new generation could not be recorded: the
    chain file exists but cannot be read (it is left untouched), or the
    replacement could not be written (the existing chain is kept).
    """
    directory = ascmhl_dir(root)
    target = directory / CHAIN_FILENAME
    manifests = existing_manifests(root)
    warnings: list[str] = []

    recorded: list[tuple[str, str, str]] = []
    if target.exists():
        read = _read_chain(target)
        if read is None:
            raise ChainUpdateError(
                f"{target.name} could not be read, so it was left as it is "
                "and the new generation was not recorded in it")
        recorded = read
    elif len(manifests) > 1:
        warnings.append(
            f"The ASC MHL chain file {target.name} was missing and has been "
            "rebuilt; earlier generations are attested only from now.")

    present = {manifest.name: manifest for manifest in manifests}
    known = {name for _seq, name, _c4 in recorded}
    for sequence, name, c4 in recorded:
        manifest = present.get(name)
        if manifest is None:
            warnings.append(
                f"ASC MHL generation {sequence.zfill(4)} ({name}) is missing; "
                "the chain no longer matches it.")
        elif c4_of_bytes(manifest.read_bytes()) != c4:
            warnings.append(
                f"ASC MHL generation {sequence.zfill(4)} ({name}) has changed "
                "since it was recorded; the chain no longer matches it.")

    entries = list(recorded)
    # Numbers are compared by value, so a chain that spells 2 as "0002" still
    # blocks a new file numbered 2. The recorded strings are written back as
    # they were. A recorded value that is not an integer cannot be compared,
    # so it is kept as written and reported rather than treated as free.
    numbers: set[int] = set()
    for sequence, name, _c4 in recorded:
        try:
            numbers.add(int(sequence))
        except ValueError:
            warnings.append(
                f"ASC MHL chain entry for {name} has a sequence number "
                f"({sequence!r}) that is not an integer; it was kept as "
                "written.")
    for manifest in manifests:
        if manifest.name not in known:
            number = int(_MANIFEST_PATTERN.match(manifest.name).group(1))
            sequence = str(number)
            if number in numbers:
                # Appending would put two entries under one number. Keep the
                # chain as recorded and say so.
                warnings.append(
                    f"ASC MHL generation {sequence.zfill(4)} ({manifest.name}) "
                    "is not in the chain, and that number is already recorded "
                    "for a different file; it was not added.")
                continue
            numbers.add(number)
            entries.append((sequence, manifest.name,
                            c4_of_bytes(manifest.read_bytes())))

    chain = ET.Element("ascmhldirectory", {"xmlns": DIRECTORY_NAMESPACE})
    for sequence, name, c4 in entries:
        node = ET.SubElement(chain, "hashlist", {"sequencenr": sequence})
        ET.SubElement(node, "path").text = name
        ET.SubElement(node, "c4").text = c4
    warning = _replace_atomically(chain, target)
    if warning:
        warnings.append(warning)
    return target, warnings


def write_chain(root: Path) -> Path:
    """Update the chain file (see `update_chain`), discarding its warnings."""
    return update_chain(root)[0]


def write_manifest(job: Job, root: Path, *, destination_index: int = 0,
                   process: str = PROCESS_TRANSFER,
                   algorithm_key: str | None = None,
                   ignore_patterns: list[str] | None = None,
                   report_dir: Path | None = None,
                   directory_hashes: bool = True,
                   when: _dt.datetime | None = None) -> Path:
    """Write one ASC MHL generation for the copy at `root`, and update the chain.

    Each file's hash is labelled by comparing it against the newest manifest
    already in this history: unseen files are `original`, matching files are
    `verified`, differing files are `failed`.
    """
    root = Path(root)
    moment = _utc(when or job.finished or job.started)
    algorithm_key = algorithm_key or _algorithm_for(job)
    algorithm = get_algorithm(algorithm_key)
    tag = algorithm.mhl_tag or "xxh64"

    history = _EarlierHashes(root)
    # rel, digest ("" when none was taken), size, mtime, action
    entries: list[tuple[Path, str, int | None, float | None, str]] = []

    compare = algorithm.digests_match
    # Every file the job scanned for this copy is recorded, failures included:
    # a history that omits a failed copy reads as complete, and `verify` would
    # pass a destination missing a clip. A failed copy keeps the source digest
    # but is labelled `failed`, which verify will not accept as a reference;
    # one with no digest at all is written as a bare path, which verify
    # reports as having no checksum. Both fail.
    for row in job.manifest_rows(destination_index):
        digest = row.checksum or ""
        try:
            relative = Path(row.path).relative_to(root)
        except ValueError:
            continue
        # Filter here, where a filesystem name first enters the manifest, so
        # the structure hashes below and the <path> text they describe are
        # computed from the same string. A lone surrogate would otherwise
        # reach _structure_entry's UTF-8 encode and abort the manifest.
        relative = Path(xml_safe(relative.as_posix()))

        key = relative.as_posix()
        if row.failed or not digest:
            action = ACTION_FAILED
        else:
            earlier = history.digest(key, tag)
            if earlier is None:
                # No generation holds this file in this format: it is new to
                # the history, or new in the format. Either way there is
                # nothing to compare, which is a first hash and not a
                # mismatch; calling it `failed` would write a false failure
                # into the chain permanently.
                action = ACTION_ORIGINAL
            else:
                # Case-folded for hex, exact for C4: another tool's uppercase
                # hex describes the same bytes, and calling it a mismatch
                # would write a false failure permanently into the chain of
                # custody.
                action = (ACTION_VERIFIED if compare(earlier, digest)
                          else ACTION_FAILED)
        entries.append((relative, digest, row.size, row.modified, action))

    manifest = ET.Element("hashlist", {"version": VERSION, "xmlns": NAMESPACE})

    creator = ET.SubElement(manifest, "creatorinfo")
    ET.SubElement(creator, "creationdate").text = _iso(moment)
    ET.SubElement(creator, "hostname").text = platform.node()
    ET.SubElement(creator, "tool", {"version": __version__}).text = PRODUCT_NAME
    if job.recorded_name and job.recorded_name.strip():
        # After `tool`, where the schema's sequence puts it. The job's own
        # name, not the queue's `-2` variant of it: `Job.recorded_name`.
        ET.SubElement(creator, "comment").text = (
            JOB_COMMENT_PREFIX + job.recorded_name)

    info = ET.SubElement(manifest, "processinfo")
    ET.SubElement(info, "process").text = process

    # Every entry is recorded, including failed ones — that is the evidence of
    # where the chain broke. `_directory_hashes` is what excludes them.
    tree = _build_tree([(rel, digest, action)
                        for rel, digest, _size, _mtime, action in entries]
                       ) if entries else None

    if directory_hashes and tree is not None:
        content, structure = _directory_hashes(tree, algorithm_key)
        root_hash = ET.SubElement(info, "roothash")
        _hash_pair(root_hash, tag, content, structure, moment)

    patterns = (ignore_patterns if ignore_patterns is not None
                else _default_ignores(job, root, report_dir))
    if patterns:
        ignore = ET.SubElement(info, "ignore")
        for pattern in patterns:
            ET.SubElement(ignore, "pattern").text = pattern

    hashes = ET.SubElement(manifest, "hashes")
    lookup = {rel.as_posix(): (digest, size, modified, action)
              for rel, digest, size, modified, action in entries}
    if tree is not None:
        _emit(hashes, tree, Path("."), lookup, tag, algorithm_key, moment,
              directory_hashes, root)

    target = ascmhl_dir(root) / manifest_filename(
        next_sequence(root), root.name or "root", moment)
    _indent_and_write(manifest, target)
    # Surfaced on the job: the chain is evidence, and a generation it no longer
    # matches must not pass in silence.
    try:
        job.warnings.extend(update_chain(root)[1])
    except ChainUpdateError as exc:
        # The generation file is already written and is returned as such; the
        # missing chain entry is a report failure (exit 5), not a warning.
        job.report_failures.append(f"ASC MHL chain for {root}: {exc}")
    return target


def _hash_pair(parent: ET.Element, tag: str, content: str, structure: str,
               moment: _dt.datetime) -> None:
    content_element = ET.SubElement(parent, "content")
    ET.SubElement(content_element, tag, {"hashdate": _iso(moment)}).text = content
    structure_element = ET.SubElement(parent, "structure")
    ET.SubElement(structure_element, tag,
                  {"hashdate": _iso(moment)}).text = structure


def _emit(parent: ET.Element, node: _Node, prefix: Path,
          lookup: dict, tag: str, algorithm_key: str,
          moment: _dt.datetime, directory_hashes: bool,
          directory_root: Path | None = None) -> None:
    """Depth-first in sorted order: a directory's contents, then its own hash.

    Matches the ordering the reference implementation produces.
    """
    for name in sorted(node.directories):
        child = node.directories[name]
        child_prefix = Path(name) if prefix == Path(".") else prefix / name
        _emit(parent, child, child_prefix, lookup, tag, algorithm_key, moment,
              directory_hashes, directory_root)
        if directory_hashes:
            content, structure = _directory_hashes(child, algorithm_key)
            element = ET.SubElement(parent, "directoryhash")
            attributes = {}
            if directory_root is not None:
                try:
                    attributes["lastmodificationdate"] = _iso(
                        (directory_root / child_prefix).stat().st_mtime)
                except OSError:
                    pass
            ET.SubElement(element, "path",
                          attributes).text = child_prefix.as_posix()
            _hash_pair(element, tag, content, structure, moment)

    for name in sorted(node.files):
        relative = (Path(name) if prefix == Path(".") else prefix / name).as_posix()
        digest, size, modified, action = lookup[relative]
        element = ET.SubElement(parent, "hash")
        attributes = {}
        if size is not None:
            attributes["size"] = str(size)
        if modified is not None:
            attributes["lastmodificationdate"] = _iso(modified)
        ET.SubElement(element, "path", attributes).text = relative
        if not digest:
            # Nothing was ever hashed: a path with no hash is the record that
            # this file belongs here and was not certified.
            continue
        ET.SubElement(element, tag, {
            "action": action,
            "hashdate": _iso(moment),
        }).text = digest


def _algorithm_for(job: Job) -> str:
    for key, algorithm in ALGORITHMS.items():
        if algorithm.label == job.hash_label and algorithm.mhl_tag:
            return key
    return "xxh64"


def write_ascmhl(job: Job, path: Path, *, destination_index: int = 0,
                 **options) -> Path:
    """Report-writer entry point.

    `path` is the conventional report location; ASC MHL ignores it and writes
    into `ascmhl/` at the root of the copy, which is where the format requires
    a history to live. Its *folder* is still worth knowing: that is where the
    rest of the paperwork lands, and the manifest records it as ignored so a
    verifier does not mistake it for managed data.
    """
    roots = job.destination_roots or [job.source_root]
    index = min(destination_index, len(roots) - 1)
    # The writer interface is shared with the PDF, which takes logo/footer.
    # Accept and drop anything that does not apply here.
    accepted = {"process", "algorithm_key", "ignore_patterns", "report_dir",
                "directory_hashes", "when"}
    options.setdefault("report_dir", Path(path).parent)
    return write_manifest(
        job, roots[index], destination_index=index,
        **{k: v for k, v in options.items() if k in accepted},
    )
