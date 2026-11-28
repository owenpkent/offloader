"""Fuzz targets for the parsers that read what someone else wrote.

`test_fuzz.py` fuzzes filenames and `test_fuzz_edges.py` fuzzes the card. This
module fuzzes the documents offloader reads back: the iXML a recorder put in a
WAV, the ASC MHL a previous offload left behind, the manifest `verify` is
asked to vouch for, and the `file:` URLs in an editor's timeline.

Each target pairs a generator with an oracle from `fuzz_oracle`. For the
manifest readers the oracle is differential: the manifest is written here,
independently of `reports/`, and the reader must report exactly what was
written. For `verify` it is the one property the product exists for: a
report that passed means every file it vouches for hashes, now, to the digest
the manifest recorded, checked against a hash taken here and not by
`hashers`.

Run longer sweeps with:  pytest --fuzz tests/test_fuzz_parsers.py
"""

from __future__ import annotations

import hashlib
import struct
import tempfile
import unicodedata
from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import pytest
import xxhash
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from bwf import ixml_document
from fuzz_oracle import assert_finite, bounded, scaled
from offloader import ascmhl, ixml, timeline, verify
from offloader.models import SoundInfo

QUICK = settings(max_examples=scaled(100), deadline=None,
                 suppress_health_check=[HealthCheck.too_slow])
#: Targets that touch the filesystem per example.
SLOW = settings(max_examples=scaled(40), deadline=None,
                suppress_health_check=[HealthCheck.too_slow])

#: Numbers a recorder should never write and a hand-edited file easily can.
ABSURD_NUMBERS = ["inf", "-inf", "nan", "INF/1", "1e308/1e-308", "0/0", "25/0",
                  "-25/1", "1e-320", "30000/1001", "25", ""]

#: Independent reference hashes: not `offloader.hashers`, so a bug there
#: cannot make the oracle agree with it.
REFERENCE = {
    "md5": lambda data: hashlib.md5(data).hexdigest(),
    "sha256": lambda data: hashlib.sha256(data).hexdigest(),
    "xxh64": lambda data: xxhash.xxh64(data).hexdigest(),
    "xxh3": lambda data: xxhash.xxh3_64(data).hexdigest(),
}
#: The verify module's algorithm key for each tag above.
TAG_KEY = {"md5": "md5", "sha256": "sha256", "xxh64": "xxh64", "xxh3": "xxh3-64"}
KEY_TAG = {key: tag for tag, key in TAG_KEY.items()}

xml_text = st.text(
    st.characters(blacklist_categories=("Cs", "Cc")), max_size=40).map(escape)


# ---------------------------------------------------------------------- iXML


def _check_sound(info: SoundInfo | None) -> None:
    assert info is None or isinstance(info, SoundInfo)
    assert_finite(info, "SoundInfo")
    # `timecode_of` is where a rate becomes arithmetic, so it is part of the
    # parser's contract: whatever was accepted must be usable.
    stamp = bounded(ixml.timecode_of, info, 48000)
    assert stamp is None or isinstance(stamp, str)


@QUICK
@given(text=st.text(max_size=2048))
def test_parse_ixml_on_any_text(text):
    _check_sound(bounded(ixml.parse_ixml, text))


@QUICK
@given(project=xml_text, scene=xml_text, take=xml_text, note=xml_text,
       rate=st.sampled_from(ABSURD_NUMBERS) | xml_text,
       flag=st.sampled_from(["DF", "NDF", "df", ""]) | xml_text,
       sample_rate=st.sampled_from(["48000", "0", "-1", "1e9", "nan"]) | xml_text,
       samples=st.integers(min_value=0, max_value=2**64 - 1),
       names=st.lists(xml_text, max_size=6))
def test_parse_ixml_on_recorder_shaped_documents(project, scene, take, note, rate,
                                                 flag, sample_rate, samples, names):
    document = ixml_document(project=project, scene=scene, take=take, note=note,
                             rate=rate, flag=flag, sample_rate=sample_rate,
                             samples_since_midnight=samples, track_names=names)
    _check_sound(bounded(ixml.parse_ixml, document))


def test_an_infinite_timecode_rate_is_refused():
    """A rate of `inf` used to be accepted, then raise OverflowError in
    `timecode_of`'s `round()`. `probe` swallowed that, but only after it had
    stored the SoundInfo, so the infinite rate still reached the sound report."""
    for rate in ("inf", "INF/1", "1e308/1e-308"):
        info = ixml.parse_ixml(ixml_document(rate=rate))
        assert info is not None and info.timecode_rate is None, rate
        assert ixml.timecode_of(info, 48000) is None


