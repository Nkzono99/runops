"""job.sh generation (SPEC §5, §6.1).

The script ``cd``s to the run directory; the program command from the
adapter is relative to it.  Scheduler stdout/stderr go to ``work/``.  On exit
the script writes ``submit/exit.<job_id>`` (exit code, start/end time) so
``sync`` can settle the run without scheduler accounting.

Setup (``module load``, ``export``, ``cd``, venv, ``setup_commands``,
``pre_commands``, the adapter prelude) runs under ``set -e``: the first failing
command ends the job before the program starts, and an ``EXIT`` trap writes the
exit record with ``stage = "setup"``.  The program itself runs without
``set -e`` so its exit code always reaches the record (``stage = "run"``).
"""

from __future__ import annotations

import re
import shlex
import stat
from pathlib import Path
from typing import Any

from runops.case import walltime_hours
from runops.config import LauncherConfig, SimulatorConfig, SiteConfig
from runops.errors import UsageError
from runops.launchers import exec_line

_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
EXIT_RECORD_DIR = "submit"


def render_job_script(
    *,
    run_dir: Path,
    run_id: str,
    job: dict[str, Any],
    site: SiteConfig,
    launcher: LauncherConfig,
    sim: SimulatorConfig,
    program: list[str],
    prelude: list[str] | None = None,
    venv_activate: Path | None = None,
) -> str:
    walltime = str(job.get("walltime", ""))
    if walltime_hours(walltime) is None:
        raise UsageError(f"{run_id}: [job].walltime must be [D-]H:MM:SS, got {walltime!r}")
    pbs, local = site.scheduler == "pbs", site.scheduler == "local"
    if (pbs or local) and (launcher.kind == "srun" or launcher.use_slurm_ntasks):
        name = "PBS" if pbs else "The local scheduler"
        raise UsageError(f"{name} requires a launcher without Slurm options")
    if pbs:
        nodes, ranks, threads = pbs_task_layout(job)
        lines = _pbs_header(site, job, walltime, run_id, nodes, ranks, threads)
        launch_job = {**job, "ntasks": nodes * ranks}
    elif local:
        ranks, threads, cores = local_task_layout(job)
        lines = ["#!/bin/bash -l", f"# {run_id}: {cores} cores, walltime {walltime} (runops local)"]
        launch_job = {**job, "ntasks": ranks}
    else:
        lines = _slurm_header(site, job, walltime, run_id, run_dir / "work")
        launch_job = job
    job_id_var = "PBS_JOBID" if pbs else "RUNOPS_JOB_ID" if local else "SLURM_JOB_ID"
    lines.append("")
    lines.append("set -o pipefail")
    # Absolute, so a failed `cd` still leaves the record in the run directory.
    record_dir = shlex.quote(str(run_dir / EXIT_RECORD_DIR))
    lines.append(f"runops_exit_record={record_dir}/exit.${{{job_id_var}:-local}}")
    lines.append("runops_record() {")
    lines.append(
        '    printf \'exit_code = %s\\nstarted_at = "%s"\\nfinished_at = "%s"\\n'
        'hostname = "%s"\\nstage = "%s"\\n\' '
        '"$1" "${runops_start}" "$(date -Is)" "$(hostname)" "$2" > "${runops_exit_record}"'
    )
    lines.append("}")
    lines.append("runops_setup_failed() {")
    lines.append("    local rc=$?")
    lines.append('    echo "runops: setup failed exit=${rc}; program not started" >&2')
    lines.append('    runops_record "${rc}" setup')
    lines.append("}")
    lines.append("runops_start=$(date -Is)")
    lines.append("trap runops_setup_failed EXIT")
    lines.append("set -e")
    if pbs or local:
        # Keep the full job id in log names for retry lookup and adapter hooks.
        work = shlex.quote(str(run_dir / "work"))
        if local or not site.stdout:
            lines.append(f'exec > {work}/stdout."${{{job_id_var}:-local}}".log')
        if local or not site.stderr:
            lines.append(f'exec 2> {work}/stderr."${{{job_id_var}:-local}}".log')
        lines.append(f'export OMP_NUM_THREADS="${{OMP_NUM_THREADS:-{threads}}}"')

    modules: list[str] = []
    for module in [
        *site.modules,
        *launcher.modules,
        *sim.modules,
        *_list(job.get("modules")),
    ]:
        if module not in modules:
            modules.append(module)
    if modules:
        if site.purge_modules:
            lines.append("module purge")
        lines.append("module load " + " ".join(shlex.quote(m) for m in modules))

    env = {**site.env, **{str(k): str(v) for k, v in sim.raw.get("env", {}).items()}}
    for key, value in sorted(env.items()):
        if not _ENV_RE.match(key):
            raise UsageError(f"invalid environment variable name {key!r}")
        lines.append(f"export {key}={shlex.quote(value)}")

    lines.append(f"cd {shlex.quote(str(run_dir))}")
    if venv_activate is not None:
        lines.append(f"source {shlex.quote(str(venv_activate))}")
    setup = [*site.setup_commands, *_list(job.get("pre_commands")), *(prelude or [])]
    lines.extend(setup)
    lines.append("set +e")
    lines.append("trap - EXIT")
    lines.append("runops_start=$(date -Is)")
    lines.append('echo "runops: start ${runops_start} on $(hostname)"')
    lines.append(exec_line(launcher, program, launch_job))
    lines.append("status=$?")
    lines.extend(_list(job.get("post_commands")))
    lines.append('echo "runops: end $(date -Is) exit=${status}"')
    lines.append('runops_record "${status}" run')
    lines.append("exit ${status}")
    return "\n".join(lines) + "\n"


