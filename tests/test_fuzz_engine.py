"""Fuzz whole offloads: random cards, existing copies and injected faults.

Every other fuzz target feeds one parser. This one runs `engine.run` end to
end, on a random card, against destinations that may already hold a good
copy, a stale one or a same-size impostor, while a fault plan fails source
reads, destination writes, fsync or promotion, corrupts a staged copy before
it is reread, or cancels the job at an arbitrary progress event.

The oracle is the safety contract in AGENTS.md and docs/data-safety.md,
checked against the bytes on disk rather than against what the job says:

- `run` raises nothing once its pre-flight checks pass, and finishes;
- the source is never changed;
- no `.offloader-partial` survives, and nothing else new appears;
- every final-named file holds either what was there before or exactly the
  source's bytes: never a truncation, never a corrupt staged copy;
- a pre-existing different file survives unless `replace_existing`;
- a destination marked Verified or Copied holds the source's bytes, and one
  marked Skipped at least has its size;
- a "Verified" job had every destination verified, was not cancelled, and
  saw no fault that kept failing;
- no source file is silently missing from the job.

Run longer sweeps with:  pytest --fuzz tests/test_fuzz_engine.py
"""

from __future__ import annotations

import errno
import os
import random
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from fuzz_oracle import scaled
from offloader import engine, longpath, retry
from offloader.models import FileStatus, VerificationMode

CHUNK = 4096
#: Long enough for a slow CI runner, short enough that a deadlock is a finding.
FINISH_WITHIN = 60.0

ENGINE = settings(max_examples=scaled(40), deadline=None,
                  suppress_health_check=[HealthCheck.too_slow,
                                         HealthCheck.data_too_large])


def _error(code: int, winerror: int, message: str) -> OSError:
    """An OSError retry.py classifies the same way on every platform: when
    `winerror` is set it alone decides."""
    exc = OSError(code, message)
    exc.winerror = winerror
    return exc


def transient() -> OSError:
    return _error(errno.EIO, 1117, "simulated I/O device error")


def permanent() -> OSError:
    return _error(errno.ENOSPC, 112, "simulated disk full")


@dataclass
class Fault:
    kind: str           # read | write | fsync | replace | corrupt | cancel
    nth: int            # fires on the nth operation of its kind
    sticky: bool        # and on every one after it
    lasting: bool       # a permanent error rather than a transient one

    def due(self, count: int) -> bool:
        return count == self.nth or (self.sticky and count > self.nth)


@dataclass
class Plan:
    faults: list[Fault]
    counts: dict[str, int] = field(default_factory=dict)
    fired: list[Fault] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def tick(self, kind: str) -> Fault | None:
        """Count one operation of `kind`; the fault due on it, if any."""
        with self.lock:
            count = self.counts[kind] = self.counts.get(kind, 0) + 1
            for fault in self.faults:
                if fault.kind == kind and fault.due(count):
                    self.fired.append(fault)
                    return fault
        return None

    def raise_if_due(self, kind: str) -> None:
        fault = self.tick(kind)
        if fault is not None:
            raise permanent() if fault.lasting else transient()

    @property
    def kept_failing(self) -> bool:
        """A sticky fault fired: retries see it too, so something must fail."""
        return any(fault.sticky and fault.kind != "cancel" for fault in self.fired)


