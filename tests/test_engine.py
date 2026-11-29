from __future__ import annotations

from pathlib import Path

import pytest

from offloader import companions, engine, hashers
from offloader.models import FileStatus, Profile, VerificationMode


def _options(tmp_path: Path, **overrides) -> engine.OffloadOptions:
    defaults = dict(
        destinations=[tmp_path / "dest"],
        algorithm="xxh3-64",
        verification=VerificationMode.FULL,
        thumbnail_count=0,
        extra_probe=False,
    )
    defaults.update(overrides)
    return engine.OffloadOptions(**defaults)


def test_scan_skips_os_junk(source_tree: Path):
    names = {p.name for p in engine.scan(source_tree)}
    assert names == {"A001_C001.mov", "A001_C002.mov", "notes.txt"}


def test_offload_copies_and_verifies(source_tree: Path, tmp_path: Path):
    job = engine.run(source_tree, _options(tmp_path))

    assert job.total_files == 3
    assert job.final_status == "Verified"
    assert all(f.status is FileStatus.VERIFIED for f in job.files)

    copied = tmp_path / "dest" / "Clips" / "A001_C001.mov"
    assert copied.exists()
    assert copied.read_bytes() == (source_tree / "Clips" / "A001_C001.mov").read_bytes()


def test_offload_preserves_structure_and_checksums(source_tree: Path, tmp_path: Path):
    job = engine.run(source_tree, _options(tmp_path))

    entry = next(f for f in job.files if f.name == "A001_C001.mov")
    expected = hashers.hash_file(source_tree / "Clips" / "A001_C001.mov", "xxh3-64")
    assert entry.checksum == expected
    assert entry.destinations[0].checksum == expected
    assert entry.relative == Path("Clips") / "A001_C001.mov"


def test_flat_mode_drops_directories(source_tree: Path, tmp_path: Path):
    engine.run(source_tree, _options(tmp_path, preserve_structure=False))
    assert (tmp_path / "dest" / "A001_C001.mov").exists()
    assert not (tmp_path / "dest" / "Clips").exists()


def test_multiple_destinations_get_identical_copies(source_tree: Path, tmp_path: Path):
    job = engine.run(
        source_tree,
        _options(tmp_path, destinations=[tmp_path / "d1", tmp_path / "d2"]),
    )
    for entry in job.files:
        assert len(entry.destinations) == 2
        digests = {d.checksum for d in entry.destinations} | {entry.checksum}
        assert len(digests) == 1
    assert (tmp_path / "d1" / "notes.txt").read_bytes() == \
           (tmp_path / "d2" / "notes.txt").read_bytes()


def test_full_verification_detects_a_corrupted_destination(
    source_tree: Path, tmp_path: Path, monkeypatch
):
    """Corrupt the destination after it is written but before it is re-read,
    which is precisely what full verification exists to catch.

    The injection point is the in-flight partial, because a file only takes its
    final name once it has been proven.
    """
    real_hash_file = engine.hash_file
    victim = (tmp_path / "dest" / "Clips"
              / ("A001_C001.mov" + engine.PARTIAL_SUFFIX))

    def corrupting_hash_file(path: Path, algorithm: str, **kwargs):
        if Path(path) == victim and victim.exists():
            victim.write_bytes(b"rot" * 1000)
        return real_hash_file(path, algorithm, **kwargs)

    monkeypatch.setattr(engine, "hash_file", corrupting_hash_file)
    job = engine.run(source_tree, _options(tmp_path))

    failed = [f for f in job.files if f.status is FileStatus.FAILED]
    assert [f.name for f in failed] == ["A001_C001.mov"]
    assert job.final_status == "Failed"
    assert "mismatch" in failed[0].destinations[0].error


def test_source_only_mode_skips_the_reread(source_tree: Path, tmp_path: Path,
                                           monkeypatch):
    calls: list[Path] = []
    monkeypatch.setattr(
        engine, "hash_file",
        lambda path, algorithm, **kw: calls.append(Path(path)) or "deadbeef",
    )
    job = engine.run(source_tree, _options(tmp_path,
                                           verification=VerificationMode.SOURCE_ONLY))
    assert calls == []
    assert job.final_status == "Verified"


def test_no_verification_reports_copied(source_tree: Path, tmp_path: Path):
    job = engine.run(source_tree, _options(tmp_path, verification=VerificationMode.NONE))
    assert job.final_status == "Copied"
    assert all(f.status is FileStatus.COPIED for f in job.files)


