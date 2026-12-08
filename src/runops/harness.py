"""``AGENTS.md`` / ``CLAUDE.md`` generation (SPEC §10)."""

from __future__ import annotations

from pathlib import Path

from runops.project import Project

BEGIN = "<!-- runops:begin -->"
END = "<!-- runops:end -->"

COMMANDS = """\
The commands of most sessions. `runo --help` and the `runops-reference` skill have every
command and option (rename, archive, tidy, pin, setup and builds among them).

| command | effect |
|---|---|
| `runo context [--json]` | start here: active runs with progress, recent runs, analysis topics, LOG.md tail |
| `runo new CASE --why TEXT [--set k=v]... [--job k=v]... [--scratch]` | create one run |
| `runo new --from RUN --why TEXT [--set k=v]... [--continue]` | derive a run (keeps its params and [job]) |
| `runo sweep CASE --set k=v1,v2 [--apply]` | preview / create a parameter product |
| `runo submit RUN... [--dependency afterok:JOBID]` | submit created runs |
| `runo sync` / `runo list [--status S]` / `runo log RUN [--err]` | refresh state from the scheduler / list runs / read job logs |
| `runo note RUN "text"` | append an observation to a run |
| `runo cancel RUN --why T` / `runo retry RUN` | stop a job / reset failed or cancelled to created |"""


def render_block(project: Project) -> str:
    sims = (
        "\n".join(
            f"- `{name}`: adapter `{sim.adapter}`, resolver `{sim.resolver_mode}`"
            for name, sim in project.config.simulators.items()
        )
        or "- (none configured yet; add `[simulators.<name>]` to runops.toml)"
    )
    return f"""{BEGIN}
# {project.config.name}

This is a runops project. Each run is a directory under `runs/` with a `manifest.toml`
that runops owns. The `runo` CLI creates, submits, tracks and tidies runs, and acts on
the project found from the current directory.

## Simulators

{sims}

## Commands

{COMMANDS}

## How to work here

- **Let the request set the actions.** "make/create" means creating runs; "run/submit"
  also submits; "try/test" means a short `--scratch` run that you may submit. Earlier
  runs can supply parameters, while the request decides what happens.
- **Confirm before compute is spent.** Before any submit, show the runs, partition,
  resources and core-hours, and wait for the go-ahead. Once the scheduler accepts the jobs,
  report the job ids and end the turn. When asked to watch,
  check once early and once near the expected end.
- **Work within this project.** Requests such as "resubmit everything" mean the runs
  under `runs/` here: find them with `runo sync` and `runo list`. Account-wide `squeue`,
  `sacct` or `qstat` help diagnose, but other projects' jobs and jobs this session did not start
  belong to other sessions, so act on them only when the user names them. If nothing
  here matches, say so.
- **Change runs through `runo`.** Create, submit, cancel and retry the runs under `runs/`
  with `runo`: it prevents double submission, records each job id and attempt, and keeps
  each run's manifest and `input/` an exact record of what ran.
  Express a change as a new run (`runo new --from RUN --set k=v`, `--job walltime=...`
  for resources, `runo sweep`) and rename or regroup with `runo mv`. Variations are
  runs; a new case is for a different structure of the base input.
- **Run work outside runs as project scripts.** Preparation, checks and analysis that
  are not runs (input checks, caches, output checks, plots, report builds) are scripts in
  this project, submitted with `sbatch` or `qsub` within the scope the user approved. Record the
  target runs, purpose, job id, resources, dependencies and where results go (the
  investigation README, see below). When a run must wait for such a job, submit it with
  `runo submit RUN --dependency afterok:JOBID`, so its manifest shows what it waits for.
- **Leave the reason behind.** Give each new run `--why`. When you cancel runs to fix or
  replace them, add `runo cancel --why`, so later sessions and `runo retry` leave them
  stopped. When a new series replaces an old one, ask whether the old one is still
  needed and archive it with `--superseded-by`.

## Notes and analysis

Notes live in three places, where `runo context` and the next session find them:
- one run: `runo note RUN "..."`;
- conclusions across runs and next decisions: `LOG.md`, appended under a dated heading;
- reusable definitions, methods and pitfalls: consult the topic in `notes/` before reusing it.
  Update the same note with its scope and a link to the supporting report or data.

Place analysis by the runs its results depend on:

| Scope | Location |
|---|---|
| One run | `runs/.../<RUN>/analysis/` |
| One group (series or sweep directory) | `runs/<group>/_analysis/<topic>/` |
| Multiple groups or the project | `analysis/<topic>/`; shared code in `analysis/lib/` |

Keep each investigation's question, run ids, method, results and limits in its
`README.md`, with `scripts/`, `out/` and `logs/` beside it. Link it from `LOG.md`.
Use `runops-analyze` for this workflow; `runo context` lists group topics with a README.

Analysis tools the simulator package does not bring go in `.runops/analysis-env/`
(`uv venv .runops/analysis-env`), so `.venv` stays as `runo update` manages it. Run heavy
reading and plotting where the site allows compute jobs.
{END}
"""


def write_harness(project: Project) -> list[Path]:
    written: list[Path] = []
    block = render_block(project)
    agents = project.root / "AGENTS.md"
    if agents.is_file():
        text = agents.read_text(encoding="utf-8")
        if BEGIN in text and END in text:
            head, _, rest = text.partition(BEGIN)
            _, _, tail = rest.partition(END)
            text = head + block.rstrip("\n") + tail
        else:
            text = block + "\n" + text
    else:
        text = block
    agents.write_text(text, encoding="utf-8")
    written.append(agents)
    claude = project.root / "CLAUDE.md"
    if not claude.exists():
        claude.write_text("@AGENTS.md\n", encoding="utf-8")
        written.append(claude)
    return written
