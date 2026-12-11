"""init presets, doctor, log, generic templates, case listing."""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from runops.ops.setup import init_project
from runops.project import Project
from runops.util import load_toml


def test_init_camphor_preset(tmp_path: Path, local_index: Path) -> None:
    from .conftest import index_entry

    index_entry(
        local_index, "emses", "mpiemses3d-tools>=4.29.0", "mpiemses3D", ships_executable=False
    )
    root = tmp_path / "p"
    init_project(root, ["emses", "mysim=mysim-pkg"], site="camphor", install=False)
    config = load_toml(root / "runops.toml")
    assert config["site"]["resource_style"] == "rsc"
    assert config["simulators"]["emses"]["package"] == "mpiemses3d-tools>=4.29.0"
    assert config["simulators"]["emses"]["modules"][0].startswith("hdf5/")
    assert config["simulators"]["mysim"]["package"] == "mysim-pkg"
    for name in ("LOG.md", "notes/README.md", ".gitignore", "AGENTS.md", "CLAUDE.md"):
        assert (root / name).is_file()
    # adapters come from the simulator packages; init copies none into the project
    assert not (root / "adapters").exists()


def _git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(key, "runops test")
    for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(key, "test@example.invalid")


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_init_starts_git_with_first_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_identity(monkeypatch)
    root = tmp_path / "p"
    report = init_project(root, ["generic"], install=False)
    assert report.git_started and not report.warnings

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
        ).stdout

    assert git("rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert git("log", "--format=%s").strip() == "runo init"
    tracked = git("ls-files").split()
    assert "runops.toml" in tracked and "LOG.md" in tracked and "AGENTS.md" in tracked
    assert git("status", "--porcelain") == ""
    (root / ".runops" / "snapshots").mkdir()
    (root / ".runops" / "snapshots" / "big.h5").write_text("x")
    (root / ".runops" / "last_run_id").write_text("R1\n")
    assert git("status", "--porcelain", "--untracked-files=all").split() == [
        "??",
        ".runops/last_run_id",
    ]


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_init_inside_a_repository_or_with_no_git_leaves_git_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git_identity(monkeypatch)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    inner = init_project(tmp_path / "inner", ["generic"], install=False)
    assert not inner.git_started and not (tmp_path / "inner" / ".git").exists()
    other = tmp_path.parent / f"{tmp_path.name}-nogit"
    report = init_project(other, ["generic"], install=False, git=False)
    assert not report.git_started and not (other / ".git").exists()


def test_init_refuses_existing(project_dir: Path, cli) -> None:  # type: ignore[no-untyped-def]
    res = cli("init", "generic", "--no-install")
    assert res.code == 2 and "already exists" in res.err


def test_doctor_reports_missing_adapter(project_dir: Path, cli) -> None:  # type: ignore[no-untyped-def]
    cfg = project_dir / "runops.toml"
    cfg.write_text(cfg.read_text() + '\n[simulators.ghost]\nadapter = "nosuch"\n')
    res = cli("doctor", "--json")
    assert res.code == 2
    checks = json.loads(res.out)
    assert any(c["level"] == "error" and "nosuch" in c["message"] for c in checks)


def test_log(project_dir: Path, cli, fake_slurm) -> None:  # type: ignore[no-untyped-def]
    (run_id,) = cli("new", "demo", "--submit").run_ids()
    assert cli("log", run_id).code == 2
    m = Project.open(project_dir).resolve_run(run_id)
    (m.run_dir / f"work/{fake_slurm.last_job}.out").write_text(
        "\n".join(f"line{i}" for i in range(100))
    )
    (m.run_dir / f"work/{fake_slurm.last_job}.err").write_text("boom\n")
    res = cli("log", run_id, "-n", "3")
    assert res.out.split() == ["line97", "line98", "line99"]
    assert "boom" in cli("log", run_id, "--err").out


def test_generic_template_error(project_dir: Path, cli) -> None:  # type: ignore[no-untyped-def]
    (project_dir / "cases/demo/input.txt").write_text("{{ missing_value }}\n")
    res = cli("new", "demo")
    assert res.code == 1 and "missing_value" in res.err
    assert not list((project_dir / "runs").rglob("manifest.toml"))
    assert not [p for p in (project_dir / "runs").rglob("*") if p.name.endswith(".staging")]


def test_case_list_and_copy(project_dir: Path, cli) -> None:  # type: ignore[no-untyped-def]
    assert cli("case", "new", "demo2", "--from", "demo").code == 0
    assert load_toml(project_dir / "cases/demo2/case.toml")["case"]["name"] == "demo2"
    rows = json.loads(cli("case", "list", "--json").out)
    assert [r["name"] for r in rows] == ["demo", "demo2"]
    assert cli("case", "new", "bad name", "-s", "generic").code == 2


def test_case_copy_takes_the_given_simulator(project_dir: Path, cli) -> None:  # type: ignore[no-untyped-def]
    cfg = project_dir / "runops.toml"
    cfg.write_text(
        cfg.read_text()
        + '\n[simulators.patched]\nadapter = "generic"\nresolver_mode = "local_executable"\n'
        'command = "./run.sh"\n'
    )
    (project_dir / "cases/demo/case.toml").write_text(
        "# kept comment\n" + (project_dir / "cases/demo/case.toml").read_text()
    )
    res = cli("case", "new", "demo_patched", "--from", "demo", "--simulator", "patched")
    assert res.code == 0, res.err
    text = (project_dir / "cases/demo_patched/case.toml").read_text()
    assert "# kept comment" in text
    case = load_toml(project_dir / "cases/demo_patched/case.toml")["case"]
    assert case["simulator"] == "patched" and case["name"] == "demo_patched"
    assert "simulator: patched (cases/demo uses generic)" in res.out
    assert load_toml(project_dir / "cases/demo/case.toml")["case"]["simulator"] == "generic"

    res = cli("case", "new", "demo_copy", "--from", "demo")
    assert res.code == 0 and "simulator: generic" in res.out

    res = cli("case", "new", "demo_bad", "--from", "demo", "--simulator", "nosuch")
    assert res.code == 2 and "nosuch" in res.err
    assert not (project_dir / "cases/demo_bad").exists()


def test_dest_must_stay_in_runs(project_dir: Path, cli) -> None:  # type: ignore[no-untyped-def]
    assert cli("new", "demo", "--dest", "/tmp").code == 2
    res = cli("new", "demo", "--dest", "topic/a", "--label", "x")
    assert res.code == 0
    (run_id,) = res.run_ids()
    assert (
        Project.open(project_dir).resolve_run(run_id).run_dir.parent == project_dir / "runs/topic/a"
    )


def test_version(cli) -> None:  # type: ignore[no-untyped-def]
    res = cli("--version")
    assert res.code == 0 and res.out.strip().startswith("2.")


def test_detect_site() -> None:
    from runops.ops.setup import detect_site

    for host in ("camphor31", "laurel32", "cinnamon1", "gardenia13", "Laurel5.kudpc.kyoto-u.ac.jp"):
        assert detect_site(host) == "kudpc", host
    for host in ("xb0092", "mylaptop", "login1"):
        assert detect_site(host) == "standard", host


def test_init_guesses_site_from_hostname(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("runops.ops.setup.hostname", lambda: "laurel32")
    monkeypatch.chdir(tmp_path)
    res = cli("init", "--no-install")
    assert res.code == 0, res.err
    assert "site: kudpc (guessed from host laurel32" in res.out
    config = load_toml(tmp_path / "runops.toml")
    assert config["site"]["resource_style"] == "rsc"
    assert config["site"]["name"] == "kudpc"


def test_init_explicit_site_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("runops.ops.setup.hostname", lambda: "laurel32")
    monkeypatch.chdir(tmp_path)
    res = cli("init", "--site", "standard", "--no-install")
    assert "guessed" not in res.out
    assert load_toml(tmp_path / "runops.toml")["site"]["resource_style"] == "standard"
    assert cli("init", "--site", "nowhere", "--no-install").code == 2


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_init_interactive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("runops.ops.setup.hostname", lambda: "camphor31")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin", _Tty("\nemses, generic\n"))  # Enter keeps the guess
    res = cli("init", "--no-install")
    assert res.code == 0, res.err
    assert "guessed from host camphor31" in res.out
    config = load_toml(tmp_path / "runops.toml")
    assert config["site"]["resource_style"] == "rsc"
    assert sorted(config["simulators"]) == ["emses", "generic"]
    assert config["simulators"]["emses"]["modules"][0].startswith("hdf5/")


def test_init_not_interactive_with_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin", _Tty(""))
    res = cli("init", "-y", "--no-install")
    assert res.code == 0, res.err
    assert load_toml(tmp_path / "runops.toml")["simulators"] == {}


def test_init_interactive_reasks_unknown_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin", _Tty("nowhere\ncamphor\n\n"))
    res = cli("init", "--no-install")
    assert res.code == 0, res.err
    assert "unknown site preset 'nowhere'" in res.err
    assert load_toml(tmp_path / "runops.toml")["site"]["name"] == "kudpc"


def test_usage_error_exit_code(cli) -> None:  # type: ignore[no-untyped-def]
    res = cli("list", "--no-such-option")
    assert res.code == 2
    assert "no-such-option" in res.err


def test_cli_does_not_import_click_directly() -> None:
    source = (Path(__file__).parents[1] / "src/runops/cli.py").read_text()
    assert "import click" not in source  # newer typer vendors click


def test_init_install_prompt_defaults_to_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli
) -> None:  # type: ignore[no-untyped-def]
    calls: list[bool] = []

    def fake_install(project, *, upgrade):  # type: ignore[no-untyped-def]
        calls.append(upgrade)
        return ["MPIEMSES3D"], []

    monkeypatch.setattr("runops.ops.setup.install_packages", fake_install)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.stdin", _Tty("\nemses\n\n")
    )  # site: Enter, sims: emses, install: Enter
    res = cli("init")
    assert res.code == 0, res.err
    assert "may build simulator binaries" in res.out
    assert "[Y/n]" in res.out
    assert calls == [False]
    assert "installed MPIEMSES3D" in res.out


