"""``new``, ``new --from``, ``sweep``, ``case new`` (SPEC §5, §7.3, §7.6)."""

from __future__ import annotations

import contextlib
import copy
import fnmatch
import itertools
import shutil
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from runops.adapters.base import RuntimeInfo, by_depth, exe_str
from runops.adapters.registry import optional
from runops.case import (
    CASE_FILE,
    JOB_KEYS,
    Case,
    changed_keys,
    core_hours,
    list_case_names,
    load_case,
    make_label,
    slugify,
)
from runops.errors import RunError, UsageError
from runops.manifest import MANIFEST_FILE, SCHEMA_VERSION, Manifest
from runops.ops.common import SimContext, input_problems, resolve_dest, sim_context
from runops.ops.submit import write_job_for
from runops.project import ARCHIVE_DIR, SCRATCH_DIR, Project
from runops.runtime import resolve_runtime
from runops.util import (
    hash_file,
    hash_tree,
    load_toml,
    move_noreplace,
    now_iso,
    parse_value,
    tomllib,
)

SHOWN_INPUT_CHANGES = 10


@dataclass
class RunSpec:
    params: dict[str, Any]
    changed: list[str]
    label: str
    parent: Path
    sweep: str = ""
    job: dict[str, Any] = field(default_factory=dict)
    job_changed: list[str] = field(default_factory=list)
    input_changes: list[str] = field(default_factory=list)  # set for a run derived from another
    input_change_keys: list[str] = field(default_factory=list)  # their keys (or file names)


@dataclass
class CreateRequest:
    case: str
    sets: dict[str, Any] = field(default_factory=dict)
    why: str = ""
    label: str = ""
    tags: list[str] = field(default_factory=list)
    scratch: bool = False
    dest: str = ""
    created_by: str = "human"
    from_run: str = ""
    continue_run: bool = False
    job: dict[str, Any] = field(default_factory=dict)  # --job overrides of [job]
    job_from_case: bool = False  # with --from: take [job] from the case, not the source run


@dataclass
class CreateResult:
    manifests: list[Manifest]
    warnings: list[str]
    changes: list[str] = field(default_factory=list)  # input and resource differences, shown
    info: list[str] = field(default_factory=list)  # facts worth a line, not warnings


@dataclass
class SweepPoint:
    ref: str
    params: dict[str, Any]
    values: dict[str, Any]
    label: str


@dataclass
class SweepPlan:
    case: Case
    sweep_label: str
    parent: Path
    points: list[SweepPoint]
    core_hours: float
    job: dict[str, Any] = field(default_factory=dict)


