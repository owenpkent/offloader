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
import shutil
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import braw as braw_mod
from . import companions, integrity, longpath, sysinfo, thumbs, volumes
from . import probe as probe_mod
from . import retry as retry_mod
from .hashers import get_algorithm, hash_file, new_hasher
from .models import (
    Destination,
    FileEntry,
    FileStatus,
    Job,
    Profile,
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


class JobCancelled(Exception):
    """Raised inside the copy loop when the caller cancels."""


class UnsafeDestination(ValueError):
    """A destination that could destroy the source it is copying."""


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
    """
    source = Path(source_root).resolve()
    seen: dict[Path, Path] = {}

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
    job_name: str | None = None
    thumbnail_dir: Path | None = None
    extra_probe: bool = True
    #: The workflow this offload is. `Profile.DATA` is a generic large-data
    #: transfer: no file is treated as media, so ffprobe, thumbnails and the
    #: BRAW check are all switched off regardless of the media-only knobs above.
    profile: Profile = Profile.MEDIA
    #: How hard to try again when a read fails for a transient-looking reason.
    #: Marginal cards and readers routinely succeed on a second attempt.
    retry: retry_mod.RetryPolicy = field(default_factory=retry_mod.RetryPolicy)
    #: Read every source file a second time and compare. Costs a full extra
    #: pass over the card, and is the only thing that catches a read which
    #: returned wrong bytes without the operating system noticing.
    paranoid: bool = False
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


def scan(root: Path, excludes: Iterable[str] = DEFAULT_EXCLUDES) -> list[Path]:
    """Every file under `root`, sorted, with junk filtered out."""
    patterns = tuple(excludes)
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not is_excluded(here / d, patterns))
        for filename in sorted(filenames):
            candidate = here / filename
            if not is_excluded(candidate, patterns):
                found.append(candidate)
    return found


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

    for target in targets:
        # Last line of defence: opening a target with "wb" truncates it, so a
        # target that *is* the source would destroy the original before a byte
        # of it was read. assert_safe_destinations should have caught this long
        # before now; refuse anyway rather than trust that it did.
        if Path(target).resolve() == source.resolve():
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
                                                     sleep=_sleeper(control))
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


def run(source_root: Path, options: OffloadOptions,
        progress: ProgressCallback | None = None,
        control: JobControl | None = None) -> Job:
    """Execute an offload and return the finished Job.

    Pass a `JobControl` to allow pausing or cancelling mid-flight; a cancelled
    job returns normally, with `Job.cancelled` set and the files it did finish
    intact.
    """
    source_root = Path(source_root)
    if not source_root.exists():
        raise FileNotFoundError(f"source not found: {source_root}")

    algorithm = get_algorithm(options.algorithm)
    dest_roots = [Path(d) for d in options.destinations]
    if not dest_roots:
        raise ValueError("at least one destination is required")
    assert_safe_destinations(source_root, dest_roots)

    files = scan(source_root, options.excludes)
    counters = _Counters(job_bytes_total=sum(p.stat().st_size for p in files))

    host = sysinfo.collect()
    job = Job(
        # A card offloaded from its root has no folder name; its volume
        # label is what the operator calls it.
        name=(options.job_name or source_root.name
              or volumes.volume_label(source_root) or "Offload"),
        source_root=source_root,
        destination_roots=dest_roots,
        verification=options.verification,
        profile=options.profile,
        hash_label=algorithm.label,
        started=_dt.datetime.now(),
        os_version=host.os_version,
        processors=host.processors,
        system_ram=host.system_ram,
        paranoid=options.paranoid,
        scanned_files=len(files),
    )

    thumb_dir = options.thumbnail_dir or (dest_roots[0] / f"{job.name}_Reports" / "thumbs")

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

    for index, source in enumerate(files):
        # Between files is the cheapest place to honour a pause or cancel.
        if control is not None:
            try:
                control.checkpoint()
            except JobCancelled:
                job.cancelled = True
                break

        stat = source.stat()
        entry = FileEntry(
            source=source,
            source_root=source_root,
            size=stat.st_size,
            created=getattr(stat, "st_birthtime", stat.st_ctime),
            modified=stat.st_mtime,
            companion_of=belongs_to.get(source),
            companions=owns.get(source, []),
        )

        targets = [
            _destination_for(source, source_root, root, options.preserve_structure)
            for root in dest_roots
        ]

        emit(ProgressEvent(index, len(files), source.name, "copy",
                           0, stat.st_size,
                           counters.job_bytes_done, counters.job_bytes_total))

        if options.skip_existing and all(
            t.exists() and t.stat().st_size == stat.st_size for t in targets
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
                shutil.copystat(source, partial)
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
                        # Nothing unpromoted survives. Destinations already
                        # promoted were verified and stay; their partials
                        # are gone, so discarding the whole list only
                        # removes this one and the ones not yet reached.
                        _discard(partials)
                        # Record this copy and every later one as cancelled.
                        # The entry's status is its weakest copy, and a copy
                        # that was never made must be the weakest, or the
                        # file would read as Verified on the strength of the
                        # destinations that did finish.
                        for later_root, later_target in zip(
                                dest_roots[position:], targets[position:],
                                strict=True):
                            entry.destinations.append(Destination(
                                root=later_root, path=later_target,
                                status=FileStatus.CANCELLED,
                                error="cancelled before verification"))
                        cancelled_in_verify = True
                        break
                    except OSError as exc:
                        destination.status = FileStatus.FAILED
                        destination.error = str(exc)
                        counters.errors.append(f"{target}: {exc}")
                        _discard([partial])
                        entry.destinations.append(destination)
                        continue

                size_ok = partial.exists() and partial.stat().st_size == stat.st_size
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
                dst_stat = target.stat()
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
            entry.media = probe_mod.probe(source)

            if braw_mod.is_braw(source):
                # A clip whose recording was interrupted has no moov atom. It
                # copies and verifies perfectly and will not play, so the time
                # to notice is now, while the card is still in hand.
                check = braw_mod.check_container(source)
                if check.is_fatal:
                    job.warnings.append(f"{source.name}: {check.detail}")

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
                        source, source_root)
                    if used_proxy:
                        entry.thumbnail_source = picture

                entry.thumbnails = thumbs.extract(
                    picture, entry.media, thumb_dir, options.thumbnail_count,
                    memo=thumb_memo,
                )
                _warn_dead_decoders(job, thumb_memo)

        job.files.append(entry)

    job.finished = _dt.datetime.now()
    if job.cancelled:
        not_attempted = len(files) - len(job.files)
        if not_attempted > 0:
            counters.errors.append(
                f"cancelled — {not_attempted} file(s) not attempted")
    _warn_on_split_companions(job)
    job.notes = "; ".join(counters.errors)
    return job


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
    files = scan(source_root, options.excludes)
    algorithm = get_algorithm(options.algorithm)
    host = sysinfo.collect()

    job = Job(
        # A card offloaded from its root has no folder name; its volume
        # label is what the operator calls it.
        name=(options.job_name or source_root.name
              or volumes.volume_label(source_root) or "Offload"),
        source_root=source_root,
        destination_roots=[Path(d) for d in destination_roots] or [source_root],
        verification=options.verification,
        profile=options.profile,
        hash_label=algorithm.label,
        started=_dt.datetime.now(),
        os_version=host.os_version,
        processors=host.processors,
        system_ram=host.system_ram,
    )
    thumb_dir = options.thumbnail_dir or (source_root / f"{job.name}_Reports" / "thumbs")
    thumb_memo = thumbs.DecoderMemo()
    total = sum(p.stat().st_size for p in files)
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
        stat = source.stat()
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
            if not target.exists():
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
            entry.media = probe_mod.probe(source)
            if options.thumbnail_count > 0 and entry.media.is_video:
                entry.thumbnails = thumbs.extract(
                    source, entry.media, thumb_dir, options.thumbnail_count,
                    memo=thumb_memo,
                )
                _warn_dead_decoders(job, thumb_memo)
        job.files.append(entry)

    # Claim a verification level only for work this call did. Anything that
    # was not read back (no hash algorithm, or the source standing in as its
    # own destination) leaves the job at NONE.
    job.verification = (VerificationMode.FULL if all_hashed and hashed_any
                        else VerificationMode.NONE)
    job.finished = _dt.datetime.now()
    return job
