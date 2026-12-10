"""Helpers shared by ops modules."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from runops.adapters.registry import ResolvedAdapter, optional, resolve_adapter
from runops.config import SimulatorConfig
from runops.errors import UsageError
from runops.manifest import Manifest
from runops.project import ARCHIVE_DIR, Project


@dataclass
class SimContext:
    sim: SimulatorConfig
    resolved: ResolvedAdapter

    @property
    def adapter(self) -> Any:
        return self.resolved.adapter


def sim_context(project: Project, sim_name: str) -> SimContext:
    sim = project.config.simulator(sim_name)
    return SimContext(sim, resolve_adapter(sim.adapter, project.root, sim.raw))


def run_sim_context(project: Project, manifest: Manifest) -> SimContext:
    return sim_context(project, str(manifest.section("simulator").get("name", "")))


def input_problems(ctx: SimContext, manifest: Manifest) -> list[str]:
    """What the adapter's ``check_inputs`` finds wrong in the run's rendered inputs (SPEC §8.1)."""
    try:
        found = optional(ctx.adapter, "check_inputs", [], manifest.run_dir.resolve()) or []
    except Exception as exc:  # an adapter bug must not look like a clean input
        return [f"adapter {ctx.sim.adapter} check_inputs failed: {exc}"]
    return [found] if isinstance(found, str) else [str(p) for p in found]


def inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def resolve_dest(project: Project, dest: str) -> Path:
    """A ``--dest`` directory: under ``runs/``, outside ``_archive`` and outside any run."""
    path = Path(dest)
    if not path.is_absolute():
        path = project.root / path if path.parts[0] == "runs" else project.runs_dir / path
    if not inside(path, project.runs_dir):
        raise UsageError(f"--dest must be inside {project.runs_dir}")
    if inside(path, project.runs_dir / ARCHIVE_DIR):
        raise UsageError("--dest must not be inside runs/_archive")
    if "_analysis" in path.resolve().relative_to(project.runs_dir.resolve()).parts:
        raise UsageError("--dest must not be inside _analysis (reserved for group analysis)")
    enclosing = project.enclosing_run(path)
    if enclosing is not None:
        # Discovery stops at a run directory, so a run nested in it would be lost.
        raise UsageError(f"--dest must not be inside the run {project.rel(enclosing)}")
    return path
