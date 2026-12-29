"""Report output tests.

The PDF assertions read the generated document back with PyMuPDF and check that
text lands on the coordinates measured from the reference JobReport.pdf. That
makes layout drift a test failure rather than something you notice months later
in a delivery.
"""

from __future__ import annotations

import csv
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from offloader.models import Job
from offloader.reports import layout, write_csv, write_html, write_mhl, write_pdf

fitz = pytest.importorskip("fitz", reason="PyMuPDF needed to inspect the PDF")


def _spans(page) -> list[dict]:
    return [
        span
        for block in page.get_text("dict")["blocks"] if block["type"] == 0
        for line in block["lines"]
        for span in line["spans"]
    ]


def _find(spans: list[dict], text: str) -> dict:
    for span in spans:
        if span["text"].strip() == text.strip():
            return span
    raise AssertionError(f"no span matching {text!r}")


@pytest.fixture
def rendered(sample_job: Job, tmp_path: Path):
    path = write_pdf(sample_job, tmp_path / "JobReport.pdf")
    with fitz.open(path) as document:
        yield document


def test_page_is_landscape_letter(rendered):
    assert (round(rendered[0].rect.width), round(rendered[0].rect.height)) == (792, 612)


def test_title_lands_on_reference_coordinates(rendered):
    title = _find(_spans(rendered[0]), "A001")
    assert title["origin"] == pytest.approx((layout.TITLE_X, layout.TITLE_BASELINE), abs=0.5)
    assert title["size"] == pytest.approx(layout.SIZE_TITLE, abs=0.01)


@pytest.mark.parametrize(
    "label,column,row",
    [
        ("Final Status:", 0, 0),
        ("Verification Type:", 0, 2),
        ("Total Files:", 0, 3),
        ("Offload Start Date:", 1, 0),
        ("Video Files:", 1, 3),
        ("OS Version:", 2, 1),
        ("System Ram:", 2, 3),
    ],
)
def test_header_grid_matches_reference(rendered, label, column, row):
    span = _find(_spans(rendered[0]), label)
    assert span["origin"][0] == pytest.approx(layout.HEADER_COLUMNS[column][0], abs=0.5)
    assert span["origin"][1] == pytest.approx(layout.HEADER_BASELINES[row], abs=0.5)
    assert span["size"] == pytest.approx(layout.SIZE_HEADER, abs=0.01)


def test_header_values_never_cross_into_the_next_column(rendered):
    spans = _spans(rendered[0])
    for column, (_, value_x) in enumerate(layout.HEADER_COLUMNS[:-1]):
        limit = layout.HEADER_COLUMNS[column + 1][0]
        for span in spans:
            if (abs(span["origin"][0] - value_x) < 0.5
                    and span["origin"][1] <= layout.HEADER_BASELINES[-1]):
                assert span["bbox"][2] <= limit, f"{span['text']!r} overruns column"


def test_first_clip_row_sits_below_the_header_rule(rendered):
    name = _find(_spans(rendered[0]), "A001_C001.mov")
    expected = layout.CONTENT_TOP_FIRST + layout.NAME_BASELINE_OFFSET
    assert name["origin"] == pytest.approx((layout.TEXT_X, expected), abs=0.5)
    assert name["size"] == pytest.approx(layout.SIZE_NAME, abs=0.01)


def test_contact_sheet_fills_the_reference_cells(rendered):
    images = sorted(rendered[0].get_image_info(), key=lambda i: i["bbox"][0])
    strip = [i for i in images if i["bbox"][0] >= layout.THUMB_X0 - 0.5]
    assert len(strip) == layout.THUMB_COUNT

    for slot, image in enumerate(strip):
        x0, y0, x1, y1 = image["bbox"]
        assert x0 == pytest.approx(
            layout.THUMB_X0 + slot * layout.THUMB_WIDTH, abs=0.5)
        assert x1 - x0 == pytest.approx(layout.THUMB_WIDTH, abs=0.5)
        assert y0 == pytest.approx(layout.CONTENT_TOP_FIRST, abs=0.5)
        assert y1 - y0 == pytest.approx(layout.THUMB_HEIGHT, abs=0.5)
    assert strip[-1]["bbox"][2] == pytest.approx(layout.THUMB_X1, abs=0.5)


