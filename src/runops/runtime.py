"""Executable resolution and the ``local_source`` build cache (SPEC §4.1)."""

from __future__ import annotations

import hashlib
import importlib.metadata as md
import shutil
import subprocess
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from runops.adapters.base import RuntimeInfo, exe_str
from runops.adapters.registry import invalidate_metadata_caches, optional, venv_site_packages
from runops.config import SimulatorConfig
from runops.errors import RunError, UsageError
from runops.project import Project
from runops.util import hash_file


def package_specs(sim: SimulatorConfig, adapter: Any) -> list[str]:
    if sim.package:
        return [sim.package]
    return list(optional(adapter, "pip_packages", []) or [])


def companion_specs(sim: SimulatorConfig, adapter: Any) -> list[str]:
    """The adapter's ``pip_packages()`` that ``package`` does not name (e.g. ``emout``).

    ``package`` pins how the simulator itself is installed; the adapter may list other
    packages its project needs, such as an analysis library, and those still belong in
    ``.venv``. Specs without a readable name are left out: they could be the simulator.
    So are direct references (``name @ url``): that is how an adapter names the simulator
    it installs by default (``MPIEMSES3D @ git+...`` beside ``emout``), and ``package``
    replaces it, also when ``package`` is the adapter's own package.
    """
    if not sim.package:
        return []
    own = requirement_name(sim.package)
    out = []
    for spec in optional(adapter, "pip_packages", []) or []:
        name = requirement_name(str(spec))
        if name and name != own and not is_direct_reference(str(spec)):
            out.append(str(spec))
    return out


def requirement_name(spec: str) -> str:
    """Normalized distribution name of a pip spec; ``""`` for a path or other non-requirement."""
    try:
        return canonicalize_name(Requirement(spec).name)
    except InvalidRequirement:
        return ""


def is_direct_reference(spec: str) -> bool:
    """True for a pip spec that names its source (``name @ git+https://...``)."""
    try:
        return bool(Requirement(spec).url)
    except InvalidRequirement:
        return False


def venv_version(project: Project, name: str) -> str:
    """Version of distribution *name* in the project's ``.venv``; ``""`` if absent."""
    invalidate_metadata_caches()
    for site in venv_site_packages(project.venv_dir):
        for dist in md.distributions(path=[str(site)], name=name):
            return dist.version
    return ""


def installed_version(project: Project, spec: str) -> str:
    name = requirement_name(spec) or spec
    version = venv_version(project, name)
    if version:
        return version
    try:
        return md.version(name)
    except md.PackageNotFoundError:
        return ""


def resolve_runtime(
    project: Project,
    sim: SimulatorConfig,
    adapter: Any,
    *,
    build: bool = True,
) -> tuple[RuntimeInfo, list[str]]:
    """Resolve the executable; returns runtime info and warnings."""
    warnings: list[str] = []
    custom = getattr(adapter, "resolve_runtime", None)
    if callable(custom):
        info = custom(dict(sim.raw), project.venv_dir)
        info.resolver_mode = info.resolver_mode or sim.resolver_mode
    elif sim.resolver_mode == "local_source":
        info = _resolve_local_source(project, sim, build=build)
    else:
        info = RuntimeInfo(
            executable=_find_executable(project, sim, warnings),
            resolver_mode=sim.resolver_mode,
        )
        if sim.resolver_mode == "package":
            specs = package_specs(sim, adapter)
            if specs:
                info.package_version = installed_version(project, specs[0])
    if exe_str(info.executable) and info.executable.is_file():
        info.exe_hash = hash_file(info.executable)
    return info, warnings


def _find_executable(project: Project, sim: SimulatorConfig, warnings: list[str]) -> Path:
    exe = sim.executable
    if not exe:
        if sim.raw.get("command"):
            return Path("")
        raise UsageError(f"[simulators.{sim.name}].executable is not set")
    path = Path(exe).expanduser()
    if path.is_absolute():
        if not path.exists():
            warnings.append(f"executable {path} does not exist")
        return path
    if sim.resolver_mode == "package":
        candidate = project.venv_dir / "bin" / exe
        if candidate.exists():
            return candidate
    if "/" in exe:
        candidate = (project.root / exe).resolve()
        if candidate.exists():
            return candidate
    found = shutil.which(exe)
    if found:
        return Path(found)
    hint = " (try `runo update`)" if sim.resolver_mode == "package" else ""
    warnings.append(f"executable {exe!r} not found on this host{hint}")
    return Path(exe)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise UsageError(
            f"git {' '.join(args)} failed in {repo}: "
            f"{result.stderr.decode(errors='replace').strip()}"
        )
    return result.stdout.decode(errors="replace")


