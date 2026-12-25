"""``init``, ``doctor``, ``update`` (SPEC §7.3, §8.2, §10)."""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomli_w

from runops import local
from runops.adapters.base import exe_str
from runops.config import CONFIG_FILE, SCHEMA_VERSION, SimulatorConfig, load_config
from runops.errors import V1_MIGRATION, RunError, RunopsError, UsageError
from runops.harness import write_harness
from runops.ops.common import sim_context
from runops.ops.skills import (
    adapter_sources,
    broken_skill_links,
    deploy,
    read_lock,
    runops_source,
)
from runops.project import Project
from runops.runtime import (
    companion_specs,
    package_specs,
    requirement_name,
    resolve_runtime,
    venv_version,
)
from runops.simindex import INDEX_PAGE, IndexEntry, lookup

SITE_PRESETS: dict[str, dict[str, Any]] = {
    "kudpc": {
        "site": {
            "name": "kudpc",
            "resource_style": "rsc",
            "modules": ["intel/2023.2", "intelmpi/2023.2"],
            "stdout": "stdout.%J.log",
            "stderr": "stderr.%J.log",
        },
        "launcher": {"kind": "srun", "use_slurm_ntasks": True},
        "simulator_modules": {
            "emses": ["hdf5/1.12.2_intel-2023.2-impi", "fftw/3.3.10_intel-2022.3-impi"],
        },
    },
    "grand": {
        "site": {
            "name": "grand",
            "scheduler": "pbs",
            "resource_style": "standard",
            "purge_modules": True,
        },
        "launcher": {"kind": "mpiexec"},
    },
    "local": {
        "site": {"name": "local", "scheduler": "local", "resource_style": "standard"},
        "launcher": {"kind": "none"},
    },
    "standard": {
        "site": {"name": "", "resource_style": "standard"},
        "launcher": {"kind": "srun", "use_slurm_ntasks": True},
    },
}
SITE_ALIASES = {"camphor": "kudpc"}
# Login nodes of Kyoto University's supercomputer systems (A, B, C, G).
KUDPC_HOST_PREFIXES = ("camphor", "laurel", "cinnamon", "gardenia")


def hostname() -> str:
    return socket.gethostname()


def detect_site(host: str | None = None) -> str:
    """Site preset suggested by the host name."""
    name = (hostname() if host is None else host).lower()
    if re.fullmatch(r"grand[1-5]?", name.split(".", 1)[0]):
        return "grand"
    return "kudpc" if name.startswith(KUDPC_HOST_PREFIXES) else "standard"


def resolve_site(site: str) -> tuple[str, bool]:
    """Return (preset, detected) for a ``--site`` value; empty means detect."""
    if not site:
        return detect_site(), True
    preset = SITE_ALIASES.get(site, site)
    if preset not in SITE_PRESETS:
        known = ", ".join([*SITE_PRESETS, *SITE_ALIASES])
        raise UsageError(f"unknown site preset {site!r}; known: {known}")
    return preset, False


GITIGNORE = """\
.venv/
.runops/*
!.runops/last_run_id
!.runops/skills.lock
**/logs/
__pycache__/
runs/**/work/
analysis/**/work/
CLAUDE.local.md
.claude/settings.local.json
"""

LOG_TEMPLATE = """\
# Log

Append dated entries: what was concluded across runs and what to do next.
Run-specific observations go to `runo note RUN "..."`.
"""

NOTES_README = """\
# notes

Keep one Markdown file per topic. Before reusing a result, open the relevant note
and check its scope. When an analysis clarifies a definition, method or pitfall,
update that topic with the finding, the conditions where it applies and a link
to the supporting report or data. Resolve local paths from the note itself.

For machine-readable sources, a topic note can start with Open Knowledge Format
(OKF) frontmatter. For example, a note about a time average might start like this
(use the paths to your own analysis):

```yaml
---
type: Metric
title: Steady-state mean temperature
sources:
  - resource: ../analysis/steady-state/README.md
  - resource: ../analysis/steady-state/out/means.csv
---
```

In the body, give the averaging window and weighting that make two runs comparable.
"""


@dataclass
class InitReport:
    root: Path
    site: str = ""
    site_detected: bool = False
    install_failed: bool = False
    git_started: bool = False
    created: list[str] = field(default_factory=list)
    installed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    index: list[str] = field(default_factory=list)  # what the simulator index said, per simulator


def parse_sim_arg(arg: str) -> tuple[str, str]:
    """``emses`` or ``name=package-spec``."""
    name, sep, spec = arg.partition("=")
    name = name.strip()
    if not name:
        raise UsageError(f"invalid simulator argument {arg!r}")
    return name, spec.strip() if sep else ""


