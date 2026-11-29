from __future__ import annotations

import sys
from pathlib import Path

import pytest

from offloader import volumes

# Drive letters and UNC shares only exist as path roots on Windows; elsewhere
# `Path("E:\\")` is an ordinary relative name.
windows_paths = pytest.mark.skipif(sys.platform != "win32",
                                   reason="Windows path roots")


def test_list_volumes_finds_the_system_drive():
    found = volumes.list_volumes()
    assert found, "expected at least one mounted volume"
    assert any(v.root == volumes.system_root() for v in found)
    for volume in found:
        assert volume.total_bytes >= 0
        assert 0.0 <= volume.percent_used <= 100.0


def test_cards_sort_first():
    found = volumes.list_volumes()
    cards = [index for index, v in enumerate(found) if v.is_camera_card]
    others = [index for index, v in enumerate(found) if not v.is_camera_card]
    if cards and others:
        assert max(cards) < min(others)


def test_marker_directory_identifies_a_card(tmp_path: Path):
    (tmp_path / "DCIM").mkdir()
    assert volumes.detect_camera_card(tmp_path, "removable")


def test_marker_match_is_case_insensitive(tmp_path: Path):
    (tmp_path / "Private").mkdir()
    assert volumes.detect_camera_card(tmp_path, "fixed")


def test_clips_at_the_root_identify_a_card(tmp_path: Path):
    """Blackmagic and similar write straight to the root with no marker dir."""
    for index in range(3):
        (tmp_path / f"A005_C{index:03d}.braw").write_bytes(b"x")
    assert volumes.detect_camera_card(tmp_path, "fixed")


def test_a_couple_of_clips_is_not_enough(tmp_path: Path):
    for index in range(2):
        (tmp_path / f"clip{index}.mov").write_bytes(b"x")
    assert not volumes.detect_camera_card(tmp_path, "fixed")


def test_an_ordinary_folder_tree_is_not_a_card(tmp_path: Path):
    for name in ("Documents", "Projects", "Misc", "Canon", "Red"):
        (tmp_path / name).mkdir()
    assert not volumes.detect_camera_card(tmp_path, "fixed")


def test_network_and_optical_volumes_are_never_cards(tmp_path: Path):
    (tmp_path / "DCIM").mkdir()
    for drive_type in ("network", "optical", "ramdisk", "unknown"):
        assert not volumes.detect_camera_card(tmp_path, drive_type)


def test_system_volume_is_never_a_card():
    assert not volumes.detect_camera_card(volumes.system_root(), "fixed")


def test_hidden_and_system_entries_are_ignored(tmp_path: Path):
    (tmp_path / "$RECYCLE.BIN").mkdir()
    (tmp_path / "System Volume Information").mkdir()
    (tmp_path / ".Spotlight-V100").mkdir()
    assert not volumes.detect_camera_card(tmp_path, "removable")


def test_missing_path_does_not_raise(tmp_path: Path):
    assert not volumes.detect_camera_card(tmp_path / "gone", "removable")


def test_find_volume_locates_the_containing_root():
    volume = volumes.find_volume(Path.home())
    assert volume is not None
    assert volume.root == volumes.system_root() or volume.root in Path.home().parents


def test_usage_fields_are_consistent():
    for volume in volumes.list_volumes():
        assert volume.used_bytes == max(0, volume.total_bytes - volume.free_bytes)
        assert volume.display_name


def test_a_firmlinked_system_volume_is_not_a_card(tmp_path: Path, monkeypatch):
    """REGRESSION, found by CI on macOS. The boot volume also appears as
    /Volumes/Macintosh HD, a firmlink to /. String comparison missed it, so the
    system-volume guard did not fire — and macOS has a /private directory,
    which is an AVCHD marker. The boot drive was badged CARD."""
    system = tmp_path / "real-root"
    (system / "private").mkdir(parents=True)
    alias = tmp_path / "Volumes" / "Macintosh HD"
    alias.parent.mkdir(parents=True)
    try:
        alias.symlink_to(system, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")

    monkeypatch.setattr(volumes, "system_root", lambda: system)
    assert not volumes.detect_camera_card(system, "fixed")
    assert not volumes.detect_camera_card(alias, "removable")


@windows_paths
def test_unc_share_root_is_named_without_a_volume_query(monkeypatch):
    calls: list = []
    monkeypatch.setattr(volumes, "volume_label",
                        lambda path: calls.append(path) or "LABEL")
    assert volumes.default_source_name(Path("\\\\srv\\footage")) == "footage"
    assert volumes.default_source_name(Path("\\\\srv\\footage\\A001")) == "A001"
    assert calls == []


@windows_paths
def test_a_drive_root_is_named_by_its_volume_label(monkeypatch):
    monkeypatch.setattr(volumes, "volume_label", lambda path: "A003")
    assert volumes.default_source_name(Path("E:\\")) == "A003"


def test_volume_label_sets_and_restores_the_thread_error_mode(monkeypatch):
    import ctypes

    events: list = []

    class _Kernel32:
        def SetThreadErrorMode(self, mode, previous):
            events.append(("mode", mode if previous is not None else "restore"))
            return 1

        def GetVolumeInformationW(self, *args):
            events.append(("query",))
            raise OSError("boom")

    class _Windll:
        kernel32 = _Kernel32()

    monkeypatch.setattr(volumes.platform, "system", lambda: "Windows")
    monkeypatch.setattr(ctypes, "windll", _Windll(), raising=False)
    with pytest.raises(OSError):
        volumes.volume_label(Path("E:\\"))

    # Guard first, query inside it, previous mode restored even on failure.
    assert events == [("mode", 3), ("query",), ("mode", "restore")]
