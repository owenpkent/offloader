"""The offload pipeline: scan, copy to N destinations, verify, collect metadata.

Source bytes are read exactly once and fanned out to every destination in the
same pass, so adding a second destination costs write bandwidth but not read
bandwidth.
"""

from __future__ import annotations

import datetime as _dt
import fnmatch
import os
import queue
import stat as stat_mod
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import braw as braw_mod
from . import companions, integrity, longpath, naming, sysinfo, thumbs, volumes
from . import probe as probe_mod
from . import retry as retry_mod
from .hashers import get_algorithm, hash_file, new_hasher
from .models import (
    Destination,
    FileEntry,
    FileStatus,
    Job,
    MediaInfo,
    Profile,
    ScanProblem,
    VerificationMode,
)

#: Junk that camera cards and operating systems leave behind. Copying these
#: would inflate file counts and pollute the report.
DEFAULT_EXCLUDES = (
    ".DS_Store", "._*", "Thumbs.db", "desktop.ini", ".Spotlight-V100",
    ".Trashes", ".fseventsd", "$RECYCLE.BIN", "System Volume Information",
)

CHUNK_SIZE = 8 << 20  # 8 MiB — large enough to keep spinning disks streaming.

#: Chunks the reader may run ahead of the writer. A sequential read-then-write
#: loop never overlaps the two, so it settles at the harmonic mean of read and
#: write speed; one thread of read-ahead recovers much of that -- +30% in an
#: A/B of the two loop shapes on a 4 GB exFAT-to-NVMe offload (see
#: docs/performance.md, and note the caveats there about absolute figures).
#: Bounded, so memory stays at READ_AHEAD x CHUNK_SIZE however fast either
#: side runs.
READ_AHEAD = 3

#: Bytes the reader asks for in one call. Smaller than `CHUNK_SIZE` purely so
#: the stall watchdog hears from a slow link *between* chunks: an 8 MiB chunk
#: over a degraded network mount can legitimately take half a minute, and a
#: detector that cannot tell that from a hung handle is worse than none. At
#: 1 MiB the liveness signal is independent of the chunk size the queue and the
#: hashers work in, which stays tuned for throughput.
SUBCHUNK_SIZE = 1 << 20  # 1 MiB

#: How often the consumer wakes to ask whether anything has arrived. Also the
#: resolution at which a cancel is noticed while a read is hung, which is the
#: other thing this poll buys.
STALL_POLL = 1.0

#: How long teardown waits for the reader thread before leaving it behind. A
#: read that has hung is not going to return on request, and an unbounded join
#: here would hand the cancel back to whatever the operator was trying to
#: escape. The thread is a daemon holding one source handle, which it closes
#: itself on the way out, so abandoning it costs nothing.
ABANDON_READER_AFTER = 1.0


#: Extension worn by a copy that is still in flight. A destination file only
#: takes its real name once it is complete — and, under full verification, once
#: it has been proven — so an interrupted offload can never leave something that
#: looks like finished media.
PARTIAL_SUFFIX = ".offloader-partial"


def is_staging_name(name: str) -> bool:
    """Whether `name` is a staging file's, as a case-insensitive volume sees it.

    Cleanup deletes staging files and promotion replaces them, which is only
    safe while no real final file can carry the suffix. So a source file named
    like one is never copied: it is a leftover from an interrupted offload,
    and copying it would give it a final name that a later file's staging
    name can equal, to be truncated or deleted after it was reported Verified.
    Casefolded, like `_collision_key`, because the destination volume may not
    tell `X.MOV.OFFLOADER-PARTIAL` from the staging name of `x.mov`.
    """
    return unicodedata.normalize("NFC", name.casefold()).endswith(PARTIAL_SUFFIX)


def _staging_warning(path: Path, consequence: str = "was not copied") -> str:
    return (f"{path} is a leftover staging file from an interrupted offload "
            f"(its name ends in {PARTIAL_SUFFIX}) and {consequence}")


class _ReaderStopped(Exception):
    """Raised inside the read-ahead thread when the copy stopped under it."""


class JobCancelled(Exception):
    """Raised inside the copy loop when the caller cancels."""


class UnsafeDestination(ValueError):
    """A destination that could destroy the source it is copying."""


class UnsafeControlFile(ValueError):
    """A control-file path that would overwrite something that is not one."""


def assert_safe_destinations(source_root: Path, destinations: Sequence[Path]) -> None:
    """Refuse destinations that can eat the source.

    Two real ways to lose the only copy of a day's footage:

    * A destination equal to, or inside, the source. Opening the target for
      writing truncates it, and if that target *is* a source file the original
      is gone before it is ever read — with the checksum of an empty file
      dutifully recorded.
    * Two destinations resolving to the same directory, which would have two
      writers fighting over one file.

    Enforced here rather than in the interface so the CLI, the GUI and any
    library caller are all covered.

    Resolved paths are compared first, and then the directories themselves.
    `resolve` keeps the case the path was typed in on POSIX, so on a
    case-insensitive volume (APFS, exFAT) `/Volumes/a001` resolves to a
    different path from `/Volumes/A001` while naming the same folder, and a
    junction or mount can alias a folder in ways a path never shows. A
    destination that does not exist yet is judged by the ancestors that do.
    """
    source = Path(source_root).resolve()
    source_id = _identity(source_root)
    seen: dict[Path, Path] = {}
    #: Destination -> (identity of its nearest existing directory, the part
    #: of it below that directory), for comparing destinations by identity.
    placed: list[tuple[Path, tuple[int, int], str]] = []

    for destination in destinations:
        resolved = Path(destination).resolve()

        if resolved == source:
            raise UnsafeDestination(
                f"destination {destination} is the source itself; "
                "copying a card onto itself would destroy it"
            )
        if source in resolved.parents:
            raise UnsafeDestination(
                f"destination {destination} is inside the source {source_root}; "
                "choose a destination outside it"
            )
        if resolved in seen:
            raise UnsafeDestination(
                f"destinations {seen[resolved]} and {destination} are the same "
                "directory"
            )
        seen[resolved] = Path(destination)

        effective = _real_path(Path(destination))
        chain = _existing_chain(Path(destination))
        if source_id is not None:
            for position, (_, identity) in enumerate(chain):
                if identity != source_id:
                    continue
                if position == 0 and chain[0][0] == effective:
                    raise UnsafeDestination(
                        f"destination {destination} is the source {source_root} "
                        "itself under another name; copying a card onto "
                        "itself would destroy it"
                    )
                raise UnsafeDestination(
                    f"destination {destination} is inside the source "
                    f"{source_root}, reached under another name; choose a "
                    "destination outside it"
                )
        if chain:
            nearest, identity = chain[0]
            below = effective.relative_to(nearest)
            # Casefolded: a part that does not exist yet will be created on
            # the same volume as `nearest`, which may not tell case apart.
            # Refusing two names that differ only in case is the safe side.
            tail = _collision_key(below)
            for other, other_id, other_tail in placed:
                if other_id == identity and other_tail == tail:
                    raise UnsafeDestination(
                        f"destinations {other} and {destination} are the same "
                        "directory"
                    )
            placed.append((Path(destination), identity, tail))


def _identity(path: Path) -> tuple[int, int] | None:
    """(device, file id) of what is at `path`, or None when unknown.

    None when nothing is there, and also when the filesystem reports a file
    id of 0: some network filesystems do that for everything, and treating
    every folder on them as the same folder would refuse every offload.
    """
    try:
        info = os.stat(longpath.extended(path))
    except (OSError, ValueError):
        return None
    if not info.st_ino:
        return None
    return (info.st_dev, info.st_ino)


def _existing_chain(path: Path) -> list[tuple[Path, tuple[int, int]]]:
    """The effective `path` and each of its ancestors that exists, nearest
    first, with their identities.

    The chain is built from `_real_path`, so links and `..` parts are already
    resolved, including in a tail that does not exist yet. Walking the
    lexical ancestors instead would take `card/../backup` for a path inside
    `card`. Identity is compared with `stat`, so a folder reached under
    another case or an alias is still recognised as itself.
    """
    effective = _real_path(path)
    chain: list[tuple[Path, tuple[int, int]]] = []
    for candidate in (effective, *effective.parents):
        identity = _identity(candidate)
        if identity is not None:
            chain.append((candidate, identity))
    return chain


def _real_path(path: Path) -> Path:
    """`path` with every link resolved, compared in its ordinary form.

    Resolved through the extended form so a name Win32 would rewrite is
    resolved as itself, then shortened again so that two paths are compared
    in the same form whichever of them needed the prefix.
    """
    return Path(longpath.shorten_for_display(
        os.path.realpath(longpath.extended(path))))


class _SourceGuard:
    """Refuses, per target directory, any write into the source tree.

    `assert_safe_destinations` judges each destination *root*. A folder
    beneath an otherwise safe root can still lead back into the source: a
    `dst/Clips` that is a junction or symlink to `src/Clips` puts every
    staging file beside the clip it is a copy of, and promotion then replaces
    the clip with its own copy. Everything reads Verified and nothing exists
    off the card. So each directory a copy is about to be staged in is
    checked, by resolved path and by identity along its existing ancestors,
    before anything is created in it. Verdicts are cached per directory,
    since a card's files share a handful of folders.
    """

    def __init__(self, source_root: Path) -> None:
        self._root = Path(source_root)
        self._real = _real_path(source_root)
        self._identity = _identity(source_root)
        self._verdicts: dict[Path, str | None] = {}

    def refusal(self, directory: Path) -> str | None:
        """Why nothing may be written in `directory`, or None."""
        directory = Path(directory)
        if directory in self._verdicts:
            return self._verdicts[directory]
        verdict: str | None = None
        real = _real_path(directory)
        if real == self._real or self._real in real.parents:
            verdict = (f"refusing to write in {directory}: it leads into the "
                       f"source {self._root} (it resolves to {real})")
        elif self._identity is not None:
            for candidate, identity in _existing_chain(directory):
                if identity == self._identity:
                    verdict = (f"refusing to write in {directory}: {candidate} "
                               f"is the source {self._root} under another name")
                    break
        self._verdicts[directory] = verdict
        return verdict


def _collision_key(path: Path) -> str:
    """A name as a case-insensitive, normalization-insensitive volume sees it."""
    text = unicodedata.normalize("NFC", os.path.normcase(str(path)))
    return unicodedata.normalize("NFC", text.casefold())


