"""CSV/TXT job report — one row per source/destination pair."""

from __future__ import annotations

import csv
from pathlib import Path

from ..models import Job
from ..util import format_file_datetime, format_size, xml_safe

#: First characters a spreadsheet reads as the start of a formula. Tab,
#: carriage return and line feed are here because Excel strips them before
#: deciding (OWASP CSV injection guidance). So are the full-width forms of
#: `=`, `+`, `-` and `@` (U+FF1D, U+FF0B, U+FF0D, U+FF20), which some
#: spreadsheet locales fold to the ASCII operators.
_FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r", "\n",
                     "\uFF1D", "\uFF0B", "\uFF0D", "\uFF20")


def _neutralise(value: str) -> str:
    """Stop a spreadsheet evaluating a cell that came off a card.

    A filename, path, job name or metadata value is untrusted, and a file
    called `=HYPERLINK(...)` becomes a live formula when the CSV is opened.
    The standard mitigation is a leading apostrophe, which spreadsheets show
    as text. A script reading the CSV sees the apostrophe.

    Only strings reach here: every column that holds a number is written as
    an int, or as an unsigned formatted string (fps, duration, size), so no
    legitimate value starts with a trigger character.
    """
    return "'" + value if value.startswith(_FORMULA_TRIGGERS) else value


class SafeWriter:
    """A csv.writer that cannot be killed by a filename.

    The underlying stream is UTF-8 with the default strict error handling, so
    a name carrying a lone surrogate raises UnicodeEncodeError mid-row and
    takes the whole report with it. Filtering here covers every column at
    once, and matches what the MHL writer has always done.

    It also neutralises spreadsheet formulas (see `_neutralise`), here rather
    than per column so no row, present or future, can forget.
    """

    def __init__(self, writer) -> None:
        self._writer = writer

    def writerow(self, values) -> None:
        self._writer.writerow(
            [_neutralise(xml_safe(v)) if isinstance(v, str) else v
             for v in values])

COLUMNS = [
    "File Name",
    "Relative Path",
    "Size (bytes)",
    "Size",
    "Checksum Type",
    "Source Checksum",
    "Source Path",
    "Destination",
    "Destination Path",
    "Destination Checksum",
    "Status",
    "Created",
    "Modified",
    "Container",
    "Resolution",
    "Video Codec",
    "FPS",
    "Duration (sec)",
    "Frames",
    "Timecode",
    "Camera",
    "Lens",
    "Reel",
    "Scene",
    "Take",
    "Good Take",
    "Colour Science",
    "Error",
    # Appended rather than slotted in beside the file columns, so an existing
    # consumer reading by index is unaffected.
    "Companion Of",
    # Sound-card and audio columns, appended after the original set for the
    # same reason.
    "Audio Codec",
    "Audio Channels",
    "Sample Rate (Hz)",
    "Bit Depth",
    "Recorder",
    "Project",
    "Track Names",
    "Note",
]


def _good_take(media) -> str:
    """The circled take, from whichever department marked it."""
    flag = media.camera.good_take
    if flag is None:
        flag = media.sound.circled
    if flag is None:
        return ""
    return "yes" if flag else "no"


def _audio_columns(media) -> list:
    """Codec, channels, sample rate and bit depth of the first audio track."""
    if not media.audio_tracks:
        return ["", "", "", ""]
    track = media.audio_tracks[0]
    return [
        track.codec or "",
        track.channels or "",
        track.sample_rate_hz or "",
        track.bit_depth or "",
    ]


#: The heading every report gives the media a timeline job did not supply.
UNRESOLVED_TITLE = "Unresolved timeline references, NOT supplied by this job"
WARNINGS_TITLE = "Job warnings"


def write_csv(job: Job, path: Path, *, delimiter: str = ",", **_options) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = SafeWriter(csv.writer(handle, delimiter=delimiter))
        writer.writerow([f"# {job.name}"])
        writer.writerow([
            f"# Source: {job.source_root}",
            f"Files: {job.total_files}",
            f"Size: {format_size(job.total_bytes)}",
            f"Verification: {job.verification_label}",
            f"Status: {job.final_status}",
        ])
        writer.writerow(COLUMNS)

        for entry in job.files:
            media = entry.media
            base = [
                entry.name,
                str(entry.relative),
                entry.size,
                format_size(entry.size),
                job.hash_label,
                entry.checksum or "",
                str(entry.source),
            ]
            tail = [
                media.container or "",
                f"{media.width}x{media.height}" if media.is_video else "",
                media.video_codec or "",
                f"{media.fps:.3f}" if media.fps else "",
                f"{media.duration_sec:.3f}" if media.duration_sec else "",
                media.frame_count or "",
                media.timecode or "",
                media.camera.model or "",
                media.camera.lens or "",
                media.camera.reel or media.sound.tape or "",
                media.camera.scene or media.sound.scene or "",
                media.camera.take or media.sound.take or "",
                _good_take(media),
                media.camera.colour_science or "",
            ]
            extra = [
                # The first track speaks for the file: a sound card's rows are
                # one track each, and a clip's extra tracks share its format.
                *_audio_columns(media),
                media.sound.recorder or "",
                media.sound.project or "",
                "; ".join(media.sound.track_names),
                # iXML's note first; a recorder with no iXML often puts
                # the same thing in the bext description.
                media.sound.note or media.sound.description or "",
            ]

            belongs_to = entry.companion_of.name if entry.companion_of else ""

            if not entry.destinations:
                writer.writerow(base + ["", "", "", "Skipped",
                                        format_file_datetime(entry.created),
                                        format_file_datetime(entry.modified)]
                                + tail + ["", belongs_to] + extra)
                continue

            for number, destination in enumerate(entry.destinations, start=1):
                writer.writerow(
                    base
                    + [
                        f"Destination {number}",
                        str(destination.path),
                        destination.checksum or "",
                        destination.status.value,
                        format_file_datetime(entry.created),
                        format_file_datetime(entry.modified),
                    ]
                    + tail
                    + [destination.error or "", belongs_to]
                    + extra
                )

        # Append comments only after the file rows. Readers can still take
        # row 3 as the header and stop at the first blank row.
        for title, lines in ((UNRESOLVED_TITLE, job.unresolved),
                             (WARNINGS_TITLE, job.warnings)):
            if not lines:
                continue
            writer.writerow([])
            writer.writerow([f"# {title} ({len(lines)})"])
            for line in lines:
                writer.writerow([f"# {line}"])
    return path
