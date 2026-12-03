"""GRAND preset and PBS lifecycle with the scheduler replaced at the command boundary."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from runops import pbs
from runops.config import LauncherConfig, SimulatorConfig, SiteConfig
from runops.errors import RunError, UsageError
from runops.jobgen import pbs_task_layout, render_job_script
from runops.manifest import Manifest, RunState
from runops.ops.setup import detect_site
from runops.slurm import CommandResult
from runops.util import dump_toml, load_toml
from tests.conftest import CASE_TOML


def _manifest(root: Path, run_id: str) -> Manifest:
    return Manifest.load(next((root / "runs").glob(f"*/{run_id}*")))


def _pbs_project(root: Path) -> None:
    config = load_toml(root / "runops.toml")
    config["site"].update(scheduler="pbs", purge_modules=True, pbs_group="default_group")
    config["launchers"]["srun"] = {"kind": "mpiexec"}
    config["simulators"]["generic"]["modules"] = ["intel", "impi"]
    config["simulators"]["generic"]["success_marker"] = "ok"
    dump_toml(root / "runops.toml", config)
    (root / "cases" / "demo" / "case.toml").write_text(
        CASE_TOML.replace("ntasks = 4", "ntasks = 2")
    )


def test_grand_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli) -> None:
    assert detect_site("grand3.hucc.hokudai.ac.jp") == "grand"
    assert detect_site("grand99") == "standard"
    monkeypatch.chdir(tmp_path)
    result = cli("init", "generic", "--site", "grand", "--no-install", "--no-git")
    assert result.code == 0, result.err
    config = load_toml(tmp_path / "runops.toml")
    assert config["site"]["scheduler"] == "pbs"
    assert config["site"]["purge_modules"] is True
    assert config["defaults"]["launcher"] == "mpiexec"
    assert config["launchers"]["mpiexec"]["kind"] == "mpiexec"


def test_pbs_lifecycle(project_dir: Path, monkeypatch: pytest.MonkeyPatch, cli) -> None:
    _pbs_project(project_dir)
    monkeypatch.setattr("runops.ops.setup.shutil.which", lambda command: "/opt/pbs/" + command)
    doctor = cli("doctor")
    assert all(f"{command} found" in doctor.out for command in ("qsub", "qstat", "qdel"))
    good, bad, cancelled = [cli("new", "demo", "--why", "PBS test").run_ids()[0] for _ in range(3)]
    calls: list[tuple[list[str], Path | None]] = []
    phase = {"state": "Q"}

    def scheduler(cmd: list[str], *, cwd: Path | None = None) -> CommandResult:
        calls.append((cmd, cwd))
        if cmd[0] == "qsub":
            count = sum(command[0] == "qsub" for command, _ in calls)
            return CommandResult(0, f"{100 + count}.sjms\n", "")
        if cmd[0] == "qdel":
            return CommandResult(0, "", "")
        assert cmd[0:2] == ["qstat", "-xf"]
        return CommandResult(
            0,
            "".join(
                f"Job Id: {job_id}\n    job_state = {phase['state']}\n"
                "    Exit_status = 0\n    resources_used.walltime = 00:01:01\n"
                "    comment = Waiting for previous job\n"
                for job_id in cmd[2:]
            ),
            "",
        )

    monkeypatch.setattr(pbs, "default_runner", scheduler)
    submitted = cli(
        "submit", "--all", "-y", "--afterok", "90.sjms", "-p", "ec", "--group", "project"
    )
    assert submitted.code == 0, submitted.err
    manifest = _manifest(project_dir, good)
    assert calls[0] == (
        ["qsub", "-W", "depend=afterok:90.sjms", str(manifest.run_dir / "submit/job.sh")],
        manifest.run_dir / "work",
    )
    assert manifest.scheduler == "pbs"
    assert manifest.job["last_pbs_state"] == "Q"
    attempt = manifest.job["attempts"][0]
    assert (attempt["scheduler"], attempt["pbs_state"], attempt["dependency"]) == (
        "pbs",
        "Q",
        "afterok:90.sjms",
    )
    assert "101.sjms" in (manifest.run_dir / "submit/qsub.log").read_text()
    script = (manifest.run_dir / "submit/job.sh").read_text()
    assert "#PBS -q ec" in script
    assert "#PBS -W group_list=project" in script
    assert "#PBS -l select=1:nsockets=1:mpiprocs=2:ompthreads=1" in script
    assert "module purge\nmodule load intel impi" in script
    assert "mpiexec -n 2" in script

    assert cli("sync").code == 0
    assert calls[-1] == (["qstat", "-xf", "101.sjms", "102.sjms", "103.sjms"], None)
    assert _manifest(project_dir, good).job["pending_reason"] == "Waiting for previous job"
    assert cli("cancel", cancelled, "-y").code == 0
    assert calls[-1] == (["qdel", "103.sjms"], None)

    phase["state"] = "F"
    (manifest.run_dir / "work/ok").touch()
    (manifest.run_dir / "work/stdout.101.sjms.log").write_text("job output\n")
    (manifest.run_dir / "work/stderr.101.sjms.log").write_text("job error\n")
    res = cli("sync", "--json")
    assert res.code == 0, res.err
    rows = {row["run_id"]: row for row in json.loads(res.out)}
    assert rows[good]["after"] == "completed" and rows[good]["pbs_state"] == "F"
    assert rows[bad]["after"] == "failed" and "adapter reports failure" in rows[bad]["message"]
    assert _manifest(project_dir, good).job["attempts"][0]["elapsed"] == "00:01:01"
    assert _manifest(project_dir, cancelled).status == RunState.CANCELLED
    assert "job output" in cli("log", good).out
    assert "job error" in cli("log", good, "--err").out


@pytest.mark.parametrize(
    ("exit_status", "substate", "expected"),
    [
        ("0", "92", RunState.COMPLETED),
        ("2", "92", RunState.FAILED),
        ("271", "92", RunState.CANCELLED),
        ("", "91", RunState.CANCELLED),
        ("", "92", None),
    ],
)
def test_history_can_return_some_requested_jobs(
    exit_status: str, substate: str, expected: RunState | None
) -> None:
    def runner(cmd: list[str]) -> CommandResult:
        assert cmd == ["qstat", "-xf", "10.sjms", "11.sjms"]
        return CommandResult(
            153,
            f"Job Id: 10.sjms\n    job_state = F\n    substate = {substate}\n"
            f"    Exit_status = {exit_status}\n",
            "qstat: Unknown Job Id 11.sjms\n",
        )

    states = pbs.query_many(["10.sjms", "11.sjms", "10.sjms"], runner=runner)
    assert states["11.sjms"] is None
    state = states["10.sjms"]
    assert state is not None and state.state == expected
    with pytest.raises(RunError, match="qstat failed"):
        pbs.query_many(["10.sjms"], runner=lambda _: CommandResult(1, "", "server unreachable"))


def test_pbs_exit_record_and_logs_use_full_job_id(tmp_path: Path) -> None:
    run_dir = tmp_path / "run with spaces"
    work = run_dir / "work"
    work.mkdir(parents=True)
    (run_dir / "submit").mkdir()
    script = render_job_script(
        run_dir=run_dir,
        run_id="R1",
        job={"walltime": "1-02:03:04", "gpus": 1},
        site=SiteConfig(scheduler="pbs"),
        sim=SimulatorConfig("test", "test"),
        launcher=LauncherConfig("direct", kind="none"),
        program=["bash", "-c", "echo test-out; echo test-err >&2; exit 4"],
    )
    assert "#PBS -l walltime=26:03:04" in script
    assert "#PBS -l select=1:ngpus=1:mpiprocs=1:ompthreads=1" in script
    result = subprocess.run(
        ["bash"], input=script, text=True, env={**os.environ, "PBS_JOBID": "10.sjms"}
    )
    assert result.returncode == 4
    exit_record = load_toml(run_dir / "submit/exit.10.sjms")
    assert exit_record["exit_code"] == 4 and exit_record["stage"] == "run"
    assert "test-out" in (work / "stdout.10.sjms.log").read_text()
    assert "test-err" in (work / "stderr.10.sjms.log").read_text()


def test_pbs_task_layout() -> None:
    assert pbs_task_layout({"nodes": 2, "ntasks": 8, "threads": 3}) == (2, 4, 3)
    assert pbs_task_layout({"nodes": 2, "mpiprocs": 4, "ompthreads": 3}) == (2, 4, 3)
    with pytest.raises(UsageError, match="ntasks = nodes"):
        pbs_task_layout({"nodes": 2, "ntasks": 7})
