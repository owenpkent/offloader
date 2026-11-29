"""Regression tests for ways a "Verified" verdict, or a passing `verify`, could
be wrong about what is at the destination.

Each test reproduces one finding from a private review of the fuzz-edges
branch, on synthetic data only, and fails against the code before its fix.
The bar is the one in AGENTS.md: someone may reformat a card because this tool
said Verified, so a failed, missing or unchecked file must never disappear
into a success verdict, and an existing good copy must never be replaced by
something else.
"""

from __future__ import annotations

import datetime as _dt
import os
import platform
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from offloader import ascmhl, cli, engine, longpath, verify
from offloader import reports as reports_mod
from offloader.hashers import get_algorithm, hash_file
from offloader.models import FileStatus, MediaInfo, VerificationMode
from offloader.reports.mhl import write_mhl

WINDOWS = platform.system() == "Windows"


def _options(dest: Path | list[Path], **overrides) -> engine.OffloadOptions:
    defaults = dict(
        destinations=dest if isinstance(dest, list) else [dest],
        algorithm="xxh3-64",
        verification=VerificationMode.FULL,
        thumbnail_count=0,
        extra_probe=False,
    )
    defaults.update(overrides)
    return engine.OffloadOptions(**defaults)


def _card(tmp_path: Path, files: dict[str, bytes], name: str = "A001") -> Path:
    root = tmp_path / name
    for relative, data in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _offload(*args: str) -> int:
    """Exit codes are compared as literals on purpose: they are a documented
    contract (README), and a format script keys off the numbers."""
    return cli.main(["offload", *args, "--no-probe", "--quiet", "--retries", "1"])


def _flip_one_byte(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0xFF
    path.write_bytes(bytes(data))


def _fail_reads_of(monkeypatch, name: str) -> None:
    """Make every read of the source file called `name` fail, as a card with
    an unreadable clip does. Partials and destinations are unaffected."""
    real = longpath.open_binary

    def failing(path, mode="rb"):
        if "r" in mode and str(path).endswith(name):
            raise PermissionError(13, "Access is denied", str(path))
        return real(path, mode)

    monkeypatch.setattr(longpath, "open_binary", failing)


# ------------------------------------------------- P1: a failed file in the MHL


@pytest.mark.parametrize("report", ["mhl", "ascmhl"])
def test_a_failed_copy_stays_in_the_manifest_so_verify_fails(
        tmp_path, monkeypatch, capsys, report):
    """The manifest used to list only the files that copied, so `verify` on a
    destination missing a clip said "VERIFIED - safe to erase the source"."""
    card = _card(tmp_path, {"Clips/A002_C001.mov": os.urandom(5000),
                            "Clips/BAD_C002.mov": os.urandom(6000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "BAD_C002.mov")
        assert _offload("--source", str(card), "--dest", str(dest),
                        "--report", report) == 1
    capsys.readouterr()

    assert cli.main(["verify", str(dest), "--quiet"]) == 1
    out = capsys.readouterr().out
    assert "safe to erase" not in out.replace("do not erase", "")
    assert "BAD_C002.mov" in out


def test_a_cancelled_job_manifest_lists_what_it_never_reached(tmp_path):
    card = _card(tmp_path, {f"C{n:03d}.mov": os.urandom(3000) for n in range(1, 4)})
    dest = tmp_path / "dst"
    control = engine.JobControl()

    def cancel_after_first(event: engine.ProgressEvent) -> None:
        if event.file_index >= 1:
            control.cancel()

    job = engine.run(card, _options(dest), cancel_after_first, control)
    assert job.cancelled
    manifest = write_mhl(job, dest / "A001_Reports" / "JobReport.mhl")
    report = verify.verify_manifest(manifest)
    assert not report.passed, report.summary()


# ----------------------------------------- P1: skip-existing keeps the manifest


def test_a_skip_existing_rerun_never_overwrites_the_earlier_manifest(
        tmp_path, capsys):
    """A rerun used to overwrite JobReport.mhl with one listing only what it
    copied, so a corrupt same-size copy it skipped verified clean."""
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(5000),
                            "Clips/C002.mov": os.urandom(5000)})
    dest = tmp_path / "dst"
    assert _offload("--source", str(card), "--dest", str(dest),
                    "--report", "mhl") == 0
    first = dest / "A001_Reports" / "JobReport.mhl"
    original = first.read_bytes()

    _flip_one_byte(dest / "Clips" / "C001.mov")          # same size, wrong bytes
    (card / "Clips" / "C003.mov").write_bytes(os.urandom(4000))
    rerun = _offload("--source", str(card), "--dest", str(dest), "--report", "mhl",
                     "--skip-existing")
    capsys.readouterr()

    assert first.read_bytes() == original
    assert len(verify.find_manifests(dest)) == 2
    assert cli.main(["verify", str(dest), "--quiet"]) == 1
    out = capsys.readouterr().out
    assert "MISMATCH" in out and "C001.mov" in out
    assert rerun == 4      # skipped files were not verified: Incomplete


def test_a_reused_report_dir_gets_a_numbered_manifest(tmp_path, capsys):
    card = _card(tmp_path, {"C001.mov": os.urandom(3000)})
    dest = tmp_path / "dst"
    paperwork = dest / "paperwork"
    for _ in range(2):
        _offload("--source", str(card), "--dest", str(dest), "--report", "mhl",
                 "--report-dir", str(paperwork))
    assert (paperwork / "JobReport.mhl").is_file()
    assert (paperwork / "JobReport-2.mhl").is_file()
    assert "JobReport-2.mhl" in capsys.readouterr().err


# ------------------------- P2: a later manifest answers an earlier unhashed one


def _report_for(reports: list[verify.VerifyReport], manifest: Path) -> verify.VerifyReport:
    return next(r for r in reports if r.manifest.resolve() == manifest.resolve())


@pytest.mark.parametrize("rerun_flags", [[], ["--skip-existing"]])
def test_a_successful_rerun_supersedes_the_failed_runs_unhashed_entry(
        tmp_path, monkeypatch, capsys, rerun_flags):
    """The failed run's manifest kept failing `verify` until the operator
    deleted it by hand, even after a rerun had copied and verified the file."""
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(5000),
                            "Clips/BAD_C002.mov": os.urandom(6000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "BAD_C002.mov")
        assert _offload("--source", str(card), "--dest", str(dest),
                        "--report", "mhl") == 1
    rerun = _offload("--source", str(card), "--dest", str(dest),
                     "--report", "mhl", *rerun_flags)
    assert rerun == (4 if rerun_flags else 0)
    capsys.readouterr()

    first = dest / "A001_Reports" / "JobReport.mhl"
    second = dest / "A001_Reports-2" / "JobReport.mhl"
    assert cli.main(["verify", str(dest), "--quiet"]) == 0
    out = capsys.readouterr().out
    assert "safe to erase the source" in out
    assert "superseded" in out and "BAD_C002.mov" in out
    assert f"superseded by {second}" in out

    report = _report_for(verify.verify_tree(dest), first)
    assert report.passed
    assert [v.path.name for v in report.superseded] == ["BAD_C002.mov"]
    assert "with no hash here matched a later manifest" in report.summary()


def test_a_corrupted_copy_is_caught_even_when_a_later_manifest_lists_it_unhashed(
        tmp_path, monkeypatch, capsys):
    """Supersession runs one way only: a hashed entry is never answered by a
    later manifest, so a copy corrupted since cannot hide behind a rerun that
    could not read its source."""
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(5000),
                            "Clips/C002.mov": os.urandom(6000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C002.mov")
        assert _offload("--source", str(card), "--dest", str(dest),
                        "--report", "mhl") == 1
    _flip_one_byte(dest / "Clips" / "C001.mov")          # same size, wrong bytes
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C001.mov")
        assert _offload("--source", str(card), "--dest", str(dest),
                        "--report", "mhl") == 1
    capsys.readouterr()

    assert cli.main(["verify", str(dest), "--quiet"]) == 1
    out = capsys.readouterr().out
    assert "do not erase" in out
    assert "MISMATCH" in out and "C001.mov" in out
    # The other direction still works in the same tree, so this is the guard
    # holding rather than supersession being off.
    assert "superseded" in out and "C002.mov" in out

    reports = verify.verify_tree(dest)
    first = _report_for(reports, dest / "A001_Reports" / "JobReport.mhl")
    second = _report_for(reports, dest / "A001_Reports-2" / "JobReport.mhl")
    assert [(v.path.name, v.result) for v in first.failures] == [
        ("C001.mov", verify.EntryResult.MISMATCH)]
    assert [v.path.name for v in first.superseded] == ["C002.mov"]
    # The rerun's own unhashed entry is not answered by the older hashed one.
    assert [(v.path.name, v.result) for v in second.failures] == [
        ("C001.mov", verify.EntryResult.NO_CHECKSUM)]
    assert not second.superseded


def test_a_manifest_for_a_different_destination_root_does_not_supersede(
        tmp_path, monkeypatch, capsys):
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(5000),
                            "Clips/C002.mov": os.urandom(6000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C001.mov")
        _fail_reads_of(patch, "C002.mov")
        assert _offload("--source", str(card), "--dest", str(dest),
                        "--report", "mhl") == 1
    # A separate job whose root is dst/Clips hashes the same file on disk.
    other = _card(tmp_path, {"C001.mov": (card / "Clips" / "C001.mov").read_bytes()},
                  name="B001")
    assert _offload("--source", str(other), "--dest", str(dest / "Clips"),
                    "--report", "mhl") == 0
    # And a rerun of the first job, for the first root, copies only C002.
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C001.mov")
        assert _offload("--source", str(card), "--dest", str(dest),
                        "--report", "mhl") == 1
    capsys.readouterr()

    first = dest / "A001_Reports" / "JobReport.mhl"
    elsewhere = dest / "Clips" / "B001_Reports" / "JobReport.mhl"
    rerun = dest / "A001_Reports-2" / "JobReport.mhl"
    reports = verify.verify_tree(dest)
    assert _report_for(reports, elsewhere).passed
    report = _report_for(reports, first)
    assert [v.path.name for v in report.failures] == ["C001.mov"]
    assert [(v.path.name, v.superseded_by) for v in report.superseded] == [
        ("C002.mov", rerun)]

    assert cli.main(["verify", str(dest), "--quiet"]) == 1
    out = capsys.readouterr().out
    assert f"superseded by {elsewhere}" not in out
    assert f"superseded by {rerun}" in out


SAME = "2026-10-11T12:00:00+00:00"
EARLIER = "2026-10-11T11:00:00+00:00"
#: The source clip's modification date, as the writer records it per entry.
SHOT = "2026-10-10T09:30:00+00:00"


def _classic_manifest(path: Path, finished: str, entries: dict[str, str | None],
                      *, size: int | None = 3000, modified: str | None = SHOT,
                      name: str | None = None) -> Path:
    """A hand-written MHL 1.1 file, so the timestamps are exactly as given.

    Every entry records `size` and `modified` as the source file's, which is
    what the real writer does; `None` leaves the element out."""
    tag = get_algorithm("xxh3-64").mhl_tag
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(
        f"<hash><file>{relative}</file>"
        + (f"<size>{size}</size>" if size is not None else "")
        + (f"<lastmodificationdate>{modified}</lastmodificationdate>"
           if modified is not None else "")
        + (f"<{tag}>{digest}</{tag}>" if digest else "")
        + "</hash>"
        for relative, digest in entries.items())
    job = f"<name>{name}</name>" if name is not None else ""
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?><hashlist version="1.1">'
        f"<creatorinfo>{job}<startdate>{finished}</startdate>"
        f"<finishdate>{finished}</finishdate></creatorinfo>{rows}</hashlist>",
        encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "first_name, first_at, first_hashed, second_name, second_at, second_hashed, "
    "passes",
    [
        # Equal timestamps: the numbering decides, so -2 is the later run.
        ("A001_Reports", SAME, False, "A001_Reports-2", SAME, True, True),
        ("A001_Reports", SAME, True, "A001_Reports-2", SAME, False, False),
        # Timestamps decide when they differ, whatever the names say.
        ("A001_Reports", SAME, True, "A001_Reports-2", EARLIER, False, True),
        ("A001_Reports", EARLIER, True, "A001_Reports-2", SAME, False, False),
        # Equal timestamps and no shared numbering: nothing is known to be
        # newer, so the unhashed entry keeps failing.
        ("A001_Reports", SAME, False, "B001_Reports", SAME, True, False),
        ("B001_Reports", SAME, True, "A001_Reports", SAME, False, False),
    ])
def test_which_manifest_is_newer_comes_from_its_timestamp_then_its_number(
        tmp_path, capsys, first_name, first_at, first_hashed, second_name,
        second_at, second_hashed, passes):
    dest = tmp_path / "dst"
    clip = dest / "Clips" / "C001.mov"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(os.urandom(3000))
    digest = hash_file(clip, "xxh3-64")
    relative = "../Clips/C001.mov"
    _classic_manifest(dest / first_name / "JobReport.mhl", first_at,
                      {relative: digest if first_hashed else None})
    _classic_manifest(dest / second_name / "JobReport.mhl", second_at,
                      {relative: digest if second_hashed else None})

    assert cli.main(["verify", str(dest), "--quiet"]) == (0 if passes else 1)
    out = capsys.readouterr().out
    assert ("superseded by" in out) is passes


def test_supersession_uses_the_numbered_manifest_name_in_one_folder(tmp_path):
    """A reused `--report-dir` numbers the file rather than the folder."""
    dest = tmp_path / "dst"
    clip = dest / "C001.mov"
    dest.mkdir()
    clip.write_bytes(os.urandom(3000))
    digest = hash_file(clip, "xxh3-64")
    paperwork = dest / "paperwork_Reports"
    later = _classic_manifest(paperwork / "JobReport-2.mhl", SAME,
                              {"../C001.mov": digest})
    earlier = _classic_manifest(paperwork / "JobReport.mhl", SAME,
                                {"../C001.mov": None})

    reports = verify.verify_tree(dest)
    assert all(r.passed for r in reports)
    (verdict,) = _report_for(reports, earlier).superseded
    assert verdict.superseded_by == later


# --------------------------------------------- P1: unlistable directories fail


def test_a_directory_that_cannot_be_listed_fails_the_job(tmp_path, monkeypatch):
    card = _card(tmp_path, {"Clips/C001.mov": b"a" * 100,
                            "Locked/C002.mov": b"b" * 100})
    locked = card / "Locked"
    real = os.scandir

    def refusing(path=".", *args):
        if os.path.normcase(str(path)).endswith(os.path.normcase("Locked")):
            raise PermissionError(13, "Access is denied", str(path))
        return real(path, *args)

    monkeypatch.setattr(os, "scandir", refusing)
    job = engine.run(card, _options(tmp_path / "dst"))
    monkeypatch.undo()

    assert job.final_status == "Failed"
    assert [p.path for p in job.scan_errors] == [locked]
    assert "Locked" in job.notes


def test_a_listing_that_fails_part_way_fails_the_job(tmp_path, monkeypatch):
    card = _card(tmp_path, {"Clips/C001.mov": b"a" * 100,
                            "Bad/C002.mov": b"b" * 100})
    real = os.scandir

    class Breaks:
        def __init__(self, path):
            self._path = path

        def __iter__(self):
            return self

        def __next__(self):
            raise OSError(5, "I/O error", str(self._path))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def close(self):
            return None

    def flaky(path=".", *args):
        if os.path.normcase(str(path)).endswith(os.path.normcase("Bad")):
            return Breaks(path)
        return real(path, *args)

    monkeypatch.setattr(os, "scandir", flaky)
    job = engine.run(card, _options(tmp_path / "dst"))
    monkeypatch.undo()
    assert job.final_status == "Failed"
    assert job.scan_errors and job.scan_errors[0].path.name == "Bad"


@pytest.mark.skipif(not WINDOWS, reason="uses an NTFS deny ACE")
def test_an_acl_locked_directory_fails_the_offload_and_verify(tmp_path, capsys):
    card = _card(tmp_path, {"Clips/A001_C001.mov": os.urandom(5000),
                            "Locked/A001_C002.mov": os.urandom(7000)})
    locked = card / "Locked"
    user = os.environ.get("USERNAME", "")
    denied = subprocess.run(["icacls", str(locked), "/deny", f"{user}:(RD)"],
                            capture_output=True, text=True)
    try:
        if denied.returncode != 0:
            pytest.skip(f"icacls failed: {denied.stdout} {denied.stderr}")
        try:
            os.listdir(locked)
            pytest.skip("the deny ACE did not stop listing (elevated session?)")
        except PermissionError:
            pass
        dest = tmp_path / "dst"
        code = _offload("--source", str(card), "--dest", str(dest), "--report", "mhl")
        err = capsys.readouterr().err
        assert code == 1
        assert "Locked" in err
        assert cli.main(["verify", str(dest), "--quiet"]) == 1
    finally:
        subprocess.run(["icacls", str(locked), "/remove:d", user],
                       capture_output=True, text=True)


# ------------------------------------- P2: names Win32 rewrites are literal


@pytest.mark.skipif(not WINDOWS, reason="Win32 name rewriting is Windows-only")
def test_names_win32_would_rewrite_are_copied_as_themselves(tmp_path, capsys):
    """`clip.mov.` used to open `clip.mov`, so the wrong bytes were read and
    certified; `NUL` read as an empty device and left a partial behind."""
    card = _card(tmp_path, {"B/clip.mov": b"A" * 1000})
    odd = {"clip.mov.": b"Z" * 3000, "clip.mov ": b"S" * 2000, "NUL": b"N" * 500}
    for name, data in odd.items():
        with open("\\\\?\\" + str(card / "B" / name), "wb") as handle:
            handle.write(data)
    dest = tmp_path / "dst"
    try:
        assert _offload("--source", str(card), "--dest", str(dest),
                        "--report", "mhl") == 0
        listing = os.listdir("\\\\?\\" + str(dest / "B"))
        assert sorted(listing) == sorted(["clip.mov", *odd]), listing
        for name, data in {**odd, "clip.mov": b"A" * 1000}.items():
            with open("\\\\?\\" + str(dest / "B" / name), "rb") as handle:
                assert handle.read() == data, name
        assert cli.main(["verify", str(dest), "--quiet"]) == 0
    finally:
        for root in (card, dest):
            for name in odd:
                try:
                    os.remove("\\\\?\\" + str(root / "B" / name))
                except OSError:
                    pass


# ------------------------------------------ P2: junctions are never followed


@pytest.mark.skipif(not WINDOWS, reason="directory junctions are Windows-only")
def test_a_junction_listed_before_its_target_does_not_claim_it(tmp_path):
    card = _card(tmp_path, {"Z_real/C001.mov": os.urandom(4000)})
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(card / "A_alias"), str(card / "Z_real")],
        capture_output=True, text=True)
    if made.returncode != 0:
        pytest.skip(f"could not create a junction: {made.stderr.strip()}")

    dest = tmp_path / "dst"
    job = engine.run(card, _options(dest))

    # The real folder is copied under its own name; the alias was not entered,
    # so the job cannot read Verified (see the skipped-link test below).
    assert job.final_status == "Failed"
    assert (dest / "Z_real" / "C001.mov").read_bytes() == \
        (card / "Z_real" / "C001.mov").read_bytes()
    assert not (dest / "A_alias").exists()
    assert any("A_alias" in warning for warning in job.warnings)


