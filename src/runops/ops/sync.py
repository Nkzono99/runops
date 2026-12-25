"""``sync``, ``status``, ``log`` (SPEC §6.3, §7.3)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from runops import local, pbs, slurm
from runops.errors import RunopsError, UsageError
from runops.jobgen import exit_record_path
from runops.manifest import ACTIVE_STATES, Manifest, RunState
from runops.ops.common import run_sim_context
from runops.ops.progress import record_progress
from runops.project import Project
from runops.slurm import CommandRunner, JobState
from runops.util import format_duration, load_toml, now_iso, parse_duration, parse_iso, tomllib

# scheduler -> its name in messages, where its jobs are looked up
SCHEDULER_NAMES = {
    "slurm": ("Slurm", "squeue/sacct"),
    "pbs": ("PBS", "qstat"),
    "local": ("local", "the local queue"),
}


@dataclass
class SyncResult:
    run_id: str
    before: str
    after: str
    slurm_state: str
    message: str = ""
    pbs_state: str = ""
    local_state: str = ""


def sync_run(
    project: Project,
    manifest: Manifest,
    *,
    runner: CommandRunner | None = None,
) -> SyncResult:
    states = query_active_jobs([manifest], runner=runner)
    return _apply_state(project, manifest, states.get((manifest.scheduler, manifest.job_id)))


def query_active_jobs(
    manifests: list[Manifest], *, runner: CommandRunner | None
) -> dict[tuple[str, str], JobState | None]:
    """Query active attempts using the scheduler recorded on each run."""
    ids: dict[str, list[str]] = {}
    for manifest in manifests:
        if manifest.status in ACTIVE_STATES and manifest.job_id:
            ids.setdefault(manifest.scheduler, []).append(manifest.job_id)
    states: dict[tuple[str, str], JobState | None] = {}
    for scheduler, job_ids in ids.items():
        if scheduler == "pbs":
            found = pbs.query_many(job_ids, runner=runner)
        elif scheduler == "local":
            found = local.query_many(job_ids)
        else:
            found = slurm.query_many(job_ids, runner=runner or slurm.default_runner)
        states.update({(scheduler, job_id): state for job_id, state in found.items()})
    return states


def other_host(manifest: Manifest) -> str:
    """The machine whose local queue has the job, if that is not this one."""
    attempts = manifest.job.get("attempts") or []
    name = str(attempts[-1].get("host", "")) if attempts else ""
    return name if manifest.scheduler == "local" and name != local.host() else ""


def _apply_state(project: Project, manifest: Manifest, job: JobState | None) -> SyncResult:
    """Settle *manifest* under :meth:`Project.run_lock` from a fresh copy of the file.

    *job* was queried for the job id the caller saw; if a concurrent submit or
    retry changed it meanwhile, the run is left for the next sync.
    """
    with project.run_lock():
        queried = manifest.job_id
        scheduler = manifest.scheduler
        manifest.reload()
        if manifest.job_id != queried or manifest.scheduler != scheduler:
            status = manifest.status.value
            return SyncResult(manifest.id, status, status, "", "job changed while syncing")
        return _settle(project, manifest, job)


def _settle(project: Project, manifest: Manifest, job: JobState | None) -> SyncResult:
    """Settle *manifest* from the scheduler state (*job*).

    Precedence for a job the scheduler no longer reports: the exit record job.sh wrote
    (``submit/exit.<job_id>``), then the adapter's ``detect_status``, then failed.
    """
    before = manifest.status
    if before not in ACTIVE_STATES:
        return SyncResult(manifest.id, before.value, before.value, "", "not active")
    if not manifest.job_id:
        return SyncResult(manifest.id, before.value, before.value, "", "no job id")
    scheduler = manifest.scheduler
    is_pbs = scheduler == "pbs"
    scheduler_label, history = SCHEDULER_NAMES[scheduler]
    if job is None and other_host(manifest):
        message = f"job belongs to {other_host(manifest)}; sync it there"
        return SyncResult(manifest.id, before.value, before.value, "", message)
    state_key = f"last_{scheduler}_state"
    record = read_exit_record(manifest.run_dir, manifest.job_id)
    if (
        is_pbs
        and job is not None
        and job.slurm_state in {"F", "C"}
        and job.state is None
        and record is not None
    ):
        exit_code = record["exit_code"]
        state = RunState.COMPLETED if exit_code == 0 else RunState.FAILED
        job = JobState(state, job.slurm_state, str(exit_code), job.elapsed)
    message = ""
    _keep_pending_reason(manifest, job)
    if job is None:
        raw_state = "UNKNOWN"
        if record is None:
            new_state = _adapter_verdict(project, manifest, RunState.COMPLETED, orphan=True)
            message = f"job not found in {history}; state decided from outputs"
        elif record["exit_code"] == 0:
            new_state = _adapter_verdict(project, manifest, RunState.COMPLETED)
            message = f"job not found in {history}; state from exit record"
        else:
            new_state = RunState.FAILED
            message = f"job not found in {history}; exit record says exit={record['exit_code']}"
    elif job.state is None:
        manifest.job[state_key] = job.slurm_state
        manifest.save()
        message = f"unrecognized {scheduler_label} state {job.slurm_state!r}; left {before.value}"
        return _result(manifest, before, before, job.slurm_state, message)
    else:
        raw_state = job.slurm_state
        new_state = job.state
        if new_state == RunState.COMPLETED:
            new_state = _adapter_verdict(project, manifest, RunState.COMPLETED)
            if new_state == RunState.FAILED:
                message = f"{scheduler_label} {raw_state} but adapter reports failure"
        if job.exit_code:
            manifest.job["exit_code"] = job.exit_code
    if record is not None and record["stage"] == "setup":
        message = f"job setup failed before the program started (exit={record['exit_code']})"
    attempts = manifest.job.get("attempts") or []
    if record is not None:
        manifest.job.setdefault("exit_code", str(record["exit_code"]))
        if attempts:
            attempts[-1]["exit_code"] = record["exit_code"]
            attempts[-1]["started_at"] = record["started_at"]
    manifest.job[state_key] = raw_state
    if attempts:
        attempts[-1][f"{scheduler}_state"] = raw_state
    if new_state not in ACTIVE_STATES:
        now = (record or {}).get("finished_at") or now_iso()
        manifest.job["finished_at"] = now
        if attempts:
            attempts[-1]["finished_at"] = now
            elapsed = _elapsed(job, record)
            if elapsed:
                attempts[-1]["elapsed"] = elapsed
        # The last sample is dated at the finish, so the rate ends where the job did.
        record_progress(
            project, manifest, at=parse_iso(now) or datetime.now().astimezone(), final=True
        )
    elif new_state == RunState.RUNNING:
        record_progress(project, manifest, at=datetime.now().astimezone())
    manifest.set_status(new_state)
    manifest.save()
    return _result(manifest, before, new_state, raw_state, message)


def _result(
    manifest: Manifest, before: RunState, after: RunState, raw_state: str, message: str
) -> SyncResult:
    result = SyncResult(manifest.id, before.value, after.value, "", message)
    setattr(result, f"{manifest.scheduler}_state", raw_state)
    return result


def _keep_pending_reason(manifest: Manifest, job: JobState | None) -> None:
    """Record why a queued job waits (squeue's reason); drop it once the job is not queued."""
    if job is not None and job.state == RunState.SUBMITTED and job.reason:
        manifest.job["pending_reason"] = job.reason
    else:
        manifest.job.pop("pending_reason", None)


def _elapsed(job: JobState | None, record: dict[str, Any] | None) -> str:
    """Run time of the attempt: sacct ``Elapsed``, else the exit record's start/end."""
    seconds = parse_duration(job.elapsed) if job is not None and job.elapsed else None
    if seconds is None and record is not None:
        start, end = parse_iso(record["started_at"]), parse_iso(record["finished_at"])
        if start and end and end >= start:
            seconds = int((end - start).total_seconds())
    return format_duration(seconds) if seconds is not None else ""


def read_exit_record(run_dir: Path, job_id: str) -> dict[str, Any] | None:
    """Parse ``submit/exit.<job_id>``; ``None`` if absent or unreadable."""
    path = exit_record_path(run_dir, job_id)
    try:
        data = load_toml(path)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    try:
        code = int(data.get("exit_code", ""))
    except (TypeError, ValueError):
        return None
    return {
        "exit_code": code,
        "started_at": str(data.get("started_at", "")),
        "finished_at": str(data.get("finished_at", "")),
        "hostname": str(data.get("hostname", "")),
        "stage": str(data.get("stage", "")),
    }


def _adapter_verdict(
    project: Project, manifest: Manifest, default: RunState, *, orphan: bool = False
) -> RunState:
    try:
        ctx = run_sim_context(project, manifest)
        verdict = str(ctx.adapter.detect_status(manifest.run_dir))
    except RunopsError:
        verdict = "unknown"
    if verdict == "failed":
        return RunState.FAILED
    if verdict == "completed":
        return RunState.COMPLETED
    return RunState.FAILED if orphan else default


def sync_all(
    project: Project,
    manifests: list[Manifest] | None = None,
    *,
    runner: CommandRunner | None = None,
) -> list[SyncResult]:
    targets = (
        manifests
        if manifests is not None
        else [m for m in project.iter_runs() if m.status in ACTIVE_STATES]
    )
    states = query_active_jobs(targets, runner=runner)
    return [_apply_state(project, m, states.get((m.scheduler, m.job_id))) for m in targets]


def log_paths(manifest: Manifest) -> tuple[Path | None, Path | None]:
    """Find stdout/stderr files of the latest job in ``work/``."""
    work = manifest.run_dir / "work"
    if not work.is_dir():
        return None, None
    job_id = manifest.job_id
    files = [p for p in work.iterdir() if p.is_file()]
    if manifest.scheduler == "pbs" and job_id:
        # Skip an earlier attempt's numbered logs if the current job has yet to start.
        sequence = job_id.split(".", 1)[0]
        out = [p for p in files if p.name == f"stdout.{job_id}.log"]
        err = [p for p in files if p.name == f"stderr.{job_id}.log"]
        out = out or list(work.glob(f"*.o{sequence}"))
        err = err or list(work.glob(f"*.e{sequence}"))
        pbs_log = re.compile(rf"(?:stdout|stderr)\.{pbs.JOB_ID}\.log")
        untagged = [p for p in files if not pbs_log.fullmatch(p.name)]
        out = out or [p for p in untagged if _is_stdout(p.name)]
        err = err or [p for p in untagged if _is_stderr(p.name)]
    else:
        if job_id:
            tagged = [p for p in files if job_id in p.name]
            if tagged:
                files = tagged
        out = [p for p in files if _is_stdout(p.name)]
        err = [p for p in files if _is_stderr(p.name)]

    def newest(paths: list[Path]) -> Path | None:
        return max(paths, key=lambda p: p.stat().st_mtime) if paths else None

    return newest(out), newest(err)


def _is_stdout(name: str) -> bool:
    return name.endswith(".out") or name.startswith("stdout")


def _is_stderr(name: str) -> bool:
    return name.endswith(".err") or name.startswith("stderr")


def read_log(manifest: Manifest, *, stderr: bool = False, lines: int = 50) -> tuple[Path, str]:
    out, err = log_paths(manifest)
    path = err if stderr else out
    if path is None:
        kind = "stderr" if stderr else "stdout"
        raise UsageError(f"{manifest.id}: no {kind} file found in work/")
    text = path.read_text(errors="replace").splitlines()
    return path, "\n".join(text[-lines:]) if lines > 0 else "\n".join(text)
