"""Data-loss protection.

Every test here corresponds to a way this tool could destroy footage that has no
other copy. The two marked REGRESSION were real, reproduced against the shipped
engine, and are the reason the rest exist.

The standard being defended: an operator reformats a card because this tool said
"Verified". Anything that can make that verdict wrong, or that can damage data
while producing it, belongs here.
"""

from __future__ import annotations

import builtins
import os
import platform
import stat
import subprocess
from pathlib import Path

import pytest

from offloader import engine, integrity, retry
from offloader.models import FileStatus, VerificationMode

PAYLOAD = b"IRREPLACEABLE FOOTAGE " * 5000
WINDOWS = platform.system() == "Windows"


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


def _fast() -> retry.RetryPolicy:
    """The real retry counts, without sitting out the real backoff."""
    return retry.RetryPolicy(attempts=3, delay=0)


def _card(tmp_path: Path, name: str = "A001_C001.mov") -> Path:
    root = tmp_path / "card"
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_bytes(PAYLOAD)
    return root


# --------------------------------------------------------------- the source


def test_refuses_to_offload_a_card_onto_itself(tmp_path: Path):
    """REGRESSION. Opening a target with "wb" truncates it. When the target was
    a source file, the original was destroyed before a single byte had been
    read — and the checksum of the resulting empty file was recorded as the
    clip's checksum."""
    card = _card(tmp_path)

    with pytest.raises(engine.UnsafeDestination, match="source itself"):
        engine.run(card, _options(tmp_path, destinations=[card],
                                  preserve_structure=False))

    assert (card / "A001_C001.mov").read_bytes() == PAYLOAD


def test_refuses_a_destination_inside_the_source(tmp_path: Path):
    card = _card(tmp_path)
    with pytest.raises(engine.UnsafeDestination, match="inside the source"):
        engine.run(card, _options(tmp_path, destinations=[card / "backup"]))
    assert (card / "A001_C001.mov").read_bytes() == PAYLOAD


def test_refuses_two_destinations_that_are_the_same_directory(tmp_path: Path):
    card = _card(tmp_path)
    with pytest.raises(engine.UnsafeDestination, match="same"):
        engine.run(card, _options(
            tmp_path, destinations=[tmp_path / "dest", tmp_path / "sub" / ".." / "dest"]))


def test_a_sibling_destination_spelled_with_dotdot_is_copied(tmp_path: Path):
    """`card/../backup` is the folder `backup` beside the card, not a folder
    inside it."""
    card = _card(tmp_path)
    destination = card / ".." / "backup"
    job = engine.run(card, _options(tmp_path, destinations=[destination]))
    assert job.final_status == "Verified"
    assert (tmp_path / "backup" / "A001_C001.mov").read_bytes() == PAYLOAD
    assert (card / "A001_C001.mov").read_bytes() == PAYLOAD
    assert not (card / "backup").exists()


def test_a_sibling_destination_spelled_with_dotdot_passes_the_cli(
        tmp_path: Path):
    from offloader import cli

    card = _card(tmp_path)
    assert cli.main(["offload", "--source", str(card), "--dest",
                     str(card / ".." / "backup"), "--no-probe", "--quiet",
                     "--retries", "1"]) == 0
    assert (tmp_path / "backup" / "A001_C001.mov").read_bytes() == PAYLOAD


@pytest.mark.parametrize("spelling, message", [
    (("card", "..", "card"), "source"),
    (("card", "sub", ".."), "source"),
    (("backup", "..", "card", "inner"), "inside the source"),
])
def test_the_source_spelled_with_dotdot_is_still_refused(
        tmp_path: Path, spelling, message):
    card = _card(tmp_path)
    (card / "sub").mkdir()
    (tmp_path / "backup").mkdir()
    destination = tmp_path.joinpath(*spelling)
    with pytest.raises(engine.UnsafeDestination, match=message):
        engine.run(card, _options(tmp_path, destinations=[destination]))
    assert (card / "A001_C001.mov").read_bytes() == PAYLOAD
    assert _partials_under(card) == []
    assert not (card / "inner").exists()


def test_copy_fanout_refuses_to_write_over_its_own_source(tmp_path: Path):
    """Belt and braces beneath the destination check, since this is the exact
    operation that loses the data."""
    card = _card(tmp_path)
    source = card / "A001_C001.mov"
    with pytest.raises(engine.UnsafeDestination, match="it is the source"):
        engine._copy_fanout(source, [source], "xxh3-64", lambda n: None)
    assert source.read_bytes() == PAYLOAD


def _link_directory(link: Path, target: Path) -> None:
    """A directory junction on Windows, which needs no admin rights, and a
    symlink elsewhere. Skips the test when neither can be made."""
    if WINDOWS:
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                              capture_output=True, text=True)
        if made.returncode != 0:
            pytest.skip(f"could not create a junction: {made.stderr.strip()}")
        return
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"could not create a symlink: {exc}")


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "case-probe"
    probe.write_bytes(b"")
    try:
        return (directory / "CASE-PROBE").exists()
    finally:
        probe.unlink()