def _riff_chunk(identifier: bytes, payload: bytes, declared: int | None) -> bytes:
    size = len(payload) if declared is None else declared
    return identifier + struct.pack("<I", size) + payload + b"\x00" * (len(payload) & 1)


chunk_ids = st.sampled_from([b"fmt ", b"bext", b"iXML", b"ixml", b"data",
                             b"LIST", b"JUNK"]) | st.binary(min_size=4, max_size=4)
chunks = st.lists(st.tuples(
    chunk_ids,
    st.binary(max_size=700) | st.builds(lambda: ixml_document().encode()),
    st.none() | st.integers(min_value=0, max_value=2**32 - 1),
), max_size=6)


@SLOW
@given(chunks=chunks, form=st.sampled_from([b"WAVE", b"WAVX"]),
       declared=st.none() | st.integers(min_value=0, max_value=2**32 - 1))
def test_read_sound_info_on_hostile_riff(chunks, form, declared):
    body = form + b"".join(_riff_chunk(*chunk) for chunk in chunks)
    size = len(body) if declared is None else declared
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "take.wav"
        path.write_bytes(b"RIFF" + struct.pack("<I", size) + body)
        _check_sound(bounded(ixml.read_sound_info, path))


# -------------------------------------------------------------- ASC MHL read

ASC = ascmhl.NAMESPACE
ACTIONS = [ascmhl.ACTION_ORIGINAL, ascmhl.ACTION_VERIFIED, ascmhl.ACTION_FAILED, None]

#: Names Windows maps to a device whatever the extension.
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{n}" for n in range(10)),
            *(f"LPT{n}" for n in range(10))}

#: One path segment every CI filesystem stores as written: no trailing dot or
#: space (Windows drops them), no reserved device name.
segment = st.from_regex(r"\A[\w-]([\w .-]{0,10}[\w-])?\Z").filter(
    lambda s: s.split(".")[0].strip().upper() not in RESERVED)
relative_names = st.lists(segment, min_size=1, max_size=3).map("/".join)


def _folded(name: str) -> str:
    """The key two names collide on, on a case-insensitive or normalising
    filesystem (NTFS, APFS)."""
    return unicodedata.normalize("NFC", name).casefold()


asc_entries = st.lists(st.tuples(
    relative_names,
    st.lists(st.tuples(st.sampled_from(sorted(REFERENCE)), st.sampled_from(ACTIONS),
                       st.text("0123456789abcdefABCDEF", min_size=1, max_size=32)),
             max_size=3),
), max_size=6, unique_by=lambda entry: entry[0])


def asc_manifest(entries) -> bytes:
    """An ASC MHL hashlist, written by hand rather than by `ascmhl`."""
    hashes = []
    for name, digests in entries:
        inner = [f'<path size="1">{escape(name)}</path>']
        for tag, action, digest in digests:
            attribute = f' action="{action}"' if action else ""
            inner.append(f"<{tag}{attribute}>{digest}</{tag}>")
        hashes.append(f"<hash>{''.join(inner)}</hash>")
    return (f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<hashlist xmlns="{ASC}" version="2.0"><hashes>{"".join(hashes)}'
            f"</hashes></hashlist>").encode()


def expected_hashes(entries) -> dict[str, dict[str, str]]:
    """What the spec says a reader may use: never a hash marked failed."""
    result: dict[str, dict[str, str]] = {}
    for name, digests in entries:
        usable = {tag: digest for tag, action, digest in digests
                  if action != ascmhl.ACTION_FAILED}
        if usable:
            result.setdefault(name.strip(), {}).update(usable)
    return result


@SLOW
@given(entries=asc_entries)
def test_read_manifest_hashes_reports_exactly_what_was_written(entries):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "0001_card.mhl"
        path.write_bytes(asc_manifest(entries))
        assert bounded(ascmhl.read_manifest_hashes, path) == expected_hashes(entries)


#: XML declarations `ET.parse` refuses with something other than ParseError.
BAD_ENCODINGS = ["TF-8", "bogus", "shift_jis", "utf-32"]


def _with_encoding(document: bytes, encoding: str) -> bytes:
    return document.replace(b'encoding="UTF-8"', f'encoding="{encoding}"'.encode(), 1)