def test_skip_existing_leaves_files_alone(source_tree: Path, tmp_path: Path):
    engine.run(source_tree, _options(tmp_path))
    job = engine.run(source_tree, _options(tmp_path, skip_existing=True))
    assert all(f.status is FileStatus.SKIPPED for f in job.files)


def test_extra_excludes_are_honoured(source_tree: Path, tmp_path: Path):
    job = engine.run(source_tree, _options(
        tmp_path, excludes=tuple(engine.DEFAULT_EXCLUDES) + ("*.txt",)))
    assert "notes.txt" not in {f.name for f in job.files}


def test_missing_source_raises(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        engine.run(tmp_path / "nope", _options(tmp_path))


def test_destination_required(source_tree: Path, tmp_path: Path):
    with pytest.raises(ValueError, match="at least one destination"):
        engine.run(source_tree, _options(tmp_path, destinations=[]))


def test_progress_reports_reach_completion(source_tree: Path, tmp_path: Path):
    events: list[engine.ProgressEvent] = []
    engine.run(source_tree, _options(tmp_path), events.append)
    assert events
    assert events[-1].job_bytes_done == events[-1].job_bytes_total
    assert {e.stage for e in events} <= {"copy", "verify", "probe", "thumbs"}


def test_rescan_describes_a_tree_without_copying(source_tree: Path, tmp_path: Path):
    engine.run(source_tree, _options(tmp_path))
    job = engine.rescan(source_tree, [tmp_path / "dest"], _options(tmp_path))

    assert job.total_files == 3
    assert all(d.status is FileStatus.VERIFIED
               for f in job.files for d in f.destinations)


def test_rescan_hashes_destination_bytes_before_saying_verified(
        source_tree: Path, tmp_path: Path):
    engine.run(source_tree, _options(tmp_path))
    victim = next(p for p in (tmp_path / "dest").rglob("*") if p.is_file())
    data = bytearray(victim.read_bytes())
    data[0] ^= 0xFF
    victim.write_bytes(bytes(data))

    job = engine.rescan(source_tree, [tmp_path / "dest"], _options(tmp_path))

    statuses = {d.path: d.status for f in job.files for d in f.destinations}
    assert statuses[victim] is FileStatus.FAILED
    assert sum(s is FileStatus.VERIFIED for s in statuses.values()) == 2
    assert job.verification is VerificationMode.FULL


def test_rescan_does_not_claim_verification_it_did_not_do(
        source_tree: Path, tmp_path: Path):
    # With no destination given the source is its own destination: nothing
    # was read back, so neither the job nor the file may say verified.
    job = engine.rescan(source_tree, [], _options(tmp_path))
    assert job.verification is VerificationMode.NONE
    assert all(d.status is FileStatus.COPIED
               for f in job.files for d in f.destinations)


def test_rescan_flags_a_missing_destination(source_tree: Path, tmp_path: Path):
    job = engine.rescan(source_tree, [tmp_path / "never-written"], _options(tmp_path))
    assert all(d.status is FileStatus.FAILED and d.checksum is None
               and d.error == "missing at destination"
               for f in job.files for d in f.destinations)
    assert job.verification is VerificationMode.NONE
    assert job.final_status == "Failed"


# ------------------------------------------------------- overlapped read-ahead


def test_read_ahead_thread_does_not_leak(source_tree: Path, tmp_path: Path):
    import threading

    before = threading.active_count()
    engine.run(source_tree, _options(tmp_path))
    assert threading.active_count() == before


def test_large_file_copies_byte_identically(tmp_path: Path):
    """Spans many chunks, so the queue actually cycles."""
    import os as _os

    source = tmp_path / "card"
    source.mkdir()
    payload = _os.urandom(engine.CHUNK_SIZE * 3 + 12345)
    (source / "big.bin").write_bytes(payload)

    job = engine.run(source, _options(tmp_path))
    copied = (tmp_path / "dest" / "big.bin").read_bytes()

    assert copied == payload
    assert job.files[0].checksum == hashers.hash_file(source / "big.bin", "xxh3-64")
    assert job.final_status == "Verified"


def test_a_write_failure_surfaces_and_does_not_hang(tmp_path: Path, monkeypatch):
    """If the consumer dies the reader must observe it and exit, rather than
    parking forever on a queue nobody is draining."""
    import builtins
    import threading
    import time

    source = tmp_path / "big.bin"
    source.write_bytes(b"\0" * (engine.CHUNK_SIZE * 5))
    real_open = builtins.open

    class ExplodingHandle:
        def __init__(self) -> None:
            self.writes = 0

        def write(self, data):
            self.writes += 1
            if self.writes > 1:
                raise OSError("destination full")

        def flush(self):
            pass

        def close(self):
            pass

    def fake_open(path, mode="r", *args, **kwargs):
        if "w" in str(mode):
            return ExplodingHandle()
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)

    before = threading.active_count()
    started = time.monotonic()
    with pytest.raises(OSError, match="destination full"):
        engine._copy_fanout(source, [tmp_path / "out.bin"], "xxh3-64", lambda n: None)
    elapsed = time.monotonic() - started

    assert elapsed < 10, "reader thread was not released promptly"
    assert threading.active_count() == before