def test_report_exit_code_matches_a_failed_verdict_for_unlisted_folders(
        tmp_path, monkeypatch, capsys):
    """`report` looked only at FAILED files, so a source folder that could not
    be listed (or a skipped link) exited 0 while the report said Failed."""
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(3000),
                            "Alias/C002.mov": os.urandom(2000)})
    real = engine._is_directory_link
    monkeypatch.setattr(engine, "_is_directory_link",
                        lambda path: Path(path).name == "Alias" or real(path))
    code = cli.main(["report", "--source", str(card), "--report-dir",
                     str(tmp_path / "paperwork"), "--no-probe", "--quiet"])
    assert code == 1
    assert "Alias" in capsys.readouterr().err


def test_a_skipped_link_fails_the_job_the_cli_and_verify(tmp_path, monkeypatch,
                                                        capsys):
    """A link is not entered, so nothing under it is copied. That is a folder
    left out, exactly like one that could not be listed: it must not read
    Verified, the CLI must not exit 0, and the manifest must carry an unhashed
    entry so `verify` fails too."""
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(3000),
                            "Alias/C002.mov": os.urandom(2000)})
    real = engine._is_directory_link
    monkeypatch.setattr(engine, "_is_directory_link",
                        lambda path: Path(path).name == "Alias" or real(path))
    dest = tmp_path / "dst"
    code = _offload("--source", str(card), "--dest", str(dest), "--report", "mhl")
    err = capsys.readouterr().err
    assert code == 1
    assert "Alias" in err
    assert not (dest / "Alias").exists()
    assert cli.main(["verify", str(dest), "--quiet"]) == 1


# ------------------------- P2: a source holding <job>_Reports is not overwritten