def assert_no_destination_collisions(
    sources: Sequence[Path], source_root: Path,
    destination_roots: Sequence[Path], preserve_structure: bool,
    relatives: dict[Path, Path] | None = None,
) -> None:
    """Refuse a layout that maps two source files onto one destination path.

    Flattening a tree is a lossy operation whenever two cards, or two folders
    on one card, hold a clip of the same name. Copying both leaves one file on
    disk, and because each is verified as it lands, before the next one
    overwrites it, both are reported VERIFIED. A report that attests to a file
    which is not at the destination is worse than no report, so this is caught
    up front, before a single byte moves.

    Paths are compared casefolded and Unicode-normalized (NFC) on every
    platform, because whether the destination volume is case-insensitive
    (NTFS, APFS, exFAT) is unknown from here. Two names differing only in case
    or composition are distinct on the volume they came from but one file on
    such a destination. Refusing a flatten that would collide only on a
    case-insensitive volume is the safe direction.

    `relatives` maps a source to its destination-relative path, for a
    selection whose layout the engine did not derive. It matters more there
    than for a card, not less: a selection is drawn from several volumes at
    once, so two files of the same name arriving from different trees is the
    normal case rather than the unlucky one.
    """
    claimed: dict[str, Path] = {}
    collisions: list[tuple[Path, Path, Path]] = []

    for source in sources:
        for root in destination_roots:
            if relatives is not None:
                target = root / relatives[source]
            else:
                target = _destination_for(source, source_root, root,
                                          preserve_structure)
            key = _collision_key(target)
            if key in claimed:
                collisions.append((claimed[key], source, target))
            else:
                claimed[key] = source

    if collisions:
        first, second, target = collisions[0]
        extra = (f" (and {len(collisions) - 1} more)" if len(collisions) > 1 else "")
        raise UnsafeDestination(
            f"{first} and {second} would both be copied to {target}{extra}; "
            "one would silently overwrite the other. Keep the source folder "
            "structure, or offload the colliding folders separately."
        )


class JobControl:
    """Cooperative pause/resume/cancel for a running offload.

    Checked once per chunk, so a pause takes effect within one 8 MiB read and a
    cancel never leaves a half-written file behind — `run()` deletes partial
    destinations on the way out.
    """

    def __init__(self) -> None:
        self._resume = threading.Event()
        self._resume.set()
        self._cancelled = threading.Event()

    def pause(self) -> None:
        self._resume.clear()

    def resume(self) -> None:
        self._resume.set()

    def cancel(self) -> None:
        # Release any pause first, or a paused job would never see the cancel.
        self._cancelled.set()
        self._resume.set()

    @property
    def paused(self) -> bool:
        return not self._resume.is_set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def checkpoint(self) -> None:
        """Block while paused; raise `JobCancelled` if cancelled."""
        if self._cancelled.is_set():
            raise JobCancelled()
        if not self._resume.is_set():
            self._resume.wait()
        if self._cancelled.is_set():
            raise JobCancelled()

    def sleep(self, seconds: float) -> None:
        """Wait `seconds`, but stay responsive: raise `JobCancelled` as soon
        as the job is cancelled, and hold (without the clock stopping) while
        paused. Used for retry waits, which can be tens of seconds long.
        """
        deadline = time.monotonic() + seconds
        while True:
            self.checkpoint()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._cancelled.wait(min(remaining, 0.1))


def _warn_dead_decoders(job: Job, memo: thumbs.DecoderMemo) -> None:
    """Say so when thumbnails for a suffix were switched off mid-job, so a
    contact sheet with missing pictures is explained rather than silent."""
    for suffix in memo.pop_tripped():
        job.warnings.append(
            f"Thumbnails skipped for the rest of this job: no frames could be "
            f"extracted from {suffix} files")

def _sleeper(control: JobControl | None) -> Callable[[float], None]:
    """The sleep function retry waits should use for this job."""
    return control.sleep if control is not None else time.sleep


