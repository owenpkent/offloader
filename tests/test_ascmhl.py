"""ASC MHL v2.0.

The important tests here are the ones that pin behaviour to the *reference
implementation* rather than to my reading of the spec. `ascmitc/mhl` ships a
worked example with known-good values; those appear below as literals, and the
manifest writer is diffed against the manifest that project produced.
"""

from __future__ import annotations

import datetime as _dt
import errno
import os
import re
import secrets
import stat
import subprocess
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from offloader import ascmhl, cli, engine, longpath, verify
from offloader.hashers import c4_of_bytes, hash_file
from offloader.models import VerificationMode

WHEN = _dt.datetime(2020, 1, 16, 9, 15, tzinfo=_dt.timezone.utc)

#: Digests published by ascmitc/mhl for scenario_02. These are used as *inputs*
#: to the Appendix G tests, where the reference's own directory hashes are the
#: expected output.
REF_DIGESTS = {
    "Clips/A002C006_141024_R2EC.mov": "0ea03b369a463d9d",
    "Clips/A002C007_141024_R2EC.mov": "7680e5f98f4a80fd",
}
REF_CLIPS_CONTENT = "4c226b42e27d7af3"
REF_CLIPS_STRUCTURE = "906faa843d591a9f"

#: Stand-ins for building a tree. Deliberately *not* claimed to be the
#: reference's bytes — only the end-to-end reference test uses those, and it
#: reads them off disk.
PLACEHOLDER_FILES = {
    "Clips/A002C006_141024_R2EC.mov": b"placeholder clip one\n",
    "Clips/A002C007_141024_R2EC.mov": b"placeholder clip two\n",
}


def _offload(tmp_path: Path, files: dict[str, bytes], *, name: str = "A002R2EC",
             algorithm: str = "xxh64", replace_existing: bool = False):
    source = tmp_path / "card"
    for relative, payload in files.items():
        target = source / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    destination = tmp_path / name
    job = engine.run(source, engine.OffloadOptions(
        destinations=[destination], algorithm=algorithm,
        verification=VerificationMode.FULL, thumbnail_count=0,
        extra_probe=False, job_name=name, replace_existing=replace_existing))
    return job, destination


def _actions(manifest: Path) -> dict[str, str]:
    text = manifest.read_text(encoding="utf-8")
    return {m.group(1): m.group(2) for m in re.finditer(
        r'<path[^>]*>([^<]+)</path>\s*<\w+ action="(\w+)"', text)}


# --------------------------------------------------------------- C4


def test_c4_is_ninety_characters_with_the_c4_prefix():
    value = c4_of_bytes(b"")
    assert value.startswith("c4")
    assert len(value) == 90


def test_c4_matches_the_reference_chain_file(tmp_path: Path):
    """The reference chain identifies its manifest by C4; ours must agree on
    the same bytes."""
    manifest = tmp_path / "m.mhl"
    manifest.write_bytes(b"the exact bytes of a manifest")
    assert c4_of_bytes(manifest.read_bytes()) == hash_file(manifest, "c4")


def test_c4_never_uses_ambiguous_base58_characters():
    for forbidden in "0OIl":
        assert forbidden not in c4_of_bytes(b"some content")[2:]


# --------------------------------------------------------------- hashing


def test_directory_hashes_match_the_reference_implementation():
    """Appendix G, checked against the values ascmitc/mhl produced."""
    assert ascmhl.hash_of_hashes(list(REF_DIGESTS.values()),
                                 "xxh64") == REF_CLIPS_CONTENT

    structure = [
        ascmhl._structure_entry(Path(name).name, digest, "xxh64")
        for name, digest in REF_DIGESTS.items()
    ]
    assert ascmhl.hash_of_hashes(structure, "xxh64") == REF_CLIPS_STRUCTURE


def test_directory_hashes_is_keyed_by_path_and_agrees_with_the_reference():
    """The verifier recomputes through this entry point, so it has to produce
    what the writer records, including for the root, which the manifest keeps
    under `roothash` rather than as a `directoryhash`."""
    hashes = ascmhl.directory_hashes(
        [(Path(name), digest) for name, digest in REF_DIGESTS.items()], "xxh64")

    assert hashes["Clips"] == (REF_CLIPS_CONTENT, REF_CLIPS_STRUCTURE)
    assert set(hashes) == {".", "Clips"}
    # The root folds in `Clips`, so it is not the same pair.
    assert hashes["."] != hashes["Clips"]


def test_hash_of_hashes_is_order_independent():
    """The list is sorted before hashing, so discovery order cannot change it."""
    digests = ["ffffffffffffffff", "0000000000000000", "aaaaaaaaaaaaaaaa"]
    first = ascmhl.hash_of_hashes(digests, "xxh64")
    assert ascmhl.hash_of_hashes(list(reversed(digests)), "xxh64") == first


# --------------------------------------------------------------- naming


def test_manifest_filename_follows_section_6_3():
    assert (ascmhl.manifest_filename(1, "A002R2EC", WHEN)
            == "0001_A002R2EC_2020-01-16_091500Z.mhl")
    assert ascmhl.manifest_filename(42, "A001", WHEN).startswith("0042_A001_")


def test_filename_times_are_utc():
    local = _dt.datetime(2020, 1, 7, 12, 8, 1,
                         tzinfo=_dt.timezone(_dt.timedelta(hours=-7)))
    assert "190801Z" in ascmhl.manifest_filename(1, "A", local)


def test_sequence_numbers_grow_past_four_digits(tmp_path: Path):
    directory = ascmhl.ascmhl_dir(tmp_path)
    directory.mkdir(parents=True)
    (directory / "9999_x_2020-01-01_000000Z.mhl").write_text("<hashlist/>",
                                                             encoding="utf-8")
    assert ascmhl.next_sequence(tmp_path) == 10000


# --------------------------------------------------------------- manifest


@pytest.fixture
def history(tmp_path: Path):
    payloads = dict(PLACEHOLDER_FILES)
    payloads["Sidecar.txt"] = b"a sidecar file with some text in it, of a length\n"
    job, destination = _offload(tmp_path, payloads)
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)
    return job, destination, manifest


def test_manifest_lands_in_the_ascmhl_folder(history):
    _job, destination, manifest = history
    assert manifest.parent == destination / "ascmhl"
    assert manifest.name.startswith("0001_")


def test_manifest_is_valid_namespaced_xml(history):
    _job, _destination, manifest = history
    root = ET.parse(manifest).getroot()
    assert root.tag == "{urn:ASC:MHL:v2.0}hashlist"
    assert root.get("version") == "2.0"


def test_declaration_uses_double_quotes_like_the_reference(history):
    _job, _destination, manifest = history
    assert manifest.read_bytes().startswith(
        b'<?xml version="1.0" encoding="UTF-8"?>')


def test_first_generation_hashes_are_original(history):
    _job, _destination, manifest = history
    assert set(_actions(manifest).values()) == {"original"}


def test_directory_and_root_hashes_are_present(history):
    """Self-consistent: the emitted directory hash must equal one recomputed
    from the files actually in that directory.

    (Agreement with the reference implementation's *values* is covered by
    `test_directory_hashes_match_the_reference_implementation`, which feeds it
    the reference's own digests, and by the end-to-end reference diff.)
    """
    _job, destination, manifest = history
    text = manifest.read_text(encoding="utf-8")
    assert "<roothash>" in text
    assert "<directoryhash>" in text

    clips = sorted((destination / "Clips").iterdir())
    expected = ascmhl.hash_of_hashes(
        [hash_file(path, "xxh64") for path in clips], "xxh64")
    assert expected in text


def test_chain_file_identifies_the_manifest_by_c4(history):
    _job, destination, manifest = history
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    root = ET.parse(chain).getroot()

    assert root.tag == "{urn:ASC:MHL:DIRECTORY:v2.0}ascmhldirectory"
    entries = list(root)
    assert len(entries) == 1
    assert entries[0].get("sequencenr") == "1"
    recorded = entries[0].find("{urn:ASC:MHL:DIRECTORY:v2.0}c4").text
    assert recorded == c4_of_bytes(manifest.read_bytes())


# --------------------------------------------------------------- the chain


def test_a_second_generation_verifies_the_first(tmp_path: Path):
    payloads = {"Clips/a.mov": b"aaaa", "Clips/b.mov": b"bbbb"}
    job, destination = _offload(tmp_path, payloads)
    ascmhl.write_manifest(job, destination, when=WHEN)

    job2, _ = _offload(tmp_path, payloads)
    second = ascmhl.write_manifest(job2, destination, when=WHEN)

    assert second.name.startswith("0002_")
    assert set(_actions(second).values()) == {"verified"}


def test_a_changed_file_is_recorded_as_failed(tmp_path: Path):
    """`failed` is the evidence of where in the chain a file stopped matching,
    so it must be recorded, not omitted."""
    job, destination = _offload(tmp_path, {"Clips/a.mov": b"aaaa",
                                           "Clips/b.mov": b"bbbb"})
    ascmhl.write_manifest(job, destination, when=WHEN)

    job2, _ = _offload(tmp_path, {"Clips/a.mov": b"aaaa",
                                  "Clips/b.mov": b"CHANGED"})
    second = ascmhl.write_manifest(job2, destination, when=WHEN)

    actions = _actions(second)
    assert actions["Clips/a.mov"] == "verified"
    assert actions["Clips/b.mov"] == "failed"