def test_read_ahead_is_bounded(tmp_path: Path):
    """Memory must stay at READ_AHEAD x CHUNK_SIZE however fast the source is."""
    assert 1 <= engine.READ_AHEAD <= 8
    assert engine.READ_AHEAD * engine.CHUNK_SIZE <= 64 << 20


def test_sentinel_is_delivered_even_when_the_queue_is_full(tmp_path: Path,
                                                           monkeypatch):
    """Regression: the reader's end-of-file sentinel used to be posted with
    put_nowait, so if the queue happened to be full at EOF it was dropped and
    the consumer blocked on get() forever. A slow consumer keeps the queue full
    and reproduces it deterministically."""
    import threading
    import time

    monkeypatch.setattr(engine, "READ_AHEAD", 1)
    source = tmp_path / "big.bin"
    source.write_bytes(b"\0" * (engine.CHUNK_SIZE * 3))

    def slow(_n: int) -> None:
        time.sleep(0.3)          # guarantees the reader outruns the writer

    result: dict[str, object] = {}

    def run() -> None:
        result["digest"] = engine._copy_fanout(
            source, [tmp_path / "out.bin"], "xxh3-64", slow)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=30)

    assert not worker.is_alive(), "copy deadlocked waiting for the sentinel"
    assert (tmp_path / "out.bin").stat().st_size == engine.CHUNK_SIZE * 3
    assert result["digest"].source_checksum == hashers.hash_file(source, "xxh3-64")


# --------------------------------------------------------------- proxy order


@pytest.fixture()
def proxy_card(tmp_path: Path) -> Path:
    """A Blackmagic-shaped card: originals at the root, proxies in Proxy/."""
    root = tmp_path / "A006"
    (root / "Proxy").mkdir(parents=True)
    for index in (1, 2, 3):
        (root / f"C{index:03d}.braw").write_bytes(b"original" * 200 * index)
        (root / "Proxy" / f"C{index:03d}.mp4").write_bytes(b"proxy" * index)
    return root


def _transferred(source: Path, tmp_path: Path, **overrides) -> list[str]:
    """The order files actually moved in, from the progress stream."""
    moved: list[str] = []

    def progress(event: engine.ProgressEvent) -> None:
        if not moved or moved[-1] != event.file_name:
            moved.append(event.file_name)

    engine.run(source, _options(tmp_path, **overrides), progress)
    return moved


def test_is_proxy_matches_directories_not_filenames(tmp_path: Path):
    assert engine.is_proxy(tmp_path / "Proxy" / "C001.mp4", tmp_path)
    assert engine.is_proxy(tmp_path / "a" / "proxies" / "C001.mp4", tmp_path)
    # A clip that happens to be called "proxy" is still a clip.
    assert not engine.is_proxy(tmp_path / "proxy", tmp_path)
    assert not engine.is_proxy(tmp_path / "C001.braw", tmp_path)
    # Outside the root there is no relative path to inspect.
    assert not engine.is_proxy(Path("/elsewhere/Proxy/C001.mp4"), tmp_path)


@pytest.mark.parametrize("name", ["C001.braw", "C001.r3d"])
def test_is_proxy_needs_a_proxy_container_not_just_the_folder(tmp_path: Path,
                                                              name: str):
    # A camera original filed under a folder called Proxy is still an original.
    assert not engine.is_proxy(tmp_path / "Proxy" / name, tmp_path)
    # The real proxies in that folder still are proxies.
    assert engine.is_proxy(tmp_path / "Proxy" / "C001.mov", tmp_path)
    assert engine.is_proxy(tmp_path / "Proxy" / "C001.mp4", tmp_path)


def test_is_proxy_agrees_with_the_clip_grouping(tmp_path: Path):
    for relative in ("Proxy/C001.mp4", "Proxy/C001.braw", "proxies/C001.MOV",
                     "Proxy/C001.r3d", "C001.braw", "clips/C001.mp4"):
        path = tmp_path / relative
        assert engine.is_proxy(path, tmp_path) == companions.in_proxy_directory(path)