def source_state(project: Project, sim: SimulatorConfig) -> tuple[Path, str, bool, str]:
    """Return (repo, full_commit, dirty, build_dir_name).

    The name ends in a digest of ``build_command`` and, when the repo is dirty,
    of every file the build copies (tracked and untracked, by content), so a
    changed untracked file or build command never reuses an old build.
    """
    if not sim.source_repo:
        raise UsageError(f"[simulators.{sim.name}].source_repo is required for local_source")
    repo = Path(sim.source_repo).expanduser()
    if not repo.is_absolute():
        repo = (project.root / repo).resolve()
    if not repo.is_dir():
        raise UsageError(f"source_repo {repo} does not exist")
    commit = _git(repo, "rev-parse", "HEAD").strip()
    dirty = bool(_git(repo, "status", "--porcelain").strip())
    files = _source_files(repo) if dirty else []
    digest = _build_digest(sim, repo, files)
    name = f"{sim.name}-{commit[:12]}{'-dirty' if dirty else ''}-{digest}"
    return repo, commit, dirty, name


def _source_files(repo: Path) -> list[str]:
    """Files a build copies: tracked plus untracked, minus ignored."""
    files = _git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    return sorted(set(filter(None, files.split("\0"))))


def _build_digest(sim: SimulatorConfig, root: Path, files: list[str]) -> str:
    """8-hex digest of ``build_command`` and the content of *files* under *root*."""
    digest = hashlib.sha256(f"build_command\0{sim.build_command}\0".encode())
    for rel in files:
        digest.update(f"{rel}\0".encode())
        path = root / rel
        if path.is_symlink():
            digest.update(f"link:{path.readlink()}".encode())
        elif path.is_file():
            digest.update(hash_file(path).encode())
        elif path.is_dir():  # a submodule: hash what is checked out in it
            for sub in sorted(path.rglob("*")):
                inner = sub.relative_to(path)
                if sub.is_file() and ".git" not in inner.parts:
                    digest.update(f"{inner.as_posix()}\0{hash_file(sub)}".encode())
        else:
            digest.update(b"missing")
        digest.update(b"\0")
    return digest.hexdigest()[:8]


def build_simulator(project: Project, sim: SimulatorConfig, *, force: bool = False) -> Path:
    """Build *sim* into ``.runops/build/<name>``; return the build dir."""
    if sim.resolver_mode != "local_source":
        raise UsageError(f"simulator {sim.name!r} is not resolver_mode = local_source")
    if not sim.build_command:
        raise UsageError(f"[simulators.{sim.name}].build_command is required")
    if not sim.executable:
        raise UsageError(f"[simulators.{sim.name}].executable is required")
    repo, commit, dirty, name = source_state(project, sim)
    target = project.build_dir / name
    if (target / sim.executable).exists() and not force:
        return target
    partial = project.build_dir / f".{name}.partial"
    if partial.exists():
        shutil.rmtree(partial)
    partial.mkdir(parents=True)
    files = _source_files(repo)
    for rel in files:
        src = repo / rel
        dst = partial / rel
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
        elif src.exists() or src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst, follow_symlinks=False)
    # The name was computed from the live tree; check the copy is that tree.
    moved = _git(repo, "rev-parse", "HEAD").strip() != commit
    if moved or (dirty and not name.endswith(_build_digest(sim, partial, files))):
        shutil.rmtree(partial)
        raise RunError(f"{repo} changed while copying it for the build; run the build again")
    log_path = partial / "runops-build.log"
    with log_path.open("w") as log:
        result = subprocess.run(
            sim.build_command,
            shell=True,
            cwd=partial,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
    if result.returncode != 0:
        tail = "\n".join(log_path.read_text(errors="replace").splitlines()[-20:])
        raise RunError(
            f"build of {sim.name} failed (exit {result.returncode}); see {log_path}\n{tail}"
        )
    if not (partial / sim.executable).exists():
        raise RunError(
            f"build of {sim.name} finished but {sim.executable} was not produced in {partial}"
        )
    if target.exists():
        shutil.rmtree(target)
    partial.rename(target)
    return target


def _resolve_local_source(project: Project, sim: SimulatorConfig, *, build: bool) -> RuntimeInfo:
    _repo, commit, dirty, name = source_state(project, sim)
    target = project.build_dir / name
    exe = target / sim.executable
    if not exe.exists():
        if not build:
            raise UsageError(f"{sim.name} is not built yet; run `runo build {sim.name}`")
        target = build_simulator(project, sim)
        exe = target / sim.executable
    return RuntimeInfo(
        executable=exe,
        git_commit=commit,
        git_dirty=dirty,
        resolver_mode="local_source",
        build_dir=project.rel(target),
    )