def _resolve_as_typed(monkeypatch) -> None:
    """Make path resolution keep the typed case and see through nothing.

    That is what POSIX `realpath` does on a case-insensitive volume
    (`/Volumes/a001` stays `/Volumes/a001` though the folder is `A001`), and
    what every platform's does across a bind mount or a substituted drive.
    It lets the identity checks be proven on a machine whose own resolve
    happens to normalize case.
    """
    monkeypatch.setattr(os.path, "realpath",
                        lambda path, *args, **kwargs: os.path.abspath(path))


def _identity(path: Path) -> tuple[int, int]:
    info = os.stat(path)
    return info.st_dev, info.st_ino


def _partials_under(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.name.endswith(engine.PARTIAL_SUFFIX)]


@pytest.mark.parametrize("relative", ["CARD", "CARD/backup"])
def test_a_case_variant_of_the_source_is_refused_as_a_destination(
        tmp_path: Path, relative):
    """`--source /Volumes/A001 --dest /Volumes/a001` on APFS: resolve kept
    the typed case, so the equality checks passed, each staging file was
    written beside its clip and the existing-file check, finding identical
    content, replaced the clip with its own copy. Everything read Verified
    and nothing existed off the card.

    Runs wherever the temporary filesystem is case-insensitive. On Windows it
    passed before the identity checks too, since `resolve` there returns the
    on-disk case and `WindowsPath` compares case-insensitively; the test
    below proves the identity check itself on any platform."""
    card = _card(tmp_path)
    if not _case_insensitive(tmp_path):
        pytest.skip("the temporary filesystem is case-sensitive")
    clip = card / "A001_C001.mov"
    before = _identity(clip)

    with pytest.raises(engine.UnsafeDestination, match="source"):
        engine.run(card, _options(tmp_path, destinations=[tmp_path / relative]))

    assert clip.read_bytes() == PAYLOAD
    assert _identity(clip) == before
    assert _partials_under(card) == []


@pytest.mark.parametrize("below", ["", "backup"])
def test_an_alias_of_the_source_that_resolve_cannot_see_is_refused(
        tmp_path: Path, monkeypatch, below):
    """The same failure as the case-variant destination, by the same route:
    a path to the source that `resolve` does not map back to it. Here it is
    a link with resolution made blind to it, as it is to a bind mount or a
    substituted drive, which reproduces the bug on a case-insensitive Windows
    machine too."""
    card = _card(tmp_path)
    clip = card / "A001_C001.mov"
    before = _identity(clip)
    _link_directory(tmp_path / "alias", card)
    destination = tmp_path / "alias" / below if below else tmp_path / "alias"
    _resolve_as_typed(monkeypatch)

    with pytest.raises(engine.UnsafeDestination, match="source"):
        engine.run(card, _options(tmp_path, destinations=[destination]))

    monkeypatch.undo()
    assert clip.read_bytes() == PAYLOAD
    assert _identity(clip) == before
    assert _partials_under(card) == []


def test_two_destinations_that_are_one_folder_by_identity_are_refused(
        tmp_path: Path, monkeypatch):
    """A bind mount or a substituted drive is one folder under two paths that
    no resolve can see through. Both copies would be one file."""
    card = _card(tmp_path)
    dest = tmp_path / "dest"
    dest.mkdir()
    _link_directory(tmp_path / "alias", dest)
    _resolve_as_typed(monkeypatch)
    with pytest.raises(engine.UnsafeDestination, match="same directory"):
        engine.assert_safe_destinations(card, [dest, tmp_path / "alias"])
    # Not yet existing below a shared folder: judged by that folder.
    with pytest.raises(engine.UnsafeDestination, match="same directory"):
        engine.assert_safe_destinations(
            card, [dest / "A001", tmp_path / "alias" / "A001"])


def test_two_destinations_that_are_one_folder_through_a_link_are_refused(
        tmp_path: Path):
    card = _card(tmp_path)
    dest = tmp_path / "dest"
    dest.mkdir()
    _link_directory(tmp_path / "alias", dest)
    with pytest.raises(engine.UnsafeDestination, match="same directory"):
        engine.run(card, _options(tmp_path, destinations=[dest, tmp_path / "alias"]))
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("verification", list(VerificationMode))
@pytest.mark.parametrize("skip_existing", [False, True])
def test_a_destination_folder_linked_into_the_source_is_never_written(
        tmp_path: Path, verification, skip_existing):
    """The destination root is fine, but `dst/Clips` is a junction (or
    symlink) to `src/Clips`. The staging file was written inside the source
    folder and then replaced the clip it was a copy of."""
    card = tmp_path / "card"
    (card / "Clips").mkdir(parents=True)
    clip = card / "Clips" / "A001_C001.mov"
    clip.write_bytes(PAYLOAD)
    before = _identity(clip)
    dest = tmp_path / "dest"
    dest.mkdir()
    _link_directory(dest / "Clips", card / "Clips")

    job = engine.run(card, _options(tmp_path, verification=verification,
                                    skip_existing=skip_existing))

    assert clip.read_bytes() == PAYLOAD
    assert _identity(clip) == before
    assert _partials_under(card) == []
    assert job.final_status == "Failed"
    (entry,) = job.files
    assert entry.status is FileStatus.FAILED
    assert "source" in entry.destinations[0].error


