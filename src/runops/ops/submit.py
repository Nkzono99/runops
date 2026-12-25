"""``submit``, ``cancel``, ``retry`` and job.sh writing (SPEC §6.3, §7.3)."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from runops import local, pbs, slurm
from runops.adapters.base import exe_str
from runops.adapters.registry import optional
from runops.case import core_hours, walltime_hours
from runops.errors import RunError, RunopsError, SchedulerTimeoutError, UsageError
from runops.jobgen import (
    local_task_layout,
    pbs_task_layout,
    render_job_script,
    write_job_script,
)
from runops.manifest import ACTIVE_STATES, Manifest, RunState
from runops.ops.common import SimContext, input_problems, run_sim_context
from runops.ops.setup import detect_site
from runops.project import Project
from runops.slurm import CommandRunner
from runops.util import hash_file, now_iso


def write_job_for(project: Project, manifest: Manifest, *, ctx: SimContext | None = None) -> Path:
    """(Re)generate ``submit/job.sh`` from the manifest's recorded job and executable."""
    ctx = ctx or run_sim_context(project, manifest)
    launcher_name = str(manifest.section("launcher").get("name", ""))
    launcher = project.config.launcher(launcher_name)
    sim_section = manifest.section("simulator")
    from runops.adapters.base import RuntimeInfo

    runtime = RuntimeInfo(
        executable=Path(str(sim_section.get("executable", ""))),
        package_version=str(sim_section.get("package_version", "")),
        exe_hash=str(sim_section.get("exe_hash", "")),
        git_commit=str(sim_section.get("git_commit", "")),
        git_dirty=bool(sim_section.get("git_dirty", False)),
        resolver_mode=str(sim_section.get("resolver_mode", "")),
    )
    run_dir = manifest.run_dir.resolve()
    program = list(ctx.adapter.build_command(runtime, run_dir))
    prelude = [str(x) for x in optional(ctx.adapter, "job_prelude", [], run_dir) or []]
    activate = project.venv_dir / "bin" / "activate"
    content = render_job_script(
        run_dir=run_dir,
        run_id=manifest.id,
        job=_job_config(manifest),
        site=project.config.site,
        launcher=launcher,
        sim=ctx.sim,
        program=program,
        prelude=prelude,
        venv_activate=activate if activate.is_file() else None,
    )
    return write_job_script(run_dir, content)


_RUNTIME_JOB_KEYS = {
    "scheduler",
    "job_id",
    "attempt",
    "attempts",
    "submitted_at",
    "finished_at",
    "last_slurm_state",
    "last_pbs_state",
    "last_local_state",
    "exit_code",
    "pending_reason",
}


def _job_config(manifest: Manifest) -> dict[str, Any]:
    return {k: v for k, v in manifest.job.items() if k not in _RUNTIME_JOB_KEYS}


def estimate_core_hours(project: Project, manifests: list[Manifest]) -> float:
    style = project.config.site.resource_style
    total = 0.0
    for manifest in manifests:
        job = _job_config(manifest)
        if project.config.site.scheduler == "pbs":
            nodes, ranks, threads = pbs_task_layout(job)
            job.update(ntasks=nodes * ranks, cpus_per_task=threads)
        elif project.config.site.scheduler == "local":
            job.update(ntasks=local_task_layout(job)[2], cpus_per_task=1)
        total += core_hours(job, style)
    return total


@dataclass
class SubmitOptions:
    partition: str = ""
    qos: str = ""
    dependency: str = ""  # Checked by dependency_spec().
    group: str = ""
    force: bool = False  # submit even when the adapter's check_inputs reports problems


_DEPENDENCY_TYPES = ("after", "afterany", "afterburstbuffer", "aftercorr", "afternotok", "afterok")
_DEPENDENCY_ITEM = re.compile(rf"(?:{'|'.join(_DEPENDENCY_TYPES)})(?::\d+(?:_\d+)?)+|singleton")


_PBS_DEPENDENCY_ITEM = re.compile(rf"(?:afterok|afterany|afternotok|after)(?::{pbs.JOB_ID})+")


def dependency_spec(afterok: str = "", dependency: str = "", *, scheduler: str = "slurm") -> str:
    """Validate the scheduler dependency from ``--afterok`` or ``--dependency``.

    Only dependency types with job ids are accepted (``afterany:123,afterok:456``, or
    ``?`` between items for "any of"), so the value is a dependency and nothing else.
    """
    if afterok and dependency:
        raise UsageError(
            "give --afterok or --dependency, not both "
            f"(--dependency afterok:{afterok},... combines them)"
        )
    value = f"afterok:{afterok.strip()}" if afterok else dependency.strip()
    if not value:
        return ""
    if scheduler == "pbs":
        if not all(_PBS_DEPENDENCY_ITEM.fullmatch(item) for item in value.split(",")):
            raise UsageError(
                f"invalid PBS dependency {value!r}: use afterok, afterany, "
                "afternotok or after with PBS job ids"
            )
        return value
    if scheduler == "local":
        return local.check_dependency(value)
    items = re.split(r"[,?]", value)
    if ("," in value and "?" in value) or not all(_DEPENDENCY_ITEM.fullmatch(i) for i in items):
        raise UsageError(
            f"invalid dependency {value!r}: use TYPE:JOBID[:JOBID...] items joined by ',' "
            f"(all) or '?' (any), with TYPE in {', '.join(_DEPENDENCY_TYPES)}, or singleton"
        )
    return value


