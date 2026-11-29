"""Command line interface."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import PRODUCT_NAME, __version__, engine, hashers, longpath, probe, retry, thumbs
from .models import FileStatus, Job, Profile, VerificationMode
from .reports import WRITERS, paperwork
from .util import format_elapsed, format_size

#: Filenames written inside "<name>_Reports/", matching the reference layout.
REPORT_FILENAMES = paperwork.REPORT_FILENAMES

DEFAULT_REPORTS = "pdf"

#: Exit codes for `offload`. Documented in the README; a format script keys
#: off them, so a new meaning gets a new number rather than reusing one.
EXIT_OK = 0                  # Verified, or Copied under --verify none
EXIT_FAILED = 1              # a file or a source folder failed
EXIT_ERROR = 2               # could not run (bad source, unreadable input)
EXIT_REFUSED = 3             # unsafe destination layout, nothing copied
EXIT_INCOMPLETE = 4          # nothing failed, but not everything was verified
EXIT_REPORTS_FAILED = 5      # copies good, but a report or manifest failed


class _Progress:
    """Single-line progress on stderr; silent when not a TTY."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled and sys.stderr.isatty()
        self._last = 0.0
        self._width = 0

    def __call__(self, event: engine.ProgressEvent) -> None:
        if not self.enabled:
            return
        now = time.monotonic()
        final = event.job_bytes_done >= event.job_bytes_total
        if now - self._last < 0.1 and not final:
            return
        self._last = now

        pct = (event.job_bytes_done / event.job_bytes_total * 100
               if event.job_bytes_total else 100.0)
        line = (f"  [{pct:5.1f}%] {event.stage:<6} "
                f"{event.file_index + 1}/{event.file_total}  {event.file_name}")
        line = line[:110]
        pad = max(0, self._width - len(line))
        self._width = len(line)
        sys.stderr.write("\r" + line + " " * pad)
        sys.stderr.flush()

    def done(self) -> None:
        if self.enabled and self._width:
            sys.stderr.write("\r" + " " * self._width + "\r")
            sys.stderr.flush()
            self._width = 0


def _parse_reports(value: str) -> list[str]:
    keys = [part.strip().lower() for part in value.split(",") if part.strip()]
    unknown = [key for key in keys if key not in WRITERS]
    if unknown:
        raise argparse.ArgumentTypeError(
            f"unknown report format(s): {', '.join(unknown)}; "
            f"choose from {', '.join(WRITERS)}"
        )
    return keys


def _write_reports(job: Job, formats: list[str], out_dir: Path | None,
                   logo: Path | None, footer: str | None = None) -> list[Path]:
    """Every requested report, plus one manifest inside each destination.

    `out_dir` is `--report-dir`, or None for the job's own folder. Failures
    land on `job.report_failures`, which the summary and exit code report.
    """
    return paperwork.write_reports(job, formats, report_dir=out_dir,
                                   logo=logo, footer=footer)


def _summarize(job: Job, reports: list[Path]) -> None:
    failed = [f for f in job.files if f.status is FileStatus.FAILED]
    print()
    print(f"  {job.name}: {job.final_status}")
    # The counts are meaningful only when media was probed; a generic data
    # transfer never looks inside a file, so reporting "0 video" would be noise
    # rather than information. A sound card reports its audio count instead of
    # a zero, and a card carrying both reports both.
    counts = ""
    if job.profile.probes_media:
        parts = []
        if job.video_files or not job.audio_files:
            parts.append(f"{job.video_files} video")
        if job.audio_files:
            parts.append(f"{job.audio_files} audio")
        counts = f"  ({', '.join(parts)})"
    print(f"  {job.total_files} files, {format_size(job.total_bytes)}"
          f" in {format_elapsed(job.elapsed_sec)}{counts}")
    print(f"  Verification: {job.verification_label}"
          f"{' + second source read' if job.paranoid else ''}")
    for destination in job.destination_roots:
        print(f"  -> {destination}")
    for report in reports:
        print(f"  report: {report}")
    if job.report_failures:
        print(file=sys.stderr)
        print(f"  {len(job.report_failures)} REPORT(S) FAILED:", file=sys.stderr)
        for failure in job.report_failures:
            print(f"    ! {failure}", file=sys.stderr)
    if job.scan_errors:
        print(file=sys.stderr)
        print(f"  {len(job.scan_errors)} folder(s) were not read, so "
              "their files were not copied:", file=sys.stderr)
        for problem in job.scan_errors:
            print(f"    {problem.describe()}", file=sys.stderr)
    if job.warnings:
        print(file=sys.stderr)
        print(f"  {len(job.warnings)} warning(s):", file=sys.stderr)
        for warning in job.warnings[:20]:
            print(f"    - {warning}", file=sys.stderr)
        if len(job.warnings) > 20:
            print(f"    ... and {len(job.warnings) - 20} more", file=sys.stderr)
    if failed:
        print(f"\n  {len(failed)} FAILED:", file=sys.stderr)
        for entry in failed:
            reason = next((d.error for d in entry.destinations if d.error), "unknown")
            print(f"    {entry.name}: {reason}", file=sys.stderr)