def test_reports_never_land_on_a_copied_reports_folder(tmp_path, capsys):
    card = _card(tmp_path, {
        "Clips/C001.mov": os.urandom(3000),
        "A001_Reports/clip.txt": b"shuttle notes",
        "A001_Reports/JobReport.mhl": b"<hashlist>the shuttle's manifest</hashlist>",
        "A001_Reports/JobReport.csv": b"shuttle,csv\n",
    })
    dest = tmp_path / "dst"
    assert _offload("--source", str(card), "--dest", str(dest),
                    "--report", "mhl,csv") == 0
    for name in ("clip.txt", "JobReport.mhl", "JobReport.csv"):
        assert (dest / "A001_Reports" / name).read_bytes() == \
            (card / "A001_Reports" / name).read_bytes(), name
    assert (dest / "A001_Reports-2" / "JobReport.mhl").is_file()
    assert "A001_Reports-2" in capsys.readouterr().err
    assert cli.main(["verify", str(dest / "A001_Reports-2" / "JobReport.mhl"),
                     "--quiet"]) == 0


# ---------------------------------------- P2: report failures are not success


def test_a_report_failure_exits_non_zero_and_is_on_the_job(tmp_path, monkeypatch,
                                                          capsys):
    card = _card(tmp_path, {"C001.mov": os.urandom(3000)})

    def broken(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setitem(reports_mod.WRITERS, "mhl", broken)
    code = _offload("--source", str(card), "--dest", str(tmp_path / "dst"),
                    "--report", "mhl,csv")
    captured = capsys.readouterr()
    assert code == 5
    assert "REPORT(S) FAILED" in captured.err
    assert "reports failed" in captured.out

    job = engine.run(card, _options(tmp_path / "dst2"))
    reports_mod.paperwork.write_reports(job, ["mhl"])
    assert job.report_failures
    assert job.final_status == "Verified, reports failed"


def test_the_gui_runner_records_report_failures(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6", reason="GUI extra not installed")
    from PySide6.QtWidgets import QApplication

    from offloader.gui import worker
    from offloader.presets import Preset

    QApplication.instance() or QApplication([])
    card = _card(tmp_path, {"C001.mov": os.urandom(3000)})
    dest = tmp_path / "dst"

    def broken(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setitem(reports_mod.WRITERS, "mhl", broken)
    preset = Preset(name="t", destinations=[str(dest)], reports=["mhl"],
                    thumbnail_count=0)
    item = worker.QueueItem(identifier=1, source=card, name="A001", preset=preset)
    job = engine.run(card, _options(dest, job_name="A001"))
    runner = worker._Runner(item)
    runner._write_reports(job, preset)
    item.job, item.state = job, worker.JobState.DONE

    assert "reports failed" in item.status_text
    assert job.report_failures


# ------------------------------- P2: never replace a differing existing file


def test_a_different_card_never_replaces_an_existing_verified_file(tmp_path):
    relative = "DCIM/100CANON/IMG_0001.CR3"
    card_a = _card(tmp_path, {relative: b"A" * 4096}, name="cardA")
    card_b = _card(tmp_path, {relative: b"B" * 4096}, name="cardB")
    dest = tmp_path / "dst"
    target = dest / relative

    assert engine.run(card_a, _options(dest)).final_status == "Verified"
    second = engine.run(card_b, _options(dest))

    assert second.final_status == "Failed"
    error = second.files[0].destinations[0].error
    assert "different content" in error and "--replace-existing" in error
    assert target.read_bytes() == b"A" * 4096
    assert not list(dest.rglob("*.offloader-partial"))

    # The same card again is harmless and still verifies.
    assert engine.run(card_a, _options(dest)).final_status == "Verified"
    # Asked for explicitly, the replacement happens.
    forced = engine.run(card_b, _options(dest, replace_existing=True))
    assert forced.final_status == "Verified"
    assert target.read_bytes() == b"B" * 4096


def test_the_cli_takes_replace_existing(tmp_path):
    args = cli.build_parser().parse_args(
        ["offload", "--source", "s", "--dest", "d", "--replace-existing"])
    assert cli._options_from(args, [Path("d")]).replace_existing is True


# ------------------------------- P2: every destination has its own manifest


def test_each_destination_verifies_on_its_own_with_report_dir_in_the_second(
        tmp_path, capsys):
    card = _card(tmp_path, {"C001.mov": os.urandom(5000)})
    d0, d1 = tmp_path / "d0", tmp_path / "d1"
    assert _offload("--source", str(card), "--dest", str(d0), "--dest", str(d1),
                    "--report", "mhl,csv",
                    "--report-dir", str(d1 / "A001_Reports")) == 0
    assert (d0 / "A001_Reports" / "JobReport.mhl").is_file()
    listed = [node.text for node in
              ET.parse(d1 / "A001_Reports" / "JobReport.mhl").getroot().iter("file")]
    assert listed == ["../C001.mov"], listed

    assert cli.main(["verify", str(d0), "--quiet"]) == 0
    assert cli.main(["verify", str(d1), "--quiet"]) == 0
    _flip_one_byte(d1 / "C001.mov")
    capsys.readouterr()
    assert cli.main(["verify", str(d1), "--quiet"]) == 1
    assert cli.main(["verify", str(d0), "--quiet"]) == 0


# ------------------------------------------------------- P3: exit codes


def test_an_empty_source_exits_incomplete(tmp_path):
    card = _card(tmp_path, {})
    assert _offload("--source", str(card), "--dest", str(tmp_path / "dst"),
                    "--report", "csv") == 4


def test_an_all_skipped_rerun_exits_incomplete(tmp_path):
    card = _card(tmp_path, {"C001.mov": os.urandom(3000)})
    dest = tmp_path / "dst"
    assert _offload("--source", str(card), "--dest", str(dest), "--report", "csv") == 0
    assert _offload("--source", str(card), "--dest", str(dest), "--report", "csv",
                    "--skip-existing") == 4


# ---------------------------------------- P3: verify scans the managed root


def test_verify_reports_files_beside_a_one_entry_manifest(tmp_path):
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    job = engine.run(card, _options(dest))
    manifest = write_mhl(job, dest / "A001_Reports" / "JobReport.mhl")
    (dest / "Clips" / "C002.mov").write_bytes(b"not in the manifest")
    (dest / "Other").mkdir()
    (dest / "Other" / "C003.mov").write_bytes(b"nor this")

    report = verify.verify_manifest(manifest)
    names = sorted(p.name for p in report.unlisted)
    assert names == ["C002.mov", "C003.mov"], names
    assert report.passed          # unlisted files are diagnostic, not failures


# ------------------------------------- P3: a file vanishing mid-job is one file


def test_a_file_that_vanishes_after_the_scan_fails_alone(tmp_path):
    card = _card(tmp_path, {f"C{n:03d}.mov": os.urandom(3000) for n in range(1, 4)})
    doomed = card / "C002.mov"

    def delete_during_first(event: engine.ProgressEvent) -> None:
        if event.file_index == 0 and doomed.exists():
            doomed.unlink()

    job = engine.run(card, _options(tmp_path / "dst"), delete_during_first)

    by_name = {entry.name: entry for entry in job.files}
    assert by_name["C002.mov"].status is FileStatus.FAILED
    assert "vanished" in by_name["C002.mov"].destinations[0].error
    assert by_name["C003.mov"].status is FileStatus.VERIFIED
    assert job.final_status == "Failed"


# --------------------------------------- P3: thumbnails per clip, not per stem


def test_same_named_clips_in_different_folders_keep_their_own_thumbnails(
        tmp_path, monkeypatch):
    from offloader import probe as probe_mod
    from offloader import thumbs

    card = _card(tmp_path, {"A/C001.mov": b"first take" * 100,
                            "B/C001.mov": b"second take" * 100})
    video = MediaInfo(width=1920, height=1080, duration_sec=10.0)
    monkeypatch.setattr(probe_mod, "probe", lambda _path: video)
    monkeypatch.setattr(thumbs, "ffmpeg_path", lambda: "ffmpeg")

    def fake_ffmpeg(command, **_kwargs):
        source, target = command[command.index("-i") + 1], command[-1]
        Path(target).write_text(source, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(thumbs.subprocess, "run", fake_ffmpeg)
    job = engine.run(card, _options(tmp_path / "dst", extra_probe=True,
                                    thumbnail_count=2))

    first, second = job.files
    assert first.thumbnails and second.thumbnails
    assert not set(first.thumbnails) & set(second.thumbnails)
    for entry in job.files:
        for picture in entry.thumbnails:
            drawn_from = Path(picture.read_text(encoding="utf-8"))
            assert drawn_from.parent.name == entry.source.parent.name


# ------------------------------- P3: ASC MHL previous digest case-insensitive


def test_an_uppercase_previous_digest_still_labels_the_file_verified(tmp_path):
    card = _card(tmp_path, {"C001.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    job = engine.run(card, _options(dest, algorithm="xxh64"))
    first = ascmhl.write_manifest(job, dest)
    namespace = f"{{{ascmhl.NAMESPACE}}}"
    tree = ET.parse(first)
    for element in tree.getroot().iter(f"{namespace}xxh64"):
        if element.get("action"):
            element.text = element.text.upper()
    text = ET.tostring(tree.getroot(), encoding="unicode")
    first.write_text(text, encoding="utf-8")

    second = ascmhl.write_manifest(job, dest)
    actions = [element.get("action")
               for element in ET.parse(second).getroot().iter(f"{namespace}xxh64")
               if element.get("action")]
    assert actions == ["verified"]


# ------------------------- --verify none: skipped-only and empty are incomplete


def test_verify_none_skipped_only_and_empty_runs_are_incomplete(tmp_path):
    """`copy_status` returned "Copied" with no files, or when every file was
    skipped on size alone, so `exit_code` said OK where its own comment says
    such runs are incomplete."""
    card = _card(tmp_path, {"C001.mov": os.urandom(3000)})
    dest = tmp_path / "dst"
    first = engine.run(card, _options(dest, verification=VerificationMode.NONE))
    assert first.copy_status == "Copied"
    assert cli.exit_code(first) == 0

    again = engine.run(card, _options(dest, verification=VerificationMode.NONE,
                                      skip_existing=True))
    assert [f.status for f in again.files] == [FileStatus.SKIPPED]
    assert again.copy_status == "Incomplete"
    assert cli.exit_code(again) == cli.EXIT_INCOMPLETE

    nothing = tmp_path / "nothing"
    nothing.mkdir()
    empty = engine.run(nothing, _options(tmp_path / "dst2",
                                         verification=VerificationMode.NONE))
    assert empty.files == []
    assert empty.copy_status == "Incomplete"
    assert cli.exit_code(empty) == cli.EXIT_INCOMPLETE


def test_verify_none_with_some_files_skipped_is_incomplete(tmp_path):
    """One newly copied file made the whole run read "Copied" and exit 0,
    though the rest were skipped on size alone. The verified modes call the
    same run Incomplete; `none` has to as well."""
    card = _card(tmp_path, {"C001.mov": os.urandom(3000)})
    dest = tmp_path / "dst"
    engine.run(card, _options(dest, verification=VerificationMode.NONE))

    (card / "C002.mov").write_bytes(os.urandom(3000))
    mixed = engine.run(card, _options(dest, verification=VerificationMode.NONE,
                                      skip_existing=True))
    assert sorted(f.status.name for f in mixed.files) == ["COPIED", "SKIPPED"]
    assert mixed.copy_status == "Incomplete"
    assert cli.exit_code(mixed) == cli.EXIT_INCOMPLETE


# ------------------- P3: a rerun's files supersede an unlistable-folder marker


def _first_run_with_alias_skipped(tmp_path, monkeypatch, capsys):
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(3000),
                            "Alias/C002.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        real = engine._is_directory_link
        patch.setattr(engine, "_is_directory_link",
                      lambda path: Path(path).name == "Alias" or real(path))
        assert _offload("--source", str(card), "--dest", str(dest),
                        "--report", "mhl") == 1
    capsys.readouterr()
    return card, dest


def test_a_rerun_listing_files_under_a_folder_marker_supersedes_it(
        tmp_path, monkeypatch, capsys):
    """The marker sits at the folder's path; a rerun lists the files inside
    it, never the folder, so the old manifest failed `verify` forever."""
    card, dest = _first_run_with_alias_skipped(tmp_path, monkeypatch, capsys)
    assert cli.main(["verify", str(dest), "--quiet"]) == 1
    assert _offload("--source", str(card), "--dest", str(dest),
                    "--report", "mhl") == 0
    capsys.readouterr()

    assert cli.main(["verify", str(dest), "--quiet"]) == 0
    first = dest / "A001_Reports" / "JobReport.mhl"
    report = _report_for(verify.verify_tree(dest), first)
    assert report.passed
    assert [v.path.name for v in report.superseded] == ["Alias"]


def test_a_folder_marker_is_not_superseded_while_something_under_it_is_unresolved(
        tmp_path, monkeypatch, capsys):
    card, dest = _first_run_with_alias_skipped(tmp_path, monkeypatch, capsys)
    (card / "Alias" / "C003.mov").write_bytes(os.urandom(1500))
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C003.mov")
        assert _offload("--source", str(card), "--dest", str(dest),
                        "--report", "mhl") == 1
    capsys.readouterr()

    first = dest / "A001_Reports" / "JobReport.mhl"
    report = _report_for(verify.verify_tree(dest), first)
    assert not report.passed
    assert not report.superseded


# --------------- P1: a later job answers only its own card's unhashed entries


def test_a_different_cards_clip_at_the_same_path_does_not_supersede(
        tmp_path, monkeypatch, capsys):
    """Card A001's clip failed to read, so its manifest lists it unhashed. Card
    A002, offloaded into the same root under the same job name, has its own
    clip at the same relative path, of the same size. Its manifest used to
    answer A001's entry, and the tree read VERIFIED with A001's clip never
    copied."""
    first_card = _card(tmp_path, {"Clips/C0001.MXF": os.urandom(4000),
                                  "Clips/C0002.MXF": os.urandom(3000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C0001.MXF")
        assert _offload("--source", str(first_card), "--dest", str(dest),
                        "--report", "mhl") == 1
    second_card = _card(tmp_path, {"Clips/C0001.MXF": os.urandom(4000)},
                        name="A002")
    clip = second_card / "Clips" / "C0001.MXF"
    shot = (first_card / "Clips" / "C0001.MXF").stat().st_mtime
    os.utime(clip, (shot + 3600, shot + 3600))
    assert _offload("--source", str(second_card), "--dest", str(dest),
                    "--report", "mhl", "--name", "A001") == 0
    capsys.readouterr()

    first = dest / "A001_Reports" / "JobReport.mhl"
    report = _report_for(verify.verify_tree(dest), first)
    assert [(v.path.name, v.result) for v in report.failures] == [
        ("C0001.MXF", verify.EntryResult.NO_CHECKSUM)]
    assert not report.superseded
    assert cli.main(["verify", str(dest), "--quiet"]) == 1
    assert "do not erase" in capsys.readouterr().out


# The older entry has no hash; the newer one hashed the file and it matched.
# Only the recorded size and source modification date differ between cases.
OFFSET = "2026-10-10T11:30:00+02:00"     # SHOT, written with another offset
NAIVE = "2026-10-10T09:30:00"            # SHOT's wall clock, no offset


@pytest.mark.parametrize(
    "older_size, older_modified, newer_size, newer_modified, passes",
    [
        (3000, SHOT, 3000, SHOT, True),
        (3000, SHOT, 3000, OFFSET, True),
        (3000, SHOT, 3001, SHOT, False),
        (3000, SHOT, 3000, "2026-10-10T09:30:02+00:00", False),
        (3000, SHOT, 3000, NAIVE, False),
        (None, SHOT, 3000, SHOT, False),
        (3000, None, 3000, SHOT, False),
        (3000, SHOT, None, SHOT, False),
        (3000, SHOT, 3000, None, False),
        (3000, "not a date", 3000, "not a date", False),
    ])
def test_an_unhashed_entry_is_superseded_only_by_the_same_source_file(
        tmp_path, older_size, older_modified, newer_size, newer_modified, passes):
    dest = tmp_path / "dst"
    clip = dest / "Clips" / "C0001.MXF"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(os.urandom(3000))
    relative = "../Clips/C0001.MXF"
    older = _classic_manifest(dest / "A001_Reports" / "JobReport.mhl", EARLIER,
                              {relative: None}, size=older_size,
                              modified=older_modified, name="A001")
    _classic_manifest(dest / "A002_Reports" / "JobReport.mhl", SAME,
                      {relative: hash_file(clip, "xxh3-64")}, size=newer_size,
                      modified=newer_modified, name="A002")

    report = _report_for(verify.verify_tree(dest), older)
    assert report.passed is passes
    assert bool(report.superseded) is passes


@pytest.mark.parametrize(
    "older_name, newer_name, passes",
    [
        ("A001", "A001", True),
        ("A001", "a001", True),
        ("A001", "A002", False),         # another card's clip at this path
        # A manifest records the job's own name, so a number on the end is
        # part of it and never a rerun: these are all different jobs.
        ("A001", "A001-2", False),
        ("Shoot-003", "Shoot-004", False),
        ("Shoot-100", "Shoot-101", False),
        (None, "A001", False),
        ("A001", None, False),
    ])
def test_a_file_a_cancelled_job_never_reached_is_superseded_by_the_same_job(
        tmp_path, older_name, newer_name, passes):
    """A cancelled job lists the files it never reached with no hash, size or
    date. Requiring a size and date to match left those entries failing
    `verify` on the folder for good, after the rerun had copied every one.
    With nothing of the source recorded, the job name is what ties the two."""
    dest = tmp_path / "dst"
    clip = dest / "Clips" / "C0001.MXF"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(os.urandom(3000))
    relative = "../Clips/C0001.MXF"
    older = _classic_manifest(dest / "A001_Reports" / "JobReport.mhl", EARLIER,
                              {relative: None}, size=None, modified=None,
                              name=older_name)
    _classic_manifest(dest / "A001_Reports-2" / "JobReport.mhl", SAME,
                      {relative: hash_file(clip, "xxh3-64")}, name=newer_name)

    report = _report_for(verify.verify_tree(dest), older)
    assert report.passed is passes
    assert bool(report.superseded) is passes


def test_cancel_then_rerun_leaves_the_folder_verified(tmp_path):
    """End to end with the real writer: the manifest of a job cancelled before
    its second file is answered by the rerun's, and the folder passes."""
    card = _card(tmp_path, {"C001.mov": os.urandom(2000),
                            "C002.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    cancelled = engine.run(card, _options(dest))
    # What a cancel before C002 leaves behind: no destination record for it,
    # and the file itself absent.
    reached = [f for f in cancelled.files if f.source.name == "C001.mov"]
    cancelled.not_attempted = [card / "C002.mov"]
    cancelled.files = reached
    (dest / "C002.mov").unlink()
    first = write_mhl(cancelled, dest / "A001_Reports" / "JobReport.mhl")
    assert not _report_for(verify.verify_tree(dest), first).passed

    rerun = engine.run(card, _options(dest))
    rerun.finished = cancelled.finished + _dt.timedelta(seconds=5)
    write_mhl(rerun, dest / "A001_Reports-2" / "JobReport.mhl")

    reports = verify.verify_tree(dest)
    assert all(report.passed for report in reports)
    assert [v.path.name for v in _report_for(reports, first).superseded] == ["C002.mov"]


@pytest.mark.parametrize("card_name, queue_names", [
    ("A001", ["A001", "A001-2"]),            # an ordinary queued retry
    ("A001-2", ["A001-2", "A001-2-2"]),      # a card whose own name ends so
    ("A001", ["A001-2", "A001-3"]),          # two retries, the first run gone
])
def test_a_queued_retry_answers_the_cancelled_run_whatever_the_card_is_called(
        tmp_path, card_name, queue_names):
    """The queue renames a retry to keep report folders apart, and the
    manifest records the job's own name either way. Working the job back out
    of the queue's name failed for a card called `A001-2`, whose retry is
    `A001-2-2`."""
    card = _card(tmp_path, {"C001.mov": os.urandom(2000),
                            "C002.mov": os.urandom(2000)}, name=card_name)
    dest = tmp_path / "dst"
    first_name, retry_name = queue_names
    cancelled = engine.run(card, _options(dest, job_name=first_name,
                                          job_identity=card_name))
    cancelled.not_attempted = [card / "C002.mov"]
    cancelled.files = [f for f in cancelled.files if f.source.name == "C001.mov"]
    (dest / "C002.mov").unlink()
    first = write_mhl(cancelled, dest / f"{first_name}_Reports" / "JobReport.mhl")
    assert verify.verify_manifest(first).job_name == card_name

    retry = engine.run(card, _options(dest, job_name=retry_name,
                                      job_identity=card_name))
    retry.finished = cancelled.finished + _dt.timedelta(seconds=5)
    write_mhl(retry, dest / f"{retry_name}_Reports" / "JobReport.mhl")

    reports = verify.verify_tree(dest)
    assert all(report.passed for report in reports), [r.summary() for r in reports]
    assert [v.path.name for v in _report_for(reports, first).superseded] == ["C002.mov"]


@pytest.mark.parametrize(
    "older_name, newer_name, passes",
    [
        ("A001", "A001", True),
        ("A001", "a001", True),
        ("A001", "A002", False),
        ("A001", "A001-2", False),       # recorded names are compared whole
        ("Shoot-100", "Shoot-101", False),
        (None, "A001", False),
        ("A001", None, False),
        ("", "", False),
    ])
def test_a_folder_marker_is_superseded_only_by_the_same_job(
        tmp_path, older_name, newer_name, passes):
    """A folder marker records no size or date, so nothing in the entry ties
    it to one card. Any later job listing matched files under the folder used
    to clear it."""
    dest = tmp_path / "dst"
    clip = dest / "Alias" / "C002.mov"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(os.urandom(3000))
    older = _classic_manifest(dest / "A001_Reports" / "JobReport.mhl", EARLIER,
                              {"../Alias": None}, size=None, modified=None,
                              name=older_name)
    _classic_manifest(dest / "B001_Reports" / "JobReport.mhl", SAME,
                      {"../Alias/C002.mov": hash_file(clip, "xxh3-64")},
                      name=newer_name)

    report = _report_for(verify.verify_tree(dest), older)
    assert report.passed is passes
    assert [v.path.name for v in report.superseded] == (["Alias"] if passes else [])


def _set_comment(manifest: Path, text: str | None) -> None:
    """Rewrite an ASC MHL generation's `creatorinfo/comment`; None removes it,
    which is what a generation written before the job name was recorded, or
    by another tool, looks like."""
    namespace = f"{{{ascmhl.NAMESPACE}}}"
    tree = ET.parse(manifest)
    creator = tree.getroot().find(f"{namespace}creatorinfo")
    comment = creator.find(f"{namespace}comment")
    if text is None:
        creator.remove(comment)
    else:
        comment.text = text
    tree.write(manifest, encoding="utf-8", xml_declaration=True)


def test_the_job_name_comes_from_either_kind_of_manifest(tmp_path):
    card = _card(tmp_path, {"C001.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    job = engine.run(card, _options(dest, algorithm="xxh64"))
    classic = write_mhl(job, dest / "A001_Reports" / "JobReport.mhl")
    history = ascmhl.write_manifest(job, dest)
    assert verify.verify_manifest(classic).job_name == "A001"
    assert verify.verify_manifest(history).job_name == "A001"

    # The schema's CreatorInfoType is a sequence, so the order is part of it:
    # creationdate, hostname, tool, author*, location?, comment?.
    creator = ET.parse(history).getroot().find(
        f"{{{ascmhl.NAMESPACE}}}creatorinfo")
    assert [child.tag.split("}")[1] for child in creator] == [
        "creationdate", "hostname", "tool", "comment"]
    assert creator[-1].text == "Job: A001"


def test_another_tools_comment_is_never_read_as_a_job_name(tmp_path):
    """`comment` is free text. An operator of some other exporter typing
    `Job: A001` into it has not named a job in this tool's sense, and
    reading it as one would change how that tool's histories verify."""
    card = _card(tmp_path, {"C001.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    history = ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64")), dest)
    assert verify.verify_manifest(history).job_name == "A001"

    namespace = f"{{{ascmhl.NAMESPACE}}}"
    tree = ET.parse(history)
    tool = tree.getroot().find(f"{namespace}creatorinfo/{namespace}tool")
    tool.text = "Some Other Exporter"
    tree.write(history, encoding="utf-8", xml_declaration=True)
    assert ET.parse(history).getroot().findtext(
        f"{namespace}creatorinfo/{namespace}comment") == "Job: A001"
    assert verify.verify_manifest(history).job_name is None


def test_a_generation_records_the_jobs_own_name_not_the_queues(tmp_path):
    card = _card(tmp_path, {"C001.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    job = engine.run(card, _options(dest, algorithm="xxh64",
                                    job_name="A001-2", job_identity="A001"))
    assert job.name == "A001-2"
    assert verify.verify_manifest(ascmhl.write_manifest(job, dest)).job_name == "A001"


@pytest.mark.parametrize("comment", [
    None, "", "shot on the B camera", "job: A001", "Job:", "Job:   ",
    "see Job: A001"])
def test_a_comment_that_is_not_this_tools_names_no_job(tmp_path, comment):
    card = _card(tmp_path, {"C001.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    history = ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64")), dest)
    _set_comment(history, comment)
    assert verify.verify_manifest(history).job_name is None


# ------------------- P1: an ASC MHL history is verified as one merged view


def _only_history(dest: Path) -> Path:
    (manifest,) = verify.find_manifests(dest)
    return manifest


def _generation(dest: Path, number: int) -> str:
    return next(p.name for p in (dest / "ascmhl").glob(f"{number:04d}_*.mhl"))


def test_a_failure_recorded_in_an_earlier_generation_still_fails(
        tmp_path, monkeypatch, capsys):
    """Card A001's clip failed and the first generation lists it unhashed.
    Card A002 into the same root writes a second generation listing only its
    own files. Only that one was checked, and the tree read VERIFIED."""
    first_card = _card(tmp_path, {"Clips/C0001.MXF": os.urandom(4000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C0001.MXF")
        assert _offload("--source", str(first_card), "--dest", str(dest),
                        "--report", "ascmhl") == 1
    second_card = _card(tmp_path, {"Clips/B0001.MXF": os.urandom(4000)},
                        name="A002")
    assert _offload("--source", str(second_card), "--dest", str(dest),
                    "--report", "ascmhl") == 0
    capsys.readouterr()

    manifest = _only_history(dest)
    assert manifest.name == _generation(dest, 2)
    report = verify.verify_manifest(manifest)
    assert [(v.path.name, v.result, v.recorded_in.name) for v in report.failures] == [
        ("C0001.MXF", verify.EntryResult.NO_CHECKSUM, _generation(dest, 1))]
    # The second generation's directory hashes never covered A001's clip.
    assert report.directories and all(d.ok for d in report.directories)

    assert cli.main(["verify", str(dest), "--quiet"]) == 1
    out = capsys.readouterr().out
    assert f"no hash   {dest / 'Clips' / 'C0001.MXF'}" in out
    assert f"(recorded in {_generation(dest, 1)})" in out


def test_a_hash_an_earlier_generation_marked_failed_still_fails(tmp_path):
    card = _card(tmp_path, {"C001.mov": os.urandom(2000),
                            "C002.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    job = engine.run(card, _options(dest, algorithm="xxh64"))
    first = ascmhl.write_manifest(job, dest)
    namespace = f"{{{ascmhl.NAMESPACE}}}"
    tree = ET.parse(first)
    for node in tree.getroot().iter(f"{namespace}hash"):
        if node.find(f"{namespace}path").text == "C002.mov":
            node.find(f"{namespace}xxh64").set("action", "failed")
    tree.write(first, encoding="utf-8", xml_declaration=True)
    other = _card(tmp_path, {"B001.mov": os.urandom(2000)}, name="A002")
    ascmhl.write_manifest(engine.run(other, _options(dest, algorithm="xxh64")), dest)

    report = verify.verify_manifest(_only_history(dest))
    assert [(v.path.name, v.result) for v in report.failures] == [
        ("C002.mov", verify.EntryResult.NO_CHECKSUM)]


def test_files_recorded_only_in_an_earlier_generation_are_rechecked(
        tmp_path, capsys):
    """A `--skip-existing` rerun's generation lists only what it copied, so
    a corrupt or deleted copy it skipped was never looked at again."""
    card = _card(tmp_path, {"C001.mov": os.urandom(5000),
                            "C002.mov": os.urandom(5000)})
    dest = tmp_path / "dst"
    assert _offload("--source", str(card), "--dest", str(dest),
                    "--report", "ascmhl") == 0
    (card / "C003.mov").write_bytes(os.urandom(4000))
    assert _offload("--source", str(card), "--dest", str(dest),
                    "--report", "ascmhl", "--skip-existing") == 4
    _flip_one_byte(dest / "C001.mov")          # same size, wrong bytes
    (dest / "C002.mov").unlink()
    capsys.readouterr()

    report = verify.verify_manifest(_only_history(dest))
    earliest = _generation(dest, 1)
    assert sorted((v.path.name, v.result, v.recorded_in and v.recorded_in.name)
                  for v in report.verdicts) == [
        ("C001.mov", verify.EntryResult.MISMATCH, earliest),
        ("C002.mov", verify.EntryResult.MISSING, earliest),
        ("C003.mov", verify.EntryResult.OK, None)]
    assert report.directories and all(d.ok for d in report.directories)
    assert not report.unlisted
    assert cli.main(["verify", str(dest), "--quiet"]) == 1


def test_a_history_hashes_each_file_once(tmp_path, monkeypatch):
    card = _card(tmp_path, {"C001.mov": os.urandom(3000),
                            "C002.mov": os.urandom(3000)})
    other = _card(tmp_path, {"B001.mov": os.urandom(3000)}, name="A002")
    dest = tmp_path / "dst"
    for source in (card, card, other):
        ascmhl.write_manifest(engine.run(source, _options(dest, algorithm="xxh64")),
                              dest)
    assert len(list((dest / "ascmhl").glob("*.mhl"))) == 3

    hashed: list[str] = []
    real = verify.hash_file
    monkeypatch.setattr(verify, "hash_file",
                        lambda path, *a, **k: (hashed.append(Path(path).name),
                                               real(path, *a, **k))[1])
    report = verify.verify_manifest(_only_history(dest))
    assert report.passed, report.summary()
    assert sorted(hashed) == ["B001.mov", "C001.mov", "C002.mov"]


def test_a_later_generation_answers_an_earlier_failure(tmp_path, monkeypatch):
    card = _card(tmp_path, {"C001.mov": os.urandom(3000),
                            "C002.mov": os.urandom(3000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C002.mov")
        assert _offload("--source", str(card), "--dest", str(dest),
                        "--report", "ascmhl") == 1
    assert _offload("--source", str(card), "--dest", str(dest),
                    "--report", "ascmhl") == 0

    report = verify.verify_manifest(_only_history(dest))
    assert report.passed, report.summary()
    assert all(v.recorded_in is None for v in report.verdicts)


def test_a_different_cards_clip_does_not_answer_an_earlier_generations_failure(
        tmp_path, monkeypatch, capsys):
    """Card A001's clip failed in generation 1. Card A002 then put its own
    clip at the same relative path, in generation 2. A later record of the
    path used to drop the earlier failure, so the history passed with A001's
    clip never copied."""
    first_card = _card(tmp_path, {"Clips/C001.mov": os.urandom(4000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C001.mov")
        failed = engine.run(first_card, _options(dest, algorithm="xxh64"))
    first = ascmhl.write_manifest(failed, dest, when=_at(10))
    second_card = _card(tmp_path, {"Clips/C001.mov": os.urandom(5000)},
                        name="A002")
    ascmhl.write_manifest(
        engine.run(second_card, _options(dest, algorithm="xxh64")), dest,
        when=_at(11))

    report = verify.verify_manifest(_only_history(dest))
    assert [(v.path.name, v.result, v.recorded_in.name)
            for v in report.failures] == [
        ("C001.mov", verify.EntryResult.NO_CHECKSUM, first.name)]
    # A002's own clip is still checked, once, against generation 2.
    assert [(v.path.name, v.recorded_in) for v in report.verdicts if v.ok] == [
        ("C001.mov", None)]
    assert cli.main(["verify", str(dest), "--quiet"]) == 1
    capsys.readouterr()


# ------------- the job name a generation records ties a rerun to its job


def _cancelled_before_c002(tmp_path: Path):
    """A job cancelled before its second file, as it stands afterwards: no
    destination record for C002 and the file itself absent."""
    card = _card(tmp_path, {"C001.mov": os.urandom(2000),
                            "C002.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    cancelled = engine.run(card, _options(dest, algorithm="xxh64"))
    cancelled.not_attempted = [card / "C002.mov"]
    cancelled.files = [f for f in cancelled.files if f.source.name == "C001.mov"]
    (dest / "C002.mov").unlink()
    return card, dest, cancelled


def _skipping_alias(monkeypatch) -> None:
    real = engine._is_directory_link
    monkeypatch.setattr(engine, "_is_directory_link",
                        lambda path: Path(path).name == "Alias" or real(path))


def test_cancel_then_rerun_leaves_an_ascmhl_history_verified(tmp_path, capsys):
    """A never-reached entry records no size or date. A generation recorded
    no job name either, so nothing tied the rerun's file to it and the
    history failed `verify` for good after an ordinary cancel and rerun."""
    card, dest, cancelled = _cancelled_before_c002(tmp_path)
    first = ascmhl.write_manifest(cancelled, dest, when=_at(10))
    assert [(v.path.name, v.result) for v in
            verify.verify_manifest(first).failures] == [
        ("C002.mov", verify.EntryResult.NO_CHECKSUM)]

    ascmhl.write_manifest(engine.run(card, _options(dest, algorithm="xxh64")),
                          dest, when=_at(11))
    report = verify.verify_manifest(_only_history(dest))
    assert report.passed, report.summary()
    assert sorted(v.path.name for v in report.verdicts) == ["C001.mov", "C002.mov"]
    assert cli.main(["verify", str(dest), "--quiet"]) == 0
    capsys.readouterr()


@pytest.mark.parametrize("change", [
    "another job", "the cancelled run names no job", "the rerun names no job"])
def test_a_never_reached_file_in_a_history_is_answered_only_by_its_own_job(
        tmp_path, change):
    card, dest, cancelled = _cancelled_before_c002(tmp_path)
    first = ascmhl.write_manifest(cancelled, dest, when=_at(10))
    rerun = engine.run(card, _options(
        dest, algorithm="xxh64",
        job_name="B001" if change == "another job" else None))
    second = ascmhl.write_manifest(rerun, dest, when=_at(11))
    if change == "the cancelled run names no job":
        _set_comment(first, None)
    if change == "the rerun names no job":
        _set_comment(second, None)

    report = verify.verify_manifest(_only_history(dest))
    assert [(v.path.name, v.result, v.recorded_in.name)
            for v in report.failures] == [
        ("C002.mov", verify.EntryResult.NO_CHECKSUM, first.name)]


@pytest.mark.parametrize("rerun_name, rerun_identity, passes", [
    (None, None, True),
    ("A001-2", "A001", True),    # the queue's name for a retry of A001
    ("A001-2", None, False),     # a job really called that is another job
    ("B001", None, False),
])
def test_a_folder_marker_in_a_history_is_answered_by_a_rerun_of_its_job(
        tmp_path, monkeypatch, rerun_name, rerun_identity, passes):
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(3000),
                            "Alias/C002.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _skipping_alias(patch)
        skipped = engine.run(card, _options(dest, algorithm="xxh64"))
    first = ascmhl.write_manifest(skipped, dest, when=_at(10))
    assert [v.path.name for v in verify.verify_manifest(first).failures] == [
        "Alias"]

    rerun = engine.run(card, _options(dest, algorithm="xxh64",
                                      job_name=rerun_name,
                                      job_identity=rerun_identity))
    ascmhl.write_manifest(rerun, dest, when=_at(11))
    report = verify.verify_manifest(_only_history(dest))
    assert report.passed is passes, report.summary()
    assert [v.path.name for v in report.failures] == ([] if passes else ["Alias"])


def test_a_folder_marker_in_a_history_stays_while_the_rerun_lists_a_failure(
        tmp_path, monkeypatch):
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(3000),
                            "Alias/C002.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _skipping_alias(patch)
        skipped = engine.run(card, _options(dest, algorithm="xxh64"))
    ascmhl.write_manifest(skipped, dest, when=_at(10))
    (card / "Alias" / "C003.mov").write_bytes(os.urandom(1500))
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C003.mov")
        rerun = engine.run(card, _options(dest, algorithm="xxh64"))
    ascmhl.write_manifest(rerun, dest, when=_at(11))

    report = verify.verify_manifest(_only_history(dest))
    assert sorted(v.path.name for v in report.failures) == ["Alias", "C003.mov"]


def _cancel_before_c002(job, card: Path, dest: Path):
    """Make a finished job look as it would had it been cancelled before
    C002: no destination record for the file, and the file itself absent."""
    job.not_attempted = [card / "C002.mov"]
    job.files = [f for f in job.files if f.source.name == "C001.mov"]
    (dest / "C002.mov").unlink()
    return job


def test_a_retry_still_answers_after_another_job_lists_the_same_bytes(tmp_path):
    """Job A is cancelled, A's retry copies the clip, and the history
    passes. Job B then lists the same files with the same checksums. B's is
    now the latest record of the path, and comparing A's failure with the
    latest record alone brought the repaired `no hash` back."""
    card, dest, cancelled = _cancelled_before_c002(tmp_path)
    ascmhl.write_manifest(cancelled, dest, when=_at(10))
    ascmhl.write_manifest(engine.run(card, _options(dest, algorithm="xxh64")),
                          dest, when=_at(11))
    assert verify.verify_manifest(_only_history(dest)).passed

    ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64", job_name="B001")),
        dest, when=_at(12))
    report = verify.verify_manifest(_only_history(dest))
    assert report.passed, report.summary()
    assert sorted(v.path.name for v in report.verdicts) == ["C001.mov", "C002.mov"]


def test_a_retry_another_job_then_overwrote_no_longer_answers(tmp_path):
    """The other side of it: when job B's file at the path is a different
    one, A's retry described bytes that are no longer there."""
    card, dest, cancelled = _cancelled_before_c002(tmp_path)
    first = ascmhl.write_manifest(cancelled, dest, when=_at(10))
    ascmhl.write_manifest(engine.run(card, _options(dest, algorithm="xxh64")),
                          dest, when=_at(11))
    other = _card(tmp_path, {"C002.mov": os.urandom(2500)}, name="B001")
    replaced = engine.run(other, _options(dest, algorithm="xxh64",
                                          replace_existing=True))
    assert replaced.final_status == "Verified"
    ascmhl.write_manifest(replaced, dest, when=_at(12))

    # The writer labels a hash that differs from the previous generation's
    # `failed`, so the newest record of the path fails on its own account;
    # and job A's never-reached entry is still there beside it, unanswered.
    report = verify.verify_manifest(_only_history(dest))
    assert sorted((v.path.name, v.result,
                   v.recorded_in.name if v.recorded_in else "")
                  for v in report.failures) == [
        ("C002.mov", verify.EntryResult.NO_CHECKSUM, ""),
        ("C002.mov", verify.EntryResult.NO_CHECKSUM, first.name)]


def test_two_jobs_cancelled_at_one_path_are_two_failures(tmp_path):
    """Jobs A and B are each cancelled before the same path. Reported as one
    line, repairing B cleared the only record there was, and A's clip passed
    without ever having been copied."""
    card, dest, cancelled = _cancelled_before_c002(tmp_path)
    first = ascmhl.write_manifest(cancelled, dest, when=_at(10))
    second = ascmhl.write_manifest(
        _cancel_before_c002(
            engine.run(card, _options(dest, algorithm="xxh64", job_name="B001")),
            card, dest),
        dest, when=_at(11))

    report = verify.verify_manifest(second)
    assert sorted((v.path.name, v.recorded_in.name if v.recorded_in else "")
                  for v in report.failures) == [
        ("C002.mov", ""), ("C002.mov", first.name)]

    # B's retry, as a classic manifest, answers B's entry and not A's.
    repair = _stamp(
        write_mhl(engine.run(card, _options(dest, algorithm="xxh64",
                                            job_name="B001")),
                  dest / "B001_Reports" / "JobReport.mhl"), _at(12))
    history = _report_for(verify.verify_tree(dest), second)
    assert [(v.recorded_in, v.superseded_by) for v in history.superseded] == [
        (None, repair)]
    assert [(v.path.name, v.recorded_in.name) for v in history.failures] == [
        ("C002.mov", first.name)]

    # And B's retry as a third generation leaves A's failure standing too.
    third = ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64", job_name="B001")),
        dest, when=_at(13))
    assert [(v.path.name, v.recorded_in.name)
            for v in verify.verify_manifest(third).failures] == [
        ("C002.mov", first.name)]


def test_reading_a_history_keeps_no_generations_whole_list(tmp_path, monkeypatch):
    """Twelve generations listing the same files answer nothing between
    them, so nothing of the earlier ones is worth keeping: reading them must
    not hold on to every record of every generation."""
    card = _card(tmp_path, {f"Clips/C{n:03d}.mov": os.urandom(64)
                            for n in range(40)})
    dest = tmp_path / "dst"
    for hour in range(12):
        ascmhl.write_manifest(
            engine.run(card, _options(dest, algorithm="xxh64")), dest,
            when=_at(hour))

    import gc

    class Tracked(verify._Entry):
        """An entry that can be told apart from any other tuple."""

    #: How many entries were still alive as each generation began to be read.
    alive: list[int] = []
    real = verify._ascmhl_entries

    def tracking(manifest, root):
        gc.collect()
        alive.append(sum(isinstance(o, Tracked) for o in gc.get_objects()))
        for entry in real(manifest, root):
            yield Tracked(*entry)

    monkeypatch.setattr(verify, "_ascmhl_entries", tracking)
    newest = _only_history(dest)
    own = list(verify._entries(newest))
    history = verify._earlier_generation_entries(newest, own)
    assert (history.entries, history.witnesses) == ([], {})
    # Twelve generations of one job listing the same folders: one pair of
    # folder sets, shared.
    assert len(history.listings) == 12
    assert len({id(pair[0]) for pair in history.listings.values()}) == 1
    # The newest generation's own list is the caller's. Nothing of the
    # generations already read is still held when the next one is opened.
    assert len(alive) == 12
    # (One more for the last entry read, still in the reader's hand.)
    assert max(alive) <= len(own) + 1


def test_a_folder_marker_stands_once_the_retrys_file_has_been_replaced(
        tmp_path, monkeypatch):
    """Generation 1 could only mark `Alias`. Job A's retry lists the file in
    it, which answers the marker. Later content then replaces that file under
    a hash of its own, and the retry's record of it is gone from the view:
    the retry was still credited with the folder, on a checksum nothing
    checks any more."""
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(3000),
                            "Alias/C002.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _skipping_alias(patch)
        skipped = engine.run(card, _options(dest, algorithm="xxh64"))
    first = ascmhl.write_manifest(skipped, dest, when=_at(10))
    ascmhl.write_manifest(engine.run(card, _options(dest, algorithm="xxh64")),
                          dest, when=_at(11))
    assert verify.verify_manifest(_only_history(dest)).passed

    other = _card(tmp_path, {"Alias/C002.mov": os.urandom(2600)}, name="B001")
    third = ascmhl.write_manifest(
        engine.run(other, _options(dest, algorithm="xxh64",
                                   replace_existing=True)),
        dest, when=_at(12))
    # This tool's writer labels a hash that differs from the last generation's
    # `failed`. Another tool's generation, or a file deliberately replaced,
    # records it as a hash in good standing, which is the case that matters.
    namespace = f"{{{ascmhl.NAMESPACE}}}"
    tree = ET.parse(third)
    (replaced,) = [node for node in tree.getroot().iter(f"{namespace}xxh64")
                   if node.get("action") == "failed"]
    replaced.set("action", "original")
    tree.write(third, encoding="utf-8", xml_declaration=True)

    report = verify.verify_manifest(third)
    assert [(v.path.name, v.result) for v in report.verdicts
            if v.path.name == "C002.mov"] == [("C002.mov", verify.EntryResult.OK)]
    assert [(v.path.name, v.recorded_in.name) for v in report.failures] == [
        ("Alias", first.name)]


def test_a_history_retry_still_answers_a_classic_failure_after_another_job(
        tmp_path):
    """Across the formats: a cancelled classic job A, A's retry as generation
    1, then job B listing the same bytes as generation 2. `supersede` saw
    only B as the recorder of the clip, and the classic manifest's `no hash`
    came back."""
    card, dest, cancelled = _cancelled_before_c002(tmp_path)
    first = _stamp(write_mhl(cancelled, dest / "A001_Reports" / "JobReport.mhl"),
                   _at(10))
    retry = ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64")), dest, when=_at(11))
    before = verify.verify_tree(dest)
    assert all(r.passed for r in before), [r.summary() for r in before]

    ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64", job_name="B001")),
        dest, when=_at(12))
    reports = verify.verify_tree(dest)
    assert all(r.passed for r in reports), [r.summary() for r in reports]
    (verdict,) = _report_for(reports, first).superseded
    assert (verdict.path.name, verdict.superseded_by.name) == (
        "C002.mov", retry.name)


def test_a_history_retry_still_answers_a_classic_folder_marker_after_another_job(
        tmp_path, monkeypatch):
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(3000),
                            "Alias/C002.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _skipping_alias(patch)
        skipped = engine.run(card, _options(dest, algorithm="xxh64"))
    first = _stamp(write_mhl(skipped, dest / "A001_Reports" / "JobReport.mhl"),
                   _at(10))
    retry = ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64")), dest, when=_at(11))
    ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64", job_name="B001")),
        dest, when=_at(12))

    reports = verify.verify_tree(dest)
    assert all(r.passed for r in reports), [r.summary() for r in reports]
    (verdict,) = _report_for(reports, first).superseded
    assert (verdict.path.name, verdict.superseded_by.name) == ("Alias", retry.name)


def test_differently_named_jobs_leave_one_witness_each_per_path(tmp_path):
    """What a report keeps of a healthy history: for each path, one earlier
    record per distinct job and source, and no more however often a job
    recurs. Twelve jobs listing forty files is eleven witnesses a path."""
    card = _card(tmp_path, {f"Clips/C{n:03d}.mov": os.urandom(64)
                            for n in range(40)})
    dest = tmp_path / "dst"
    for hour in range(12):
        for _again in range(2):      # each job twice: no extra witness
            ascmhl.write_manifest(
                engine.run(card, _options(dest, algorithm="xxh64",
                                          job_name=f"Job{hour:02d}")),
                dest, when=_at(hour))

    report = verify.verify_manifest(_only_history(dest))
    assert report.passed, report.summary()
    assert len(report.verdicts) == 40
    assert {len(v.agreed_by) for v in report.verdicts} == {11}
    assert {len({w.job for w in v.agreed_by}) for v in report.verdicts} == {11}


def test_a_retry_dated_before_a_later_generation_still_answers(tmp_path):
    """A classic cancellation at 12:00, an ASC MHL retry at 13:00, then the
    same job listing the same files in a generation dated 11:00, as happens
    when two hosts' clocks disagree. The 11:00 generation is the latest by
    number and cannot answer a 12:00 failure; keeping only it lost the 13:00
    record that can."""
    card, dest, cancelled = _cancelled_before_c002(tmp_path)
    first = _stamp(write_mhl(cancelled, dest / "A001_Reports" / "JobReport.mhl"),
                   _at(12))
    retry = ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64")), dest, when=_at(13))
    assert all(r.passed for r in verify.verify_tree(dest))

    ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64")), dest, when=_at(11))
    reports = verify.verify_tree(dest)
    assert all(r.passed for r in reports), [r.summary() for r in reports]
    (verdict,) = _report_for(reports, first).superseded
    assert (verdict.path.name, verdict.superseded_by.name) == (
        "C002.mov", retry.name)


def test_a_classic_folder_marker_stands_once_one_of_the_retrys_files_is_replaced(
        tmp_path, monkeypatch):
    """A classic manifest could only mark `Alias`, and an ASC MHL retry of
    the job lists the two clips in it. Later content replaces one of them.
    The other still matches the retry, and that one match credited the retry
    with the whole folder."""
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(3000),
                            "Alias/C002.mov": os.urandom(2000),
                            "Alias/C003.mov": os.urandom(2100)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _skipping_alias(patch)
        skipped = engine.run(card, _options(dest, algorithm="xxh64"))
    first = _stamp(write_mhl(skipped, dest / "A001_Reports" / "JobReport.mhl"),
                   _at(10))
    retry = ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64")), dest, when=_at(11))
    before = verify.verify_tree(dest)
    assert all(r.passed for r in before), [r.summary() for r in before]
    assert [v.superseded_by.name for v in _report_for(before, first).superseded] == [
        retry.name]

    other = _card(tmp_path, {"Alias/C003.mov": os.urandom(2600)}, name="B001")
    third = ascmhl.write_manifest(
        engine.run(other, _options(dest, algorithm="xxh64",
                                   replace_existing=True)),
        dest, when=_at(12))
    # As another tool would record a replaced file: a hash in good standing.
    namespace = f"{{{ascmhl.NAMESPACE}}}"
    tree = ET.parse(third)
    (replaced,) = [node for node in tree.getroot().iter(f"{namespace}xxh64")
                   if node.get("action") == "failed"]
    replaced.set("action", "original")
    tree.write(third, encoding="utf-8", xml_declaration=True)

    reports = verify.verify_tree(dest)
    history = _report_for(reports, third)
    # Every file matches. (The edit above leaves that generation's directory
    # hashes stale, which is beside the point here.)
    assert not history.failures, history.summary()
    classic = _report_for(reports, first)
    assert [v.path.name for v in classic.failures] == ["Alias"]
    assert not classic.superseded


def test_another_jobs_repaired_clip_does_not_reopen_a_folder_marker(
        tmp_path, monkeypatch, capsys):
    """Job A's classic manifest could only mark `Alias`, and A's ASC MHL
    retry cleared it. Job B then failed to read a clip of its own in that
    folder, and repaired it in a classic run. Every clip matches and every
    failure has its answer, but B's old unhashed entry is still a line in
    the history's report, and the folder check read it as the folder not
    being accounted for: A's marker came back and `verify` exited 1."""
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(3000),
                            "Alias/C002.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _skipping_alias(patch)
        skipped = engine.run(card, _options(dest, algorithm="xxh64"))
    marker = _stamp(write_mhl(skipped, dest / "A001_Reports" / "JobReport.mhl"),
                    _at(10))
    retry = ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64")), dest, when=_at(11))
    before = verify.verify_tree(dest)
    assert all(r.passed for r in before), [r.summary() for r in before]

    other = _card(tmp_path, {"Alias/C003.mov": os.urandom(2500)}, name="B001")
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C003.mov")
        failed = engine.run(other, _options(dest, algorithm="xxh64"))
    newest = ascmhl.write_manifest(failed, dest, when=_at(12))
    # Not repaired yet: B's clip fails, and A's folder is not accounted for.
    during = verify.verify_tree(dest)
    assert [v.path.name for v in _report_for(during, newest).failures] == ["C003.mov"]
    assert [v.path.name for v in _report_for(during, marker).failures] == ["Alias"]

    repair = _stamp(
        write_mhl(engine.run(other, _options(dest, algorithm="xxh64")),
                  dest / "B001_Reports" / "JobReport.mhl"), _at(13))
    reports = verify.verify_tree(dest)
    assert all(r.passed for r in reports), [r.summary() for r in reports]
    assert [(v.path.name, v.superseded_by) for v in
            _report_for(reports, newest).superseded] == [("C003.mov", repair)]
    assert [(v.path.name, v.superseded_by.name) for v in
            _report_for(reports, marker).superseded] == [("Alias", retry.name)]
    assert cli.main(["verify", str(dest), "--quiet"]) == 0
    capsys.readouterr()


def test_a_classic_rerun_answers_a_never_reached_file_in_a_history(tmp_path):
    """Across the two formats, through `supersede`: the job name is read from
    the manifest that recorded each entry, whichever kind it is."""
    card, dest, cancelled = _cancelled_before_c002(tmp_path)
    first = ascmhl.write_manifest(cancelled, dest, when=_at(10))
    repair = _stamp(
        write_mhl(engine.run(card, _options(dest, algorithm="xxh64")),
                  dest / "A001_Reports" / "JobReport.mhl"), _at(11))

    reports = verify.verify_tree(dest)
    assert all(r.passed for r in reports), [r.summary() for r in reports]
    assert first == _only_history_of(dest)
    (verdict,) = _report_for(reports, first).superseded
    assert (verdict.path.name, verdict.superseded_by) == ("C002.mov", repair)


def test_a_history_rerun_answers_a_never_reached_file_in_a_classic_manifest(
        tmp_path):
    card, dest, cancelled = _cancelled_before_c002(tmp_path)
    first = _stamp(write_mhl(cancelled, dest / "A001_Reports" / "JobReport.mhl"),
                   _at(10))
    second = ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64")), dest, when=_at(11))

    reports = verify.verify_tree(dest)
    assert all(r.passed for r in reports), [r.summary() for r in reports]
    (verdict,) = _report_for(reports, first).superseded
    assert (verdict.path.name, verdict.superseded_by.name) == (
        "C002.mov", second.name)


def _only_history_of(dest: Path) -> Path:
    """The newest ASC MHL generation under `dest`, classic manifests aside."""
    (manifest,) = [m for m in verify.find_manifests(dest)
                   if m.parent.name == "ascmhl"]
    return manifest


# ---------- P1: "later" is judged by the manifest that recorded each entry


def _at(hour: int) -> _dt.datetime:
    return _dt.datetime(2026, 10, 11, hour, tzinfo=_dt.timezone.utc)


def _stamp(manifest: Path, moment: _dt.datetime) -> Path:
    """Rewrite when a classic manifest says it was written, so that two runs
    a test makes within one second have a known order."""
    text = manifest.read_text(encoding="utf-8")
    for tag in ("startdate", "finishdate"):
        text = re.sub(rf"<{tag}>[^<]*</{tag}>",
                      f"<{tag}>{moment.isoformat()}</{tag}>", text)
    manifest.write_text(text, encoding="utf-8")
    return manifest


def test_a_repair_written_between_two_generations_still_answers_the_first(
        tmp_path, monkeypatch):
    """Generation 1 records a read failure and a classic rerun repairs it.
    Offloading an unrelated card then wrote generation 2, and the report for
    the history took generation 2's date: the repair was no longer "later"
    than the failure it answered, and a verified folder began to fail."""
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(4000)})
    dest = tmp_path / "dst"
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C001.mov")
        failed = engine.run(card, _options(dest, algorithm="xxh64"))
    first = ascmhl.write_manifest(failed, dest, when=_at(10))
    repair = _stamp(
        write_mhl(engine.run(card, _options(dest, algorithm="xxh64")),
                  dest / "A001_Reports" / "JobReport.mhl"), _at(11))
    before = verify.verify_tree(dest)
    assert all(r.passed for r in before), [r.summary() for r in before]

    other = _card(tmp_path, {"Clips/B001.mov": os.urandom(4000)}, name="A002")
    second = ascmhl.write_manifest(
        engine.run(other, _options(dest, algorithm="xxh64")), dest, when=_at(12))

    reports = verify.verify_tree(dest)
    assert all(r.passed for r in reports), [r.summary() for r in reports]
    (verdict,) = _report_for(reports, second).superseded
    assert (verdict.path.name, verdict.recorded_in.name,
            verdict.superseded_by) == ("C001.mov", first.name, repair)


def test_a_generation_that_hashed_nothing_has_no_directory_hashes_to_recheck(
        tmp_path, monkeypatch):
    """Generation 1 hashed a clip, generation 2 lists only one it could not
    read, and a classic manifest then repairs that one. Generation 1's entry
    is inherited, and its algorithm switched on the recheck of generation 2's
    directory hashes, which cover no files: the repaired tree was reported
    with its root and `Clips` changed, and no file failing."""
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(4000)})
    dest = tmp_path / "dst"
    ascmhl.write_manifest(engine.run(card, _options(dest, algorithm="xxh64")),
                          dest, when=_at(10))
    (card / "Clips" / "C002.mov").write_bytes(os.urandom(3000))
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, "C002.mov")
        failed = engine.run(card, _options(dest, algorithm="xxh64",
                                           skip_existing=True))
    second = ascmhl.write_manifest(failed, dest, when=_at(11))
    repair = _stamp(
        write_mhl(engine.run(card, _options(dest, algorithm="xxh64",
                                            skip_existing=True)),
                  dest / "A001_Reports" / "JobReport.mhl"), _at(12))

    reports = verify.verify_tree(dest)
    history = _report_for(reports, second)
    assert [(v.path.name, v.superseded_by) for v in history.superseded] == [
        ("C002.mov", repair)]
    assert not history.failures
    assert not history.directory_failures, history.summary()
    assert all(r.passed for r in reports), [r.summary() for r in reports]


def test_a_checksum_from_an_earlier_generation_does_not_answer_a_later_failure(
        tmp_path):
    """The other direction. Generation 1 hashed the clip, a later classic
    manifest records the same clip unread, and generation 2 lists something
    else. The history's report is dated by generation 2, which let generation
    1's checksum answer a failure written after it."""
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(4000)})
    dest = tmp_path / "dst"
    first = ascmhl.write_manifest(
        engine.run(card, _options(dest, algorithm="xxh64")), dest, when=_at(10))
    recorded = next(
        node for node in ET.parse(first).getroot().iter(f"{{{ascmhl.NAMESPACE}}}path")
        if node.text.endswith("C001.mov"))
    # The later failed run, exactly as it would record the same source file.
    later = _classic_manifest(
        dest / "A001_Reports" / "JobReport.mhl", _at(11).isoformat(),
        {"../Clips/C001.mov": None}, size=int(recorded.get("size")),
        modified=recorded.get("lastmodificationdate"))
    assert not _report_for(verify.verify_tree(dest), later).passed

    other = _card(tmp_path, {"Clips/B001.mov": os.urandom(4000)}, name="A002")
    ascmhl.write_manifest(
        engine.run(other, _options(dest, algorithm="xxh64")), dest, when=_at(12))

    report = _report_for(verify.verify_tree(dest), later)
    assert not report.passed
    assert not report.superseded


def test_a_failed_file_is_never_answered_as_if_it_were_a_folder(tmp_path):
    """The folder rule is for a marker, which records no size or date. A
    failed file records both, and files a later run of the same job lists
    *under* its path say nothing about the file itself."""
    dest = tmp_path / "dst"
    inner = dest / "Clips" / "C001.mov" / "inner.mov"
    inner.parent.mkdir(parents=True)
    inner.write_bytes(os.urandom(3000))
    older = _classic_manifest(dest / "A001_Reports" / "JobReport.mhl", EARLIER,
                              {"../Clips/C001.mov": None}, name="A001")
    _classic_manifest(dest / "A001_Reports-2" / "JobReport.mhl", SAME,
                      {"../Clips/C001.mov/inner.mov": hash_file(inner, "xxh3-64")},
                      name="A001")

    report = _report_for(verify.verify_tree(dest), older)
    assert not report.passed
    assert not report.superseded


def test_an_unreadable_earlier_generation_is_an_error_not_a_pass(
        tmp_path, capsys):
    card = _card(tmp_path, {"C001.mov": os.urandom(3000)})
    other = _card(tmp_path, {"B001.mov": os.urandom(3000)}, name="A002")
    dest = tmp_path / "dst"
    for source in (card, other):
        ascmhl.write_manifest(engine.run(source, _options(dest, algorithm="xxh64")),
                              dest)
    (dest / "ascmhl" / _generation(dest, 1)).write_text("<hashlist", encoding="utf-8")

    with pytest.raises(ValueError, match="earlier generation"):
        verify.verify_manifest(_only_history(dest))
    assert cli.main(["verify", str(dest), "--quiet"]) == 2
    assert "earlier generation" in capsys.readouterr().err


# ---------------- P1: a manifest under one folder cannot pass files elsewhere


def _count_hashes(monkeypatch) -> list[str]:
    hashed: list[str] = []
    real = verify.hash_file
    monkeypatch.setattr(verify, "hash_file",
                        lambda path, *a, **k: (hashed.append(Path(path).name),
                                               real(path, *a, **k))[1])
    return hashed


def test_a_manifest_found_under_one_folder_cannot_pass_files_outside_it(
        tmp_path, monkeypatch, capsys):
    """A manifest under D2 listing D1's files, by absolute path or by `..`,
    made `verify D2` hash D1 and say VERIFIED about a folder it never read."""
    d1, d2 = tmp_path / "D1", tmp_path / "D2"
    d1.mkdir()
    for name in ("C001.mov", "C002.mov"):
        (d1 / name).write_bytes(os.urandom(3000))
    manifest = _classic_manifest(
        d2 / "A001_Reports" / "JobReport.mhl", SAME,
        {str(d1 / "C001.mov"): hash_file(d1 / "C001.mov", "xxh3-64"),
         "../../D1/C002.mov": hash_file(d1 / "C002.mov", "xxh3-64")})

    hashed = _count_hashes(monkeypatch)
    (report,) = verify.verify_tree(d2)
    assert [(v.path.name, v.result) for v in report.failures] == [
        ("C001.mov", verify.EntryResult.OUTSIDE),
        ("C002.mov", verify.EntryResult.OUTSIDE)]
    assert hashed == []
    assert not report.unlisted

    assert cli.main(["verify", str(d2), "--quiet"]) == 1
    out = capsys.readouterr().out
    assert "OUTSIDE" in out and "does not describe the folder being verified" in out

    # Named directly, the manifest is taken at its word.
    assert verify.verify_manifest(manifest).passed
    assert cli.main(["verify", str(manifest), "--quiet"]) == 0


def test_a_tree_verify_still_follows_the_reports_folders_own_dot_dot(tmp_path):
    """The legitimate `..`: a classic manifest lives in `<name>_Reports/` and
    its media one level up, all inside the folder being verified. Pointing
    verify at the reports folder itself is now refused rather than passed."""
    card = _card(tmp_path, {"Clips/C001.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    job = engine.run(card, _options(dest))
    write_mhl(job, dest / "A001_Reports" / "JobReport.mhl")

    (report,) = verify.verify_tree(dest)
    assert report.passed, report.summary()
    (inner,) = verify.verify_tree(dest / "A001_Reports")
    assert [v.result for v in inner.failures] == [verify.EntryResult.OUTSIDE]


@pytest.mark.parametrize("escape", ["relative", "absolute"])
def test_an_ascmhl_path_must_stay_inside_its_history_root(
        tmp_path, monkeypatch, capsys, escape):
    """ASC MHL defines its paths relative to the folder holding `ascmhl/`. A
    path escaping it was hashed wherever it pointed, so a history without
    directory hashes passed on another folder's bytes. Refused even when the
    manifest is named directly."""
    card = _card(tmp_path, {"C001.mov": os.urandom(2000)})
    dest = tmp_path / "dst"
    job = engine.run(card, _options(dest, algorithm="xxh64"))
    manifest = ascmhl.write_manifest(job, dest, directory_hashes=False)
    elsewhere = tmp_path / "elsewhere" / "C001.mov"
    elsewhere.parent.mkdir()
    elsewhere.write_bytes((dest / "C001.mov").read_bytes())
    pointed = "../elsewhere/C001.mov" if escape == "relative" else str(elsewhere)
    namespace = f"{{{ascmhl.NAMESPACE}}}"
    tree = ET.parse(manifest)
    for node in tree.getroot().iter(f"{namespace}path"):
        if node.text == "C001.mov":
            node.text = pointed
    tree.write(manifest, encoding="utf-8", xml_declaration=True)

    hashed = _count_hashes(monkeypatch)
    report = verify.verify_manifest(manifest)
    assert [v.result for v in report.failures] == [verify.EntryResult.OUTSIDE]
    assert "history's root" in report.failures[0].detail
    assert hashed == []
    assert cli.main(["verify", str(manifest), "--quiet"]) == 1
    assert cli.main(["verify", str(dest), "--quiet"]) == 1
    assert "OUTSIDE" in capsys.readouterr().out
