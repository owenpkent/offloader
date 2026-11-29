from __future__ import annotations

import sys
from pathlib import Path

import pytest

from offloader import cli
from offloader.models import Destination


def test_info_reports_the_environment(capsys):
    assert cli.main(["info"]) == 0
    out = capsys.readouterr().out
    assert "Offloader" in out
    assert "checksums:" in out
    assert "reports:" in out


def test_offload_writes_the_default_report(source_tree: Path, tmp_path: Path, capsys):
    dest = tmp_path / "dest"
    code = cli.main([
        "offload", "--source", str(source_tree), "--dest", str(dest),
        "--name", "A001", "--no-probe", "--quiet",
    ])
    assert code == 0
    assert (dest / "A001_Reports" / "JobReport.pdf").is_file()
    assert "A001: Verified" in capsys.readouterr().out


def test_offload_writes_every_requested_format(source_tree: Path, tmp_path: Path):
    dest = tmp_path / "dest"
    cli.main([
        "offload", "--source", str(source_tree), "--dest", str(dest),
        "--name", "A001", "--report", "pdf,csv,mhl,html", "--no-probe", "--quiet",
    ])
    reports = dest / "A001_Reports"
    assert {p.name for p in reports.iterdir()} == {
        "JobReport.pdf", "JobReport.csv", "JobReport.mhl", "JobReport.html"
    }


def test_report_dir_can_be_redirected(source_tree: Path, tmp_path: Path):
    elsewhere = tmp_path / "paperwork"
    cli.main([
        "offload", "--source", str(source_tree), "--dest", str(tmp_path / "dest"),
        "--report-dir", str(elsewhere), "--no-probe", "--quiet",
    ])
    assert (elsewhere / "JobReport.pdf").is_file()


def test_report_command_does_not_copy(source_tree: Path, tmp_path: Path):
    out = tmp_path / "paperwork"
    assert cli.main([
        "report", "--source", str(source_tree), "--report-dir", str(out),
        "--no-probe", "--quiet",
    ]) == 0
    assert (out / "JobReport.pdf").is_file()
    assert not (tmp_path / "dest").exists()


def test_report_command_fails_when_a_destination_file_is_missing(
        source_tree: Path, tmp_path: Path):
    assert cli.main([
        "report", "--source", str(source_tree),
        "--dest", str(tmp_path / "never-written"),
        "--report-dir", str(tmp_path / "paperwork"), "--no-probe", "--quiet",
    ]) == 1


def test_unknown_report_format_is_rejected(source_tree: Path, tmp_path: Path):
    with pytest.raises(SystemExit):
        cli.main([
            "offload", "--source", str(source_tree), "--dest", str(tmp_path / "d"),
            "--report", "pdf,docx",
        ])


def test_missing_source_exits_nonzero(tmp_path: Path, capsys):
    code = cli.main([
        "offload", "--source", str(tmp_path / "gone"), "--dest", str(tmp_path / "d"),
        "--quiet",
    ])
    assert code == 2
    assert "error:" in capsys.readouterr().err


def test_failed_verification_exits_nonzero(source_tree: Path, tmp_path: Path,
                                           monkeypatch, capsys):
    from offloader import engine

    monkeypatch.setattr(engine, "hash_file", lambda *a, **k: "0" * 16)
    code = cli.main([
        "offload", "--source", str(source_tree), "--dest", str(tmp_path / "dest"),
        "--verify", "full", "--no-probe", "--quiet",
    ])
    assert code == 1
    assert "FAILED" in capsys.readouterr().err


def test_multiple_destinations(source_tree: Path, tmp_path: Path):
    cli.main([
        "offload", "--source", str(source_tree),
        "--dest", str(tmp_path / "d1"), "--dest", str(tmp_path / "d2"),
        "--no-probe", "--quiet",
    ])
    assert (tmp_path / "d1" / "notes.txt").is_file()
    assert (tmp_path / "d2" / "notes.txt").is_file()


# ------------------------------------------------------------------ progress


class _PipedStderr:
    """A stderr that is not a terminal, capturing what is written."""

    def __init__(self) -> None:
        self.written: list[str] = []

    @staticmethod
    def isatty():
        return False

    def write(self, text):
        self.written.append(text)

    @staticmethod
    def flush():
        pass

    @property
    def text(self) -> str:
        return "".join(self.written)


