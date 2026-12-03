"""PBS Professional submission, cancellation and batched job history."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from runops.errors import RunError, SchedulerTimeoutError
from runops.manifest import RunState
from runops.slurm import CommandResult, CommandRunner, JobState

JOB_ID = r"\d+(?:\.[A-Za-z0-9][A-Za-z0-9_.-]*)?"
_FIELDS = {"job_state", "exit_status", "substate", "comment", "resources_used.walltime"}
_STATE_MAP = {
    "Q": RunState.SUBMITTED,
    "H": RunState.SUBMITTED,
    "W": RunState.SUBMITTED,
    "T": RunState.SUBMITTED,
    "R": RunState.RUNNING,
    "E": RunState.RUNNING,
    "S": RunState.RUNNING,
    "U": RunState.RUNNING,
    "B": RunState.RUNNING,
    "X": RunState.CANCELLED,
}


def default_runner(cmd: list[str], *, cwd: Path | None = None) -> CommandResult:
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise SchedulerTimeoutError(f"{cmd[0]} timed out after 120 s") from None
    except OSError as exc:
        raise RunError(f"could not run {cmd[0]}: {exc}") from exc
    return CommandResult(proc.returncode, proc.stdout, proc.stderr)


def submit(
    script: Path, workdir: Path, *, dependency: str, runner: CommandRunner | None
) -> tuple[str, CommandResult]:
    # GRAND qsub records its cwd as PBS_O_WORKDIR and puts default logs there.
    cmd = ["qsub"]
    if dependency:
        cmd.extend(["-W", f"depend={dependency}"])
    cmd.append(str(script.resolve()))
    result = default_runner(cmd, cwd=workdir) if runner is None else runner(cmd)
    if result.returncode:
        raise RunError(f"qsub failed (exit {result.returncode}): {result.stderr.strip()}")
    job_id = result.stdout.strip()
    if not re.fullmatch(JOB_ID, job_id):
        raise SchedulerTimeoutError(f"qsub did not return a usable job id: {result.stdout!r}")
    return job_id, result


def cancel(job_id: str, *, runner: CommandRunner | None) -> None:
    result = (runner or default_runner)(["qdel", job_id])
    if result.returncode:
        raise RunError(f"qdel {job_id} failed: {result.stderr.strip()}")


def _job_fields(stdout: str) -> dict[str, dict[str, str]]:
    jobs: dict[str, dict[str, str]] = {}
    fields: dict[str, str] | None = None
    for line in stdout.splitlines():
        if line.startswith("Job Id:"):
            fields = jobs.setdefault(line.partition(":")[2].strip(), {})
        elif fields is not None:
            name, sep, value = line.strip().partition(" = ")
            if sep and name.lower() in _FIELDS:
                fields[name.lower()] = value
    return jobs


def _job_state(fields: dict[str, str]) -> JobState:
    raw = fields.get("job_state", "")
    exit_code = fields.get("exit_status", "")
    state = _STATE_MAP.get(raw)
    if raw in {"C", "F"}:
        if fields.get("substate") == "91" or exit_code == "271":
            state = RunState.CANCELLED
        elif exit_code:
            state = RunState.COMPLETED if exit_code == "0" else RunState.FAILED
    return JobState(
        state, raw, exit_code, fields.get("resources_used.walltime", ""), fields.get("comment", "")
    )


def query_many(job_ids: list[str], *, runner: CommandRunner | None) -> dict[str, JobState | None]:
    ids = list(dict.fromkeys(job for job in job_ids if job))
    if not ids:
        return {}
    result = (runner or default_runner)(["qstat", "-xf", *ids])
    errors = result.stderr.strip().splitlines()
    if result.returncode and (
        not errors or any(not line.startswith("qstat: Unknown Job Id ") for line in errors)
    ):
        raise RunError(f"qstat failed (exit {result.returncode}): {result.stderr.strip()}")
    jobs = _job_fields(result.stdout)
    return {job: _job_state(jobs[job]) if job in jobs else None for job in ids}