def init_project(
    root: Path,
    sims: list[str],
    *,
    site: str = "",
    name: str = "",
    install: bool = True,
    git: bool = True,
) -> InitReport:
    root = root.resolve()
    if (root / CONFIG_FILE).exists():
        raise UsageError(f"{root / CONFIG_FILE} already exists")
    if (root / "simulators.toml").exists():
        raise UsageError(f"{root} is a runops v1 project; {V1_MIGRATION}")
    site_key, detected = resolve_site(site)
    preset = SITE_PRESETS[site_key]
    report = InitReport(root, site=site_key, site_detected=detected)
    simulators: dict[str, Any] = {}
    for arg in sims:
        sim_name, spec = parse_sim_arg(arg)
        entry: dict[str, Any] = {"adapter": sim_name}
        if sim_name == "generic":
            entry.update({"resolver_mode": "local_executable", "command": "./run.sh"})
        else:
            entry.update(_from_index(sim_name, spec, report))
            modules = preset.get("simulator_modules", {}).get(sim_name)
            if modules:
                entry["modules"] = list(modules)
        simulators[sim_name] = entry
    launcher_name = preset["launcher"]["kind"]
    config: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "project": {"name": name or root.name},
        "site": {k: v for k, v in preset["site"].items() if v != ""},
        "simulators": simulators,
        "launchers": {launcher_name: dict(preset["launcher"])},
        "defaults": {
            "launcher": launcher_name,
            "scratch_ttl_days": 7,
            "list_since_days": 30,
            "tidy_failed_days": 30,
            "tidy_archive_days": 90,
            "label_max_length": 48,
        },
    }
    if config["site"].get("scheduler") == "local":
        config["site"]["local_cores"] = local.default_cores()
    root.mkdir(parents=True, exist_ok=True)
    (root / CONFIG_FILE).write_text(tomli_w.dumps(config), encoding="utf-8")
    report.created.append(CONFIG_FILE)
    for directory in ("cases", "runs", "notes", ".runops"):
        (root / directory).mkdir(exist_ok=True)
    for rel, text in (
        ("LOG.md", LOG_TEMPLATE),
        ("notes/README.md", NOTES_README),
    ):
        path = root / rel
        if not path.exists():
            path.write_text(text, encoding="utf-8")
            report.created.append(rel)
    gitignore = root / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(GITIGNORE, encoding="utf-8")
        report.created.append(".gitignore")

    project = Project(load_config(root))
    if install:
        # A failed install must not leave a half-made project: runops.toml is
        # already written, so finish the agent files and let `runo update` retry.
        try:
            report.installed, warnings = install_packages(project, upgrade=False)
            report.warnings += warnings
        except RunopsError as exc:
            report.install_failed = True
            report.warnings.append(f"package install failed: {exc}")
    report.warnings += refresh_agent_files(project)
    report.created += ["AGENTS.md", "CLAUDE.md", ".agents/skills/", ".claude/skills/"]
    if git:
        report.git_started, git_warnings = start_git(root)
        report.warnings += git_warnings
    return report


def _from_index(name: str, spec: str, report: InitReport) -> dict[str, Any]:
    """The package, executable and resolver mode of simulator *name*, from the index.

    *spec* (``name=spec``) replaces the index's package. The index says whether its
    package installs the executable; when it does not (the adapter alone, the simulator
    built from source), the entry is a ``local_executable`` to point at that build.
    """
    found, problem = lookup(name)
    if problem:
        report.warnings.append(
            f"{name}: could not read the simulator index ({problem}); "
            f"give its package as {name}=SPEC if it has one"
        )
    elif found is None and not spec:
        report.warnings.append(
            f"{name}: not in the simulator index ({INDEX_PAGE}); give its package as "
            f"{name}=SPEC, or put an adapter in adapters/{name}.py"
        )
    package = spec or (found.package if found else "")
    entry: dict[str, Any] = {"resolver_mode": "package"}
    if package:
        entry["package"] = package
    entry["executable"] = (found.executable if found else "") or name
    if found is None:
        return entry
    report.index.append(_index_line(found))
    same_package = not spec or (
        bool(requirement_name(spec)) and requirement_name(spec) == requirement_name(found.package)
    )
    if same_package and not found.ships_executable:
        entry["resolver_mode"] = "local_executable"
        report.warnings.append(
            f"{name}: {package} does not install {entry['executable']}; build it and set "
            f"[simulators.{name}].executable to its path, or use resolver_mode = "
            f'"local_source" ({found.docs or INDEX_PAGE})'
        )
    return entry


def _index_line(found: IndexEntry) -> str:
    level = found.level or "level not given"
    access = "" if found.access in ("", "public") else f", source {found.access}"
    return f"{found.name}: {found.title} from the simulator index ({level}{access})"