def _event(index=0, total=3, name="clip.mov", stage="copy", done=5, size=10):
    return cli.engine.ProgressEvent(index, total, name, stage, 0, 10, done, size)


def test_progress_writes_plain_lines_when_stderr_is_not_a_tty(monkeypatch):
    """A background job must leave a trail in its log, never a redrawn line."""
    err = _PipedStderr()
    monkeypatch.setattr(cli.sys, "stderr", err)
    clock = iter([100.0, 105.0])
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(clock))
    progress = cli._Progress(enabled=True)
    progress(_event(0, done=5, size=20))
    progress.done()
    assert err.text.endswith("\n")
    assert "\r" not in err.text
    line = err.text.splitlines()[0]
    assert "25.0%" in line and "1/3" in line and "clip.mov" in line
    assert "/s" in line and "ETA" in line


def test_progress_lines_are_throttled_off_a_tty(monkeypatch):
    err = _PipedStderr()
    monkeypatch.setattr(cli.sys, "stderr", err)
    now = [1000.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    progress = cli._Progress(enabled=True)

    progress(_event(0, done=1, size=100))           # file start: logged
    progress(_event(0, done=2, size=100))           # same file, too soon: dropped
    now[0] += 0.2
    progress(_event(1, done=3, size=100))           # new file inside the gap: dropped
    assert len(err.text.splitlines()) == 1

    now[0] += cli.LOG_INTERVAL
    progress(_event(1, done=4, size=100))           # periodic line
    assert len(err.text.splitlines()) == 2

    now[0] += 2
    progress(_event(2, done=5, size=100))           # next file start
    assert len(err.text.splitlines()) == 3

    progress(_event(2, done=100, size=100))         # completion, once
    progress(_event(2, done=100, size=100))
    assert len(err.text.splitlines()) == 4
    assert "100.0%" in err.text.splitlines()[-1]


def test_quiet_progress_is_silent_off_a_tty(monkeypatch):
    err = _PipedStderr()
    monkeypatch.setattr(cli.sys, "stderr", err)
    progress = cli._Progress(enabled=False)
    progress(_event(done=10, size=10))
    progress.done()
    assert err.text == ""


class _SlowHandle:
    """Four 10-byte reads, each costing 20 s on the fake clock, and a hook that
    sees whatever has been logged so far at the moment each read happens."""

    def __init__(self, clock, on_read):
        self._clock, self._on_read, self._left = clock, on_read, 4

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, _n):
        self._on_read()
        self._clock[0] += 20.0
        if self._left:
            self._left -= 1
            return b"x" * 10
        return b""


def _slow_reads(monkeypatch, err, on_read=lambda: None):
    clock = [1000.0]
    monkeypatch.setattr(cli.sys, "stderr", err)
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cli.longpath, "open_binary",
                        lambda *a, **k: _SlowHandle(clock, on_read))


def test_report_logs_a_periodic_line_while_one_file_is_still_hashing(
        tmp_path: Path, monkeypatch):
    """A 37 GB clip must not leave the log silent for the whole read."""
    source = tmp_path / "card"
    source.mkdir()
    (source / "only.mov").write_bytes(b"x" * 40)
    err = _PipedStderr()
    _slow_reads(monkeypatch, err)
    seen_mid_file: list[str] = []

    real = cli.engine.hash_file

    def spy(path, key, *a, **k):
        digest = real(path, key, *a, **k)
        seen_mid_file.append(err.text)      # before rescan returns
        return digest

    monkeypatch.setattr(cli.engine, "hash_file", spy)
    assert cli.main(["report", "--source", str(source), "--name", "A001",
                     "--no-probe", "--report", "csv"]) == 0
    mid = seen_mid_file[0].splitlines()
    # One line when the file starts, then at least one periodic line before
    # the hash finished, each showing progress within the file.
    assert len(mid) >= 2
    assert any("%" in line and "ETA" in line for line in mid[1:])


def test_report_logs_a_completion_line(source_tree: Path, capsys):
    cli.main(["report", "--source", str(source_tree), "--name", "A001",
              "--no-probe", "--report", "csv"])
    lines = capsys.readouterr().err.splitlines()
    assert lines and lines[-1].startswith("[100.0%]")