def test_order_for_transfer_keeps_originals_filed_under_proxy_in_place(tmp_path: Path):
    root = tmp_path / "A007"
    (root / "Proxy").mkdir(parents=True)
    (root / "Proxy" / "C001.braw").write_bytes(b"original" * 200)
    (root / "Proxy" / "C002.r3d").write_bytes(b"original" * 200)
    (root / "Proxy" / "C003.mov").write_bytes(b"proxy")
    (root / "C004.braw").write_bytes(b"original" * 200)
    files = engine.scan(root)

    order = engine.order_for_transfer(files, root)

    assert [p.name for p in order[:1]] == ["C003.mov"]
    assert [p.name for p in order[1:]] == [p.name for p in files
                                          if p.name != "C003.mov"]


def test_order_for_transfer_hoists_proxies(proxy_card: Path):
    files = engine.scan(proxy_card)
    order = engine.order_for_transfer(files, proxy_card)

    assert [p.name for p in order[:3]] == ["C001.mp4", "C002.mp4", "C003.mp4"]
    assert [p.name for p in order[3:]] == ["C001.braw", "C002.braw", "C003.braw"]
    assert sorted(order) == sorted(files), "reordering must not add or drop files"


def test_order_for_transfer_is_stable_within_each_group(proxy_card: Path):
    files = engine.scan(proxy_card)
    order = engine.order_for_transfer(files, proxy_card)

    for group in (True, False):
        assert ([p for p in order if engine.is_proxy(p, proxy_card) is group]
                == [p for p in files if engine.is_proxy(p, proxy_card) is group])


def test_order_for_transfer_leaves_a_card_without_proxies_alone(source_tree: Path):
    files = engine.scan(source_tree)
    assert engine.order_for_transfer(files, source_tree) == files


def test_order_for_transfer_off_is_scan_order(proxy_card: Path):
    files = engine.scan(proxy_card)
    assert engine.order_for_transfer(files, proxy_card, proxies_first=False) == files


def test_offload_moves_proxies_first_by_default(proxy_card: Path, tmp_path: Path):
    moved = _transferred(proxy_card, tmp_path)
    assert moved == ["C001.mp4", "C002.mp4", "C003.mp4",
                     "C001.braw", "C002.braw", "C003.braw"]


def test_offload_honours_originals_first(proxy_card: Path, tmp_path: Path):
    moved = _transferred(proxy_card, tmp_path, proxies_first=False)
    assert moved == ["C001.braw", "C002.braw", "C003.braw",
                     "C001.mp4", "C002.mp4", "C003.mp4"]


def test_report_reads_in_tree_order_whichever_way_it_ran(proxy_card: Path,
                                                         tmp_path: Path):
    """Transfer order is an I/O decision; the paperwork must not notice it."""
    first = engine.run(proxy_card, _options(tmp_path / "a"))
    plain = engine.run(proxy_card, _options(tmp_path / "b", proxies_first=False))

    rows = [f.source.relative_to(proxy_card).as_posix() for f in first.files]
    assert rows == [f.source.relative_to(proxy_card).as_posix() for f in plain.files]
    assert rows == ["C001.braw", "C002.braw", "C003.braw",
                    "Proxy/C001.mp4", "Proxy/C002.mp4", "Proxy/C003.mp4"]
    assert [f.checksum for f in first.files] == [f.checksum for f in plain.files]


def test_both_orders_deliver_the_same_tree(proxy_card: Path, tmp_path: Path):
    engine.run(proxy_card, _options(tmp_path / "a"))
    engine.run(proxy_card, _options(tmp_path / "b", proxies_first=False))

    def tree(root: Path) -> dict[str, bytes]:
        return {p.relative_to(root).as_posix(): p.read_bytes()
                for p in root.rglob("*") if p.is_file()}

    assert tree(tmp_path / "a" / "dest") == tree(tmp_path / "b" / "dest")


def test_cancelled_job_still_reports_in_tree_order(proxy_card: Path, tmp_path: Path):
    """The sort back must not trip over a partially populated job."""
    control = engine.JobControl()

    def progress(event: engine.ProgressEvent) -> None:
        if event.file_index >= 2:
            control.cancel()

    job = engine.run(proxy_card, _options(tmp_path), progress, control)

    assert job.cancelled
    rows = [f.source.relative_to(proxy_card).as_posix() for f in job.files]
    assert rows == sorted(rows, key=lambda r: ("Proxy/" in r, r))