def test_a_failed_hash_is_excluded_from_directory_hashes(tmp_path: Path):
    """A directory hash that folded in a known-bad file would certify a tree
    that is not intact."""
    job, destination = _offload(tmp_path, {"Clips/a.mov": b"aaaa",
                                           "Clips/b.mov": b"bbbb"})
    ascmhl.write_manifest(job, destination, when=WHEN)

    job2, _ = _offload(tmp_path, {"Clips/a.mov": b"aaaa",
                                  "Clips/b.mov": b"CHANGED"})
    second = ascmhl.write_manifest(job2, destination, when=WHEN)

    # The directory hash must equal one computed over the good file alone.
    good_only = ascmhl.hash_of_hashes([hash_file(destination / "Clips" / "a.mov",
                                                 "xxh64")], "xxh64")
    assert good_only in second.read_text(encoding="utf-8")


def test_a_failed_hash_is_not_reused_as_a_reference(tmp_path: Path):
    """The spec forbids verifying against a hash labelled failed."""
    job, destination = _offload(tmp_path, {"a.mov": b"aaaa"})
    ascmhl.write_manifest(job, destination, when=WHEN)
    job2, _ = _offload(tmp_path, {"a.mov": b"CHANGED"})
    second = ascmhl.write_manifest(job2, destination, when=WHEN)
    assert _actions(second)["a.mov"] == "failed"

    recorded = ascmhl.read_manifest_hashes(second)
    assert "a.mov" not in recorded


def test_the_chain_grows_with_every_generation(tmp_path: Path):
    payloads = {"a.mov": b"aaaa"}
    for _ in range(3):
        job, destination = _offload(tmp_path, payloads)
        ascmhl.write_manifest(job, destination, when=WHEN)

    chain = ET.parse(destination / "ascmhl" / "ascmhl_chain.xml").getroot()
    assert [e.get("sequencenr") for e in chain] == ["1", "2", "3"]
    assert len(ascmhl.existing_manifests(destination)) == 3


def test_every_chain_entry_matches_its_manifest(tmp_path: Path):
    payloads = {"a.mov": b"aaaa"}
    for _ in range(2):
        job, destination = _offload(tmp_path, payloads)
        ascmhl.write_manifest(job, destination, when=WHEN)

    namespace = "{urn:ASC:MHL:DIRECTORY:v2.0}"
    directory = destination / "ascmhl"
    for node in ET.parse(directory / "ascmhl_chain.xml").getroot():
        name = node.find(f"{namespace}path").text
        assert node.find(f"{namespace}c4").text == \
            c4_of_bytes((directory / name).read_bytes())


# ------------------------------------------- the chain is append-only


def _chain_entries(destination: Path) -> dict[str, str]:
    namespace = "{urn:ASC:MHL:DIRECTORY:v2.0}"
    chain = ET.parse(destination / "ascmhl" / "ascmhl_chain.xml").getroot()
    return {node.get("sequencenr"): node.find(f"{namespace}c4").text
            for node in chain}


def _write_generations(tmp_path: Path, count: int):
    jobs = []
    for _ in range(count):
        job, destination = _offload(tmp_path, {"a.mov": b"aaaa"})
        ascmhl.write_manifest(job, destination, when=WHEN)
        jobs.append(job)
    return jobs, destination


def _chain_warnings(job) -> list[str]:
    """The job's warnings about the chain. Not all of `job.warnings`: a
    platform that cannot evict the page cache (macOS) adds its own warning to
    every fully verified job."""
    return [w for w in job.warnings if "chain" in w]


def test_appending_a_generation_leaves_earlier_chain_bytes_alone(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 1)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    first = chain.read_text(encoding="utf-8")

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    ascmhl.write_manifest(job, destination, when=WHEN)

    second = chain.read_text(encoding="utf-8")
    entry = first.split("</hashlist>")[0].split("<hashlist")[1]
    assert entry in second
    assert second.count("<hashlist") == 2
    assert _chain_warnings(job) == []


def test_a_tampered_generation_keeps_its_original_c4_and_warns(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 1)
    original = _chain_entries(destination)["1"]
    (first,) = ascmhl.existing_manifests(destination)
    first.write_text(first.read_text(encoding="utf-8") + "<!-- edited -->",
                     encoding="utf-8")

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    ascmhl.write_manifest(job, destination, when=WHEN)

    entries = _chain_entries(destination)
    assert entries["1"] == original
    assert set(entries) == {"1", "2"}
    assert any("0001" in w and "changed" in w for w in job.warnings)


def test_a_deleted_generation_keeps_its_entry_and_warns(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 2)
    original = _chain_entries(destination)["1"]
    first = ascmhl.existing_manifests(destination)[0]
    first.unlink()

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    ascmhl.write_manifest(job, destination, when=WHEN)

    entries = _chain_entries(destination)
    assert entries["1"] == original
    assert set(entries) == {"1", "2", "3"}
    assert any("0001" in w and "missing" in w for w in job.warnings)


def test_an_unreadable_chain_is_left_alone_and_fails_the_report(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 1)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    chain.write_bytes(b"<ascmhldirectory><not closed")
    before = chain.read_bytes()

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    assert chain.read_bytes() == before
    assert manifest.is_file()
    assert len(ascmhl.existing_manifests(destination)) == 2
    assert any("ASC MHL chain" in f and "could not be read" in f
               and "not recorded" in f for f in job.report_failures)
    assert _chain_warnings(job) == []


def test_update_chain_raises_for_an_unreadable_chain(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 1)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    chain.write_bytes(b"garbage")
    with pytest.raises(ascmhl.ChainUpdateError):
        ascmhl.update_chain(destination)
    assert chain.read_bytes() == b"garbage"


def _sequence_list(destination: Path) -> list[str]:
    chain = ET.parse(destination / "ascmhl" / "ascmhl_chain.xml").getroot()
    return [node.get("sequencenr") for node in chain]


def test_a_removed_generation_file_never_hands_its_number_on(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 2)
    ascmhl.existing_manifests(destination)[-1].unlink()

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    ascmhl.write_manifest(job, destination, when=WHEN)

    assert _sequence_list(destination) == ["1", "2", "3"]


@pytest.mark.parametrize("spelling", ["2", "0002"])
def test_an_unrecorded_file_reusing_a_recorded_number_is_not_appended(
        tmp_path: Path, spelling: str):
    _jobs, destination = _write_generations(tmp_path, 2)
    directory = destination / "ascmhl"
    second = ascmhl.existing_manifests(destination)[-1]
    # Same number as the recorded second generation, different name.
    (directory / second.name.replace("0002_", "0002_other_", 1)).write_bytes(
        second.read_bytes())
    chain = directory / "ascmhl_chain.xml"
    if spelling != "2":
        chain.write_bytes(chain.read_bytes().replace(
            b'sequencenr="2"', f'sequencenr="{spelling}"'.encode()))
    before = chain.read_bytes()

    _path, warnings = ascmhl.update_chain(destination)

    assert chain.read_bytes() == before
    assert _sequence_list(destination) == ["1", spelling]
    assert any("0002" in w and "already recorded" in w for w in warnings)


def test_a_recorded_sequence_that_is_not_an_integer_is_kept_and_reported(
        tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 2)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    chain.write_text(chain.read_text(encoding="utf-8").replace(
        'sequencenr="2"', 'sequencenr="two"'), encoding="utf-8")

    _path, warnings = ascmhl.update_chain(destination)

    assert _sequence_list(destination) == ["1", "two"]
    assert any("not an integer" in w and "two" in w for w in warnings)
    assert ascmhl.next_sequence(destination) == 3


def test_next_sequence_counts_a_zero_padded_recorded_number(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 2)
    ascmhl.existing_manifests(destination)[-1].unlink()
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    chain.write_text(chain.read_text(encoding="utf-8").replace(
        'sequencenr="2"', 'sequencenr="0002"'), encoding="utf-8")

    assert ascmhl.next_sequence(destination) == 3


def _temporary_files(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir()
                  if p.name.endswith(".tmp"))


def test_a_file_at_the_old_fixed_temporary_name_is_left_alone(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 1)
    directory = destination / "ascmhl"
    squatter = directory / "ascmhl_chain.xml.tmp"
    squatter.write_bytes(b"not ours")

    ascmhl.update_chain(destination)

    assert squatter.read_bytes() == b"not ours"
    assert _temporary_files(directory) == ["ascmhl_chain.xml.tmp"]


def test_a_symlink_at_the_old_temporary_name_does_not_reach_the_clip(
        tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 1)
    directory = destination / "ascmhl"
    clip = destination / "A001.mov"
    clip.write_bytes(b"precious clip bytes")
    link = directory / "ascmhl_chain.xml.tmp"
    try:
        link.symlink_to(clip)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not permitted on this machine")

    ascmhl.update_chain(destination)

    assert clip.read_bytes() == b"precious clip bytes"
    assert link.is_symlink()