def test_verify_does_not_claim_100_percent_before_the_last_hash_returns(
        source_tree: Path, tmp_path: Path, monkeypatch, capsys):
    destination = tmp_path / "d1"
    cli.main(["offload", "--source", str(source_tree), "--dest", str(destination),
              "--name", "A001", "--verify", "full", "--report", "mhl",
              "--no-probe", "--quiet"])
    capsys.readouterr()
    err = _PipedStderr()
    snapshots: list[str] = []
    _slow_reads(monkeypatch, err, on_read=lambda: snapshots.append(err.text))
    cli.main(["verify", str(destination)])
    assert snapshots and all("100.0%" not in text for text in snapshots)
    assert "[100.0%]" in err.text


def test_report_command_logs_progress_off_a_tty_and_quiet_silences_it(
        source_tree: Path, tmp_path: Path, monkeypatch, capsys):
    # capsys replaces stderr with a non-TTY object, the case under test.
    code = cli.main(["report", "--source", str(source_tree),
                     "--name", "A001", "--no-probe"])
    assert code == 0
    err = capsys.readouterr().err
    assert "%]" in err and err.endswith("\n") and "\r" not in err

    code = cli.main(["report", "--source", str(source_tree),
                     "--name", "A001", "--no-probe", "--quiet"])
    assert code == 0
    assert "%]" not in capsys.readouterr().err


def test_progress_renders_a_throttled_single_line(monkeypatch):
    written: list[str] = []

    class FakeStderr:
        @staticmethod
        def isatty():
            return True

        @staticmethod
        def write(text):
            written.append(text)

        @staticmethod
        def flush():
            pass

    monkeypatch.setattr(cli.sys, "stderr", FakeStderr)
    progress = cli._Progress(enabled=True)
    assert progress.enabled

    progress(cli.engine.ProgressEvent(0, 2, "clip.mov", "copy", 0, 10, 5, 10))
    rendered = "".join(written)
    assert "clip.mov" in rendered
    assert "50.0%" in rendered
    assert "1/2" in rendered
    assert rendered.startswith("\r")

    # A second event inside the throttle window is dropped.
    before = len(written)
    progress(cli.engine.ProgressEvent(0, 2, "clip.mov", "copy", 0, 10, 6, 10))
    assert len(written) == before

    # Completion always renders, throttle or not.
    progress(cli.engine.ProgressEvent(1, 2, "clip.mov", "copy", 0, 10, 10, 10))
    assert "100.0%" in "".join(written)

    progress.done()
    assert "".join(written).endswith("\r")


def test_progress_handles_a_zero_byte_job(monkeypatch):
    class FakeStderr:
        @staticmethod
        def isatty():
            return True

        write = staticmethod(lambda text: None)
        flush = staticmethod(lambda: None)

    monkeypatch.setattr(cli.sys, "stderr", FakeStderr)
    progress = cli._Progress(enabled=True)
    progress(cli.engine.ProgressEvent(0, 1, "empty", "copy", 0, 0, 0, 0))


# ------------------------------------------------------------------ safety


def test_offloading_a_card_onto_itself_is_refused(source_tree: Path, capsys):
    code = cli.main(["offload", "--source", str(source_tree),
                     "--dest", str(source_tree), "--no-probe", "--quiet"])
    assert code == 3
    assert "refused" in capsys.readouterr().err
    assert (source_tree / "notes.txt").read_text(encoding="utf-8") == "slate notes"


def test_warnings_are_printed(tmp_path: Path, capsys):
    card = tmp_path / "card"
    card.mkdir()
    (card / "empty.mov").write_bytes(b"")
    (card / "real.mov").write_bytes(b"x" * 100)

    cli.main(["offload", "--source", str(card), "--dest", str(tmp_path / "d"),
              "--verify", "full", "--no-probe", "--quiet"])
    err = capsys.readouterr().err
    assert "warning(s)" in err
    assert "empty.mov" in err


def test_an_mhl_is_written_beside_every_copy(source_tree: Path, tmp_path: Path):
    cli.main(["offload", "--source", str(source_tree),
              "--dest", str(tmp_path / "d1"), "--dest", str(tmp_path / "d2"),
              "--name", "A001", "--report", "mhl", "--no-probe", "--quiet"])
    assert (tmp_path / "d1" / "A001_Reports" / "JobReport.mhl").is_file()
    assert (tmp_path / "d2" / "A001_Reports" / "JobReport.mhl").is_file()


# ------------------------------------------------------------------ verify


