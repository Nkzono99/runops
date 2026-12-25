"""The local scheduler, with real (tiny) processes in a queue under tmp_path."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from runops import local
from runops.config import LauncherConfig, SimulatorConfig, SiteConfig, load_config
from runops.errors import RunError, UsageError
from runops.jobgen import local_task_layout, render_job_script
from runops.manifest import Manifest, RunState
from runops.util import dump_toml, load_toml
from tests.conftest import CASE_TOML


@pytest.fixture(autouse=True)
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "queue-root"
    monkeypatch.setenv("RUNOPS_LOCAL_DIR", str(root))
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    return root


@pytest.fixture
def no_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test calls local.step() itself instead of a runner process."""
    monkeypatch.setattr(local, "ensure_runner", lambda root: None)


def _submit(tmp_path: Path, body: str, **options: object) -> str:
    script = tmp_path / f"job{len(list(tmp_path.glob('job*.sh')))}.sh"
    script.write_text(f"#!/bin/bash\n{body}\n")
    script.chmod(0o755)
    values: dict = {"cores": 1, "limit": 2, "walltime": 60, **options}
    return local.submit(script, tmp_path, **values)[0]


def _state(job_id: str) -> str:
    state = local.query_many([job_id])[job_id]
    assert state is not None
    return state.slurm_state