def test_a_successful_update_leaves_no_temporary_file(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 2)
    directory = destination / "ascmhl"
    before = sorted(p.name for p in directory.iterdir())

    ascmhl.update_chain(destination)

    assert sorted(p.name for p in directory.iterdir()) == before
    assert _temporary_files(directory) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_replacing_the_chain_keeps_its_permission_bits(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 1)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    chain.chmod(0o640)
    previous = os.umask(0o077)
    try:
        ascmhl.update_chain(destination)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(chain.stat().st_mode) == 0o640


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_the_chain_mode_is_applied_before_any_content_is_written(
        tmp_path: Path, monkeypatch):
    """A 0600 chain must never exist as a readable copy under the default
    mode: the temporary file is still empty when fchmod runs."""
    _jobs, destination = _write_generations(tmp_path, 1)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    chain.chmod(0o600)
    sizes = []
    real = os.fchmod

    def spy(fd, mode):
        sizes.append(os.fstat(fd).st_size)
        real(fd, mode)

    monkeypatch.setattr(ascmhl.os, "fchmod", spy)
    ascmhl.update_chain(destination)
    assert sizes == [0]
    assert stat.S_IMODE(chain.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_the_staging_file_is_never_wider_than_the_chain_it_replaces(
        tmp_path: Path, monkeypatch):
    """Created restrictive from the first open, not narrowed afterwards: with a
    umask that removes nothing, the file's mode right after it exists must
    hold no bit the 0640 chain lacks."""
    _jobs, destination = _write_generations(tmp_path, 1)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    chain.chmod(0o640)
    recorded = []
    real = os.open

    def spy(name, flags, mode=0o777, **kwargs):
        descriptor = real(name, flags, mode, **kwargs)
        if str(name).endswith(".tmp"):
            recorded.append(stat.S_IMODE(os.fstat(descriptor).st_mode))
        return descriptor

    monkeypatch.setattr(ascmhl.os, "open", spy)
    previous = os.umask(0o000)
    try:
        ascmhl.update_chain(destination)
    finally:
        os.umask(previous)
    assert len(recorded) == 1
    assert recorded[0] & ~0o640 == 0
    assert stat.S_IMODE(chain.stat().st_mode) == 0o640


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_a_new_chain_gets_the_mode_the_umask_gives(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 1)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    chain.unlink()
    previous = os.umask(0o022)
    try:
        ascmhl.update_chain(destination)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(chain.stat().st_mode) == 0o644


def _explicit_everyone_allow(path: Path, tmp_path: Path) -> bool:
    """Whether `path` carries a non-inherited allow ACE for Everyone (WD).

    Read from the SDDL that `icacls /save` writes, so it holds in any display
    language: `(A;<flags>;<rights>;;;WD)`, with `ID` in the flags if inherited.
    """
    saved = tmp_path / "acl.txt"
    subprocess.run(["icacls", str(path), "/save", str(saved)],
                   check=True, capture_output=True)
    text = saved.read_bytes().decode("utf-16")
    return re.search(r"\(A;(?!\w*ID)\w*;\w+;;;WD\)", text) is not None


@pytest.mark.skipif(os.name != "nt", reason="NTFS access rules are Windows-only")
def test_updating_the_chain_keeps_its_file_specific_access_rules(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 1)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    granted = subprocess.run(
        ["icacls", str(chain), "/grant", "*S-1-1-0:(R)"],
        capture_output=True, text=True)
    if granted.returncode != 0:
        pytest.skip(f"icacls failed: {granted.stdout} {granted.stderr}")
    assert _explicit_everyone_allow(chain, tmp_path)

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    ascmhl.write_manifest(job, destination, when=WHEN)

    assert not [f for f in job.report_failures if "ASC MHL chain" in f]
    assert _explicit_everyone_allow(chain, tmp_path)
    names = [e.find(f"{{{ascmhl.DIRECTORY_NAMESPACE}}}path").text
             for e in ET.parse(chain).getroot()]
    assert len(names) == 2


def _sddl(path: Path, scratch: Path) -> str:
    """The SDDL of `path` as `icacls /save` writes it (UTF-16), which holds in
    any display language."""
    saved = scratch / f"acl-{secrets.token_hex(4)}.txt"
    subprocess.run(["icacls", str(path), "/save", str(saved)],
                   check=True, capture_output=True)
    return saved.read_bytes().decode("utf-16")


@pytest.mark.skipif(os.name != "nt", reason="NTFS access rules are Windows-only")
def test_the_staging_file_holds_the_chains_rules_not_its_folders(
        tmp_path: Path, monkeypatch):
    """The folder hands Everyone read down to new files; the chain is
    protected and has no such rule. The staging file, which holds the new
    chain's content, must not have it either, at the moment of promotion."""
    _jobs, destination = _write_generations(tmp_path, 1)
    directory = destination / "ascmhl"
    chain = directory / "ascmhl_chain.xml"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    for command in (
            ["icacls", str(directory), "/grant", "*S-1-1-0:(OI)(R)"],
            ["icacls", str(chain), "/inheritance:d"],
            ["icacls", str(chain), "/remove", "*S-1-1-0"]):
        try:
            subprocess.run(command, check=True, capture_output=True)
        except subprocess.CalledProcessError as exc:
            pytest.skip(f"icacls failed: {exc.stdout!r} {exc.stderr!r}")
    assert ";;;WD)" not in _sddl(chain, scratch)

    staged = []
    real = ascmhl._promote

    def spy(temporary, path):
        staged.append(_sddl(temporary, scratch))
        return real(temporary, path)

    monkeypatch.setattr(ascmhl, "_promote", spy)
    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    ascmhl.write_manifest(job, destination, when=WHEN)

    assert not [f for f in job.report_failures if "ASC MHL chain" in f]
    assert len(staged) == 1
    assert ";;;WD)" not in staged[0], staged[0]
    assert ";;;WD)" not in _sddl(chain, scratch)
    names = [e.find(f"{{{ascmhl.DIRECTORY_NAMESPACE}}}path").text
             for e in ET.parse(chain).getroot()]
    assert len(names) == 2


#: Length of `<root>\ascmhl\ascmhl_chain.xml` after the root folder's own name.
_CHAIN_TAIL = len("\\ascmhl\\ascmhl_chain.xml")


def _padding_lengths(current: int, target: int) -> list[int]:
    """Name lengths (each 1 to 99) of nested folders that take a path of
    `current` characters to exactly `target`. A folder costs 1 + its name, so
    a gap of exactly 1 cannot be closed: the step before it is shortened by
    one to leave 2. Raises ValueError when no combination reaches `target`."""
    remaining = target - current
    if remaining < 0 or remaining == 1:
        raise ValueError(f"cannot pad {current} characters to {target}")
    lengths = []
    while remaining:
        cost = min(100, remaining)
        if remaining - cost == 1:
            cost -= 1
        lengths.append(cost - 1)
        remaining -= cost
    return lengths


@pytest.mark.parametrize("start", range(0, 213))
def test_the_padding_reaches_the_target_length_exactly(start: int):
    target = 212
    if target - start == 1:
        with pytest.raises(ValueError):
            _padding_lengths(start, target)
        return
    lengths = _padding_lengths(start, target)
    assert start + sum(1 + n for n in lengths) == target
    assert all(1 <= n <= 99 for n in lengths)


def test_padding_that_is_already_too_long_is_refused():
    with pytest.raises(ValueError):
        _padding_lengths(213, 212)


@pytest.mark.skipif(os.name != "nt", reason="the Windows path limit")
def test_a_chain_whose_temporary_name_passes_the_path_limit_is_updated(
        tmp_path: Path):
    """The temporary name adds 21 characters; with the chain at 241 the
    temporary path is 262, past MAX_PATH even though the chain fits. The
    destination is a folder named A001 (a short, fixed generation filename)
    and its parent is padded so the chain path is exactly 241, whatever the
    length of pytest's temp root."""
    parent = tmp_path
    try:
        lengths = _padding_lengths(
            len(str(parent)), 241 - _CHAIN_TAIL - len("\\A001"))
    except ValueError:
        pytest.skip(f"the temp root ({len(str(tmp_path))} characters) cannot "
                    "be padded to a 241-character chain path")
    for n in lengths:
        parent = parent / ("d" * n)
    destination = parent / "A001"
    assert len(str(destination / "ascmhl" / "ascmhl_chain.xml")) == 241
    source = tmp_path / "card"
    source.mkdir()
    (source / "a.mov").write_bytes(b"aaaa")
    for _ in range(2):
        job = engine.run(source, engine.OffloadOptions(
            destinations=[destination], algorithm="xxh64",
            verification=VerificationMode.FULL, thumbnail_count=0,
            extra_probe=False, job_name="deep"))
        ascmhl.write_manifest(job, destination, when=WHEN)
        assert not [f for f in job.report_failures if "ASC MHL chain" in f]
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    root = ET.parse(longpath.extended(chain)).getroot()
    assert [e.get("sequencenr") for e in root] == ["1", "2"]


def _fail_replace(monkeypatch):
    import errno

    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(ascmhl, "_promote", full)


def test_a_failed_chain_write_keeps_the_old_chain_and_fails_the_report(
        tmp_path: Path, monkeypatch):
    _jobs, destination = _write_generations(tmp_path, 1)
    directory = destination / "ascmhl"
    chain = directory / "ascmhl_chain.xml"
    before = chain.read_bytes()
    before_names = sorted(p.name for p in directory.iterdir())

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    _fail_replace(monkeypatch)
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    assert manifest.is_file()
    assert chain.read_bytes() == before
    # Only the new generation was added: no temporary file is left behind.
    assert sorted(p.name for p in directory.iterdir()) == sorted(
        before_names + [manifest.name])
    assert any("ASC MHL chain" in f and "No space left" in f
               for f in job.report_failures)


def test_a_failed_chain_write_raises_from_update_chain(
        tmp_path: Path, monkeypatch):
    _jobs, destination = _write_generations(tmp_path, 1)
    _fail_replace(monkeypatch)
    with pytest.raises(ascmhl.ChainUpdateError):
        ascmhl.write_chain(destination)


def test_the_chain_is_replaced_through_a_temporary_file(
        tmp_path: Path, monkeypatch):
    _jobs, destination = _write_generations(tmp_path, 1)
    seen = []
    real = ascmhl._promote

    def spy(source, target):
        seen.append((Path(source), Path(target)))
        return real(source, target)

    monkeypatch.setattr(ascmhl, "_promote", spy)
    ascmhl.write_chain(destination)
    (source, target), = seen
    assert target.name == "ascmhl_chain.xml"
    assert source.parent == target.parent
    assert not ascmhl._MANIFEST_PATTERN.match(source.name)
    assert not source.exists()


def test_an_unwritable_chain_exits_with_reports_failed(tmp_path: Path):
    card = tmp_path / "card"
    card.mkdir()
    (card / "C001.mov").write_bytes(b"clip bytes" * 100)
    destination = tmp_path / "dst"
    occupied = destination / "ascmhl" / "ascmhl_chain.xml"
    occupied.mkdir(parents=True)

    code = cli.main(["offload", "--source", str(card), "--dest",
                     str(destination), "--report", "ascmhl", "--no-probe",
                     "--quiet", "--retries", "1"])

    assert code == 5
    assert occupied.is_dir()


def test_a_missing_chain_is_rebuilt_and_warns(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 1)
    (destination / "ascmhl" / "ascmhl_chain.xml").unlink()

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    ascmhl.write_manifest(job, destination, when=WHEN)

    assert set(_chain_entries(destination)) == {"1", "2"}
    assert any("missing" in w and "rebuilt" in w for w in job.warnings)


def test_a_first_generation_with_no_chain_does_not_warn(tmp_path: Path):
    job, destination = _offload(tmp_path, {"a.mov": b"aaaa"})
    ascmhl.write_manifest(job, destination, when=WHEN)
    assert _chain_warnings(job) == []


# --------------------------------------------------------------- verifying


def test_verify_reads_an_ascmhl_history(history):
    _job, destination, _manifest = history
    report = verify.verify_manifest(
        verify.find_manifests(destination)[0])
    assert report.passed
    assert report.checked == 3


def test_verify_catches_a_flipped_bit_in_an_ascmhl_tree(history):
    _job, destination, _manifest = history
    victim = destination / "Clips" / "A002C006_141024_R2EC.mov"
    payload = bytearray(victim.read_bytes())
    payload[0] ^= 0x01
    victim.write_bytes(bytes(payload))

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert not report.passed
    assert report.failures[0].result is verify.EntryResult.MISMATCH


def test_a_history_is_found_once_by_its_newest_generation(tmp_path: Path):
    """The newest generation stands for the history: `verify_manifest` reads
    the earlier ones through it, so the media is hashed once, not once per
    generation."""
    payloads = {"a.mov": b"aaaa"}
    for _ in range(3):
        job, destination = _offload(tmp_path, payloads)
        ascmhl.write_manifest(job, destination, when=WHEN)

    manifests = verify.find_manifests(destination)
    assert len(manifests) == 1
    assert manifests[0].name.startswith("0003_")


def test_the_chain_file_is_not_reported_as_unlisted(history):
    _job, destination, _manifest = history
    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert not any(p.name == "ascmhl_chain.xml" for p in report.unlisted)


def test_classic_mhl_still_verifies(tmp_path: Path):
    """Adding ASC MHL must not break the format already in the field."""
    from offloader.reports import write_mhl

    job, destination = _offload(tmp_path, {"a.mov": b"aaaa"})
    manifest = write_mhl(job, destination / "A001_Reports" / "JobReport.mhl")
    report = verify.verify_manifest(manifest)
    assert report.passed
    # MHL 1.1 has no directory hashes, so there is nothing to re-check.
    assert report.directories == []


# ------------------------------------------------- verifying directory hashes


def _directory(report: verify.VerifyReport, relative: str):
    return next(v for v in report.directories if v.relative == relative)


def test_verify_rechecks_the_recorded_directory_hashes(history):
    _job, destination, _manifest = history
    report = verify.verify_manifest(verify.find_manifests(destination)[0])

    # The root, written as `roothash`, and `Clips`, the one subdirectory.
    assert sorted(v.relative for v in report.directories) == [".", "Clips"]
    assert all(v.result is verify.DirectoryResult.OK for v in report.directories)
    assert "directory hashes" in report.summary()


def test_uppercase_directory_hashes_still_verify(history):
    """Directory hashes are compared the way file hashes are: hex without
    regard to case. Another tool's uppercase is not a changed tree."""
    _job, destination, manifest = history
    root = ET.parse(manifest).getroot()
    shouted = 0
    for side in root.iter():
        if side.tag.rsplit("}", 1)[-1] in ("content", "structure"):
            for digest in side:
                digest.text = digest.text.upper()
                shouted += 1
    assert shouted
    ET.ElementTree(root).write(manifest, encoding="utf-8", xml_declaration=True)

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert report.directories
    assert all(v.result is verify.DirectoryResult.OK for v in report.directories)


def test_a_rename_fails_as_a_missing_file_and_names_the_new_file(history):
    """Unlisted files are never hashed, so a rename is not proven to be only a
    rename. It still fails: the listed name is gone, every directory above it
    differs, and the new name is shown alongside."""
    _job, destination, _manifest = history
    clips = destination / "Clips"
    (clips / "A002C006_141024_R2EC.mov").rename(clips / "A002C099_141024_R2EC.mov")

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert not report.passed
    assert [v.result for v in report.failures] == [verify.EntryResult.MISSING]
    assert any(p.name == "A002C099_141024_R2EC.mov" for p in report.unlisted)

    for relative in ("Clips", "."):
        verdict = _directory(report, relative)
        assert verdict.result is verify.DirectoryResult.CHANGED
        assert verdict.explained_by_files


def test_a_file_moved_between_directories_is_caught(history):
    """A move leaves the old path missing, which fails the verdict, and the
    directory it left no longer matches."""
    _job, destination, _manifest = history
    (destination / "Sidecar.txt").rename(destination / "Clips" / "Sidecar.txt")

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert not report.passed
    assert [v.result for v in report.failures] == [verify.EntryResult.MISSING]
    assert _directory(report, ".").result is verify.DirectoryResult.CHANGED


def test_a_new_file_is_unlisted_but_changes_no_hash(history):
    """The directory hashes cover the job's files only, as the writer's did, so
    something that arrived is information and not a failure."""
    _job, destination, _manifest = history
    (destination / "Clips" / "extra.mov").write_bytes(b"not in the manifest")

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert report.passed, report.summary()
    assert all(v.ok for v in report.directories)
    assert any(p.name == "extra.mov" for p in report.unlisted)


def test_a_deleted_directory_reads_as_missing(history):
    _job, destination, _manifest = history
    clips = destination / "Clips"
    for child in clips.iterdir():
        child.unlink()
    clips.rmdir()

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert _directory(report, "Clips").result is verify.DirectoryResult.MISSING


def test_a_corrupt_file_is_not_re_reported_for_every_directory_above_it(history):
    """A flipped bit invalidates every directory hash up to the root. Saying so
    three times over would bury the one line that matters."""
    _job, destination, _manifest = history
    victim = destination / "Clips" / "A002C006_141024_R2EC.mov"
    payload = bytearray(victim.read_bytes())
    payload[0] ^= 0x01
    victim.write_bytes(bytes(payload))

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    verdict = _directory(report, "Clips")
    assert verdict.result is verify.DirectoryResult.CHANGED
    assert verdict.explained_by_files
    assert "accounted for by the file failures" in verdict.describe()


def test_an_ignored_file_is_kept_out_of_the_recomputation(tmp_path: Path):
    """A file the manifest was told to ignore is not evidence. Folding it in
    would fail every directory above it for a file nobody claimed to have
    copied."""
    job, destination = _offload(tmp_path, dict(PLACEHOLDER_FILES))
    (destination / "Clips" / ".DS_Store").write_bytes(b"finder droppings\n")
    ascmhl.write_manifest(job, destination, when=WHEN,
                          ignore_patterns=["ascmhl", ".DS_Store"])

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert report.passed
    assert not report.unlisted


def test_directory_checking_can_be_turned_off(history):
    _job, destination, _manifest = history
    (destination / "Clips" / "A002C006_141024_R2EC.mov").rename(
        destination / "Clips" / "renamed.mov")

    report = verify.verify_manifest(verify.find_manifests(destination)[0],
                                    check_directories=False)
    assert report.directories == []


# --------------------------------------------------- the job's own paperwork


def _cli_offload(tmp_path: Path, reports: str, extra: list[str] | None = None) -> Path:
    """A real offload through the CLI, which is what writes the reports.

    The fixtures above call `write_manifest` directly, so the destination they
    build has no `<name>_Reports` folder in it, which is exactly why nothing
    caught the tool's own output being counted as a change to the tree.
    """
    source = tmp_path / "card" / "Clips"
    source.mkdir(parents=True)
    (source / "A001_C001.mov").write_bytes(b"footage " * 500)
    (tmp_path / "card" / "readme.txt").write_bytes(b"shot notes\n")

    destination = tmp_path / "dest"
    assert cli.main(["offload", "--source", str(tmp_path / "card"),
                     "--dest", str(destination), "--name", "A001",
                     "--report", reports, "--quiet", *(extra or [])]) == 0
    return destination


def _offload_card(tmp_path: Path, card_name: str, destination: Path,
                  reports: str = "ascmhl,csv,pdf", job_name: str | None = None):
    card = tmp_path / card_name
    (card / "Clips").mkdir(parents=True)
    (card / "Clips" / f"{card_name}_C001.mov").write_bytes(
        card_name.encode() * 400)
    assert cli.main(["offload", "--source", str(card), "--dest", str(destination),
                     "--name", job_name or card_name, "--report", reports,
                     "--quiet"]) == 0


def test_a_second_card_in_the_same_root_leaves_both_verified(tmp_path: Path):
    """REGRESSION. Only the newest generation is found, and the verifier used
    to hash card A001 and its reports as unexpected files and fold them into
    the root hash, failing a healthy pair of copies.

    Card A001's clip is recorded only in the first generation. It is checked
    against that record, as part of the history, and kept out of the second
    generation's directory hashes, which never covered it."""
    destination = tmp_path / "shoot"
    _offload_card(tmp_path, "A001", destination)
    _offload_card(tmp_path, "A002", destination)

    manifests = verify.find_manifests(destination)
    assert len(manifests) == 1
    report = verify.verify_manifest(manifests[0])
    assert report.passed, report.summary()
    assert all(v.ok for v in report.directories)
    assert sorted(v.path.name for v in report.verdicts) == [
        "A001_C001.mov", "A002_C001.mov"]
    assert not any("A001_C001.mov" in p.name for p in report.unlisted)
    assert cli.main(["verify", str(destination), "--quiet"]) == 0


def test_unlisted_files_are_never_hashed(tmp_path: Path, monkeypatch):
    destination = tmp_path / "shoot"
    _offload_card(tmp_path, "A001", destination)
    (destination / "other.bin").write_bytes(b"someone else's terabytes")

    hashed: list[str] = []
    real = verify.hash_file
    monkeypatch.setattr(verify, "hash_file",
                        lambda path, *a, **k: (hashed.append(Path(path).name),
                                               real(path, *a, **k))[1])
    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert report.passed
    assert "other.bin" not in hashed
    assert any(p.name == "other.bin" for p in report.unlisted)


def test_os_junk_dropped_into_the_destination_is_not_reported(tmp_path: Path):
    destination = tmp_path / "shoot"
    _offload_card(tmp_path, "A001", destination)
    (destination / "Clips" / ".DS_Store").write_bytes(b"finder")
    (destination / "Clips" / "._A001_C001.mov").write_bytes(b"fork")
    (destination / "Thumbs.db").write_bytes(b"explorer")

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert report.passed, report.summary()
    assert report.unlisted == []


def test_a_job_name_with_glob_characters_verifies_clean(tmp_path: Path):
    """REGRESSION. The reports folder was recorded as the literal
    `Shoot [Day 1]_Reports`, which fnmatch reads as a character class."""
    destination = tmp_path / "shoot"
    _offload_card(tmp_path, "A001", destination, job_name="Shoot [Day 1]")

    manifest = verify.find_manifests(destination)[0]
    assert "<pattern>Shoot [[]Day 1]_Reports</pattern>" in         manifest.read_text(encoding="utf-8")
    report = verify.verify_manifest(manifest)
    assert report.passed, report.summary()
    assert not any("_Reports" in str(p) for p in report.unlisted)


def test_a_literal_ignore_entry_from_older_manifests_still_matches():
    assert verify._ignored("Shoot [Day 1]_Reports/Job.pdf",
                           ["Shoot [Day 1]_Reports"])
    assert verify._ignored("Shoot [Day 1]_Reports/Job.pdf",
                           ["Shoot [[]Day 1]_Reports"])
    assert not verify._ignored("Shoot D_Reports/Job.pdf", ["Shoot [[]Day 1]_Reports"])


def test_a_freshly_offloaded_card_verifies_clean(tmp_path: Path):
    """REGRESSION. The reports land inside the destination after the manifest
    is written, so recomputing the root hash over everything on disk folded the
    tool's own paperwork in and reported it as a change. A card that was just
    copied has to verify."""
    destination = _cli_offload(tmp_path, "ascmhl,csv,pdf")

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert report.passed, report.summary()
    assert all(v.ok for v in report.directories), \
        [v.describe() for v in report.directories]


def test_the_manifest_records_where_the_paperwork_went(tmp_path: Path):
    destination = _cli_offload(tmp_path, "ascmhl,csv")
    text = verify.find_manifests(destination)[0].read_text(encoding="utf-8")

    assert "<pattern>ascmhl</pattern>" in text
    assert "<pattern>A001_Reports</pattern>" in text


def test_a_relocated_report_directory_is_recorded_too(tmp_path: Path):
    """`--report-dir` is why the path is recorded rather than assumed: the
    conventional name is not where these went."""
    destination = _cli_offload(tmp_path, "ascmhl,csv",
                               ["--report-dir", str(tmp_path / "dest" / "paperwork")])
    text = verify.find_manifests(destination)[0].read_text(encoding="utf-8")
    assert "<pattern>paperwork</pattern>" in text

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert report.passed, report.summary()


def test_a_report_directory_nested_two_levels_down_verifies_clean(tmp_path: Path):
    """REGRESSION. The recorded pattern is a relative path, so `delivery/reports`
    matched neither the whole path nor any single component of the files beneath
    it, and the verifier hashed its own paperwork into the root."""
    destination = _cli_offload(
        tmp_path, "ascmhl,csv,pdf",
        ["--report-dir", str(tmp_path / "dest" / "delivery" / "reports")])
    text = verify.find_manifests(destination)[0].read_text(encoding="utf-8")
    assert "<pattern>delivery/reports</pattern>" in text

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert report.passed, report.summary()
    assert all(v.ok for v in report.directories), \
        [v.describe() for v in report.directories]


def test_excluding_a_report_directory_does_not_excuse_media_beside_it(
    tmp_path: Path
):
    """The ancestor match is scoped to what the manifest recorded. A file that
    arrives anywhere else is still reported as unlisted, while the recorded
    report folder is not."""
    destination = _cli_offload(
        tmp_path, "ascmhl,csv",
        ["--report-dir", str(tmp_path / "dest" / "delivery" / "reports")])
    (destination / "Clips" / "A001_C002.mov").write_bytes(b"not in the manifest")

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert report.passed, report.summary()
    assert [p.name for p in report.unlisted] == ["A001_C002.mov"]


def test_reports_sent_outside_the_copy_need_no_pattern(tmp_path: Path):
    destination = _cli_offload(tmp_path, "ascmhl,csv",
                               ["--report-dir", str(tmp_path / "elsewhere")])
    text = verify.find_manifests(destination)[0].read_text(encoding="utf-8")

    assert "elsewhere" not in text
    assert verify.verify_manifest(verify.find_manifests(destination)[0]).passed


def test_paperwork_beside_a_manifest_that_never_recorded_it_is_tolerated(
    tmp_path: Path
):
    """A history written before the writer recorded its own report folder. The
    files are still reported as unlisted, that much was always true, but they
    are not counted as a change to a directory the manifest never covered."""
    job, destination = _offload(tmp_path, dict(PLACEHOLDER_FILES))
    ascmhl.write_manifest(job, destination, when=WHEN,
                          ignore_patterns=[ascmhl.ASCMHL_DIRNAME])
    reports = destination / "A002R2EC_Reports"
    reports.mkdir()
    (reports / "JobReport.pdf").write_bytes(b"%PDF-1.4 paperwork\n")
    (reports / "thumbs").mkdir()
    (reports / "thumbs" / "A002C006.jpg").write_bytes(b"jpeg")

    report = verify.verify_manifest(verify.find_manifests(destination)[0])
    assert report.passed, report.summary()
    assert any(p.name == "JobReport.pdf" for p in report.unlisted)


# --------------------------------------------------------------- reference


REFERENCE = Path(
    r"C:\Users\Owen\AppData\Local\Temp\claude\C--Users-Owen-dev"
    r"\3c278deb-e13c-44d2-ae85-83b4cc4461b8\scratchpad\ascmhl_ref"
)


@pytest.mark.skipif(not (REFERENCE / "ascmhl").is_dir(),
                    reason="reference example tree not downloaded")
def test_manifest_is_identical_to_the_reference_implementations(tmp_path: Path):
    """The strongest check available: rebuild the reference implementation's
    own scenario and diff against the manifest it shipped."""
    payloads = {rel: (REFERENCE / rel).read_bytes()
                for rel in ("Clips/A002C006_141024_R2EC.mov",
                            "Clips/A002C007_141024_R2EC.mov",
                            "Sidecar.txt")}
    job, destination = _offload(tmp_path, payloads)
    mine = ascmhl.write_manifest(
        job, destination, process=ascmhl.PROCESS_IN_PLACE,
        ignore_patterns=[".DS_Store", "ascmhl", "ascmhl/"], when=WHEN)

    def normalise(text: str) -> str:
        text = re.sub(r"<hostname>[^<]*</hostname>", "<hostname>H</hostname>", text)
        text = re.sub(r'<tool version="[^"]*">[^<]*</tool>', "<tool>T</tool>", text)
        # The job name this tool adds; the reference names no job.
        text = re.sub(r"\s*<comment>Job: [^<]*</comment>", "", text)
        return re.sub(r'lastmodificationdate="[^"]*"',
                      'lastmodificationdate="M"', text).strip()

    theirs = REFERENCE / "ascmhl" / "0001_A002R2EC_2020-01-16_091500Z.mhl"
    assert mine.name == theirs.name
    assert normalise(mine.read_text(encoding="utf-8")) == \
        normalise(theirs.read_text(encoding="utf-8"))



# ----------------------------------------- ReplaceFileW failure handling


def _stand_in_for_replace_file(monkeypatch, behave):
    """Run `behave(replaced, replacement, backup, flags, real)` in place of
    the Win32 call, so a failure it documents can be staged."""
    real = ascmhl._replace_file_w
    calls = []

    def fake(replaced, replacement, backup, flags):
        calls.append(flags)
        return behave(replaced, replacement, backup, flags, real)

    monkeypatch.setattr(ascmhl, "_replace_file_w", fake)
    return calls


@pytest.mark.skipif(os.name != "nt", reason="ReplaceFileW is Windows only")
def test_a_chain_whose_permissions_may_not_be_changed_is_still_updated(
        tmp_path: Path, monkeypatch):
    """An operator who may write the chain but not change its permissions is
    refused the rule-keeping replace. The update goes through without the
    file's own rules, and says so."""
    _jobs, destination = _write_generations(tmp_path, 1)
    calls = _stand_in_for_replace_file(
        monkeypatch,
        lambda replaced, replacement, backup, flags, real:
            5 if flags == 0 else real(replaced, replacement, backup, flags))

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    assert calls == [0, 0x2 | 0x4]
    directory = destination / "ascmhl"
    assert manifest.name in (directory / "ascmhl_chain.xml").read_text("utf-8")
    assert not job.report_failures
    assert any("access rules" in warning for warning in job.warnings)
    assert not [p.name for p in directory.iterdir()
                if p.name.endswith((".tmp", ".old"))]


@pytest.mark.skipif(os.name != "nt", reason="ReplaceFileW is Windows only")
@pytest.mark.parametrize("error", [1175, 1176, 1177])
def test_a_replace_that_fails_part_way_leaves_the_old_chain_in_place(
        tmp_path: Path, monkeypatch, error):
    """The three failures `ReplaceFileW` documents. A backup name is always
    given, so for 1175 and 1176 both files keep their names; for 1177 the old
    chain has been moved to the backup name and is put back."""
    _jobs, destination = _write_generations(tmp_path, 1)
    directory = destination / "ascmhl"
    chain = directory / "ascmhl_chain.xml"
    before = chain.read_bytes()
    before_names = sorted(p.name for p in directory.iterdir())

    def behave(replaced, replacement, backup, flags, real):
        if error == 1177:
            os.replace(replaced, backup)
        return error

    _stand_in_for_replace_file(monkeypatch, behave)
    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    assert chain.read_bytes() == before
    assert sorted(p.name for p in directory.iterdir()) == sorted(
        before_names + [manifest.name])
    assert any("ASC MHL chain" in failure for failure in job.report_failures)


@pytest.mark.skipif(os.name != "nt", reason="ReplaceFileW is Windows only")
def test_a_failed_restore_of_the_backup_still_removes_the_staging_file(
        tmp_path: Path, monkeypatch):
    """ReplaceFileW fails with 1177 (the chain is at the backup name) and the
    rename back fails too. The old chain stays at the backup name and the
    message names it, but the complete staging copy must not be left beside
    it."""
    _jobs, destination = _write_generations(tmp_path, 1)
    directory = destination / "ascmhl"
    chain = directory / "ascmhl_chain.xml"
    before = chain.read_bytes()

    def behave(replaced, replacement, backup, flags, real):
        os.replace(replaced, backup)
        return 1177

    _stand_in_for_replace_file(monkeypatch, behave)
    real_replace = ascmhl.longpath.replace

    def refuse_restore(source, target):
        if str(source).endswith(".old"):
            raise OSError("cannot restore")
        real_replace(source, target)

    monkeypatch.setattr(ascmhl.longpath, "replace", refuse_restore)
    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    ascmhl.write_manifest(job, destination, when=WHEN)

    failures = [f for f in job.report_failures if "ASC MHL chain" in f]
    assert failures and ".old" in failures[0]
    backups = [p for p in directory.iterdir() if p.name.endswith(".old")]
    assert len(backups) == 1
    assert backups[0].read_bytes() == before
    assert [p.name for p in directory.iterdir() if p.name.endswith(".tmp")] == []


@pytest.mark.skipif(os.name != "nt", reason="ReplaceFileW is Windows only")
def test_a_successful_replace_leaves_no_backup_of_the_old_chain(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 3)
    names = sorted(p.name for p in (destination / "ascmhl").iterdir())
    assert len(names) == 4
    assert not [name for name in names if name.endswith((".tmp", ".old"))]


# ------------------------- who can read the chain, beyond its mode bits


def _another_group() -> int:
    """A group this user belongs to that is not the one new files get."""
    mine = os.getegid()
    others = [gid for gid in os.getgroups() if gid != mine]
    if not others:
        pytest.skip("this user is in one group only")
    return others[0]


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_replacing_the_chain_keeps_its_group(tmp_path: Path):
    """`0640` says who can read a file only together with its group. A new
    file takes this user's group, so a chain shared through another group
    stopped being readable by that group after its first update."""
    _jobs, destination = _write_generations(tmp_path, 1)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    group = _another_group()
    os.chown(chain, -1, group)
    os.chmod(chain, 0o640)

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    after = os.stat(chain)
    assert (after.st_gid, stat.S_IMODE(after.st_mode)) == (group, 0o640)
    assert manifest.name in chain.read_text("utf-8")
    assert not job.report_failures


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_a_chain_whose_owner_or_group_cannot_be_kept_is_left_as_it_is(
        tmp_path: Path, monkeypatch):
    """When the new file cannot be given the chain's owner and group, the
    update is refused: a chain with different readers is not a replacement."""
    _jobs, destination = _write_generations(tmp_path, 1)
    directory = destination / "ascmhl"
    chain = directory / "ascmhl_chain.xml"
    os.chown(chain, -1, _another_group())
    before = chain.read_bytes()
    before_names = sorted(p.name for p in directory.iterdir())

    def refused(*_args, **_kwargs):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(ascmhl.os, "fchown", refused)
    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    assert chain.read_bytes() == before
    assert sorted(p.name for p in directory.iterdir()) == sorted(
        before_names + [manifest.name])
    assert any("ASC MHL chain" in failure and "owner and group" in failure
               for failure in job.report_failures)


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_the_staging_file_is_open_to_its_owner_alone_until_it_matches(
        tmp_path: Path, monkeypatch):
    """Created with the owner half of the chain's bits, so nothing a folder
    hands to new files can let anyone else in before the chain's own access
    has been put on it."""
    _jobs, destination = _write_generations(tmp_path, 1)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    os.chmod(chain, 0o664)
    seen = []
    real = os.open

    def spy(path, flags, mode=0o777, **kwargs):
        descriptor = real(path, flags, mode, **kwargs)
        if str(path).endswith(".tmp"):
            seen.append(stat.S_IMODE(os.fstat(descriptor).st_mode))
        return descriptor

    monkeypatch.setattr(ascmhl.os, "open", spy)
    previous = os.umask(0o000)
    try:
        ascmhl.write_chain(destination)
    finally:
        os.umask(previous)
    assert seen == [0o600]
    assert stat.S_IMODE(os.stat(chain).st_mode) == 0o664


def _acl_bytes(*entries: tuple[int, int, int]) -> bytes:
    """A Linux POSIX access list as its xattr stores it: version 2, then
    (tag, permissions, id) entries."""
    import struct

    return struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, permissions, identifier)
        for tag, permissions, identifier in entries)