def test_verify_passes_on_a_clean_tree(source_tree: Path, tmp_path: Path, capsys):
    destination = tmp_path / "d1"
    cli.main(["offload", "--source", str(source_tree), "--dest", str(destination),
              "--name", "A001", "--verify", "full", "--report", "mhl",
              "--no-probe", "--quiet"])
    capsys.readouterr()

    assert cli.main(["verify", str(destination), "--quiet"]) == 0
    out = capsys.readouterr().out
    assert "safe to erase" in out


def test_verify_logs_plain_lines_off_a_tty_and_quiet_silences_them(
        source_tree: Path, tmp_path: Path, capsys):
    destination = tmp_path / "d1"
    cli.main(["offload", "--source", str(source_tree), "--dest", str(destination),
              "--name", "A001", "--verify", "full", "--report", "mhl",
              "--no-probe", "--quiet"])
    capsys.readouterr()

    assert cli.main(["verify", str(destination)]) == 0
    err = capsys.readouterr().err
    assert "verify 1/" in err and err.endswith("\n") and "\r" not in err

    assert cli.main(["verify", str(destination), "--quiet"]) == 0
    assert "verify 1/" not in capsys.readouterr().err


def test_verify_fails_on_a_flipped_bit(source_tree: Path, tmp_path: Path, capsys):
    destination = tmp_path / "d1"
    cli.main(["offload", "--source", str(source_tree), "--dest", str(destination),
              "--name", "A001", "--verify", "full", "--report", "mhl",
              "--no-probe", "--quiet"])
    capsys.readouterr()

    victim = destination / "Clips" / "A001_C001.mov"
    payload = bytearray(victim.read_bytes())
    payload[10] ^= 0x01
    victim.write_bytes(bytes(payload))

    assert cli.main(["verify", str(destination), "--quiet"]) == 1
    out = capsys.readouterr().out
    assert "MISMATCH" in out
    assert "do not erase" in out


def test_verify_fails_on_a_missing_file(source_tree: Path, tmp_path: Path, capsys):
    destination = tmp_path / "d1"
    cli.main(["offload", "--source", str(source_tree), "--dest", str(destination),
              "--name", "A001", "--verify", "full", "--report", "mhl",
              "--no-probe", "--quiet"])
    capsys.readouterr()
    (destination / "Clips" / "A001_C002.mov").unlink()

    assert cli.main(["verify", str(destination), "--quiet"]) == 1
    assert "MISSING" in capsys.readouterr().out


def test_verify_reports_a_missing_manifest(tmp_path: Path, capsys):
    assert cli.main(["verify", str(tmp_path), "--quiet"]) == 2
    assert "no .mhl manifest" in capsys.readouterr().err


def _parse_offload(*extra: str):
    return cli.build_parser().parse_args(
        ["offload", "--source", "s", "--dest", "d", *extra])


def test_proxies_first_is_the_cli_default():
    assert _parse_offload().proxies_first is True
    assert _parse_offload("--proxies-first").proxies_first is True
    assert _parse_offload("--originals-first").proxies_first is False


def test_ordering_flags_are_mutually_exclusive():
    with pytest.raises(SystemExit):
        _parse_offload("--proxies-first", "--originals-first")


def test_ordering_flag_reaches_the_engine_options():
    assert cli._options_from(_parse_offload(), [Path("d")]).proxies_first is True
    opts = cli._options_from(_parse_offload("--originals-first"), [Path("d")])
    assert opts.proxies_first is False


def test_report_command_has_no_ordering_flag_and_still_builds_options():
    """`report` copies nothing, so it never defines the flag."""
    args = cli.build_parser().parse_args(["report", "--source", "s"])
    assert not hasattr(args, "proxies_first")
    assert cli._options_from(args, [Path("d")]).proxies_first is True


def _counted_job(video: int, audio: int, profile=None):
    """A Job carrying `video` picture files and `audio` sound files."""
    import datetime as _dt

    from offloader.models import AudioTrack, FileEntry, Job, MediaInfo, Profile

    now = _dt.datetime(2026, 8, 22, 10, 0, 0)
    job = Job(name="J", source_root=Path("src"), destination_roots=[Path("dst")],
              started=now, finished=now, profile=profile or Profile.MEDIA)
    for index in range(video):
        job.files.append(FileEntry(
            source=Path(f"clip{index}.mov"), source_root=Path("src"), size=1,
            created=now.timestamp(), modified=now.timestamp(),
            media=MediaInfo(width=1920, height=1080,
                            audio_tracks=[AudioTrack()])))
    for index in range(audio):
        job.files.append(FileEntry(
            source=Path(f"mix{index}.wav"), source_root=Path("src"), size=1,
            created=now.timestamp(), modified=now.timestamp(),
            media=MediaInfo(audio_tracks=[AudioTrack()])))
    return job


