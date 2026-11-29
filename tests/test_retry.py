"""Retrying transient read failures.

A marginal card or reader usually fails intermittently long before it fails for
good. Retrying buys the take back; retrying the *wrong* errors buys nothing and
hides the fault, so most of these tests are about the discrimination rather than
the retrying.
"""

from __future__ import annotations

import builtins
import errno
import threading
import time
from pathlib import Path

import pytest

from offloader import engine, retry
from offloader.models import VerificationMode


def _os_error(code: int, *, winerror: int | None = None) -> OSError:
    exc = OSError(code, "simulated")
    if winerror is not None:
        exc.winerror = winerror
    return exc


# ------------------------------------------------------------- what to retry


@pytest.mark.parametrize("code", [errno.EIO, errno.EBUSY, errno.EAGAIN,
                                  errno.ETIMEDOUT, errno.ENODEV])
def test_transient_errno_is_retried(code: int):
    assert retry.is_transient(_os_error(code))


@pytest.mark.parametrize("code", [errno.ENOENT, errno.ENOSPC, errno.EROFS,
                                  errno.EISDIR, errno.ENAMETOOLONG])
def test_permanent_errno_is_not_retried(code: int):
    """Retrying a missing file or a full disk wastes time and buries the real
    problem in a delay."""
    assert not retry.is_transient(_os_error(code))


@pytest.mark.parametrize("winerror,expected", [
    (21, True),      # device not ready
    (23, True),      # CRC — the marginal-media signature
    (32, True),      # sharing violation, usually antivirus
    (1117, True),    # I/O device error
    (5, False),      # access denied
    (112, False),    # disk full
])
def test_windows_error_codes(winerror: int, expected: bool):
    assert retry.is_transient(_os_error(errno.EIO, winerror=winerror)) is expected


@pytest.mark.parametrize("winerror", [53, 54, 58, 59, 64, 71, 1231, 1232, 1450])
def test_dropped_network_session_is_retried(winerror: int):
    """A source on an SMB share over a VPN loses its session mid-copy and the
    handle with it. 59 (ERROR_UNEXP_NET_ERR) is the one Explorer reports as
    0x8007003B before abandoning the whole transfer; the engine reopens and
    resumes from the last delivered chunk instead."""
    assert retry.is_transient(_os_error(errno.EIO, winerror=winerror))


@pytest.mark.parametrize("code", [errno.ECONNRESET, errno.ENETRESET,
                                  errno.EHOSTUNREACH, errno.ENOTCONN,
                                  errno.EPIPE, errno.ESTALE])
def test_posix_network_mount_errors_are_retried(code: int):
    """The same drop seen through a POSIX mount, where there is no winerror to
    short-circuit on."""
    assert retry.is_transient(_os_error(code))


def test_a_windows_error_code_decides_over_the_mapped_errno():
    """Python maps a winerror onto whichever errno it thinks fits, and for a
    dropped session that mapping can land on something in the permanent set.
    The winerror is the specific fact and has to win, or the errno silently
    vetoes a code that was deliberately added."""
    dropped = _os_error(errno.ENOENT, winerror=59)
    assert retry.is_transient(dropped)


def test_a_permanent_windows_code_is_not_rescued_by_a_transient_errno():
    """The precedence has to cut both ways, or it is not precedence — it is
    just a second chance for anything with the right errno."""
    denied = _os_error(errno.EIO, winerror=5)
    assert not retry.is_transient(denied)


def test_an_unknown_windows_code_is_not_retried():
    """The default is to fail. A code nobody has reasoned about is not given
    the benefit of the doubt, because the cost of guessing wrong is a delay
    that hides the real fault."""
    assert not retry.is_transient(_os_error(errno.EIO, winerror=999999))


def test_exhausted_wrapping_a_network_drop_is_not_retried_again():
    """A chunk-level loop raises Exhausted once it has spent its attempts.
    Retrying it at a coarser level would repeat the same attempts against the
    same dead session and re-read everything that already succeeded."""
    spent = retry.Exhausted("read failed at offset 0 after 3 attempts")
    spent.winerror = 59
    assert not retry.is_transient(spent)