def test_a_reader_that_will_not_close_still_delivers_the_sentinel(tmp_path: Path,
                                                                  monkeypatch):
    """REGRESSION. The reader thread owes its consumer an end-of-file sentinel.
    Closing the source runs on the way out, including out of a failure, so a
    close that raises must not skip it, the consumer would block on get()
    forever and the copy would hang instead of reporting the real error."""
    import builtins
    import threading

    real_open = builtins.open
    source = tmp_path / "clip.mov"
    source.write_bytes(b"payload " * 500)

    class WontClose:
        def __init__(self, handle):
            self._handle = handle

        def read(self, size=-1):
            return self._handle.read(size)

        def close(self):
            raise RuntimeError("close is broken")

    def fake_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        if Path(path).name == source.name and "b" in str(mode):
            return WontClose(handle)
        return handle

    monkeypatch.setattr(builtins, "open", fake_open)

    done = threading.Event()

    def run() -> None:
        try:
            engine._copy_fanout(source, [tmp_path / "out.bin"], "xxh3-64",
                                lambda _n: None)
        finally:
            done.set()

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    assert done.wait(timeout=20), "copy hung after the source failed to close"
    monkeypatch.undo()


# ------------------------------------------------------------- companions


def _card_with_sidecar(tmp_path: Path) -> Path:
    card = tmp_path / "card"
    card.mkdir()
    (card / "A001_C001.braw").write_bytes(b"a clip " * 400)
    (card / "A001_C001.sidecar").write_bytes(b"the grade")
    return card


def test_a_sidecar_is_linked_to_its_clip_in_the_job(tmp_path: Path):
    job = engine.run(_card_with_sidecar(tmp_path), _options(tmp_path))

    clip = next(f for f in job.files if f.name == "A001_C001.braw")
    sidecar = next(f for f in job.files if f.name == "A001_C001.sidecar")

    assert sidecar.companion_of == clip.source
    assert clip.companions == [sidecar.source]
    assert clip.companion_of is None


def test_a_clip_separated_from_its_sidecar_is_a_warning(tmp_path: Path,
                                                        monkeypatch):
    """A graded BRAW delivered without its .sidecar has lost the grade. One
    Verified row and one Failed row twenty lines apart is not how anyone finds
    that out."""
    import builtins
    import errno

    card = _card_with_sidecar(tmp_path)
    real_open = builtins.open

    def fake_open(path, mode="r", *args, **kwargs):
        if Path(path).suffix == ".sidecar" and "b" in str(mode):
            raise OSError(errno.EACCES, "permission denied")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert any("A001_C001.sidecar" in w and "belongs with it" in w
               for w in job.warnings), job.warnings


def test_a_clean_offload_says_nothing_about_companions(tmp_path: Path):
    job = engine.run(_card_with_sidecar(tmp_path), _options(tmp_path))
    assert not any("belongs with it" in w for w in job.warnings)


def test_data_profile_keeps_tree_order_even_with_proxies_first(proxy_card: Path,
                                                              tmp_path: Path):
    """REGRESSION. Proxy hoisting is a camera-card idea; a generic data tree
    that happens to hold a folder called Proxy must copy in tree order."""
    moved = _transferred(proxy_card, tmp_path, profile=Profile.DATA,
                         proxies_first=True)
    assert moved == ["C001.braw", "C002.braw", "C003.braw",
                     "C001.mp4", "C002.mp4", "C003.mp4"]


def test_the_job_identity_fields_do_not_shift_positional_arguments(tmp_path: Path):
    """`job_identity` was added between `job_name` and `thumbnail_dir`. A
    caller passing ten positional arguments then found its thumbnail folder
    taken for the job's identity, and written into the manifest as its name.
    Both new fields are keyword-only, so every position is what it was."""
    import dataclasses

    from offloader.models import Job

    thumbs = tmp_path / "thumbs"
    options = engine.OffloadOptions(
        [tmp_path / "dst"], "xxh64", VerificationMode.FULL, 0, (), True, False,
        True, "A001", thumbs)
    assert options.thumbnail_dir == thumbs
    assert options.job_name == "A001"
    assert options.job_identity is None

    def positional(cls) -> list[str]:
        return [f.name for f in dataclasses.fields(cls) if f.init and not f.kw_only]

    assert positional(engine.OffloadOptions)[8:11] == [
        "job_name", "thumbnail_dir", "extra_probe"]
    assert "identity" not in positional(Job)
    assert "job_identity" not in positional(engine.OffloadOptions)

    card = tmp_path / "A001"
    card.mkdir()
    (card / "C001.mov").write_bytes(b"clip" * 500)
    job = engine.run(card, options)
    assert job.name == job.recorded_name == "A001"