_ACL_ACCESS = "system.posix_acl_access"
_ACL_DEFAULT = "system.posix_acl_default"
_UNDEFINED = 0xFFFFFFFF
# Tags: owner, named group, owning group, mask, other.
_USER_OBJ, _GROUP, _GROUP_OBJ, _MASK, _OTHER = 0x01, 0x08, 0x04, 0x10, 0x20


def _set_acl(path: Path, name: str, value: bytes) -> None:
    try:
        os.setxattr(path, name, value)
    except OSError as exc:
        pytest.skip(f"this volume keeps no POSIX access lists: {exc}")


@pytest.mark.skipif(not hasattr(os, "setxattr"), reason="Linux access lists")
def test_replacing_the_chain_keeps_its_access_list(tmp_path: Path):
    """A named group granted read on the chain itself keeps it."""
    _jobs, destination = _write_generations(tmp_path, 1)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    os.chmod(chain, 0o640)
    granted = _acl_bytes((_USER_OBJ, 6, _UNDEFINED), (_GROUP_OBJ, 4, _UNDEFINED),
                         (_GROUP, 4, _another_group()), (_MASK, 4, _UNDEFINED),
                         (_OTHER, 0, _UNDEFINED))
    _set_acl(chain, _ACL_ACCESS, granted)
    recorded = os.getxattr(chain, _ACL_ACCESS)

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    assert os.getxattr(chain, _ACL_ACCESS) == recorded
    assert stat.S_IMODE(os.stat(chain).st_mode) == 0o640
    assert manifest.name in chain.read_text("utf-8")
    assert not job.report_failures