def _wait(check: Callable[[], object], seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def _alive(pid_file: Path) -> bool:
    return local._stat(int(pid_file.read_text())) is not None


def _local_project(root: Path, command: str) -> None:
    config = load_toml(root / "runops.toml")
    config["site"].update(scheduler="local", local_cores=4)
    config["launchers"] = {"none": {"kind": "none"}}
    config["defaults"]["launcher"] = "none"
    config["simulators"]["generic"]["command"] = command
    dump_toml(root / "runops.toml", config)
    (root / "cases/demo/case.toml").write_text(CASE_TOML.replace("ntasks = 4", "threads = 2"))


def _manifest(project: Path, run_id: str) -> Manifest:
    return Manifest.load(next((project / "runs").glob(f"*/{run_id}*")))


def test_runs_go_through_a_real_runner(project_dir: Path, root: Path, cli) -> None:
    _local_project(project_dir, "bash -c 'echo threads=$OMP_NUM_THREADS; echo bad >&2; exit 3'")
    run_id = cli("new", "demo", "--why", "local").run_ids()[0]
    res = cli("submit", run_id, "-y")
    assert res.code == 0, res.err
    assert _manifest(project_dir, run_id).scheduler == "local"

    def ended() -> bool:
        assert cli("sync").code == 0
        return _manifest(project_dir, run_id).status == RunState.FAILED

    _wait(ended)
    manifest = _manifest(project_dir, run_id)
    attempt = manifest.job["attempts"][0]
    assert (attempt["local_state"], attempt["exit_code"], attempt["host"]) == (
        "FAILED",
        3,
        local.host(),
    )
    assert attempt["elapsed"]
    assert "threads=2" in cli("log", run_id).out
    assert "bad" in cli("log", run_id, "--err").out
    assert json.loads(cli("status", run_id, "--json").out)[0]["local_state"] == "FAILED"
    # The runner leaves once the queue is empty.
    with (root / "runner.lock").open("a") as lock:
        _wait(lambda: local._try_lock(lock))
    assert not list((root / "queue").iterdir())


def test_jobs_wait_for_cores_in_order(tmp_path: Path, root: Path, no_runner: None) -> None:
    gate = tmp_path / "gate"
    body = f"while [ ! -e {gate} ]; do sleep 0.05; done"
    first = _submit(tmp_path, body)
    large = _submit(tmp_path, "true", cores=2)
    small = _submit(tmp_path, "true")
    children = local.step(root)
    assert [_state(job) for job in (first, large, small)] == ["RUNNING", "PENDING", "PENDING"]
    waiting = local.query_many([large])[large]
    assert waiting is not None and waiting.reason == "Resources"
    gate.touch()
    children[0].wait(20)
    children = local.step(root)
    assert [_state(job) for job in (first, large, small)][::2] == ["COMPLETED", "PENDING"]
    children[0].wait(20)
    local.step(root)[0].wait(20)
    assert _state(small) == "COMPLETED"
    with pytest.raises(RunError, match="needs 3 cores"):
        _submit(tmp_path, "true", cores=3)


def test_dependencies(tmp_path: Path, root: Path, no_runner: None) -> None:
    bad = _submit(tmp_path, "exit 1")
    after_ok = _submit(tmp_path, "true", dependency=f"afterok:{bad}")
    after_bad = _submit(tmp_path, "true", dependency=f"afternotok:{bad},afterany:{bad}")
    chained = _submit(tmp_path, "true", dependency=f"after:{after_bad}")
    children = local.step(root)
    assert len(children) == 1
    waiting = local.query_many([after_ok])[after_ok]
    assert waiting is not None and waiting.reason == "Dependency"
    children[0].wait(20)
    children = local.step(root)
    assert _state(bad) == "FAILED" and _state(after_ok) == "CANCELLED"
    children += local.step(root)
    for child in children:
        child.wait(20)
    assert _state(after_bad) == _state(chained) == "COMPLETED"
    with pytest.raises(RunError, match="unknown local job"):
        _submit(tmp_path, "true", dependency="afterok:20200101-000000-001")
    for spec in ("afterok:12", "singleton", "afterok:20200101-000000-001 --x"):
        with pytest.raises(UsageError):
            local.check_dependency(spec)


@pytest.mark.parametrize("reason", ["TIMEOUT", "CANCELLED"])
def test_stop_reaches_every_process(
    tmp_path: Path, root: Path, no_runner: None, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Also one in its own process group, as mpirun makes them, that ignores SIGTERM."""
    pid_file = tmp_path / "pid"
    code = (
        "import os,signal,time;os.setpgid(0,0);signal.signal(signal.SIGTERM,signal.SIG_IGN);"
        f"open('{pid_file}.tmp','w').write(str(os.getpid()));"
        f"os.rename('{pid_file}.tmp','{pid_file}');time.sleep(60)"
    )
    body = f'{sys.executable} -S -c "{code}" & wait'
    job = _submit(tmp_path, body, walltime=0 if reason == "TIMEOUT" else 60)
    children = local.step(root)
    _wait(pid_file.exists)
    if reason == "TIMEOUT":
        assert _state(job) == "RUNNING"  # this look sends SIGTERM
    else:
        local.cancel(job)
    children[0].wait(20)
    assert _state(job) == "RUNNING" and _alive(pid_file)
    monkeypatch.setattr(local, "GRACE", 0.0)
    _state(job)
    _wait(lambda: not _alive(pid_file))
    assert _state(job) == reason
    with pytest.raises(RunError, match="already ended"):
        local.cancel(job)


def test_background_processes_end_with_the_job(tmp_path: Path, root: Path, no_runner: None) -> None:
    pid_file = tmp_path / "pid"
    job = _submit(tmp_path, f"sleep 60 & echo $! > {pid_file}")
    local.step(root)[0].wait(20)
    assert _state(job) == "COMPLETED"
    _wait(lambda: not _alive(pid_file))


def test_job_outlives_its_runner(tmp_path: Path, root: Path, no_runner: None) -> None:
    """Started by a process that is gone, the job still ends with its own exit code."""
    gate = tmp_path / "gate"
    job = _submit(tmp_path, f"while [ ! -e {gate} ]; do sleep 0.05; done; exit 7")
    code = f"from pathlib import Path; from runops import local; local.step(Path({str(root)!r}))"
    subprocess.run([sys.executable, "-c", code], check=True)
    assert _state(job) == "RUNNING"
    assert local.step(root) == []  # not started twice
    gate.touch()
    _wait(lambda: _state(job) != "RUNNING")
    state = local.query_many([job])[job]
    assert state is not None and (state.state, state.exit_code) == (RunState.FAILED, "7")


def test_reboot_loses_running_jobs_and_keeps_waiting_ones(
    tmp_path: Path, root: Path, no_runner: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = _submit(tmp_path, "sleep 60", cores=2)
    waiting = _submit(tmp_path, "true")
    child = local.step(root)[0]
    monkeypatch.setattr(local, "_boot_id", lambda: "after-reboot")
    children = local.step(root)
    assert _state(running) == "LOST"
    assert child.poll() is None  # the same pids now belong to others: not signalled
    children[0].wait(20)
    assert _state(waiting) == "COMPLETED"
    os.killpg(child.pid, 9)
    child.wait(20)


def test_a_broken_queue_file_is_set_aside(tmp_path: Path, root: Path, no_runner: None) -> None:
    job = _submit(tmp_path, "true")
    (root / "queue/00000000-000000-001.toml").write_text("not = = toml")
    local.step(root)[0].wait(20)
    assert _state(job) == "COMPLETED"
    assert (root / "queue/00000000-000000-001.broken").is_file()


def test_only_one_runner_works(tmp_path: Path, root: Path, no_runner: None) -> None:
    job = _submit(tmp_path, "true")
    with (root / "runner.lock").open("a") as lock:
        assert local._try_lock(lock)
        local.run(root)  # gives up: another runner is alive
        assert _state(job) == "PENDING"
    local.run(root)
    assert _state(job) == "COMPLETED"


def test_cancel_before_the_start(project_dir: Path, no_runner: None, cli) -> None:
    _local_project(project_dir, "true")
    run_id = cli("new", "demo", "--why", "local").run_ids()[0]
    assert cli("submit", run_id, "-y").code == 0
    assert cli("sync").code == 0
    assert "submitted (Resources)" in cli("status", run_id).out
    assert cli("cancel", run_id, "-y").code == 0
    manifest = _manifest(project_dir, run_id)
    assert manifest.status == RunState.CANCELLED
    assert manifest.job["last_local_state"] == "CANCELLED"
    assert _state(manifest.job_id) == "CANCELLED"


def test_another_machine_leaves_the_run_alone(
    project_dir: Path, root: Path, no_runner: None, monkeypatch: pytest.MonkeyPatch, cli
) -> None:
    """The project cloned elsewhere: no job here, no verdict, and no run on a login node."""
    _local_project(project_dir, "true")
    active, new = (cli("new", "demo", "--why", "local").run_ids()[0] for _ in range(2))
    assert cli("submit", active, "-y").code == 0
    monkeypatch.setenv("RUNOPS_LOCAL_DIR", str(root.parent / "elsewhere"))
    monkeypatch.setattr(local, "host", lambda: "another-machine")
    before = _manifest(project_dir, active).data
    res = cli("sync")
    assert res.code == 0 and "sync it there" in res.out
    assert _manifest(project_dir, active).data == before
    assert active not in cli("tidy").out
    monkeypatch.setattr("runops.ops.setup.hostname", lambda: "camphor31")
    res = cli("submit", new, "-y")
    assert res.code == 1 and "login node" in res.err
    assert _manifest(project_dir, new).status == RunState.CREATED


def test_layout_and_script(tmp_path: Path) -> None:
    assert local_task_layout({}) == (1, 1, 1)
    assert local_task_layout({"processes": 2, "threads": 4, "cores": 4}) == (2, 4, 8)
    assert local_task_layout({"ntasks": 3, "cpus_per_task": 2}) == (3, 2, 6)
    for job in ({"nodes": 2}, {"gpus": 1}, {"ntasks": 0}):
        with pytest.raises(UsageError):
            local_task_layout(job)

    def script(launcher: LauncherConfig) -> str:
        return render_job_script(
            run_dir=tmp_path,
            run_id="R1",
            job={"walltime": "1:00:00", "ntasks": 3},
            site=SiteConfig(scheduler="local"),
            sim=SimulatorConfig("test", "test"),
            launcher=launcher,
            program=["solver"],
        )

    text = script(LauncherConfig("mpirun", kind="mpirun", command="mpirun"))
    assert text.startswith("#!/bin/bash -l\n") and "SBATCH" not in text
    assert "mpirun -np 3 solver" in text
    with pytest.raises(UsageError, match="without Slurm"):
        script(LauncherConfig("srun"))


def test_init_and_doctor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    assert cli("init", "generic", "--site", "local", "--no-install", "--no-git").code == 0
    config = load_config(tmp_path)
    assert (config.site.scheduler, config.site.local_cores) == ("local", 6)
    assert config.launcher("").kind == "none"
    assert "up to 6 cores at a time of 12" in cli("doctor").out.replace("\n", " ")
    data = load_toml(tmp_path / "runops.toml")
    for key, value in (("resource_style", "rsc"), ("local_cores", -1), ("scheduler", "at")):
        dump_toml(tmp_path / "runops.toml", {**data, "site": {**data["site"], key: value}})
        with pytest.raises(UsageError):
            load_config(tmp_path)


def test_wsl_is_held_open_by_a_hidden_session(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert local.wsl_awake_command(root) is None
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    monkeypatch.setattr(local.getpass, "getuser", lambda: "me")
    command = local.wsl_awake_command(root)
    assert command is not None and command[0].endswith("powershell.exe")
    assert command[-1] == (
        "Start-Process -WindowStyle Hidden wsl.exe -ArgumentList '-d','Ubuntu','-u','me',"
        f"'--exec','flock','--shared','{root}/awake.lock','true'"
    )
    local.keep_wsl_awake(root)  # no powershell.exe here: noted, and the jobs still run
    assert "WSL may stop" in capsys.readouterr().out
    monkeypatch.setenv("WSL_DISTRO_NAME", "My Ubuntu")
    with pytest.raises(RunError, match="space"):
        local.wsl_awake_command(root)
