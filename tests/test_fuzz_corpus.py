"""Replay every committed seed through its fuzz target, on every test run.

The Hypothesis targets only reach their deep budgets under `--fuzz`, which
runs in its own CI job. This is the quick tier: each seed in
`tests/fuzz_corpus/<target>/` goes through `fuzz_targets.TARGETS[<target>]`
once, so a regression input, a target that no longer loads, or a seed that
has started failing breaks the ordinary suite. Ported from markcopy's
seed-replay test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fuzz_targets import TARGETS
from make_fuzz_seeds import CORPUS, MAX_SEED_BYTES

SEEDS = sorted(path for path in CORPUS.glob("*/*") if path.is_file())


@pytest.mark.parametrize("seed", SEEDS, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_seed_passes_its_target(seed: Path):
    assert seed.stat().st_size <= MAX_SEED_BYTES, "seeds stay small"
    TARGETS[seed.parent.name](seed.read_bytes())


def test_every_corpus_folder_is_a_target():
    folders = {path.name for path in CORPUS.iterdir() if path.is_dir()}
    assert folders <= set(TARGETS), f"no target for {sorted(folders - set(TARGETS))}"


def test_every_target_has_seeds():
    seeded = {seed.parent.name for seed in SEEDS}
    assert seeded == set(TARGETS), f"unseeded: {sorted(set(TARGETS) - seeded)}"