def _common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--hash", default=hashers.DEFAULT_ALGORITHM,
                        choices=sorted(hashers.algorithm_keys()),
                        help="checksum algorithm (default: %(default)s; the "
                             "engine hashes every byte on the copy path, so a "
                             "slow choice caps copy speed, md5 is ~40x slower "
                             "than the default; see 'offloader info')")
    parser.add_argument("--report", type=_parse_reports, default=DEFAULT_REPORTS,
                        metavar="FMT[,FMT...]",
                        help=f"report formats: {', '.join(WRITERS)} (default: pdf)")
    parser.add_argument("--report-dir", type=Path, default=None,
                        help="where reports go (default: <dest>/<name>_Reports)")
    parser.add_argument("--thumbs", type=int, default=4, metavar="N",
                        help="thumbnails per clip, 0 to disable (default: %(default)s)")
    parser.add_argument("--name", default=None,
                        help="job name (default: source folder name)")
    parser.add_argument("--logo", type=Path, default=None,
                        help="image for the PDF header")
    parser.add_argument("--footer", default=None, metavar="TEXT",
                        help="footer line for the PDF (default: product and version)")
    parser.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                        help="extra filename pattern to skip (repeatable)")
    parser.add_argument("--retries", type=int, default=3, metavar="N",
                        help="attempts when an error looks transient, for a "
                             "failing read, a whole-file retry after a failed "
                             "write, and a verify reread "
                             "(default: %(default)s, 1 disables)")
    parser.add_argument("--retry-wait", type=float, default=2.0, metavar="SECONDS",
                        help="pause before the first retry, backing off after "
                             "(default: %(default)s)")
    parser.add_argument("--profile", choices=[p.value for p in Profile],
                        default=Profile.MEDIA.value,
                        help="'media' (default) offloads camera cards with "
                             "ffprobe metadata, thumbnails and the BRAW check; "
                             "'data' is a generic large-data transfer that "
                             "copies and verifies but skips all media probing")
    parser.add_argument("--generic", action="store_true",
                        help="shorthand for --profile data")
    parser.add_argument("--no-probe", action="store_true",
                        help="skip ffprobe metadata and thumbnails")
    parser.add_argument("--quiet", action="store_true", help="suppress progress")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="offloader",
        description=f"{PRODUCT_NAME} — verified copy for large data transfers, "
                    f"with camera-card offload and job reports built in.",
    )
    parser.add_argument("--version", action="version",
                        version=f"{PRODUCT_NAME} {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    offload = sub.add_parser("offload", help="copy and verify a source to destinations")
    offload.add_argument("--source", type=Path, required=True,
                         help="card or folder to offload")
    offload.add_argument("--dest", type=Path, action="append", required=True,
                         dest="destinations", metavar="PATH",
                         help="destination root (repeat for multiple copies)")
    offload.add_argument("--verify", default=VerificationMode.FULL.value,
                         choices=[m.value for m in VerificationMode],
                         help="verification depth (default: %(default)s)")
    offload.add_argument("--flat", action="store_true",
                         help="do not recreate the source folder structure")
    offload.add_argument("--skip-existing", action="store_true",
                         help="skip files already present with a matching size")
    order = offload.add_mutually_exclusive_group()
    order.add_argument("--proxies-first", dest="proxies_first",
                       action="store_true", default=True,
                       help="copy the camera's proxy folders before the "
                            "originals so an edit can start early (default)")
    order.add_argument("--originals-first", dest="proxies_first",
                       action="store_false",
                       help="copy in plain tree order instead")
    offload.add_argument("--replace-existing", action="store_true",
                         help="let a copy replace a file already at the "
                              "destination whose content differs (by default "
                              "that file is kept and the copy is failed)")
    offload.add_argument("--paranoid", action="store_true",
                         help="read each source file twice and compare, to "
                              "catch a read that returned wrong bytes without "
                              "reporting an error (costs a second pass)")
    _common_options(offload)

    report = sub.add_parser(
        "report", help="regenerate reports from an existing tree without copying")
    report.add_argument("--source", type=Path, required=True,
                        help="offloaded folder to describe")
    report.add_argument("--dest", type=Path, action="append", default=[],
                        dest="destinations", metavar="PATH",
                        help="destination root to cross-check (repeatable)")
    report.add_argument("--flat", action="store_true",
                        help="destinations are flat, not structure-preserving")
    _common_options(report)

    verify = sub.add_parser(
        "verify",
        help="re-check an offloaded tree against its MHL — run this before "
             "erasing a card, and again later to catch bit rot")
    verify.add_argument("path", type=Path,
                        help="an .mhl file, or a folder to search for them")
    verify.add_argument("--allow-cache", action="store_true",
                        help="do not evict files before reading (faster, and "
                             "may verify memory rather than the device)")
    verify.add_argument("--quiet", action="store_true", help="suppress progress")

    sub.add_parser("info", help="show tool and environment status")
    sub.add_parser("gui", help="launch the desktop interface")
    return parser


def _options_from(args: argparse.Namespace, destinations: list[Path]) -> engine.OffloadOptions:
    profile = Profile.DATA if getattr(args, "generic", False) else Profile(args.profile)
    return engine.OffloadOptions(
        destinations=destinations,
        algorithm=args.hash,
        verification=VerificationMode(getattr(args, "verify", "full")),
        thumbnail_count=0 if args.no_probe else max(0, args.thumbs),
        excludes=tuple(engine.DEFAULT_EXCLUDES) + tuple(args.exclude),
        preserve_structure=not args.flat,
        skip_existing=getattr(args, "skip_existing", False),
        # `report` copies nothing, so it never defines this flag and the
        # default is inert there -- rescan() reads the tree in scan order.
        proxies_first=getattr(args, "proxies_first", True),
        job_name=args.name,
        extra_probe=not args.no_probe,
        profile=profile,
        retry=retry.RetryPolicy(attempts=max(1, args.retries),
                                delay=max(0.0, args.retry_wait)),
        paranoid=getattr(args, "paranoid", False),
        replace_existing=getattr(args, "replace_existing", False),
    )


def exit_code(job: Job) -> int:
    """The `offload` exit code for a finished job. See the EXIT_* constants."""
    status = job.copy_status
    if status == "Failed":
        return EXIT_FAILED
    if status not in ("Verified", "Copied"):
        # Incomplete (nothing to copy, or files skipped on size alone rather
        # than verified) or Cancelled. Not a failure, and not a pass either.
        return EXIT_INCOMPLETE
    if job.report_failures:
        return EXIT_REPORTS_FAILED
    return EXIT_OK


def cmd_offload(args: argparse.Namespace) -> int:
    options = _options_from(args, args.destinations)
    progress = _Progress(not args.quiet)
    job = engine.run(args.source, options, progress)
    progress.done()

    reports = _write_reports(
        job,
        args.report if isinstance(args.report, list) else _parse_reports(args.report),
        args.report_dir,
        args.logo,
        args.footer,
    )
    _summarize(job, reports)
    return exit_code(job)


def cmd_report(args: argparse.Namespace) -> int:
    options = _options_from(args, args.destinations or [args.source])
    progress = _Progress(not args.quiet)
    job = engine.rescan(args.source, args.destinations, options, progress)
    progress.done()

    reports = _write_reports(
        job,
        args.report if isinstance(args.report, list) else _parse_reports(args.report),
        args.report_dir,
        args.logo,
        args.footer,
    )
    _summarize(job, reports)
    # The same "Failed" the summary and the reports print: a failed or
    # missing destination file, a folder that could not be listed, or a
    # skipped link. `report` re-reads rather than copies, so the other
    # `offload` verdicts (Incomplete and so on) do not apply to it.
    if job.copy_status == "Failed":
        return EXIT_FAILED
    return EXIT_REPORTS_FAILED if job.report_failures else 0


def cmd_verify(args: argparse.Namespace) -> int:
    """Re-hash a tree against its manifests.

    Exit 0 only when every listed file matched. This is meant to be the gate a
    format script checks.
    """
    from . import verify as verify_mod

    target = Path(args.path)
    if target.is_file():
        manifests = [target]
    else:
        manifests = verify_mod.find_manifests(target)
    if not manifests:
        print(f"error: no .mhl manifest found under {target}", file=sys.stderr)
        return 2

    show = not args.quiet and sys.stderr.isatty()

    def progress(index: int, total: int, path: Path) -> None:
        if show:
            sys.stderr.write('\r' + f"  [{index + 1}/{total}] {path.name[:70]:<70}")
            sys.stderr.flush()

    worst = 0
    reports = []
    for manifest in manifests:
        try:
            reports.append(verify_mod.verify_manifest(
                manifest, progress=progress, bypass_cache=not args.allow_cache))
        except Exception as exc:
            print(f"error: could not read {manifest}: {exc}", file=sys.stderr)
            worst = max(worst, 2)
            continue
        if show:
            sys.stderr.write('\r' + " " * 90 + '\r')

    # Every manifest is checked before any is reported, so a rerun's manifest
    # can answer the entries an earlier failed run could not hash. Only that
    # direction: see `verify.supersede`.
    verify_mod.supersede(reports)

    for report in reports:
        manifest = report.manifest
        print('\n' + str(manifest))
        print(f"  {report.summary()}")
        for verdict in report.failures:
            print(f"  {verdict.describe()}")
        for verdict in report.superseded:
            print(f"  {verdict.describe()}")
        for verdict in report.directory_failures:
            print(f"  {verdict.describe()}")
        for warning in report.warnings:
            print(f"  warning: {warning}")
        for extra in report.unlisted[:20]:
            print(f"  not in manifest: {extra}")
        if len(report.unlisted) > 20:
            print(f"  ... and {len(report.unlisted) - 20} more not in manifest")
        if not report.passed:
            worst = max(worst, 1)

    print()
    print("VERIFIED — safe to erase the source" if worst == 0
          else "NOT VERIFIED — do not erase the source")
    return worst


def cmd_info(_args: argparse.Namespace) -> int:
    from . import sysinfo
    from .reports import fonts

    host = sysinfo.collect()
    print(f"{PRODUCT_NAME} {__version__}")
    print(f"  OS:          {host.os_version}")
    print(f"  Processors:  {host.processors}")
    print(f"  System RAM:  {host.system_ram or 'unknown'}")
    print(f"  ffprobe:     {probe.ffprobe_path() or 'NOT FOUND (metadata disabled)'}")
    print(f"  ffmpeg:      {thumbs.ffmpeg_path() or 'NOT FOUND (thumbnails disabled)'}")
    print(f"  report font: {fonts.describe()}"
          f"{'' if fonts.using_reference_fonts() else '  (Verdana missing — metrics differ)'}")
    enabled = longpath.os_long_paths_enabled()
    if enabled is not None:
        prefix = "\\\\?\\"
        note = ("also applied" if enabled
                else "required for destinations past 260 characters")
        print(f"  long paths:  Windows support {'on' if enabled else 'off'};"
              f" {prefix} prefix {note}")
    print("  checksums:   " + "; ".join(
        f"{key} ({alg.speed})" if alg.speed else key
        for key, alg in sorted(hashers.ALGORITHMS.items())))
    print(f"  reports:     {', '.join(WRITERS)}")
    print(f"  profiles:    {', '.join(p.value for p in Profile)} "
          f"(--profile; 'data' skips media probing for generic transfers)")
    return 0


def cmd_gui(_args: argparse.Namespace) -> int:
    from .gui.app import main as gui_main

    return gui_main([sys.argv[0]])


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {"offload": cmd_offload, "report": cmd_report,
                "verify": cmd_verify, "info": cmd_info, "gui": cmd_gui}
    try:
        return handlers[args.command](args)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except engine.UnsafeDestination as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