def parse_sets(items: list[str]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for item in items:
        key, sep, raw = item.partition("=")
        key = key.strip()
        if not sep or not key:
            raise UsageError(f"--set expects key=value, got {item!r}")
        if key in result:
            raise UsageError(f"--set {key} given more than once")
        result[key] = parse_value(raw.strip())
    return result


def parse_job(items: list[str]) -> dict[str, Any]:
    """``--job key=value``: a run's own ``[job]`` values (walltime, processes, ...)."""
    result: dict[str, Any] = {}
    for item in items:
        key, sep, raw = item.partition("=")
        key = key.strip()
        if not sep or not key:
            raise UsageError(f"--job expects key=value, got {item!r}")
        if key not in JOB_KEYS:
            raise UsageError(f"--job {key}: not a job key ({', '.join(sorted(JOB_KEYS))})")
        if key in result:
            raise UsageError(f"--job {key} given more than once")
        value = parse_value(raw.strip())
        # A walltime such as 72:00:00 is not a TOML literal; it is always text.
        result[key] = str(value) if key == "walltime" else value
    return result


def _job_keys(job: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in job.items() if k in JOB_KEYS}


def _flat(value: Any, prefix: str = "") -> dict[str, Any]:
    """The leaves of a TOML document under dotted keys, arrays of tables by index."""
    items: Iterable[tuple[Any, Any]]
    if isinstance(value, dict):
        items = value.items()
    elif isinstance(value, list) and any(isinstance(x, dict) for x in value):
        items = enumerate(value)
    else:
        return {prefix: value}
    flat: dict[str, Any] = {}
    for key, item in items:
        flat.update(_flat(item, f"{prefix}.{key}" if prefix else str(key)))
    return flat


def _input_values(input_dir: Path) -> dict[tuple[str, str], Any]:
    """What a run's input files say: ``(file, dotted key)`` for TOML, ``(file, "")`` otherwise."""
    values: dict[tuple[str, str], Any] = {}
    for path in sorted(p for p in input_dir.rglob("*") if p.is_file()):
        rel = path.relative_to(input_dir).as_posix()
        document = None
        if path.suffix == ".toml":
            with contextlib.suppress(tomllib.TOMLDecodeError, UnicodeDecodeError):
                document = load_toml(path)
        if document is None:
            values[(rel, "")] = hash_file(path)
        else:
            values.update({(rel, key): value for key, value in _flat(document).items()})
    return values


def _differing(
    before: dict[tuple[str, str], Any], after: dict[tuple[str, str], Any]
) -> list[tuple[str, str]]:
    return sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


def _input_changes(
    before: dict[tuple[str, str], Any],
    after: dict[tuple[str, str], Any],
    explained: set[str],
) -> list[tuple[str, str]]:
    """What differs between two runs' inputs, leaving out the keys in *explained*:
    (key or file name, line to show)."""
    changes = []
    for key in _differing(before, after):
        rel, name = key
        if not name:
            changes.append((rel, rel))
        elif not any(name == k or name.startswith(f"{k}.") for k in explained):
            old, new = (repr(side[key]) if key in side else "-" for side in (before, after))
            changes.append((name, f"{name}: {old} -> {new}"))
    return changes


def _diff(label: str, before: dict[str, Any], after: dict[str, Any]) -> str:
    keys = [k for k in after if before.get(k) != after[k]]
    keys += [k for k in before if k not in after]
    if not keys:
        return ""
    parts = [f"{k} {before.get(k, '-')} -> {after.get(k, '-')}" for k in keys]
    return f"{label}: " + ", ".join(parts)


def parse_sweep_sets(items: list[str]) -> dict[str, list[Any]]:
    axes: dict[str, list[Any]] = {}
    for item in items:
        key, sep, raw = item.partition("=")
        key = key.strip()
        if not sep or not key:
            raise UsageError(f"--set expects key=v1,v2,..., got {item!r}")
        if key in axes:
            raise UsageError(f"--set {key} given more than once")
        values = [parse_value(v.strip()) for v in _split_values(raw)]
        if not values:
            raise UsageError(f"--set {key}: no values")
        axes[key] = values
    if not axes:
        raise UsageError("sweep needs at least one --set key=v1,v2,...")
    return axes


def parse_sweep_names(items: list[str], axes: dict[str, list[Any]]) -> dict[str, list[str]]:
    """``--names KEY=n1,n2,...``: a short label for each value of a swept KEY."""
    names: dict[str, list[str]] = {}
    for item in items:
        key, sep, raw = item.partition("=")
        key = key.strip()
        if not sep or not key:
            raise UsageError(f"--names expects KEY=n1,n2,..., got {item!r}")
        if key not in axes:
            raise UsageError(f"--names {key}: not a swept key ({', '.join(axes)})")
        if key in names:
            raise UsageError(f"--names {key} given more than once")
        values = [slugify(v.strip(), 80) for v in raw.split(",")]
        if len(values) != len(axes[key]):
            raise UsageError(f"--names {key}: {len(values)} names for {len(axes[key])} values")
        if not all(values) or len(set(values)) != len(values):
            raise UsageError(f"--names {key}: names must be non-empty and distinct")
        names[key] = values
    return names


def _split_values(raw: str) -> list[str]:
    parts, depth, current = [], 0, ""
    for char in raw:
        if char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    parts.append(current)
    return [p for p in parts if p.strip()]


def _dest_parent(project: Project, case: Case, dest: str, scratch: bool) -> Path:
    if scratch and not dest:
        return project.runs_dir / SCRATCH_DIR
    return resolve_dest(project, dest or case.name)


def _beside(project: Project, source: Manifest) -> Path | None:
    """The source run's directory under ``runs/``, unless it is archived or scratch."""
    parent = source.run_dir.resolve().parent
    runs = project.runs_dir.resolve()
    if parent != runs and runs not in parent.parents:
        return None
    first = parent.relative_to(runs).parts[:1]
    if first and first[0] in (ARCHIVE_DIR, SCRATCH_DIR):
        return None
    return parent


def create_run(project: Project, request: CreateRequest) -> CreateResult:
    """Create one run from a case, or derived from another run (``--from``)."""
    source: Manifest | None = None
    if request.from_run:
        source = project.resolve_run(request.from_run)
        case_name = source.case
    else:
        case_name = request.case
    if not case_name:
        raise UsageError("a CASE (or --from RUN) is required")
    case = load_case(project.cases_dir, case_name)
    if request.continue_run and source is None:
        raise UsageError("--continue requires --from RUN")

    base = dict(case.params)
    params = dict(source.params if source else case.params)
    params.update(request.sets)
    changed = changed_keys(base, params)
    if request.label:
        label = slugify(request.label, project.config.defaults.label_max_length)
    else:
        label = make_label(changed, params, case.aliases, project.config.defaults.label_max_length)
        if request.continue_run:
            label = slugify(
                f"{label or source.id if source else label}-cont",
                project.config.defaults.label_max_length,
            )
    # A derived run keeps the resources of its source, so a change of processes or
    # walltime does not need an edit of the case; --job overrides single values. Keys
    # only the case has (e.g. modules added later) still come from the case.
    if source is not None and not request.job_from_case:
        job = {**case.job, **_job_keys(source.job)}
    else:
        job = dict(case.job)
    job.update(request.job)
    parent = _dest_parent(project, case, request.dest, request.scratch)
    if source is not None and not request.dest and not request.scratch:
        # A derived or continued run sits beside its source, so one series (e.g. the
        # restarts of one calculation) stays in one directory.
        parent = _beside(project, source) or parent
    spec = RunSpec(
        params=params,
        changed=changed,
        label=label,
        parent=parent,
        job=job,
        job_changed=[k for k in job if case.job.get(k) != job[k]],
    )
    result = _materialize(project, case, [spec], request, source=source)
    result.info += [line for line in [case.uncopied_note()] if line]
    if source is not None:
        against = f"vs {source.id}"
        result.changes += [
            line
            for line in (
                _diff(f"params {against}", source.params, params),
                _diff(f"job {against}", _job_keys(source.job), job),
            )
            if line
        ]
    else:
        line = _diff("job vs case", dict(case.job), job)
        if line:
            result.changes.append(line)
    extra = result.manifests[0].continue_extra
    if source is not None and extra:
        patterns = continuation_patterns(sim_context(project, case.simulator))
        listed = f"the adapter's continuation keys ({', '.join(patterns)})"
        if not patterns:
            listed = "the continuation keys (the adapter lists none, so every change counts)"
        result.warnings.append(
            f"{result.manifests[0].id} continues {source.id} but also changes {', '.join(extra)}, "
            f"beyond {listed}; recorded as a continuation with changes (origin.continue_extra)"
        )
    if source is not None and spec.input_changes:
        # Inputs come from the case as it is now, not as it was for the source.
        shown = "; ".join(spec.input_changes[:SHOWN_INPUT_CHANGES])
        hidden = len(spec.input_changes) - SHOWN_INPUT_CHANGES
        more = f"; and {hidden} more" if hidden > 0 else ""
        result.warnings.append(
            f"case {case.name!r} input files changed since {source.id} was created; "
            f"{result.manifests[0].id} differs from it beyond the params in: {shown}{more}"
        )
    return result


def plan_sweep(
    project: Project,
    case_name: str,
    axes: dict[str, list[Any]],
    *,
    sweep_label: str = "",
    limit: int | None = None,
    dest: str = "",
    names: dict[str, list[str]] | None = None,
    job: dict[str, Any] | None = None,
) -> SweepPlan:
    case = load_case(project.cases_dir, case_name)
    run_job = {**case.job, **(job or {})}
    keys = list(axes)
    names = names or {}
    combos = list(itertools.product(*(range(len(axes[k])) for k in keys)))
    if limit is not None:
        combos = combos[: max(limit, 0)]
    base_parent = _dest_parent(project, case, dest, False)
    if not sweep_label:
        day = datetime.now().astimezone().strftime("%Y%m%d")
        n = 1
        while (base_parent / f"sweep-{day}-{n:02d}").exists():
            n += 1
        sweep_label = f"sweep-{day}-{n:02d}"
    sweep_label = slugify(sweep_label, 80)
    parent = base_parent / sweep_label
    points: list[SweepPoint] = []
    for i, combo in enumerate(combos, start=1):
        params = dict(case.params)
        values = {k: axes[k][j] for k, j in zip(keys, combo, strict=True)}
        point_names = {k: names[k][j] for k, j in zip(keys, combo, strict=True) if k in names}
        params.update(values)
        points.append(
            SweepPoint(
                ref=f"p{i:04d}",
                params=params,
                values=values,
                label=make_label(
                    keys,
                    params,
                    case.aliases,
                    project.config.defaults.label_max_length,
                    point_names,
                ),
            )
        )
    hours = 0.0
    if points:
        hours = core_hours(run_job, project.config.site.resource_style) * len(points)
    return SweepPlan(case, sweep_label, parent, points, hours, run_job)


def apply_sweep(project: Project, plan: SweepPlan, request: CreateRequest) -> CreateResult:
    if not plan.points:
        raise UsageError("sweep has no points")
    specs = [
        RunSpec(
            params=p.params,
            changed=list(p.values),
            label=p.label,
            parent=plan.parent,
            sweep=plan.sweep_label,
            job=dict(plan.job),
            job_changed=[k for k in plan.job if plan.case.job.get(k) != plan.job[k]],
        )
        for p in plan.points
    ]
    result = _materialize(project, plan.case, specs, request, source=None)
    line = _diff("job vs case", dict(plan.case.job), plan.job)
    if line:
        result.changes.append(line)
    return result


def _materialize(
    project: Project,
    case: Case,
    specs: list[RunSpec],
    request: CreateRequest,
    *,
    source: Manifest | None,
) -> CreateResult:
    ctx = sim_context(project, case.simulator)
    warnings = list(case.warnings) + list(project.config.warnings)
    runtime, runtime_warnings = resolve_runtime(project, ctx.sim, ctx.adapter)
    for spec in specs[:1]:
        warnings += _param_warnings(
            ctx, runtime, optional(ctx.adapter, "validate_params", [], spec.params) or []
        )
    warnings += runtime_warnings
    launcher = project.config.launcher(case.launcher)
    created: list[Manifest] = []
    existing = _hash_index(project)
    with project.id_lock():
        ids = project.next_run_ids(len(specs))
        staged: list[tuple[Path, Path, Manifest]] = []
        try:
            for run_id, spec in zip(ids, specs, strict=True):
                name = f"{run_id}--{spec.label}" if spec.label else run_id
                final = spec.parent / name
                if final.exists():
                    raise UsageError(f"{final} already exists")
                # Stage beside the target so the final rename stays on one filesystem.
                stage = spec.parent / f".{name}.staging"
                manifest = _populate(
                    project,
                    case,
                    ctx,
                    runtime,
                    spec,
                    request,
                    run_id,
                    stage,
                    final,
                    source,
                )
                manifest.data["launcher"] = {"name": launcher.name}
                manifest.save()
                warnings += _duplicate_warnings(manifest, existing)
                staged.append((stage, final, manifest))
            for stage, final, _manifest in staged:
                move_noreplace(stage, final)
                moved = Manifest.load(final / MANIFEST_FILE)
                write_job_for(project, moved, ctx=ctx)
                project.update_index(moved.id, final)
                created.append(moved)
        except BaseException:
            for run_id, spec in zip(ids, specs, strict=True):
                for leftover in spec.parent.glob(f".{run_id}*.staging"):
                    shutil.rmtree(leftover, ignore_errors=True)
            raise
    for m in created:
        warnings += [
            f"{m.id}: {p} (`runo submit` refuses this run; make a corrected one)"
            for p in input_problems(ctx, m)
        ]
    return CreateResult(created, warnings)


def flat_params(value: Any, prefix: str = "") -> dict[str, Any]:
    """Params as dotted keys: ``jobcon.nstep``, ``species.0.wp``.

    Params come flat (``--set plasma.wc``), as nested tables (``jobcon = {nstep = ...}``) or with
    ``species[0].wp`` indices; all three come out the same. A list of tables is indexed, any
    other list is one value.
    """
    if isinstance(value, dict):
        # The order toml_override applies them in, so the result matches the rendered input.
        items = [(str(k).replace("[", ".").replace("]", ""), v) for k, v in by_depth(value)]
    elif isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        items = [(str(i), v) for i, v in enumerate(value)]
    else:
        return {prefix: value}
    out: dict[str, Any] = {}
    for key, sub in items:
        out.update(flat_params(sub, f"{prefix}.{key}" if prefix else key))
    return out


_UNSET = object()


def _continuation(
    ctx: SimContext, parent: dict[str, Any], params: dict[str, Any], input_keys: list[str]
) -> dict[str, Any]:
    """``origin`` fields of a ``--continue`` run: the keys it changes beyond the adapter's
    ``continuation_keys`` (empty for a plain continuation). *input_keys* are the input values
    (or files) the case changed since the parent was made; they count like params."""
    patterns = continuation_patterns(ctx)
    a, b = flat_params(parent), flat_params(params)
    changed = {k for k in set(a) | set(b) if a.get(k, _UNSET) != b.get(k, _UNSET)}
    changed |= set(input_keys)
    extra = sorted(k for k in changed if not any(fnmatch.fnmatchcase(k, p) for p in patterns))
    return {"continued": True, "continue_extra": extra}


def continuation_patterns(ctx: SimContext) -> list[str]:
    """The adapter's ``continuation_keys`` (a lone string counts as one pattern)."""
    try:
        found = optional(ctx.adapter, "continuation_keys", []) or []
    except Exception as exc:
        raise RunError(f"adapter {ctx.sim.adapter} continuation_keys failed: {exc}") from exc
    return [found] if isinstance(found, str) else [str(p) for p in found]


def _param_warnings(ctx: SimContext, runtime: RuntimeInfo, messages: list[Any]) -> list[str]:
    """Adapter validation messages, labelled with the adapter version that judged them."""
    if not messages:
        return []
    resolved = ctx.resolved
    judge = " ".join(
        x for x in (f"adapter {ctx.sim.adapter}", resolved.distribution, resolved.version) if x
    )
    out = [f"{judge}: {m}" for m in messages]
    mode = runtime.resolver_mode or ctx.sim.resolver_mode
    if mode != "package":
        # The executable does not come from the adapter's package, so it may be newer
        # than the schema the adapter checks against.
        build = runtime.git_commit[:12] or exe_str(runtime.executable) or mode
        out.append(
            f"these checks use the schema of {judge}, while runs use a {mode} executable "
            f"({build}); a key it calls unknown may be valid for that executable. "
            "Check with the simulator's own preflight, or update the package."
        )
    return out


def _hash_index(project: Project) -> dict[str, list[tuple[str, str]]]:
    """input_hash -> [(run id, exe_hash)] over every run, archived included."""
    index: dict[str, list[tuple[str, str]]] = {}
    for m in project.iter_runs():
        input_hash = str(m.section("identity").get("input_hash", ""))
        if input_hash:
            exe_hash = str(m.section("simulator").get("exe_hash", ""))
            index.setdefault(input_hash, []).append((m.id, exe_hash))
    return index


def _duplicate_warnings(manifest: Manifest, index: dict[str, list[tuple[str, str]]]) -> list[str]:
    """Inform (never refuse) when a run repeats the inputs of an existing one (SPEC §1.2 #2)."""
    input_hash = str(manifest.section("identity").get("input_hash", ""))
    exe_hash = str(manifest.section("simulator").get("exe_hash", ""))
    same_exe = [rid for rid, h in index.get(input_hash, []) if h == exe_hash]
    other_exe = [rid for rid, h in index.get(input_hash, []) if h != exe_hash]
    out: list[str] = []
    if same_exe:
        out.append(
            f"{manifest.id}: same inputs and executable as {', '.join(same_exe)}; "
            "the result should be identical"
        )
    elif other_exe:
        out.append(f"{manifest.id}: same inputs as {', '.join(other_exe)} (different executable)")
    return out


def _populate(
    project: Project,
    case: Case,
    ctx: SimContext,
    runtime: RuntimeInfo,
    spec: RunSpec,
    request: CreateRequest,
    run_id: str,
    stage: Path,
    final: Path,
    source: Manifest | None,
) -> Manifest:
    if stage.exists():
        shutil.rmtree(stage)
    stage.parent.mkdir(parents=True, exist_ok=True)
    input_dir = stage / "input"
    input_dir.mkdir(parents=True)
    for name in ("work", "submit", "analysis"):
        (stage / name).mkdir()
    # Inputs always come from the case; a derived run inherits only params.
    for src, rel in case.input_sources():
        dst = input_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    recorded = str(source.section("origin").get("case_input_hash", "")) if source else ""
    case_moved = bool(recorded) and recorded != case.input_hash()
    rendered: dict[tuple[str, str], Any] = {}
    try:
        # Copies: an adapter that writes into a table must not change the recorded params.
        ctx.adapter.render_inputs(copy.deepcopy(spec.params), stage)
        if case_moved:
            rendered = _input_values(input_dir)
        if request.continue_run and source is not None:
            extend = getattr(ctx.adapter, "extend_inputs", None)
            if not callable(extend):
                raise UsageError(f"adapter {ctx.sim.adapter!r} does not support --continue")
            try:
                extend(source.run_dir, stage, copy.deepcopy(spec.params))
            except NotImplementedError:
                raise UsageError(
                    f"adapter {ctx.sim.adapter!r} does not support --continue"
                ) from None
    except (ValueError, KeyError, OSError) as exc:
        raise RunError(f"{run_id}: render_inputs failed: {exc}") from exc
    if case_moved and source is not None:
        values = _input_values(input_dir)
        # Keys the user set, or the adapter wrote to continue, are not case changes.
        explained = {
            k.replace("[", ".").replace("]", "") for k in changed_keys(source.params, spec.params)
        }
        explained |= {name for _, name in _differing(rendered, values) if name}
        changes = _input_changes(_input_values(source.run_dir / "input"), values, explained)
        spec.input_change_keys = [key for key, _ in changes]
        spec.input_changes = [line for _, line in changes]

    now = now_iso()
    run: dict[str, Any] = {
        "id": run_id,
        "label": spec.label,
        "status": "created",
        "created_at": now,
        "why": request.why,
        "scratch": request.scratch,
        "expires_at": "",
        "pinned": False,
        "tags": list(dict.fromkeys([*case.tags, *request.tags])),
    }
    if request.scratch:
        ttl = timedelta(days=project.config.defaults.scratch_ttl_days)
        run["expires_at"] = (datetime.now().astimezone() + ttl).isoformat(timespec="seconds")
    provenance = dict(optional(ctx.adapter, "collect_provenance", {}, runtime) or {})
    simulator = {
        "name": ctx.sim.name,
        "adapter": ctx.sim.adapter,
        "adapter_source": ctx.resolved.source,
        "adapter_version": ctx.resolved.version,
        "executable": exe_str(runtime.executable),
        "resolver_mode": runtime.resolver_mode or ctx.sim.resolver_mode,
        "package_version": runtime.package_version,
        "exe_hash": runtime.exe_hash,
        "git_commit": runtime.git_commit,
        "git_dirty": runtime.git_dirty,
        "build_dir": runtime.build_dir,
        **{k: v for k, v in provenance.items() if isinstance(v, (str, int, float, bool))},
    }
    continuation: dict[str, Any] = {"continued": False}
    if request.continue_run and source is not None:
        continuation = _continuation(ctx, source.params, spec.params, spec.input_change_keys)
    data: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "run": run,
        "path": {"run_dir": project.rel(final), "archived_from": "", "archived_at": ""},
        "origin": {
            "case": case.name,
            "sweep": spec.sweep,
            "parent_run": source.id if source else "",
            "case_input_hash": case.input_hash(),
            "created_by": request.created_by,
            **continuation,
        },
        "simulator": simulator,
        "job": {
            "scheduler": project.config.site.scheduler,
            "job_id": "",
            "attempt": 0,
            **spec.job,
        },
        "params": dict(spec.params),
        "variation": {
            "changed_keys": list(spec.changed),
            "job_changed_keys": list(spec.job_changed),
        },
        "identity": {"input_hash": hash_tree(input_dir)},
        "storage": {"work_purged_at": ""},
    }
    manifest = Manifest(stage / MANIFEST_FILE, data)
    manifest.save()
    return manifest