@pytest.mark.skipif(not hasattr(os, "setxattr"), reason="Linux access lists")
def test_a_chain_with_no_access_list_does_not_take_its_folders(tmp_path: Path):
    """The folder hands a named group read on every new file. The chain has
    no list of its own, and must not come out of an update with the
    folder's."""
    _jobs, destination = _write_generations(tmp_path, 1)
    directory = destination / "ascmhl"
    chain = directory / "ascmhl_chain.xml"
    os.chmod(chain, 0o600)
    _set_acl(directory, _ACL_DEFAULT, _acl_bytes(
        (_USER_OBJ, 7, _UNDEFINED), (_GROUP_OBJ, 5, _UNDEFINED),
        (_GROUP, 4, _another_group()), (_MASK, 5, _UNDEFINED),
        (_OTHER, 0, _UNDEFINED)))

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    with pytest.raises(OSError):
        os.getxattr(chain, _ACL_ACCESS)
    assert stat.S_IMODE(os.stat(chain).st_mode) == 0o600
    assert manifest.name in chain.read_text("utf-8")
    assert not job.report_failures


def _macos_acl(path: Path) -> list[str]:
    listing = subprocess.run(["ls", "-le", str(path)], check=True,
                             capture_output=True, text=True).stdout
    return [line.strip() for line in listing.splitlines()[1:]]