def test_a_file_without_thumbnails_shifts_its_text_clear_of_the_icon(rendered):
    name = _find(_spans(rendered[0]), "notes.txt")
    assert name["origin"][0] == pytest.approx(layout.ICON_TEXT_X, abs=0.5)


def test_metadata_lines_use_the_reference_leading(rendered):
    spans = _spans(rendered[0])
    checksum = _find(spans, "XXHash-64 Checksum:")
    size = _find(spans, "Size:")
    assert checksum["origin"][1] == pytest.approx(
        layout.CONTENT_TOP_FIRST + layout.META_BASELINE_OFFSETS[0], abs=0.5)
    assert size["origin"][1] == pytest.approx(
        layout.CONTENT_TOP_FIRST + layout.META_BASELINE_OFFSETS[1], abs=0.5)


def test_alternating_band_uses_the_reference_wash(rendered):
    bands = [
        d for d in rendered[0].get_drawings()
        if d["type"] == "f" and d["rect"].width > 700
    ]
    assert bands, "expected at least one banded row"
    band = bands[0]
    assert band["fill"] == pytest.approx(layout.BAND_FILL, abs=0.001)
    assert band["fill_opacity"] == pytest.approx(layout.BAND_ALPHA, abs=0.01)
    assert band["rect"].x0 == pytest.approx(layout.BAND_X0, abs=0.5)
    assert band["rect"].x1 == pytest.approx(layout.BAND_X1, abs=0.5)


def test_footer_appears_on_every_page(rendered):
    for number, page in enumerate(rendered, start=1):
        spans = _spans(page)
        page_label = _find(spans, f"Page {number}")
        assert page_label["origin"][1] == pytest.approx(layout.FOOTER_BASELINE, abs=0.5)


def test_detail_section_header_and_paths_are_present(rendered):
    text = "\n".join(page.get_text() for page in rendered)
    assert "All file details for root source: A001" in text
    assert "Full Path:" in text
    assert "Destination 1:" in text


def test_every_file_appears_in_the_detail_listing(sample_job: Job, rendered):
    text = "\n".join(page.get_text() for page in rendered)
    for entry in sample_job.files:
        assert entry.name in text
        assert str(entry.size) in text        # exact byte count, as in the reference


def test_nothing_is_drawn_outside_the_page(rendered):
    for page in rendered:
        for span in _spans(page):
            assert span["bbox"][0] >= -0.5
            assert span["bbox"][2] <= layout.PAGE_WIDTH + 0.5
            assert span["bbox"][3] <= layout.PAGE_HEIGHT + 0.5


def test_long_paths_are_elided_rather_than_overrun(sample_job: Job, tmp_path: Path):
    deep = tmp_path.joinpath(*[f"a-very-long-directory-name-{i:02d}" for i in range(12)])
    sample_job.files[0].destinations[0].path = deep / "clip.mov"
    path = write_pdf(sample_job, tmp_path / "long.pdf")
    with fitz.open(path) as document:
        for page in document:
            for span in _spans(page):
                assert span["bbox"][2] <= layout.PAGE_WIDTH + 0.5


def test_pagination_spills_to_more_pages(sample_job: Job, tmp_path: Path):
    sample_job.files = sample_job.files * 12
    path = write_pdf(sample_job, tmp_path / "many.pdf")
    with fitz.open(path) as document:
        assert document.page_count > 2
        assert f"Page {document.page_count}" in document[-1].get_text()


# ------------------------------------------------------------------ CSV


def test_csv_job_warnings_follow_existing_rows(sample_job: Job, tmp_path: Path):
    sample_job.unresolved = ["missing.mov"]
    path = write_csv(sample_job, tmp_path / "report.csv")
    with path.open(encoding="utf-8", newline="") as stream:
        original = list(csv.reader(stream))
    sample_job.warnings = ['=clip, "one".mov was empty', "kept the old manifest"]
    write_csv(sample_job, path)
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream))

    assert rows == original + [
        [], ["# Job warnings (2)"],
        ['# =clip, "one".mov was empty'], ["# kept the old manifest"],
    ]