# ---- cases ------------------------------------------------------------


def new_case(project: Project, name: str, simulator: str, from_case: str = "") -> Path:
    """Scaffold ``cases/NAME``, or copy *from_case* (switching to *simulator* if given)."""
    name = name.strip()
    if not name or slugify(name, 200) != name:
        raise UsageError(f"invalid case name {name!r}; use letters, digits, . _ + -")
    target = project.cases_dir / name
    if target.exists():
        raise UsageError(f"{target} already exists")
    if from_case:
        src = load_case(project.cases_dir, from_case)
        if simulator:
            project.config.simulator(simulator)  # unknown names stop before any copy
        shutil.copytree(src.dir, target)
        _rewrite_case(target / CASE_FILE, name, simulator)
        return target
    if not simulator:
        if len(project.config.simulators) == 1:
            simulator = next(iter(project.config.simulators))
        else:
            raise UsageError("--simulator is required")
    ctx = sim_context(project, simulator)
    target.mkdir(parents=True)
    for filename, content in (optional(ctx.adapter, "case_template", {}) or {}).items():
        if filename == CASE_FILE:
            continue
        path = target / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    launcher = project.config.defaults.launcher
    (target / CASE_FILE).write_text(
        f"""[case]
name = "{name}"
simulator = "{simulator}"
{f'launcher = "{launcher}"' if launcher else '# launcher = "srun"'}
description = ""
tags = []

[job]
# partition = ""
walltime = "01:00:00"
# MPI style:      nodes = 1, ntasks = 4
# rsc / OpenMP:   processes = 1, threads = 8, cores = 8
# pre_commands = []

[params]
# "section.key" = value   # dotted keys override the base input file

# [naming.aliases]
# "section.key" = "short"
""",
        encoding="utf-8",
    )
    return target


def _rewrite_case(path: Path, name: str, simulator: str = "") -> None:
    """Set ``[case].name`` (and ``simulator`` when given) of a copied case, keeping comments."""
    import tomlkit

    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    case = doc.get("case")
    if case is None:
        case = tomlkit.table()
        doc["case"] = case
    case["name"] = name
    if simulator:
        case["simulator"] = simulator
    path.write_text(tomlkit.dumps(doc), encoding="utf-8")


def list_cases(project: Project) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in list_case_names(project.cases_dir):
        try:
            case = load_case(project.cases_dir, name)
        except UsageError as exc:
            rows.append({"name": name, "simulator": "", "description": f"error: {exc}"})
            continue
        rows.append(
            {
                "name": name,
                "simulator": case.simulator,
                "description": case.description,
                "params": len(case.params),
            }
        )
    return rows