def test_copy_fanout_refuses_a_staging_file_promoted_over_its_source(
        tmp_path: Path, monkeypatch):
    """The last line of defence compared only the staging path with the
    source, by resolved path. The final name is what promotion replaces, and
    a resolve that keeps the typed case misses the alias altogether."""
    card = _card(tmp_path)
    if not _case_insensitive(tmp_path):
        pytest.skip("the temporary filesystem is case-sensitive")
    source = card / "A001_C001.mov"
    staging = tmp_path / "CARD" / ("A001_C001.mov" + engine.PARTIAL_SUFFIX)
    _resolve_as_typed(monkeypatch)
    with pytest.raises(engine.UnsafeDestination, match="it is the source"):
        engine._copy_fanout(source, [staging], "xxh3-64", lambda n: None)
    monkeypatch.undo()
    assert not staging.exists()
    assert source.read_bytes() == PAYLOAD


def test_the_source_is_never_opened_for_writing(tmp_path: Path, monkeypatch):
    """Nothing in the pipeline may open a file under the source root in any
    mode that can modify it."""
    card = _card(tmp_path)
    real_open = builtins.open
    violations: list[str] = []

    def watching_open(path, mode="r", *args, **kwargs):
        text = str(mode)
        if any(flag in text for flag in ("w", "a", "+", "x")):
            try:
                if Path(path).resolve().is_relative_to(card.resolve()):
                    violations.append(f"{path} opened {mode!r}")
            except (OSError, ValueError):
                pass
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", watching_open)
    engine.run(card, _options(tmp_path))
    assert violations == []


# ---------------------------------------------------------- the destination


def test_a_failed_copy_leaves_the_previous_good_copy_alone(tmp_path: Path,
                                                           monkeypatch):
    """REGRESSION. The destination was opened with "wb" up front, so a copy
    that failed afterwards had already truncated the good archive copy it was
    meant to replace."""
    card = _card(tmp_path)
    archive = tmp_path / "dest"
    archive.mkdir()
    previous = archive / "A001_C001.mov"
    previous.write_bytes(b"PREVIOUS GOOD OFFLOAD " * 3000)
    expected = previous.read_bytes()

    real_open = builtins.open

    class FailingRead:
        def __init__(self, handle):
            self._handle = handle

        def read(self, _size=-1):
            raise OSError("The device is not ready")

        def close(self):
            self._handle.close()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    def flaky_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        # Scoped to the card. Patching every binary read is too broad: on macOS
        # `sysinfo.collect()` reaches `platform.mac_ver()`, which reads a system
        # plist, and the failure surfaced there instead of in the copy.
        if "r" in str(mode) and "b" in str(mode):
            try:
                if Path(path).resolve().is_relative_to(card.resolve()):
                    return FailingRead(handle)
            except (OSError, ValueError):
                pass
        return handle

    monkeypatch.setattr(builtins, "open", flaky_open)
    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert job.final_status == "Failed"
    assert previous.read_bytes() == expected


def test_a_failed_verification_leaves_the_previous_good_copy_alone(
    tmp_path: Path, monkeypatch
):
    card = _card(tmp_path)
    archive = tmp_path / "dest"
    archive.mkdir()
    previous = archive / "A001_C001.mov"
    previous.write_bytes(b"PREVIOUS GOOD OFFLOAD " * 3000)
    expected = previous.read_bytes()

    monkeypatch.setattr(engine, "hash_file", lambda *a, **k: "0" * 16)
    job = engine.run(card, _options(tmp_path))

    assert job.final_status == "Failed"
    assert previous.read_bytes() == expected


def test_no_partial_files_survive_a_failure(tmp_path: Path, monkeypatch):
    card = _card(tmp_path)
    monkeypatch.setattr(engine, "hash_file", lambda *a, **k: "0" * 16)
    engine.run(card, _options(tmp_path))

    leftovers = list((tmp_path / "dest").rglob(f"*{engine.PARTIAL_SUFFIX}"))
    assert leftovers == []


def test_no_partial_files_survive_a_cancel(tmp_path: Path):
    card = tmp_path / "card"
    card.mkdir()
    for index in range(8):
        (card / f"clip{index:02d}.mov").write_bytes(b"\0" * 400_000)

    control = engine.JobControl()
    seen: set[str] = set()

    def progress(event: engine.ProgressEvent) -> None:
        seen.add(event.file_name)
        if len(seen) == 3:
            control.cancel()

    engine.run(card, _options(tmp_path), progress, control)
    assert list((tmp_path / "dest").rglob(f"*{engine.PARTIAL_SUFFIX}")) == []