def start_git(root: Path) -> tuple[bool, list[str]]:
    """Make ``root`` a git repository with a first commit, unless it already is in one.

    Returns whether a repository was started, and warnings. A missing ``git`` or a
    failed commit (no user identity, a hook) leaves the project usable without git.
    """
    exe = shutil.which("git")
    if exe is None:
        return False, ["git not found; the project is not under git (run `git init` later)"]

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [exe, "-C", str(root), *args], capture_output=True, text=True, check=False
        )

    inside = run("rev-parse", "--is-inside-work-tree")
    if inside.returncode == 0 and inside.stdout.strip() == "true":
        return False, []
    for args in (("init", "-q"), ("symbolic-ref", "HEAD", "refs/heads/main"), ("add", "-A")):
        res = run(*args)
        if res.returncode != 0:
            return False, [f"git {args[0]} failed: {res.stderr.strip()}"]
    res = run("commit", "-q", "-m", "runo init")
    if res.returncode != 0:
        detail = res.stderr.strip().splitlines()[-1:] or ["unknown error"]
        return True, [f"git repository started, but the first commit failed: {detail[0]}"]
    return True, []


def _pending_specs(project: Project, warnings: list[str]) -> list[str]:
    """Specs to install: each simulator's ``package`` (else the adapter's ``pip_packages()``),
    plus the adapter's other packages that ``.venv`` lacks (see ``companion_specs``)."""
    specs: list[str] = []
    for sim in project.config.simulators.values():
        if sim.package:
            specs.append(sim.package)
            try:
                ctx = sim_context(project, sim.name)
            except RunopsError:
                continue  # e.g. before the package that brings the adapter is installed
            # Companions are only added when missing, so an upgrade never replaces them.
            specs += [
                s
                for s in companion_specs(sim, ctx.adapter)
                if not venv_version(project, requirement_name(s))
            ]
            continue
        try:
            ctx = sim_context(project, sim.name)
        except RunopsError:
            if sim.adapter != "generic":
                warnings.append(
                    f"simulator {sim.name!r}: no package spec and adapter {sim.adapter!r} "
                    "not found; set [simulators.{0}].package or add adapters/{1}.py".format(
                        sim.name, sim.adapter
                    )
                )
            continue
        specs += package_specs(sim, ctx.adapter)
    return list(dict.fromkeys(specs))


def ensure_venv(project: Project) -> Path:
    python = project.venv_dir / "bin" / "python"
    if python.exists():
        return python
    uv = shutil.which("uv")
    cmd = (
        [uv, "venv", str(project.venv_dir)]
        if uv
        else [sys.executable, "-m", "venv", str(project.venv_dir)]
    )
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RunError(f"creating .venv failed: {result.stderr.strip()}")
    return python


def install_packages(project: Project, *, upgrade: bool) -> tuple[list[str], list[str]]:
    warnings: list[str] = []
    specs = _pending_specs(project, warnings)
    if not specs:
        return [], warnings
    python = ensure_venv(project)
    _pip_install(python, specs, upgrade=upgrade)
    # The packages just installed may bring the adapter (a new project), and with it
    # companion packages such as an analysis library: install those in a second pass.
    names = {requirement_name(s) or s for s in specs}
    more = [s for s in _pending_specs(project, []) if (requirement_name(s) or s) not in names]
    if more:
        _pip_install(python, more, upgrade=upgrade)
    return specs + more, warnings


