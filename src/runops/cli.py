"""``runo`` command line (SPEC §7). Thin: parse, confirm, print; logic is in ``ops``."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from typer.core import TyperGroup

from runops import __version__
from runops.errors import RunopsError, UsageError
from runops.manifest import Manifest, RunState
from runops.project import Project
from runops.util import parse_age

if TYPE_CHECKING:
    from runops.ops.submit import SubmitOptions, SubmitResult

# `runo --help` groups commands: everyday work first, project upkeep last.
CREATE = "Create and submit"
MONITOR = "Monitor"
ORGANIZE = "Organize"
MAINTAIN = "Project maintenance"
_PANELS = (CREATE, MONITOR, ORGANIZE, MAINTAIN)


class _PanelOrder(TyperGroup):
    """Lists commands panel by panel (help shows panels in the order commands come)."""

    def list_commands(self, ctx: Any) -> list[str]:
        def rank(name: str) -> int:
            panel = getattr(self.commands[name], "rich_help_panel", None)
            return _PANELS.index(panel) if panel in _PANELS else len(_PANELS)

        return sorted(super().list_commands(ctx), key=rank)


app = typer.Typer(
    cls=_PanelOrder,
    add_completion=False,
    no_args_is_help=True,
    help="runops: run ledger and job submission for simulation projects.",
    pretty_exceptions_enable=False,
)
case_app = typer.Typer(no_args_is_help=True, help="Manage cases (input templates).")
app.add_typer(case_app, name="case", rich_help_panel=CREATE)


def _version_callback(value: bool) -> None:
    if value:
        out.print(__version__)
        raise typer.Exit()


@app.callback()
def _root(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Print the version.",
    ),
) -> None:
    """runops: run ledger and job submission for simulation projects."""


out = Console(highlight=False, soft_wrap=True)
err = Console(stderr=True, highlight=False, soft_wrap=True)


def _actor() -> str:
    if os.environ.get("RUNOPS_ACTOR"):
        return os.environ["RUNOPS_ACTOR"]
    if (
        os.environ.get("CLAUDECODE")
        or os.environ.get("CODEX_SANDBOX")
        or os.environ.get("CODEX_THREAD_ID")
    ):
        return "agent"
    return "human"


def _project() -> Project:
    project = Project.open()
    return project


_UNCUT_WIDTH = 100_000  # wider than any table; a table without expand= keeps its own width


def _print_table(table: Table) -> None:
    """Print *table*, whole when no terminal or ``COLUMNS`` gives a width.

    In a pipe or an agent's shell rich would assume 80 columns and cut cells (run ids
    become ``R20261111…``). There the table is laid out at its natural width and each
    line loses its trailing padding.
    """
    if out.is_terminal or os.environ.get("COLUMNS", "").isdigit():
        out.print(table)
        return
    buffer = io.StringIO()
    Console(file=buffer, width=_UNCUT_WIDTH, highlight=False, soft_wrap=True).print(table)
    lines = buffer.getvalue().splitlines()
    out.file.write("".join(line.rstrip() + "\n" for line in lines))
    out.file.flush()


def _print_json(data: Any) -> None:
    out.print_json(json.dumps(data, ensure_ascii=False, default=str))


def _warn(messages: list[str]) -> None:
    for message in messages:
        err.print(f"[yellow]warning:[/] {escape(message)}")


def _confirm(message: str, yes: bool) -> None:
    if yes:
        return
    if not sys.stdin.isatty():
        raise UsageError(f"{message} -- confirmation required; rerun with -y/--yes")
    if not typer.confirm(message, default=False):
        raise typer.Exit(1)


def _ask_install(root: Path, yes: bool) -> bool:
    """Ask before creating .venv; default yes. Off a terminal, require -y."""
    message = (
        f"Create .venv in {root} and install simulator packages "
        "(may build simulator binaries and take several minutes)?"
    )
    if yes:
        return True
    if not sys.stdin.isatty():
        raise UsageError(f"{message} -- confirmation required; rerun with -y/--yes or --no-install")
    return bool(typer.confirm(message, default=True))


def _resolve(project: Project, refs: list[str]) -> list[Manifest]:
    if not refs:
        raise UsageError("give at least one RUN")
    # The same run given twice (id and path, or a repeated id) is one target.
    unique: dict[Path, Manifest] = {}
    for ref in refs:
        manifest = project.resolve_run(ref)
        unique.setdefault(manifest.run_dir.resolve(), manifest)
    return list(unique.values())


# ---------------------------------------------------------------------------
# project setup
# ---------------------------------------------------------------------------


@app.command(rich_help_panel=MAINTAIN)
def init(
    sims: Optional[list[str]] = typer.Argument(
        None,
        help="Simulators: NAME (looked up in the simulator index) or NAME=package-spec "
        "(e.g. emses, beach, grain, drift, generic).",
    ),
    site: str = typer.Option(
        "",
        "--site",
        help="Site preset: kudpc | grand | local | standard (default: guessed from the host name).",
    ),
    name: str = typer.Option("", "--name", help="Project name (default: directory name)."),
    no_install: bool = typer.Option(
        False, "--no-install", help="Do not create .venv or install packages."
    ),
    no_git: bool = typer.Option(
        False, "--no-git", help="Do not start a git repository (none is started inside one)."
    ),
    yes: bool = typer.Option(False, "-y", "--yes"),
) -> None:
    """Create a runops project in the current directory.

    Run from a terminal without arguments, it asks for the site preset and the
    simulators; the site default is guessed from the host name.
    """
    from runops.ops.setup import detect_site, hostname, init_project

    sims = sims or []
    root = Path.cwd()
    if not sims and not site and not yes and sys.stdin.isatty():
        site = _prompt_site(detect_site(), hostname())
        answer = typer.prompt(
            "Simulators, comma-separated (e.g. emses, beach, drift, generic; empty for none)",
            default="",
            show_default=False,
        )
        sims = [s.strip() for s in answer.split(",") if s.strip()]
    install = not no_install
    if sims and install and any(s.split("=")[0] != "generic" for s in sims):
        install = _ask_install(root, yes)
    report = init_project(root, sims, site=site, name=name, install=install, git=not no_git)
    if report.site_detected:
        out.print(f"site: {report.site} (guessed from host {hostname()}; use --site to change)")
    if report.install_failed:
        err.print(
            "[yellow]the project is ready, but simulator packages are not installed; "
            "ask your agent to fix the install, or run `runo update` after fixing it[/]"
        )
    elif not install and not no_install:
        out.print("packages not installed; ask your agent or run `runo update` later")
    for line in report.index:
        out.print(line, markup=False)
    for item in report.created:
        out.print(f"created {item}")
    for spec in report.installed:
        out.print(f"installed {spec}")
    if report.git_started:
        out.print("started a git repository (first commit: runo init)")
    _warn(report.warnings)
    out.print(
        "next: start your agent (Codex / Claude Code) here and describe what to simulate; "
        "AGENTS.md and the runops skills tell it how to use runo."
    )


def _prompt_site(guessed: str, host: str) -> str:
    """Ask for a site preset until a known one (or alias) is given."""
    from runops.ops.setup import SITE_ALIASES, SITE_PRESETS

    choices = " / ".join(SITE_PRESETS)
    while True:
        answer = str(
            typer.prompt(f"Site preset ({choices}; guessed from host {host})", default=guessed)
        ).strip()
        site = SITE_ALIASES.get(answer, answer)
        if site in SITE_PRESETS:
            return site
        err.print(f"[yellow]unknown site preset {answer!r}; choose {choices}[/]")


@app.command(rich_help_panel=MAINTAIN)
def doctor(as_json: bool = typer.Option(False, "--json")) -> None:
    """Check configuration, adapters, executables, scheduler tools and skills."""
    from runops.ops.setup import doctor as run_doctor

    checks = run_doctor(_project())
    if as_json:
        _print_json([c.__dict__ for c in checks])
    else:
        style = {"ok": "green", "warn": "yellow", "error": "red"}
        for c in checks:
            out.print(f"[{style[c.level]}]{c.level:5}[/] {escape(c.topic)}: {escape(c.message)}")
    if any(c.level == "error" for c in checks):
        raise typer.Exit(2)


@app.command(rich_help_panel=MAINTAIN)
def update(
    skills_only: bool = typer.Option(
        False, "--skills-only", help="Only redeploy skills and AGENTS.md block."
    ),
    yes: bool = typer.Option(False, "-y", "--yes"),
) -> None:
    """Upgrade simulator packages in .venv and redeploy skills."""
    from runops.ops.setup import update_project

    project = _project()
    if not skills_only:
        _confirm("Upgrade simulator packages in .venv?", yes)
    installed, warnings = update_project(project, skills_only=skills_only)
    for spec in installed:
        out.print(f"upgraded {spec}")
    _warn(warnings)
    out.print("skills and AGENTS.md block refreshed")


@app.command(rich_help_panel=MAINTAIN)
def build(
    sim: str = typer.Argument(..., help="Simulator name with resolver_mode = local_source."),
    force: bool = typer.Option(False, "--force", help="Rebuild even if the build exists."),
) -> None:
    """Build a local_source simulator into .runops/build/<sim>-<commit>."""
    from runops.runtime import build_simulator

    project = _project()
    target = build_simulator(project, project.config.simulator(sim), force=force)
    out.print(f"built {project.rel(target)}")


@app.command(rich_help_panel=MONITOR)
def context(as_json: bool = typer.Option(False, "--json")) -> None:
    """Where the project stands (for agents)."""
    from runops.ops.notes import project_context

    data = project_context(_project())
    if as_json:
        _print_json(data)
        return
    out.print(f"[bold]{data['project']}[/] ({data['root']}) runops {data['runops_version']}")
    _warn(data["warnings"])
    sims = ", ".join(f"{k} ({v['adapter']})" for k, v in data["simulators"].items())
    out.print(f"simulators: {sims or '-'}")
    counts = ", ".join(f"{k}={v}" for k, v in sorted(data["status_counts"].items()))
    out.print(
        f"runs: {counts or 'none'}; active: {data['active_runs']}; "
        f"expired scratch: {data['expired_scratch']}"
    )
    if data["active"]:
        from runops.ops.progress import format_progress

        out.print("active:")
        for run in data["active"]:
            out.print(
                f"  {run['id']} {run['status']:9}{_waiting(run)} {run['case']} {run['label']}  "
                f"{format_progress(run['progress'])}",
                markup=False,
            )
    out.print("recent:")
    for run in data["recent_runs"]:
        out.print(
            f"  {run['id']} {run['status']:9} {run['case']} {run['label']}  {run['why'][:60]}"
        )
    if data["notes_files"]:
        out.print("notes/: " + ", ".join(data["notes_files"]))
    for group, topics in data["group_analysis"].items():
        out.print(f"{group}/_analysis/: {', '.join(topics)}", markup=False)
    if data["log_tail"]:
        out.print("--- LOG.md (tail) ---")
        out.print(data["log_tail"], markup=False)


# ---------------------------------------------------------------------------
# cases
# ---------------------------------------------------------------------------


@case_app.command("new")
def case_new(
    name: str = typer.Argument(...),
    simulator: str = typer.Option(
        "", "--simulator", "-s", help="Simulator; with --from it replaces the copied one."
    ),
    from_case: str = typer.Option("", "--from", help="Copy an existing case."),
) -> None:
    """Scaffold cases/NAME from the adapter template (or copy --from CASE)."""
    from runops.case import load_case
    from runops.ops.create import new_case

    project = _project()
    path = new_case(project, name, simulator, from_case)
    out.print(f"created {project.rel(path)}")
    # Say which simulator the case runs, so a copy meant for another build is visible.
    effective = load_case(project.cases_dir, path.name).simulator
    line = f"simulator: {effective}"
    if from_case:
        source = load_case(project.cases_dir, from_case).simulator
        if source != effective:
            line += f" (cases/{from_case} uses {source})"
    out.print(line, markup=False)


@case_app.command("list")
def case_list(as_json: bool = typer.Option(False, "--json")) -> None:
    """List cases."""
    from runops.ops.create import list_cases

    rows = list_cases(_project())
    if as_json:
        _print_json(rows)
        return
    table = Table("case", "simulator", "params", "description", box=None)
    for row in rows:
        table.add_row(
            escape(row["name"]),
            escape(row["simulator"]),
            escape(str(row.get("params", ""))),
            escape(row["description"]),
        )
    _print_table(table)


# ---------------------------------------------------------------------------
# creating runs
# ---------------------------------------------------------------------------


def _info(lines: list[str], as_json: bool) -> None:
    """Information lines: stdout normally, stderr when stdout carries JSON."""
    for line in lines:
        (err if as_json else out).print(line, markup=False)


def _print_created(
    project: Project, manifests: list[Manifest], changes: list[str] | None = None
) -> None:
    for m in manifests:
        out.print(f"created {m.id}  {project.rel(m.run_dir)}")
    for line in changes or []:
        out.print(f"  {line}", markup=False)


def _submit_each(
    project: Project,
    manifests: list[Manifest],
    options: SubmitOptions | None = None,
    *,
    quiet: bool = False,
) -> list[SubmitResult]:
    """Submit every run, going on past failures; print each outcome and, if any run
    did not go, a summary on stderr. *quiet* keeps the per-run lines off stdout."""
    from runops.ops.submit import submit_runs

    def show(r: SubmitResult) -> None:
        if r.result != "submitted":
            err.print(f"[red]error:[/] {escape(r.error)}")
        elif not quiet:
            out.print(f"submitted {r.id} as job {r.job_id}")

    warnings: list[str] = []
    results = submit_runs(project, manifests, options, warnings=warnings, on_result=show)
    _warn(warnings)
    summary = _submit_summary(results, project.config.site.scheduler)
    if summary:
        err.print(summary, markup=False)
    return results


def _all_submitted(results: list[SubmitResult]) -> bool:
    return all(r.result == "submitted" for r in results)


def _submit_summary(results: list[SubmitResult], scheduler: str) -> str:
    """``submitted 2; not submitted 1 (still created): R...`` when a run did not go."""
    left = [r for r in results if r.result == "not_submitted" and r.status == "created"]
    unknown = [r for r in results if r.result == "unknown"]
    refused = [r for r in results if r.result == "not_submitted" and r.status != "created"]
    if not (left or unknown or refused):
        return ""
    parts = [f"submitted {sum(r.result == 'submitted' for r in results)}"]
    if left:
        parts.append(f"not submitted {len(left)} (still created): {', '.join(r.id for r in left)}")
    if unknown:
        parts.append(
            f"acceptance unknown {len(unknown)} "
            f"(check {'qstat' if scheduler == 'pbs' else 'squeue'} "
            "before resubmitting): " + ", ".join(r.id for r in unknown)
        )
    if refused:
        parts.append(
            f"refused {len(refused)} (not created): "
            + ", ".join(f"{r.id} ({r.status or '?'})" for r in refused)
        )
    return "; ".join(parts)


@app.command(rich_help_panel=CREATE)
def new(
    case: Optional[str] = typer.Argument(None, help="Case name (omit with --from)."),
    from_run: str = typer.Option("", "--from", help="Derive from an existing run."),
    why: str = typer.Option("", "--why", help="The question this run answers."),
    label: str = typer.Option("", "--label"),
    sets: Optional[list[str]] = typer.Option(None, "--set", help="key=value parameter override."),
    tags: Optional[list[str]] = typer.Option(None, "--tag"),
    scratch: bool = typer.Option(False, "--scratch", help="Short-lived smoke/debug run."),
    dest: str = typer.Option("", "--dest", help="Parent directory under runs/."),
    continue_run: bool = typer.Option(
        False, "--continue", help="Continue from --from RUN (adapter support needed)."
    ),
    job: Optional[list[str]] = typer.Option(
        None, "--job", help="key=value for this run's [job] (walltime, processes, ...)."
    ),
    job_from_case: bool = typer.Option(
        False, "--job-from-case", help="With --from: take [job] from the case, not the run."
    ),
    submit: bool = typer.Option(False, "--submit"),
    created_by: str = typer.Option("", "--created-by"),
    as_json: bool = typer.Option(False, "--json", help="Print the created run as JSON."),
) -> None:
    """Create one run."""
    from runops.ops.create import CreateRequest, create_run, parse_job, parse_sets

    project = _project()
    if case and from_run:
        raise UsageError("give either CASE or --from RUN, not both")
    if job_from_case and not from_run:
        raise UsageError("--job-from-case needs --from RUN")
    request = CreateRequest(
        case=case or "",
        sets=parse_sets(sets or []),
        why=why,
        label=label,
        tags=tags or [],
        scratch=scratch,
        dest=dest,
        created_by=created_by or _actor(),
        from_run=from_run,
        continue_run=continue_run,
        job=parse_job(job or []),
        job_from_case=job_from_case,
    )
    result = create_run(project, request)
    _warn(result.warnings)
    _info(result.info, as_json)
    if not why:
        _warn(["no --why given; consider `runo note RUN` to record the purpose"])
    if not as_json:
        _print_created(project, result.manifests, result.changes)
    submitted = _submit_each(project, result.manifests, quiet=as_json) if submit else []
    if as_json:
        _print_json([m.to_summary(project.root) for m in result.manifests])
    if not _all_submitted(submitted):
        raise typer.Exit(1)


@app.command(rich_help_panel=CREATE)
def sweep(
    case: str = typer.Argument(...),
    sets: Optional[list[str]] = typer.Option(
        None, "--set", help="key=v1,v2,... (product over all --set)."
    ),
    label: str = typer.Option("", "--label", help="Sweep label (directory under runs/<case>/)."),
    names: Optional[list[str]] = typer.Option(
        None, "--names", help="KEY=n1,n2,...: short run label for each value of a swept KEY."
    ),
    dest: str = typer.Option(
        "", "--dest", help="Parent of the sweep directory (default runs/<case>)."
    ),
    job: Optional[list[str]] = typer.Option(
        None, "--job", help="key=value for the [job] of every point (walltime, processes, ...)."
    ),
    why: str = typer.Option("", "--why"),
    apply: bool = typer.Option(False, "--apply", help="Create the runs."),
    submit: bool = typer.Option(False, "--submit", help="Submit after --apply."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Only the first N points."),
    tags: Optional[list[str]] = typer.Option(None, "--tag"),
    created_by: str = typer.Option("", "--created-by"),
    as_json: bool = typer.Option(False, "--json"),
    yes: bool = typer.Option(False, "-y", "--yes"),
) -> None:
    """Preview (default) or create (--apply) a parameter product."""
    from runops.ops.create import (
        CreateRequest,
        apply_sweep,
        parse_job,
        parse_sweep_names,
        parse_sweep_sets,
        plan_sweep,
    )

    if submit and not apply:
        raise UsageError("--submit requires --apply")
    project = _project()
    axes = parse_sweep_sets(sets or [])
    plan = plan_sweep(
        project,
        case,
        axes,
        sweep_label=label,
        limit=limit,
        dest=dest,
        names=parse_sweep_names(names or [], axes),
        job=parse_job(job or []),
    )
    _info([line for line in [plan.case.uncopied_note()] if line], as_json)
    if as_json and not apply:
        _print_json(
            {
                "case": case,
                "sweep": plan.sweep_label,
                "parent": project.rel(plan.parent),
                "points": [
                    {"ref": p.ref, "label": p.label, "values": p.values} for p in plan.points
                ],
                "core_hours": plan.core_hours,
                "job": plan.job,
            }
        )
        return
    if not as_json:
        table = Table(
            "point",
            *(plan.points[0].values.keys() if plan.points else []),
            "label",
            box=None,
        )
        for p in plan.points:
            table.add_row(p.ref, *(escape(str(v)) for v in p.values.values()), escape(p.label))
        _print_table(table)
        out.print(
            f"{len(plan.points)} runs -> {project.rel(plan.parent)}/  "
            f"(~{plan.core_hours:.1f} core-hours)"
        )
        overridden = {k: v for k, v in plan.job.items() if plan.case.job.get(k) != v}
        if overridden:
            out.print(
                "  job vs case: "
                + ", ".join(
                    f"{k} {plan.case.job.get(k, '-')} -> {v}" for k, v in overridden.items()
                ),
                markup=False,
            )
    if not apply:
        out.print("preview only; add --apply to create")
        return
    if submit:
        _confirm(
            f"Create and submit {len(plan.points)} runs (~{plan.core_hours:.1f} core-hours)?",
            yes,
        )
    request = CreateRequest(case=case, why=why, tags=tags or [], created_by=created_by or _actor())
    result = apply_sweep(project, plan, request)
    _warn(result.warnings)
    if not as_json:
        _print_created(project, result.manifests, result.changes)
    submitted = _submit_each(project, result.manifests, quiet=as_json) if submit else []
    if as_json:
        _print_json([m.to_summary(project.root) for m in result.manifests])
    if not _all_submitted(submitted):
        raise typer.Exit(1)


# ---------------------------------------------------------------------------
# jobs
# ---------------------------------------------------------------------------


@app.command("submit", rich_help_panel=CREATE)
def submit_cmd(
    runs: Optional[list[str]] = typer.Argument(None, help="Runs (or a directory with --all)."),
    all_runs: bool = typer.Option(
        False, "--all", help="Submit every created run under DIR (default runs/)."
    ),
    partition: str = typer.Option("", "--partition", "-p"),
    qos: str = typer.Option("", "--qos"),
    group: str = typer.Option("", "--group", help="Override the PBS group_list."),
    afterok: str = typer.Option("", "--afterok", help="Start after this job id succeeds."),
    dependency: str = typer.Option(
        "",
        "--dependency",
        help="Scheduler dependency, e.g. afterok:123 (recorded on the attempt).",
    ),
    force: bool = typer.Option(
        False, "--force", help="Submit even when the adapter's input check reports problems."
    ),
    yes: bool = typer.Option(False, "-y", "--yes"),
    as_json: bool = typer.Option(
        False, "--json", help="Print id, job_id, result, status and error for each run."
    ),
) -> None:
    """Generate job.sh and submit created runs (one failure does not stop the rest)."""
    from runops.ops.submit import SubmitOptions, dependency_spec, estimate_core_hours

    project = _project()
    depends = dependency_spec(afterok, dependency, scheduler=project.config.site.scheduler)
    say = err if as_json else out  # with --json, stdout holds only the JSON
    if all_runs:
        if runs and len(runs) > 1:
            raise UsageError("--all takes at most one DIR")
        under = project.runs_subdir(runs[0]) if runs else project.runs_dir
        targets = [
            m
            for m in project.iter_runs(under)
            if m.status == RunState.CREATED and "_archive" not in m.run_dir.parts
        ]
        if not targets:
            if as_json:
                _print_json([])
            else:
                out.print("no created runs")
            return
        hours = estimate_core_hours(project, targets)
        for m in targets:
            say.print(f"  {m.id}  {project.rel(m.run_dir)}")
        _confirm(f"Submit {len(targets)} runs (~{hours:.1f} core-hours)?", yes)
    else:
        targets = _resolve(project, runs or [])
        if len(targets) > 1:
            hours = estimate_core_hours(project, targets)
            _confirm(f"Submit {len(targets)} runs (~{hours:.1f} core-hours)?", yes)
    options = SubmitOptions(
        partition=partition, qos=qos, dependency=depends, group=group, force=force
    )
    results = _submit_each(project, targets, options, quiet=as_json)
    if as_json:
        _print_json([r.__dict__ for r in results])
    if not _all_submitted(results):
        raise typer.Exit(1)


@app.command(rich_help_panel=CREATE)
def cancel(
    runs: list[str] = typer.Argument(...),
    why: str = typer.Option(
        "", "--why", help="Reason, recorded as a note (e.g. 'wrong input; replaced by ...')."
    ),
    yes: bool = typer.Option(False, "-y", "--yes"),
) -> None:
    """Cancel submitted/running runs."""
    from runops.ops.submit import cancel_run

    project = _project()
    targets = _resolve(project, runs)
    _confirm("Cancel " + ", ".join(f"{m.id} (job {m.job_id})" for m in targets) + "?", yes)
    for m in targets:
        cancel_run(project, m, why=why, by=_actor())
        out.print(f"cancelled {m.id}")


@app.command(rich_help_panel=CREATE)
def retry(
    run: str = typer.Argument(...),
    submit: bool = typer.Option(False, "--submit"),
    yes: bool = typer.Option(False, "-y", "--yes"),
) -> None:
    """Reset a failed/cancelled run to created (work/ is kept)."""
    from runops.ops.submit import cancel_reason, retry_run

    project = _project()
    m = project.resolve_run(run)
    reason = cancel_reason(m)
    if reason:
        # Someone cancelled it on purpose (e.g. to fix and replace it); do not revive it silently.
        _confirm(f"{m.id} was cancelled: {reason}. Retry anyway?", yes)
    retry_run(project, m)
    out.print(f"{m.id} -> created")
    if submit and not _all_submitted(_submit_each(project, [m])):
        raise typer.Exit(1)


def _waiting(summary: dict[str, Any]) -> str:
    """`` (QOSGrpCpuLimit)`` for a queued run; a Dependency reason also names the dependency."""
    reason = summary.get("pending_reason", "")
    if summary["status"] != "submitted" or not reason:
        return ""
    if reason.startswith("Dependency") and summary.get("dependency"):
        reason += f": {summary['dependency']}"
    return f" ({reason})"


def _status_table(project: Project, manifests: list[Manifest], *, brief: bool = False) -> Table:
    from runops.ops.listing import relative_age
    from runops.ops.progress import format_progress

    columns = ["id", "status", "label", "case", "sweep", "created", "elapsed", "progress"]
    if not brief:
        columns += ["note", "why"]
    table = Table(*columns, box=None)
    for m in manifests:
        s = m.to_summary(project.root)
        color = {
            "completed": "green",
            "failed": "red",
            "running": "cyan",
            "submitted": "cyan",
            "cancelled": "yellow",
        }.get(s["status"], "")
        status = f"[{color}]{s['status']}[/]" if color else s["status"]
        scheduler_state = s.get("pbs_state") or s.get("local_state") or s["slurm_state"]
        if s["status"] == "failed" and scheduler_state not in ("", "FAILED", "UNKNOWN"):
            status += f" ({scheduler_state})"
        status += escape(_waiting(s))
        elapsed = s["elapsed"]
        if elapsed and s["walltime_used"] is not None:
            elapsed += f" ({s['walltime_used']:.0%})"
        if s["scratch"]:
            status += " [dim](scratch)[/]"
        if s["pinned"]:
            status += " [dim](pinned)[/]"
        if s["superseded_by"]:
            status += f" [dim](-> {', '.join(s['superseded_by'])})[/]"
        row = [
            s["id"],
            status,
            escape(s["label"]),
            escape(s["case"]),
            escape(s["sweep"]),
            relative_age(s["created_at"]),
            elapsed,
            escape(format_progress(s["progress"])),
        ]
        if not brief:
            row += [escape(s["last_note"][:60]), escape(s["why"][:60])]
        table.add_row(*row)
    return table


@app.command(rich_help_panel=MONITOR)
def status(
    runs: Optional[list[str]] = typer.Argument(None),
    brief: bool = typer.Option(
        False, "--brief", help="Leave out params, why, notes and the note/why columns."
    ),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Show manifest state. Without RUN: active runs."""
    from runops.manifest import ACTIVE_STATES

    project = _project()
    targets = (
        _resolve(project, runs)
        if runs
        else [m for m in project.iter_runs() if m.status in ACTIVE_STATES]
    )
    if as_json:
        data = []
        for m in targets:
            s = m.to_summary(project.root, brief=brief)
            if not brief:
                s.update(
                    {
                        "params": m.params,
                        "job": {k: v for k, v in m.job.items() if k != "attempts"},
                        "notes": m.notes,
                    }
                )
            data.append(s)
        _print_json(data)
        return
    _print_table(_status_table(project, targets, brief=brief))