@pytest.mark.skipif(os.uname().sysname != "Darwin" if hasattr(os, "uname")
                    else True, reason="macOS access lists")
def test_replacing_the_chain_keeps_its_macos_access_list(tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 1)
    chain = destination / "ascmhl" / "ascmhl_chain.xml"
    subprocess.run(["chmod", "+a", "everyone allow read", str(chain)],
                   check=True, capture_output=True)
    recorded = _macos_acl(chain)
    assert any("everyone allow read" in line for line in recorded)

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    assert _macos_acl(chain) == recorded
    assert manifest.name in chain.read_text("utf-8")
    assert not job.report_failures


@pytest.mark.skipif(os.uname().sysname != "Darwin" if hasattr(os, "uname")
                    else True, reason="macOS access lists")
def test_a_macos_chain_with_no_access_list_does_not_take_its_folders(
        tmp_path: Path):
    _jobs, destination = _write_generations(tmp_path, 1)
    directory = destination / "ascmhl"
    chain = directory / "ascmhl_chain.xml"
    subprocess.run(["chmod", "+a", "everyone allow read,file_inherit",
                    str(directory)], check=True, capture_output=True)
    assert _macos_acl(chain) == []

    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    assert _macos_acl(chain) == []
    assert manifest.name in chain.read_text("utf-8")
    assert not job.report_failures