class FileControl(JobControl):
    """A `JobControl` driven by a file, so another process can pause a job.

    The desktop app has transport buttons and a `JobControl` to wire them to.
    The CLI has neither, and usually has no console to press a key in either: a
    1.9 TB offload is started detached, over ssh, or by a scheduler, and the
    person who wants it paused is not sitting at that terminal. So the
    instruction has to arrive from outside the process.

    A file is the smallest thing that works everywhere. It needs no signal
    support -- Windows has almost none beyond SIGINT, and this tool is
    Windows-first -- no port, no daemon and no shared memory. It survives the
    terminal going away, any user with write access can set it, and it can be
    *read* to see what state a job is in.

    The file holds one word: `run`, `pause` or `cancel`. Anything else --
    empty, garbled, half-written, or unreadable because another process has it
    open at that moment -- is **no opinion**, and leaves the job in whatever
    state it is already in. That asymmetry is deliberate. Inferring `cancel`
    from a damaged control file would let a stray byte stop an offload that is
    hours in, and a control file is exactly the kind of thing that gets
    clobbered by a sync client or a text editor writing in two steps.

    Polling is rate-limited by `poll` seconds because `checkpoint()` runs once
    per 8 MiB chunk -- around 16 times a second at 130 MB/s -- and the control
    file may well be on a network path.
    """

    RUN = "run"
    PAUSE = "pause"
    CANCEL = "cancel"
    STATES = (RUN, PAUSE, CANCEL)
    #: Largest existing file `claim` will overwrite; a control word is shorter.
    MAX_BYTES = 64

    def __init__(self, path: Path, poll: float = 0.5,
                 on_change: Callable[[str], None] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 claim_on_run: bool = False) -> None:
        super().__init__()
        self.path = Path(path)
        #: When set, `run` calls `claim` itself, after every refusal check has
        #: passed, so a rejected job never writes to the control path.
        self.claim_on_run = claim_on_run
        self.poll = max(0.05, poll)
        self._on_change = on_change
        self._state = self.RUN
        self._checked = 0.0
        self._lock = threading.Lock()
        # Injectable so a test can decide when the rate limiter has elapsed.
        # `poll` has a 50 ms floor, deliberately: a caller asking for 0 on a
        # network control path would otherwise stat it sixteen times a second.
        # That floor also means a small fixture can finish between two reads,
        # which is a race in the test rather than a behaviour worth having.
        self._clock = clock

    @property
    def state(self) -> str:
        return self._state

    def assert_overwritable(self, target: Path | None = None) -> None:
        """Refuse an existing path that is not a control file.

        The same rules `claim` applies: not a directory, no larger than
        `MAX_BYTES`, and empty or holding one of `STATES`. A missing path
        passes; callers that need it to exist check that themselves.
        """
        target = target or Path(os.path.realpath(self.path))
        if target.is_dir():
            raise UnsafeControlFile(f"control file {self.path} is a directory")
        if not target.exists():
            return
        size = target.stat().st_size
        if size > self.MAX_BYTES:
            raise UnsafeControlFile(
                f"control file {self.path} is {size} bytes and is not a "
                "control file; refusing to overwrite it")
        try:
            content = target.read_bytes().decode("utf-8").strip().lower()
        except UnicodeDecodeError:
            content = None
        if content is None or (content and content not in self.STATES):
            raise UnsafeControlFile(
                f"control file {self.path} holds data that is not a control "
                "word; refusing to overwrite it")

    def claim(self) -> None:
        """Write `run`, taking ownership of the path for this job.

        A control file left saying `pause` by a previous job would otherwise
        stop the next one before it copied a byte, and the reason would not be
        obvious to anyone watching. A job starts by saying what it is doing.

        Claiming must never truncate a file that is not a control file. The
        path comes from a command line, and a mistyped one can name a source
        clip or a good copy; overwriting it with `run` would destroy it before
        anything is hashed, and the job would then verify the replacement. So
        an existing path is only overwritten when it is empty or holds one of
        the control words, and a missing one is created exclusively.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        target = Path(os.path.realpath(self.path))
        data = (self.RUN + "\n").encode("utf-8")
        # Before the exclusive create: Windows reports an existing directory
        # there as PermissionError rather than FileExistsError.
        if target.is_dir():
            raise UnsafeControlFile(f"control file {self.path} is a directory")
        try:
            fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            return

        self.assert_overwritable(target)
        with open(target, "wb") as handle:
            handle.write(data)

    def guard(self, source_root: Path,
              selection: Iterable[Path] | None = None,
              destinations: Iterable[Path] = (),
              protected_roots: Iterable[Path] = ()) -> None:
        """Refuse a control path that aliases data this job reads or writes.

        The job rewrites the control path (`claim`) and later promotes copies
        over final names, so the path must not be: inside the source tree (or
        the source itself, which for a timeline job is the timeline file), one
        of the selected media files, or a destination root. Symlinks are
        followed on every side, so a link to a clip is the clip. A control
        file *inside* a destination root is fine and is the documented usage.
        """
        control = Path(os.path.realpath(self.path))
        source = Path(os.path.realpath(source_root))
        if control == source or source in control.parents:
            raise UnsafeControlFile(
                f"control file {self.path} is inside the source {source_root}; "
                "choose a path outside it")
        for root in protected_roots:
            real_root = Path(os.path.realpath(root))
            if control == real_root or real_root in control.parents:
                raise UnsafeControlFile(
                    f"control file {self.path} is inside the search root "
                    f"{root}; choose a path outside it")
        for media in selection or ():
            if control == Path(os.path.realpath(media)):
                raise UnsafeControlFile(
                    f"control file {self.path} is the selected media file "
                    f"{media}")
        for destination in destinations:
            if control == Path(os.path.realpath(destination)):
                raise UnsafeControlFile(
                    f"control file {self.path} is the destination {destination}")

    def read(self) -> str | None:
        """The word in the file, or None for "no opinion"."""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # Deleting the file releases the job rather than stranding it.
            return self.RUN
        except OSError:
            return None
        except UnicodeDecodeError:
            # Not an OSError, so it escaped the handler above and aborted the
            # checkpoint. A control file being written underneath us, or one an
            # editor saved in another encoding, is damaged content: the
            # documented answer to that is no opinion, not a stopped transfer.
            return None
        # The whole value, not its first token: `cancel pending upload` is
        # something an editor or a sync left behind, not an instruction to stop
        # a running offload.
        word = text.strip().lower()
        if word not in self.STATES:
            return None
        return word

    def sync(self, force: bool = False) -> None:
        with self._lock:
            now = self._clock()
            if not force and now - self._checked < self.poll:
                return
            self._checked = now
        state = self.read()
        if state is None or state == self._state:
            return
        self._state = state
        if state == self.PAUSE:
            self.pause()
        elif state == self.RUN:
            self.resume()
        elif state == self.CANCEL:
            self.cancel()
        if self._on_change is not None:
            self._on_change(state)

    def checkpoint(self) -> None:
        self.sync()
        # Poll while held, or a `resume` written to the file would never be
        # seen: JobControl.checkpoint would be blocked inside Event.wait().
        while self.paused and not self.cancelled:
            time.sleep(self.poll)
            self.sync(force=True)
        super().checkpoint()


@dataclass
class ProgressEvent:
    """Emitted as the job runs, for CLI progress bars and (later) the GUI."""

    file_index: int
    file_total: int
    file_name: str
    stage: str                 # "copy" | "verify" | "probe" | "thumbs"
    bytes_done: int = 0
    bytes_total: int = 0
    job_bytes_done: int = 0
    job_bytes_total: int = 0
    #: On a "stalled" event, how long the source has actually supplied nothing.
    #: Carried because the first such event only fires once the threshold has
    #: already passed: a consumer timing from its arrival starts at zero and
    #: stays a whole threshold short of the outage for as long as it lasts.
    stalled_for: float = 0.0


ProgressCallback = Callable[[ProgressEvent], None]


@dataclass(frozen=True)
class SelectedFile:
    """One file to offload, and where it lands under each destination root.

    A scanned card is a single tree, so a destination path can be derived from
    the source root. A selection is not: `timeline.selection` draws files from
    several volumes at once, and how they are laid out at the destination is
    the selector's decision rather than something the engine can infer. Each
    file therefore carries its own destination-relative path, and the engine
    infers nothing.
    """

    source: Path
    #: Where this file lands beneath each destination root. Relative, and
    #: checked to be: see `assert_selection_is_safe`.
    relative: Path
    #: The tree the file was found in. Reporting only -- `FileEntry.relative`
    #: uses it to show a path a reader can place.
    root: Path = Path()


def assert_selection_is_safe(selection: Sequence[SelectedFile],
                             destinations: Sequence[Path]) -> None:
    """Refuse a selection that could destroy what it is copying.

    `assert_safe_destinations` asks whether the destination is inside the
    source, which is the right question for a card: the source root *is* the
    card, and writing into it is how you lose it. It is the wrong question for
    a selection, where the search roots are a library being read and the
    destination is very often a new folder inside it -- resolving a cut
    against `E:/ChairsDoc` and collecting its gaps into
    `E:/ChairsDoc/RowV6_Media` is the ordinary case, not a mistake.

    The property that actually matters is narrower, and checkable exactly: no
    file being read may sit at or beneath somewhere being written. That admits
    the ordinary case and still refuses the one that eats data.

    A relative path that is absolute, or that climbs out with `..`, would
    escape the destination root and write somewhere the caller never named.
    Both are refused here, before any byte moves, rather than at the point of
    use where they would leave a half-copied job behind.
    """
    resolved_dests: dict[Path, Path] = {}
    for destination in destinations:
        resolved = Path(destination).resolve()
        if resolved in resolved_dests:
            raise UnsafeDestination(
                f"destinations {resolved_dests[resolved]} and {destination} "
                "are the same directory"
            )
        resolved_dests[resolved] = Path(destination)

    for entry in selection:
        relative = Path(entry.relative)
        if relative.is_absolute() or relative.drive or relative.anchor:
            raise UnsafeDestination(
                f"selection for {entry.source} has an absolute destination "
                f"path {relative}; it must be relative to the destination root"
            )
        if any(part == os.pardir for part in relative.parts):
            raise UnsafeDestination(
                f"selection for {entry.source} escapes the destination with "
                f"{relative}"
            )

        source = Path(entry.source).resolve()
        for resolved, original in resolved_dests.items():
            if source == resolved or resolved in source.parents:
                raise UnsafeDestination(
                    f"{entry.source} is inside the destination {original}; "
                    "offloading it would copy a file over itself"
                )


@dataclass
class OffloadOptions:
    destinations: Sequence[Path]
    algorithm: str = "xxh3-64"
    # FULL by default: the read-back is the only mode that proves what is on
    # the destination device, and an offload tool's default should be the one
    # whose "Verified" means the most. The cost is one extra read of each copy
    # at the destination's own speed; anyone racing a deadline can opt down.
    verification: VerificationMode = VerificationMode.FULL
    thumbnail_count: int = 4
    excludes: Sequence[str] = DEFAULT_EXCLUDES
    #: Preserve the source tree under each destination root.
    preserve_structure: bool = True
    #: Skip files that already exist at the destination with a matching size.
    skip_existing: bool = False
    #: Move the camera's proxy directories before the originals. Ordering only:
    #: the same files are copied either way, and the report still reads in tree
    #: order. See `order_for_transfer`.
    proxies_first: bool = True
    job_name: str | None = None
    #: The job's own name when `job_name` was made unique by the queue; see
    #: `Job.identity`. Leave unset when `job_name` is the name as given.
    #: Keyword-only, so the fields after it keep the positions they had: a
    #: caller passing `thumbnail_dir` tenth must not find it has named a job.
    job_identity: str | None = field(default=None, kw_only=True)
    thumbnail_dir: Path | None = None
    extra_probe: bool = True
    #: The workflow this offload is. `Profile.DATA` is a generic large-data
    #: transfer: no file is treated as media, so ffprobe, thumbnails and the
    #: BRAW check are all switched off regardless of the media-only knobs above.
    profile: Profile = Profile.MEDIA
    #: How hard to try again when a read fails for a transient-looking reason.
    #: Marginal cards and readers routinely succeed on a second attempt.
    retry: retry_mod.RetryPolicy = field(default_factory=retry_mod.RetryPolicy)
    #: An explicit file set to offload, in place of scanning the source root.
    #: Files may come from any number of volumes and each carries its own
    #: destination-relative path, so `preserve_structure` and `excludes` do
    #: not apply -- the selector has already decided both. `proxies_first`
    #: does not apply either: a selection is transferred in the order given,
    #: which is the only order the selector can be held to.
    selection: Sequence[SelectedFile] | None = None
    #: Read every source file a second time and compare. Costs a full extra
    #: pass over the card, and is the only thing that catches a read which
    #: returned wrong bytes without the operating system noticing.
    paranoid: bool = False
    #: Let a finished copy replace a file already at the destination whose
    #: content differs. Off by default: a second card with the same folder
    #: layout would otherwise silently replace the first card's verified
    #: copies, and the first card may already have been formatted on the
    #: strength of them. An existing file with identical content is replaced
    #: either way, since that changes nothing.
    replace_existing: bool = False
    #: Seconds without a single byte arriving before the job says so. A hung
    #: network handle raises nothing — it stops returning bytes — so this is
    #: the only way a stall is distinguishable from a slow link. Reporting
    #: only: the read still cannot be aborted, so recovery waits on the
    #: operating system to turn the hang into an error. 0 disables.
    stall_after: float = 15.0

    def __post_init__(self) -> None:
        # The data profile is defined by the absence of media work, so enforce
        # it here rather than trusting every caller to zero the media knobs.
        # A library caller that sets only `profile=Profile.DATA` gets a clean
        # generic transfer; the CLI and presets get the same guarantee.
        if self.profile is Profile.DATA:
            self.extra_probe = False
            self.thumbnail_count = 0


@dataclass
class _Counters:
    job_bytes_total: int = 0
    job_bytes_done: int = 0
    errors: list[str] = field(default_factory=list)


def is_excluded(path: Path, patterns: Iterable[str]) -> bool:
    name = path.name
    return any(fnmatch.fnmatch(name, pattern) for pattern in patterns)


#: `FILE_ATTRIBUTE_REPARSE_POINT`, and the reparse-tag bit Microsoft sets on
#: tags that redirect to another name (symlinks, junctions, mount points).
_REPARSE_POINT = 0x400
_NAME_SURROGATE = 0x20000000


def _is_directory_link(path: str) -> bool:
    """A symlink or junction: a directory entry that is really another name.

    Judged from `lstat`, so the link itself is examined rather than its
    target. On Windows that means the reparse-point attribute, because
    `os.path.islink` is False for a junction. Only name-surrogate reparse
    points count: a cloud-storage placeholder is also a reparse point, but it
    is the real folder, and skipping it would drop real data.
    """
    try:
        info = os.lstat(path)
    except OSError:
        # Not ours to judge: the walk will try to list it and report the
        # failure through `onerror` if it cannot.
        return False
    attributes = getattr(info, "st_file_attributes", 0)
    if attributes & _REPARSE_POINT:
        tag = getattr(info, "st_reparse_tag", 0)
        return bool(tag & _NAME_SURROGATE) if tag else True
    return stat_mod.S_ISLNK(info.st_mode)


def scan(root: Path, excludes: Iterable[str] = DEFAULT_EXCLUDES, *,
         errors: list[ScanProblem] | None = None,
         links: list[Path] | None = None,
         staging: list[Path] | None = None) -> list[Path]:
    """Every file under `root`, sorted, with junk filtered out.

    A directory that cannot be listed is appended to `errors` rather than
    dropped. `os.walk` swallows listing errors by default, and the files under
    such a directory would then be absent from the job, its byte total and its
    manifests, with the job reading Verified. A caller that passes no list
    gets the old silent behaviour, so `run()` always passes one.

    Directory symlinks and junctions are never entered, and each one skipped
    is appended to `links` so the caller can say so. Following them is how a
    junction pointing at its own parent walks forever, and how an alias
    listed before its target (`A_alias -> Z_real`) used to claim the real
    directory under the alias name. Not entering any of them means the real
    directory is always scanned under its real name. The root is entered even
    when it is itself a link: that is the folder the operator chose.

    A file whose name is a staging file's (`is_staging_name`) is never
    returned, whatever `excludes` says, and each one is appended to `staging`
    so the caller can say so. It is left out here rather than in `run()` so
    every caller (the copy, `rescan`, the app's duplicate-card fingerprint)
    sees the same file list.

    The walk runs on the extended-length form of the root (see `longpath`),
    so a directory whose name Win32 would trim, or one past MAX_PATH, is
    listed as itself. The paths returned are in the form `root` was given in.
    """
    patterns = tuple(excludes)
    found: list[Path] = []
    visited: set[str] = set()
    root = Path(root)
    walk_root = longpath.literal(root)

    def plain(walked: str) -> Path:
        # os.walk joins names onto the top it was given, so every path it
        # reports starts with `walk_root`.
        if walked.startswith(walk_root):
            tail = walked[len(walk_root):].lstrip("\\/")
            return root / tail if tail else root
        return Path(longpath.shorten_for_display(walked))

    def already_seen(walked: str) -> bool:
        try:
            real = os.path.normcase(os.path.realpath(walked))
        except OSError:
            # Enter it: if it really cannot be read, onerror records that.
            return False
        if real in visited:
            return True
        visited.add(real)
        return False

    def onerror(exc: OSError) -> None:
        if errors is None:
            return
        where = plain(str(exc.filename)) if exc.filename else root
        errors.append(ScanProblem(where, exc.strerror or str(exc)))

    visited.add(os.path.normcase(os.path.realpath(walk_root)))
    for dirpath, dirnames, filenames in os.walk(walk_root, onerror=onerror):
        here = plain(dirpath)
        keep: list[str] = []
        for name in sorted(dirnames):
            if is_excluded(here / name, patterns):
                continue
            walked = os.path.join(dirpath, name)
            if _is_directory_link(walked):
                if links is not None:
                    links.append(here / name)
                continue
            if already_seen(walked):
                continue
            keep.append(name)
        dirnames[:] = keep
        for filename in sorted(filenames):
            candidate = here / filename
            if is_excluded(candidate, patterns):
                continue
            if is_staging_name(filename):
                if staging is not None:
                    staging.append(candidate)
                continue
            found.append(candidate)
    return found


def is_proxy(path: Path, source_root: Path) -> bool:
    """Whether `path` is a proxy inside `source_root`, for transfer order.

    The rule is `companions.in_proxy_directory`, so ordering and the report's
    clip grouping agree: a proxy is a proxy container in a proxy directory. The
    folder name alone is not enough -- a card that files its BRAW or R3D
    originals under `Proxy` would otherwise have them hoisted ahead of the
    real originals as if they were somebody's proxies.
    """
    path = Path(path)
    try:
        relative = path.relative_to(source_root)
    except ValueError:                   # not under this root at all
        return False
    # The proxy directory has to be inside the root: offloading a bare Proxy
    # folder has nothing to hoist the proxies ahead of.
    return len(relative.parts) > 1 and companions.in_proxy_directory(path)


def order_for_transfer(files: Sequence[Path], source_root: Path,
                       proxies_first: bool = True) -> list[Path]:
    """Scan order, with the proxy directories hoisted to the front.

    Proxies are a rounding error next to the originals -- a typical 27-clip
    BRAW card is ~110 GB of original against ~0.4 GB of H.264 -- so moving them
    first costs the job well under a percent of its runtime and hands the edit
    something to cut with minutes in, rather than after the last original has
    landed. That is the whole reason this is the default.

    It also improves the contact sheet. Thumbnails for a camera original ffmpeg
    cannot decode are borrowed from the matching proxy, and
    `companions.thumbnail_source` looks at the destination before the source:
    with the proxies already down, that read comes off the destination disk
    instead of competing with the copy for the card.

    The partition is stable, so scan order survives inside each group, and a
    card with no proxy directory is returned untouched.
    """
    if not proxies_first:
        return list(files)
    root = Path(source_root)
    proxies = [path for path in files if is_proxy(path, root)]
    if not proxies:
        return list(files)
    originals = [path for path in files if not is_proxy(path, root)]
    return proxies + originals


def _destination_for(source: Path, source_root: Path, dest_root: Path,
                     preserve: bool) -> Path:
    if preserve:
        try:
            return dest_root / source.relative_to(source_root)
        except ValueError:
            pass
    return dest_root / source.name


def _close_quietly(handle: object | None) -> None:
    """Close a file handle, swallowing anything it raises.

    Deliberately not just `OSError`. This runs on the way out of a failure and
    must never *become* the failure: a raise from here would skip the sentinel
    the reader thread owes its consumer, and the copy would hang rather than
    report the error that actually happened.
    """
    if handle is None:
        return
    try:
        handle.close()
    except Exception:
        pass


@dataclass
class _CopyResult:
    """What one pass of `_copy_fanout` produced."""

    source_checksum: str
    destination_checksums: list[str]
    #: (offset, attempts) for every chunk that did not read first time. The copy
    #: succeeded, but a card that needs these is a card on its way out.
    recovered_reads: list[tuple[int, int]] = field(default_factory=list)


def _copy_fanout(source: Path, targets: Sequence[Path], algorithm: str,
                 on_chunk: Callable[[int], None],
                 control: JobControl | None = None,
                 retry: retry_mod.RetryPolicy = retry_mod.NO_RETRY,
                 on_stall: Callable[[float], None] | None = None,
                 stall_after: float = 0.0,
                 on_resume: Callable[[], None] | None = None) -> _CopyResult:
    """Stream `source` into every target at once.

    `targets` are the *in-flight* paths — the caller renames them into place
    once it is satisfied. Nothing here ever opens a final destination name, so a
    copy that fails or is interrupted cannot damage a good file already sitting
    there.

    Returns the source checksum plus one checksum per target, computed from the
    bytes actually handed to each write() call.

    `retry` applies to *source reads only*, chunk by chunk. Writes are left to
    the caller's whole-file retry: a write that fails part-way leaves the
    destination at a length nothing here knows, whereas a failed read has
    produced nothing at all.

    `on_stall` is called with the seconds since the last byte arrived, once per
    `STALL_POLL` for as long as nothing is arriving. It needs no thread of its
    own: the consumer below already runs on a different thread from the read it
    is waiting on, which is the only thing a watchdog requires.

    `on_resume` is called once when bytes start arriving again after a stall was
    reported, so the caller can leave the stalled state without waiting for the
    whole chunk to assemble. A later silence reports a stall afresh. Time spent
    paused by `control` is not counted as silence from the source.
    """
    source = Path(source)
    src_hasher = new_hasher(algorithm)
    dst_hashers = [new_hasher(algorithm) for _ in targets]

    real_source = Path(longpath.extended(source)).resolve()
    source_id = _identity(source)
    for target in targets:
        # Last line of defence: opening a target with "wb" truncates it, so a
        # target that *is* the source would destroy the original before a byte
        # of it was read. assert_safe_destinations should have caught this long
        # before now; refuse anyway rather than trust that it did.
        # Resolved in extended form, so a name Win32 would rewrite is compared
        # as itself and not as whatever its trimmed namesake resolves to.
        # The final name the staging file will be promoted to is checked as
        # well: promoting over the source replaces it as surely as truncating
        # it does. Identity is compared too, because a resolved path keeps the
        # typed case on POSIX and so misses a case-insensitive alias.
        candidates = [target]
        if target.name.endswith(PARTIAL_SUFFIX):
            candidates.append(
                target.with_name(target.name[:-len(PARTIAL_SUFFIX)]))
        for candidate in candidates:
            if (Path(longpath.extended(candidate)).resolve() == real_source
                    or (source_id is not None
                        and _identity(candidate) == source_id)):
                raise UnsafeDestination(
                    f"refusing to write {target}: it is the source file")
        longpath.makedirs(target.parent)

    chunks: queue.Queue = queue.Queue(maxsize=READ_AHEAD)
    stop = threading.Event()
    failure: list[BaseException] = []
    recovered: list[tuple[int, int]] = []
    #: When the reader last had bytes in its hand. A list because it is written
    #: on the reader thread and read on the consumer's, and a bare float would
    #: rebind rather than mutate.
    last_byte = [time.monotonic()]

    def read_ahead() -> None:
        """Keep the queue fed so the next read overlaps the current write.

        A transient read failure is retried *here*, at the chunk that failed,
        rather than by restarting the file. Nothing has been hashed yet, the
        hashers only ever see a chunk once it has been delivered whole, so
        there is no checksum state to unwind, and recovering a bad sector costs
        one 8 MiB re-read instead of a re-read of everything before it. On a
        79 GB clip that is the difference between seconds and a quarter of an
        hour.
        """
        reader = None
        offset = 0
        try:
            reader = longpath.open_binary(source, "rb")

            stale = False

            def read_one() -> bytes:
                # Recovery happens here rather than in `before_retry` because
                # `retry.call` invokes that outside the clause that catches
                # OSError: a reopen that failed would escape the loop with
                # attempts still unspent, and get wrapped in `Exhausted`, which
                # closes the whole-file retry too. Inside the operation, a
                # reader that is slow to come back costs one attempt of the
                # chunk's own budget, which is what the budget is for.
                nonlocal reader, stale
                if stale:
                    # Reopen rather than seek alone: a reader that dropped off
                    # the bus needs its handle re-established, which restarting
                    # the whole file used to get for free.
                    _close_quietly(reader)
                    reader = longpath.open_binary(source, "rb")
                    reader.seek(offset)
                    stale = False
                # Assembled from sub-reads so a link that is crawling rather
                # than hung still marks itself alive on the way. A short read
                # means end of file; a failure part-way discards the lot,
                # because the reopen above seeks back to the start of the chunk
                # and nothing partial has been hashed or delivered.
                buffer = bytearray()
                while len(buffer) < CHUNK_SIZE:
                    part = reader.read(min(SUBCHUNK_SIZE, CHUNK_SIZE - len(buffer)))
                    if not part:
                        break
                    buffer += part
                    last_byte[0] = time.monotonic()
                return bytes(buffer)

            def recover() -> None:
                nonlocal stale
                stale = True

            def back_off(pause: float) -> None:
                # Waited out in short slices so a pause, cancel, or the copy
                # stopping for another reason is honoured during the backoff.
                # A card failing over a stretch can spend several seconds per
                # chunk here. If the consumer has already failed the job, end
                # the retry rather than return: returning would send
                # `retry.call` on to further reads against a failing card, each
                # possibly a long device timeout, with no wait between them.
                deadline = time.monotonic() + pause
                while True:
                    if stop.is_set():
                        raise _ReaderStopped()
                    if control is not None:
                        # `checkpoint` blocks on the resume event, which does
                        # not know about `stop`, so wait out a pause here.
                        while control.paused and not stop.is_set():
                            stop.wait(0.05)
                        if stop.is_set():
                            raise _ReaderStopped()
                        control.checkpoint()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    stop.wait(min(0.1, remaining))

            while not stop.is_set():
                if control is not None:
                    was_paused = control.paused
                    control.checkpoint()
                    if was_paused:
                        # Time spent paused is not the source's silence.
                        last_byte[0] = max(last_byte[0], time.monotonic())
                try:
                    chunk, attempts = retry_mod.call(read_one, retry,
                                                     before_retry=recover,
                                                     sleep=back_off)
                except OSError as exc:
                    if retry.enabled and retry_mod.is_transient(exc):
                        raise retry_mod.Exhausted(
                            f"read failed at offset {offset} after "
                            f"{retry.attempts} attempts: {exc}") from exc
                    raise
                if attempts > 1:
                    recovered.append((offset, attempts))
                if not chunk:
                    break
                offset += len(chunk)
                # Time-boxed so a consumer that died still lets us exit.
                while not stop.is_set():
                    try:
                        chunks.put(chunk, timeout=0.2)
                        break
                    except queue.Full:
                        continue
        except _ReaderStopped:
            # The consumer has already failed and is reporting its own error;
            # a failure recorded here would only compete with it.
            pass
        except BaseException as exc:      # re-raised on the calling thread
            failure.append(exc)
        finally:
            _close_quietly(reader)
            # The sentinel must be delivered, not attempted: if the queue
            # happens to be full at EOF a dropped sentinel leaves the consumer
            # blocked on get() forever. Only give up once `stop` is set, which
            # means the consumer has already left the loop.
            while not stop.is_set():
                try:
                    chunks.put(None, timeout=0.2)
                    break
                except queue.Full:
                    continue

    thread = threading.Thread(target=read_ahead, name=f"read:{source.name}",
                              daemon=True)
    handles: list = []
    started = False
    try:
        for target in targets:
            handles.append(longpath.open_binary(target, "wb"))
        thread.start()
        started = True

        stall_reported = False
        while True:
            try:
                chunk = chunks.get(timeout=STALL_POLL)
            except queue.Empty:
                # Deliberately no check on whether the reader is still alive:
                # it delivers its sentinel from a `finally`, and up to
                # READ_AHEAD chunks can still be queued behind a thread that
                # has already exited. Leaving on liveness would drop them.
                if control is not None:
                    # A hung read never reaches the reader's own checkpoint, so
                    # without this a cancel waits on the operating system too.
                    was_paused = control.paused
                    control.checkpoint()
                    if was_paused:
                        # Time spent paused is not the source's silence, so a
                        # resume must not read the pre-pause timestamp as a
                        # stall.
                        last_byte[0] = max(last_byte[0], time.monotonic())
                if stall_after and on_stall is not None:
                    idle = time.monotonic() - last_byte[0]
                    if idle >= stall_after:
                        on_stall(idle)
                        stall_reported = True
                    elif stall_reported:
                        # Sub-reads are arriving again; say so now rather than
                        # leaving "stalled" up until the whole chunk lands.
                        stall_reported = False
                        if on_resume is not None:
                            on_resume()
                continue
            if chunk is None:
                break
            # A whole chunk landing is the end of any reported stall too.
            stall_reported = False
            src_hasher.update(chunk)
            for handle, hasher in zip(handles, dst_hashers, strict=True):
                handle.write(chunk)
                hasher.update(chunk)
            on_chunk(len(chunk))

        if failure:
            raise failure[0]

        for handle in handles:
            handle.flush()
            # Durability is the whole point of an offload: without this the
            # bytes may still be in the page cache when we declare "Verified",
            # and a full verification would re-read what it just wrote.
            os.fsync(handle.fileno())
    finally:
        stop.set()
        if started:
            # Drain so a reader parked on a full queue can observe `stop`,
            # which it does within one put timeout. Bounded well above that,
            # because the other reason the thread may not be finishing is a
            # read that has hung — see ABANDON_READER_AFTER.
            deadline = time.monotonic() + ABANDON_READER_AFTER
            while thread.is_alive() and time.monotonic() < deadline:
                try:
                    chunks.get_nowait()
                except queue.Empty:
                    thread.join(timeout=0.05)
        for handle in handles:
            handle.close()

    return _CopyResult(src_hasher.hexdigest(),
                       [h.hexdigest() for h in dst_hashers],
                       recovered)


def _confirm_source(source: Path, expected: str, algorithm: str,
                    control: JobControl | None = None) -> bool:
    """Read `source` a second time and insist it hashes the same.

    The gap this closes: a read that returns wrong bytes *without raising*. The
    checksum is computed from whatever was read, so a bad read produces a
    destination that faithfully matches a corrupted source and verifies clean at
    every level, file hashes, directory hashes, the lot. Nothing but reading
    twice can see it.

    Raises `UnstableRead` on a disagreement rather than choosing a winner: there
    is no basis for deciding which of the two reads was the true one.

    Returns whether the page cache was actually dropped first. A second read
    served out of memory compares the first read against itself, so a caller
    that cannot evict has to say so rather than claim the guarantee.

    With `control`, the reread honours pause and cancel at every chunk. A
    cancel raises `JobCancelled` out of here, so the caller never promotes the
    file on the strength of a confirmation that did not finish.
    """
    evicted = integrity.evict_from_cache(source)
    again = hash_file(source, algorithm,
                      checkpoint=control.checkpoint if control else None)
    if again != expected:
        raise retry_mod.UnstableRead(
            f"two reads of {source.name} disagreed ({expected} then {again}), "
            "the source did not return the same bytes twice"
        )
    return evicted


def _describe_recovery(recovered: list[tuple[int, int]]) -> str:
    """What a file's recovered reads amount to, in one line.

    A single bad sector is worth naming exactly; a run of them is worth
    bounding, because the useful fact stops being *which* byte and becomes how
    much of the file would not read first time.
    """
    if len(recovered) == 1:
        offset, attempts = recovered[0]
        return f"recovered a failed read at byte {offset} on attempt {attempts}"
    offsets = [offset for offset, _ in recovered]
    worst = max(attempts for _, attempts in recovered)
    return (f"recovered {len(recovered)} failed reads between byte "
            f"{min(offsets)} and byte {max(offsets)}, the worst on "
            f"attempt {worst}")


def _invert_companions(belongs_to: dict[Path, Path]) -> dict[Path, list[Path]]:
    """clip -> its companions, from companion -> its clip."""
    owns: dict[Path, list[Path]] = {}
    for companion, clip in belongs_to.items():
        owns.setdefault(clip, []).append(companion)
    for paths in owns.values():
        paths.sort()
    return owns


def _warn_on_split_companions(job: Job) -> None:
    """A clip and the files that belong to it have to share a fate.

    A graded BRAW delivered without its `.sidecar` has lost the grade, and a
    per-file table showing one Verified row and one Failed row twenty lines
    apart is not how anyone finds that out.
    """
    by_source = {entry.source: entry for entry in job.files}
    for entry in job.files:
        if entry.companion_of is None or entry.status is not FileStatus.FAILED:
            continue
        clip = by_source.get(entry.companion_of)
        if clip is None or clip.status is FileStatus.FAILED:
            continue
        job.warnings.append(
            f"{entry.name} did not copy but {clip.name} did, the clip has "
            "been separated from a file that belongs with it"
        )


def _discard(targets: Iterable[Path]) -> None:
    """Delete half-written destinations. A partial file that looks complete is
    worse than no file at all."""
    for target in targets:
        try:
            longpath.unlink(target)
        except OSError:
            pass


def _assert_control_not_a_target(
    control: FileControl, files: Sequence[Path], source_root: Path,
    destination_roots: Sequence[Path], preserve_structure: bool,
    relatives: dict[Path, Path] | None,
) -> None:
    """Refuse a job whose promotion would replace the control file."""
    path = Path(os.path.realpath(control.path))
    for source in files:
        for root in destination_roots:
            target = (root / relatives[source] if relatives is not None
                      else _destination_for(source, source_root, root,
                                            preserve_structure))
            for candidate in (target,
                              target.with_name(target.name + PARTIAL_SUFFIX)):
                if Path(os.path.realpath(candidate)) == path:
                    raise UnsafeControlFile(
                        f"control file {control.path} is where {source} would "
                        "be copied; choose another control path")


def run(source_root: Path, options: OffloadOptions,
        progress: ProgressCallback | None = None,
        control: JobControl | None = None) -> Job:
    """Execute an offload and return the finished Job.

    Pass a `JobControl` to allow pausing or cancelling mid-flight; a cancelled
    job returns normally, with `Job.cancelled` set and the files it did finish
    intact.

    With `options.selection` set, the file set is taken from the selection
    instead of by scanning, and `source_root` becomes a label for the job
    rather than a tree to walk -- it may be a timeline file, which is what the
    files were selected from.
    """
    source_root = Path(source_root)
    if not source_root.exists():
        raise FileNotFoundError(f"source not found: {source_root}")

    algorithm = get_algorithm(options.algorithm)
    dest_roots = [Path(d) for d in options.destinations]
    if not dest_roots:
        raise ValueError("at least one destination is required")

    if isinstance(control, FileControl):
        control.guard(
            source_root,
            [Path(e.source) for e in options.selection]
            if options.selection is not None else None,
            dest_roots,
        )

    #: Per-file destination-relative paths, for a selection. None for a card,
    #: where the destination is derived from the source root as it always was.
    relatives: dict[Path, Path] | None = None
    #: Folders the scan could not list, and directory links it did not enter.
    #: A selection is not scanned, so both stay empty for one.
    scan_errors: list[ScanProblem] = []
    links: list[Path] = []
    #: Files named like a staging file, which are never copied (see
    #: `is_staging_name`). Reported as warnings; not card content, so they
    #: neither fail the job nor get a manifest entry.
    staging: list[Path] = []
    #: Selected files refused before any write because a name they would
    #: carry is reserved for staging files. Source -> reason.
    reserved: dict[Path, str] = {}

    if options.selection is not None:
        assert_selection_is_safe(options.selection, dest_roots)
        selection = list(options.selection)
        for entry in selection:
            # The final name too: a selector chose it, and it is the name that
            # must never carry the suffix. An explicit choice is never dropped
            # silently: the entry stays in the job and fails at every
            # destination, through the same path as a refused folder.
            if (is_staging_name(Path(entry.source).name)
                    or is_staging_name(Path(entry.relative).name)):
                reserved[Path(entry.source)] = (
                    "not copied: the name is reserved for this tool's own "
                    f"staging files ({PARTIAL_SUFFIX}), so nothing was written"
                )
        files = [Path(entry.source) for entry in selection]
        seen = {os.path.normcase(str(p)) for p in files}
        if len(seen) != len(files):
            raise ValueError("selection lists the same source file twice")
        relatives = {Path(e.source): Path(e.relative) for e in selection}
        roots = {Path(e.source): Path(e.root) for e in selection}
    else:
        assert_safe_destinations(source_root, dest_roots)
        files = scan(source_root, options.excludes, errors=scan_errors,
                     links=links, staging=staging)
        roots = {}

    assert_no_destination_collisions(files, source_root, dest_roots,
                                     options.preserve_structure, relatives)
    if isinstance(control, FileControl):
        _assert_control_not_a_target(control, files, source_root, dest_roots,
                                     options.preserve_structure, relatives)
        if control.claim_on_run:
            # Last: every check above refuses before anything is written.
            control.claim()
    counters = _Counters(job_bytes_total=sum(_size_or_zero(p) for p in files))

    # `files` stays the tree order the card is laid out in and remains the
    # authority on what the job contains; `transfer` is only the sequence the
    # bytes move in. job.files is put back into `files` order before returning.
    # A selection is already in the order its selector chose, and reordering
    # by proxy directory would only second-guess that. Proxies are a
    # camera-card idea; a generic data tree keeps its tree order.
    if options.selection is not None:
        transfer = list(files)
    else:
        transfer = order_for_transfer(
            files, source_root,
            options.proxies_first and options.profile.probes_media)

    host = sysinfo.collect()
    # A selection names its job after the timeline it came from, and a
    # timeline is a file: ".xml" in a report header helps nobody.
    name, renamed = _job_name(options.job_name, source_root, use_stem=True)
    job = Job(
        name=name,
        source_root=source_root,
        destination_roots=dest_roots,
        verification=options.verification,
        profile=options.profile,
        hash_label=algorithm.label,
        identity=options.job_identity,
        started=_dt.datetime.now(),
        os_version=host.os_version,
        processors=host.processors,
        system_ram=host.system_ram,
        paranoid=options.paranoid,
        scan_errors=scan_errors,
        preserve_structure=options.preserve_structure,
        selection_relatives=dict(relatives or {}),
        scanned_files=len(files),
    )
    if renamed:
        job.warnings.append(renamed)

    for problem in scan_errors:
        counters.errors.append(problem.describe())
    # A skipped link left files out just as an unlistable folder does, so it
    # fails the job and gets an unhashed manifest entry too.
    for link in links:
        scan_errors.append(ScanProblem(link, "not followed", link=True))
        counters.errors.append(scan_errors[-1].describe())
        job.warnings.append(
            f"{link} is a symbolic link or junction and was not followed, so "
            "nothing under it was copied; offload its target directly if it "
            "is needed")
    for path in staging:
        job.warnings.append(_staging_warning(path))

    job.report_dir_name = choose_report_folder(
        job.name, files, source_root, dest_roots, options.preserve_structure,
        relatives)
    if job.report_dir_name != f"{job.name}_Reports":
        job.warnings.append(
            f"{job.name}_Reports already exists at a destination or is part of "
            f"the source, so this job's reports are in {job.report_dir_name} "
            "instead; nothing already there was overwritten")

    thumb_dir = options.thumbnail_dir or (job.report_dir_for(dest_roots[0]) / "thumbs")

    # A sidecar belongs to a *clip*. Under the data profile nothing is a clip,
    # so stem-matching a dataset would announce that `run_1440.xmp` belongs to
    # `run_1440.h5` on no evidence beyond a shared name.
    belongs_to = (companions.group(files) if options.profile.probes_media
                  else {})
    owns = _invert_companions(belongs_to)

    #: Whether the "cache could not be evicted" limitation has been reported.
    #: Said once per job, not once per clip: where the platform has no eviction
    #: call at all (macOS has no posix_fadvise), repeating it per file would
    #: bury the warnings that are about actual media.
    evict_noted = False
    reread_noted = False

    def emit(event: ProgressEvent) -> None:
        if progress:
            progress(event)

    # One memo per job: the first clip of a suffix this ffmpeg cannot decode
    # pays the failed extraction, the remaining clips skip it.
    thumb_memo = thumbs.DecoderMemo()

    # A card is one tree, and nothing may be written anywhere in it. A
    # selection's source is a label (often a timeline file), and its search
    # roots may legitimately hold the destination, so it relies on
    # `assert_selection_is_safe` and on `_copy_fanout`'s own check instead.
    guard = _SourceGuard(source_root) if options.selection is None else None

    for index, source in enumerate(transfer):
        # Between files is the cheapest place to honour a pause or cancel.
        if control is not None:
            try:
                control.checkpoint()
            except JobCancelled:
                job.cancelled = True
                break

        if relatives is not None:
            targets = [root / relatives[source] for root in dest_roots]
        else:
            targets = [
                _destination_for(source, source_root, root,
                                 options.preserve_structure)
                for root in dest_roots
            ]

        try:
            stat = longpath.stat(source)
        except OSError as exc:
            # Deleted, renamed or dropped by the card since the scan. One
            # file's disappearance costs that file, recorded as such, not the
            # rest of the card and the paperwork for what did copy.
            reason = ("source vanished after scan"
                      if isinstance(exc, FileNotFoundError)
                      else f"source could not be read: {exc}")
            entry = FileEntry(source=source,
                              source_root=roots.get(source, source_root), size=0,
                              created=0.0, modified=0.0,
                              companion_of=belongs_to.get(source),
                              companions=owns.get(source, []))
            counters.errors.append(f"{source}: {reason}")
            for root, target in zip(dest_roots, targets, strict=True):
                entry.destinations.append(
                    Destination(root=root, path=target,
                                status=FileStatus.FAILED, error=reason))
            job.files.append(entry)
            continue

        entry = FileEntry(
            source=source,
            # For a selection this is the tree the file came from, not the job
            # label, so the report shows a path a reader can place.
            source_root=roots.get(source, source_root),
            size=stat.st_size,
            created=getattr(stat, "st_birthtime", stat.st_ctime),
            modified=stat.st_mtime,
            companion_of=belongs_to.get(source),
            companions=owns.get(source, []),
        )

        emit(ProgressEvent(index, len(files), source.name, "copy",
                           0, stat.st_size,
                           counters.job_bytes_done, counters.job_bytes_total))

        # Before the skip check as well as the copy: a destination file that
        # is really the source matches it on size, and would be reported as
        # present at the destination.
        refusals = ([guard.refusal(target.parent) for target in targets]
                    if guard is not None else [])
        if source in reserved:
            refusals = [reserved[source]] * len(targets)
        if any(refusals):
            # The whole file, not just the refused destination: the fan-out
            # writes every destination in one pass, and the job is a
            # misconfiguration that reads Failed either way. Nothing has been
            # created, so there is nothing to clean up.
            refused = next(reason for reason in refusals if reason)
            counters.errors.append(f"{source}: {refused}")
            for root, target, reason in zip(dest_roots, targets, refusals,
                                            strict=True):
                entry.destinations.append(Destination(
                    root=root, path=target, status=FileStatus.FAILED,
                    error=reason or ("not copied, because another destination "
                                     f"for this file was refused: {refused}")))
            counters.job_bytes_done += stat.st_size
            job.files.append(entry)
            continue

        if options.skip_existing and all(
            _size_or_none(t) == stat.st_size for t in targets
        ):
            entry.checksum = None
            for root, target in zip(dest_roots, targets, strict=True):
                entry.destinations.append(
                    Destination(root=root, path=target, status=FileStatus.SKIPPED)
                )
            counters.job_bytes_done += stat.st_size
            job.files.append(entry)
            continue

        if stat.st_size == 0:
            # Legitimate for a sidecar, alarming for a clip. Say so rather than
            # report "Verified" on a file that contains nothing.
            job.warnings.append(f"{source.name} is empty (0 bytes)")

        # Write under a temporary name and only rename once the copy is proven.
        # An existing good file at the destination is never opened, so a failed
        # or interrupted attempt cannot take it down with it.
        # A file already at the staging name is this tool's own leftover from
        # a run that was killed mid-copy, and is overwritten: nothing with
        # the suffix is ever copied from a source (`is_staging_name`), so no
        # real file can be sitting there, and leaving leftovers in place
        # would strand a card's worth of dead bytes on the destination after
        # every crash.
        partials = [t.with_name(t.name + PARTIAL_SUFFIX) for t in targets]

        bytes_at_start = counters.job_bytes_done
        #: Longest gap between bytes on this file, if it ever stalled. A list
        #: rather than a nonlocal because it belongs to this iteration.
        stalls: list[float] = []

        try:
            # These close over the loop variables and are all invoked inside
            # retry_mod.call below, before the loop advances — but bind them
            # anyway, so the safety is visible here rather than depending on
            # when the callee happens to call back.
            def on_chunk(n: int, _idx=index, _src=source, _st=stat) -> None:
                counters.job_bytes_done += n
                emit(ProgressEvent(_idx, len(files), _src.name, "copy",
                                   0, _st.st_size,
                                   counters.job_bytes_done, counters.job_bytes_total))

            def rewind(_partials=partials, _mark=bytes_at_start) -> None:
                # A retry restarts the file, so discard what the failed attempt
                # wrote and give back the progress it claimed.
                _discard(_partials)
                counters.job_bytes_done = _mark

            def note_retry(attempt: int, exc: BaseException, pause: float,
                           _idx=index, _src=source, _st=stat) -> None:
                emit(ProgressEvent(_idx, len(files), _src.name, "retry",
                                   0, _st.st_size,
                                   counters.job_bytes_done,
                                   counters.job_bytes_total))
                counters.errors.append(
                    f"{_src.name}: read failed ({exc}); "
                    f"attempt {attempt} of {options.retry.attempts}")

            def note_stall(idle: float, _idx=index, _src=source, _st=stat,
                           _stalls=stalls) -> None:
                _stalls.append(idle)
                emit(ProgressEvent(_idx, len(files), _src.name, "stalled",
                                   0, _st.st_size,
                                   counters.job_bytes_done,
                                   counters.job_bytes_total,
                                   stalled_for=idle))

            def note_resume(_idx=index, _src=source, _st=stat) -> None:
                # Byte counts are unchanged: a partial sub-read is not a
                # delivered chunk. Only the stage leaves "stalled".
                emit(ProgressEvent(_idx, len(files), _src.name, "copy",
                                   0, _st.st_size,
                                   counters.job_bytes_done,
                                   counters.job_bytes_total))

            def copy_once(_src=source, _partials=partials, _idx=index,
                          _st=stat) -> _CopyResult:
                nonlocal reread_noted
                result = _copy_fanout(_src, _partials, options.algorithm,
                                      on_chunk, control, options.retry,
                                      on_stall=note_stall,
                                      stall_after=options.stall_after,
                                      on_resume=note_resume)
                if not options.paranoid:
                    return result
                emit(ProgressEvent(_idx, len(files), _src.name, "reread",
                                   0, _st.st_size,
                                   counters.job_bytes_done,
                                   counters.job_bytes_total))
                # Raises UnstableRead on a disagreement, which the retry around
                # this call treats as transient: the honest response to a source
                # that read differently twice is to read it again, not to guess
                # which of the two was right.
                # The checkpoint is here so a cancel during the reread stops
                # the job before promotion instead of being ignored until the
                # file is already in place and reported Verified.
                evicted = _confirm_source(_src, result.source_checksum,
                                          options.algorithm, control)
                if not evicted:
                    job.cache_eviction_failed = True
                if not evicted and not reread_noted:
                    reread_noted = True
                    job.warnings.append(
                        "could not evict files from the page cache on this "
                        "platform, so the second read may have come from memory "
                        "rather than the device, --paranoid proved less than "
                        "it appears to"
                    )
                return result

            result, used = retry_mod.call(
                copy_once, options.retry,
                on_retry=note_retry, before_retry=rewind,
                sleep=_sleeper(control),
            )
            src_sum, dst_sums = result.source_checksum, result.destination_checksums
            if used > 1:
                # Not a failure, but a card that needs retries today is a card
                # to stop using.
                job.warnings.append(
                    f"{source.name} copied on attempt {used} of "
                    f"{options.retry.attempts} — the source may be failing")
            if stalls:
                # The copy is as good as any other; the link it came over is
                # not, and a job that took an hour for this reason should say
                # which files it waited on rather than look merely slow.
                job.warnings.append(
                    f"{source.name} stalled for up to {max(stalls):.0f}s with "
                    f"no bytes arriving — a link that dropped, not slow media")
            if result.recovered_reads:
                # Recovered without restarting the file, which is why the copy
                # succeeded at all, but the sectors that needed it are real.
                # Said once per file: a card failing over a contiguous stretch
                # produces one of these every 8 MiB, and a warning list that
                # long is one nobody reads to the end.
                job.warnings.append(
                    f"{source.name}: {_describe_recovery(result.recovered_reads)}"
                    ", the source may be failing")
            entry.checksum = src_sum or None
        except JobCancelled:
            _discard(partials)
            job.cancelled = True
            break
        except (OSError, UnsafeDestination) as exc:
            _discard(partials)
            counters.errors.append(f"{source}: {exc}")
            for root, target in zip(dest_roots, targets, strict=True):
                entry.destinations.append(
                    Destination(root=root, path=target,
                                status=FileStatus.FAILED, error=str(exc))
                )
            job.files.append(entry)
            continue

        # strict: a short dst_sums would silently drop a destination from the
        # report while its file sat on disk unrecorded.
        cancelled_in_verify = False
        for position, (root, target, partial, dst_sum) in enumerate(
                zip(dest_roots, targets, partials, dst_sums, strict=True)):
            destination = Destination(root=root, path=target, checksum=dst_sum or None)

            # Mirror source timestamps so the destination reads as an archival
            # copy, not a fresh file.
            try:
                longpath.copystat(source, partial)
            except OSError:
                pass

            if options.verification is VerificationMode.NONE:
                destination.status = FileStatus.COPIED
            else:
                if options.verification is VerificationMode.FULL:
                    emit(ProgressEvent(index, len(files), source.name, "verify",
                                       0, stat.st_size,
                                       counters.job_bytes_done,
                                       counters.job_bytes_total))
                    # Evict first, or the read-back is served from the page
                    # cache and verifies our own memory against itself.
                    evicted_ok = integrity.evict_from_cache(partial)
                    if not evicted_ok:
                        job.cache_eviction_failed = True
                    if not evicted_ok and not evict_noted:
                        evict_noted = True
                        job.warnings.append(
                            "could not evict files from the page cache on this "
                            "platform, so full verification may have read from "
                            "memory rather than the device"
                        )
                    try:
                        # The checkpoint lets a cancel during the reread stop
                        # the job before promotion. JobCancelled is not an
                        # OSError, so retry_mod.call lets it propagate.
                        dst_sum, verify_attempts = retry_mod.call(
                            lambda p=partial: hash_file(
                                p, options.algorithm,
                                checkpoint=control.checkpoint if control else None),
                            options.retry,
                            sleep=_sleeper(control),
                        )
                        if verify_attempts > 1:
                            job.warnings.append(
                                f"{target.name} verified on attempt "
                                f"{verify_attempts} — the destination may be "
                                "failing")
                        destination.checksum = dst_sum or None
                    except JobCancelled:
                        _cancel_unpromoted(entry, partials, dest_roots,
                                           targets, position)
                        cancelled_in_verify = True
                        break
                    except OSError as exc:
                        destination.status = FileStatus.FAILED
                        destination.error = str(exc)
                        counters.errors.append(f"{target}: {exc}")
                        _discard([partial])
                        entry.destinations.append(destination)
                        continue

                size_ok = _size_or_none(partial) == stat.st_size
                sum_ok = (src_sum == dst_sum) if src_sum else True
                if size_ok and sum_ok:
                    destination.status = FileStatus.VERIFIED
                else:
                    destination.status = FileStatus.FAILED
                    destination.error = "checksum mismatch" if not sum_ok else "size mismatch"
                    counters.errors.append(f"{target}: {destination.error}")

            if destination.status is FileStatus.FAILED:
                # Leave whatever was already at the destination untouched.
                _discard([partial])
                entry.destinations.append(destination)
                continue

            if not options.replace_existing and longpath.exists(target):
                # Staging protects an existing file from a copy that fails. This
                # protects it from one that succeeds: a different card with the
                # same folder layout would otherwise replace the first card's
                # verified copy, and that card may already be formatted.
                try:
                    refusal = _existing_file_refusal(
                        target, partial, src_sum, options.algorithm, control)
                except JobCancelled:
                    # The same as a cancel during the reread: this copy and
                    # every later one are recorded, or the file reads as
                    # Verified on the strength of the destinations before it.
                    _cancel_unpromoted(entry, partials, dest_roots,
                                       targets, position)
                    cancelled_in_verify = True
                    break
                if refusal is not None:
                    destination.status = FileStatus.FAILED
                    destination.error = refusal
                    counters.errors.append(f"{target}: {refusal}")
                    _discard([partial])
                    entry.destinations.append(destination)
                    continue

            try:
                longpath.replace(partial, target)   # atomic within a filesystem
            except OSError as exc:
                destination.status = FileStatus.FAILED
                destination.error = f"could not put the file in place: {exc}"
                counters.errors.append(f"{target}: {exc}")
                _discard([partial])
                entry.destinations.append(destination)
                continue

            try:
                dst_stat = longpath.stat(target)
                destination.created = getattr(dst_stat, "st_birthtime", dst_stat.st_ctime)
                destination.modified = dst_stat.st_mtime
            except OSError:
                pass

            entry.destinations.append(destination)

        if cancelled_in_verify:
            job.cancelled = True
            job.files.append(entry)
            break

        if options.extra_probe:
            emit(ProgressEvent(index, len(files), source.name, "probe",
                               0, stat.st_size,
                               counters.job_bytes_done, counters.job_bytes_total))
            # Everything from here down is metadata: nice to have, and not
            # worth a transfer. The bytes are already copied and verified by
            # this point, so a clip whose container will not parse costs its
            # own metadata and a line in the report, not the rest of the card.
            try:
                entry.media = probe_mod.probe(source)

                if braw_mod.is_braw(source):
                    # A clip whose recording was interrupted has no moov atom.
                    # It copies and verifies perfectly and will not play, so
                    # the time to notice is now, while the card is in hand.
                    check = braw_mod.check_container(source)
                    if check.is_fatal:
                        job.warnings.append(f"{source.name}: {check.detail}")
            except Exception as exc:            # noqa: BLE001 - see above
                entry.media = MediaInfo()
                job.warnings.append(
                    f"{source.name}: metadata could not be read ({exc})")

            if options.thumbnail_count > 0 and entry.media.is_video:
                emit(ProgressEvent(index, len(files), source.name, "thumbs",
                                   0, stat.st_size,
                                   counters.job_bytes_done, counters.job_bytes_total))
                # Read thumbnails from the destination: it is the copy we are
                # certifying, and on a card offload it is also the faster disk.
                verified = next(
                    (d.path for d in entry.destinations
                     if d.status in (FileStatus.VERIFIED, FileStatus.COPIED)),
                    source,
                )
                # Camera originals ffmpeg cannot decode borrow the picture from
                # the proxy the camera recorded alongside them.
                picture, used_proxy = companions.thumbnail_source(
                    verified, dest_roots[0] if options.preserve_structure else None)
                if used_proxy:
                    entry.thumbnail_source = picture
                elif companions.needs_proxy(source):
                    picture, used_proxy = companions.thumbnail_source(
                        source, roots.get(source, source_root))
                    if used_proxy:
                        entry.thumbnail_source = picture

                entry.thumbnails = thumbs.extract(
                    picture, entry.media, thumb_dir, options.thumbnail_count,
                    memo=thumb_memo, key=entry.relative.as_posix(),
                )
                _warn_dead_decoders(job, thumb_memo)

        job.files.append(entry)

    job.finished = _dt.datetime.now()

    # Which order the bytes moved in is an I/O decision and nobody reading a
    # report cares; a contact sheet that opened with the proxy folder and
    # buried the clips behind it would be a regression. Sort the rows back into
    # tree order so the paperwork is byte-identical whichever way this ran.
    # Anything not in `position` (there should be nothing) sorts to the end
    # rather than raising while a job is being written up.
    position = {path: rank for rank, path in enumerate(files)}
    job.files.sort(key=lambda entry: position.get(entry.source, len(files)))

    if job.cancelled:
        attempted = {entry.source for entry in job.files}
        # Kept so the manifests can list them unhashed: a cancelled job's
        # manifest must not read as covering the whole card.
        job.not_attempted = [path for path in files if path not in attempted]
        not_attempted = len(job.not_attempted)
        if not_attempted > 0:
            counters.errors.append(
                f"cancelled — {not_attempted} file(s) not attempted")
    _warn_on_split_companions(job)
    job.notes = "; ".join(counters.errors)
    return job


def _size_or_none(path: Path) -> int | None:
    """The size of whatever is at `path`, or None when nothing readable is."""
    try:
        return longpath.stat(path).st_size
    except (OSError, ValueError):
        return None


def _size_or_zero(path: Path) -> int:
    """For the up-front byte total only. A file that cannot be sized here is
    failed, with its reason, when the copy loop reaches it."""
    return _size_or_none(path) or 0


def _job_name(given: str | None, source_root: Path, *,
              use_stem: bool) -> tuple[str, str | None]:
    """The job's name, safe to use as a folder name, and a warning when an
    explicitly given name had to change.

    The name becomes `<name>_Reports`, joined onto every destination root, so
    it has to be one plain folder name whatever its origin. `--name` and the
    app's job name are typed; the fallbacks are the source folder's name and
    the volume label, which is untrusted removable-media metadata. Unsanitized,
    `..\\..\\X` or `a/b` put the reports outside the destination, and `a:b`
    or a trailing dot fails on Windows. Only the app's naming templates used
    to go through `naming.sanitize`; every name does now.

    `use_stem` names a job after a file source (a timeline) without its
    extension. A card offloaded from its root has no folder name; its volume
    label is what the operator calls it.
    """
    if given:
        name = naming.sanitize(given)
        if name == given:
            return name, None
        return name, (
            f"the job name {given!r} cannot be used as a folder name as typed "
            "(it holds a path separator or a character, or a leading or "
            "trailing space or dot, that a destination may reject), so this "
            f"job is named {name!r} and its reports are under that name")
    fallback = ((source_root.stem if use_stem and source_root.is_file()
                 else source_root.name)
                or volumes.volume_label(source_root) or "Offload")
    return naming.sanitize(fallback), None


def choose_report_folder(name: str, files: Sequence[Path], source_root: Path,
                         dest_roots: Sequence[Path], preserve_structure: bool,
                         relatives: dict[Path, Path] | None = None) -> str:
    """`<name>_Reports`, or `<name>_Reports-2` and up when that is taken.

    Taken means it already exists in any destination root, or something being
    copied lands on it. Re-offloading a previous destination (a shuttle drive
    holding `A001/A001_Reports/`) copies that folder, and writing new reports
    over it would replace files this job had just certified, the shuttle's own
    manifest among them. An existing folder from an earlier run is left alone
    for the same reason: its manifest covers files a rerun may skip.

    `relatives` gives a selection's destination-relative paths, which are not
    derived from `source_root`.
    """
    claimed: set[str] = set()
    for source in files:
        if relatives is not None:
            parts = relatives[source].parts
            first = parts[0] if parts else source.name
        elif preserve_structure:
            try:
                first = source.relative_to(source_root).parts[0]
            except (ValueError, IndexError):
                first = source.name
        else:
            first = source.name
        # The collision check's key, not `normcase`, which is a no-op on
        # POSIX: a copied `a001_Reports/` and a job named `A001` are one
        # folder on APFS or exFAT, whatever the source volume thought.
        claimed.add(_collision_key(Path(first)))

    base = f"{name}_Reports"
    candidate, number = base, 1
    while (_collision_key(Path(candidate)) in claimed
           or any(longpath.exists(Path(root) / candidate) for root in dest_roots)):
        number += 1
        candidate = f"{base}-{number}"
    return candidate


def _cancel_unpromoted(entry: FileEntry, partials: Sequence[Path],
                       dest_roots: Sequence[Path], targets: Sequence[Path],
                       position: int) -> None:
    """Record a cancel that landed before destination `position` was promoted.

    Nothing unpromoted survives. Destinations already promoted were verified
    and stay; their partials are gone, so discarding the whole list only
    removes this one and the ones not yet reached.

    This copy and every later one are recorded as cancelled. The entry's
    status is its weakest copy, and a copy that was never made must be the
    weakest, or the file would read as Verified on the strength of the
    destinations that did finish.
    """
    _discard(partials)
    for later_root, later_target in zip(dest_roots[position:], targets[position:],
                                        strict=True):
        entry.destinations.append(Destination(
            root=later_root, path=later_target,
            status=FileStatus.CANCELLED,
            error="cancelled before verification"))


def _existing_file_refusal(target: Path, partial: Path, source_checksum: str,
                           algorithm: str,
                           control: JobControl | None) -> str | None:
    """Why the finished copy at `partial` must not replace `target`, or None.

    Identical content may be replaced: that changes nothing on disk, and it is
    what a re-offload of the same card does. Anything else, or anything that
    cannot be read to find out, is refused.
    """
    # Engine code stays free of Qt, so the app's checkbox is named literally.
    advice = ("use --replace-existing, or the app's \"Replace existing files "
              "whose content differs\" option, to overwrite it")
    try:
        if longpath.stat(target).st_size != longpath.stat(partial).st_size:
            return ("an existing file with different content is already there; "
                    + advice)
        checker = get_algorithm(algorithm)
        checkpoint = control.checkpoint if control else None
        if source_checksum and checker.factory is not None:
            existing = hash_file(target, algorithm, checkpoint=checkpoint)
            same = checker.digests_match(existing, source_checksum)
        else:
            same = _same_bytes(target, partial, checkpoint)
    except OSError as exc:
        return (f"an existing file is already there and could not be read to "
                f"compare ({exc}); {advice}")
    if same:
        return None
    return "an existing file with different content is already there; " + advice


def _same_bytes(left: Path, right: Path,
                checkpoint: Callable[[], None] | None) -> bool:
    """Byte-for-byte comparison, for when there is no checksum to compare."""
    with longpath.open_binary(left, "rb") as one, longpath.open_binary(right, "rb") as two:
        while True:
            if checkpoint is not None:
                checkpoint()
            a, b = one.read(CHUNK_SIZE), two.read(CHUNK_SIZE)
            if a != b:
                return False
            if not a:
                return True


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def rescan(source_root: Path, destination_roots: Sequence[Path],
           options: OffloadOptions,
           progress: ProgressCallback | None = None) -> Job:
    """Build a Job from an already-offloaded tree without copying anything.

    This is what `offloader report` uses: it re-hashes and re-probes in place so
    a report can be regenerated (or a delivery audited) after the fact.
    """
    source_root = Path(source_root)
    scan_errors: list[ScanProblem] = []
    links: list[Path] = []
    staging: list[Path] = []
    files = scan(source_root, options.excludes, errors=scan_errors, links=links,
                 staging=staging)
    algorithm = get_algorithm(options.algorithm)
    host = sysinfo.collect()

    name, renamed = _job_name(options.job_name, source_root, use_stem=False)
    job = Job(
        name=name,
        source_root=source_root,
        destination_roots=[Path(d) for d in destination_roots] or [source_root],
        verification=options.verification,
        profile=options.profile,
        hash_label=algorithm.label,
        identity=options.job_identity,
        started=_dt.datetime.now(),
        os_version=host.os_version,
        processors=host.processors,
        system_ram=host.system_ram,
        scan_errors=scan_errors,
        preserve_structure=options.preserve_structure,
    )
    if renamed:
        job.warnings.append(renamed)
    for link in links:
        scan_errors.append(ScanProblem(link, "not followed", link=True))
        job.warnings.append(
            f"{link} is a symbolic link or junction and was not followed")
    for path in staging:
        job.warnings.append(_staging_warning(path, "was left out of this report"))
    thumb_dir = options.thumbnail_dir or (source_root / f"{job.name}_Reports" / "thumbs")
    thumb_memo = thumbs.DecoderMemo()
    total = sum(_size_or_zero(p) for p in files)
    done = 0

    # A sidecar belongs to a *clip*. Under the data profile nothing is a clip,
    # so stem-matching a dataset would announce that `run_1440.xmp` belongs to
    # `run_1440.h5` on no evidence beyond a shared name.
    belongs_to = (companions.group(files) if options.profile.probes_media
                  else {})
    owns = _invert_companions(belongs_to)
    all_hashed = True
    hashed_any = False
    evict_noted = False

    for index, source in enumerate(files):
        stat = longpath.stat(source)
        entry = FileEntry(
            source=source,
            source_root=source_root,
            size=stat.st_size,
            created=getattr(stat, "st_birthtime", stat.st_ctime),
            modified=stat.st_mtime,
            companion_of=belongs_to.get(source),
            companions=owns.get(source, []),
        )
        if progress:
            progress(ProgressEvent(index, len(files), source.name, "verify",
                                   0, stat.st_size, done, total))
        if algorithm.factory is not None:
            try:
                entry.checksum = hash_file(source, options.algorithm)
            except OSError:
                entry.checksum = None
        done += stat.st_size

        for root in job.destination_roots:
            target = _destination_for(source, source_root, root, options.preserve_structure)
            if not longpath.exists(target):
                # SKIPPED means a file is present and left alone, so a missing
                # one is a failure, not a skip. It carries no checksum, which
                # keeps it out of the manifests.
                entry.destinations.append(
                    Destination(root=root, path=target,
                                status=FileStatus.FAILED,
                                error="missing at destination"))
                continue
            status, checksum = FileStatus.COPIED, None
            if entry.checksum and not _same_file(source, target):
                # "Verified" is only said of bytes actually read back, so the
                # destination is hashed here rather than assumed from existing.
                evicted = integrity.evict_from_cache(target)
                if not evicted and not evict_noted:
                    evict_noted = True
                    job.warnings.append(
                        "could not evict files from the page cache on this "
                        "platform, so the destination may have been read from "
                        "memory rather than the device"
                    )
                try:
                    checksum = hash_file(target, options.algorithm)
                    hashed_any = True
                    status = (FileStatus.VERIFIED if checksum == entry.checksum
                              else FileStatus.FAILED)
                except OSError:
                    status = FileStatus.FAILED
            if status is not FileStatus.VERIFIED and status is not FileStatus.FAILED:
                all_hashed = False
            entry.destinations.append(
                Destination(
                    root=root,
                    path=target,
                    status=status,
                    checksum=checksum,
                    created=entry.created,
                    modified=entry.modified,
                )
            )

        if options.extra_probe:
            # Same reasoning as in run(): a rescan exists to regenerate
            # paperwork, and one unparseable clip must not stop it.
            try:
                entry.media = probe_mod.probe(source)
                if options.thumbnail_count > 0 and entry.media.is_video:
                    entry.thumbnails = thumbs.extract(
                        source, entry.media, thumb_dir, options.thumbnail_count,
                        memo=thumb_memo, key=entry.relative.as_posix(),
                    )
                    _warn_dead_decoders(job, thumb_memo)
            except Exception as exc:            # noqa: BLE001
                entry.media = MediaInfo()
                job.warnings.append(
                    f"{source.name}: metadata could not be read ({exc})")
        job.files.append(entry)

    # Claim a verification level only for work this call did. Anything that
    # was not read back (no hash algorithm, or the source standing in as its
    # own destination) leaves the job at NONE.
    job.verification = (VerificationMode.FULL if all_hashed and hashed_any
                        else VerificationMode.NONE)
    job.finished = _dt.datetime.now()
    return job