def test_non_os_errors_are_never_retried():
    assert not retry.is_transient(ValueError("nope"))
    assert not retry.is_transient(KeyboardInterrupt())


# ------------------------------------------------------------- the retry loop


def test_a_transient_failure_is_retried_and_succeeds():
    attempts = {"n": 0}

    def flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise _os_error(errno.EIO)
        return "ok"

    result, used = retry.call(flaky, retry.RetryPolicy(attempts=3, delay=0),
                              sleep=lambda _s: None)
    assert result == "ok"
    assert used == 3


def test_a_permanent_failure_raises_on_the_first_attempt():
    attempts = {"n": 0}

    def missing():
        attempts["n"] += 1
        raise _os_error(errno.ENOENT)

    with pytest.raises(OSError):
        retry.call(missing, retry.RetryPolicy(attempts=5, delay=0),
                   sleep=lambda _s: None)
    assert attempts["n"] == 1, "a permanent error must not be retried"


def test_exhausting_the_attempts_raises_the_last_error():
    def always():
        raise _os_error(errno.EIO)

    with pytest.raises(OSError) as caught:
        retry.call(always, retry.RetryPolicy(attempts=3, delay=0),
                   sleep=lambda _s: None)
    assert caught.value.errno == errno.EIO


def test_before_retry_runs_between_attempts():
    """The caller clears partial state here; a retry restarts the read."""
    order: list[str] = []
    attempts = {"n": 0}

    def flaky():
        attempts["n"] += 1
        order.append(f"try{attempts['n']}")
        if attempts["n"] < 2:
            raise _os_error(errno.EIO)
        return None

    retry.call(flaky, retry.RetryPolicy(attempts=2, delay=0),
               before_retry=lambda: order.append("cleanup"),
               sleep=lambda _s: None)
    assert order == ["try1", "cleanup", "try2"]


def test_delay_backs_off():
    policy = retry.RetryPolicy(attempts=4, delay=2.0, backoff=2.0)
    assert policy.wait_before(1) == 0.0
    assert policy.wait_before(2) == pytest.approx(2.0)
    assert policy.wait_before(3) == pytest.approx(4.0)
    assert policy.wait_before(4) == pytest.approx(8.0)


def test_a_single_attempt_policy_disables_retrying():
    assert not retry.NO_RETRY.enabled
    attempts = {"n": 0}

    def failing():
        attempts["n"] += 1
        raise _os_error(errno.EIO)

    with pytest.raises(OSError):
        retry.call(failing, retry.NO_RETRY, sleep=lambda _s: None)
    assert attempts["n"] == 1


def test_slept_durations_are_reported_to_the_caller():
    seen: list[float] = []
    attempts = {"n": 0}

    def flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise _os_error(errno.EIO)
        return None

    retry.call(flaky, retry.RetryPolicy(attempts=3, delay=1.0, backoff=2.0),
               on_retry=lambda attempt, exc, pause: seen.append(pause),
               sleep=lambda _s: None)
    assert seen == [pytest.approx(1.0), pytest.approx(2.0)]


# ------------------------------------------------------------- in the engine


def _options(tmp_path: Path, **overrides) -> engine.OffloadOptions:
    defaults = dict(
        destinations=[tmp_path / "dest"],
        algorithm="xxh3-64",
        verification=VerificationMode.FULL,
        thumbnail_count=0,
        extra_probe=False,
        retry=retry.RetryPolicy(attempts=3, delay=0),
    )
    defaults.update(overrides)
    return engine.OffloadOptions(**defaults)