def test_an_interrupted_copy_never_leaves_a_plausible_filename(tmp_path: Path):
    """A partial that looks like finished media is the most dangerous artefact
    an offload tool can produce: it survives the eye, and it survives a
    size-only check on the next run.

    The invariant is not "the file is absent" — a cancel can arrive after the
    last byte was already read, and a file that genuinely completed is fine to
    keep. It is that anything bearing the real name is *whole*.
    """
    card = tmp_path / "card"
    card.mkdir()
    payload = b"\0" * (engine.CHUNK_SIZE * 6)
    (card / "big.mov").write_bytes(payload)

    control = engine.JobControl()

    def progress(event: engine.ProgressEvent) -> None:
        if event.job_bytes_done > engine.CHUNK_SIZE:
            control.cancel()

    engine.run(card, _options(tmp_path), progress, control)

    landed = tmp_path / "dest" / "big.mov"
    if landed.exists():
        assert landed.read_bytes() == payload, "a truncated file took the real name"
    assert list((tmp_path / "dest").rglob(f"*{engine.PARTIAL_SUFFIX}")) == []


def test_a_completed_file_is_byte_identical_and_verified(tmp_path: Path):
    card = _card(tmp_path)
    job = engine.run(card, _options(tmp_path))

    copied = tmp_path / "dest" / "A001_C001.mov"
    assert copied.read_bytes() == PAYLOAD
    assert job.files[0].status is FileStatus.VERIFIED
    assert job.final_status == "Verified"


# ------------------------------------------------------------- the verdict


def test_verification_evicts_the_page_cache_before_reading_back(tmp_path: Path,
                                                                monkeypatch):
    """Reading a file back straight after writing it usually reads it out of
    the page cache, which compares memory with memory. The read-back must be
    preceded by an eviction."""
    card = _card(tmp_path)
    evicted: list[Path] = []
    monkeypatch.setattr(engine.integrity, "evict_from_cache",
                        lambda path: evicted.append(Path(path)) or True)

    engine.run(card, _options(tmp_path))
    assert evicted, "full verification did not evict before reading back"
    assert all(p.name.endswith(engine.PARTIAL_SUFFIX) for p in evicted)


def test_source_only_mode_does_not_claim_a_disk_read(tmp_path: Path, monkeypatch):
    card = _card(tmp_path)
    evicted: list[Path] = []
    monkeypatch.setattr(engine.integrity, "evict_from_cache",
                        lambda path: evicted.append(Path(path)) or True)

    engine.run(card, _options(tmp_path, verification=VerificationMode.SOURCE_ONLY))
    assert evicted == []


def test_a_failed_eviction_is_reported_not_hidden(tmp_path: Path, monkeypatch):
    """If the cache could not be dropped, the verification may have been served
    from memory. Say so rather than quietly claim a stronger guarantee."""
    card = _card(tmp_path)
    monkeypatch.setattr(engine.integrity, "evict_from_cache", lambda path: False)

    job = engine.run(card, _options(tmp_path))
    assert any("page cache" in warning for warning in job.warnings)


def test_empty_files_are_flagged(tmp_path: Path):
    """An empty clip hashes and verifies perfectly. It is still a lost take."""
    card = tmp_path / "card"
    card.mkdir()
    (card / "A001_C001.mov").write_bytes(b"")
    (card / "A001_C002.mov").write_bytes(PAYLOAD)

    job = engine.run(card, _options(tmp_path))
    assert any("A001_C001.mov" in warning and "empty" in warning
               for warning in job.warnings)
    # Other warnings may be present (a platform without a cache-eviction call
    # says so once); none of them should be about the non-empty clip.
    assert not any("A001_C002.mov" in warning for warning in job.warnings)


def test_eviction_is_best_effort_and_never_raises(tmp_path: Path):
    target = tmp_path / "x.bin"
    target.write_bytes(b"data")
    assert integrity.evict_from_cache(target) in (True, False)
    # A path that does not exist must not blow up the offload.
    assert integrity.evict_from_cache(tmp_path / "missing.bin") is False


def test_eviction_does_not_damage_the_file(tmp_path: Path):
    target = tmp_path / "x.bin"
    target.write_bytes(PAYLOAD)
    integrity.evict_from_cache(target)
    assert target.read_bytes() == PAYLOAD


# ------------------------------------------------------------ reading twice


class _AlternatingReader:
    """A source that returns different bytes on alternate opens.

    Simulates the fault nothing else here can catch: a read that returns wrong
    bytes and reports no error at all. The checksum is computed from whatever
    came back, so the destination faithfully matches a corrupted source and
    verifies clean at every level.
    """

    def __init__(self, handle, opens: dict):
        self._handle = handle
        opens["n"] += 1
        self._lie = opens["n"] % 2 == 0

    def read(self, size=-1):
        data = self._handle.read(size)
        return bytes(len(data)) if self._lie else data

    def seek(self, offset, whence=0):
        return self._handle.seek(offset, whence)

    def close(self):
        self._handle.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._handle.close()


def _patch_alternating_source(monkeypatch, card: Path, opens: dict) -> None:
    real_open = builtins.open

    def fake_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        try:
            inside = Path(path).resolve().is_relative_to(card.resolve())
        except (OSError, ValueError):
            inside = False
        if inside and "r" in str(mode) and "b" in str(mode):
            return _AlternatingReader(handle, opens)
        return handle

    monkeypatch.setattr(builtins, "open", fake_open)


