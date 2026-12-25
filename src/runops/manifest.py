"""``manifest.toml`` model, persistence, and state transitions (SPEC §6)."""

from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import Any

from runops.errors import V1_MIGRATION, UsageError
from runops.util import dump_toml, load_toml, now_iso, parse_duration, parse_iso, tomllib

MANIFEST_FILE = "manifest.toml"
SCHEMA_VERSION = 2


class RunState(str, Enum):
    CREATED = "created"
    SUBMITTED = "submitted"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    ARCHIVED = "archived"


ACTIVE_STATES = frozenset({RunState.SUBMITTED, RunState.RUNNING})
TERMINAL_STATES = frozenset({RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED})

_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.CREATED: frozenset({RunState.SUBMITTED, RunState.ARCHIVED}),
    RunState.SUBMITTED: frozenset(
        {RunState.RUNNING, RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED}
    ),
    RunState.RUNNING: frozenset(
        {RunState.SUBMITTED, RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED}
    ),
    RunState.COMPLETED: frozenset({RunState.ARCHIVED}),
    RunState.FAILED: frozenset({RunState.CREATED, RunState.ARCHIVED}),
    RunState.CANCELLED: frozenset({RunState.CREATED, RunState.ARCHIVED}),
    RunState.ARCHIVED: frozenset({*TERMINAL_STATES, RunState.CREATED}),
}


# Shown with each run so resource differences are visible next to parameter differences.
_RESOURCE_KEYS = (
    "partition",
    "qos",
    "walltime",
    "nodes",
    "ntasks",
    "cpus_per_task",
    "group",
    "sockets",
    "mpiprocs",
    "ompthreads",
    "processes",
    "threads",
    "cores",
)