def submit_run(
    project: Project,
    manifest: Manifest,
    options: SubmitOptions | None = None,
    *,
    runner: CommandRunner | None = None,
    warnings: list[str] | None = None,
) -> str:
    """Submit *manifest*; returns the job id. Warnings are appended to *warnings*.

    The manifest is re-read under :meth:`Project.run_lock`, so a run given twice
    (or submitted by two processes at once) is submitted only once.
    """
    ctx = run_sim_context(project, manifest)
    # Outside the lock: an adapter's check may run an external tool for a while.
    problems = input_problems(ctx, manifest) if manifest.status == RunState.CREATED else []
    with project.run_lock():
        manifest.reload()
        return _submit_locked(
            project, manifest, options or SubmitOptions(), runner, warnings, ctx, problems
        )


def _submit_locked(
    project: Project,
    manifest: Manifest,
    options: SubmitOptions,
    runner: CommandRunner | None,
    warnings: list[str] | None,
    ctx: SimContext,
    problems: list[str],
) -> str:
    if manifest.status != RunState.CREATED:
        raise UsageError(
            f"{manifest.id} is {manifest.status.value}; only created runs can be "
            "submitted (use `runo retry` for failed/cancelled runs)"
        )
    if problems and not options.force:
        raise UsageError(
            f"{manifest.id}: {'; '.join(problems)}. Inputs are frozen: make a corrected run "
            f"(fix the case, or `runo new --from {manifest.id} --set ...`) and delete this one; "
            "`runo submit --force` only if the check itself is wrong"
        )
    if problems and warnings is not None:
        warnings += [f"{manifest.id}: submitted with --force despite: {p}" for p in problems]
    scheduler = project.config.site.scheduler
    is_pbs, is_local = scheduler == "pbs", scheduler == "local"
    if is_local and detect_site() != "standard":
        raise UsageError(
            f'{manifest.id}: [site].scheduler = "local" would run the job on this login node; '
            "submit it on the machine the project belongs to"
        )
    if options.group:
        if not is_pbs:
            raise UsageError("--group requires a PBS site")
        manifest.job["group"] = options.group
    if options.partition:
        manifest.job["partition"] = options.partition
    if options.qos:
        manifest.job["qos"] = options.qos
    dependency = dependency_spec(dependency=options.dependency, scheduler=scheduler)
    manifest.job["scheduler"] = scheduler
    manifest.save()
    job_sh = write_job_for(project, manifest, ctx=ctx)
    work = manifest.run_dir.resolve() / "work"
    work.mkdir(exist_ok=True)
    tool = {"pbs": "qsub", "local": "local"}.get(scheduler, "sbatch")
    log_path = manifest.run_dir / "submit" / f"{tool}.log"
    try:
        if is_pbs:
            job_id, result = pbs.submit(job_sh, work, dependency=dependency, runner=runner)
        elif is_local:
            job = _job_config(manifest)
            job_id, result = local.submit(
                job_sh,
                work,
                cores=local_task_layout(job)[2],
                limit=project.config.site.local_cores or local.default_cores(),
                walltime=round((walltime_hours(str(job["walltime"])) or 0) * 3600),
                dependency=dependency,
            )
        else:
            extra = [f"--dependency={dependency}"] if dependency else []
            job_id, result = slurm.sbatch(
                job_sh, work, extra=extra, runner=runner or slurm.default_runner
            )
    except SchedulerTimeoutError as exc:
        # A blind resubmit could duplicate an already accepted job.
        _append(log_path, f"[{now_iso()}] UNKNOWN: {exc}; scheduler may have accepted the job\n")
        name = str(manifest.job.get("job_name") or manifest.id)
        lookup = "qstat" if is_pbs else "squeue (or sacct)"
        raise SchedulerTimeoutError(
            f"{manifest.id}: {exc}; acceptance unknown (the run stays created). Before "
            f"submitting it again, check {lookup} for a job named {name}"
        ) from None
    except RunError as exc:
        _append(log_path, f"[{now_iso()}] FAILED: {exc}\n")
        raise RunError(f"{manifest.id}: {exc}") from None
    _append(log_path, f"[{now_iso()}] {result.stdout.strip()} {result.stderr.strip()}\n")
    now = now_iso()
    attempt = int(manifest.job.get("attempt", 0) or 0) + 1
    raw_state = "Q" if is_pbs else "PENDING"
    manifest.job.pop("last_slurm_state", None)
    manifest.job.pop("last_pbs_state", None)
    manifest.job.pop("last_local_state", None)
    manifest.job.update(
        {
            "job_id": job_id,
            "submitted_at": now,
            "finished_at": "",
            f"last_{scheduler}_state": raw_state,
            "attempt": attempt,
        }
    )
    manifest.job.pop("exit_code", None)
    manifest.job.pop("pending_reason", None)
    attempts = manifest.job.setdefault("attempts", [])
    entry: dict[str, Any] = {
        "attempt": attempt,
        "job_id": job_id,
        "partition": str(manifest.job.get("partition", "")),
        "submitted_at": now,
        "finished_at": "",
        "scheduler": scheduler,
        f"{scheduler}_state": raw_state,
    }
    if is_local:
        entry["host"] = local.host()  # only this machine knows the job
    if dependency:
        entry["dependency"] = dependency
    exe_hash = _current_exe_hash(manifest)
    if exe_hash:
        entry["exe_hash"] = exe_hash
        recorded = str(manifest.section("simulator").get("exe_hash", ""))
        if recorded and exe_hash != recorded and warnings is not None:
            warnings.append(
                f"{manifest.id}: executable changed since the run was created "
                f"(hash recorded on attempt {attempt})"
            )
    attempts.append(entry)
    manifest.set_status(RunState.SUBMITTED)
    manifest.save()
    return job_id