class _FlakyReader:
    """A reader that fails its first N reads, then works.

    Stands in for what `open` returns, so it has to carry the parts of a binary
    file the engine actually uses, `seek` and `close` as well as `read`, since
    recovering a bad chunk reopens the source and seeks back to it.
    """

    def __init__(self, handle, failures: dict, limit: int):
        self._handle = handle
        self._failures = failures
        self._limit = limit

    def read(self, size=-1):
        if self._failures["n"] < self._limit:
            self._failures["n"] += 1
            raise _os_error(errno.EIO, winerror=1117)
        return self._handle.read(size)

    def seek(self, offset, whence=0):
        return self._handle.seek(offset, whence)

    def close(self):
        self._handle.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def _patch_source_reads(monkeypatch, card: Path, failures: dict, limit: int):
    real_open = builtins.open

    def flaky_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        try:
            inside = Path(path).resolve().is_relative_to(card.resolve())
        except (OSError, ValueError):
            inside = False
        if inside and "r" in str(mode) and "b" in str(mode):
            return _FlakyReader(handle, failures, limit)
        return handle

    monkeypatch.setattr(builtins, "open", flaky_open)


def test_a_flaky_card_read_recovers(tmp_path: Path, monkeypatch):
    card = tmp_path / "card"
    card.mkdir()
    payload = b"IRREPLACEABLE " * 4000
    (card / "A001_C001.mov").write_bytes(payload)

    _patch_source_reads(monkeypatch, card, {"n": 0}, limit=2)
    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert job.final_status == "Verified"
    assert (tmp_path / "dest" / "A001_C001.mov").read_bytes() == payload


def test_a_recovered_file_is_still_reported(tmp_path: Path, monkeypatch):
    """A card that needs retries today is a card to stop using, so a silent
    recovery would be the wrong outcome."""
    card = tmp_path / "card"
    card.mkdir()
    (card / "A001_C001.mov").write_bytes(b"x" * 5000)

    _patch_source_reads(monkeypatch, card, {"n": 0}, limit=1)
    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert job.final_status == "Verified"
    assert any("attempt 2" in w and "may be failing" in w for w in job.warnings)


def test_retries_leave_no_partial_behind(tmp_path: Path, monkeypatch):
    card = tmp_path / "card"
    card.mkdir()
    (card / "A001_C001.mov").write_bytes(b"x" * 5000)

    _patch_source_reads(monkeypatch, card, {"n": 0}, limit=2)
    engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert list((tmp_path / "dest").rglob(f"*{engine.PARTIAL_SUFFIX}")) == []


def test_progress_is_not_double_counted_across_retries(tmp_path: Path,
                                                       monkeypatch):
    """A failed attempt already reported the bytes it read; counting them twice
    would push the job past 100%."""
    card = tmp_path / "card"
    card.mkdir()
    (card / "A001_C001.mov").write_bytes(b"x" * (engine.CHUNK_SIZE * 2))

    real_open = builtins.open
    state = {"attempt": 0}

    class HalfwayFailure:
        def __init__(self, handle):
            self._handle = handle
            self._chunks = 0

        def read(self, size=-1):
            self._chunks += 1
            if state["attempt"] == 0 and self._chunks == 2:
                state["attempt"] = 1
                raise _os_error(errno.EIO, winerror=1117)
            return self._handle.read(size)

        def seek(self, offset, whence=0):
            return self._handle.seek(offset, whence)

        def close(self):
            self._handle.close()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    def flaky_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        try:
            inside = Path(path).resolve().is_relative_to(card.resolve())
        except (OSError, ValueError):
            inside = False
        if inside and "r" in str(mode) and "b" in str(mode):
            return HalfwayFailure(handle)
        return handle

    monkeypatch.setattr(builtins, "open", flaky_open)
    events: list[engine.ProgressEvent] = []
    job = engine.run(card, _options(tmp_path), events.append)
    monkeypatch.undo()

    assert job.final_status == "Verified"
    assert all(e.job_bytes_done <= e.job_bytes_total for e in events), \
        "progress exceeded the job total after a retry"