def test_html_job_warnings_are_escaped_and_separate(sample_job: Job, tmp_path: Path):
    sample_job.unresolved = ["missing.mov"]
    sample_job.warnings = ["skipped <clip> & sound", "empty file"]
    text = write_html(sample_job, tmp_path / "report.html").read_text(encoding="utf-8")
    assert "missing.mov" in text
    assert text.index("missing.mov") < text.index("Job warnings (2)") < text.index("A001_C001.mov")
    assert "<li>skipped &lt;clip&gt; &amp; sound</li><li>empty file</li>" in text


def test_pdf_job_warnings_wrap_and_paginate(sample_job: Job, tmp_path: Path):
    long_path = "disk/" * 80 + "last.mov"
    sample_job.warnings = [f"Warning for clip {i:03}" for i in range(80)] + [long_path]
    path = write_pdf(sample_job, tmp_path / "report.pdf", detail_section=False)
    with fitz.open(path) as doc:
        assert len(doc) >= 2
        spans = [span for page in doc for span in _spans(page)]
        title = _find(spans, "Job warnings (81)")
        assert title["origin"][0] == pytest.approx(layout.DETAIL_TITLE_X)
        entries = [s for s in spans if s["text"].startswith("Warning for clip")]
        assert [s["text"] for s in entries] == sample_job.warnings[:-1]
        for span in entries:
            assert layout.CONTENT_TOP <= span["origin"][1] <= layout.CONTENT_BOTTOM
        assert long_path in "".join(s["text"] for s in spans)
        for span in spans:
            if "disk/" in span["text"]:
                assert span["bbox"][2] <= layout.DETAIL_MAX_X + 0.1
        for page in doc:
            footer = _find(_spans(page), f"Page {page.number + 1}")
            assert footer["origin"][1] == pytest.approx(layout.FOOTER_BASELINE)


def test_no_job_warnings_section_on_clean_reports(sample_job: Job, tmp_path: Path):
    assert "Job warnings" not in write_html(
        sample_job, tmp_path / "clean.html").read_text(encoding="utf-8")
    assert "Job warnings" not in write_csv(
        sample_job, tmp_path / "clean.csv").read_text(encoding="utf-8")
    with fitz.open(write_pdf(sample_job, tmp_path / "clean.pdf")) as doc:
        assert "Job warnings" not in "".join(page.get_text() for page in doc)


def test_csv_has_a_row_per_destination(sample_job: Job, tmp_path: Path):
    path = write_csv(sample_job, tmp_path / "JobReport.csv")
    rows = list(csv.reader(path.read_text(encoding="utf-8").splitlines()))
    header = next(r for r in rows if r and r[0] == "File Name")
    body = rows[rows.index(header) + 1:]

    assert len(body) == sum(len(f.destinations) for f in sample_job.files)
    record = dict(zip(header, body[0], strict=True))
    assert record["File Name"] == "A001_C001.mov"
    assert record["Source Checksum"] == "cd4990759f33f032"
    assert record["Status"] == "Verified"
    assert record["Size (bytes)"] == "258758961"


@pytest.mark.parametrize("trigger", [
    "=", "+", "-", "@", chr(9), chr(13), chr(10),
    "\uFF1D", "\uFF0B", "\uFF0D", "\uFF20"])
def test_csv_neutralises_formula_triggers_in_every_column(
        trigger: str, sample_job: Job, tmp_path: Path):
    """A card's names and metadata are untrusted; a spreadsheet would run a
    cell that opens with a trigger character as a formula."""
    evil = trigger + "HYPERLINK(1)"
    entry = sample_job.files[0]
    sample_job.name = evil
    entry.source = entry.source.with_name(evil)
    entry.media.camera.model = evil
    entry.media.sound.note = evil
    entry.destinations[0].error = evil
    entry.destinations[0].path = entry.destinations[0].path.with_name(evil)

    path = write_csv(sample_job, tmp_path / "JobReport.csv")
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    header = next(r for r in rows if r and r[0] == "File Name")
    record = dict(zip(header, rows[rows.index(header) + 1], strict=True))

    for column in ("File Name", "Camera", "Note", "Error"):
        assert record[column] == "'" + evil, column
    # A path opens with a drive or a slash, so it is not a trigger itself.
    assert record["Destination Path"].endswith(evil)
    # The preamble starts with "#", so it was never at risk.
    assert rows[0] == ["# " + evil]