class _Faulty:
    """A file handle whose reads or writes consult the plan first."""

    def __init__(self, handle, plan: Plan, kind: str, fds: set[int]) -> None:
        self._handle, self._plan, self._kind = handle, plan, kind
        if kind == "write":
            fds.add(handle.fileno())

    def read(self, *args):
        self._plan.raise_if_due("read")
        return self._handle.read(*args)

    def write(self, data):
        self._plan.raise_if_due("write")
        return self._handle.write(data)

    def __getattr__(self, name):
        return getattr(self._handle, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._handle.close()
        return False


def _install(mp: pytest.MonkeyPatch, plan: Plan, card: Path, dests: list[Path]) -> None:
    card = card.resolve()
    dests = [d.resolve() for d in dests]
    fds: set[int] = set()
    open_binary, replace = longpath.open_binary, longpath.replace
    evict, fsync = engine.integrity.evict_from_cache, os.fsync

    def under(path, roots) -> bool:
        resolved = Path(os.path.abspath(str(path).removeprefix("\\\\?\\")))
        return any(resolved.is_relative_to(root) for root in roots)

    def faulty_open(path, mode="rb", *args, **kwargs):
        handle = open_binary(path, mode, *args, **kwargs)
        if "r" in mode and under(path, [card]):
            return _Faulty(handle, plan, "read", fds)
        if "w" in mode and under(path, dests):
            return _Faulty(handle, plan, "write", fds)
        return handle

    def faulty_fsync(fd):
        if fd in fds:
            plan.raise_if_due("fsync")
        return fsync(fd)

    def faulty_replace(source, target):
        if under(target, dests):
            plan.raise_if_due("replace")
        return replace(source, target)

    def corrupting_evict(path):
        # The last moment before the verify reread: flipping a byte here is a
        # write that landed wrong, which only a full reread can catch.
        if str(path).endswith(engine.PARTIAL_SUFFIX) and plan.tick("corrupt"):
            data = bytearray(Path(path).read_bytes())
            if data:
                data[len(data) // 2] ^= 0xFF
                Path(path).write_bytes(bytes(data))
        return evict(path)

    mp.setattr(engine, "CHUNK_SIZE", CHUNK)
    mp.setattr(longpath, "open_binary", faulty_open)
    mp.setattr(longpath, "replace", faulty_replace)
    mp.setattr(os, "fsync", faulty_fsync)
    mp.setattr(engine.integrity, "evict_from_cache", corrupting_evict)


# ----------------------------------------------------------------- strategies

names = st.sampled_from(["A001_C001.mov", "A001_C002.mov", "CLIP/B002.braw",
                         "CLIP/B003.braw", "SOUND/T01.wav", "x"])
#: (seed, size): bytes are drawn from a seeded generator, not by Hypothesis,
#: so a 16 KB clip does not cost 16 KB of shrinkable choices.
contents = st.tuples(st.integers(0, 2**32), st.integers(0, 4 * CHUNK + 7))
cards = st.dictionaries(names, contents, min_size=1, max_size=4).filter(
    lambda card: not ("x" in card and any(n.startswith("x/") for n in card)))

#: What a destination already holds at a card file's path.
PRIOR = ["nothing", "same", "different", "same-size", "truncated"]

faults = st.lists(st.builds(
    Fault,
    kind=st.sampled_from(["read", "write", "fsync", "replace", "corrupt", "cancel"]),
    nth=st.integers(1, 8), sticky=st.booleans(), lasting=st.booleans()),
    min_size=1, max_size=3)


def _bytes(seed: int, size: int) -> bytes:
    return random.Random(seed).randbytes(size)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*") if p.is_file()}


# ---------------------------------------------------------------------- target


@ENGINE
@given(card=cards, destinations=st.integers(1, 2), prior=st.data(),
       mode=st.sampled_from(list(VerificationMode)), skip_existing=st.booleans(),
       replace_existing=st.booleans(), plan=faults)
def test_an_offload_under_faults_keeps_the_safety_contract(
        card, destinations, prior, mode, skip_existing, replace_existing, plan):
    if mode is not VerificationMode.FULL:
        # Only a full reread can see a corrupt write; under the other modes it
        # is a documented limit, not a property.
        plan = [f for f in plan if f.kind != "corrupt"]
    plan = Plan(plan)

    with tempfile.TemporaryDirectory() as folder, pytest.MonkeyPatch.context() as mp:
        base = Path(folder)
        source = {name: _bytes(*spec) for name, spec in card.items()}
        for name, data in source.items():
            (base / "card" / name).parent.mkdir(parents=True, exist_ok=True)
            (base / "card" / name).write_bytes(data)

        roots = [base / f"dest{i}" for i in range(destinations)]
        before: list[dict[str, bytes]] = []
        for root in roots:
            root.mkdir()
            for name, data in source.items():
                kind = prior.draw(st.sampled_from(PRIOR), label=f"{root.name}/{name}")
                old = {"same": data, "different": data[::-1] + b"old",
                       "same-size": bytes(len(data)), "truncated": data[: len(data) // 2],
                       }.get(kind)
                if old is not None:
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_bytes(old)
            before.append(_snapshot(root))

        control = engine.JobControl()
        events = 0

        def progress(event) -> None:
            nonlocal events
            events += 1
            if plan.tick("cancel"):
                control.cancel()

        options = engine.OffloadOptions(
            destinations=roots, verification=mode, thumbnail_count=0,
            extra_probe=False, skip_existing=skip_existing,
            replace_existing=replace_existing,
            retry=retry.RetryPolicy(attempts=3, delay=0))
        _install(mp, plan, base / "card", roots)

        outcome: dict = {}

        def offload() -> None:
            try:
                outcome["job"] = engine.run(base / "card", options, progress=progress,
                                            control=control)
            except BaseException as exc:   # noqa: BLE001 - reported below
                outcome["error"] = exc

        worker = threading.Thread(target=offload, daemon=True)
        worker.start()
        worker.join(FINISH_WITHIN)
        mp.undo()

        assert not worker.is_alive(), f"run did not finish; faults fired: {plan.fired}"
        if "error" in outcome:
            raise AssertionError(f"run raised; faults fired: {plan.fired}") \
                from outcome["error"]
        job = outcome["job"]
        # Visible with --hypothesis-show-statistics: proof the plan reaches
        # the engine, rather than every fault landing after the job ended.
        for kind in sorted({fault.kind for fault in plan.fired}) or ["no fault"]:
            event(f"fired: {kind}")
        event(f"verdict: {job.final_status}")
        _assert_contract(job, base, source, roots, before, plan, mode,
                         skip_existing, replace_existing)


def _assert_contract(job, base, source, roots, before, plan, mode,
                     skip_existing, replace_existing) -> None:
    context = f"faults fired: {plan.fired}; verdict {job.final_status!r}"

    assert _snapshot(base / "card") == source, f"the source changed; {context}"

    for root, prior in zip(roots, before, strict=True):
        after = _snapshot(root)
        partials = [name for name in after if name.endswith(engine.PARTIAL_SUFFIX)]
        assert not partials, f"left behind {partials}; {context}"
        strays = set(after) - set(source) - set(prior)
        assert not strays, f"unexpected files {strays}; {context}"
        for name, data in after.items():
            assert data in (prior.get(name), source.get(name)), (
                f"{root.name}/{name} is neither the old file nor the source; {context}")
            old = prior.get(name)
            if old is not None and old != source[name] and not replace_existing:
                assert data == old, f"{root.name}/{name} was replaced; {context}"

    listed = {Path(entry.source).resolve() for entry in job.files}
    listed |= {Path(p).resolve() for p in job.not_attempted}
    missing = [n for n in source if (base / "card" / n).resolve() not in listed]
    assert not missing, f"silently omitted {missing}; {context}"

    statuses = []
    for entry in job.files:
        name = Path(entry.source).resolve().relative_to((base / "card").resolve()).as_posix()
        for destination in entry.destinations:
            statuses.append(destination.status)
            target = Path(destination.path)
            if destination.status in (FileStatus.VERIFIED, FileStatus.COPIED):
                assert target.read_bytes() == source[name], (
                    f"{target} marked {destination.status.value} but differs; {context}")
            elif destination.status is FileStatus.SKIPPED:
                assert skip_existing and target.stat().st_size == len(source[name])

    if job.final_status == "Verified":
        assert mode is not VerificationMode.NONE
        assert statuses and all(s is FileStatus.VERIFIED for s in statuses), context
        assert len(job.files) == len(source), context
        assert not job.cancelled, context
        assert not plan.kept_failing, f"a fault kept failing and the job says Verified; {context}"
