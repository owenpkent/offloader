"""Byte-level fuzz targets: one function per input surface, `bytes -> None`.

Each target writes the bytes where the surface reads them, calls it under the
shared oracle and asserts what a correct reader must return. A violation is
an AssertionError, or whatever exception escaped the documented set.

The same functions serve three callers, so a property is stated once:

- the Hypothesis tests, which generate the bytes;
- `test_fuzz_corpus.py`, which replays every committed seed in
  `tests/fuzz_corpus/<target>/` on every test run;
- a coverage-guided fuzzer, should one be added, which only needs a
  `bytes -> None` callable and the corpus folder.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Callable
from pathlib import Path

from fuzz_oracle import assert_finite, bounded
from offloader import ascmhl, braw, config, engine, history, ixml
from offloader.models import SoundInfo

#: What `braw.read_info` may raise: its caller catches OSError, nothing else.
BRAW_MAY_RAISE = (OSError,)


def _written(data: bytes, name: str):
    """A temporary folder holding `data` at `name`; use as a context manager."""
    folder = tempfile.TemporaryDirectory()
    (Path(folder.name) / name).write_bytes(data)
    return folder, Path(folder.name) / name


def check_sound(info: SoundInfo | None) -> None:
    assert info is None or isinstance(info, SoundInfo)
    assert_finite(info, "SoundInfo")
    # `timecode_of` is where a rate becomes arithmetic, so it is part of the
    # parser's contract: whatever was accepted must be usable.
    stamp = bounded(ixml.timecode_of, info, 48000)
    assert stamp is None or isinstance(stamp, str)


def braw_file(data: bytes) -> None:
    folder, path = _written(data, "clip.braw")
    with folder:
        assert_finite(bounded(braw.read_info, path, allowed=BRAW_MAY_RAISE), "BrawInfo")


def riff(data: bytes) -> None:
    folder, path = _written(data, "take.wav")
    with folder:
        check_sound(bounded(ixml.read_sound_info, path))


def ixml_text(data: bytes) -> None:
    check_sound(bounded(ixml.parse_ixml, data.decode("utf-8", "replace")))


def ascmhl_manifest(data: bytes) -> None:
    folder, path = _written(data, "0001_card.mhl")
    with folder:
        result = bounded(ascmhl.read_manifest_hashes, path)
        assert isinstance(result, dict)
        for name, digests in result.items():
            assert isinstance(name, str) and name
            assert digests and all(isinstance(d, str) for d in digests.values())


_DEFAULT = object()


def state_json(data: bytes) -> None:
    """`read_json` returns exactly what the file holds, or the default."""
    folder, path = _written(data, "state.json")
    with folder:
        result = bounded(config.read_json, path, _DEFAULT)
        try:
            expected = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            assert result is _DEFAULT
        else:
            assert json.dumps(result) == json.dumps(expected)


def history_file(data: bytes) -> None:
    """A damaged field costs that field, never the record: the record's
    fingerprint is the duplicate-card warning for that card."""
    folder, path = _written(data, "history.json")
    with folder:
        loaded = bounded(history.History, path)
        assert loaded is not None
        for entry in loaded.entries:
            assert isinstance(entry.file_count, int)
            assert isinstance(entry.total_bytes, int)
            assert all(isinstance(d, str) for d in entry.destinations)
            assert isinstance(entry.describe(), str)
        try:
            records = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            records = []
        identified = [r["fingerprint"] for r in records if isinstance(r, dict)
                      and isinstance(r.get("fingerprint"), str)] if isinstance(records, list) else []
        kept = [entry.fingerprint for entry in loaded.entries]
        assert all(fingerprint in kept for fingerprint in identified), (identified, kept)


def control_word(data: bytes) -> str | None:
    """What a control file means, decided independently of `FileControl.read`."""
    try:
        word = data.decode("utf-8").replace("\r\n", "\n").strip().lower()
    except UnicodeDecodeError:
        return None
    return word if word in engine.FileControl.STATES else None


def control_file(data: bytes) -> None:
    """`read` means a whole word or no opinion; `claim` replaces an empty file
    or a control word and leaves anything else byte for byte."""
    folder, path = _written(data, "offload.control")
    with folder:
        control = engine.FileControl(path, poll=0.05)
        assert bounded(control.read) == control_word(data)

        try:
            text = data.decode("utf-8").strip().lower()
        except UnicodeDecodeError:
            text = None
        replaceable = (len(data) <= engine.FileControl.MAX_BYTES and text is not None
                       and (not text or text in engine.FileControl.STATES))
        try:
            control.claim()
        except engine.UnsafeControlFile:
            assert not replaceable, f"refused a replaceable control file {data!r}"
            assert path.read_bytes() == data, "a refused claim changed the file"
        else:
            assert replaceable, f"claim overwrote {data!r}"
            assert path.read_bytes() == b"run\n"


TARGETS: dict[str, Callable[[bytes], None]] = {
    "braw": braw_file,
    "riff": riff,
    "ixml": ixml_text,
    "ascmhl": ascmhl_manifest,
    "state-json": state_json,
    "history": history_file,
    "control": control_file,
}