def _slurm_header(
    site: SiteConfig, job: dict[str, Any], walltime: str, run_id: str, work: Path
) -> list[str]:
    lines = ["#!/bin/bash"]
    if job.get("partition"):
        lines.append(f"#SBATCH -p {job['partition']}")
    if job.get("qos"):
        lines.append(f"#SBATCH --qos={job['qos']}")
    if site.resource_style == "rsc":
        p = int(job.get("processes", job.get("ntasks", 1)) or 1)
        t = int(job.get("threads", 1) or 1)
        c = int(job.get("cores", t) or t)
        rsc = f"p={p}:t={t}:c={c}"
        if job.get("memory"):
            rsc += f":m={job['memory']}"
        if job.get("gpus"):
            rsc += f":g={job['gpus']}"
        lines.append(f"#SBATCH --rsc {rsc}")
    else:
        for key, flag in (
            ("nodes", "--nodes"),
            ("ntasks", "--ntasks"),
            ("cpus_per_task", "--cpus-per-task"),
            ("memory", "--mem"),
            ("gpus", "--gpus"),
        ):
            if job.get(key):
                lines.append(f"#SBATCH {flag}={job[key]}")
    lines.append(f"#SBATCH -t {walltime}")
    lines.append(f"#SBATCH -o {site.stdout or work / '%j.out'}")
    lines.append(f"#SBATCH -e {site.stderr or work / '%j.err'}")
    lines.append(f"#SBATCH -J {job.get('job_name') or run_id}")
    for directive in [*site.extra_sbatch, *_list(job.get("extra_sbatch"))]:
        lines.append(f"#SBATCH {directive}")
    return lines


def _positive_int(name: str, value: object) -> int:
    if not str(value).isdecimal() or int(str(value)) < 1:
        raise UsageError(f"[job].{name} must be a positive integer")
    return int(str(value))


def pbs_task_layout(job: dict[str, Any]) -> tuple[int, int, int]:
    """PBS nodes, MPI processes per node and OpenMP threads per process."""
    nodes = _positive_int("nodes", job.get("nodes", 1))
    total = job.get("ntasks", job.get("processes"))
    if total is None:
        ranks = _positive_int("mpiprocs", job.get("mpiprocs", 1))
    else:
        ntasks = _positive_int("ntasks", total)
        ranks = _positive_int("mpiprocs", job["mpiprocs"]) if "mpiprocs" in job else ntasks // nodes
        if ntasks != nodes * ranks:
            raise UsageError("PBS requires ntasks = nodes * mpiprocs")
    threads = _positive_int(
        "ompthreads", job.get("ompthreads", job.get("cpus_per_task", job.get("threads", 1)))
    )
    return nodes, ranks, threads


def local_task_layout(job: dict[str, Any]) -> tuple[int, int, int]:
    """MPI processes, OpenMP threads per process and total cores on this machine."""
    if _positive_int("nodes", job.get("nodes", 1)) != 1:
        raise UsageError("the local scheduler has one node; [job].nodes must be 1")
    if job.get("gpus"):
        raise UsageError("the local scheduler does not allocate [job].gpus")
    ranks = _positive_int("ntasks", job.get("ntasks", job.get("processes", 1)))
    threads = _positive_int(
        "threads", job.get("threads", job.get("cpus_per_task", job.get("cores", 1)))
    )
    per_rank = _positive_int("cores", job.get("cpus_per_task", job.get("cores", threads)))
    return ranks, threads, ranks * max(per_rank, threads)


def _pbs_header(
    site: SiteConfig,
    job: dict[str, Any],
    walltime: str,
    run_id: str,
    nodes: int,
    ranks: int,
    threads: int,
) -> list[str]:
    if job.get("qos"):
        raise UsageError("[job].qos is only supported by Slurm")
    if job.get("gpus"):
        if "sockets" in job:
            raise UsageError("PBS accepts either [job].sockets or [job].gpus")
        allocation = f"ngpus={_positive_int('gpus', job['gpus'])}"
    else:
        allocation = f"nsockets={_positive_int('sockets', job.get('sockets', 1))}"
    select = f"{nodes}:{allocation}:mpiprocs={ranks}:ompthreads={threads}"
    if job.get("memory"):
        select += f":mem={job['memory']}"
    day, sep, clock = walltime.strip().partition("-")
    hours, minutes, seconds = (clock if sep else day).split(":")
    walltime = f"{int(hours) + (int(day) * 24 if sep else 0):02}:{minutes}:{seconds}"
    directives = [
        f"-N {job.get('job_name') or run_id}",
        f"-l select={select}",
        f"-l walltime={walltime}",
    ]
    for flag, value in (
        ("-q ", job.get("partition")),
        ("-W group_list=", job.get("group") or site.pbs_group),
        ("-o ", site.stdout),
        ("-e ", site.stderr),
    ):
        if value:
            directives.append(f"{flag}{value}")
    directives.extend([*site.extra_pbs, *_list(job.get("extra_pbs"))])
    if any("\n" in directive or "\r" in directive for directive in directives):
        raise UsageError("PBS directives must fit on a single line")
    return ["#!/bin/bash -l", *(f"#PBS {directive}" for directive in directives)]


def exit_record_path(run_dir: Path, job_id: str) -> Path:
    """``submit/exit.<job_id>``, written by job.sh when the program exits."""
    return run_dir / EXIT_RECORD_DIR / f"exit.{job_id}"


def write_job_script(run_dir: Path, content: str) -> Path:
    path = run_dir / "submit" / "job.sh"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
    return path


def _list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value]