def test_a_failed_access_list_lookup_is_never_read_as_no_list():
    """`ENOENT` is how macOS says a file has no access list. Any other
    failure says nothing about the file, and reading `ENOMEM` as "none" let
    a list the folder handed down stay on the new chain."""
    import errno

    assert ascmhl._absent_access_list(errno.ENOENT) is True
    assert ascmhl._absent_access_list(0) is True
    for code in (errno.ENOMEM, errno.EACCES, errno.EIO, errno.EINVAL):
        with pytest.raises(OSError) as raised:
            ascmhl._absent_access_list(code)
        assert raised.value.errno == code


_ON_MACOS = hasattr(os, "uname") and os.uname().sysname == "Darwin"


@pytest.mark.skipif(not _ON_MACOS, reason="macOS access lists")
@pytest.mark.parametrize("chain_rule", [None, "everyone allow write"])
def test_the_macos_staging_file_takes_nothing_from_its_folder(
        tmp_path: Path, monkeypatch, chain_rule):
    """A folder entry marked to be handed down is granted before the mode
    bits are looked at, so owner-only bits do not keep its grantee out of a
    new file. The staging file must exist without it from the first moment,
    not have it taken off afterwards."""
    _jobs, destination = _write_generations(tmp_path, 1)
    directory = destination / "ascmhl"
    chain = directory / "ascmhl_chain.xml"
    if chain_rule:
        subprocess.run(["chmod", "+a", chain_rule, str(chain)], check=True,
                       capture_output=True)
    recorded = _macos_acl(chain)
    subprocess.run(["chmod", "+a", "everyone allow read,file_inherit",
                    str(directory)], check=True, capture_output=True)

    at_creation = []
    real = ascmhl._copy_access_list

    def spy(existing, descriptor):
        (staging,) = directory.glob("*.tmp")
        at_creation.append((_macos_acl(staging),
                            stat.S_IMODE(os.fstat(descriptor).st_mode) & 0o077))
        # Close-on-exec, like any descriptor `os.open` returns.
        assert os.get_inheritable(descriptor) is False
        return real(existing, descriptor)

    monkeypatch.setattr(ascmhl, "_copy_access_list", spy)
    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    assert at_creation == [([], 0)]
    assert _macos_acl(chain) == recorded
    assert manifest.name in chain.read_text("utf-8")
    assert not job.report_failures


@pytest.mark.skipif(not _ON_MACOS, reason="macOS access lists")
def test_a_failed_lookup_of_the_staging_files_list_keeps_the_old_chain(
        tmp_path: Path, monkeypatch):
    _jobs, destination = _write_generations(tmp_path, 1)
    directory = destination / "ascmhl"
    chain = directory / "ascmhl_chain.xml"
    before = chain.read_bytes()
    before_names = sorted(p.name for p in directory.iterdir())

    def out_of_memory(_libc, _descriptor):
        import errno

        raise OSError(errno.ENOMEM, "Cannot allocate memory")

    monkeypatch.setattr(ascmhl, "_macos_acl_of_descriptor", out_of_memory)
    job, _ = _offload(tmp_path, {"a.mov": b"aaaa"})
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    assert chain.read_bytes() == before
    assert sorted(p.name for p in directory.iterdir()) == sorted(
        before_names + [manifest.name])
    assert any("ASC MHL chain" in failure and "access list" in failure
               for failure in job.report_failures)


@pytest.mark.parametrize("existing", [True, False])
def test_the_staging_descriptor_is_not_inherited_by_child_processes(
        tmp_path: Path, existing):
    """Whichever way the staging file is created on this platform, a helper
    process started during the write must not inherit its descriptor and
    hold the archive's volume busy afterwards."""
    chain = tmp_path / "ascmhl_chain.xml"
    if existing:
        chain.write_bytes(b"<ascmhldirectory/>")
    candidate = tmp_path / "ascmhl_chain.xml.0123456789abcdef.tmp"
    descriptor = ascmhl._create_staging(candidate, chain if existing else None)
    try:
        assert os.get_inheritable(descriptor) is False
    finally:
        os.close(descriptor)
        candidate.unlink()


def test_a_descriptor_that_cannot_be_kept_from_children_is_closed_and_removed(
        tmp_path: Path, monkeypatch):
    """Setting the flag after the open can be refused on its own. The file
    has been created by then and its descriptor handed to no one, so it is
    closed and removed here: left open, it holds the archive's volume busy."""
    import errno

    def refused(_descriptor, _inheritable):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(ascmhl.os, "set_inheritable", refused)

    # With the open flag there is nothing to set, so nothing to refuse.
    candidate = tmp_path / "flagged.tmp"
    descriptor = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    ascmhl._keep_from_children(descriptor, candidate, already=True)
    os.fstat(descriptor)
    os.close(descriptor)

    candidate = tmp_path / "unflagged.tmp"
    descriptor = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    with pytest.raises(PermissionError):
        ascmhl._keep_from_children(descriptor, candidate, already=False)
    with pytest.raises(OSError) as closed:
        os.fstat(descriptor)
    assert closed.value.errno == errno.EBADF
    assert not candidate.exists()