def test_paranoid_catches_a_source_that_does_not_read_the_same_twice(
    tmp_path: Path, monkeypatch
):
    """The gap --paranoid exists to close. Every layer below agrees the copy is
    perfect, because every layer is comparing against the same bad read."""
    card = _card(tmp_path)
    _patch_alternating_source(monkeypatch, card, {"n": 0})
    job = engine.run(card, _options(tmp_path, paranoid=True, retry=_fast()))
    monkeypatch.undo()

    assert job.final_status == "Failed"
    assert not (tmp_path / "dest" / "A001_C001.mov").exists()


def test_without_paranoid_the_same_source_verifies_clean(tmp_path: Path,
                                                         monkeypatch):
    """The point of the test above: this is what happens today. A copy that
    matches its source's checksum exactly, of bytes that were never on the
    card. Only reading twice can tell."""
    card = _card(tmp_path)
    _patch_alternating_source(monkeypatch, card, {"n": 0})
    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert job.final_status == "Verified"


def test_paranoid_leaves_nothing_behind_when_it_fails(tmp_path: Path,
                                                      monkeypatch):
    card = _card(tmp_path)
    _patch_alternating_source(monkeypatch, card, {"n": 0})
    engine.run(card, _options(tmp_path, paranoid=True, retry=_fast()))
    monkeypatch.undo()

    assert list((tmp_path / "dest").rglob(f"*{engine.PARTIAL_SUFFIX}")) == []


def test_a_sound_source_passes_paranoid_and_says_so(tmp_path: Path):
    card = _card(tmp_path)
    job = engine.run(card, _options(tmp_path, paranoid=True))

    assert job.final_status == "Verified"
    assert job.paranoid
    assert (tmp_path / "dest" / "A001_C001.mov").read_bytes() == PAYLOAD


def test_paranoid_is_off_by_default_and_reads_the_source_once(tmp_path: Path,
                                                              monkeypatch):
    """It costs a second full pass over the card, which is only worth paying
    deliberately."""
    card = _card(tmp_path)
    reads: list[Path] = []
    real_open = builtins.open

    def counting_open(path, mode="r", *args, **kwargs):
        if "r" in str(mode) and "b" in str(mode):
            try:
                if Path(path).resolve().is_relative_to(card.resolve()):
                    reads.append(Path(path))
            except (OSError, ValueError):
                pass
        return real_open(path, mode, *args, **kwargs)

    assert engine.OffloadOptions(destinations=[tmp_path / "d"]).paranoid is False

    monkeypatch.setattr(builtins, "open", counting_open)
    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert job.final_status == "Verified"
    assert len(reads) == 1, f"the source was opened for reading {len(reads)} times"


def test_paranoid_says_so_when_it_could_not_drop_the_cache(tmp_path: Path,
                                                           monkeypatch):
    """A second read served out of memory compares the first read against
    itself. That is worth nothing, and claiming otherwise is the failure mode
    this whole file exists to prevent."""
    card = _card(tmp_path)
    monkeypatch.setattr(integrity, "evict_from_cache", lambda _p: False)
    job = engine.run(card, _options(tmp_path, paranoid=True))

    assert any("second read" in w and "memory" in w for w in job.warnings), \
        job.warnings


# ------------------------------------------------------------ staging names


def _tree(root: Path, files: dict[str, bytes]) -> Path:
    for relative, data in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


@pytest.mark.parametrize("preserve_structure", [True, False],
                         ids=["structure", "flat"])
@pytest.mark.parametrize("leftover", [
    "B/x.mov.offloader-partial",
    "B/x.mov.OFFLOADER-Partial",
    # Scanned before the clip, so the old code promoted it first and the
    # clip's staging file, when flattened, then truncated it.
    "0/x.mov.offloader-partial",
])
def test_a_leftover_staging_file_on_the_card_is_reported_not_copied(
        tmp_path: Path, capsys, preserve_structure, leftover):
    """A shuttle drive re-offloaded after an interrupted run holds a staging
    file. It used to be copied like any other file and given a final name
    that a later file's staging name could equal, to be truncated or deleted
    after it had been reported Verified."""
    from offloader import cli

    card = _tree(tmp_path / "card", {"A/x.mov": PAYLOAD,
                                     leftover: b"half of somebody's clip"})
    dest = tmp_path / "dest"
    job = engine.run(card, _options(tmp_path,
                                    preserve_structure=preserve_structure))

    assert job.final_status == "Verified"
    assert [entry.relative.as_posix() for entry in job.files] == ["A/x.mov"]
    assert _partials_under(dest) == []
    target = dest / ("A/x.mov" if preserve_structure else "x.mov")
    assert target.read_bytes() == PAYLOAD
    named = Path(leftover).name
    assert any(named in w and "not copied" in w for w in job.warnings), job.warnings
    rows = [Path(row.path).name for row in job.manifest_rows(0)]
    assert rows == ["x.mov"]
    # Every caller of scan sees the same list, the app's duplicate-card
    # fingerprint among them.
    assert engine.scan(card) == [entry.source for entry in job.files]
    assert (card / leftover).read_bytes() == b"half of somebody's clip"

    # And the CLI says so.
    assert cli.main(["offload", "--source", str(card), "--dest",
                     str(tmp_path / "dest2"), "--no-probe", "--quiet",
                     "--retries", "1"]) == 0
    assert named in capsys.readouterr().err


