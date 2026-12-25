"""A job queue for one Linux machine: ``[site].scheduler = "local"`` (SPEC §4.2).

For a workstation without Slurm or PBS. Jobs of all projects of the user share one
queue, so the core limit holds for the machine. There is no daemon to install:
``submit`` starts a *runner* (``python -m runops.local``) that starts jobs in order,
enforces the walltime and exits when the queue is empty.

``<queue root>/`` holds ``queue/<id>.toml`` (waiting and running jobs),
``queue/<id>.rc`` (exit code), ``done/<id>.toml`` (finished jobs) and ``runner.log``.
Every read or change of a job happens under ``queue.lock``. The runner holds
``runner.lock`` for as long as it lives. Each job is its own session, so it outlives
the runner, and the next runner takes it over.
"""

from __future__ import annotations

import fcntl
import getpass
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from runops.errors import RunError, UsageError
from runops.manifest import RunState
from runops.slurm import CommandResult, JobState
from runops.util import dump_toml, format_duration, load_toml, now_iso, tomllib

JOB_ID = r"\d{8}-\d{6}-\d{3}"
TICK = 1.0  # seconds between two looks of the runner at the queue
GRACE = 30.0  # seconds from SIGTERM to SIGKILL (as Slurm's KillWait)
KEEP_DAYS = 30  # finished jobs are forgotten after this; the manifest keeps the result

_STATE_MAP = {
    "PENDING": RunState.SUBMITTED,
    "RUNNING": RunState.RUNNING,
    "COMPLETED": RunState.COMPLETED,
    "FAILED": RunState.FAILED,
    "TIMEOUT": RunState.FAILED,
    "LOST": RunState.FAILED,  # gone without an exit code, e.g. the machine went down
    "CANCELLED": RunState.CANCELLED,
}
_DEPENDENCY_ITEM = re.compile(rf"(after|afterany|afterok|afternotok)((?::{JOB_ID})+)")
_SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# The exit code goes to a file, so that a runner that did not start the job can read it.
_WRAPPER = '"$1"; code=$?; echo "$code" > "$2.tmp" && mv "$2.tmp" "$2"; exit "$code"'

Job = dict[str, Any]


def host() -> str:
    return socket.gethostname()


def queue_root() -> Path:
    if os.environ.get("RUNOPS_LOCAL_DIR"):
        return Path(os.environ["RUNOPS_LOCAL_DIR"])
    state = os.environ.get("XDG_STATE_HOME")
    return (Path(state) if state else Path.home() / ".local" / "state") / "runops" / "local"