def test_csv_leaves_ordinary_cells_and_numbers_alone(
        sample_job: Job, tmp_path: Path):
    path = write_csv(sample_job, tmp_path / "JobReport.csv")
    rows = list(csv.reader(path.read_text(encoding="utf-8").splitlines()))
    header = next(r for r in rows if r and r[0] == "File Name")
    record = dict(zip(header, rows[rows.index(header) + 1], strict=True))

    assert record["File Name"] == "A001_C001.mov"
    assert record["Size (bytes)"] == "258758961"
    assert record["FPS"] == "24.000"
    assert record["Frames"] == "6022"
    assert record["Timecode"] == "12:54:38:12 NDF"
    assert not any(cell.startswith("'") for row in rows for cell in row)
    assert rows[rows.index(header)] == header


def test_csv_header_row_is_unchanged_and_round_trips(
        sample_job: Job, tmp_path: Path):
    from offloader.reports.csv_report import COLUMNS

    sample_job.files[0].media.camera.lens = "=1+1"
    path = write_csv(sample_job, tmp_path / "JobReport.csv")
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert COLUMNS in rows
    body = rows[rows.index(COLUMNS) + 1]
    assert len(body) == len(COLUMNS)
    assert body[COLUMNS.index("Lens")] == "'=1+1"


# ------------------------------------------------------------------ MHL


def test_mhl_is_valid_and_relative(sample_job: Job, tmp_path: Path):
    out = tmp_path / "backup" / "JobReport.mhl"
    write_mhl(sample_job, out)
    root = ET.parse(out).getroot()

    assert root.tag == "hashlist"
    assert root.get("version") == "1.1"
    hashes = root.findall("hash")
    assert len(hashes) == len(sample_job.files)

    first = hashes[0]
    assert first.findtext("file") == "Clips/A001_C001.mov"   # relative to the MHL
    assert first.findtext("size") == "258758961"
    assert first.findtext("xxh64") == "cd4990759f33f032"


def test_mhl_lists_a_file_without_a_checksum_unhashed(sample_job: Job, tmp_path: Path):
    """It used to be omitted, which made the manifest read as complete. Listed
    with no checksum element, `verify` reports it as unhashed and fails."""
    sample_job.files[1].checksum = None
    sample_job.files[1].destinations[0].checksum = None
    root = ET.parse(write_mhl(sample_job, tmp_path / "j.mhl")).getroot()
    hashes = root.findall("hash")
    assert len(hashes) == 2
    assert hashes[1].findtext("xxh64") is None
    assert hashes[1].findtext("size") is not None


# ------------------------------------------------------------------ HTML


def test_html_is_self_contained(sample_job: Job, tmp_path: Path):
    path = write_html(sample_job, tmp_path / "JobReport.html")
    document = path.read_text(encoding="utf-8")

    assert document.startswith("<!doctype html>")
    assert "All file details for root source: A001" in document
    assert "cd4990759f33f032" in document
    # No external requests: the page must render offline.
    assert "http://" not in document
    assert "https://" not in document


def test_html_escapes_hostile_filenames(sample_job: Job, tmp_path: Path):
    sample_job.files[0].source = sample_job.source_root / "<script>alert(1)</script>.mov"
    document = write_html(sample_job, tmp_path / "x.html").read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in document
    assert "&lt;script&gt;" in document


def test_mhl_survives_a_control_character_in_a_filename(sample_job: Job, tmp_path: Path):
    """XML 1.0 has no way to represent most C0 controls, so ElementTree would
    emit a document no parser can read — stranding verification of the whole
    delivery over one bad filename. Found by property-based testing."""
    sample_job.files[0].destinations[0].path = (
        sample_job.destination_roots[0] / "clip\x1f\x00.mov"
    )
    out = write_mhl(sample_job, tmp_path / "JobReport.mhl")

    root = ET.parse(out).getroot()            # must not raise
    names = [node.findtext("file") for node in root.findall("hash")]
    assert any("�" in (name or "") for name in names)
    assert not any("\x1f" in (name or "") or "\x00" in (name or "") for name in names)


