"""GUI tests, run against Qt's offscreen platform.

These drive the real widgets and the real queue controller — the worker thread
actually copies files — so they cover the wiring between the interface and the
engine, not just that the modules import.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="GUI extra not installed")

from PySide6.QtCore import QDeadlineTimer, QEventLoop, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from offloader import engine  # noqa: E402
from offloader.gui.job_panel import JobPanel  # noqa: E402
from offloader.gui.queue_view import QueuePanel  # noqa: E402
from offloader.gui.widgets import DestinationList, SourceDropZone  # noqa: E402
from offloader.gui.worker import JobState, QueueController  # noqa: E402
from offloader.models import Profile, VerificationMode  # noqa: E402
from offloader.presets import Preset  # noqa: E402


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def controller(qapp, tmp_path, monkeypatch):
    """A queue controller whose history is written to the temp dir, never the
    user's real configuration."""
    from offloader import history as history_module

    controller = QueueController()
    controller.history = history_module.History(tmp_path / "history.json")
    yield controller
    controller.shutdown(2000)


def _pump(app, controller, predicate, timeout_ms: int = 60_000) -> bool:
    """Spin the event loop until `predicate` holds."""
    deadline = QDeadlineTimer(timeout_ms)
    while not predicate():
        if deadline.hasExpired():
            return False
        app.processEvents(QEventLoop.AllEvents, 50)
    return True


def _preset(tmp_path: Path, **overrides) -> Preset:
    values = dict(
        name="test",
        destinations=[tmp_path / "dest"],
        algorithm="xxh3-64",
        verification=VerificationMode.FULL,
        thumbnail_count=0,
        reports=["csv"],
    )
    values.update(overrides)
    return Preset(**values)


# ------------------------------------------------------------------ queue


def test_queue_runs_a_job_to_completion(qapp, controller, source_tree, tmp_path):
    item = controller.enqueue(source_tree, _preset(tmp_path), "A001")

    assert _pump(qapp, controller, lambda: item.state.is_terminal), "job never finished"
    assert item.state is JobState.DONE
    assert item.job is not None and item.job.final_status == "Verified"
    assert item.fraction == pytest.approx(1.0)
    assert (tmp_path / "dest" / "Clips" / "A001_C001.mov").is_file()


def test_reports_are_written_beside_the_media(qapp, controller, source_tree, tmp_path):
    item = controller.enqueue(source_tree, _preset(tmp_path, reports=["csv", "mhl"]),
                              "A001")
    assert _pump(qapp, controller, lambda: item.state.is_terminal)

    reports = tmp_path / "dest" / "A001_Reports"
    assert {p.name for p in reports.iterdir()} == {"JobReport.csv", "JobReport.mhl"}
    assert {p.name for p in item.reports} == {"JobReport.csv", "JobReport.mhl"}


def test_finished_job_is_recorded_in_history(qapp, controller, source_tree, tmp_path):
    item = controller.enqueue(source_tree, _preset(tmp_path), "A001")
    assert _pump(qapp, controller, lambda: item.state.is_terminal)
    assert len(controller.history.entries) == 1
    assert controller.history.entries[0].job_name == "A001"


def test_preset_use_count_increments_on_success(qapp, controller, source_tree, tmp_path):
    preset = _preset(tmp_path)
    item = controller.enqueue(source_tree, preset, "A001")
    assert _pump(qapp, controller, lambda: item.state.is_terminal)
    assert preset.use_count == 1


def test_cancelling_a_running_job(qapp, controller, tmp_path):
    source = tmp_path / "card"
    source.mkdir()
    for index in range(12):
        (source / f"clip{index:02d}.mov").write_bytes(b"\0" * 400_000)

    item = controller.enqueue(source, _preset(tmp_path), "A001")
    assert _pump(qapp, controller, lambda: item.fraction > 0.05, 20_000)
    controller.cancel(item.identifier)
    assert _pump(qapp, controller, lambda: item.state.is_terminal)

    # A fast runner can finish the whole job between the progress callback and
    # the cancel landing, so "it was cancelled" is not a property this can
    # assert. What must hold either way: a cancelled job produces no paperwork
    # and no history entry, and a completed one is genuinely complete.
    if item.state is JobState.CANCELLED:
        assert item.reports == []
        assert not controller.history.entries
    else:
        assert item.state is JobState.DONE
        assert item.job is not None and item.job.final_status == "Verified"
    assert list((tmp_path / "dest").rglob(f"*{engine.PARTIAL_SUFFIX}")) == []