def test_a_permanent_error_fails_without_burning_retries(tmp_path: Path,
                                                         monkeypatch):
    card = tmp_path / "card"
    card.mkdir()
    (card / "A001_C001.mov").write_bytes(b"x" * 1000)

    real_open = builtins.open
    attempts = {"n": 0}

    class GoneReader:
        def __init__(self, handle):
            self._handle = handle

        def read(self, size=-1):
            attempts["n"] += 1
            raise _os_error(errno.ENOENT)

        def close(self):
            self._handle.close()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    def gone_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        try:
            inside = Path(path).resolve().is_relative_to(card.resolve())
        except (OSError, ValueError):
            inside = False
        if inside and "r" in str(mode) and "b" in str(mode):
            return GoneReader(handle)
        return handle

    monkeypatch.setattr(builtins, "open", gone_open)
    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert job.final_status == "Failed"
    assert attempts["n"] == 1


def test_retry_is_configurable_from_a_preset(tmp_path: Path):
    from offloader.presets import Preset

    preset = Preset(name="p", destinations=[tmp_path / "d"],
                    retry_attempts=7, retry_wait=0.5)
    options = preset.to_options()
    assert options.retry.attempts == 7
    assert options.retry.delay == pytest.approx(0.5)

    restored = Preset.from_dict(preset.to_dict())
    assert restored.retry_attempts == 7
    assert restored.retry_wait == pytest.approx(0.5)


# --------------------------------------------------------- chunk-level retry


class _BadSector:
    """A reader that fails every read starting at one offset, `times` times.

    Records the offset of every read attempted, across reopens, which is what
    lets a test tell a chunk-level retry from a restart of the whole file: a
    restart reads offset 0 again, a chunk-level retry does not.
    """

    def __init__(self, handle, log: list, failures: dict, offset: int, times: int):
        self._handle = handle
        self._log = log
        self._failures = failures
        self._offset = offset
        self._times = times

    def read(self, size=-1):
        at = self._handle.tell()
        self._log.append(at)
        if at == self._offset and self._failures["n"] < self._times:
            self._failures["n"] += 1
            raise _os_error(errno.EIO, winerror=1117)
        return self._handle.read(size)

    def seek(self, offset, whence=0):
        return self._handle.seek(offset, whence)

    def close(self):
        self._handle.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._handle.close()


def _patch_bad_sector(monkeypatch, card: Path, log: list, failures: dict,
                      offset: int, times: int) -> None:
    real_open = builtins.open

    def flaky_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        try:
            inside = Path(path).resolve().is_relative_to(card.resolve())
        except (OSError, ValueError):
            inside = False
        if inside and "r" in str(mode) and "b" in str(mode):
            return _BadSector(handle, log, failures, offset, times)
        return handle

    monkeypatch.setattr(builtins, "open", flaky_open)