def test_mhl_preserves_ordinary_unicode(sample_job: Job, tmp_path: Path):
    sample_job.files[0].destinations[0].path = (
        sample_job.destination_roots[0] / "A001_café_日本.mov"
    )
    root = ET.parse(write_mhl(sample_job, tmp_path / "j.mhl")).getroot()
    assert any("café_日本" in (n.findtext("file") or "") for n in root.findall("hash"))


# ------------------------------------------------------- audio-only offloads


def _sound_job(tmp_path: Path) -> Job:
    """A sound recorder's card: broadcast WAVs, no picture anywhere."""
    import datetime as _dt

    from offloader.models import AudioTrack, Destination, FileEntry, MediaInfo

    source_root = tmp_path / "SOUND_A"
    dest_root = tmp_path / "backup"
    now = _dt.datetime(2026, 8, 22, 10, 0, 0)

    job = Job(name="SOUND_A", source_root=source_root, destination_roots=[dest_root],
              started=now, finished=now + _dt.timedelta(minutes=1))
    for index in (1, 2):
        source = source_root / f"MIX_{index:03d}.wav"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"RIFF" + b"0" * 512)
        job.files.append(FileEntry(
            source=source, source_root=source_root, size=576_712,
            created=now.timestamp(), modified=now.timestamp(),
            checksum=f"aaaa{index:04d}",
            media=MediaInfo(
                container="WAVE", duration_sec=182.5, timecode="10:00:00.000",
                audio_tracks=[AudioTrack(channels=2, layout="stereo",
                                         codec="LINEAR PCM", sample_rate_hz=48000,
                                         bit_depth=24, bit_rate_kbps=2304.0)],
            ),
            destinations=[Destination(root=dest_root,
                                      path=dest_root / f"MIX_{index:03d}.wav")],
        ))
    return job


def test_a_sound_card_counts_audio_files_not_video(tmp_path: Path):
    job = _sound_job(tmp_path)
    assert (job.audio_files, job.video_files) == (2, 0)
    assert job.is_audio_only


def test_a_card_with_pictures_is_not_audio_only(sample_job: Job):
    assert not sample_job.is_audio_only
    assert sample_job.video_files >= 1


def test_the_pdf_header_cell_reports_audio_on_a_sound_card(tmp_path: Path):
    """The reference grid has four rows, so the cell is borrowed, not added."""
    path = write_pdf(_sound_job(tmp_path), tmp_path / "JobReport.pdf")
    with fitz.open(path) as document:
        spans = _spans(document[0])
        label = _find(spans, "Audio Files:")
        with pytest.raises(AssertionError):
            _find(spans, "Video Files:")

    # And it sits exactly where "Video Files:" sits on a picture card.
    reference = write_pdf(_sound_job(tmp_path), tmp_path / "again.pdf")
    with fitz.open(reference) as document:
        assert _find(_spans(document[0]), "Audio Files:")["bbox"] == label["bbox"]


def test_the_pdf_header_cell_still_reports_video_on_a_picture_card(sample_job: Job,
                                                                   tmp_path: Path):
    path = write_pdf(sample_job, tmp_path / "JobReport.pdf")
    with fitz.open(path) as document:
        assert _find(_spans(document[0]), "Video Files:")


def test_the_pdf_reads_a_sound_format_line_on_a_sound_card(tmp_path: Path):
    path = write_pdf(_sound_job(tmp_path), tmp_path / "JobReport.pdf")
    with fitz.open(path) as document:
        text = "".join(page.get_text() for page in document)
    assert "48 kHz" in text and "24-bit" in text
    assert "TC: 10:00:00.000" in text
    assert "48000 hz" not in text


def test_the_video_audio_line_is_left_as_the_reference_renders_it(sample_job: Job,
                                                                  tmp_path: Path):
    """A clip's audio line matches ShotPut; only a sound card's is rewritten."""
    path = write_pdf(sample_job, tmp_path / "JobReport.pdf")
    with fitz.open(path) as document:
        text = "".join(page.get_text() for page in document)
    assert "48000 hz" in text
    assert "24-bit" not in text