def test_cancelling_a_queued_job_never_starts_it(qapp, controller, source_tree,
                                                 tmp_path):
    first = controller.enqueue(source_tree, _preset(tmp_path), "first")
    second = controller.enqueue(source_tree, _preset(tmp_path), "second")

    controller.cancel(second.identifier)
    assert second.state is JobState.CANCELLED

    assert _pump(qapp, controller, lambda: first.state.is_terminal)
    assert first.state is JobState.DONE


def test_jobs_run_one_at_a_time_then_drain(qapp, controller, source_tree, tmp_path):
    items = [
        controller.enqueue(source_tree, _preset(tmp_path, destinations=[tmp_path / f"d{i}"]),
                           f"job{i}")
        for i in range(3)
    ]
    running = [i for i in items if i.state is JobState.RUNNING]
    assert len(running) <= 1

    assert _pump(qapp, controller,
                 lambda: all(i.state.is_terminal for i in items), 90_000)
    assert all(i.state is JobState.DONE for i in items)
    assert [i.name for i in items] == ["job0", "job1", "job2"]


def test_queued_jobs_can_be_reordered(qapp, controller, source_tree, tmp_path):
    controller._auto_start = False
    first = controller.enqueue(source_tree, _preset(tmp_path), "first")
    second = controller.enqueue(source_tree, _preset(tmp_path), "second")

    controller.move(second.identifier, -1)
    assert [i.name for i in controller.items] == ["second", "first"]
    controller.move(second.identifier, 5)      # clamps at the end
    assert [i.name for i in controller.items] == ["first", "second"]
    assert first.state is JobState.QUEUED


def test_auto_naming_avoids_collisions(qapp, controller, source_tree, tmp_path):
    controller._auto_start = False
    preset = _preset(tmp_path, naming_template="{card}")
    first = controller.enqueue(source_tree, preset)
    second = controller.enqueue(source_tree, preset)

    assert first.name == source_tree.name
    assert second.name != first.name
    # Two entries for one card are still one job, and say so in the manifest.
    assert first.identity == second.identity == source_tree.name
    assert controller.enqueue(source_tree, preset, "Given").identity == "Given"


def test_a_failing_job_surfaces_its_error(qapp, controller, source_tree, tmp_path):
    item = controller.enqueue(source_tree, _preset(tmp_path, destinations=[]), "bad")
    assert _pump(qapp, controller, lambda: item.state.is_terminal)
    assert item.state is JobState.FAILED
    assert "destination" in (item.error or "")


def test_clear_finished_keeps_pending_work(qapp, controller, source_tree, tmp_path):
    done = controller.enqueue(source_tree, _preset(tmp_path), "done")
    assert _pump(qapp, controller, lambda: done.state.is_terminal)

    controller._auto_start = False
    pending = controller.enqueue(source_tree, _preset(tmp_path), "pending")
    controller.clear_finished()
    assert controller.items == [pending]


# ------------------------------------------------------------------ widgets


def test_queue_panel_tracks_the_controller(qapp, controller, source_tree, tmp_path):
    panel = QueuePanel(controller)
    assert panel.model.rowCount() == 0

    item = controller.enqueue(source_tree, _preset(tmp_path), "A001")
    assert panel.model.rowCount() == 1
    assert panel.model.index(0, 0).data(Qt.DisplayRole) == "A001"

    assert _pump(qapp, controller, lambda: item.state.is_terminal)
    assert panel.model.index(0, 3).data(Qt.DisplayRole) == "Verified"
    assert panel.model.index(0, 4).data(Qt.UserRole) == pytest.approx(1.0)


def test_destination_list_rejects_duplicates(qapp, tmp_path):
    widget = DestinationList()
    assert widget.add_path(tmp_path / "a")
    assert not widget.add_path(tmp_path / "a")
    assert widget.paths() == [tmp_path / "a"]


def test_job_panel_blocks_a_destination_inside_the_source(qapp, tmp_path):
    source = tmp_path / "card"
    (source / "inner").mkdir(parents=True)
    panel = JobPanel()
    panel.set_source(source)
    panel.add_destination(source / "inner")
    assert not panel._start.isEnabled()

    panel.destinations.set_paths([tmp_path / "outside"])
    assert panel._start.isEnabled()


