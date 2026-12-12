from __future__ import annotations

import json
from pathlib import Path

import pytest

from offloader.hashers import ALGORITHMS
from offloader.models import VerificationMode
from offloader.presets import Preset, PresetStore, default_presets


@pytest.fixture
def store(tmp_path: Path) -> PresetStore:
    return PresetStore(tmp_path / "presets.json")


def test_first_run_seeds_defaults(store: PresetStore):
    assert [p.name for p in store.presets] == [p.name for p in default_presets()]
    assert store.path.is_file()


def test_round_trip_survives_reload(tmp_path: Path):
    path = tmp_path / "presets.json"
    original = PresetStore(path)
    original.add(Preset(
        name="Archive",
        destinations=[Path("D:/a"), Path("E:/b")],
        algorithm="md5",
        verification=VerificationMode.FULL,
        reports=["pdf", "mhl"],
        excludes=["*.tmp"],
        color="#3f9e6b",
        naming_template="{card}_{date}",
    ))

    reloaded = PresetStore(path)
    restored = next(p for p in reloaded.presets if p.name == "Archive")
    assert restored.destinations == [Path("D:/a"), Path("E:/b")]
    assert restored.algorithm == "md5"
    assert restored.verification is VerificationMode.FULL
    assert restored.reports == ["pdf", "mhl"]
    assert restored.excludes == ["*.tmp"]
    assert restored.naming_template == "{card}_{date}"


def _bak(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".bak")


def test_corrupt_file_falls_back_to_defaults_without_overwriting(tmp_path: Path):
    # A broken config must never stand between someone and their card, and
    # must not be destroyed just because the app started.
    path = tmp_path / "presets.json"
    path.write_bytes(b"{not json")
    store = PresetStore(path)
    assert [p.name for p in store.presets] == [p.name for p in default_presets()]
    assert path.read_bytes() == b"{not json"
    assert not _bak(path).exists()

    store.add(Preset(name="New"))
    assert _bak(path).read_bytes() == b"{not json"
    assert "New" in PresetStore(path).names()


def test_second_save_does_not_replace_the_backup(tmp_path: Path):
    path = tmp_path / "presets.json"
    path.write_bytes(b"{not json")
    store = PresetStore(path)
    store.add(Preset(name="One"))
    store.add(Preset(name="Two"))
    assert _bak(path).read_bytes() == b"{not json"


def test_successful_load_never_creates_a_backup(tmp_path: Path):
    path = tmp_path / "presets.json"
    PresetStore(path).add(Preset(name="Keep"))
    store = PresetStore(path)
    store.add(Preset(name="More"))
    assert not _bak(path).exists()


def test_unreadable_file_is_not_overwritten(tmp_path: Path, monkeypatch):
    path = tmp_path / "presets.json"
    seed = PresetStore(path)
    seed.add(Preset(name="Precious"))
    original = path.read_bytes()

    real = Path.read_text

    def locked(self, *args, **kwargs):
        if self == path:
            raise PermissionError("locked by another process")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", locked)
    store = PresetStore(path)
    monkeypatch.setattr(Path, "read_text", real)

    assert [p.name for p in store.presets] == [p.name for p in default_presets()]
    assert path.read_bytes() == original
    store.add(Preset(name="After"))
    assert _bak(path).read_bytes() == original


def test_invalid_utf8_is_treated_as_unusable(tmp_path: Path):
    path = tmp_path / "presets.json"
    path.write_bytes(b"\xff\xfe\x00bad")
    store = PresetStore(path)
    assert store.presets
    assert path.read_bytes() == b"\xff\xfe\x00bad"


@pytest.mark.parametrize("payload", ['{"a": 1}', '"text"', "42", "null",
                                     '[1, "x", null]'])
def test_wrong_shaped_json_keeps_the_file_and_uses_defaults(tmp_path: Path,
                                                            payload: str):
    path = tmp_path / "presets.json"
    path.write_text(payload, encoding="utf-8")
    store = PresetStore(path)
    assert [p.name for p in store.presets] == [p.name for p in default_presets()]
    assert path.read_text(encoding="utf-8") == payload


def test_non_dict_items_and_bad_destinations_are_skipped(tmp_path: Path):
    path = tmp_path / "presets.json"
    path.write_text(
        '[5, null, {"name": "Good", "destinations": [null, 3, "D:/a"]}]',
        encoding="utf-8")
    store = PresetStore(path)
    assert store.names() == ["Good"]
    assert store.presets[0].destinations == [Path("D:/a")]
    assert not _bak(path).exists()


def test_empty_list_is_a_real_empty_collection(tmp_path: Path):
    path = tmp_path / "presets.json"
    path.write_text("[]", encoding="utf-8")
    assert PresetStore(path).presets == []


def test_names_are_kept_unique(store: PresetStore):
    store.add(Preset(name="Dailies"))
    store.add(Preset(name="Dailies"))
    names = store.names()
    assert names.count("Dailies") == 1
    assert "Dailies 2" in names


