"""Fuzz targets for the files offloader keeps between runs.

The state file, the history and the CLI's control file are all hand-editable,
all written by something other than this process at some point, and all read
at moments when failing would stop an offload: at startup, before a job, and
once per chunk during one. The contract for each is the same. Damaged
content may be ignored; it may not raise, may not be guessed at, and may not
cost the user something that was intact.

Run longer sweeps with:  pytest --fuzz tests/test_fuzz_state.py
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from fuzz_oracle import bounded, scaled
from offloader import config, engine, history

FILES = settings(max_examples=scaled(100), deadline=None,
                 suppress_health_check=[HealthCheck.too_slow])

#: Any JSON value, including the NaN and Infinity Python's json writes.
json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=20),
    lambda inner: st.lists(inner, max_size=4)
    | st.dictionaries(st.text(max_size=12), inner, max_size=4),
    max_leaves=20)


def _scratch(data: bytes, name: str = "state.json") -> tuple[tempfile.TemporaryDirectory, Path]:
    folder = tempfile.TemporaryDirectory()
    path = Path(folder.name) / name
    path.write_bytes(data)
    return folder, path


# ------------------------------------------------------------------ read_json


SENTINEL = object()


@FILES
@given(data=st.binary(max_size=512)
       | json_values.map(lambda v: json.dumps(v).encode())
       | st.builds(lambda depth, bracket: bracket * depth,
                   st.integers(1, 200_000), st.sampled_from([b"[", b'{"a":'])))
def test_read_json_returns_the_value_or_the_default(data):
    folder, path = _scratch(data)
    with folder:
        result = bounded(config.read_json, path, SENTINEL)
        try:
            expected = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            expected = SENTINEL
        if expected is SENTINEL:
            assert result is SENTINEL
        else:
            assert json.dumps(result) == json.dumps(expected)


@pytest.mark.parametrize("opening", ["[", '{"a":'])
def test_deeply_nested_state_falls_back_to_the_default(tmp_path, opening):
    """Deep nesting raised RecursionError, which is neither OSError nor
    ValueError, out of `read_json`, so a damaged history.json stopped the
    History from being built at all."""
    path = tmp_path / "history.json"
    path.write_text(opening * 100_000, encoding="utf-8")
    assert config.read_json(path, []) == []
    assert history.History(path).entries == []


# -------------------------------------------------------------------- history


records = st.lists(
    st.dictionaries(
        st.sampled_from(["fingerprint", "job_name", "source", "destinations",
                         "file_count", "total_bytes", "status", "finished"]),
        json_values, max_size=8)
    | json_values,
    max_size=6)


@FILES
@given(records=records)
def test_history_keeps_every_record_it_can_identify(records):
    """A damaged field costs that field, never the record: the record's
    fingerprint is the duplicate-card warning for that card."""
    folder, path = _scratch(json.dumps(records).encode())
    with folder:
        loaded = bounded(history.History, path)
        assert loaded is not None
        for entry in loaded.entries:
            assert isinstance(entry.file_count, int)
            assert isinstance(entry.total_bytes, int)
            assert all(isinstance(d, str) for d in entry.destinations)
            assert isinstance(entry.describe(), str)
            assert entry.finished_at is None or entry.finished_at.year > 0
        identified = [r["fingerprint"] for r in records
                      if isinstance(r, dict) and isinstance(r.get("fingerprint"), str)]
        kept = [e.fingerprint for e in loaded.entries]
        assert all(fingerprint in kept for fingerprint in identified), (identified, kept)


@pytest.mark.parametrize("count", ["1e400", "-1e400"])
def test_an_overflowing_count_costs_the_count_not_the_record(tmp_path, count):
    """`int(inf)` raises OverflowError, which `count()` did not catch, so the
    whole record was dropped along with its fingerprint."""
    path = tmp_path / "history.json"
    path.write_text(f'[{{"fingerprint": "card-a", "file_count": {count}}}]',
                    encoding="utf-8")
    entries = history.History(path).entries
    assert [e.fingerprint for e in entries] == ["card-a"]
    assert entries[0].file_count == 0


# --------------------------------------------------------------- control file


def _word(data: bytes) -> str | None:
    """What the control file means, decided independently of `read`."""
    try:
        word = data.decode("utf-8").replace("\r\n", "\n").strip().lower()
    except UnicodeDecodeError:
        return None
    return word if word in engine.FileControl.STATES else None


control_bytes = (
    st.binary(max_size=80)
    | st.builds(lambda pad, word, tail: (pad + word + tail).encode(),
                st.sampled_from(["", " ", "\n", "﻿", "\t"]),
                st.sampled_from(["run", "pause", "cancel", "CANCEL", "Pause",
                                 "cancel pending", "cancel\x00", "can cel"]),
                st.sampled_from(["", "\n", "\r\n", " ", "\x00", "!"])))


@FILES
@given(data=control_bytes)
def test_control_read_means_a_word_or_no_opinion(data):
    folder, path = _scratch(data, "offload.control")
    with folder:
        control = engine.FileControl(path, poll=0.05)
        assert bounded(control.read) == _word(data)


@FILES
@given(writes=st.lists(control_bytes, min_size=1, max_size=8))
def test_a_damaged_control_file_never_changes_the_job(writes):
    """Only a whole control word moves the job. A cancel is final: a `pause`
    written after it may show as the file's state, but the next checkpoint
    still ends the job rather than holding it."""
    folder, path = _scratch(b"run\n", "offload.control")
    with folder:
        ticks = iter(range(1, 1000))
        control = engine.FileControl(path, poll=0.05, clock=lambda: next(ticks))
        state, cancelled = engine.FileControl.RUN, False
        for data in writes:
            path.write_bytes(data)
            control.sync()
            word = _word(data)
            if word is not None:
                state = word
                cancelled = cancelled or word == engine.FileControl.CANCEL
            assert control.state == state
            assert control.cancelled is cancelled
            if cancelled:
                with pytest.raises(engine.JobCancelled):
                    control.checkpoint()
            else:
                assert control.paused is (state == engine.FileControl.PAUSE)


@FILES
@given(existing=control_bytes | st.binary(min_size=65, max_size=200))
def test_claim_never_overwrites_what_is_not_a_control_file(existing):
    """The control path comes from a command line and a typo can name a clip.
    Claiming may replace an empty file or a control word, and nothing else."""
    folder, path = _scratch(existing, "offload.control")
    with folder:
        control = engine.FileControl(path, poll=0.05)
        try:
            text = existing.decode("utf-8").strip().lower()
        except UnicodeDecodeError:
            text = None
        replaceable = (len(existing) <= engine.FileControl.MAX_BYTES
                       and text is not None
                       and (not text or text in engine.FileControl.STATES))
        if replaceable:
            control.claim()
            assert path.read_bytes() == b"run\n"
        else:
            with pytest.raises(engine.UnsafeControlFile):
                control.claim()
            assert path.read_bytes() == existing