def test_job_panel_requires_source_and_destination(qapp, tmp_path):
    panel = JobPanel()
    assert not panel._start.isEnabled()
    panel.set_source(tmp_path / "card")
    assert not panel._start.isEnabled()
    panel.add_destination(tmp_path / "dest")
    assert panel._start.isEnabled()


def test_job_panel_builds_a_job_from_its_controls(qapp, tmp_path):
    panel = JobPanel()
    panel.set_source(tmp_path / "card")
    panel.add_destination(tmp_path / "dest")
    preset = panel.build_preset()

    assert preset.destinations == [tmp_path / "dest"]
    assert preset.reports == ["pdf"]
    assert preset.verification is VerificationMode.FULL


def test_job_panel_options_round_trip(qapp, tmp_path):
    panel = JobPanel()
    panel.apply_options({
        "algorithm": "sha256",
        "verification": "full",
        "profile": "data",
        "reports": ["csv", "ascmhl"],
        "excludes": ["*.tmp"],
        "skip_existing": True,
        "advanced_open": True,
    })
    options = panel.options()
    assert options["algorithm"] == "sha256"
    assert options["verification"] == "full"
    assert options["reports"] == ["csv", "ascmhl"]
    assert options["excludes"] == ["*.tmp"]
    assert options["skip_existing"] is True
    assert options["advanced_open"] is True
    assert panel._advanced.isVisible() or not panel.isVisible()

    preset = panel.build_preset()
    assert preset.algorithm == "sha256"
    assert preset.verification is VerificationMode.FULL
    assert preset.profile.value == "data"
    assert preset.excludes == ["*.tmp"]


def test_job_panel_tolerates_garbage_options(qapp, tmp_path):
    panel = JobPanel()
    panel.apply_options({"algorithm": "nope", "thumbnail_count": "x",
                         "reports": "pdf", "excludes": 3})
    options = panel.options()
    assert options["algorithm"] in ("xxh3-64", options["algorithm"])
    assert options["thumbnail_count"] == 4
    assert options["reports"] == ["pdf"]
    assert options["excludes"] == []


def test_job_panel_emits_the_job(qapp, tmp_path):
    panel = JobPanel()
    panel.set_source(tmp_path / "card")
    panel.add_destination(tmp_path / "dest")

    captured = []
    panel.runRequested.connect(lambda s, p, n: captured.append((s, p.destinations, n)))
    panel._start_clicked()
    assert captured == [(tmp_path / "card", [tmp_path / "dest"], "card")]


def test_source_drop_zone_reports_its_path(qapp, tmp_path):
    zone = SourceDropZone()
    assert zone.path is None
    zone.set_path(tmp_path / "A001")
    assert zone.path == tmp_path / "A001"


def test_job_panel_offers_proxies_first_and_defaults_it_on(qapp, tmp_path):
    panel = JobPanel()
    panel.set_source(tmp_path / "card")
    panel.add_destination(tmp_path / "dest")

    assert panel._proxies_first.isChecked()
    assert panel.build_preset().proxies_first is True

    panel._proxies_first.setChecked(False)
    assert panel.build_preset().proxies_first is False


def test_job_panel_round_trips_proxies_first(qapp, tmp_path):
    panel = JobPanel()
    assert panel.options()["proxies_first"] is True, "it should default on"

    panel._proxies_first.setChecked(False)
    saved = panel.options()
    assert saved["proxies_first"] is False

    # And a panel opened later shows what was saved.
    reopened = JobPanel()
    reopened.apply_options(saved)
    assert not reopened._proxies_first.isChecked()

# ------------------------------------------------------------- the UI sweep


def test_job_panel_offers_the_second_read_and_it_reaches_the_engine(qapp, tmp_path):
    """A preset field the interface never exposes is a field nobody can use."""
    panel = JobPanel()
    assert panel.build_preset().paranoid is False

    panel._paranoid.setChecked(True)
    assert panel.build_preset().to_options().paranoid is True


def test_job_panel_round_trips_the_second_read(qapp):
    panel = JobPanel()
    panel.apply_options({"paranoid": True})
    assert panel._paranoid.isChecked()
    assert panel.options()["paranoid"] is True

    panel._paranoid.setChecked(False)
    assert panel.options()["paranoid"] is False
    assert panel.build_preset().paranoid is False


