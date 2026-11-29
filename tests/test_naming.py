from __future__ import annotations

import datetime as _dt
import os
from pathlib import Path

import pytest

from offloader import naming

WHEN = _dt.datetime(2026, 8, 7, 16, 41, 26)


def test_default_template_uses_the_card_name(tmp_path: Path):
    card = tmp_path / "A001"
    assert naming.build("{card}", card, when=WHEN) == "A001"


def test_tokens_render():
    card = Path("/Volumes/A001")
    assert naming.build("{card}_{date}", card, when=WHEN) == "A001_20260807"
    assert naming.build("{card}-{time}", card, when=WHEN) == "A001-164126"
    assert naming.build("{year}/{month}", card, when=WHEN) == "2026_08"  # / sanitised


def test_unknown_tokens_are_left_alone_not_raised():
    # A typo in a preset must not stop an offload.
    assert naming.build("{card}_{nope}", Path("A001"), when=WHEN) == "A001_{nope}"


def test_illegal_characters_are_replaced():
    assert naming.sanitize('bad:name*here?') == "bad_name_here_"
    assert naming.sanitize("trailing. ") == "trailing"
    assert naming.sanitize("   ") == "Offload"


def test_index_token_advances_past_taken_names():
    card = Path("A001")
    taken = ["Roll_001", "Roll_002"]
    assert naming.build("Roll_{index}", card, when=WHEN, taken=taken) == "Roll_003"


def test_collision_without_index_gets_a_suffix():
    card = Path("A001")
    assert naming.build("{card}", card, when=WHEN, taken=["A001"]) == "A001-2"
    assert naming.build("{card}", card, when=WHEN, taken=["A001", "A001-2"]) == "A001-3"


def test_the_identity_is_the_name_before_the_suffix_for_a_taken_one():
    taken: list[str] = []
    names = []
    for _ in range(3):
        name, identity = naming.build_with_identity(
            "{card}", Path("A001"), when=WHEN, taken=taken)
        assert identity == "A001"
        assert naming.build("{card}", Path("A001"), when=WHEN, taken=taken) == name
        names.append(name)
        taken.append(name)
    assert names == ["A001", "A001-2", "A001-3"]


def test_a_card_whose_own_name_ends_in_a_number_keeps_it_as_its_identity():
    """Nothing in `A001-2` says whether the queue appended the `-2`. Taking
    it back off made this card's first run `A001` and its rerun `A001-2`,
    two different jobs."""
    card = Path("A001-2")
    assert naming.build_with_identity("{card}", card, when=WHEN) == (
        "A001-2", "A001-2")
    assert naming.build_with_identity(
        "{card}", card, when=WHEN, taken=["A001-2"]) == ("A001-2-2", "A001-2")


def test_each_index_of_an_indexed_template_is_its_own_identity():
    taken = [f"Shoot-{index:03d}" for index in range(1, 100)]
    hundredth = naming.build_with_identity(
        "Shoot-{index}", Path("A001"), when=WHEN, taken=taken)
    assert hundredth == ("Shoot-100", "Shoot-100")
    assert naming.build_with_identity(
        "Shoot-{index}", Path("A001"), when=WHEN,
        taken=taken + ["Shoot-100"]) == ("Shoot-101", "Shoot-101")


def test_collision_check_is_case_insensitive():
    # Windows and exFAT both fold case; two jobs must not share a report folder.
    assert naming.build("{card}", Path("A001"), when=WHEN, taken=["a001"]) == "A001-2"


def test_volume_label_falls_back_to_folder_name():
    values = naming.context(Path("/Volumes/A001"), volume_label="CARD_A", when=WHEN)
    assert values["volume"] == "CARD_A"
    assert naming.context(Path("/Volumes/A001"), when=WHEN)["volume"] == "A001"


def test_card_token_prefers_the_volume_label_for_a_bare_root():
    """A card offloaded from its root has no folder name; what the operator
    calls it is the volume label, A003, not a drive letter.

    Uses each platform's own root: "E:/" is only a root on Windows, on POSIX
    it is a relative path whose *name* is "E:", which is exactly the case the
    folder name should win."""
    root = Path("C:/") if os.name == "nt" else Path("/")
    values = naming.context(root, volume_label="A003")
    assert values["card"] == "A003"
    # A real folder name still wins; the label describes the volume, the
    # folder describes the selection.
    values = naming.context(root / "DCIM", volume_label="A003")
    assert values["card"] == "DCIM"


@pytest.mark.skipif(os.name != "nt", reason="drive letters are a Windows thing")
def test_card_token_falls_back_to_the_drive_letter_without_a_label():
    assert naming.context(Path("E:/"))["card"] == "E"
