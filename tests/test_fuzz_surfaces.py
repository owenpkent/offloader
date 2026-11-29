"""Keep `fuzz_surfaces.json` honest.

The manifest maps every module that reads or renders outside input to the
property tests that fuzz it, or records the gap. These checks make it
impossible to add a module, rename a target or add a fuzz file without the
manifest and the CI soak job hearing about it. They read files only; nothing
here runs a fuzzer. Ported from markcopy's `fuzzCoverage` test.
"""

from __future__ import annotations

import ast
import json
import re
from functools import cache
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MANIFEST = json.loads((REPO / "tests" / "fuzz_surfaces.json").read_text(encoding="utf-8"))
SURFACES: dict[str, dict] = MANIFEST["surfaces"]
NOT_SURFACES: dict[str, str] = MANIFEST["not_surfaces"]
HOW = "Add it to tests/fuzz_surfaces.json, under surfaces (with targets or a gap) " \
      "or not_surfaces (with a reason)."


@cache
def given_tests(test_file: str) -> frozenset[str]:
    """Top-level test functions in `test_file` decorated with `@given`."""
    tree = ast.parse((REPO / test_file).read_text(encoding="utf-8"))
    return frozenset(
        node.name for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and any(_is_given(decorator) for decorator in node.decorator_list))


def _is_given(decorator: ast.expr) -> bool:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    return (isinstance(target, ast.Name) and target.id == "given") or (
        isinstance(target, ast.Attribute) and target.attr == "given")


def fuzz_files() -> list[str]:
    return sorted(path.relative_to(REPO).as_posix()
                  for path in (REPO / "tests").glob("test_*.py") if given_tests(
                      path.relative_to(REPO).as_posix()))


def test_every_module_in_a_policed_folder_is_classified():
    unlisted = []
    for folder in MANIFEST["policed"]:
        for module in sorted((REPO / folder).glob("*.py")):
            name = module.relative_to(REPO).as_posix()
            if name not in SURFACES and name not in NOT_SURFACES:
                unlisted.append(name)
    assert not unlisted, f"unclassified: {unlisted}. {HOW}"


def test_no_module_is_both_a_surface_and_not_one():
    assert not set(SURFACES) & set(NOT_SURFACES)


def test_every_listed_path_exists():
    listed = [*SURFACES, *NOT_SURFACES, *MANIFEST["policed"], *MANIFEST["exempt"]]
    missing = [name for name in listed if not (REPO / name).exists()]
    assert not missing, f"listed but gone: {missing}"


def test_every_surface_has_a_target_or_a_stated_gap():
    bare = [name for name, entry in SURFACES.items()
            if not entry.get("targets") and not entry.get("gap", "").strip()]
    assert not bare, f"no target and no gap: {bare}"


def test_every_exclusion_gives_a_reason():
    unexplained = [name for name, reason in {**NOT_SURFACES, **MANIFEST["exempt"]}.items()
                   if not reason.strip()]
    assert not unexplained


def test_every_target_is_a_hypothesis_test():
    wrong = []
    for name, entry in SURFACES.items():
        for target in entry.get("targets", []):
            test_file, _, function = target.partition("::")
            if not (REPO / test_file).is_file() or function not in given_tests(test_file):
                wrong.append(f"{name}: {target}")
    assert not wrong, f"not a @given test: {wrong}"


def test_every_hypothesis_test_is_claimed_by_a_surface():
    claimed = {target for entry in SURFACES.values() for target in entry.get("targets", [])}
    orphans = [f"{test_file}::{function}" for test_file in fuzz_files()
               for function in sorted(given_tests(test_file))
               if f"{test_file}::{function}" not in claimed]
    assert not orphans, f"fuzz tests no surface claims: {orphans}. List each under " \
                        "the module it fuzzes in tests/fuzz_surfaces.json."


def test_every_fuzz_file_runs_in_the_soak_job():
    """The nightly soak is the only place the deep budgets run. It runs the
    whole suite; should it ever name files instead, a new fuzz module would
    be left at the quick budget forever, so every one must then be named."""
    workflow = (REPO / ".github" / "workflows" / "fuzz.yml").read_text(encoding="utf-8")
    assert "schedule:" in workflow, "the soak must run on a schedule"
    soak = [line for line in workflow.splitlines() if re.search(r"pytest .*--fuzz", line)]
    assert len(soak) == 1, "expected exactly one `pytest ... --fuzz` line in fuzz.yml"
    if "tests/" not in soak[0]:
        return
    missing = [test_file for test_file in fuzz_files() if test_file not in soak[0]]
    assert not missing, f"not in the soak job's pytest line: {missing}"