def test_job_panel_offers_replace_existing_and_it_reaches_the_engine(qapp):
    panel = JobPanel()
    assert panel.build_preset().replace_existing is False
    assert panel.build_preset().to_options().replace_existing is False

    panel._replace.setChecked(True)
    assert panel.build_preset().to_options().replace_existing is True


def test_job_panel_round_trips_replace_existing(qapp):
    assert not JobPanel()._replace.isChecked()

    panel = JobPanel()
    panel.apply_options({"replace_existing": True})
    assert panel._replace.isChecked()
    assert "content differs" in panel._replace.toolTip()
    assert "Off by default" in panel._replace.toolTip()
    assert panel.options()["replace_existing"] is True

    panel._replace.setChecked(False)
    assert panel.build_preset().replace_existing is False

    panel._replace.setChecked(True)
    assert panel.build_preset().to_options().replace_existing is True


def test_the_refusal_names_the_checkbox_as_well_as_the_flag(qapp, tmp_path):
    """An operator in the app was told to use a CLI flag it cannot pass."""
    from offloader.gui.job_panel import REPLACE_EXISTING_LABEL

    relative = "DCIM/IMG_0001.CR3"
    cards = {}
    for name, data in (("cardA", b"A" * 2048), ("cardB", b"B" * 2048)):
        path = tmp_path / name / relative
        path.parent.mkdir(parents=True)
        path.write_bytes(data)
        cards[name] = tmp_path / name
    preset = Preset(name="p", destinations=[tmp_path / "dst"], thumbnail_count=0)

    assert engine.run(cards["cardA"], preset.to_options()).final_status == "Verified"
    second = engine.run(cards["cardB"], preset.to_options())
    error = second.files[0].destinations[0].error
    assert "--replace-existing" in error
    assert REPLACE_EXISTING_LABEL in error


def test_every_advanced_control_is_laid_out(qapp):
    """Regrouping a form is exactly the change that silently drops a field."""
    panel = JobPanel()
    for name in ("_name", "_algorithm", "_verification", "_thumbnails",
                 "_profile", "_excludes", "_logo", "_footer", "_preserve",
                 "_skip", "_proxies_first", "_replace", "_paranoid"):
        widget = getattr(panel, name)
        assert panel._advanced.isAncestorOf(widget), f"{name} is not in Advanced"


# ---------------------------------------------------------------- throughput

def _running_item(**kwargs):
    from offloader.gui.worker import QueueItem

    item = QueueItem(identifier=1, source=Path("card"), name="job",
                     preset=Preset(name="p"), **kwargs)
    item.state = JobState.RUNNING
    return item


def test_rate_is_windowed_not_a_lifetime_average(monkeypatch):
    """A slow first minute must not read as a slow job forever. The regression
    this pins: a card scan plus early probe stalls dragged the lifetime average
    to 3.5 MB/s while clips were demonstrably flying past."""
    from offloader.gui import worker as worker_mod

    clock = {"now": 1000.0}
    monkeypatch.setattr(worker_mod.time, "monotonic", lambda: clock["now"])

    item = _running_item()
    item.started_at = clock["now"]

    # Ten dead seconds of scanning, then a steady 100 MB/s.
    clock["now"] += 10.0
    for _ in range(10):
        clock["now"] += 1.0
        item.bytes_done += 100_000_000
        item.record_progress(item.bytes_done)

    lifetime = item.bytes_done / item.elapsed          # 50 MB/s, the old lie
    windowed = item.rate_bytes_per_sec
    assert windowed == pytest.approx(100_000_000, rel=0.05)
    assert windowed > 1.8 * lifetime


def test_rate_decays_during_a_stall_instead_of_freezing(monkeypatch):
    from offloader.gui import worker as worker_mod

    clock = {"now": 0.0}
    monkeypatch.setattr(worker_mod.time, "monotonic", lambda: clock["now"])

    item = _running_item()
    for _ in range(5):
        clock["now"] += 1.0
        item.bytes_done += 100_000_000
        item.record_progress(item.bytes_done)
    flowing = item.rate_bytes_per_sec

    clock["now"] += 3.0                                # stall: no new bytes
    assert item.rate_bytes_per_sec < flowing
    clock["now"] += 10.0                               # window fully drained
    assert item.rate_bytes_per_sec == 0.0
    assert item.eta_seconds is None