def test_init_install_declined_keeps_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(
        "runops.ops.setup.install_packages",
        lambda project, *, upgrade: (_ for _ in ()).throw(AssertionError("must not install")),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin", _Tty("\nemses\nn\n"))
    res = cli("init")
    assert res.code == 0, res.err
    assert "runo update" in res.out
    assert "emses" in load_toml(tmp_path / "runops.toml")["simulators"]


def test_init_install_needs_yes_off_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    res = cli("init", "emses")
    assert res.code == 2 and "--yes" in res.err
    assert not (tmp_path / "runops.toml").exists()


def test_init_finishes_when_install_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli, local_index: Path
) -> None:  # type: ignore[no-untyped-def]
    from runops.errors import RunError

    from .conftest import index_entry

    index_entry(local_index, "beach", "beach-bem>=4.6.1", "beach")

    def failing_install(project, *, upgrade):  # type: ignore[no-untyped-def]
        raise RunError("package install failed:\nerror: fpm not found")

    monkeypatch.setattr("runops.ops.setup.install_packages", failing_install)
    monkeypatch.chdir(tmp_path)
    res = cli("init", "beach", "-y")
    assert res.code == 0, res.err
    assert "fpm not found" in res.err
    assert "runo update" in res.err
    for name in (
        "runops.toml",
        "AGENTS.md",
        "CLAUDE.md",
        ".agents/skills/runops-maintain/SKILL.md",
    ):
        assert (tmp_path / name).exists(), name
    assert (
        load_toml(tmp_path / "runops.toml")["simulators"]["beach"]["package"] == "beach-bem>=4.6.1"
    )
    assert "BEACH from the simulator index (tested)" in res.out
    assert not (tmp_path / "adapters").exists()  # `runo update` installs the adapter's package