class Manifest:
    """A run manifest backed by a plain dict so unknown fields survive."""

    def __init__(self, path: Path, data: dict[str, Any]) -> None:
        self.path = path
        self.data = data

    # ---- persistence -------------------------------------------------
    @classmethod
    def load(cls, path: Path) -> Manifest:
        if path.is_dir():
            path = path / MANIFEST_FILE
        try:
            data = load_toml(path)
        except FileNotFoundError:
            raise UsageError(f"{path} not found") from None
        except tomllib.TOMLDecodeError as exc:
            raise UsageError(f"{path}: invalid TOML: {exc}") from None
        schema = data.get("schema")
        if schema != SCHEMA_VERSION:
            raise UsageError(
                f"{path} has manifest schema {schema!r}; this looks like a runops v1 run: "
                f"{V1_MIGRATION}."
            )
        return cls(path, data)

    def save(self) -> None:
        dump_toml(self.path, self.data)

    def reload(self) -> None:
        """Re-read the file, dropping in-memory changes (use under ``Project.run_lock``)."""
        self.data = Manifest.load(self.path).data

    @property
    def run_dir(self) -> Path:
        return self.path.parent

    # ---- section helpers ---------------------------------------------
    def section(self, name: str) -> dict[str, Any]:
        value = self.data.setdefault(name, {})
        if not isinstance(value, dict):
            raise UsageError(f"{self.path}: [{name}] must be a table")
        return value

    @property
    def run(self) -> dict[str, Any]:
        return self.section("run")

    @property
    def job(self) -> dict[str, Any]:
        return self.section("job")

    @property
    def id(self) -> str:
        return str(self.run.get("id", ""))

    @property
    def label(self) -> str:
        return str(self.run.get("label", ""))

    @property
    def status(self) -> RunState:
        raw = str(self.run.get("status", "created"))
        try:
            return RunState(raw)
        except ValueError:
            raise UsageError(f"{self.path}: unknown status {raw!r}") from None

    @property
    def scratch(self) -> bool:
        return bool(self.run.get("scratch", False))

    @property
    def pinned(self) -> bool:
        return bool(self.run.get("pinned", False))

    @property
    def why(self) -> str:
        return str(self.run.get("why", ""))

    @property
    def created_at(self) -> str:
        return str(self.run.get("created_at", ""))

    @property
    def case(self) -> str:
        return str(self.section("origin").get("case", ""))

    @property
    def sweep(self) -> str:
        return str(self.section("origin").get("sweep", ""))

    @property
    def parent_run(self) -> str:
        return str(self.section("origin").get("parent_run", ""))

    @property
    def continued(self) -> bool | None:
        """Made with ``new --from RUN --continue``; None for a run made before 2.13 recorded it."""
        value = self.section("origin").get("continued")
        return None if value is None else bool(value)

    @property
    def continue_extra(self) -> list[str]:
        """Param keys a continuation changes beyond its adapter's ``continuation_keys``."""
        return [str(k) for k in self.section("origin").get("continue_extra", [])]

    @property
    def superseded_by(self) -> list[str]:
        return [str(r) for r in self.run.get("superseded_by", [])]

    @property
    def params(self) -> dict[str, Any]:
        return dict(self.section("params"))

    @property
    def notes(self) -> list[dict[str, Any]]:
        value = self.data.get("notes", [])
        return list(value) if isinstance(value, list) else []

    @property
    def tags(self) -> list[str]:
        return [str(t) for t in self.run.get("tags", [])]

    @property
    def scheduler(self) -> str:
        return str(self.job.get("scheduler") or "slurm")

    @property
    def job_id(self) -> str:
        return str(self.job.get("job_id", ""))

    def created_datetime(self):  # type: ignore[no-untyped-def]
        return parse_iso(self.created_at)

    # ---- mutations ---------------------------------------------------
    def set_status(self, new: RunState) -> None:
        current = self.status
        if new == current:
            return
        if new not in _TRANSITIONS[current]:
            raise UsageError(f"{self.id}: cannot change status from {current.value} to {new.value}")
        self.run["status"] = new.value

    def add_note(self, text: str, by: str) -> None:
        notes = self.data.setdefault("notes", [])
        notes.append({"at": now_iso(), "by": by, "text": text})

    def to_summary(self, root: Path, *, brief: bool = False) -> dict[str, Any]:
        """Flat dict for ``list --json`` / ``status --json``.

        *brief* leaves out ``params``, ``why`` and ``last_note``, so a listing of many
        runs stays small enough to pass around (e.g. a cross-project status table).
        """
        notes = self.notes
        try:
            rel = self.run_dir.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            rel = str(self.run_dir)
        summary = {
            "id": self.id,
            "status": self.status.value,
            "label": self.label,
            "case": self.case,
            "sweep": self.sweep,
            "created_at": self.created_at,
            "why": self.why,
            "scratch": self.scratch,
            "pinned": self.pinned,
            "tags": self.tags,
            "job_id": self.job_id,
            "run_dir": rel,
            "last_note": str(notes[-1].get("text", "")) if notes else "",
            # Enough for an agent to compare runs without another command.
            "params": self.params,
            "changed_keys": list(self.section("variation").get("changed_keys", [])),
            "job_changed_keys": list(self.section("variation").get("job_changed_keys", [])),
            "resources": {k: self.job[k] for k in _RESOURCE_KEYS if k in self.job},
            "parent_run": self.parent_run,
            "continued": self.continued,
            "continue_extra": self.continue_extra,
            "superseded_by": self.superseded_by,
            "exe_hash": str(self.section("simulator").get("exe_hash", "")),
            "input_hash": str(self.section("identity").get("input_hash", "")),
            # Why a queued job waits (squeue) and what its latest attempt depends on.
            "pending_reason": str(self.job.get("pending_reason", "")),
            "dependency": self.dependency,
            # Walltime evidence for the next run: elapsed of the latest attempt.
            **self.timing(),
            "progress": self.progress,
        }
        if brief:
            for key in ("params", "why", "last_note"):
                del summary[key]
        return summary

    @property
    def dependency(self) -> str:
        """The Slurm dependency the latest attempt was submitted with (``""`` if none)."""
        attempts = self.job.get("attempts") or []
        return str(attempts[-1].get("dependency", "")) if attempts else ""

    @property
    def progress(self) -> dict[str, Any] | None:
        """Progress of the latest attempt as `runo sync` last saw it (adapter ``progress()``)."""
        attempts = self.job.get("attempts") or []
        value = attempts[-1].get("progress") if attempts else None
        return dict(value) if isinstance(value, dict) else None

    def timing(self) -> dict[str, Any]:
        """Walltime, latest attempt elapsed, the fraction used, and the last Slurm state."""
        walltime = str(self.job.get("walltime", ""))
        attempts = self.job.get("attempts") or []
        elapsed = str(attempts[-1].get("elapsed", "")) if attempts else ""
        limit, used = parse_duration(walltime), parse_duration(elapsed)
        return {
            "walltime": walltime,
            "elapsed": elapsed,
            "walltime_used": round(used / limit, 3) if limit and used is not None else None,
            "slurm_state": str(self.job.get("last_slurm_state", "")),
            **(
                {
                    "scheduler": self.scheduler,
                    f"{self.scheduler}_state": str(
                        self.job.get(f"last_{self.scheduler}_state", "")
                    ),
                }
                if self.scheduler != "slurm"
                else {}
            ),
        }
