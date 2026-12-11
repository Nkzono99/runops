"""Shared fixtures: a generic project and a fake Slurm."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from runops import slurm
from runops.cli import main
from runops.errors import SlurmTimeoutError
from runops.ops.setup import init_project
from runops.project import Project
from runops.slurm import CommandResult

CASE_TOML = """\
[case]
name = "demo"
simulator = "generic"
tags = ["t1"]

[job]
partition = "gr1"
walltime = "1:00:00"
ntasks = 4

[params]
x = 1
name = "a"
"""


@pytest.fixture(autouse=True)
def local_index(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty simulator index on disk, so that no test reads the network one."""
    root = tmp_path_factory.mktemp("index")
    (root / "simulators").mkdir()
    monkeypatch.setenv("RUNOPS_INDEX", str(root))
    return root


def index_entry(
    root: Path,
    name: str,
    package: str,
    executable: str,
    *,
    ships_executable: bool = True,
    level: str = "tested",
    access: str = "public",
) -> None:
    """Write simulators/<name>.toml in the shape of the runops-index repository."""
    (root / "simulators" / f"{name}.toml").write_text(
        f'name = "{name}"\ntitle = "{name.upper()}"\naccess = "{access}"\n'
        f'docs = "https://example.org/{name}"\n[adapter]\npackage = "{package}"\n'
        f'executable = "{executable}"\nships_executable = {str(ships_executable).lower()}\n'
        f'[verification]\nlevel = "{level}"\n',
        encoding="utf-8",
    )


@dataclass
class FakeSlurm:
    """Records commands; job states are set per job id."""

    next_id: int = 1000
    states: dict[str, str] = field(default_factory=dict)  # job id -> state
    unknown: set[str] = field(default_factory=set)
    elapsed: dict[str, str] = field(default_factory=dict)  # job id -> sacct Elapsed
    reasons: dict[str, str] = field(default_factory=dict)  # job id -> squeue %r
    commands: list[list[str]] = field(default_factory=list)
    fail_sbatch: bool = False
    fail_on: set[int] = field(default_factory=set)  # sbatch call numbers (1-based) that fail
    timeout_on: set[int] = field(default_factory=set)  # ... that time out (no answer)
    sbatch_calls: int = 0

    def __call__(self, cmd: list[str]) -> CommandResult:
        self.commands.append(cmd)
        tool = cmd[0]
        if tool == "sbatch":
            self.sbatch_calls += 1
            if self.sbatch_calls in self.timeout_on:
                raise SlurmTimeoutError("sbatch timed out after 120 s")
            if self.fail_sbatch or self.sbatch_calls in self.fail_on:
                return CommandResult(1, "", "sbatch: error: invalid partition")
            self.next_id += 1
            job = str(self.next_id)
            self.states[job] = "PENDING"
            return CommandResult(0, f"Submitted batch job {job}\n", "")
        if tool == "scancel":
            self.states[cmd[1]] = "CANCELLED"
            return CommandResult(0, "", "")
        if tool in ("squeue", "sacct"):
            jobs = next(a for a in cmd if a.startswith("--jobs=")).removeprefix("--jobs=")
            lines = []
            for job in jobs.split(","):
                state = self.states.get(job, "")
                if job in self.unknown or not state:
                    continue
                if tool == "squeue":
                    if state in ("PENDING", "RUNNING"):
                        reason = self.reasons.get(job, "None")
                        lines.append(f"{job}|{state}|{reason}")
                else:
                    took = self.elapsed.get(job, "")
                    lines.append(f"{job}|{state}|0:0|{took}\n{job}.batch|{state}|0:0|{took}")
            return CommandResult(0, "".join(line + "\n" for line in lines), "")
        raise AssertionError(f"unexpected command {cmd}")

    def scheduler_calls(self) -> list[list[str]]:
        return [c for c in self.commands if c[0] in ("squeue", "sacct")]

    @property
    def last_job(self) -> str:
        return str(self.next_id)


@pytest.fixture(autouse=True)
def fixed_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    """Site detection must not depend on the machine running the tests."""
    monkeypatch.setattr("runops.ops.setup.hostname", lambda: "testhost")


@pytest.fixture
def fake_slurm(monkeypatch: pytest.MonkeyPatch) -> FakeSlurm:
    fake = FakeSlurm()
    monkeypatch.setattr(slurm, "default_runner", fake)
    return fake


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "proj"
    init_project(root, ["generic"], install=False, git=False)
    case = root / "cases" / "demo"
    case.mkdir(parents=True)
    (case / "case.toml").write_text(CASE_TOML)
    (case / "input.txt").write_text("x = {{ x }}\nname = {{ name }}\n")
    monkeypatch.chdir(root)
    monkeypatch.setenv("COLUMNS", "250")
    monkeypatch.setenv("RUNOPS_ACTOR", "test")
    return root


@pytest.fixture
def project(project_dir: Path) -> Project:
    return Project.open(project_dir)


class CliResult:
    def __init__(self, code: int, out: str, err: str) -> None:
        self.code = code
        self.out = out
        self.err = err

    def run_ids(self) -> list[str]:
        return re.findall(r"created (R\d{8}-\d{4})", self.out)


@pytest.fixture
def cli(capsys: pytest.CaptureFixture[str]):  # type: ignore[no-untyped-def]
    def run(*args: str) -> CliResult:
        code = 0
        try:
            main(list(args))
        except SystemExit as exc:
            code = int(exc.code or 0)
        captured = capsys.readouterr()
        return CliResult(code, captured.out, captured.err)

    return run