def default_cores() -> int:
    """Half of the logical CPUs: the physical cores of a hyper-threaded machine."""
    return max(1, (os.cpu_count() or 1) // 2)


# ---- commands (what sbatch, squeue and scancel are for Slurm) ----------------


def check_dependency(value: str) -> str:
    if not all(_DEPENDENCY_ITEM.fullmatch(item) for item in value.split(",")):
        raise UsageError(
            f"invalid dependency {value!r}: use afterok, afterany, afternotok or after "
            "with local job ids, joined by ','"
        )
    return value


def submit(
    script: Path, workdir: Path, *, cores: int, limit: int, walltime: int, dependency: str = ""
) -> tuple[str, CommandResult]:
    """Queue *script*; at most *limit* cores are in use when it starts (its own included)."""
    if not Path("/proc/self/stat").is_file():
        raise RunError("the local scheduler needs Linux (/proc)")
    if cores > limit:
        raise RunError(f"the job needs {cores} cores; [site].local_cores is {limit}")
    root = queue_root()
    try:
        with _locked(root):
            for _, ids in _dependencies(dependency):
                for other in ids:
                    if _find(root, other) is None:
                        raise RunError(f"dependency on unknown local job {other}")
            job_id = _new_id(root)
            job: Job = {
                "id": job_id,
                "state": "PENDING",
                "script": str(script),
                "workdir": str(workdir),
                "cores": cores,
                "limit": limit,
                "walltime": walltime,
                "dependency": dependency,
                "submitted_at": now_iso(),
            }
            _save(root, job)
        ensure_runner(root)
    except OSError as exc:
        raise RunError(f"could not use the local queue {root}: {exc}") from exc
    return job_id, CommandResult(0, f"queued local job {job_id}", "")


def cancel(job_id: str) -> None:
    root = queue_root()
    with _locked(root):
        job = _find(root, job_id)
        if job is not None:
            _advance(root, job)
        if job is None:
            raise RunError(f"local job {job_id} is not known on {host()}")
        if job["state"] == "PENDING":
            _finish(root, job, "CANCELLED")
        elif job["state"] == "RUNNING":
            _stop(root, job, "CANCELLED")
        else:
            raise RunError(f"local job {job_id} already ended ({job['state']}); run `runo sync`")
    ensure_runner(root)  # it follows SIGTERM with SIGKILL when a process does not stop


def query_many(job_ids: list[str]) -> dict[str, JobState | None]:
    """States of *job_ids*; restarts the runner if it is gone while jobs are left."""
    root = queue_root()
    states: dict[str, JobState | None] = dict.fromkeys(job_ids)
    if not root.is_dir():
        return states
    with _locked(root):
        for job_id in states:
            job = _find(root, job_id)
            if job is None:
                continue
            _advance(root, job)
            states[job_id] = JobState(
                _STATE_MAP.get(job["state"]),
                job["state"],
                job.get("exit_code", ""),
                job.get("elapsed", ""),
                _pending_reason(root, job),
            )
    ensure_runner(root)
    return states


# ---- queue files (the caller holds queue.lock) --------------------------------


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    for directory in (root / "queue", root / "done"):
        directory.mkdir(parents=True, exist_ok=True)
    with (root / "queue.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _new_id(root: Path) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    number = 1
    while _find(root, f"{stamp}-{number:03d}") is not None:
        number += 1
    return f"{stamp}-{number:03d}"


def _save(root: Path, job: Job) -> None:
    dump_toml(root / "queue" / f"{job['id']}.toml", job)


def _find(root: Path, job_id: str) -> Job | None:
    for directory in ("done", "queue"):
        path = root / directory / f"{job_id}.toml"
        if path.is_file():
            return load_toml(path)
    return None


def _active(root: Path) -> list[Job]:
    """Waiting and running jobs in the order of submission."""
    jobs = []
    for path in sorted((root / "queue").glob("*.toml")):
        if (root / "done" / path.name).is_file():  # stopped in the middle of _finish()
            path.unlink()
            continue
        try:
            jobs.append(load_toml(path))
        except tomllib.TOMLDecodeError as exc:  # one broken file must not stop the queue
            print(f"{now_iso()} set aside {path.name}: {exc}", flush=True)
            path.rename(path.with_suffix(".broken"))
    return jobs


def _finish(root: Path, job: Job, state: str, code: int | None = None) -> None:
    job.update(state=state, finished_at=now_iso())
    if code is not None:
        job["exit_code"] = str(code)
    elif state != "LOST" and "started_mono" in job:
        # Otherwise submit/exit.<id> has the start and end of the program.
        job["elapsed"] = format_duration(int(time.monotonic() - job["started_mono"]))
    dump_toml(root / "done" / f"{job['id']}.toml", job)
    (root / "queue" / f"{job['id']}.toml").unlink(missing_ok=True)
    (root / "queue" / f"{job['id']}.rc").unlink(missing_ok=True)


def _dependencies(spec: str) -> list[tuple[str, list[str]]]:
    matches = [_DEPENDENCY_ITEM.fullmatch(item) for item in spec.split(",") if item]
    return [(m[1], m[2][1:].split(":")) for m in matches if m]


def _dependency_state(root: Path, job: Job) -> str:
    """``met``, ``waiting``, or ``never`` when an earlier job ended the other way."""
    result = "met"
    for kind, ids in _dependencies(job["dependency"]):
        for other_id in ids:
            other = _find(root, other_id)
            state = other["state"] if other else "LOST"
            if kind == "after":
                met, ended = state != "PENDING", True
            else:
                ended = state not in ("PENDING", "RUNNING")
                met = ended and (
                    kind == "afterany" or (state == "COMPLETED") == (kind == "afterok")
                )
            if ended and not met and kind != "after":
                return "never"
            if not met:
                result = "waiting"
    return result


def _pending_reason(root: Path, job: Job) -> str:
    if job["state"] != "PENDING":
        return ""
    return "Resources" if _dependency_state(root, job) == "met" else "Dependency"


# ---- processes ----------------------------------------------------------------


def _boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _stat(pid: int) -> tuple[str, int, int] | None:
    """State letter, session id and start time of a live process (zombies are not)."""
    try:
        text = Path(f"/proc/{pid}/stat").read_bytes().decode(errors="replace")
    except OSError:
        return None
    fields = text.rpartition(")")[2].split()
    if len(fields) < 20 or fields[0] in "ZX":
        return None
    return fields[0], int(fields[3]), int(fields[19])


def _leader_alive(job: Job) -> bool:
    stat = _stat(job["pid"]) if job["pid"] else None
    return stat is not None and stat[2] == job["pid_start"] and job["boot"] == _boot_id()


def _members(job: Job) -> list[int]:
    """Live processes of the job, i.e. of its session."""
    if not job["pid"] or job["boot"] != _boot_id():
        return []
    leader = _stat(job["pid"])
    if leader is not None and leader[2] != job["pid_start"]:
        return []  # the pid belongs to another process now
    pids = [int(p.name) for p in Path("/proc").iterdir() if p.name.isdigit()]
    return [pid for pid in pids if (stat := _stat(pid)) is not None and stat[1] == job["pid"]]


def _signal(job: Job, sig: signal.Signals) -> None:
    for pid in _members(job):
        with suppress(ProcessLookupError):
            os.kill(pid, sig)


def _stop(root: Path, job: Job, state: str) -> None:
    """Ask the job to end; :func:`_advance` finishes it as *state* once it has."""
    if "stop" not in job:
        job.update(stop=state, stop_mono=time.monotonic())
        _save(root, job)
    _signal(job, signal.SIGTERM)


def _advance(root: Path, job: Job) -> None:
    """Finish a running job whose processes ended, and enforce walltime and cancel."""
    if job["state"] != "RUNNING":
        return
    if "stop" in job:
        if not _members(job):
            _finish(root, job, job["stop"])
        elif time.monotonic() - job["stop_mono"] > GRACE:
            _signal(job, signal.SIGKILL)
    elif not _leader_alive(job):
        _signal(job, signal.SIGKILL)  # what the script left in the background
        try:
            code = int((root / "queue" / f"{job['id']}.rc").read_text())
        except (OSError, ValueError):
            _finish(root, job, "LOST")
        else:
            _finish(root, job, "FAILED" if code else "COMPLETED", code)
    elif time.monotonic() - job["started_mono"] > job["walltime"]:
        _stop(root, job, "TIMEOUT")  # monotonic: time the machine slept does not count


# ---- runner -------------------------------------------------------------------


def _job_env(job_id: str) -> dict[str, str]:
    """A login environment (job.sh is ``bash -l``), not that of whoever started the runner."""
    keep = ("HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TZ")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    return {**env, "PATH": _SYSTEM_PATH, "RUNOPS_JOB_ID": job_id}


def _start(root: Path, job: Job) -> subprocess.Popen[bytes] | None:
    # Saved as running before the start: a runner killed in between must not start it twice.
    job.update(state="RUNNING", pid=0, pid_start=0, boot=_boot_id(), started_at=now_iso())
    job["started_mono"] = time.monotonic()
    _save(root, job)
    rc = root / "queue" / f"{job['id']}.rc"
    try:
        proc = subprocess.Popen(
            ["/bin/bash", "-c", _WRAPPER, "runops-local", job["script"], str(rc)],
            cwd=job["workdir"],
            env=_job_env(job["id"]),
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        print(f"{now_iso()} {job['id']}: {exc}", flush=True)
        _finish(root, job, "FAILED")
        return None
    stat = _stat(proc.pid)
    job.update(pid=proc.pid, pid_start=stat[2] if stat else 0)
    _save(root, job)
    return proc


def step(root: Path) -> list[subprocess.Popen[bytes]]:
    """One look at the queue: settle running jobs, then start what fits, in order."""
    jobs = _active(root)
    for job in jobs:
        _advance(root, job)
    used = sum(job["cores"] for job in jobs if job["state"] == "RUNNING")
    started = []
    for job in jobs:
        if job["state"] != "PENDING":
            continue
        dependency = _dependency_state(root, job)
        if dependency == "never":
            _finish(root, job, "CANCELLED")
        if dependency != "met":
            continue
        if used + job["cores"] > job["limit"]:
            break  # later, smaller jobs wait too, so a large job gets its turn
        proc = _start(root, job)
        if proc is not None:
            used += job["cores"]
            started.append(proc)
    return started


def _try_lock(handle: IO[str], wait: float = 0.0) -> bool:
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)


def ensure_runner(root: Path) -> None:
    """Start a runner if jobs are left and none is alive.

    A runner decides to exit under ``queue.lock``, with the queue empty, and lets go of
    ``runner.lock`` there; so a job added since is seen either by it or by this probe.
    """
    if not any((root / "queue").glob("*.toml")):
        return
    with (root / "runner.lock").open("a") as probe:
        if not _try_lock(probe):
            return
    with (root / "runner.log").open("a") as log:
        subprocess.Popen(
            [sys.executable, "-m", "runops.local", str(root.resolve())],
            cwd="/",
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )


def run(root: Path) -> None:
    """The runner: work until the queue is empty."""
    with (root / "runner.lock").open("a") as lock, (root / "awake.lock").open("a") as awake:
        # Waits a moment: an ensure_runner() probe may hold the lock just now.
        if not _try_lock(lock, wait=2.0):
            return
        fcntl.flock(awake, fcntl.LOCK_EX)
        keep_wsl_awake(root)
        for path in (root / "done").glob("*.toml"):
            if time.time() - path.stat().st_mtime > KEEP_DAYS * 86400:
                path.unlink()
        children: list[subprocess.Popen[bytes]] = []
        while True:
            children = [child for child in children if child.poll() is None]
            with _locked(root):
                children += step(root)
                if not any((root / "queue").glob("*.toml")):
                    fcntl.flock(lock, fcntl.LOCK_UN)
                    return
            time.sleep(TICK)


# ---- WSL ----------------------------------------------------------------------


def wsl_awake_command(root: Path) -> list[str] | None:
    """The command that keeps this WSL distribution running while a runner lives.

    WSL stops a distribution without an open session, whatever still runs in it. So a
    hidden ``wsl.exe`` holds one: it waits for ``awake.lock``, which the runner keeps
    until it ends. Started through Windows, it does not close with the terminal.
    """
    distribution = os.environ.get("WSL_DISTRO_NAME", "")
    if not distribution:
        return None
    lock = str(root.resolve() / "awake.lock")
    arguments = ["-d", distribution, "-u", getpass.getuser()]
    arguments += ["--exec", "flock", "--shared", lock, "true"]
    if any(re.search(r"[\s'\"]", argument) for argument in arguments):
        raise RunError(f"cannot keep WSL awake: space or quote in {arguments}")
    quoted = ",".join(f"'{argument}'" for argument in arguments)
    powershell = shutil.which("powershell.exe") or (
        "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    script = f"Start-Process -WindowStyle Hidden wsl.exe -ArgumentList {quoted}"
    return [powershell, "-NoProfile", "-NonInteractive", "-Command", script]


def keep_wsl_awake(root: Path) -> None:
    """Best effort: jobs run without it, but WSL may stop them with the last terminal."""
    try:
        command = wsl_awake_command(root)
        if command is not None:
            subprocess.run(command, stdin=subprocess.DEVNULL, timeout=60, check=True)
    except (OSError, subprocess.SubprocessError, RunError) as exc:
        print(f"{now_iso()} WSL may stop when its last terminal closes: {exc}", flush=True)


if __name__ == "__main__":
    run(Path(sys.argv[1]))