# ------------------------------------------------- C4 directory hashes


def test_c4_directory_hashes_use_the_raw_sha512_bytes():
    """The reference decodes a C4 ID to its 64 bytes before hashing a list of
    them. The expected value is built here from hashlib alone."""
    import hashlib

    first, second = c4_of_bytes(b"one"), c4_of_bytes(b"two")
    raw = b"".join(hashlib.sha512(data).digest()
                   for data in sorted([b"one", b"two"],
                                      key=lambda d: c4_of_bytes(d)))
    assert ascmhl.hash_of_hashes([second, first], "c4") == c4_of_bytes(raw)

    name = "clip.mov"
    assert (ascmhl._structure_entry(name, first, "c4")
            == c4_of_bytes(name.encode() + hashlib.sha512(b"one").digest()))


def test_a_c4_history_is_written_and_verifies_clean(tmp_path: Path):
    job, destination = _offload(
        tmp_path, {"Clips/a.mov": b"aaaa", "Clips/b.mov": b"bbbb"},
        algorithm="c4")
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)

    text = manifest.read_text(encoding="utf-8")
    assert "<c4 " in text and "<directoryhash>" in text
    report = verify.verify_manifest(manifest)
    assert report.passed
    assert report.directories and all(d.ok for d in report.directories)
    assert cli.main(["verify", str(destination), "--quiet"]) == 0


def test_a_tampered_file_still_fails_a_c4_history(tmp_path: Path):
    job, destination = _offload(
        tmp_path, {"Clips/a.mov": b"aaaa", "Clips/b.mov": b"bbbb"},
        algorithm="c4")
    manifest = ascmhl.write_manifest(job, destination, when=WHEN)
    (destination / "Clips" / "b.mov").write_bytes(b"bbbX")

    report = verify.verify_manifest(manifest)

    assert not report.passed
    assert [v.path.name for v in report.failures] == ["b.mov"]


# ------------------------------------------------- generation file writes


def test_a_failed_generation_write_leaves_nothing_under_the_final_name(
        tmp_path: Path, monkeypatch):
    job, destination = _offload(tmp_path, {"a.mov": b"aaaa"})

    def full_disk(_descriptor):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(ascmhl.os, "fsync", full_disk)
    with pytest.raises(OSError):
        ascmhl.write_manifest(job, destination, when=WHEN)

    folder = destination / "ascmhl"
    assert ascmhl.existing_manifests(destination) == []
    assert list(folder.glob("*")) == []


def test_a_failed_classic_mhl_write_leaves_nothing_under_the_final_name(
        tmp_path: Path, monkeypatch):
    from offloader.reports import write_mhl

    job, destination = _offload(tmp_path, {"a.mov": b"aaaa"})
    target = destination / "Reports" / "JobReport.mhl"

    def full_disk(_descriptor):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(ascmhl.os, "fsync", full_disk)
    with pytest.raises(OSError):
        write_mhl(job, target)

    assert list(target.parent.glob("*")) == []


# ------------------------------------------------- mixed algorithms


def test_a_new_algorithm_is_not_a_mismatch_against_an_older_generation(
        tmp_path: Path):
    payloads = {"Clips/a.mov": b"aaaa", "Clips/b.mov": b"bbbb"}
    job, destination = _offload(tmp_path, payloads)
    ascmhl.write_manifest(job, destination, when=WHEN)

    job2, _ = _offload(tmp_path, payloads, algorithm="md5")
    second = ascmhl.write_manifest(job2, destination, when=WHEN)

    assert set(_actions(second).values()) == {"original"}
    assert verify.verify_manifest(second).passed


def test_the_same_algorithm_still_fails_on_a_mismatch(tmp_path: Path):
    job, destination = _offload(tmp_path, {"a.mov": b"aaaa"}, algorithm="md5")
    ascmhl.write_manifest(job, destination, when=WHEN)

    # Replacing is allowed, so the copy itself succeeds and has a digest: the
    # `failed` below is the comparison with the history, not a failed copy.
    job2, _ = _offload(tmp_path, {"a.mov": b"CHANGED"}, algorithm="md5",
                       replace_existing=True)
    assert job2.copy_status == "Verified"
    second = ascmhl.write_manifest(job2, destination, when=WHEN)

    assert _actions(second)["a.mov"] == "failed"


def test_a_format_used_two_generations_ago_is_still_compared(tmp_path: Path):
    """A history that went xxh64, md5, xxh64 has an xxh64 value to hold the
    third generation to. Looking only at the newest generation found none and
    wrote `original` for a file whose content had changed."""
    job, destination = _offload(tmp_path, {"a.mov": b"aaaa", "b.mov": b"bbbb"})
    ascmhl.write_manifest(job, destination, when=WHEN)
    job2, _ = _offload(tmp_path, {"a.mov": b"aaaa", "b.mov": b"bbbb"},
                       algorithm="md5")
    ascmhl.write_manifest(job2, destination, when=WHEN)

    job3, _ = _offload(tmp_path, {"a.mov": b"AAAA", "b.mov": b"bbbb"},
                       replace_existing=True)
    assert job3.copy_status == "Verified"
    third = ascmhl.write_manifest(job3, destination, when=WHEN)

    assert _actions(third) == {"a.mov": "failed", "b.mov": "verified"}


@pytest.mark.parametrize("payload, action", [
    (b"aaaa", "verified"),
    (b"AAAA", "failed"),
])
def test_a_file_the_newest_generation_does_not_list_is_still_compared(
        tmp_path: Path, payload: bytes, action: str):
    """REGRESSION. A destination root shared by two cards has generations that
    list one card's files only. Looking at the newest generation alone found
    no record of the other card's clip, so offloading that card again wrote
    `original` for it: a changed file passed, and an intact one lost its
    `verified`."""
    job, destination = _offload(tmp_path, {"a.mov": b"aaaa"})
    first = ascmhl.write_manifest(job, destination, when=WHEN)
    assert _actions(first) == {"a.mov": "original"}

    other = tmp_path / "other_card"
    other.mkdir()
    (other / "b.mov").write_bytes(b"bbbb")
    job2 = engine.run(other, engine.OffloadOptions(
        destinations=[destination], algorithm="xxh64",
        verification=VerificationMode.FULL, thumbnail_count=0,
        extra_probe=False, job_name="B001"))
    second = ascmhl.write_manifest(job2, destination, when=WHEN)
    assert _actions(second) == {"b.mov": "original"}

    job3, _ = _offload(tmp_path, {"a.mov": payload}, replace_existing=True)
    assert job3.copy_status == "Verified"
    third = ascmhl.write_manifest(job3, destination, when=WHEN)

    assert _actions(third) == {"a.mov": action}


# ------------------------------------------------- bounded manifest reads


def test_read_manifest_hashes_treats_a_refused_manifest_as_unreadable(
        tmp_path: Path):
    manifest = tmp_path / "0001_x.mhl"
    manifest.write_text(
        '<?xml version="1.0"?><!DOCTYPE hashlist [<!ENTITY a "b">]>'
        '<hashlist xmlns="urn:ASC:MHL:v2.0"/>', encoding="utf-8")

    assert ascmhl.read_manifest_hashes(manifest) == {}
    with pytest.raises(ET.ParseError):
        ascmhl.parse_manifest_xml(manifest)


def test_the_word_doctype_in_a_comment_or_a_filename_is_not_a_doctype(
        tmp_path: Path):
    """The refusal comes from the parser, so text that merely mentions a
    doctype is read as the text it is."""
    manifest = tmp_path / "0001_x.mhl"
    manifest.write_text(
        '<?xml version="1.0"?><!-- <!DOCTYPE not one -->'
        '<hashlist xmlns="urn:ASC:MHL:v2.0"><hashes><hash>'
        '<path>notes &lt;!DOCTYPE&gt;.txt</path><md5>00</md5>'
        '</hash></hashes></hashlist>', encoding="utf-8")

    assert ascmhl.read_manifest_hashes(manifest) == {
        "notes <!DOCTYPE>.txt": {"md5": "00"}}


def test_a_manifest_is_read_in_pieces_up_to_the_limit(tmp_path: Path, monkeypatch):
    manifest = tmp_path / "0001_x.mhl"
    body = ('<?xml version="1.0"?><hashlist xmlns="urn:ASC:MHL:v2.0">'
            + "<!-- padding -->" * 100 + "</hashlist>")
    manifest.write_text(body, encoding="utf-8")

    monkeypatch.setattr(ascmhl, "MAX_MANIFEST_BYTES", len(body))
    assert ascmhl.parse_manifest_xml(manifest).tag.endswith("hashlist")
    monkeypatch.setattr(ascmhl, "MAX_MANIFEST_BYTES", len(body) - 1)
    with pytest.raises(ET.ParseError, match="larger than"):
        ascmhl.parse_manifest_xml(manifest)