def _chunked_card(tmp_path: Path, chunks: int) -> tuple[Path, bytes]:
    card = tmp_path / "card"
    card.mkdir()
    payload = bytes(range(256)) * (engine.CHUNK_SIZE * chunks // 256)
    (card / "A001_C001.mov").write_bytes(payload)
    return card, payload


def test_a_bad_sector_is_recovered_without_re_reading_the_file(
    tmp_path: Path, monkeypatch
):
    """The point of retrying per chunk. Restarting a 79 GB clip to recover a
    few bytes near the end is most of an hour; re-reading the chunk is a
    moment."""
    monkeypatch.setattr(engine, "CHUNK_SIZE", 4096)
    card, payload = _chunked_card(tmp_path, 3)
    log: list[int] = []
    _patch_bad_sector(monkeypatch, card, log, {"n": 0}, offset=4096, times=1)

    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert job.final_status == "Verified"
    assert (tmp_path / "dest" / "A001_C001.mov").read_bytes() == payload
    assert log.count(0) == 1, f"the file was restarted: {log}"


@pytest.mark.parametrize("reopen_winerror", [1117, 59, 64])
def test_a_reopen_that_fails_spends_an_attempt_not_the_offload(
    tmp_path: Path, monkeypatch, reopen_winerror: int
):
    """REGRESSION. Recovery used to run in `before_retry`, which `retry.call`
    invokes outside the clause that catches OSError. A reopen that failed
    therefore escaped with attempts still unspent, and the handler wrapped it in
    `Exhausted`, closing the whole-file retry as well. A reader that takes a
    moment to come back costs one attempt of the chunk's budget. The 59 and 64
    cases are a network share whose session is still down when the reopen is
    tried: classified transient, so retried inside the chunk's budget."""
    monkeypatch.setattr(engine, "CHUNK_SIZE", 4096)
    card, payload = _chunked_card(tmp_path, 3)
    log: list[int] = []
    failures = {"n": 0}
    reopens = {"n": 0}
    real_open = builtins.open

    def flaky_open(path, mode="r", *args, **kwargs):
        try:
            inside = Path(path).resolve().is_relative_to(card.resolve())
        except (OSError, ValueError):
            inside = False
        if inside and "r" in str(mode) and "b" in str(mode):
            # Keyed off the read having already failed rather than off a count
            # of opens, so nothing else opening the card can shift which one
            # this is. The handle does not come back on the first try.
            if failures["n"] and not reopens["n"]:
                reopens["n"] += 1
                raise _os_error(errno.EIO, winerror=reopen_winerror)
            return _BadSector(real_open(path, mode, *args, **kwargs),
                              log, failures, 4096, 1)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)
    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert reopens["n"] == 1, "the failing reopen never happened"
    assert job.final_status == "Verified"
    assert (tmp_path / "dest" / "A001_C001.mov").read_bytes() == payload
    assert log.count(0) == 1, f"the file was restarted: {log}"
    assert log.count(4096) == 2, \
        f"the chunk did not resume at its own offset: {log}"


def test_a_recovered_chunk_is_reported_with_where_it_was(tmp_path: Path,
                                                         monkeypatch):
    monkeypatch.setattr(engine, "CHUNK_SIZE", 4096)
    card, _payload = _chunked_card(tmp_path, 3)
    _patch_bad_sector(monkeypatch, card, [], {"n": 0}, offset=8192, times=1)

    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert any("byte 8192" in w and "may be failing" in w for w in job.warnings), \
        job.warnings


def test_a_sector_that_never_reads_does_not_restart_the_whole_file(
    tmp_path: Path, monkeypatch
):
    """Once the chunk has had every attempt the policy allows, running the same
    attempts again from byte zero only repeats them against the same fault."""
    monkeypatch.setattr(engine, "CHUNK_SIZE", 4096)
    card, _payload = _chunked_card(tmp_path, 3)
    log: list[int] = []
    _patch_bad_sector(monkeypatch, card, log, {"n": 0}, offset=4096, times=99)

    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert job.final_status == "Failed"
    assert log.count(0) == 1, f"the file was restarted: {log}"
    assert log.count(4096) == 3, f"the chunk got {log.count(4096)} attempts: {log}"