def test_the_csv_carries_the_audio_columns(tmp_path: Path):
    path = write_csv(_sound_job(tmp_path), tmp_path / "JobReport.csv")
    rows = list(csv.reader(path.open(encoding="utf-8")))
    header = rows[2]
    for column in ("Audio Codec", "Audio Channels", "Sample Rate (Hz)", "Bit Depth"):
        assert column in header
    first = rows[3]
    assert first[header.index("Sample Rate (Hz)")] == "48000"
    assert first[header.index("Bit Depth")] == "24"
    assert first[header.index("Resolution")] == ""
    assert len(first) == len(header), "every row must still match the header width"


def test_the_csv_audio_columns_are_blank_for_a_file_with_no_tracks(sample_job: Job,
                                                                   tmp_path: Path):
    for entry in sample_job.files:
        entry.media.audio_tracks = []
    path = write_csv(sample_job, tmp_path / "JobReport.csv")
    rows = list(csv.reader(path.open(encoding="utf-8")))
    header = rows[2]
    for row in rows[3:]:
        assert row[header.index("Audio Codec")] == ""
        assert len(row) == len(header)


def test_the_html_header_reports_audio_on_a_sound_card(tmp_path: Path):
    path = write_html(_sound_job(tmp_path), tmp_path / "JobReport.html")
    text = path.read_text(encoding="utf-8")
    assert "Audio Files" in text and "Video Files" not in text
    assert "48 kHz" in text and "24-bit" in text


# ------------------------------------------------------- the slate from iXML


def _slated_job(tmp_path: Path) -> Job:
    """A sound job whose takes carry iXML, as a recorder would leave them."""
    from offloader.models import SoundInfo

    job = _sound_job(tmp_path)
    for index, entry in enumerate(job.files, start=1):
        entry.media.sound = SoundInfo(
            project="ChairsDoc", scene="12A", take=str(index), tape="SR082226",
            note="wind on the boom", circled=(index == 2),
            recorder="Sound Devices 833", track_names=["Boom", "Lav 1"],
            timecode_rate=25.0,
        )
        entry.media.timecode = "10:00:00:00 NDF"
    return job


def test_the_pdf_shows_the_sound_slate(tmp_path: Path):
    path = write_pdf(_slated_job(tmp_path), tmp_path / "JobReport.pdf")
    with fitz.open(path) as document:
        text = "".join(page.get_text() for page in document)

    assert "Roll SR082226" in text and "Scene 12A" in text and "Take 1" in text
    assert "Note: wind on the boom" in text
    assert "CIRCLED" in text
    assert "10:00:00:00 NDF" in text


def test_the_pdf_names_the_tracks_instead_of_their_shape(tmp_path: Path):
    """"Boom, Lav 1" tells an editor what "2 Stereo track" cannot."""
    path = write_pdf(_slated_job(tmp_path), tmp_path / "JobReport.pdf")
    with fitz.open(path) as document:
        text = "".join(page.get_text() for page in document)
    assert "Boom, Lav 1" in text
    assert "Stereo track" not in text


def test_an_unslated_sound_card_still_names_the_channel_shape(tmp_path: Path):
    """No iXML means no track names, and the generic label is still right."""
    path = write_pdf(_sound_job(tmp_path), tmp_path / "JobReport.pdf")
    with fitz.open(path) as document:
        text = "".join(page.get_text() for page in document)
    assert "Stereo track" in text


def test_the_slate_lines_survive_the_metadata_line_cap(tmp_path: Path):
    """Seven baselines, and a slated take fills every one of them."""
    from offloader.reports import layout
    from offloader.reports.pdf import PdfReport

    job = _slated_job(tmp_path)
    writer = PdfReport.__new__(PdfReport)
    writer.job = job
    lines = writer._metadata_lines(job.files[0])
    assert len(lines) <= len(layout.META_BASELINE_OFFSETS)
    rendered = [" ".join(run.text for run in line) for line in lines]
    assert any("Roll SR082226" in line for line in rendered), rendered
    assert any("Boom, Lav 1" in line for line in rendered), rendered