@app.command("sync", rich_help_panel=MONITOR)
def sync_cmd(
    runs: Optional[list[str]] = typer.Argument(None),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Update submitted/running runs from the scheduler."""
    from runops.ops.sync import sync_all

    project = _project()
    targets = _resolve(project, runs) if runs else None
    results = sync_all(project, targets)
    if as_json:
        _print_json([r.__dict__ for r in results])
        return
    if not results:
        out.print("no active runs")
    for r in results:
        change = f"{r.before} -> {r.after}" if r.before != r.after else r.after
        extra = f"  ({escape(r.message)})" if r.message else ""
        out.print(f"{r.run_id}  {change}  {r.pbs_state or r.local_state or r.slurm_state}{extra}")


@app.command(rich_help_panel=MONITOR)
def log(
    run: str = typer.Argument(...),
    stderr: bool = typer.Option(False, "--err", help="Show stderr instead of stdout."),
    lines: int = typer.Option(50, "-n", help="Number of lines (0 = all)."),
    follow: bool = typer.Option(False, "-f", "--follow"),
) -> None:
    """Show the latest job's stdout/stderr."""
    from runops.ops.sync import read_log

    project = _project()
    m = project.resolve_run(run)
    path, text = read_log(m, stderr=stderr, lines=lines)
    err.print(f"[dim]{project.rel(path)}[/]")
    if follow:
        raise typer.Exit(subprocess.call(["tail", "-n", str(lines or 50), "-f", str(path)]))
    out.print(text, markup=False)


@app.command("list", rich_help_panel=MONITOR)
def list_cmd(
    path: Optional[Path] = typer.Argument(None, help="Limit to runs under this directory."),
    show_all: bool = typer.Option(False, "--all", help="Include old terminal runs."),
    since: str = typer.Option(
        "", "--since", help="Recent window, e.g. 30d (default from runops.toml)."
    ),
    cases: Optional[list[str]] = typer.Option(None, "--case"),
    sweeps: Optional[list[str]] = typer.Option(None, "--sweep"),
    statuses: Optional[list[str]] = typer.Option(None, "--status"),
    tags: Optional[list[str]] = typer.Option(None, "--tag"),
    scratch: bool = typer.Option(False, "--scratch", help="Also show scratch runs."),
    archived: bool = typer.Option(False, "--archived", help="Also show archived runs."),
    brief: bool = typer.Option(
        False, "--brief", help="Leave out params, why and notes (small JSON, short table)."
    ),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List active and recent runs."""
    from runops.ops.listing import ListFilter, select_runs

    project = _project()
    for s in statuses or []:
        if s not in {state.value for state in RunState}:
            raise UsageError(f"unknown status {s!r}")
    flt = ListFilter(
        path=project.runs_subdir(path) if path else None,
        show_all=show_all,
        since=parse_age(since) if since else None,
        cases=cases or [],
        sweeps=sweeps or [],
        statuses=statuses or [],
        tags=tags or [],
        scratch=scratch,
        archived=archived,
    )
    runs = select_runs(project, flt)
    if as_json:
        _print_json([m.to_summary(project.root, brief=brief) for m in runs])
        return
    if not runs:
        out.print("no runs (try --all, --scratch, --archived)")
        return
    _print_table(_status_table(project, runs, brief=brief))


@app.command(rich_help_panel=MONITOR)
def note(
    run: str = typer.Argument(...),
    text: Optional[str] = typer.Argument(None),
    by: str = typer.Option("", "--by"),
) -> None:
    """Append a note to a run, or show its notes."""
    from runops.ops.notes import add_note, read_notes

    project = _project()
    m = project.resolve_run(run)
    if text:
        add_note(m, text, by or _actor())
        out.print(f"noted on {m.id}")
        return
    data = read_notes(m)
    out.print(f"[bold]{m.id}[/] why: {escape(data['why'] or '-')}")
    for n in data["notes"]:
        out.print(f"  {n.get('at', '')} [{n.get('by', '')}] {n.get('text', '')}", markup=False)
    if data["notes_md"]:
        out.print("--- notes.md ---")
        out.print(data["notes_md"], markup=False)


@app.command(rich_help_panel=ORGANIZE)
def pin(
    run: str = typer.Argument(...),
    off: bool = typer.Option(False, "--off", help="Unpin."),
    reason: str = typer.Option("", "--reason", help="Recorded as a note."),
) -> None:
    """Pin a run so list always shows it and tidy/delete never touch it."""
    project = _project()
    m = project.resolve_run(run)
    m.run["pinned"] = not off
    if reason:
        m.add_note(("unpin: " if off else "pin: ") + reason, _actor())
    m.save()
    out.print(f"{m.id} {'unpinned' if off else 'pinned'}")


# ---------------------------------------------------------------------------
# lifecycle
# ---------------------------------------------------------------------------


@app.command(rich_help_panel=ORGANIZE)
def archive(
    runs: Optional[list[str]] = typer.Argument(
        None, help="Runs, or directories under runs/ (a series)."
    ),
    older_than: str = typer.Option(
        "", "--older-than", help="Archive completed runs older than this (e.g. 90d)."
    ),
    superseded_by: str = typer.Option(
        "",
        "--superseded-by",
        help="Run or series directory that replaces these runs; recorded in each manifest.",
    ),
    why: str = typer.Option("", "--why", help="Reason, recorded in each run's notes."),
    yes: bool = typer.Option(False, "-y", "--yes"),
) -> None:
    """Move created or finished runs to runs/_archive/ (same relative path)."""
    from datetime import datetime

    from runops.ops.tidy import ArchivePlan, archive_runs, plan_archive

    project = _project()
    if superseded_by and not why:
        raise UsageError("--superseded-by needs --why")
    if older_than:
        if runs or superseded_by:
            raise UsageError("give RUNs or --older-than, not both")
        cutoff = datetime.now().astimezone() - parse_age(older_than)
        plan = ArchivePlan(
            targets=[
                m
                for m in project.iter_runs()
                if m.status == RunState.COMPLETED
                and not m.pinned
                and (m.created_datetime() or cutoff) < cutoff
            ]
        )
    else:
        plan = plan_archive(project, runs or [], superseded_by=superseded_by)
    for m, reason in plan.skipped:
        out.print(f"  skip {m.id}  {reason}  {project.rel(m.run_dir)}")
    if not plan.targets:
        out.print("nothing to archive")
        return
    for m in plan.targets:
        line = f"  {m.id}  {m.status.value}  {project.rel(m.run_dir)}"
        if m.id in plan.superseded_by:
            line += f"  -> {', '.join(plan.superseded_by[m.id])}"
        out.print(line)
    for directory in plan.analysis_dirs:
        dest = project.runs_dir / "_archive" / directory.relative_to(project.runs_dir)
        out.print(f"  analysis {project.rel(directory)} -> {project.rel(dest)}", markup=False)
    _confirm(f"Archive {len(plan.targets)} runs?", yes)
    archived = archive_runs(
        project,
        plan.targets,
        superseded_by=plan.superseded_by,
        why=why,
        by=_actor(),
        analysis_dirs=plan.analysis_dirs,
    )
    for run_id, dst in archived:
        out.print(f"archived {run_id} -> {project.rel(dst)}")
    for directory in plan.analysis_dirs:
        out.print(f"archived analysis {project.rel(directory)}", markup=False)


@app.command("mv", rich_help_panel=ORGANIZE)
def mv_cmd(
    runs: list[str] = typer.Argument(...),
    dest: str = typer.Option("", "--dest", help="New parent directory under runs/."),
    label: Optional[str] = typer.Option(
        None, "--label", help="New label (directory suffix); one RUN only. '' drops it."
    ),
    why: str = typer.Option("", "--why", help="Reason, recorded in the run's notes."),
) -> None:
    """Rename or move runs under runs/, keeping their ids, inputs and history."""
    from runops.ops.tidy import move_runs

    if not dest and label is None:
        raise UsageError("give --dest and/or --label")
    project = _project()
    targets = _resolve(project, runs)
    if label is not None and len(targets) > 1:
        raise UsageError("--label applies to one RUN; use --dest to move several")
    results = move_runs(project, targets, dest=dest, label=label, why=why, by=_actor())
    for r in results:
        out.print(f"moved {r.run_id}: {project.rel(r.src)} -> {project.rel(r.dst)}")
    _warn([w for r in results for w in r.warnings])


@app.command(rich_help_panel=ORGANIZE)
def restore(run: str = typer.Argument(...)) -> None:
    """Move an archived run back to where it was."""
    from runops.ops.tidy import restore_run

    project = _project()
    m = project.resolve_run(run)
    dst = restore_run(project, m)
    out.print(f"restored {m.id} -> {project.rel(dst)}")


@app.command(rich_help_panel=ORGANIZE)
def delete(
    runs: list[str] = typer.Argument(...),
    yes: bool = typer.Option(False, "-y", "--yes"),
) -> None:
    """Delete created/failed/cancelled or scratch runs."""
    from runops.ops.tidy import check_deletable, delete_run

    project = _project()
    targets = _resolve(project, runs)
    for m in targets:
        check_deletable(m)
        out.print(f"  {m.id}  {m.status.value}  {project.rel(m.run_dir)}")
    _confirm(f"Delete {len(targets)} run directories permanently?", yes)
    for m in targets:
        delete_run(project, m)
        out.print(f"deleted {m.id}")


@app.command(rich_help_panel=ORGANIZE)
def tidy(
    apply: bool = typer.Option(False, "--apply"),
    only: Optional[list[str]] = typer.Option(None, "--only", help="Restrict to a kind."),
    older_than: str = typer.Option(
        "",
        "--older-than",
        help="Use this age (e.g. 14d) for both thresholds instead of "
        "[defaults].tidy_failed_days / tidy_archive_days.",
    ),
    purge_work: Optional[list[str]] = typer.Option(
        None,
        "--purge-work",
        help="Empty work/ of completed RUN (keeps adapter keep patterns).",
    ),
    as_json: bool = typer.Option(False, "--json"),
    yes: bool = typer.Option(False, "-y", "--yes"),
) -> None:
    """List cleanup candidates; --apply performs them."""
    from runops.ops.tidy import (
        KINDS,
        apply_candidates,
        find_candidates,
    )
    from runops.ops.tidy import (
        purge_work as do_purge,
    )

    project = _project()
    if purge_work:
        targets = _resolve(project, purge_work)
        _confirm("Delete work/ contents of " + ", ".join(m.id for m in targets) + "?", yes)
        for m in targets:
            removed = do_purge(project, m)
            out.print(f"{m.id}: removed {len(removed)} files from work/")
        return
    for kind in only or []:
        if kind not in KINDS:
            raise UsageError(f"unknown kind {kind!r}; known: {', '.join(KINDS)}")
    override = parse_age(older_than) if older_than else None
    candidates = find_candidates(project, failed_after=override, archive_after=override)
    if only:
        candidates = [c for c in candidates if c.kind in only]
    if as_json and not apply:
        _print_json([c.__dict__ for c in candidates])
        return
    if not candidates:
        out.print("nothing to tidy")
        return
    table = Table("kind", "target", "path", "reason", box=None)
    for c in candidates:
        table.add_row(c.kind, escape(c.target), escape(c.path), escape(c.reason))
    _print_table(table)
    if not apply:
        out.print("preview only; add --apply (optionally --only KIND) to perform")
        return
    _confirm(f"Apply {len(candidates)} actions?", yes)
    report = apply_candidates(project, candidates)
    for item in report.applied:
        out.print(f"done {item}")
    for item in report.errors:
        err.print(f"[red]error:[/] {escape(str(item))}")
    if report.errors:
        raise typer.Exit(1)


# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    try:
        code = app(args=argv, standalone_mode=False)
    except RunopsError as exc:
        err.print(f"[red]error:[/] {escape(str(exc))}")
        sys.exit(exc.exit_code)
    except typer.Exit as exc:
        sys.exit(exc.exit_code)
    except typer.Abort:
        err.print("aborted")
        sys.exit(1)
    except Exception as exc:
        # Usage errors from typer's click (vendored in newer typer, so match by shape).
        show = getattr(exc, "show", None)
        if callable(show) and isinstance(getattr(exc, "exit_code", None), int):
            show()
            sys.exit(int(exc.exit_code) or 2)  # type: ignore[attr-defined]
        raise
    if isinstance(code, int) and code:
        sys.exit(code)