def test_scan_reports_staging_files_it_leaves_out(tmp_path: Path):
    card = _tree(tmp_path / "card", {"x.mov": b"1", "y.MOV.Offloader-Partial": b"2"})
    staging: list[Path] = []
    # Excludes do not bring them back: the rule is not a preference.
    assert engine.scan(card, (), staging=staging) == [card / "x.mov"]
    assert staging == [card / "y.MOV.Offloader-Partial"]


@pytest.mark.parametrize("source_name, relative", [
    ("z.mov", "z.mov.offloader-partial"),
    ("y.mov.offloader-partial", "y.mov"),
    ("y.mov.offloader-partial", "y.mov.offloader-partial"),
])
def test_a_selected_file_with_a_reserved_name_fails_instead_of_vanishing(
        tmp_path: Path, source_name, relative):
    """An explicitly selected file is never dropped silently. One whose source
    or requested output name is a staging name fails at every destination, the
    rest of the selection is copied, and the job cannot read Verified."""
    from offloader import cli

    lib = _tree(tmp_path / "lib", {"x.mov": PAYLOAD, source_name: b"zed"})
    dests = [tmp_path / "dest", tmp_path / "dest2"]
    selection = [
        engine.SelectedFile(lib / "x.mov", Path("x.mov"), lib),
        engine.SelectedFile(lib / source_name, Path(relative), lib),
    ]
    job = engine.run(lib, _options(tmp_path, selection=selection,
                                   destinations=dests))

    assert job.final_status not in ("Verified", "Copied")
    good, refused = job.files
    assert good.status is FileStatus.VERIFIED
    for dest in dests:
        assert (dest / "x.mov").read_bytes() == PAYLOAD
    assert refused.status is FileStatus.FAILED
    assert [d.status for d in refused.destinations] == [FileStatus.FAILED] * 2
    assert all("reserved" in d.error for d in refused.destinations)
    for dest in dests:
        assert sorted(p.name for p in dest.rglob("*") if p.is_file()) == ["x.mov"]
    # Listed in the manifest like any other failed file.
    rows = job.manifest_rows(0)
    assert [Path(r.path).name for r in rows
            if Path(r.path).name == Path(relative).name]
    assert cli.exit_code(job) == cli.EXIT_FAILED


def test_a_rerun_clears_the_staging_file_a_killed_run_left(tmp_path: Path):
    """A run killed mid-copy leaves `<name>.offloader-partial` behind. The
    rerun stages over it and promotes, so the leftover is gone and nothing
    with the suffix stays at the destination. This is safe only because no
    source file with the suffix is ever copied, so nothing real can be there."""
    card = _tree(tmp_path / "card", {"Clips/x.mov": PAYLOAD})
    dest = _tree(tmp_path / "dest",
                 {"Clips/x.mov.offloader-partial": b"half a clip"})

    job = engine.run(card, _options(tmp_path))

    assert job.final_status == "Verified"
    assert (dest / "Clips" / "x.mov").read_bytes() == PAYLOAD
    assert _partials_under(dest) == []


# ---------------------------------------------------------------- job names


HOSTILE_NAMES = ["../../X", "..\\..\\X", "a/b", "a:b", "X.", " X ", "..", "a\\b"]


def _files_under(root: Path) -> set[Path]:
    return {path for path in root.rglob("*") if path.is_file()}


def _assert_reports_only_inside(tmp_path: Path, card: Path, dest: Path,
                                before: set[Path]) -> list[Path]:
    """Every file written lands in `dest`; returns the manifests there."""
    written = _files_under(tmp_path) - before
    outside = [p for p in written if not p.is_relative_to(dest)]
    assert outside == []
    assert not any(p.is_relative_to(card) for p in written)
    manifests = sorted(dest.glob("*_Reports*/JobReport.mhl"))
    assert len(manifests) == 1, sorted(written)
    return manifests


@pytest.mark.parametrize("name", HOSTILE_NAMES)
def test_a_job_name_never_writes_reports_outside_the_destination(
        tmp_path: Path, name):
    """`--name "..\\..\\X"` became `..\\..\\X_Reports`, joined onto each
    destination, and the reports went two folders above it; `a:b` failed on
    Windows. The engine now makes every job name one plain folder name."""
    from offloader.reports import paperwork

    base = tmp_path / "deep" / "er"
    card = base / "card"
    card.mkdir(parents=True)
    (card / "A001_C001.mov").write_bytes(PAYLOAD)
    dest = base / "dest"
    before = _files_under(tmp_path)

    job = engine.run(card, _options(tmp_path, destinations=[dest], job_name=name))
    paperwork.write_reports(job, ["mhl", "csv", "html"])

    assert job.report_failures == []
    assert job.final_status == "Verified"
    manifests = _assert_reports_only_inside(tmp_path, card, dest, before)
    assert manifests[0].parent.parent == dest
    assert manifests[0].parent.name == f"{job.name}_Reports"
    assert any(repr(name) in w and repr(job.name) in w for w in job.warnings), \
        job.warnings