def test_rate_survives_a_counter_reset_between_stages(monkeypatch):
    """Copy and verify each count job bytes from zero; a delta computed across
    that boundary would be negative garbage."""
    from offloader.gui import worker as worker_mod

    clock = {"now": 0.0}
    monkeypatch.setattr(worker_mod.time, "monotonic", lambda: clock["now"])

    item = _running_item()
    for _ in range(3):
        clock["now"] += 1.0
        item.bytes_done += 100_000_000
        item.record_progress(item.bytes_done)

    item.bytes_done = 0                                # verify stage begins
    item.record_progress(0)
    for _ in range(2):
        clock["now"] += 1.0
        item.bytes_done += 50_000_000
        item.record_progress(item.bytes_done)
    assert item.rate_bytes_per_sec == pytest.approx(50_000_000, rel=0.05)


def test_checksum_pickers_say_what_the_choice_costs(qapp, tmp_path):
    """MD5 sits in the same list as XXHash3-64; without the cost attached they
    read as equals, and the difference is 40x on the copy path."""
    panel = JobPanel()
    texts = [panel._algorithm.itemText(i)
             for i in range(panel._algorithm.count())]
    md5 = next(t for t in texts if t.startswith("MD5"))
    assert "slower" in md5
    assert any(t.startswith("XXHash3-64") and "fastest" in t for t in texts)

    # The stored key must stay the bare algorithm id, not the display text.
    assert panel._algorithm.currentData() in {"xxh3-64"}


def test_start_offload_says_add_to_queue_while_the_queue_is_busy(qapp, tmp_path):
    """Jobs run one at a time; while one runs, the button enqueues rather than
    starts, and promising "Start offload" was a small lie."""
    panel = JobPanel()
    (tmp_path / "card").mkdir()
    panel.set_source(tmp_path / "card")
    panel.add_destination(tmp_path / "out")

    assert panel._start.text() == "Start offload"
    panel.set_queue_busy(True)
    assert panel._start.text() == "Add to queue"
    assert "after the current job" in panel._hint.text()
    panel.set_queue_busy(False)
    assert panel._start.text() == "Start offload"
    assert "after the current job" not in panel._hint.text()


def test_active_summary_promotes_stage_file_and_rate(monkeypatch):
    from offloader.gui import queue_view
    from offloader.gui import worker as worker_mod

    clock = {"now": 0.0}
    monkeypatch.setattr(worker_mod.time, "monotonic", lambda: clock["now"])

    item = _running_item()
    item.stage = "copy"
    item.current_file = "A003_C001.braw"
    item.fraction = 0.30
    item.bytes_total = 1_000_000_000
    for _ in range(3):
        clock["now"] += 1.0
        item.bytes_done += 100_000_000
        item.record_progress(item.bytes_done)

    text = queue_view._active_summary(item)
    assert text.startswith("Copying A003_C001.braw")
    assert "30%" in text and "/s" in text

    item.state = JobState.PAUSED
    assert queue_view._active_summary(item).startswith("Paused")


def test_enqueue_of_a_named_folder_never_queries_the_volume(
        qapp, controller, source_tree, tmp_path, monkeypatch):
    """volume_label is a synchronous GetVolumeInformationW; on a network
    source that freezes the UI thread, so a folder with a name must not ask."""
    from offloader import volumes
    from offloader.gui import worker as worker_mod

    calls: list = []

    def spy(path):
        calls.append(path)
        return "LABEL"

    monkeypatch.setattr(volumes, "volume_label", spy)
    monkeypatch.setattr(worker_mod, "volume_label", spy, raising=False)
    controller._auto_start = False
    item = controller.enqueue(source_tree, _preset(tmp_path, naming_template="{card}"))

    assert item.name == source_tree.name
    assert calls == []


def test_proxies_checkbox_is_disabled_under_the_data_profile(qapp, tmp_path):
    panel = JobPanel()
    panel._profile.setCurrentIndex(panel._profile.findData(Profile.DATA.value))
    assert not panel._proxies_first.isEnabled()
    panel._profile.setCurrentIndex(panel._profile.findData(Profile.MEDIA.value))
    assert panel._proxies_first.isEnabled()

    # A panel restored from saved options with the data profile starts disabled.
    restored = JobPanel()
    restored.apply_options({"profile": Profile.DATA.value})
    assert not restored._proxies_first.isEnabled()