def test_tables_off_a_terminal_keep_whole_cells(
    project_dir: Path, cli, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    label = "a_rather_long_label_that_fills_the_column"
    why = "why text long enough to push the table past 80 columns"
    (run_id,) = cli("new", "demo", "--label", label, "--why", why).run_ids()
    monkeypatch.delenv("COLUMNS")
    out = cli("list").out
    assert run_id in out and label in out and "demo" in out and why in out
    assert "…" not in out
    lines = out.splitlines()
    assert all(line == line.rstrip() for line in lines)  # no padding to a huge width
    assert max(len(line) for line in lines) < 400
    # A width the caller asked for still applies (as in a terminal).
    monkeypatch.setenv("COLUMNS", "60")
    assert run_id not in cli("list").out


SIM_ADAPTER = """
class Adapter:
    name = "{name}"

    def render_inputs(self, params, run_dir):
        return []

    def build_command(self, runtime, run_dir):
        return ["{name}"]

    def detect_status(self, run_dir):
        return "unknown"

    def pip_packages(self):
        return {packages!r}
"""


EMSES_GIT = "MPIEMSES3D @ git+https://github.com/CS12-Laboratory/MPIEMSES3D.git"


class FakePip:
    """Stands in for `uv venv` / `pip install`: records specs and writes dist-info."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.installs: list[list[str]] = []

    @property
    def site(self) -> Path:
        return self.root / ".venv/lib/python3.99/site-packages"

    def __call__(self, cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        from runops.runtime import requirement_name

        from .test_adapters import write_dist

        if "venv" in cmd:
            (self.root / ".venv/bin").mkdir(parents=True)
            (self.root / ".venv/bin/python").write_text("")
            self.site.mkdir(parents=True)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        args = cmd[cmd.index("install") + 1 :]
        specs = [
            a for i, a in enumerate(args) if not a.startswith("--") and args[i - 1] != "--python"
        ]
        self.installs.append([*(["--upgrade"] if "--upgrade" in args else []), *specs])
        for spec in specs:
            name = requirement_name(spec)
            info = self.site / f"{name.replace('-', '_')}-1.0.dist-info"
            info.mkdir(exist_ok=True)
            (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n")
            if name in ("mpiemses3d", "mpiemses3d-tools"):  # either package brings the adapter
                packages = [EMSES_GIT, "emout"]
                write_dist(self.site, "emses", SIM_ADAPTER.format(name="emses", packages=packages))
            if name == "beach-bem":
                packages = ["beach-bem"]
                write_dist(self.site, "beach", SIM_ADAPTER.format(name="beach", packages=packages))
        return subprocess.CompletedProcess(cmd, 0, "", "")


def test_emses_install_brings_the_adapters_other_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli, local_index: Path
) -> None:  # type: ignore[no-untyped-def]
    from runops.ops.setup import update_project

    from .conftest import index_entry

    package = "mpiemses3d-tools>=4.29.0"
    index_entry(
        local_index, "emses", package, "mpiemses3D", ships_executable=False, access="private"
    )
    root = tmp_path / "emses-proj"
    pip = FakePip(root)
    monkeypatch.setattr("runops.ops.setup.subprocess.run", pip)
    report = init_project(root, ["emses"], install=True, git=False)
    sim = load_toml(root / "runops.toml")["simulators"]["emses"]
    # the index names the adapter package; mpiemses3D is built, not installed by it
    assert (sim["package"], sim["executable"], sim["resolver_mode"]) == (
        package,
        "mpiemses3D",
        "local_executable",
    )
    assert any("does not install mpiemses3D" in w for w in report.warnings)
    assert report.index == ["emses: EMSES from the simulator index (tested, source private)"]
    # the adapter also wants emout; the simulator it lists by URL is what package replaces
    assert pip.installs == [[package], ["emout"]]
    assert report.installed == [package, "emout"]
    assert (pip.site / "emout-1.0.dist-info").is_dir()

    # An existing project (runops.toml unchanged) without emout gets it on update,
    # and doctor names what is missing.
    for info in pip.site.glob("emout-*.dist-info"):
        shutil.rmtree(info)
    monkeypatch.chdir(root)
    assert "not installed in .venv: emout; run `runo update`" in cli("doctor").out
    pip.installs.clear()
    installed, _ = update_project(Project.open(root))
    assert pip.installs == [["--upgrade", package, "emout"]]
    assert installed == [package, "emout"]
    assert "not installed in .venv" not in cli("doctor").out

    # With emout present, an update upgrades the simulator package only.
    pip.installs.clear()
    update_project(Project.open(root))
    assert pip.installs == [["--upgrade", package]]


def test_beach_install_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local_index: Path
) -> None:
    from .conftest import index_entry

    index_entry(local_index, "beach", "beach-bem>=4.6.1", "beach")
    root = tmp_path / "beach-proj"
    pip = FakePip(root)
    monkeypatch.setattr("runops.ops.setup.subprocess.run", pip)
    report = init_project(root, ["beach"], install=True, git=False)
    sim = load_toml(root / "runops.toml")["simulators"]["beach"]
    assert (sim["resolver_mode"], sim["executable"]) == ("package", "beach")
    assert pip.installs == [["beach-bem>=4.6.1"]]
    assert report.installed == ["beach-bem>=4.6.1"]
    assert report.warnings == []


def test_init_takes_the_executable_from_the_index(
    tmp_path: Path, local_index: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 2026-12-10: `runo init drift=...` wrote executable = "drift", the Python CLI, not drift-sim
    from .conftest import index_entry

    drift = "drift-simulator @ git+https://github.com/Nkzono99/DRIFT@v0.2.0"
    index_entry(
        local_index, "drift", drift, "drift-sim", ships_executable=False, level="experimental"
    )
    for args, mode in (
        (["drift"], "local_executable"),
        ([f"drift={drift}"], "local_executable"),
        # another distribution than the index names: the index cannot say what it installs
        (["drift=my-drift-fork"], "package"),
    ):
        root = tmp_path / f"p{len(list(tmp_path.iterdir()))}"
        report = init_project(root, args, install=False, git=False)
        sim = load_toml(root / "runops.toml")["simulators"]["drift"]
        assert sim["executable"] == "drift-sim"
        assert sim["resolver_mode"] == mode
        assert report.index == ["drift: DRIFT from the simulator index (experimental)"]

    root = tmp_path / "unknown"
    report = init_project(root, ["mysim"], install=False, git=False)
    sim = load_toml(root / "runops.toml")["simulators"]["mysim"]
    assert (sim["executable"], sim.get("package")) == ("mysim", None)
    assert any("not in the simulator index" in w for w in report.warnings)
    assert report.index == []

    # an index that cannot be read is a warning, not a failure
    monkeypatch.setenv("RUNOPS_INDEX", "http://127.0.0.1:9/index")
    root = tmp_path / "offline"
    report = init_project(root, ["drift"], install=False, git=False)
    assert load_toml(root / "runops.toml")["simulators"]["drift"]["executable"] == "drift"
    assert any("could not read the simulator index" in w for w in report.warnings)


def test_help_groups_everyday_commands_before_maintenance(cli) -> None:  # type: ignore[no-untyped-def]
    # CI colours the help (rich honours GITHUB_ACTIONS), so compare the text without styling.
    out = re.sub(r"\x1b\[[0-9;]*m", "", cli("--help").out)
    panels = ["Create and submit", "Monitor", "Organize", "Project maintenance"]
    positions = [out.index(p) for p in panels]
    assert positions == sorted(positions)
    maintenance = out[positions[-1] :]
    for name in ("init", "doctor", "update", "build"):
        assert f" {name} " in maintenance
    assert " submit " in out[positions[0] : positions[1]]
    assert "summarize" not in out and "migrate-v1" not in out


def test_agents_md_lists_only_the_commands_of_most_sessions(project_dir: Path) -> None:
    agents = (project_dir / "AGENTS.md").read_text()
    commands = agents[agents.index("## Commands") : agents.index("## How to work here")]
    for everyday in (
        "`runo context",
        "`runo new CASE",
        "`runo submit RUN...",
        "`runo sync`",
        "`runo note RUN",
    ):
        assert everyday in commands
    # everything else is in `runo --help` and the reference skill, which the block points to
    assert "runops-reference" in commands and "runo --help" in commands
    for elsewhere in ("runo doctor", "runo build", "runo tidy", "runo restore", "runo pin"):
        assert elsewhere not in commands
    assert len(commands.splitlines()) <= 16
    assert "## Skills" not in agents
