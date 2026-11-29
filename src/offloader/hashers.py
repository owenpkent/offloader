"""Checksum algorithms.

The engine streams bytes through these once, so every algorithm is exposed as
an incremental hasher rather than a whole-file function.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import xxhash


class Hasher(Protocol):
    def update(self, data: bytes) -> None: ...
    def hexdigest(self) -> str: ...


@dataclass(frozen=True)
class Algorithm:
    key: str
    #: Name as it appears in the report header, e.g. "XXHash3-64".
    label: str
    factory: Callable[[], Hasher] | None
    #: MHL/ASC-MHL element name, or None if the format has no slot for it.
    mhl_tag: str | None = None
    #: Whether two digests differing only in case are different digests. True
    #: for C4, whose base58 alphabet uses case to carry information. False for
    #: every hex format, where another tool's uppercase output describes the
    #: very same bytes.
    case_sensitive: bool = False
    #: What choosing this costs, shown wherever the algorithm is picked. The
    #: ratios are single-thread throughput against XXHash3-64, measured with
    #: 8 MiB blocks; exact numbers vary by CPU, the ordering does not. They
    #: matter because the engine hashes every byte once per stream, source
    #: plus each destination, on the copy path, so a slow hash is a ceiling
    #: on copy speed, not an afterthought.
    speed: str = ""

    def new(self) -> Hasher | None:
        return self.factory() if self.factory else None

    def digests_match(self, left: str, right: str) -> bool:
        """Compare two digests of this algorithm."""
        if self.case_sensitive:
            return left == right
        return left.casefold() == right.casefold()

    @property
    def picker_label(self) -> str:
        """Label with the cost attached, e.g. "MD5, ~40x slower"."""
        return f"{self.label} ({self.speed})" if self.speed else self.label


#: Base58 alphabet used by C4 (SMPTE ST 2114) — no 0, O, I or l.
_C4_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


class C4Hasher:
    """C4 ID: a SHA-512 digest in base58, prefixed "c4", always 90 characters.

    Required by ASC MHL, which identifies each manifest in its chain file by the
    C4 of the manifest's bytes.
    """

    def __init__(self) -> None:
        self._sha = hashlib.sha512()

    def update(self, data: bytes) -> None:
        self._sha.update(data)

    def hexdigest(self) -> str:
        value = int.from_bytes(self._sha.digest(), "big")
        encoded = ""
        while value:
            value, remainder = divmod(value, 58)
            encoded = _C4_ALPHABET[remainder] + encoded
        return "c4" + encoded.rjust(88, _C4_ALPHABET[0])


def c4_of_bytes(data: bytes) -> str:
    hasher = C4Hasher()
    hasher.update(data)
    return hasher.hexdigest()


class _NullHasher:
    def update(self, data: bytes) -> None:  # noqa: D102
        pass

    def hexdigest(self) -> str:  # noqa: D102
        return ""


ALGORITHMS: dict[str, Algorithm] = {
    "xxh3-64": Algorithm("xxh3-64", "XXHash3-64", xxhash.xxh3_64, "xxh3",
                         speed="fastest"),
    "xxh3-128": Algorithm("xxh3-128", "XXHash3-128", xxhash.xxh3_128, "xxh3-128",
                          speed="fastest"),
    "xxh64": Algorithm("xxh64", "XXHash-64", xxhash.xxh64, "xxh64",
                       speed="fast"),
    "xxh64be": Algorithm("xxh64be", "XXHash-64BE", xxhash.xxh64, "xxh64be",
                         speed="fast"),
    "md5": Algorithm("md5", "MD5", hashlib.md5, "md5",
                     speed="~40x slower, legacy compatibility only"),
    "sha1": Algorithm("sha1", "SHA-1", hashlib.sha1, "sha1",
                      speed="~14x slower"),
    "sha256": Algorithm("sha256", "SHA-256", hashlib.sha256, "sha256",
                        speed="~15x slower, tamper-evident"),
    "c4": Algorithm("c4", "C4", C4Hasher, "c4", case_sensitive=True,
                    speed="~40x slower, tamper-evident"),
    "none": Algorithm("none", "None", None, None,
                      speed="no checksum, nothing verified"),
}

DEFAULT_ALGORITHM = "xxh3-64"


def get_algorithm(key: str) -> Algorithm:
    try:
        return ALGORITHMS[key.lower()]
    except KeyError:
        raise ValueError(
            f"unknown checksum algorithm {key!r}; choose from {', '.join(ALGORITHMS)}"
        ) from None


def new_hasher(key: str) -> Hasher:
    """An incremental hasher, or a no-op one when checksums are disabled."""
    return get_algorithm(key).new() or _NullHasher()


def hash_file(path: Path, key: str, chunk_size: int = 8 << 20,
              on_bytes: Callable[[int], None] | None = None, *,
              checkpoint: Callable[[], None] | None = None) -> str:
    """Hash a file off disk. Used by full verification to re-read a
    destination, and by the `report` and `verify` commands to reconstruct or
    re-check checksums without copying.

    `on_bytes`, if given, is called with the running byte count after each
    chunk, so a caller can show progress inside one very large file.

    `checkpoint`, when given, is called before every chunk read. The engine
    passes `JobControl.checkpoint` so a long reread blocks on pause and raises
    on cancel; whatever it raises propagates and the file is left unhashed.
    This module stays independent of the engine."""
    from .longpath import open_binary

    if chunk_size <= 0:
        # read(0) returns b'' immediately, so the sentinel iteration below
        # would stop before the first byte and hand back the digest of an
        # empty file for a file that is not empty.
        raise ValueError(f"chunk_size must be positive, got {chunk_size}")

    hasher = new_hasher(key)
    read = 0
    with open_binary(path, "rb") as handle:
        while True:
            if checkpoint is not None:
                checkpoint()
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
            read += len(chunk)
            if on_bytes:
                on_bytes(read)
    return hasher.hexdigest()


def algorithm_keys() -> Iterable[str]:
    return ALGORITHMS.keys()