@pytest.mark.parametrize("encoding", BAD_ENCODINGS)
def test_a_manifest_with_a_bad_encoding_reads_as_empty(tmp_path, encoding):
    """One damaged byte in the declaration used to raise LookupError out of
    the reader, failing the next ASC MHL generation instead of starting it."""
    path = tmp_path / "0001_card.mhl"
    path.write_bytes(_with_encoding(
        asc_manifest([("a.mov", [("md5", None, "00")])]), encoding))
    assert ascmhl.read_manifest_hashes(path) == {}


@pytest.mark.parametrize("encoding", BAD_ENCODINGS)
def test_verify_reports_a_bad_encoding_as_a_parse_error(tmp_path, encoding):
    manifest = _write_case(tmp_path, {"a.mov": b"x"}, "md5", False, "none", 0)
    manifest.write_bytes(_with_encoding(manifest.read_bytes(), encoding))
    with pytest.raises(ET.ParseError):
        verify.verify_manifest(manifest, bypass_cache=False)


def _mutate(data: bytes, edits) -> bytes:
    buffer = bytearray(data)
    for position, kind, value in edits:
        if not buffer:
            break
        at = position % len(buffer)
        if kind == 0:
            del buffer[at]
        elif kind == 1:
            buffer.insert(at, value)
        else:
            buffer[at] = value
    return bytes(buffer)


edits = st.lists(st.tuples(st.integers(min_value=0), st.integers(0, 2),
                           st.integers(0, 255)), min_size=1, max_size=8)


@SLOW
@given(entries=asc_entries, edits=edits)
def test_read_manifest_hashes_on_damaged_xml(entries, edits):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "0001_card.mhl"
        path.write_bytes(_mutate(asc_manifest(entries), edits))
        result = bounded(ascmhl.read_manifest_hashes, path)
        assert isinstance(result, dict)
        for name, digests in result.items():
            assert isinstance(name, str) and name
            assert digests and all(isinstance(d, str) for d in digests.values())


# -------------------------------------------------------------------- verify

#: What can happen to a tree or its manifest between offload and verify, and
#: whether a correct verifier may still pass it.
MUTATIONS = {
    "none": True,
    "uppercase-digest": True,     # hex compares case-insensitively
    "flip-byte": False,
    "truncate": False,
    "delete": False,
    "drop-digest": False,         # nothing recorded, nothing verified
    "wrong-duplicate": False,     # a second entry for the file disagrees
    "mark-failed": False,         # ASC MHL: a failed hash is not a reference
}

def _plausible_tree(tree: dict[str, bytes]) -> bool:
    folded = [_folded(name) for name in tree]
    if len(set(folded)) != len(folded):
        return False
    # A name may not be both a file and a folder in the same tree.
    return not any(other.startswith(name + "/") for name in folded for other in folded)


trees = st.dictionaries(relative_names, st.binary(min_size=1, max_size=256),
                        min_size=1, max_size=5).filter(_plausible_tree)


def _assert_sound(report: verify.VerifyReport, tag: str) -> None:
    """The property `verify` exists for: a pass is backed by a hash taken now."""
    if not report.passed:
        return
    for verdict in report.verdicts:
        if verdict.superseded_by is not None:
            continue
        assert verdict.path.is_file(), f"passed but {verdict.path} is not there"
        actual = REFERENCE[tag](verdict.path.read_bytes())
        assert verdict.expected is not None
        assert verdict.expected.lower() == actual, f"passed but {verdict.path} differs"