def test_duplicate_copies_settings_but_resets_usage(store: PresetStore):
    original = store.add(Preset(name="Base", destinations=[Path("D:/x")],
                                algorithm="sha1", use_count=7))
    copy = store.duplicate(store.presets.index(original))

    assert copy.name == "Base copy"
    assert copy.destinations == [Path("D:/x")]
    assert copy.algorithm == "sha1"
    assert copy.use_count == 0
    # The lists must not be shared with the original.
    copy.destinations.append(Path("E:/y"))
    assert original.destinations == [Path("D:/x")]


def test_remove_and_move(store: PresetStore):
    store.presets.clear()
    for name in ("A", "B", "C"):
        store.add(Preset(name=name))

    assert store.move(2, -1) == 1
    assert store.names() == ["A", "C", "B"]
    store.remove(0)
    assert store.names() == ["C", "B"]


def test_move_clamps_at_the_ends(store: PresetStore):
    store.presets.clear()
    store.add(Preset(name="only"))
    assert store.move(0, -5) == 0
    assert store.move(0, 5) == 0


@pytest.mark.parametrize("mode,expected_first", [
    ("name", "Alpha"),
    ("in-use", "Zulu"),
])
def test_sorting(store: PresetStore, mode: str, expected_first: str):
    store.presets.clear()
    store.add(Preset(name="Zulu", use_count=9, color="#b3565b"))
    store.add(Preset(name="Alpha", use_count=0, color="#5577b0"))
    assert store.sorted(mode)[0].name == expected_first


def test_sort_by_color_follows_the_swatch_order(store: PresetStore):
    from offloader.presets import PRESET_COLORS

    store.presets.clear()
    store.add(Preset(name="second", color=PRESET_COLORS[2]))
    store.add(Preset(name="first", color=PRESET_COLORS[0]))
    assert [p.name for p in store.sorted("color")] == ["first", "second"]


def test_to_options_carries_settings_through(tmp_path: Path):
    preset = Preset(
        name="p",
        destinations=[tmp_path / "d"],
        algorithm="xxh64",
        verification=VerificationMode.FULL,
        thumbnail_count=2,
        excludes=["*.tmp"],
        preserve_structure=False,
        skip_existing=True,
        paranoid=True,
        replace_existing=True,
    )
    options = preset.to_options(job_name="A001")

    assert options.destinations == [tmp_path / "d"]
    assert options.algorithm == "xxh64"
    assert options.verification is VerificationMode.FULL
    assert options.thumbnail_count == 2
    assert options.job_name == "A001"
    assert options.preserve_structure is False
    assert options.skip_existing is True
    assert options.paranoid is True
    assert options.replace_existing is True
    assert "*.tmp" in options.excludes
    assert ".DS_Store" in options.excludes    # defaults still applied


def test_runnable_requires_a_destination():
    assert not Preset(name="empty").is_runnable
    assert Preset(name="ok", destinations=[Path("D:/x")]).is_runnable


def test_mark_used_records_a_timestamp():
    preset = Preset(name="p")
    preset.mark_used()
    assert preset.use_count == 1
    assert preset.last_used is not None
    assert preset.in_use


# ---------------------------------------------------- null tolerance (CI find)


def test_explicit_nulls_fall_back_to_defaults(tmp_path: Path):
    """REGRESSION, found by the property tests on CI. `dict.get(k, default)`
    returns None when the key is *present* with a null value, which is exactly
    what a hand-edited or version-skewed presets.json produces. That gave a
    Preset with `algorithm=None`, which crashes when the job runs."""
    preset = Preset.from_dict({
        "name": None, "algorithm": None, "verification": None,
        "thumbnail_count": None, "reports": None, "excludes": None,
        "destinations": None, "naming_template": None, "color": None,
        "retry_attempts": None, "retry_wait": None, "use_count": None,
    })

    assert preset.algorithm in ALGORITHMS
    assert preset.name
    assert preset.naming_template
    assert preset.reports == ["pdf"]
    assert preset.destinations == []
    assert isinstance(preset.thumbnail_count, int)
    assert isinstance(preset.retry_wait, float)
    # And it must actually be usable, not merely constructible.
    assert preset.to_options().algorithm in ALGORITHMS


def test_nonsense_types_fall_back_rather_than_raise():
    preset = Preset.from_dict({
        "thumbnail_count": "four", "retry_wait": "soon",
        "retry_attempts": [], "excludes": 7, "reports": 3,
        "algorithm": "not-an-algorithm", "verification": "sideways",
    })
    assert preset.thumbnail_count == 4
    assert preset.retry_wait == 2.0
    assert preset.retry_attempts == 3
    assert preset.excludes == []
    assert preset.algorithm in ALGORITHMS
    assert preset.verification is VerificationMode.FULL


def test_an_explicitly_empty_report_list_is_respected():
    """Offloading without paperwork is a real choice; only a missing or null
    key should fall back to the default."""
    assert Preset.from_dict({"reports": []}).reports == []
    assert Preset.from_dict({}).reports == ["pdf"]