def _pip_install(python: Path, specs: list[str], *, upgrade: bool) -> None:
    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "pip", "install", "--python", str(python)]
    else:
        cmd = [str(python), "-m", "pip", "install"]
    if upgrade:
        cmd.append("--upgrade")
    result = subprocess.run([*cmd, *specs], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RunError(
            "package install failed:\n" + "\n".join(result.stderr.strip().splitlines()[-15:])
        )


def refresh_agent_files(project: Project) -> list[str]:
    warnings: list[str] = []
    sources = [runops_source(), *adapter_sources(project, warnings)]
    report = deploy(project, sources)
    warnings += report.warnings
    write_harness(project)
    return warnings


def update_project(project: Project, *, skills_only: bool = False) -> tuple[list[str], list[str]]:
    installed: list[str] = []
    warnings: list[str] = []
    if not skills_only:
        installed, warnings = install_packages(project, upgrade=True)
    warnings += refresh_agent_files(project)
    return installed, warnings


# ---- doctor -----------------------------------------------------------

V1_LEFTOVERS = (
    "simulators.toml",
    "launchers.toml",
    "site.toml",
    "campaign.toml",
    "SITE.md",
    ".harness",
    ".runops/facts.toml",
    ".runops/environment.toml",
    ".runops/harness.lock",
)


@dataclass
class Check:
    level: str  # ok | warn | error
    topic: str
    message: str


def doctor(project: Project) -> list[Check]:
    checks: list[Check] = [Check("ok", "config", f"{project.root / CONFIG_FILE} loaded")]
    checks += [Check("warn", "config", w) for w in project.config.warnings]
    for sim in project.config.simulators.values():
        try:
            ctx = sim_context(project, sim.name)
        except RunopsError as exc:
            checks.append(Check("error", f"simulator {sim.name}", str(exc)))
            continue
        where = ctx.resolved.location or "built-in"
        version = f" {ctx.resolved.distribution} {ctx.resolved.version}".rstrip()
        checks.append(
            Check(
                "ok",
                f"simulator {sim.name}",
                f"adapter {sim.adapter!r} resolved via {ctx.resolved.source} ({where}){version}",
            )
        )
        checks += _package_checks(project, sim, ctx.adapter)
        try:
            runtime, warns = resolve_runtime(project, sim, ctx.adapter, build=False)
            for w in warns:
                checks.append(Check("warn", f"simulator {sim.name}", w))
            if not warns and exe_str(runtime.executable):
                checks.append(
                    Check(
                        "ok",
                        f"simulator {sim.name}",
                        f"executable {runtime.executable}",
                    )
                )
        except RunopsError as exc:
            checks.append(Check("warn", f"simulator {sim.name}", str(exc)))
    scheduler = project.config.site.scheduler
    if scheduler == "local":
        checks += _local_checks(project)
    tools = {"pbs": ("qsub", "qstat", "qdel"), "local": ()}.get(scheduler, ("sbatch",))
    for tool in tools:
        if shutil.which(tool):
            checks.append(Check("ok", scheduler, f"{tool} found"))
        else:
            checks.append(Check("warn", scheduler, f"{tool} not found on this host"))
    lock = read_lock(project)
    if not lock:
        checks.append(
            Check("warn", "skills", "no skills deployed; run `runo update --skills-only`")
        )
    for source, version in sorted({(str(e.get("source")), str(e.get("version"))) for e in lock}):
        current = _current_skill_version(project, source)
        if current and current != version:
            checks.append(
                Check(
                    "warn",
                    "skills",
                    f"{source} skills are from {version}, installed is {current}; "
                    "run `runo update --skills-only`",
                )
            )
    for skill, links in broken_skill_links(project).items():
        shown = ", ".join(dict.fromkeys(links))
        checks.append(Check("warn", "skills", f"{skill}: links to missing files: {shown}"))
    leftovers = [name for name in V1_LEFTOVERS if (project.root / name).exists()]
    if leftovers:
        checks.append(
            Check(
                "warn",
                "v1",
                "v1 leftovers (safe to delete after review): " + ", ".join(leftovers),
            )
        )
    return checks


def _local_checks(project: Project) -> list[Check]:
    cores = project.config.site.local_cores or local.default_cores()
    cpus = os.cpu_count() or 1
    if detect_site() != "standard":
        return [Check("error", "local", "this is a login node; the local scheduler is refused")]
    checks = [
        Check(
            "warn" if cores > cpus else "ok",
            "local",
            f"up to {cores} cores at a time of {cpus} logical CPUs; queue in {local.queue_root()}",
        )
    ]
    try:
        command = local.wsl_awake_command(local.queue_root())
    except RunopsError as exc:
        return [*checks, Check("warn", "local", str(exc))]
    if command is not None and shutil.which(command[0]) is None:
        message = f"{command[0]} not found; WSL may stop jobs when its last terminal closes"
        checks.append(Check("warn", "local", message))
    return checks


def _package_checks(project: Project, sim: SimulatorConfig, adapter: Any) -> list[Check]:
    """Warn about packages `runo update` would install that ``.venv`` lacks."""
    if not project.venv_dir.is_dir():
        return []  # set up without packages (--no-install); nothing to compare
    missing = [
        spec
        for spec in [*package_specs(sim, adapter), *companion_specs(sim, adapter)]
        if requirement_name(spec) and not venv_version(project, requirement_name(spec))
    ]
    if not missing:
        return []
    return [
        Check(
            "warn",
            f"simulator {sim.name}",
            f"not installed in .venv: {', '.join(missing)}; run `runo update`",
        )
    ]


def _current_skill_version(project: Project, source: str) -> str:
    if source == "runops":
        from runops import __version__

        return __version__
    for sim in project.config.simulators.values():
        if sim.adapter != source:
            continue
        try:
            ctx = sim_context(project, sim.name)
        except RunopsError:
            return ""
        return ctx.resolved.version or "local"
    return ""