def _write_case(base: Path, tree: dict[str, bytes], tag: str, asc: bool,
                mutation: str, victim: int) -> Path:
    """The tree and a manifest of it, then one mutation."""
    root = base / "card"
    for name, data in tree.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)

    names = sorted(tree)
    target = names[victim % len(names)]
    entries = []
    for name in names:
        digest = REFERENCE[tag](tree[name])
        if name == target and mutation == "uppercase-digest":
            digest = digest.upper()
        recorded = [] if name == target and mutation == "drop-digest" else [digest]
        entries.append((name, len(tree[name]), recorded))
    if mutation == "wrong-duplicate":
        entries.append((target, len(tree[target]), ["0" * len(REFERENCE[tag](b""))]))

    if asc:
        action = ascmhl.ACTION_FAILED if mutation == "mark-failed" else "original"
        body = "".join(
            f'<hash><path size="{size}">{escape(name)}</path>'
            + "".join(f'<{tag} action="{action if name == target else "original"}">'
                      f"{d}</{tag}>" for d in digests)
            + "</hash>" for name, size, digests in entries)
        manifest = root / ascmhl.ASCMHL_DIRNAME / "0001_card_2026-01-01_000000Z.mhl"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(f'<?xml version="1.0" encoding="UTF-8"?><hashlist '
                            f'xmlns="{ASC}" version="2.0"><hashes>{body}</hashes>'
                            "</hashlist>", encoding="utf-8")
    else:
        body = "".join(
            f"<hash><file>{escape(name)}</file><size>{size}</size>"
            + "".join(f"<{tag}>{d}</{tag}>" for d in digests)
            + "</hash>" for name, size, digests in entries)
        manifest = root / "card.mhl"
        manifest.write_text(f'<?xml version="1.0" encoding="UTF-8"?>'
                            f'<hashlist version="1.1">{body}</hashlist>',
                            encoding="utf-8")

    path = root / target
    if mutation == "flip-byte":
        data = bytearray(tree[target])
        data[victim % len(data)] ^= 0xFF
        path.write_bytes(bytes(data))
    elif mutation == "truncate":
        path.write_bytes(tree[target][:-1])
    elif mutation == "delete":
        path.unlink()
    return manifest


@SLOW
@given(tree=trees, tag=st.sampled_from(sorted(REFERENCE)), asc=st.booleans(),
       mutation=st.sampled_from(sorted(MUTATIONS)), victim=st.integers(min_value=0))
def test_verify_passes_exactly_when_it_should(tree, tag, asc, mutation, victim):
    if mutation == "mark-failed" and not asc:
        mutation = "none"   # classic MHL has no action attribute
    with tempfile.TemporaryDirectory() as folder:
        manifest = _write_case(Path(folder), tree, tag, asc, mutation, victim)
        report = verify.verify_manifest(manifest, bypass_cache=False)
        _assert_sound(report, tag)
        assert report.passed is MUTATIONS[mutation], (
            f"{mutation}: passed={report.passed} {report.counts()}")


@SLOW
@given(tree=trees, tag=st.sampled_from(sorted(REFERENCE)), asc=st.booleans(),
       edits=edits)
def test_verify_on_a_damaged_manifest_never_vouches_for_wrong_bytes(tree, tag, asc,
                                                                    edits):
    with tempfile.TemporaryDirectory() as folder:
        manifest = _write_case(Path(folder), tree, tag, asc, "none", 0)
        manifest.write_bytes(_mutate(manifest.read_bytes(), edits))
        # The CLI reports a manifest that will not parse as an error, which
        # is the right answer; anything else must still be a sound verdict.
        report = bounded(verify.verify_manifest, manifest, bypass_cache=False,
                         allowed=(ET.ParseError,), seconds=10)
        if report is not None:
            _assert_sound(report, tag)


# ------------------------------------------------------------------ timeline


@QUICK
@given(url=st.text(max_size=200))
def test_url_to_path_on_any_text(url):
    result = bounded(timeline._url_to_path, url)
    assert result is None or isinstance(result, Path)
    scheme = bounded(timeline._url_scheme, url)
    assert isinstance(scheme, str) and scheme == scheme.lower()


segments = st.lists(st.text(st.characters(whitelist_categories=("L", "N"),
                                          whitelist_characters=" -_.%#&+"),
                            min_size=1, max_size=10).filter(lambda s: s.strip(" .")),
                    min_size=1, max_size=4)


@QUICK
@given(drive=st.sampled_from("CDEZ"), parts=segments,
       form=st.sampled_from(["file:///", "file://localhost/", "FILE:///"]))
def test_windows_file_urls_round_trip(drive, parts, form):
    url = form + quote(f"{drive}:/" + "/".join(parts))
    assert timeline._url_to_path(url) == Path(f"{drive}:/" + "/".join(parts))


@QUICK
@given(parts=segments, form=st.sampled_from(["file://", "file://localhost"]))
def test_posix_file_urls_keep_their_root(parts, form):
    """The leading slash of `/Volumes/...` is the path's root, not noise."""
    url = form + quote("/Volumes/" + "/".join(parts))
    result = timeline._url_to_path(url)
    assert result is not None and result.anchor
    assert result == Path("/Volumes/" + "/".join(parts))
