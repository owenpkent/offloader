"""Write the seed corpus in `tests/fuzz_corpus/<target>/`.

    python tests/make_fuzz_seeds.py

Seeds are generated from the same builders the unit tests use, never
collected from real cards: they are reproducible, small, licence-free and of
known origin. Each is a file named for what it is, replayed through
`fuzz_targets.TARGETS[<target>]` on every test run by `test_fuzz_corpus.py`.

A bug a target finds adds its input here (as `regress-<what>`), beside the
fix and the deterministic regression test. Rerunning this script rewrites
the generated seeds and leaves any other file in the folder alone.
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from bwf import bext_chunk, ixml_document, write_wav  # noqa: E402
from test_fuzz_edges import GOOD_MDHD, atom, braw_file, video_trak  # noqa: E402

CORPUS = HERE / "fuzz_corpus"
#: Small seeds mutate faster; anything larger belongs in a unit-test fixture.
MAX_SEED_BYTES = 8192


def _wav(**options) -> bytes:
    with tempfile.TemporaryDirectory() as folder:
        return write_wav(Path(folder) / "take.wav", frames=16, **options).read_bytes()


def _asc(body: str, encoding: str = "UTF-8") -> bytes:
    return (f'<?xml version="1.0" encoding="{encoding}"?>'
            '<hashlist xmlns="urn:ASC:MHL:v2.0" version="2.0">'
            "<creatorinfo><creationdate>2026-01-01T00:00:00Z</creationdate>"
            f"</creatorinfo><hashes>{body}</hashes></hashlist>").encode()


ONE_HASH = ('<hash><path size="3">A001/clip.braw</path>'
            '<xxh64 action="original">0123456789abcdef</xxh64></hash>')

SEEDS: dict[str, dict[str, bytes]] = {
    "braw": {
        "video-trak.braw": braw_file(video_trak(GOOD_MDHD, struct.pack(">II", 1, 1) * 2)),
        "no-video.braw": braw_file(atom(b"trak", atom(b"mdia", atom(b"hdlr", bytes(12))))),
        "moov-only.braw": atom(b"moov", b""),
        "regress-64bit-size-lie.braw": atom(b"ftyp", b"braw")
        + struct.pack(">I", 1) + b"moov" + struct.pack(">Q", 2 ** 40),
    },
    "riff": {
        "bwf-ixml-bext.wav": _wav(ixml=ixml_document(), bext=bext_chunk()),
        "bwf-ixml-first.wav": _wav(ixml=ixml_document(), ixml_first=True),
        "bext-only.wav": _wav(bext=bext_chunk()),
        "lying-chunk-size.wav": b"RIFF" + struct.pack("<I", 40) + b"WAVE"
        + b"iXML" + struct.pack("<I", 0xFFFFFFF0) + b"<BWFXML/>",
        "regress-infinite-rate.wav": _wav(ixml=ixml_document(rate="inf")),
    },
    "ixml": {
        "recorder.xml": ixml_document().encode(),
        "doctype-entity.xml": b'<!DOCTYPE x [<!ENTITY a "aaaa">]><BWFXML>&a;</BWFXML>',
        "regress-infinite-rate.xml": ixml_document(rate="inf").encode(),
        "regress-overflowing-ratio.xml": ixml_document(rate="1e308/1e-308").encode(),
    },
    "ascmhl": {
        "one-hash.mhl": _asc(ONE_HASH),
        "failed-hash.mhl": _asc(ONE_HASH.replace("original", "failed")),
        "regress-encoding-tf8.mhl": _asc(ONE_HASH, "TF-8"),
        "regress-encoding-shift-jis.mhl": _asc(ONE_HASH, "shift_jis"),
    },
    "state-json": {
        "history.json": json.dumps([{
            "fingerprint": "abc", "job_name": "A001", "source": "E:/",
            "destinations": ["F:/A001"], "file_count": 12, "total_bytes": 3_000_000,
            "status": "Verified", "finished": "2026-08-22T10:00:00"}]).encode(),
        "not-utf8.json": b'["\xff\xfe"]',
        "regress-deep-nesting.json": b"[" * 3000,
    },
    "history": {
        "one-record.json": json.dumps([{
            "fingerprint": "abc", "job_name": "A001", "destinations": ["F:/A001"],
            "file_count": 12, "status": "Verified"}]).encode(),
        "bare-object.json": b'{"fingerprint": "abc"}',
        "destinations-string.json": b'[{"fingerprint": "abc", "destinations": "F:/A001"}]',
        "regress-deep-nesting.json": b"[" * 3000,
        "regress-overflowing-count.json": b'[{"fingerprint": "card-a", "file_count": 1e400}]',
    },
    "control": {
        "run": b"run\n",
        "pause-crlf": b"pause\r\n",
        "cancel-upper": b"CANCEL",
        "cancel-with-bom": b"\xef\xbb\xbfcancel",
        "cancel-pending": b"cancel pending upload",
        "not-utf8": b"\xffcancel",
        "clip-bytes": bytes(range(256)) * 2,
    },
}


def main() -> None:
    for target, seeds in SEEDS.items():
        folder = CORPUS / target
        folder.mkdir(parents=True, exist_ok=True)
        for name, data in seeds.items():
            assert len(data) <= MAX_SEED_BYTES, f"{target}/{name} is {len(data)} bytes"
            (folder / name).write_bytes(data)
    print(f"wrote {sum(map(len, SEEDS.values()))} seeds under {CORPUS}")


if __name__ == "__main__":
    main()