def test_the_csv_slate_columns_take_from_whichever_department_wrote_them(
        tmp_path: Path):
    path = write_csv(_slated_job(tmp_path), tmp_path / "JobReport.csv")
    rows = list(csv.reader(path.open(encoding="utf-8")))
    header, first, second = rows[2], rows[3], rows[4]

    assert first[header.index("Reel")] == "SR082226"
    assert first[header.index("Scene")] == "12A"
    assert first[header.index("Take")] == "1"
    assert first[header.index("Recorder")] == "Sound Devices 833"
    assert first[header.index("Project")] == "ChairsDoc"
    assert first[header.index("Track Names")] == "Boom; Lav 1"
    assert first[header.index("Note")] == "wind on the boom"
    # Only the second take was circled.
    assert first[header.index("Good Take")] == "no"
    assert second[header.index("Good Take")] == "yes"
    assert all(len(row) == len(header) for row in rows[3:])


def test_the_csv_camera_slate_still_wins_on_a_picture_card(sample_job: Job,
                                                           tmp_path: Path):
    path = write_csv(sample_job, tmp_path / "JobReport.csv")
    rows = list(csv.reader(path.open(encoding="utf-8")))
    header = rows[2]
    for row in rows[3:]:
        assert row[header.index("Recorder")] == ""
        assert len(row) == len(header)


def test_the_html_shows_the_slate_and_the_tracks(tmp_path: Path):
    path = write_html(_slated_job(tmp_path), tmp_path / "JobReport.html")
    text = path.read_text(encoding="utf-8")
    assert "Roll SR082226" in text
    assert "Sound Devices 833" in text
    assert "1 Boom" in text and "2 Lav 1" in text
    assert "wind on the boom" in text


def test_the_html_escapes_what_the_card_wrote(tmp_path: Path):
    """iXML is attacker-controlled text; it must not reach the page as markup."""
    job = _slated_job(tmp_path)
    job.files[0].media.sound.note = "<script>alert(1)</script>"
    path = write_html(job, tmp_path / "JobReport.html")
    text = path.read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in text
    assert "&lt;script&gt;" in text

def test_pdf_document_title_carries_route_and_date(sample_job: Job, tmp_path: Path):
    """A stack of reports is told apart by this title in a file manager or a
    browser tab; "Offload Job Report" identified nothing."""
    path = write_pdf(sample_job, tmp_path / "JobReport.pdf")
    with fitz.open(path) as document:
        title = document.metadata["title"]
    assert sample_job.name in title
    assert str(sample_job.source_root) in title
    assert str(sample_job.destination_roots[0]) in title
    assert f"{sample_job.started:%Y-%m-%d}" in title


#: The header as it was before the sound-card columns, written out literally
#: (from origin/main) so a change to COLUMNS cannot quietly move them too.
PRE_SOUND_HEADER = [
    "File Name", "Relative Path", "Size (bytes)", "Size", "Checksum Type",
    "Source Checksum", "Source Path", "Destination", "Destination Path",
    "Destination Checksum", "Status", "Created", "Modified", "Container",
    "Resolution", "Video Codec", "FPS", "Duration (sec)", "Frames", "Timecode",
    "Camera", "Lens", "Reel", "Scene", "Take", "Good Take", "Colour Science",
    "Error", "Companion Of",
]


def test_the_csv_keeps_existing_columns_in_place(tmp_path: Path):
    """REGRESSION. New columns are appended so index-based consumers are
    unaffected; the sound columns had been inserted mid-row."""
    path = write_csv(_sound_job(tmp_path), tmp_path / "JobReport.csv")
    rows = list(csv.reader(path.open(encoding="utf-8")))
    header = rows[2]
    assert header[:len(PRE_SOUND_HEADER)] == PRE_SOUND_HEADER
    assert header[len(PRE_SOUND_HEADER):] == [
        "Audio Codec", "Audio Channels", "Sample Rate (Hz)", "Bit Depth",
        "Recorder", "Project", "Track Names", "Note"]
    first = dict(zip(header, rows[3], strict=True))
    assert first["Bit Depth"] == "24"