@pytest.mark.parametrize("name", HOSTILE_NAMES)
def test_the_cli_name_never_writes_reports_outside_the_destination(
        tmp_path: Path, capsys, name):
    from offloader import cli

    base = tmp_path / "deep" / "er"
    card = base / "card"
    card.mkdir(parents=True)
    (card / "A001_C001.mov").write_bytes(PAYLOAD)
    dest = base / "dest"
    before = _files_under(tmp_path)

    code = cli.main(["offload", "--source", str(card), "--dest", str(dest),
                     "--name", name, "--report", "mhl,csv,html", "--no-probe",
                     "--quiet", "--retries", "1"])

    assert code == 0, capsys.readouterr().err
    (manifest,) = _assert_reports_only_inside(tmp_path, card, dest, before)
    assert cli.main(["verify", str(manifest), "--quiet"]) == 0


def test_a_plain_job_name_is_used_as_given_without_a_warning(tmp_path: Path):
    card = _card(tmp_path)
    job = engine.run(card, _options(tmp_path, job_name="Shoot [Day 1]"))
    assert job.name == "Shoot [Day 1]"
    # Not `== []`: a platform that cannot evict the page cache (macOS) adds
    # its own warning to every fully verified job.
    assert not any("job name" in warning for warning in job.warnings), \
        job.warnings


def test_a_hostile_volume_label_becomes_one_folder_name(monkeypatch):
    """A card offloaded from its root is named by its volume label, which is
    metadata off a removable device and nobody typed."""
    monkeypatch.setattr(engine.volumes, "volume_label",
                        lambda path: "..\\..\\EVIL:label/x.")
    root = Path(Path.cwd().anchor)
    assert root.name == ""
    for use_stem in (True, False):
        name, warning = engine._job_name(None, root, use_stem=use_stem)
        assert warning is None
        assert not any(c in name for c in '\\/:'), name
        assert name not in (".", "..") and not name.endswith((".", " "))
        assert Path(name).name == name


# ------------------------------------------------------- the reports folder


def test_the_reports_folder_skips_a_copied_folder_differing_in_composition(
        tmp_path: Path):
    """Chosen by `os.path.normcase`, which folds case on Windows only and
    composition nowhere. `Cafe\u0301_Reports` copied off a card and a job
    named `Caf\u00e9` are one folder on APFS, which normalizes, so the new
    reports would land in the copied folder."""
    card = _tree(tmp_path / "card", {
        "Clips/C001.mov": PAYLOAD,
        "Cafe\u0301_Reports/JobReport.mhl": b"<hashlist>the shuttle's</hashlist>",
    })
    job = engine.run(card, _options(tmp_path, job_name="Caf\u00e9"))
    assert job.report_dir_name == "Caf\u00e9_Reports-2"
    assert any("Caf\u00e9_Reports-2" in w for w in job.warnings), job.warnings


def test_the_reports_folder_skips_a_copied_folder_differing_in_case_on_posix(
        tmp_path: Path, monkeypatch):
    """On POSIX `normcase` is a no-op, so a copied `a001_Reports/` and a job
    named `A001` shared one folder on APFS. Simulated here by giving
    `normcase` its POSIX behaviour."""
    card = tmp_path / "card"
    files = [card / "a001_Reports" / "JobReport.mhl", card / "Clips" / "C001.mov"]
    monkeypatch.setattr(os.path, "normcase", lambda path: os.fspath(path))
    chosen = engine.choose_report_folder("A001", files, card, [tmp_path / "dest"],
                                         preserve_structure=True)
    assert chosen == "A001_Reports-2"


# ------------------------------------------------------ nothing to compare


@pytest.mark.parametrize("mode", [VerificationMode.FULL,
                                  VerificationMode.SOURCE_ONLY])
def test_a_job_with_no_checksum_is_never_reported_as_verified(
        tmp_path: Path, mode: VerificationMode):
    """REGRESSION. `--hash none --verify full` compared an empty digest with an
    empty digest, fell back to the file size, and printed "Verified"."""
    card = _card(tmp_path)
    job = engine.run(card, _options(tmp_path, algorithm="none", verification=mode))

    assert job.copy_status == "Copied"
    assert job.verification is VerificationMode.NONE
    statuses = {d.status for f in job.files for d in f.destinations}
    assert statuses == {FileStatus.COPIED}
    assert any("nothing was verified" in w for w in job.warnings), job.warnings


def test_a_second_read_with_no_checksum_is_not_claimed(tmp_path: Path):
    """`--paranoid` compares two digests of the source. With no algorithm both
    are empty, so the pass would cost a full read and prove nothing."""
    card = _card(tmp_path)
    job = engine.run(card, _options(tmp_path, algorithm="none", paranoid=True,
                                    verification=VerificationMode.NONE))

    assert job.paranoid is False
    assert any("nothing was verified" in w for w in job.warnings), job.warnings


def test_an_unverified_copy_that_asks_for_nothing_gets_no_warning(tmp_path: Path):
    card = _card(tmp_path)
    job = engine.run(card, _options(tmp_path, algorithm="none",
                                    verification=VerificationMode.NONE))

    assert job.copy_status == "Copied"
    assert job.warnings == []


# ------------------------------------------------------- read-only clips


