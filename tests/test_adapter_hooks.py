"""Optional adapter hooks continuation_keys and check_inputs (SPEC §8.1)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from runops.adapters.generic import GenericAdapter
from runops.ops.create import flat_params
from runops.project import Project


def _extendable(monkeypatch: pytest.MonkeyPatch, keys: list[str] | None) -> None:
    def extend_inputs(self, src_run: Path, run_dir: Path, params: dict) -> list[str]:  # type: ignore[no-untyped-def]
        return []

    monkeypatch.setattr(GenericAdapter, "extend_inputs", extend_inputs, raising=False)
    if keys is not None:
        monkeypatch.setattr(GenericAdapter, "continuation_keys", lambda self: keys, raising=False)


def _origin(project_dir: Path, run_id: str) -> dict:
    return Project.open(project_dir).resolve_run(run_id).section("origin")


def test_flat_params_reads_every_spelling_of_a_key() -> None:
    nested = {"jobcon": {"nstep": 1}, "species": [{"wp": 2.0}], "species[1].wp": 3.0, "v": [1, 2]}
    assert flat_params(nested) == {
        "jobcon.nstep": 1,
        "species.0.wp": 2.0,
        "species.1.wp": 3.0,
        "v": [1, 2],
    }


def test_continue_within_the_continuation_keys_is_plain(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    _extendable(monkeypatch, ["x", "check*"])
    (src,) = cli("new", "demo").run_ids()
    res = cli("new", "--from", src, "--continue", "--set", "x=2", "--set", "checkpoint=5")
    assert res.code == 0, res.err
    (run_id,) = res.run_ids()
    origin = _origin(project_dir, run_id)
    assert origin["continued"] is True and origin["continue_extra"] == []
    assert "beyond the adapter's continuation keys" not in res.err
    listed = {r["id"]: r for r in json.loads(cli("list", "--all", "--json").out)}
    assert listed[run_id]["continued"] is True and listed[src]["continued"] is False


def test_continue_records_changes_beyond_the_continuation_keys(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    _extendable(monkeypatch, ["x"])
    (src,) = cli("new", "demo").run_ids()
    res = cli("new", "--from", src, "--continue", "--set", "x=2", "--set", "name=b")
    assert res.code == 0, res.err  # recorded, never refused
    (run_id,) = res.run_ids()
    assert _origin(project_dir, run_id)["continue_extra"] == ["name"]
    assert "also changes name" in res.err


def test_without_continuation_keys_every_changed_key_is_extra(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    _extendable(monkeypatch, None)
    (src,) = cli("new", "demo").run_ids()
    (same,) = cli("new", "--from", src, "--continue").run_ids()
    (longer,) = cli("new", "--from", src, "--continue", "--set", "x=3").run_ids()
    assert _origin(project_dir, same)["continue_extra"] == []
    assert _origin(project_dir, longer)["continue_extra"] == ["x"]


def test_a_derived_run_is_not_a_continuation(project_dir: Path, cli) -> None:  # type: ignore[no-untyped-def]
    (src,) = cli("new", "demo").run_ids()
    (run_id,) = cli("new", "--from", src, "--set", "x=2").run_ids()
    origin = _origin(project_dir, run_id)
    assert origin["continued"] is False and "continue_extra" not in origin


def test_a_run_made_before_the_field_lists_continued_as_unknown(project_dir: Path, cli) -> None:  # type: ignore[no-untyped-def]
    (run_id,) = cli("new", "demo").run_ids()
    m = Project.open(project_dir).resolve_run(run_id)
    del m.data["origin"]["continued"]
    m.save()
    (listed,) = json.loads(cli("list", "--all", "--json").out)
    assert listed["continued"] is None


def test_case_input_changes_count_as_continue_extra(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    _extendable(monkeypatch, ["x"])
    (src,) = cli("new", "demo").run_ids()
    (project_dir / "cases/demo/input.txt").write_text("x = {{ x }}\nname = {{ name }}\nmore\n")
    res = cli("new", "--from", src, "--continue", "--set", "x=2")
    (run_id,) = res.run_ids()
    assert _origin(project_dir, run_id)["continue_extra"] == ["input.txt"]


def test_continue_extra_follows_the_rendered_order_of_nested_params(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The second run holds the table and a dotted key into it; its reloaded manifest lists the
    # dotted key first. Read in that order, the table would hide the change to jobcon.nstep.
    _extendable(monkeypatch, ["x"])
    (src,) = cli("new", "demo", "--set", "jobcon={nstep = 10, jobnum = 1}").run_ids()
    (mid,) = cli("new", "--from", src, "--continue", "--set", "jobcon.nstep=20").run_ids()
    (run_id,) = cli("new", "--from", mid, "--continue", "--set", "jobcon.nstep=30").run_ids()
    keys = list(Project.open(project_dir).resolve_run(mid).params)
    assert keys.index("jobcon.nstep") < keys.index("jobcon")
    assert _origin(project_dir, mid)["continue_extra"] == ["jobcon.nstep"]
    assert _origin(project_dir, run_id)["continue_extra"] == ["jobcon.nstep"]


def test_a_lone_string_from_a_hook_is_one_item(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, fake_slurm, monkeypatch: pytest.MonkeyPatch
) -> None:
    _extendable(monkeypatch, None)
    monkeypatch.setattr(GenericAdapter, "continuation_keys", lambda self: "x", raising=False)
    monkeypatch.setattr(
        GenericAdapter, "check_inputs", lambda self, d: "one problem", raising=False
    )
    res = cli("new", "demo")
    assert "one problem" in res.err and "\n  o\n" not in res.err
    (src,) = res.run_ids()
    (run_id,) = cli("new", "--from", src, "--continue", "--set", "x=2", "--set", "name=b").run_ids()
    assert _origin(project_dir, run_id)["continue_extra"] == ["name"]


def test_a_failing_continuation_keys_stops_the_continue(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    _extendable(monkeypatch, None)

    def broken(self):  # type: ignore[no-untyped-def]
        raise RuntimeError("bad table")

    monkeypatch.setattr(GenericAdapter, "continuation_keys", broken, raising=False)
    (src,) = cli("new", "demo").run_ids()
    res = cli("new", "--from", src, "--continue")
    assert res.code == 1 and "continuation_keys failed: bad table" in res.err
    assert not list((project_dir / "runs").rglob("*.staging"))


def _checked(monkeypatch: pytest.MonkeyPatch) -> None:
    def check_inputs(self, run_dir: Path) -> list[str]:  # type: ignore[no-untyped-def]
        text = (run_dir / "input" / "input.txt").read_text()
        return ["name must not be bad"] if "name = bad" in text else []

    monkeypatch.setattr(GenericAdapter, "check_inputs", check_inputs, raising=False)


def test_check_inputs_warns_on_new_and_blocks_submit(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, fake_slurm, monkeypatch: pytest.MonkeyPatch
) -> None:
    _checked(monkeypatch)
    res = cli("new", "demo", "--set", "name=bad")
    assert res.code == 0 and "name must not be bad" in res.err
    (run_id,) = res.run_ids()
    res = cli("submit", run_id)
    assert res.code == 1 and "name must not be bad" in res.err and "--force" in res.err
    assert not any(c[0] == "sbatch" for c in fake_slurm.commands)
    res = cli("submit", run_id, "--force")
    assert res.code == 0, res.err
    assert "submitted with --force despite: name must not be bad" in res.err


def test_check_inputs_passes_a_clean_run(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, fake_slurm, monkeypatch: pytest.MonkeyPatch
) -> None:
    _checked(monkeypatch)
    res = cli("new", "demo", "--submit")
    assert res.code == 0, res.err
    assert "submitted" in res.out


def test_a_failing_check_is_a_problem_not_a_pass(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, fake_slurm, monkeypatch: pytest.MonkeyPatch
) -> None:
    def check_inputs(self, run_dir: Path) -> list[str]:  # type: ignore[no-untyped-def]
        raise RuntimeError("emu not found")

    monkeypatch.setattr(GenericAdapter, "check_inputs", check_inputs, raising=False)
    (run_id,) = cli("new", "demo").run_ids()
    res = cli("submit", run_id)
    assert res.code == 1 and "check_inputs failed: emu not found" in res.err


def test_submit_sends_the_clean_runs_and_keeps_the_flagged_created(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, fake_slurm, monkeypatch: pytest.MonkeyPatch
) -> None:
    _checked(monkeypatch)
    (bad,) = cli("new", "demo", "--set", "name=bad").run_ids()
    (good,) = cli("new", "demo", "--set", "name=good").run_ids()
    res = cli("submit", bad, good, "-y")
    assert res.code == 1
    assert "make a corrected run" in res.err and f"runo new --from {bad}" in res.err
    statuses = {r["id"]: r["status"] for r in json.loads(cli("list", "--all", "--json").out)}
    assert statuses == {bad: "created", good: "submitted"}


def test_the_check_is_not_run_for_a_run_already_submitted(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, fake_slurm, monkeypatch: pytest.MonkeyPatch
) -> None:
    (run_id,) = cli("new", "demo", "--submit").run_ids()
    calls: list[Path] = []
    monkeypatch.setattr(
        GenericAdapter, "check_inputs", lambda self, d: calls.append(d) or [], raising=False
    )
    res = cli("submit", run_id)
    assert res.code == 1 and "only created runs" in res.err and calls == []


def test_adapter_and_user_text_keeps_its_brackets(  # type: ignore[no-untyped-def]
    project_dir: Path, cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    def check_inputs(self, run_dir: Path) -> list[str]:  # type: ignore[no-untyped-def]
        return ["input does not follow its [meta.physical]"]

    monkeypatch.setattr(GenericAdapter, "check_inputs", check_inputs, raising=False)
    res = cli("new", "demo", "--why", "[draft] first try")
    assert "input does not follow its [meta.physical]" in res.err
    listed = cli("list", "--all")
    assert "[draft] first try" in listed.out