@dataclass
class SubmitResult:
    """One run of a multi-run submit (``submit --json``)."""

    id: str
    job_id: str = ""
    result: str = "submitted"  # submitted | not_submitted | unknown (sbatch timed out)
    status: str = ""  # the run's status afterwards
    error: str = ""


def submit_runs(
    project: Project,
    manifests: list[Manifest],
    options: SubmitOptions | None = None,
    *,
    runner: CommandRunner | None = None,
    warnings: list[str] | None = None,
    on_result: Callable[[SubmitResult], None] | None = None,
) -> list[SubmitResult]:
    """Submit each run in turn; a failure is recorded and the next run still goes."""
    results: list[SubmitResult] = []
    for manifest in manifests:
        try:
            job_id = submit_run(project, manifest, options, runner=runner, warnings=warnings)
            result = SubmitResult(manifest.id, job_id, status=manifest.status.value)
        except RunopsError as exc:
            outcome = "unknown" if isinstance(exc, SchedulerTimeoutError) else "not_submitted"
            result = SubmitResult(manifest.id, "", outcome, _status_of(manifest), str(exc))
        results.append(result)
        if on_result is not None:
            on_result(result)
    return results


def _status_of(manifest: Manifest) -> str:
    try:
        return manifest.status.value
    except UsageError:
        return ""


def _current_exe_hash(manifest: Manifest) -> str:
    """Hash of the executable as it is now; ``""`` if it is not a file."""
    exe = Path(str(manifest.section("simulator").get("executable", "")))
    try:
        return hash_file(exe) if exe_str(exe) and exe.is_file() else ""
    except OSError:
        return ""


def cancel_run(
    project: Project,
    manifest: Manifest,
    *,
    runner: CommandRunner | None = None,
    why: str = "",
    by: str = "",
) -> None:
    with project.run_lock():
        manifest.reload()
        if manifest.status not in ACTIVE_STATES:
            raise UsageError(f"{manifest.id} is {manifest.status.value}; nothing to cancel")
        scheduler = manifest.scheduler
        if manifest.job_id:
            if scheduler == "pbs":
                pbs.cancel(manifest.job_id, runner=runner)
            elif scheduler == "local":
                local.cancel(manifest.job_id)
            else:
                slurm.scancel(manifest.job_id, runner=runner or slurm.default_runner)
        now = now_iso()
        manifest.job["finished_at"] = now
        manifest.job[f"last_{scheduler}_state"] = "CANCELLED"
        manifest.job.pop("pending_reason", None)
        attempts = manifest.job.get("attempts") or []
        if attempts:
            attempts[-1]["finished_at"] = now
            attempts[-1][f"{scheduler}_state"] = "CANCELLED"
        if why:
            (attempts[-1] if attempts else manifest.job)["cancel_reason"] = why
            manifest.add_note(f"cancelled: {why}", by or "runops")
        manifest.set_status(RunState.CANCELLED)
        manifest.save()


def cancel_reason(manifest: Manifest) -> str:
    """The ``cancel --why`` reason of a cancelled run, if its latest cancel gave one."""
    if manifest.status != RunState.CANCELLED:
        return ""
    attempts = manifest.job.get("attempts") or []
    record = attempts[-1] if attempts else manifest.job
    return str(record.get("cancel_reason", ""))


def retry_run(project: Project, manifest: Manifest) -> None:
    with project.run_lock():
        manifest.reload()
        if manifest.status not in (RunState.FAILED, RunState.CANCELLED):
            raise UsageError(
                f"{manifest.id} is {manifest.status.value}; "
                "only failed/cancelled runs can be retried"
            )
        manifest.set_status(RunState.CREATED)
        manifest.job["job_id"] = ""
        manifest.job["finished_at"] = ""
        manifest.job.pop("pending_reason", None)
        manifest.save()


def _append(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(text)