def _set_read_only(path: Path, read_only: bool = True) -> None:
    os.chmod(path, stat.S_IREAD if read_only else stat.S_IREAD | stat.S_IWRITE)


def test_a_read_only_clip_can_be_offloaded_twice(tmp_path: Path):
    """REGRESSION, Windows. A camera marks a protected clip read-only. The
    attribute was mirrored onto the copy, so the next offload of the same card
    could not replace it, failed the file, and could not delete its own
    staging file either."""
    card = _card(tmp_path)
    clip = card / "A001_C001.mov"
    _set_read_only(clip)
    try:
        first = engine.run(card, _options(tmp_path))
        second = engine.run(card, _options(tmp_path))
    finally:
        _set_read_only(clip, False)

    assert first.copy_status == "Verified"
    assert second.copy_status == "Verified", [
        d.error for f in second.files for d in f.destinations]
    assert _partials_under(tmp_path / "dest") == []


def test_a_read_only_copy_with_the_same_content_is_replaced(tmp_path: Path):
    """Copies made before the fix above are read-only on disk already."""
    card = _card(tmp_path)
    first = engine.run(card, _options(tmp_path))
    copy = first.files[0].destinations[0].path
    _set_read_only(copy)

    second = engine.run(card, _options(tmp_path))

    assert second.copy_status == "Verified", [
        d.error for f in second.files for d in f.destinations]
    assert copy.read_bytes() == PAYLOAD
    assert _partials_under(tmp_path / "dest") == []


@pytest.mark.skipif(not WINDOWS, reason="POSIX replaces a read-only file freely")
def test_a_read_only_copy_with_other_content_is_not_forced(tmp_path: Path):
    """The attribute is only cleared for a copy already known to be identical.
    `replace_existing` skips that comparison, so a read-only file it meets may
    be one somebody protected on purpose: the copy fails and the file stays."""
    card = _card(tmp_path)
    first = engine.run(card, _options(tmp_path))
    copy = first.files[0].destinations[0].path
    copy.write_bytes(b"AN EARLIER CARD " * 100)
    _set_read_only(copy)
    try:
        second = engine.run(card, _options(tmp_path, replace_existing=True))
        kept = copy.read_bytes()
    finally:
        _set_read_only(copy, False)

    assert second.copy_status == "Failed"
    assert kept == b"AN EARLIER CARD " * 100
    assert _partials_under(tmp_path / "dest") == []


def test_a_read_only_identical_copy_is_replaced_when_replacing_is_allowed(
        tmp_path: Path):
    """`replace_existing` skips the comparison, so the engine did not know the
    read-only copy was identical and failed it. It now finds out."""
    card = _card(tmp_path)
    first = engine.run(card, _options(tmp_path))
    copy = first.files[0].destinations[0].path
    _set_read_only(copy)
    try:
        second = engine.run(card, _options(tmp_path, replace_existing=True))
    finally:
        _set_read_only(copy, False)

    assert second.copy_status == "Verified", [
        d.error for f in second.files for d in f.destinations]
    assert copy.read_bytes() == PAYLOAD


def test_a_promotion_that_still_fails_puts_the_read_only_attribute_back(
        tmp_path: Path, monkeypatch):
    """The copy may be open in another program. Clearing its protection and
    then failing anyway must not leave it unprotected."""
    card = _card(tmp_path)
    first = engine.run(card, _options(tmp_path))
    copy = first.files[0].destinations[0].path
    _set_read_only(copy)
    real_replace = engine.longpath.replace

    def in_use(source, target):
        if Path(target) == copy:
            raise PermissionError(5, "Access is denied")
        real_replace(source, target)

    monkeypatch.setattr(engine.longpath, "replace", in_use)
    try:
        second = engine.run(card, _options(tmp_path))
        still_read_only = not copy.stat().st_mode & stat.S_IWRITE
    finally:
        _set_read_only(copy, False)

    assert second.copy_status == "Failed"
    assert still_read_only
    assert copy.read_bytes() == PAYLOAD
    assert _partials_under(tmp_path / "dest") == []


def test_a_read_only_leftover_staging_file_does_not_block_the_next_run(
        tmp_path: Path):
    """A run that died after mirroring a read-only clip's metadata left a
    read-only staging file, and the next run could not open it for writing."""
    card = _card(tmp_path)
    first = engine.run(card, _options(tmp_path))
    copy = first.files[0].destinations[0].path
    copy.unlink()
    leftover = copy.with_name(copy.name + engine.PARTIAL_SUFFIX)
    leftover.write_bytes(b"half a clip")
    _set_read_only(leftover)

    second = engine.run(card, _options(tmp_path))

    assert second.copy_status == "Verified", [
        d.error for f in second.files for d in f.destinations]
    assert copy.read_bytes() == PAYLOAD
    assert _partials_under(tmp_path / "dest") == []


def test_discard_removes_a_read_only_staging_file(tmp_path: Path):
    partial = tmp_path / ("A001_C001.mov" + engine.PARTIAL_SUFFIX)
    partial.write_bytes(b"half a clip")
    _set_read_only(partial)

    engine._discard([partial])

    assert not partial.exists()