def test_summary_counts_video_on_a_picture_card(capsys):
    cli._summarize(_counted_job(video=3, audio=0), [])
    assert "(3 video)" in capsys.readouterr().out


def test_summary_counts_audio_on_a_sound_card(capsys):
    """A sound card reporting "0 video" is the one line that says nothing."""
    cli._summarize(_counted_job(video=0, audio=5), [])
    out = capsys.readouterr().out
    assert "(5 audio)" in out
    assert "video" not in out


def test_summary_counts_both_on_a_mixed_card(capsys):
    cli._summarize(_counted_job(video=2, audio=4), [])
    assert "(2 video, 4 audio)" in capsys.readouterr().out


def test_summary_omits_counts_for_a_data_transfer(capsys):
    from offloader.models import Profile

    cli._summarize(_counted_job(video=0, audio=3, profile=Profile.DATA), [])
    out = capsys.readouterr().out
    assert "audio" not in out and "video" not in out


def test_a_clip_with_dialogue_is_not_counted_twice(capsys):
    """The two counts must stay disjoint or they stop adding up."""
    job = _counted_job(video=3, audio=0)
    assert job.video_files == 3
    assert job.audio_files == 0
    cli._summarize(job, [])
    assert "(3 video)" in capsys.readouterr().out



def test_exit_code_of_a_cancelled_job_is_130_whatever_the_files_say():
    import datetime as _dt

    from offloader.models import FileEntry, FileStatus, Job

    now = _dt.datetime(2026, 8, 22, 10, 0, 0)
    for status in (None, FileStatus.VERIFIED, FileStatus.COPIED,
                   FileStatus.SKIPPED, FileStatus.CANCELLED):
        job = Job(name="J", source_root=Path("src"),
                  destination_roots=[Path("dst")], started=now, finished=now,
                  cancelled=True)
        entry = FileEntry(source=Path("a.mov"), source_root=Path("src"),
                          size=1, created=0.0, modified=0.0)
        if status is not None:
            entry.destinations.append(Destination(
                root=Path("dst"), path=Path("dst/a.mov"), status=status))
        job.files.append(entry)
        assert cli.exit_code(job) == cli.EXIT_CANCELLED == 130, status


def test_card_offload_cancelled_by_control_file_exits_130(
        tmp_path: Path, monkeypatch, capsys):
    """A plain card offload, not a timeline, cancelled through --control-file."""
    from offloader import engine

    source = tmp_path / "card"
    source.mkdir()
    for index in range(3):
        (source / f"clip{index}.mov").write_bytes(b"\x5a" * 100_000)
    claim = engine.FileControl.claim

    def claim_then_cancel(self):
        claim(self)
        self.path.write_text("cancel\n", encoding="utf-8")

    monkeypatch.setattr(engine.FileControl, "claim", claim_then_cancel)

    code = cli.main(["offload", "--source", str(source),
                     "--dest", str(tmp_path / "dest"),
                     "--control-file", str(tmp_path / "job.control"),
                     "--no-probe", "--report", "csv", "--quiet"])

    out = capsys.readouterr().out
    assert code == 130
    assert ": Cancelled" in out
    assert "3 file(s) not attempted" in out


@pytest.mark.parametrize("missing, expect", [
    ("extension", "no timeline adapter"),
    ("otio", "OpenTimelineIO"),
])
def test_missing_timeline_support_exits_2_and_names_it(
        tmp_path: Path, monkeypatch, capsys, missing, expect):
    root = tmp_path / "drive"
    root.mkdir()
    name = "cut.premiereproj" if missing == "extension" else "cut.otio"
    cut = tmp_path / name
    cut.write_text("x", encoding="utf-8")
    if missing == "otio":
        monkeypatch.setitem(sys.modules, "opentimelineio", None)

    code = cli.main(["offload", "--timeline", str(cut),
                     "--search-root", str(root),
                     "--dest", str(tmp_path / "dest"), "--quiet"])

    assert code == cli.EXIT_ERROR == 2
    err = capsys.readouterr().err
    assert expect in err
    assert not (tmp_path / "dest").exists()