def test_proxies_first_defaults_on_and_survives_a_round_trip():
    assert Preset(name="p").proxies_first is True

    preset = Preset(name="p", proxies_first=False)
    assert Preset.from_dict(preset.to_dict()).proxies_first is False
    assert preset.to_options().proxies_first is False


def test_presets_written_before_the_option_existed_get_the_new_default():
    """An old config has no key, and must not silently keep the old order."""
    assert Preset.from_dict({"name": "legacy"}).proxies_first is True
    # A null value is what a hand-edited config produces; it falls back too.
    assert Preset.from_dict({"name": "legacy", "proxies_first": None}).proxies_first is True

def test_paranoid_survives_a_save_and_reload(tmp_path: Path):
    """It changes what "Verified" is worth, so it has to persist with the
    preset rather than being re-chosen each time."""
    store = PresetStore(tmp_path / "presets.json")
    store.presets = [Preset(name="Irreplaceable", destinations=[tmp_path / "d"],
                            paranoid=True)]
    store.save()

    assert PresetStore(tmp_path / "presets.json").presets[0].paranoid is True
    # And a preset written before the option existed still loads.
    assert Preset.from_dict({"name": "old"}).paranoid is False


def test_replace_existing_survives_a_save_and_reload_and_defaults_off(tmp_path: Path):
    store = PresetStore(tmp_path / "presets.json")
    store.presets = [Preset(name="Ingest", destinations=[tmp_path / "d"],
                            replace_existing=True)]
    store.save()

    assert PresetStore(tmp_path / "presets.json").presets[0].replace_existing is True
    assert Preset(name="new").replace_existing is False
    assert Preset(name="new").to_options().replace_existing is False
    # A preset written before the option existed still loads, refusing.
    assert Preset.from_dict({"name": "old"}).replace_existing is False


def test_an_earlier_backup_is_never_overwritten(tmp_path: Path):
    """The backup from last time is somebody's presets too."""
    path = tmp_path / "presets.json"
    path.write_bytes(b"{truncated, but it still names Precious")
    _bak(path).write_bytes(b"an older backup")

    PresetStore(path).add(Preset(name="New"))

    assert _bak(path).read_bytes() == b"an older backup"
    second = path.with_suffix(".json.bak2")
    assert second.read_bytes() == b"{truncated, but it still names Precious"


def test_nothing_is_written_when_the_file_cannot_be_moved_aside(
        tmp_path: Path, monkeypatch):
    """REGRESSION. A failed move was ignored and the file overwritten anyway,
    which is the loss the backup exists to prevent."""
    import offloader.presets as presets_module

    path = tmp_path / "presets.json"
    path.write_bytes(b"{truncated, but it still names Precious")
    store = PresetStore(path)
    real_replace = presets_module.os.replace

    def held(source, target):
        if Path(source) == path:
            raise PermissionError("in use by another process")
        real_replace(source, target)

    monkeypatch.setattr(presets_module.os, "replace", held)
    with pytest.raises(OSError):
        store.add(Preset(name="New"))

    assert path.read_bytes() == b"{truncated, but it still names Precious"


def test_a_briefly_locked_file_is_read_on_the_next_attempt(
        tmp_path: Path, monkeypatch):
    path = tmp_path / "presets.json"
    PresetStore(path).add(Preset(name="Precious"))
    original = path.read_bytes()
    real = Path.read_text
    failures = [PermissionError("scanned by antivirus")]

    def locked_once(self, *args, **kwargs):
        if self == path and failures:
            raise failures.pop()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", locked_once)
    monkeypatch.setattr(PresetStore, "READ_RETRY_SECONDS", 0)
    store = PresetStore(path)

    assert "Precious" in store.names()
    assert not store.kept_unreadable_file
    assert path.read_bytes() == original


def test_a_field_of_the_wrong_type_does_not_stop_the_app(tmp_path: Path):
    """REGRESSION. `"logo": 5` reached `Path(5)` and raised out of the store,
    so the window never opened."""
    path = tmp_path / "presets.json"
    path.write_text(json.dumps([{"name": "X", "logo": 5, "footer": ["a"]},
                                {"name": "Good"}]), encoding="utf-8")

    store = PresetStore(path)

    assert store.names() == ["X", "Good"]
    assert store.presets[0].logo is None


def test_a_preset_that_cannot_be_built_is_skipped(tmp_path: Path, monkeypatch):
    path = tmp_path / "presets.json"
    path.write_text(json.dumps([{"name": "Bad"}, {"name": "Good"}]),
                    encoding="utf-8")
    real = Preset.from_dict.__func__

    def picky(cls, data):
        if data.get("name") == "Bad":
            raise TypeError("a shape nobody anticipated")
        return real(cls, data)

    monkeypatch.setattr(Preset, "from_dict", classmethod(picky))

    assert PresetStore(path).names() == ["Good"]