def test_the_failure_still_names_the_offset_that_could_not_be_read(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(engine, "CHUNK_SIZE", 4096)
    card, _payload = _chunked_card(tmp_path, 3)
    _patch_bad_sector(monkeypatch, card, [], {"n": 0}, offset=4096, times=99)

    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert "offset 4096" in job.notes, job.notes


def test_writes_are_still_retried_at_the_whole_file(tmp_path: Path, monkeypatch):
    """A read that fails produced nothing, so it can be resumed. A write that
    fails part-way leaves the destination at a length the copy loop does not
    know, so it starts over."""
    monkeypatch.setattr(engine, "CHUNK_SIZE", 4096)
    card, payload = _chunked_card(tmp_path, 2)
    real_open = builtins.open
    state = {"failed": False}

    class FailingWrite:
        def __init__(self, handle):
            self._handle = handle

        def write(self, data):
            if not state["failed"]:
                state["failed"] = True
                raise _os_error(errno.EIO, winerror=1117)
            return self._handle.write(data)

        def flush(self):
            return self._handle.flush()

        def fileno(self):
            return self._handle.fileno()

        def close(self):
            self._handle.close()

    def flaky_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        if "w" in str(mode) and "b" in str(mode):
            return FailingWrite(handle)
        return handle

    monkeypatch.setattr(builtins, "open", flaky_open)
    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert job.final_status == "Verified"
    assert (tmp_path / "dest" / "A001_C001.mov").read_bytes() == payload


class _FlakySectors:
    """Fails the first read at each of several offsets, then lets it through.

    A card failing over a stretch rather than at one sector, which is the case
    that decides how the recovery is reported.
    """

    def __init__(self, handle, offsets: set[int], seen: set[int]):
        self._handle = handle
        self._offsets = offsets
        self._seen = seen

    def read(self, size=-1):
        at = self._handle.tell()
        if at in self._offsets and at not in self._seen:
            self._seen.add(at)
            raise _os_error(errno.EIO, winerror=1117)
        return self._handle.read(size)

    def seek(self, offset, whence=0):
        return self._handle.seek(offset, whence)

    def close(self):
        self._handle.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._handle.close()


def test_a_run_of_recovered_sectors_is_one_warning_not_one_each(
    tmp_path: Path, monkeypatch
):
    """One warning per 8 MiB is how a dying card buries every other warning in
    the job. The useful fact stops being which byte and becomes how much of the
    file would not read first time."""
    monkeypatch.setattr(engine, "CHUNK_SIZE", 4096)
    card, payload = _chunked_card(tmp_path, 6)
    real_open = builtins.open
    seen: set[int] = set()

    def flaky_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        try:
            inside = Path(path).resolve().is_relative_to(card.resolve())
        except (OSError, ValueError):
            inside = False
        if inside and "r" in str(mode) and "b" in str(mode):
            return _FlakySectors(handle, {4096, 8192, 12288}, seen)
        return handle

    monkeypatch.setattr(builtins, "open", flaky_open)
    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    assert job.final_status == "Verified"
    assert (tmp_path / "dest" / "A001_C001.mov").read_bytes() == payload

    recovered = [w for w in job.warnings if "recovered" in w]
    assert len(recovered) == 1, recovered
    assert "3 failed reads between byte 4096 and byte 12288" in recovered[0]
    assert "may be failing" in recovered[0]


def test_a_single_recovered_sector_is_still_named_exactly(tmp_path: Path,
                                                          monkeypatch):
    """Bounding a range is only worth it when there is a range. One bad sector
    keeps the offset that found it."""
    monkeypatch.setattr(engine, "CHUNK_SIZE", 4096)
    card, _payload = _chunked_card(tmp_path, 3)
    _patch_bad_sector(monkeypatch, card, [], {"n": 0}, offset=8192, times=1)

    job = engine.run(card, _options(tmp_path))
    monkeypatch.undo()

    recovered = [w for w in job.warnings if "recovered" in w]
    assert len(recovered) == 1, recovered
    assert "at byte 8192 on attempt 2" in recovered[0]


def test_each_marginal_chunk_gets_its_own_attempt_budget(tmp_path: Path,
                                                         monkeypatch):
    """The budget is per chunk, not per file. Two chunks that each need a second
    attempt under a two-attempt policy would exhaust a budget the whole file
    shared; per chunk, each gets its own, the way a recovery tool would, and the
    file copies without the whole-file retry ever being reached."""
    monkeypatch.setattr(engine, "CHUNK_SIZE", 4096)
    card, payload = _chunked_card(tmp_path, 3)
    real_open = builtins.open
    seen: set[int] = set()

    def flaky_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        try:
            inside = Path(path).resolve().is_relative_to(card.resolve())
        except (OSError, ValueError):
            inside = False
        if inside and "r" in str(mode) and "b" in str(mode):
            return _FlakySectors(handle, {0, 4096}, seen)
        return handle

    monkeypatch.setattr(builtins, "open", flaky_open)
    job = engine.run(card, _options(
        tmp_path, retry=retry.RetryPolicy(attempts=2, delay=0)))
    monkeypatch.undo()

    assert job.final_status == "Verified"
    assert (tmp_path / "dest" / "A001_C001.mov").read_bytes() == payload
    assert not any("copied on attempt" in w for w in job.warnings), job.warnings
    recovered = [w for w in job.warnings if "recovered" in w]
    assert len(recovered) == 1, recovered
    assert "2 failed reads between byte 0 and byte 4096" in recovered[0]


def test_a_cancel_lands_during_the_backoff_not_after_it(tmp_path: Path,
                                                        monkeypatch):
    """A card failing over a stretch spends most of its time waiting out
    backoffs. A cancel pressed during one has to take effect then, not once the
    wait is over, and must not spend another attempt on the way out."""
    monkeypatch.setattr(engine, "CHUNK_SIZE", 4096)
    card, _payload = _chunked_card(tmp_path, 3)
    log: list[int] = []
    _patch_bad_sector(monkeypatch, card, log, {"n": 0}, offset=4096, times=99)

    control = engine.JobControl()
    timer = threading.Timer(0.3, control.cancel)
    timer.start()
    started = time.monotonic()
    try:
        result = [engine.run(card, _options(
            tmp_path, retry=retry.RetryPolicy(attempts=3, delay=10)),
            control=control)]
    finally:
        timer.cancel()
        monkeypatch.undo()
    elapsed = time.monotonic() - started

    job = result[0]
    assert elapsed < 5, f"the cancel waited out the backoff ({elapsed:.1f}s)"
    assert job.cancelled, "a cancel was turned into something else"
    assert log.count(4096) == 1, f"an attempt was spent after the cancel: {log}"
    assert list((tmp_path / "dest").rglob(f"*{engine.PARTIAL_SUFFIX}")) == []
def _patch_failing_write(monkeypatch, card: Path, after: float) -> None:
    """Make the first write to a destination fail with ENOSPC after `after`
    seconds, so the consumer fails while the reader is mid-backoff."""
    real_open = builtins.open

    class _FailingWriter:
        def __init__(self, handle):
            self._handle = handle

        def write(self, data):
            time.sleep(after)
            raise _os_error(errno.ENOSPC)

        def __getattr__(self, name):
            return getattr(self._handle, name)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self._handle.close()

    def flaky_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        if "w" in str(mode) and "b" in str(mode):
            try:
                inside = Path(path).resolve().is_relative_to(card.resolve())
            except (OSError, ValueError):
                inside = False
            if not inside:
                return _FailingWriter(handle)
        return handle

    monkeypatch.setattr(builtins, "open", flaky_open)


def test_a_consumer_failure_ends_the_reader_backoff_without_more_reads(
    tmp_path: Path, monkeypatch
):
    """When the write side fails while the reader is backing off, the reader
    must stop rather than go on to further reopen-and-read attempts against a
    failing card, and the job must report the write failure promptly."""
    monkeypatch.setattr(engine, "CHUNK_SIZE", 4096)
    card, _payload = _chunked_card(tmp_path, 3)
    log: list[int] = []
    _patch_bad_sector(monkeypatch, card, log, {"n": 0}, offset=4096, times=99)
    _patch_failing_write(monkeypatch, card, after=0.5)

    started = time.monotonic()
    try:
        job = engine.run(card, _options(
            tmp_path, retry=retry.RetryPolicy(attempts=3, delay=10)))
    finally:
        monkeypatch.undo()
    elapsed = time.monotonic() - started

    assert elapsed < 5, f"the job waited out the backoff ({elapsed:.1f}s)"
    assert log.count(4096) == 1, f"the reader went on reading: {log}"
    assert job.final_status != "Verified"
    errors = [d.error or "" for f in job.files for d in f.destinations]
    assert any("Errno 28" in e for e in errors), errors
    assert list((tmp_path / "dest").rglob(f"*{engine.PARTIAL_SUFFIX}")) == []


def test_a_pause_during_the_backoff_does_not_hold_up_a_failing_job(
    tmp_path: Path, monkeypatch
):
    """`checkpoint` blocks on the resume event, which ignores the stop event.
    A job paused mid-backoff whose consumer then fails must still finish."""
    monkeypatch.setattr(engine, "CHUNK_SIZE", 4096)
    card, _payload = _chunked_card(tmp_path, 3)
    log: list[int] = []
    _patch_bad_sector(monkeypatch, card, log, {"n": 0}, offset=4096, times=99)
    _patch_failing_write(monkeypatch, card, after=1.0)

    control = engine.JobControl()
    timer = threading.Timer(0.3, control.pause)
    timer.start()
    result: list = []
    worker = threading.Thread(target=lambda: result.append(engine.run(
        card, _options(tmp_path, retry=retry.RetryPolicy(attempts=3, delay=10)),
        control=control)), daemon=True)
    worker.start()
    worker.join(timeout=15)
    hung = worker.is_alive()
    control.resume()
    control.cancel()
    worker.join(timeout=5)
    timer.cancel()
    monkeypatch.undo()

    assert not hung, "the job stayed paused after the consumer failed"
    assert result[0].final_status != "Verified"
    assert log.count(4096) == 1, f"the reader went on reading: {log}"


# ------------------------------------------------- cancel during a retry wait


def test_cancel_interrupts_a_chunk_level_retry_wait(tmp_path: Path, monkeypatch):
    card = tmp_path / "card"
    card.mkdir()
    (card / "A001_C001.mov").write_bytes(b"IRREPLACEABLE " * 4000)

    _patch_source_reads(monkeypatch, card, {"n": 0}, limit=10**6)
    control = engine.JobControl()
    threading.Timer(0.5, control.cancel).start()

    started = time.monotonic()
    job = engine.run(
        card,
        _options(tmp_path, retry=retry.RetryPolicy(attempts=3, delay=30)),
        None, control)
    elapsed = time.monotonic() - started
    monkeypatch.undo()

    assert elapsed < 10
    assert job.cancelled
    dest = tmp_path / "dest"
    assert not (dest / "A001_C001.mov").exists()
    assert not list(dest.rglob("*.offloader-partial"))


def test_cancel_interrupts_a_whole_file_retry_wait(tmp_path: Path, monkeypatch):
    card = tmp_path / "card"
    card.mkdir()
    (card / "A001_C001.mov").write_bytes(b"IRREPLACEABLE " * 4000)

    def failing_copy(*args, **kwargs):
        raise _os_error(errno.EIO, winerror=1117)

    monkeypatch.setattr(engine, "_copy_fanout", failing_copy)
    control = engine.JobControl()

    def progress(event: engine.ProgressEvent) -> None:
        if event.stage == "retry":
            threading.Timer(0.3, control.cancel).start()

    started = time.monotonic()
    job = engine.run(
        card,
        _options(tmp_path, retry=retry.RetryPolicy(attempts=3, delay=30)),
        progress, control)
    elapsed = time.monotonic() - started

    assert elapsed < 10
    assert job.cancelled
    assert not (tmp_path / "dest" / "A001_C001.mov").exists()


@pytest.mark.parametrize("delay, backoff", [
    (float("inf"), 1.5),
    (1e999, 1.5),
    (2.0, float("inf")),
    (1e300, 1e300),
    (0.0, float("inf")),
])
def test_infinite_waits_are_capped(delay, backoff):
    """`max(0.0, inf)` is inf, so `Infinity` or `1e999` in presets.json (and a
    delay times backoff that overflows to inf) slipped past the cap and
    `time.sleep(inf)` hung the transfer."""
    policy = retry.RetryPolicy(attempts=6, delay=delay, backoff=backoff)
    waits = [policy.wait_before(n) for n in range(1, 7)]
    assert all(0.0 <= w <= retry._MAX_WAIT for w in waits), waits


def test_a_nan_wait_is_treated_as_no_wait():
    policy = retry.RetryPolicy(attempts=3, delay=float("nan"), backoff=float("nan"))
    assert [policy.wait_before(n) for n in (1, 2, 3)] == [0.0, 0.0, 0.0]
